"""Compare the three hold strategies under concurrent load.

Each round creates a fresh 100-seat show, then fires USERS requests at the same
instant. Every user asks for 2 adjacent seats chosen from a small "hot" block
near the front, so many requests overlap (this is what a popular show looks like).

Measured per strategy:
- oversold seats: seats that more than one user was told they hold (must be 0)
- successful holds, conflicts (409s)
- p50 / p95 latency and throughput

Run:  python scripts/benchmark.py [--users 100] [--rounds 5]
"""

from __future__ import annotations

import argparse
import random
import statistics
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import os  # noqa: E402

# reset_db() drops every table, so the benchmark gets its own database, never the app's.
os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://seats:seats@localhost:5433/seats_bench")
os.environ.setdefault("REDIS_URL", "redis://localhost:6380/14")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from seatbooking import service  # noqa: E402
from seatbooking.demo import bot_user_ids  # noqa: E402
from seatbooking.db import create_database_if_missing  # noqa: E402

create_database_if_missing(os.environ["DATABASE_URL"])
from seatbooking.db import SessionLocal, reset_db  # noqa: E402


def run_round(strategy: str, users: int, hot: int, rng: random.Random):
    db = SessionLocal()
    user_ids = bot_user_ids(db, users)
    show = service.create_show(db, "bench", datetime(2026, 12, 1, tzinfo=timezone.utc), 10, 10)
    seat_ids = [s.id for s in service.list_seats(db, show.id)][:hot]
    db.close()

    requests = []
    for _ in range(users):
        start = rng.randrange(0, hot - 1)
        requests.append(seat_ids[start : start + 2])

    barrier = threading.Barrier(users)

    def worker(k):
        seats = requests[k]
        db = SessionLocal()
        try:
            barrier.wait()
            t0 = time.perf_counter()
            try:
                r = service.hold_seats(db, show.id, seats, user_ids[k], strategy)
                return ("ok", r.seat_ids, time.perf_counter() - t0)
            except service.SeatsUnavailable:
                return ("conflict", None, time.perf_counter() - t0)
            except service.LimitReached:
                return ("limit", None, time.perf_counter() - t0)
        finally:
            db.close()

    t_start = time.perf_counter()
    with ThreadPoolExecutor(users) as pool:
        results = list(pool.map(worker, range(users)))
    wall = time.perf_counter() - t_start

    claims = Counter(s for kind, seats, _ in results if kind == "ok" for s in seats)
    return {
        "ok": sum(1 for r in results if r[0] == "ok"),
        "conflict": sum(1 for r in results if r[0] == "conflict"),
        "oversold": sum(1 for c in claims.values() if c > 1),
        "latencies": [r[2] for r in results],
        "wall": wall,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=100)
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--hot", type=int, default=20, help="size of the contested seat block")
    args = ap.parse_args()

    reset_db()
    rng = random.Random(42)
    rows = []
    for strategy in service.STRATEGIES:
        agg = {"ok": 0, "conflict": 0, "oversold": 0, "latencies": [], "wall": 0.0}
        for _ in range(args.rounds):
            r = run_round(strategy, args.users, args.hot, rng)
            for k in ("ok", "conflict", "oversold", "wall"):
                agg[k] += r[k]
            agg["latencies"] += r["latencies"]
        lat = sorted(agg["latencies"])
        rows.append(
            (
                strategy,
                agg["oversold"],
                agg["ok"],
                agg["conflict"],
                statistics.median(lat) * 1000,
                lat[int(len(lat) * 0.95) - 1] * 1000,
                args.users * args.rounds / agg["wall"],
            )
        )

    print(f"\n{args.users} concurrent users x {args.rounds} rounds, 2 seats each from a {args.hot}-seat hot block\n")
    print("| Strategy | Oversold seats | Successful holds | Conflicts (409) | p50 ms | p95 ms | Requests/s |")
    print("|---|---|---|---|---|---|---|")
    for s, over, ok, conf, p50, p95, rps in rows:
        print(f"| {s} | {over} | {ok} | {conf} | {p50:.1f} | {p95:.1f} | {rps:.0f} |")


if __name__ == "__main__":
    main()
