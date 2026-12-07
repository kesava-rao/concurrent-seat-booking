"""Single-user behaviour: holds, confirms, retries, expiry, release."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from seatbooking import service
from seatbooking.api import app
from seatbooking.db import Seat


@pytest.mark.parametrize("strategy", service.STRATEGIES)
def test_hold_then_second_hold_conflicts(db, show, seat_ids, strategy):
    service.hold_seats(db, show.id, seat_ids[:2], strategy)
    with pytest.raises(service.SeatsUnavailable):
        service.hold_seats(db, show.id, seat_ids[1:3], strategy)
    # All or nothing: seat 3 must not be left half-held by the failed request.
    seat3 = db.get(Seat, seat_ids[2])
    db.refresh(seat3)
    assert seat3.status == "available"


def test_confirm_and_idempotent_retry(db, show, seat_ids):
    h = service.hold_seats(db, show.id, seat_ids[:3])
    b1 = service.confirm_hold(db, h.hold_token, "user-1", "key-aaaaaaaa")
    b2 = service.confirm_hold(db, h.hold_token, "user-1", "key-aaaaaaaa")
    assert b1.id == b2.id
    _, booked = service.get_booking(db, b1.id)
    assert sorted(booked) == seat_ids[:3]


def test_idempotency_key_cannot_be_reused_by_other_user(db, show, seat_ids):
    h = service.hold_seats(db, show.id, seat_ids[:1])
    service.confirm_hold(db, h.hold_token, "user-1", "key-bbbbbbbb")
    with pytest.raises(service.BookingError):
        service.confirm_hold(db, h.hold_token, "user-2", "key-bbbbbbbb")


def test_booked_seat_cannot_be_held(db, show, seat_ids):
    h = service.hold_seats(db, show.id, seat_ids[:1])
    service.confirm_hold(db, h.hold_token, "user-1", "key-cccccccc")
    for strategy in service.STRATEGIES:
        with pytest.raises(service.SeatsUnavailable):
            service.hold_seats(db, show.id, seat_ids[:1], strategy)


def _expire(db, token):
    db.execute(
        update(Seat).where(Seat.hold_token == token).values(held_until=datetime.now(timezone.utc) - timedelta(seconds=1))
    )
    db.commit()


@pytest.mark.parametrize("strategy", service.STRATEGIES)
def test_expired_hold_is_reclaimed(db, show, seat_ids, strategy):
    h = service.hold_seats(db, show.id, seat_ids[:1])
    _expire(db, h.hold_token)
    h2 = service.hold_seats(db, show.id, seat_ids[:1], strategy)
    assert h2.hold_token != h.hold_token
    # The old holder can no longer confirm.
    with pytest.raises(service.HoldInvalid):
        service.confirm_hold(db, h.hold_token, "user-1", "key-dddddddd")


def test_release_frees_seats(db, show, seat_ids):
    h = service.hold_seats(db, show.id, seat_ids[:2])
    assert service.release_hold(db, h.hold_token) == 2
    service.hold_seats(db, show.id, seat_ids[:2])
    with pytest.raises(service.HoldInvalid):
        service.release_hold(db, h.hold_token)


@pytest.mark.parametrize("strategy", service.STRATEGIES)
def test_seat_from_other_show_is_rejected(db, show, seat_ids, strategy):
    other = service.create_show(db, "Other", datetime(2026, 12, 2, tzinfo=timezone.utc), 1, 1)
    other_seat = service.list_seats(db, other.id)[0].id
    with pytest.raises(service.NotFound):
        service.hold_seats(db, show.id, [seat_ids[0], other_seat], strategy)


def test_http_api_end_to_end():
    with TestClient(app) as c:
        show = c.post(
            "/shows", json={"name": "API", "starts_at": "2026-12-01T19:00:00Z", "rows": 2, "seats_per_row": 3}
        ).json()
        seats = c.get(f"/shows/{show['id']}/seats").json()
        assert len(seats) == 6 and seats[0]["seat"] == "A1"

        ids = [seats[0]["id"], seats[1]["id"]]
        hold = c.post(f"/shows/{show['id']}/holds", json={"seat_ids": ids})
        assert hold.status_code == 201
        assert c.post(f"/shows/{show['id']}/holds", json={"seat_ids": ids}).status_code == 409

        token = hold.json()["hold_token"]
        headers = {"Idempotency-Key": "http-key-1"}
        r1 = c.post(f"/holds/{token}/confirm", json={"user_id": "u1"}, headers=headers)
        r2 = c.post(f"/holds/{token}/confirm", json={"user_id": "u1"}, headers=headers)
        assert r1.status_code == r2.status_code == 201
        assert r1.json()["booking_id"] == r2.json()["booking_id"]

        b = c.get(f"/bookings/{r1.json()['booking_id']}").json()
        assert sorted(b["seat_ids"]) == sorted(ids)
        assert c.post(f"/holds/{token}/confirm", json={"user_id": "u1"}).status_code == 422  # missing header
        assert c.get("/shows/9999/seats").status_code == 404
