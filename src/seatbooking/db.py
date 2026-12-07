"""Database engine, session factory and table definitions."""

from __future__ import annotations

import os
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    create_engine,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

DEFAULT_URL = "postgresql+psycopg://seats:seats@localhost:5433/seats"


def make_engine(url: str | None = None):
    url = url or os.environ.get("DATABASE_URL", DEFAULT_URL)
    # pool_size has to cover the number of concurrent requests in the benchmark,
    # otherwise requests queue for a connection instead of racing in the database.
    return create_engine(url, pool_size=50, max_overflow=50, pool_pre_ping=True)


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Show(Base):
    __tablename__ = "shows"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Seat(Base):
    __tablename__ = "seats"
    __table_args__ = (UniqueConstraint("show_id", "row_label", "number"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    show_id: Mapped[int] = mapped_column(ForeignKey("shows.id"), index=True)
    row_label: Mapped[str] = mapped_column(String(4))
    number: Mapped[int] = mapped_column(Integer)
    # available | held | booked
    status: Mapped[str] = mapped_column(String(10), default="available")
    hold_token: Mapped[str | None] = mapped_column(String(36), index=True)
    held_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    booking_id: Mapped[int | None] = mapped_column(ForeignKey("bookings.id"))


class Booking(Base):
    __tablename__ = "bookings"

    id: Mapped[int] = mapped_column(primary_key=True)
    show_id: Mapped[int] = mapped_column(ForeignKey("shows.id"))
    user_id: Mapped[str] = mapped_column(String(64))
    # A client that retries "confirm" after a timeout must get the same booking
    # back, not a second one. The unique key makes the retry safe.
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class BookingSeat(Base):
    """Last line of defence: one seat can belong to at most one booking, enforced
    by the database even if application logic has a bug."""

    __tablename__ = "booking_seats"

    booking_id: Mapped[int] = mapped_column(ForeignKey("bookings.id"), primary_key=True)
    seat_id: Mapped[int] = mapped_column(ForeignKey("seats.id"), unique=True, primary_key=True)


def init_db(eng=None) -> None:
    Base.metadata.create_all(eng or engine)


def reset_db(eng=None) -> None:
    eng = eng or engine
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
