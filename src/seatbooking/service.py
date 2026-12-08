"""Booking logic.

Flow: a user first *holds* seats for a few minutes (like a cart), then *confirms*
the hold to turn it into a booking. The hard part is the hold step: many users
click the same seat at the same moment, and exactly one of them must win.

Three hold strategies are implemented so they can be compared under load
(see scripts/benchmark.py and scripts/load_test.py):

- naive:       read the seats, check them in Python, then write. Two requests
               can both read "available" before either writes, so both "win".
               This is the bug the other two strategies fix.
- pessimistic: SELECT ... FOR UPDATE locks the rows first. Other requests wait
               for the lock, then see the seat is taken.
- atomic:      one conditional UPDATE whose WHERE clause only matches free seats.
               PostgreSQL re-checks the WHERE clause after waiting for a row
               lock, so only one UPDATE can match each seat.

Every decision about who holds or owns a seat is made here, in PostgreSQL. Redis
(cache.py) is told about changes only after they are committed.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from . import cache, config
from .db import Booking, BookingSeat, Event, Seat, Show
from .errors import (BookingError, HoldInvalid, LimitReached, NotFound, SeatsUnavailable,  # noqa: F401 (re-exported)
                     ShowtimeTaken)

STRATEGIES = ("naive", "pessimistic", "atomic")


@dataclass
class HoldResult:
    hold_token: str
    seat_ids: list[int]
    expires_at: datetime


def create_show(db: Session, name: str, starts_at: datetime, rows: int, seats_per_row: int) -> Show:
    """Add a showtime. `name` is the event's title: an existing event gets another showtime,
    a new title creates the event."""
    if not (1 <= rows <= 26 and 1 <= seats_per_row <= 100):
        raise BookingError("rows must be 1-26 and seats_per_row 1-100")
    title = " ".join(name.split())
    if not title:
        raise BookingError("title is required")
    event = db.scalar(select(Event).where(func.lower(Event.title) == title.lower()))
    if event is None:
        event = Event(title=title)
        db.add(event)
        try:
            db.flush()
        except IntegrityError:               # someone created the same title at the same moment
            db.rollback()
            event = db.scalar(select(Event).where(func.lower(Event.title) == title.lower()))
    show = Show(event_id=event.id, starts_at=starts_at)
    db.add(show)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise ShowtimeTaken(f"{event.title} already has a showtime at {starts_at.isoformat()}") from None
    db.add_all(
        Seat(show_id=show.id, row_label=chr(ord("A") + r), number=n + 1)
        for r in range(rows)
        for n in range(seats_per_row)
    )
    db.commit()
    db.refresh(show)
    # A fresh show has nothing cached, but if the database was reset and ids restarted,
    # an old show's map could still sit in Redis under this id. Bumping the version hides it.
    cache.invalidate_seatmap(show.id)
    return show


def list_shows(db: Session) -> list[dict]:
    """Every showtime with its event and free-seat count, in time order."""
    free = func.count(Seat.id).filter(or_(Seat.status == "available",
                                          and_(Seat.status == "held", Seat.held_until < func.now())))
    q = (select(Show.id, Event.id, Event.title, Show.starts_at, func.count(Seat.id), free)
         .join(Event, Event.id == Show.event_id).join(Seat, Seat.show_id == Show.id)
         .group_by(Show.id, Event.id).order_by(Show.starts_at, Show.id))
    return [{"id": i, "event_id": e, "name": t, "starts_at": s, "seats": total, "free": f}
            for i, e, t, s, total, f in db.execute(q)]


def list_events(db: Session) -> list[dict]:
    """Events with their showtimes nested, ordered by each event's first showtime."""
    events: dict[int, dict] = {}
    for s in list_shows(db):
        ev = events.setdefault(s["event_id"], {"id": s["event_id"], "title": s["name"], "shows": []})
        ev["shows"].append({k: s[k] for k in ("id", "starts_at", "seats", "free")})
    return list(events.values())


def list_seats(db: Session, show_id: int) -> list[Seat]:
    if db.get(Show, show_id) is None:
        raise NotFound(f"show {show_id} not found")
    return list(db.scalars(select(Seat).where(Seat.show_id == show_id).order_by(Seat.id)))


def _seat_rows(db: Session, show_id: int) -> list[dict]:
    """The seat map as plain data, in the form it is cached."""
    return [
        {"id": s.id, "seat": f"{s.row_label}{s.number}", "status": s.status, "held_by": s.held_by,
         "held_until": s.held_until.isoformat() if s.held_until else None}
        for s in list_seats(db, show_id)
    ]


def seat_map(db: Session, show_id: int, user_id: int | None = None) -> tuple[list[dict], str]:
    """Seat map with each seat's *current* status, plus where the data came from (cache/db).

    A hold that has run out is shown as available here, at read time. The table itself is
    only updated when someone takes the seat (lazy expiry), but nobody sees the stale value.
    """
    rows, source = cache.get_seatmap(show_id, lambda: _seat_rows(db, show_id))
    now = datetime.now(timezone.utc)
    out = []
    for r in rows:
        status = r["status"]
        if status == "held" and datetime.fromisoformat(r["held_until"]) < now:
            status = "available"
        mine = user_id is not None and status != "available" and r["held_by"] == user_id
        out.append({"id": r["id"], "seat": r["seat"], "status": status, "mine": mine,
                    "held_until": r["held_until"] if status == "held" else None})
    return out, source


def _free_condition(now):
    """A seat is free if it is available, or if someone's hold on it has expired.
    Expired holds are reclaimed lazily here, so no background job is needed."""
    return or_(Seat.status == "available", and_(Seat.status == "held", Seat.held_until < now))


def _enforce_seat_cap(db: Session, show_id: int, user_id: int, wanted: int, now) -> None:
    """At most MAX_SEATS_PER_USER_PER_SHOW seats held or booked by one user in one show.

    The advisory lock makes one user's requests for one show take turns, so two parallel
    requests from the same user can't both pass the count. It doesn't slow down other
    users: the lock key is (user, show). It is released when the transaction ends.
    """
    db.execute(text("SELECT pg_advisory_xact_lock(:u, :s)"), {"u": user_id, "s": show_id})
    have = db.scalar(
        select(func.count()).select_from(Seat).where(
            Seat.show_id == show_id, Seat.held_by == user_id,
            or_(Seat.status == "booked", and_(Seat.status == "held", Seat.held_until > now)),
        )
    )
    cap = config.MAX_SEATS_PER_USER_PER_SHOW
    if have + wanted > cap:
        raise LimitReached(f"limit is {cap} seats per person per show; you have {have}, asked for {wanted}")


def hold_seats(db: Session, show_id: int, seat_ids: list[int], user_id: int, strategy: str = "atomic") -> HoldResult:
    seat_ids = sorted(set(seat_ids))
    if not seat_ids:
        raise BookingError("no seats requested")
    if strategy not in STRATEGIES:
        raise BookingError(f"unknown strategy {strategy!r}")

    token = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    expires = now + timedelta(minutes=config.HOLD_MINUTES)
    fn = {"naive": _hold_naive, "pessimistic": _hold_pessimistic, "atomic": _hold_atomic}[strategy]
    try:
        _enforce_seat_cap(db, show_id, user_id, len(seat_ids), now)
        fn(db, show_id, seat_ids, user_id, token, now, expires)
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
    cache.invalidate_seatmap(show_id)  # only after the commit
    return HoldResult(token, seat_ids, expires)


def _check_seats_exist(rows: list[Seat], seat_ids: list[int]) -> None:
    found = {s.id for s in rows}
    missing = [i for i in seat_ids if i not in found]
    if missing:
        raise NotFound(f"seats not in this show: {missing}")


def _is_free(s: Seat, now) -> bool:
    return s.status == "available" or (s.status == "held" and s.held_until < now)


def _hold_naive(db, show_id, seat_ids, user_id, token, now, expires):
    rows = list(db.scalars(select(Seat).where(Seat.show_id == show_id, Seat.id.in_(seat_ids))))
    _check_seats_exist(rows, seat_ids)
    taken = [s.id for s in rows if not _is_free(s, now)]
    if taken:
        raise SeatsUnavailable(f"seats already taken: {taken}")
    # Race window: another request may have taken these seats since the SELECT.
    db.execute(
        update(Seat)
        .where(Seat.id.in_(seat_ids))
        .values(status="held", hold_token=token, held_by=user_id, held_until=expires)
    )


def _hold_pessimistic(db, show_id, seat_ids, user_id, token, now, expires):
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
    taken = [s.id for s in rows if not _is_free(s, now)]
    if taken:
        raise SeatsUnavailable(f"seats already taken: {taken}")
    for s in rows:
        s.status, s.hold_token, s.held_by, s.held_until = "held", token, user_id, expires


def _hold_atomic(db, show_id, seat_ids, user_id, token, now, expires):
    won = db.scalars(
        update(Seat)
        .where(Seat.show_id == show_id, Seat.id.in_(seat_ids), _free_condition(now))
        .values(status="held", hold_token=token, held_by=user_id, held_until=expires)
        .returning(Seat.id)
    ).all()
    if len(won) != len(seat_ids):
        # All or nothing: we got some seats but not all, so give them back by
        # rolling back. Then explain which ones failed.
        db.rollback()
        existing = set(db.scalars(select(Seat.id).where(Seat.show_id == show_id, Seat.id.in_(seat_ids))))
        missing = [i for i in seat_ids if i not in existing]
        if missing:
            raise NotFound(f"seats not in this show: {missing}")
        raise SeatsUnavailable(f"seats already taken: {sorted(set(seat_ids) - set(won))}")


def confirm_hold(db: Session, hold_token: str, user_id: int, idempotency_key: str) -> Booking:
    """Turn a hold into a booking. Only the user who made the hold can confirm it.
    Safe to retry with the same idempotency key."""
    existing = _booking_for_key(db, idempotency_key, user_id)
    if existing:
        return existing

    now = datetime.now(timezone.utc)
    try:
        rows = db.execute(
            update(Seat)
            .where(Seat.hold_token == hold_token, Seat.held_by == user_id,
                   Seat.status == "held", Seat.held_until > now)
            .values(status="booked")
            .returning(Seat.id, Seat.show_id)
        ).all()
        if not rows:
            db.rollback()
            # A concurrent retry with the same key may have just confirmed it.
            existing = _booking_for_key(db, idempotency_key, user_id)
            if existing:
                return existing
            # Same message whether the hold is unknown, expired or someone else's:
            # don't tell a stranger that a token is valid.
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
    except IntegrityError:
        db.rollback()
        existing = _booking_for_key(db, idempotency_key, user_id)
        if existing:
            return existing
        raise
    cache.invalidate_seatmap(booking.show_id)
    return booking


def _booking_for_key(db: Session, key: str, user_id: int) -> Booking | None:
    booking = db.scalar(select(Booking).where(Booking.idempotency_key == key))
    if booking and booking.user_id != user_id:
        raise BookingError("idempotency key already used by another user")
    return booking


def release_hold(db: Session, hold_token: str, user_id: int) -> int:
    shows = db.scalars(
        update(Seat)
        .where(Seat.hold_token == hold_token, Seat.held_by == user_id, Seat.status == "held")
        .values(status="available", hold_token=None, held_by=None, held_until=None)
        .returning(Seat.show_id)
    ).all()
    db.commit()
    if not shows:
        raise HoldInvalid("hold not found or already released")
    cache.invalidate_seatmap(shows[0])
    return len(shows)


def get_booking(db: Session, booking_id: int, user_id: int, is_admin: bool = False) -> tuple[Booking, list[dict]]:
    booking = db.get(Booking, booking_id)
    # 404, not 403, for someone else's booking: don't confirm that the id exists.
    if booking is None or (booking.user_id != user_id and not is_admin):
        raise NotFound(f"booking {booking_id} not found")
    seats = db.execute(
        select(Seat.id, Seat.row_label, Seat.number).join(BookingSeat, BookingSeat.seat_id == Seat.id)
        .where(BookingSeat.booking_id == booking_id).order_by(Seat.id)
    ).all()
    return booking, [{"id": i, "seat": f"{r}{n}"} for i, r, n in seats]


def list_bookings(db: Session, user_id: int) -> list[dict]:
    q = (select(Booking.id, Booking.show_id, Event.title, Show.starts_at, Booking.created_at,
                Seat.row_label, Seat.number)
         .join(Show, Show.id == Booking.show_id)
         .join(Event, Event.id == Show.event_id)
         .join(BookingSeat, BookingSeat.booking_id == Booking.id)
         .join(Seat, Seat.id == BookingSeat.seat_id)
         .where(Booking.user_id == user_id)
         .order_by(Booking.id.desc(), Seat.id))
    out: dict[int, dict] = {}
    for b, s, name, starts, created, row, num in db.execute(q):
        item = out.setdefault(b, {"booking_id": b, "show_id": s, "show": name, "starts_at": starts,
                                  "booked_at": created, "seats": []})
        item["seats"].append(f"{row}{num}")
    return list(out.values())
