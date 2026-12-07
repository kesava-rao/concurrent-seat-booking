"""Booking logic.

Flow: a user first *holds* seats for a few minutes (like a cart), then *confirms*
the hold to turn it into a booking. The hard part is the hold step: many users
click the same seat at the same moment, and exactly one of them must win.

Three hold strategies are implemented so they can be compared under load
(see scripts/benchmark.py):

- naive:       read the seats, check them in Python, then write. Two requests
               can both read "available" before either writes, so both "win".
               This is the bug the other two strategies fix.
- pessimistic: SELECT ... FOR UPDATE locks the rows first. Other requests wait
               for the lock, then see the seat is taken.
- atomic:      one conditional UPDATE whose WHERE clause only matches free seats.
               PostgreSQL re-checks the WHERE clause after waiting for a row
               lock, so only one UPDATE can match each seat.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from .db import Booking, BookingSeat, Seat, Show

HOLD_MINUTES = 5
STRATEGIES = ("naive", "pessimistic", "atomic")


class BookingError(Exception):
    status_code = 400


class SeatsUnavailable(BookingError):
    status_code = 409


class HoldInvalid(BookingError):
    """The hold does not exist, expired, or was already confirmed or released."""

    status_code = 409


class NotFound(BookingError):
    status_code = 404


@dataclass
class HoldResult:
    hold_token: str
    seat_ids: list[int]
    expires_at: datetime


def create_show(db: Session, name: str, starts_at: datetime, rows: int, seats_per_row: int) -> Show:
    if not (1 <= rows <= 26 and 1 <= seats_per_row <= 100):
        raise BookingError("rows must be 1-26 and seats_per_row 1-100")
    show = Show(name=name, starts_at=starts_at)
    db.add(show)
    db.flush()
    db.add_all(
        Seat(show_id=show.id, row_label=chr(ord("A") + r), number=n + 1)
        for r in range(rows)
        for n in range(seats_per_row)
    )
    db.commit()
    return show


def list_seats(db: Session, show_id: int) -> list[Seat]:
    if db.get(Show, show_id) is None:
        raise NotFound(f"show {show_id} not found")
    return list(db.scalars(select(Seat).where(Seat.show_id == show_id).order_by(Seat.id)))


def _free_condition(now):
    """A seat is free if it is available, or if someone's hold on it has expired.
    Expired holds are reclaimed lazily here, so no background job is needed."""
    return or_(Seat.status == "available", and_(Seat.status == "held", Seat.held_until < now))


def hold_seats(db: Session, show_id: int, seat_ids: list[int], strategy: str = "atomic") -> HoldResult:
    seat_ids = sorted(set(seat_ids))
    if not seat_ids:
        raise BookingError("no seats requested")
    if strategy not in STRATEGIES:
        raise BookingError(f"unknown strategy {strategy!r}")

    token = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    expires = now + timedelta(minutes=HOLD_MINUTES)
    fn = {"naive": _hold_naive, "pessimistic": _hold_pessimistic, "atomic": _hold_atomic}[strategy]
    try:
        fn(db, show_id, seat_ids, token, now, expires)
        db.commit()
    except OperationalError as e:
        db.rollback()
        # PostgreSQL aborts one side of a deadlock. For the user that is the same
        # as losing the race, so report it as a conflict they can retry.
        if "deadlock" in str(e).lower():
            raise SeatsUnavailable("conflict with another booking, please retry") from e
        raise
    except Exception:
        db.rollback()
        raise
    return HoldResult(token, seat_ids, expires)


def _check_seats_exist(rows: list[Seat], seat_ids: list[int]) -> None:
    found = {s.id for s in rows}
    missing = [i for i in seat_ids if i not in found]
    if missing:
        raise NotFound(f"seats not in this show: {missing}")


def _hold_naive(db, show_id, seat_ids, token, now, expires):
    rows = list(db.scalars(select(Seat).where(Seat.show_id == show_id, Seat.id.in_(seat_ids))))
    _check_seats_exist(rows, seat_ids)
    taken = [s.id for s in rows if not (s.status == "available" or (s.status == "held" and s.held_until < now))]
    if taken:
        raise SeatsUnavailable(f"seats already taken: {taken}")
    # Race window: another request may have taken these seats since the SELECT.
    db.execute(
        update(Seat)
        .where(Seat.id.in_(seat_ids))
        .values(status="held", hold_token=token, held_until=expires)
    )


def _hold_pessimistic(db, show_id, seat_ids, token, now, expires):
    # ORDER BY id: every request locks seats in the same order, so two requests
    # for overlapping seats cannot deadlock (A waits for B while B waits for A).
    rows = list(
        db.scalars(
            select(Seat)
            .where(Seat.show_id == show_id, Seat.id.in_(seat_ids))
            .order_by(Seat.id)
            .with_for_update()
        )
    )
    _check_seats_exist(rows, seat_ids)
    taken = [s.id for s in rows if not (s.status == "available" or (s.status == "held" and s.held_until < now))]
    if taken:
        raise SeatsUnavailable(f"seats already taken: {taken}")
    for s in rows:
        s.status, s.hold_token, s.held_until = "held", token, expires


def _hold_atomic(db, show_id, seat_ids, token, now, expires):
    won = db.scalars(
        update(Seat)
        .where(Seat.show_id == show_id, Seat.id.in_(seat_ids), _free_condition(now))
        .values(status="held", hold_token=token, held_until=expires)
        .returning(Seat.id)
    ).all()
    if len(won) != len(seat_ids):
        # All or nothing: we got some seats but not all, so give them back by
        # rolling back (done by the caller). Then explain which ones failed.
        db.rollback()
        existing = set(db.scalars(select(Seat.id).where(Seat.show_id == show_id, Seat.id.in_(seat_ids))))
        missing = [i for i in seat_ids if i not in existing]
        if missing:
            raise NotFound(f"seats not in this show: {missing}")
        raise SeatsUnavailable(f"seats already taken: {sorted(set(seat_ids) - set(won))}")


def confirm_hold(db: Session, hold_token: str, user_id: str, idempotency_key: str) -> Booking:
    """Turn a hold into a booking. Safe to retry with the same idempotency key."""
    existing = _booking_for_key(db, idempotency_key, user_id)
    if existing:
        return existing

    now = datetime.now(timezone.utc)
    try:
        rows = db.execute(
            update(Seat)
            .where(Seat.hold_token == hold_token, Seat.status == "held", Seat.held_until > now)
            .values(status="booked")
            .returning(Seat.id, Seat.show_id)
        ).all()
        if not rows:
            db.rollback()
            # A concurrent retry with the same key may have just confirmed it.
            existing = _booking_for_key(db, idempotency_key, user_id)
            if existing:
                return existing
            raise HoldInvalid("hold not found, expired, or already used")

        booking = Booking(show_id=rows[0].show_id, user_id=user_id, idempotency_key=idempotency_key)
        db.add(booking)
        db.flush()
        seat_ids = [r.id for r in rows]
        db.add_all(BookingSeat(booking_id=booking.id, seat_id=sid) for sid in seat_ids)
        db.execute(
            update(Seat).where(Seat.id.in_(seat_ids)).values(booking_id=booking.id, hold_token=None, held_until=None)
        )
        db.commit()
        return booking
    except IntegrityError:
        db.rollback()
        existing = _booking_for_key(db, idempotency_key, user_id)
        if existing:
            return existing
        raise


def _booking_for_key(db: Session, key: str, user_id: str) -> Booking | None:
    booking = db.scalar(select(Booking).where(Booking.idempotency_key == key))
    if booking and booking.user_id != user_id:
        raise BookingError("idempotency key already used by another user")
    return booking


def release_hold(db: Session, hold_token: str) -> int:
    n = db.execute(
        update(Seat)
        .where(Seat.hold_token == hold_token, Seat.status == "held")
        .values(status="available", hold_token=None, held_until=None)
    ).rowcount
    db.commit()
    if n == 0:
        raise HoldInvalid("hold not found or already released")
    return n


def get_booking(db: Session, booking_id: int) -> tuple[Booking, list[int]]:
    booking = db.get(Booking, booking_id)
    if booking is None:
        raise NotFound(f"booking {booking_id} not found")
    seat_ids = list(db.scalars(select(BookingSeat.seat_id).where(BookingSeat.booking_id == booking_id)))
    return booking, seat_ids
