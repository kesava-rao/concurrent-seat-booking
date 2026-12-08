"""The "rush" demo: many simulated buyers try to hold seats at the same instant.

Used by the admin button on the seat-map page. It calls service.hold_seats directly from
threads (no HTTP and no rate limit), with one database session per buyer, all released at
once by a barrier, the same way the concurrency tests do it.
"""

from __future__ import annotations

import random
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from . import service
from .db import SessionLocal, User

# "!" is not a valid bcrypt hash, so bot accounts can never log in.
_NO_LOGIN = "!"


def bot_user_ids(db, n: int) -> list[int]:
    names = [f"bot-{i:03d}" for i in range(1, n + 1)]
    db.execute(insert(User).values([{"username": u, "password_hash": _NO_LOGIN, "is_admin": False} for u in names])
               .on_conflict_do_nothing(index_elements=["username"]))
    db.commit()
    ids = dict(db.execute(select(User.username, User.id).where(User.username.in_(names))).all())
    return [ids[u] for u in names]


def rush(show_id: int, buyers: int, strategy: str, hot_seats: int, seed: int | None = None) -> dict:
    db = SessionLocal()
    try:
        users = bot_user_ids(db, buyers)
        seats, _ = service.seat_map(db, show_id)
    finally:
        db.close()
    free = [s["id"] for s in seats if s["status"] == "available"][:hot_seats]
    if len(free) < 2:
        raise service.BookingError("not enough free seats left for a rush")

    rng = random.Random(seed)
    wants = []
    for _ in range(buyers):
        i = rng.randrange(0, len(free) - 1)
        wants.append(free[i:i + 2])
    barrier = threading.Barrier(buyers)

    def buyer(k: int):
        s = SessionLocal()
        try:
            barrier.wait()
            r = service.hold_seats(s, show_id, wants[k], users[k], strategy)
            return "ok", r.seat_ids
        except service.SeatsUnavailable:
            return "conflict", None
        except service.BookingError as e:
            return "other", str(e)
        finally:
            s.close()

    t0 = time.perf_counter()
    with ThreadPoolExecutor(buyers) as pool:
        results = list(pool.map(buyer, range(buyers)))
    ms = (time.perf_counter() - t0) * 1000

    claims = Counter(seat for kind, seat_ids in results if kind == "ok" for seat in seat_ids)
    return {
        "strategy": strategy,
        "buyers": buyers,
        "contested_seats": len(free),
        "told_yes": sum(1 for k, _ in results if k == "ok"),
        "told_taken": sum(1 for k, _ in results if k == "conflict"),
        "other_errors": sum(1 for k, _ in results if k == "other"),
        # Seats that more than one buyer was told they now hold. Must be 0.
        "oversold_seats": sum(1 for c in claims.values() if c > 1),
        "max_winners_for_one_seat": max(claims.values(), default=0),
        "elapsed_ms": round(ms, 1),
    }
