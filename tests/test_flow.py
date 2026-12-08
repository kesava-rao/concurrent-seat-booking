"""Single-user behaviour at the service level: holds, confirms, retries, expiry, release, limits."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update

from seatbooking import config, service
from seatbooking.db import Seat


@pytest.mark.parametrize("strategy", service.STRATEGIES)
def test_hold_then_second_hold_conflicts(db, show, seat_ids, users, strategy):
    service.hold_seats(db, show.id, seat_ids[:2], users[0], strategy)
    with pytest.raises(service.SeatsUnavailable):
        service.hold_seats(db, show.id, seat_ids[1:3], users[1], strategy)
    # All or nothing: seat 3 must not be left half-held by the failed request.
    seat3 = db.get(Seat, seat_ids[2])
    db.refresh(seat3)
    assert seat3.status == "available"


def test_confirm_and_idempotent_retry(db, show, seat_ids, user):
    h = service.hold_seats(db, show.id, seat_ids[:3], user)
    b1 = service.confirm_hold(db, h.hold_token, user, "key-aaaaaaaa")
    b2 = service.confirm_hold(db, h.hold_token, user, "key-aaaaaaaa")
    assert b1.id == b2.id
    _, booked = service.get_booking(db, b1.id, user)
    assert [s["id"] for s in booked] == seat_ids[:3]


def test_idempotency_key_cannot_be_reused_by_other_user(db, show, seat_ids, users):
    h = service.hold_seats(db, show.id, seat_ids[:1], users[0])
    service.confirm_hold(db, h.hold_token, users[0], "key-bbbbbbbb")
    with pytest.raises(service.BookingError):
        service.confirm_hold(db, h.hold_token, users[1], "key-bbbbbbbb")


def test_only_the_holder_can_confirm_or_release(db, show, seat_ids, users):
    h = service.hold_seats(db, show.id, seat_ids[:2], users[0])
    with pytest.raises(service.HoldInvalid):
        service.confirm_hold(db, h.hold_token, users[1], "key-stranger")
    with pytest.raises(service.HoldInvalid):
        service.release_hold(db, h.hold_token, users[1])
    # The real holder still can.
    assert service.confirm_hold(db, h.hold_token, users[0], "key-owner-1").user_id == users[0]


def test_booked_seat_cannot_be_held(db, show, seat_ids, users):
    h = service.hold_seats(db, show.id, seat_ids[:1], users[0])
    service.confirm_hold(db, h.hold_token, users[0], "key-cccccccc")
    for strategy in service.STRATEGIES:
        with pytest.raises(service.SeatsUnavailable):
            service.hold_seats(db, show.id, seat_ids[:1], users[1], strategy)


def _expire(db, token):
    db.execute(
        update(Seat).where(Seat.hold_token == token).values(held_until=datetime.now(timezone.utc) - timedelta(seconds=1))
    )
    db.commit()


@pytest.mark.parametrize("strategy", service.STRATEGIES)
def test_expired_hold_is_reclaimed(db, show, seat_ids, users, strategy):
    h = service.hold_seats(db, show.id, seat_ids[:1], users[0])
    _expire(db, h.hold_token)
    h2 = service.hold_seats(db, show.id, seat_ids[:1], users[1], strategy)
    assert h2.hold_token != h.hold_token
    # The old holder can no longer confirm.
    with pytest.raises(service.HoldInvalid):
        service.confirm_hold(db, h.hold_token, users[0], "key-dddddddd")


def test_release_frees_seats(db, show, seat_ids, users):
    h = service.hold_seats(db, show.id, seat_ids[:2], users[0])
    assert service.release_hold(db, h.hold_token, users[0]) == 2
    service.hold_seats(db, show.id, seat_ids[:2], users[1])
    with pytest.raises(service.HoldInvalid):
        service.release_hold(db, h.hold_token, users[0])


@pytest.mark.parametrize("strategy", service.STRATEGIES)
def test_seat_from_other_show_is_rejected(db, show, seat_ids, user, strategy):
    other = service.create_show(db, "Other", datetime(2026, 12, 2, tzinfo=timezone.utc), 1, 1)
    other_seat = service.list_seats(db, other.id)[0].id
    with pytest.raises(service.NotFound):
        service.hold_seats(db, show.id, [seat_ids[0], other_seat], user, strategy)


def test_seat_cap_counts_held_and_booked(db, show, seat_ids, user, monkeypatch):
    monkeypatch.setattr(config, "MAX_SEATS_PER_USER_PER_SHOW", 4)
    h = service.hold_seats(db, show.id, seat_ids[:2], user)
    service.confirm_hold(db, h.hold_token, user, "key-cap-0001")          # 2 booked
    service.hold_seats(db, show.id, seat_ids[2:4], user)                   # 2 held -> 4
    with pytest.raises(service.LimitReached):
        service.hold_seats(db, show.id, seat_ids[4:5], user)


def test_expired_holds_do_not_count_towards_cap(db, show, seat_ids, user, monkeypatch):
    monkeypatch.setattr(config, "MAX_SEATS_PER_USER_PER_SHOW", 2)
    h = service.hold_seats(db, show.id, seat_ids[:2], user)
    _expire(db, h.hold_token)
    service.hold_seats(db, show.id, seat_ids[2:4], user)   # allowed: the first hold ran out


def test_bookings_list_and_privacy(db, show, seat_ids, users):
    h = service.hold_seats(db, show.id, seat_ids[:2], users[0])
    b = service.confirm_hold(db, h.hold_token, users[0], "key-list-0001")
    mine = service.list_bookings(db, users[0])
    assert mine[0]["booking_id"] == b.id and mine[0]["seats"] == ["A1", "A2"]
    assert service.list_bookings(db, users[1]) == []
    with pytest.raises(service.NotFound):
        service.get_booking(db, b.id, users[1])
    service.get_booking(db, b.id, users[1], is_admin=True)   # admins can look it up


def test_one_event_many_showtimes_each_with_own_seats(db, users):
    t1 = datetime(2026, 12, 19, 14, 0, tzinfo=timezone.utc)
    s1 = service.create_show(db, "Indie Rock Live", t1, 2, 3)
    s2 = service.create_show(db, "indie  rock live", t1 + timedelta(hours=3), 2, 3)   # same title, other time
    assert s1.event_id == s2.event_id and s1.id != s2.id
    a1 = service.list_seats(db, s1.id)[0].id
    a2 = service.list_seats(db, s2.id)[0].id
    service.hold_seats(db, s1.id, [a1], users[0])
    service.hold_seats(db, s2.id, [a2], users[1])        # seat A1 of the late show is a different seat
    events = service.list_events(db)
    assert len(events) == 1 and [s["id"] for s in events[0]["shows"]] == [s1.id, s2.id]
    assert [s["free"] for s in events[0]["shows"]] == [5, 5]


def test_same_event_cannot_have_two_showtimes_at_once(db):
    t = datetime(2026, 12, 19, 14, 0, tzinfo=timezone.utc)
    service.create_show(db, "Jazz Evening", t, 1, 1)
    with pytest.raises(service.ShowtimeTaken):
        service.create_show(db, "Jazz Evening", t, 1, 1)
    service.create_show(db, "Another Event", t, 1, 1)    # a different event at the same time is fine
