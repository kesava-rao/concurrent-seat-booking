import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sqlalchemy import text  # noqa: E402

from seatbooking import service  # noqa: E402
from seatbooking.db import SessionLocal, engine, reset_db  # noqa: E402


def _db_up() -> bool:
    try:
        with engine.connect() as c:
            c.execute(text("select 1"))
        return True
    except Exception:
        return False


if not _db_up():
    pytest.exit("PostgreSQL is not reachable. Run: docker compose up -d db", returncode=1)


@pytest.fixture(autouse=True)
def clean_db():
    reset_db()
    yield


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.close()


@pytest.fixture
def show(db):
    return service.create_show(db, "Test Show", datetime(2026, 12, 1, 19, 0, tzinfo=timezone.utc), 5, 10)


@pytest.fixture
def seat_ids(db, show):
    return [s.id for s in service.list_seats(db, show.id)]
