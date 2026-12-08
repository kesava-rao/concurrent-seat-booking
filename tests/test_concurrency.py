"""Many users at the same instant. These tests are the point of the project."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import func, select

from seatbooking import config, service
from seatbooking.db import Booking, Seat, SessionLocal

N = 40


def race(fn, n=N):
    """Run fn(db, i) in n threads that all start at the same moment."""
    barrier = threading.Barrier(n)

    def worker(i):
        db = SessionLocal()
        try:
            barrier.wait()
            return ("ok", fn(db, i))
        except service.BookingError as e:
            return ("err", e)
        finally:
            db.close()

    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(worker, range(n)))


@pytest.mark.parametrize("strategy", ["pessimistic", "atomic"])
def test_one_winner_for_one_seat(show, seat_ids, users, strategy):
    seat = seat_ids[0]
    results = race(lambda db, i: service.hold_seats(db, show.id, [seat], users[i], strategy))
    wins = [r for kind, r in results if kind == "ok"]
    assert len(wins) == 1
    assert all(isinstance(r, service.SeatsUnavailable) for kind, r in results if kind == "err")


@pytest.mark.parametrize("strategy", ["pessimistic", "atomic"])
def test_overlapping_multi_seat_holds_never_share_a_seat(show, seat_ids, users, strategy):
    # Each user wants 3 seats in a sliding window, so neighbours overlap.
    pool = seat_ids[:12]
    results = race(lambda db, i: service.hold_seats(db, show.id, pool[i % 10: i % 10 + 3], users[i], strategy))
    held = [s for kind, r in results if kind == "ok" for s in r.seat_ids]
    assert len(held) == len(set(held)), "a seat was given to two users"

    db = SessionLocal()
    tokens = {r.hold_token for kind, r in results if kind == "ok"}
    for kind, r in results:
        if kind == "ok":
            rows = db.scalars(select(Seat).where(Seat.id.in_(r.seat_ids))).all()
            assert all(s.hold_token == r.hold_token for s in rows)
    # No seat is held by a token that nobody was told about.
    stray = db.scalar(select(func.count()).where(Seat.status == "held", Seat.hold_token.not_in(tokens)))
    db.close()
    assert stray == 0


def test_concurrent_confirm_retries_create_one_booking(show, seat_ids, user):
    db = SessionLocal()
    h = service.hold_seats(db, show.id, seat_ids[:2], user)
    db.close()
    results = race(lambda db, i: service.confirm_hold(db, h.hold_token, user, "same-key-123"), n=20)
    ids = {r.id for kind, r in results if kind == "ok"}
    assert len(ids) == 1, results
    db = SessionLocal()
    assert db.scalar(select(func.count()).select_from(Booking)) == 1
    db.close()


@pytest.mark.parametrize("strategy", ["pessimistic", "atomic"])
def test_seat_cap_holds_when_one_user_sends_parallel_requests(show, seat_ids, user, strategy, monkeypatch):
    """One user fires 20 requests at once, each for 2 different seats, with a cap of 10.
    Without the per-(user, show) lock, several requests would count 0 seats and all pass."""
    monkeypatch.setattr(config, "MAX_SEATS_PER_USER_PER_SHOW", 10)
    results = race(lambda db, i: service.hold_seats(db, show.id, seat_ids[2 * i: 2 * i + 2], user, strategy), n=20)
    ok = [r for kind, r in results if kind == "ok"]
    assert len(ok) == 5
    assert all(isinstance(r, service.LimitReached) for kind, r in results if kind == "err")
    db = SessionLocal()
    assert db.scalar(select(func.count()).where(Seat.held_by == user, Seat.status == "held")) == 10
    db.close()


def test_naive_strategy_can_double_book(show, seat_ids, users):
    """Documents the bug: with read-then-write, several users can 'win' the
    same seat. This is not guaranteed to happen on every run (it depends on
    timing), so we try a few rounds and only report what we see."""
    worst = 0
    for seat in seat_ids[:5]:
        results = race(lambda db, i: service.hold_seats(db, show.id, [seat], users[i], "naive"))
        worst = max(worst, sum(1 for kind, _ in results if kind == "ok"))
    print(f"\nnaive: most winners for a single seat = {worst}")
    assert worst >= 1
