import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

# Test settings, set before the app modules read them.
# Tests drop and recreate every table, so they get their own database, never the app's.
os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://seats:seats@localhost:5433/seats_test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6380/15")   # db 15: never the app's db 0
os.environ.setdefault("JWT_SECRET", "test-secret-0123456789-0123456789")
os.environ.setdefault("ALLOW_NAIVE", "1")
os.environ.setdefault("HOLD_RATE_LIMIT", "0")                    # off, except in the rate-limit tests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import redis  # noqa: E402
from sqlalchemy import insert, select, text  # noqa: E402

from seatbooking import auth, cache, config, service  # noqa: E402
from seatbooking.db import SessionLocal, User, create_database_if_missing, engine, reset_db  # noqa: E402


def _db_up() -> bool:
    try:
        with engine.connect() as c:
            c.execute(text("select 1"))
        return True
    except Exception:
        return False


def _redis_up() -> bool:
    try:
        return redis.Redis.from_url(config.REDIS_URL, socket_timeout=1).ping()
    except Exception:
        return False


try:
    create_database_if_missing(os.environ["DATABASE_URL"])
except Exception:
    pass  # server not reachable: reported below
if not _db_up():
    pytest.exit("PostgreSQL is not reachable. Run: docker compose up -d db redis", returncode=1)
if not _redis_up():
    pytest.exit("Redis is not reachable. Run: docker compose up -d db redis", returncode=1)


@pytest.fixture(autouse=True)
def clean_state():
    reset_db()
    redis.Redis.from_url(config.REDIS_URL).flushdb()
    cache.reset_state()
    yield
    cache.reset_state()


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.close()


def make_users(db, n: int, prefix: str = "u") -> list[int]:
    """Many users fast: a placeholder hash instead of bcrypt (these users never log in)."""
    names = [f"{prefix}{i}" for i in range(n)]
    db.execute(insert(User), [{"username": u, "password_hash": "!", "is_admin": False} for u in names])
    db.commit()
    ids = dict(db.execute(select(User.username, User.id).where(User.username.in_(names))).all())
    return [ids[u] for u in names]


@pytest.fixture
def users(db):
    return make_users(db, 50)


@pytest.fixture
def user(users):
    return users[0]


@pytest.fixture
def show(db):
    return service.create_show(db, "Test Show", datetime(2026, 12, 1, 19, 0, tzinfo=timezone.utc), 5, 10)


@pytest.fixture
def seat_ids(db, show):
    return [s.id for s in service.list_seats(db, show.id)]


@pytest.fixture
def make_account(db):
    """A real account with a bcrypt password, for login tests."""
    def _make(username="alice", password="correct-horse-1", is_admin=False):
        return auth.register(db, username, password, is_admin=is_admin)
    return _make
