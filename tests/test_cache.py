"""Redis seat-map cache and rate limits, including what happens when Redis is down."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update

from seatbooking import cache, config, service
from seatbooking.db import Seat


def test_seat_map_miss_then_hit(db, show):
    _, first = service.seat_map(db, show.id)
    _, second = service.seat_map(db, show.id)
    assert (first, second) == ("db", "cache")


def test_hold_confirm_release_invalidate_the_cache(db, show, seat_ids, users):
    service.seat_map(db, show.id)                       # warm the cache
    h = service.hold_seats(db, show.id, seat_ids[:2], users[0])
    seats, source = service.seat_map(db, show.id, users[0])
    assert source == "db"                               # a write moved the version on
    assert [s["status"] for s in seats[:3]] == ["held", "held", "available"]
    assert seats[0]["mine"] and not seats[2]["mine"]

    others_view, _ = service.seat_map(db, show.id, users[1])
    assert others_view[0]["status"] == "held" and not others_view[0]["mine"]

    service.confirm_hold(db, h.hold_token, users[0], "key-cache-001")
    seats, _ = service.seat_map(db, show.id)
    assert seats[0]["status"] == "booked"


def test_expired_hold_shows_available_even_from_cache(db, show, seat_ids, user):
    """The table still says 'held' after a hold runs out (lazy expiry), and the cache stores
    that row. Status is worked out when serving, so both the DB read and the cached read say free."""
    h = service.hold_seats(db, show.id, seat_ids[:1], user)
    db.execute(update(Seat).where(Seat.hold_token == h.hold_token)
               .values(held_until=datetime.now(timezone.utc) - timedelta(seconds=1)))
    db.commit()                                           # the hold has run out; the row still says "held"
    assert db.get(Seat, seat_ids[0]).status == "held"
    first, src1 = service.seat_map(db, show.id)
    second, src2 = service.seat_map(db, show.id)
    assert (src1, src2) == ("db", "cache")
    assert first[0]["status"] == second[0]["status"] == "available"


def test_slow_reader_cannot_overwrite_fresh_data(db, show, seat_ids, user):
    """The race that versioned keys prevent: a reader loads the map, a hold commits and
    invalidates, then the slow reader stores its old copy. The next read must still be fresh."""
    ver_seen = cache.client().get(f"seatmap:ver:{show.id}") or "0"
    stale_rows = service._seat_rows(db, show.id)          # loaded before the hold

    service.hold_seats(db, show.id, seat_ids[:1], user)   # commit + version bump

    # The slow reader finishes now and caches what it loaded under the version it saw.
    cache.client().set(f"seatmap:{show.id}:{ver_seen}", json.dumps(stale_rows))
    seats, _ = service.seat_map(db, show.id)
    assert seats[0]["status"] == "held"


def test_cache_can_be_turned_off(db, show, monkeypatch):
    monkeypatch.setattr(config, "SEATMAP_CACHE", False)
    assert [service.seat_map(db, show.id)[1] for _ in range(3)] == ["db", "db", "db"]


def test_everything_still_works_when_redis_is_down(db, show, seat_ids, users, monkeypatch):
    monkeypatch.setattr(config, "REDIS_URL", "redis://localhost:6399/0")  # nothing listens here
    monkeypatch.setattr(config, "HOLD_RATE_LIMIT", 1)
    cache.reset_state()
    assert cache.is_up() is False

    seats, source = service.seat_map(db, show.id)
    assert source.startswith("db") and len(seats) == 50
    for _ in range(3):
        cache.check_hold_rate(users[0])                   # fails open: no 429 without Redis
    h = service.hold_seats(db, show.id, seat_ids[:1], users[0])
    with pytest.raises(service.SeatsUnavailable):         # correctness comes from PostgreSQL
        service.hold_seats(db, show.id, seat_ids[:1], users[1])
    service.confirm_hold(db, h.hold_token, users[0], "key-no-redis-1")


def test_hold_rate_limit(monkeypatch, user):
    monkeypatch.setattr(config, "HOLD_RATE_LIMIT", 3)
    monkeypatch.setattr(config, "HOLD_RATE_WINDOW", 60)
    for _ in range(3):
        cache.check_hold_rate(user)
    with pytest.raises(cache.RateLimited) as e:
        cache.check_hold_rate(user)
    assert e.value.status_code == 429 and 0 < e.value.retry_after <= 60
    cache.check_hold_rate(user + 1)                       # other users are not affected


def test_concurrent_misses_query_the_database_once(db, show):
    """Cache stampede: 30 readers miss at the same moment; single flight lets one load."""
    import threading
    import time as _time
    from concurrent.futures import ThreadPoolExecutor

    from seatbooking.db import SessionLocal

    loads = []
    barrier = threading.Barrier(30)

    def reader(_):
        s = SessionLocal()
        try:
            def slow_load():
                loads.append(1)
                _time.sleep(0.05)                       # a slow query widens the window
                return service._seat_rows(s, show.id)
            barrier.wait()
            return cache.get_seatmap(show.id, slow_load)[1]
        finally:
            s.close()

    with ThreadPoolExecutor(30) as pool:
        sources = list(pool.map(reader, range(30)))
    assert len(loads) == 1
    assert sources.count("cache") == 29
