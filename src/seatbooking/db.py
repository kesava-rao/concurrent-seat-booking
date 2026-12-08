"""Database engine, session factory and table definitions."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    create_engine,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from . import config


def make_engine(url: str | None = None):
    # pool_size has to cover the number of concurrent requests in the benchmark,
    # otherwise requests queue for a connection instead of racing in the database.
    return create_engine(
        url or config.DATABASE_URL,
        pool_size=config.DB_POOL_SIZE,
        max_overflow=config.DB_MAX_OVERFLOW,
        pool_pre_ping=True,
    )


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(32), unique=True)
    password_hash: Mapped[str] = mapped_column(String(100))  # bcrypt, never the password itself
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Event(Base):
    """What people come to see: a movie, concert or play. It can have many showtimes."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Show(Base):
    """One showtime of an event. Every showtime has its own seats."""

    __tablename__ = "shows"
    # The same event can't be scheduled twice at the same moment.
    __table_args__ = (UniqueConstraint("event_id", "starts_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), index=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    event: Mapped[Event] = relationship(lazy="joined")

    @property
    def name(self) -> str:
        return self.event.title


class Seat(Base):
    __tablename__ = "seats"
    __table_args__ = (UniqueConstraint("show_id", "row_label", "number"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    show_id: Mapped[int] = mapped_column(ForeignKey("shows.id"), index=True)
    row_label: Mapped[str] = mapped_column(String(4))
    number: Mapped[int] = mapped_column(Integer)
    # available | held | booked  (a "held" seat past held_until counts as available)
    status: Mapped[str] = mapped_column(String(10), default="available")
    hold_token: Mapped[str | None] = mapped_column(String(36), index=True)
    held_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    held_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    booking_id: Mapped[int | None] = mapped_column(ForeignKey("bookings.id"))


class Booking(Base):
    __tablename__ = "bookings"

    id: Mapped[int] = mapped_column(primary_key=True)
    show_id: Mapped[int] = mapped_column(ForeignKey("shows.id"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    # A client that retries "confirm" after a timeout must get the same booking
    # back, not a second one. The unique key makes the retry safe.
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BookingSeat(Base):
    """Last line of defence: one seat can belong to at most one booking, enforced
    by the database even if application logic has a bug."""

    __tablename__ = "booking_seats"

    booking_id: Mapped[int] = mapped_column(ForeignKey("bookings.id"), primary_key=True)
    seat_id: Mapped[int] = mapped_column(ForeignKey("seats.id"), unique=True, primary_key=True)


def init_db(eng=None) -> None:
    """Create missing tables. Several API workers start at once; without the lock two of them
    run CREATE TABLE at the same moment and one crashes on a duplicate-name error."""
    from sqlalchemy import text

    with (eng or engine).begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(727274)"))  # held until this transaction ends
        Base.metadata.create_all(conn)


def create_database_if_missing(url: str) -> None:
    """Used by tests and the benchmark, which drop all tables and so run in their own database."""
    from sqlalchemy import make_url, text

    u = make_url(url)
    admin = create_engine(u.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as c:
            if not c.scalar(text("select 1 from pg_database where datname = :d"), {"d": u.database}):
                c.execute(text(f'create database "{u.database}"'))
    finally:
        admin.dispose()


def reset_db(eng=None) -> None:
    eng = eng or engine
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
