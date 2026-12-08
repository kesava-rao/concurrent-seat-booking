"""Load test over real HTTP against the running stack (docker compose up -d --build).

Unlike scripts/benchmark.py (which calls the Python functions directly), every request here
goes through uvicorn, JWT checks, Redis and PostgreSQL, the same path a real user takes.

Phase "holds": N logged-in users send a hold request at the same instant, each for 2 adjacent
seats from a 20-seat hot block, for every strategy. Counts oversold seats from the API's own
201 responses (a seat in two successful responses is oversold).

Phase "reads": C clients refresh the seat map as fast as they can for D seconds while one
user keeps holding and releasing a seat (so the cache keeps getting invalidated, like a live
sale). Reports requests/s, latency, and how many times PostgreSQL was actually asked for the
seat map. Run it once as is, and once with the cache off to compare:
    SEATMAP_CACHE=0 docker compose up -d api      (then put it back with: docker compose up -d api)

Usage:
    python scripts/load_test.py --phase all --users 100 --rounds 5
    python scripts/load_test.py --phase reads --clients 50 --seconds 15 --label "cache off"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import time
from collections import Counter
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "loadtest-pass-1"


def pct(values, p):
    v = sorted(values)
    return v[max(0, int(round(p / 100 * len(v))) - 1)] * 1000 if v else 0.0


class Client:
    """Small wrapper over aiohttp. (The first version used httpx; its async connection pool
    slowed down so much past ~10 concurrent requests that it measured itself, not the API.)"""

    def __init__(self, base: str, conns: int):
        self.s = aiohttp.ClientSession(base, connector=aiohttp.TCPConnector(limit=conns),
                                       timeout=aiohttp.ClientTimeout(total=60))

    async def req(self, method, path, **kw):
        async with self.s.request(method, path, **kw) as r:
            body = await r.json() if r.content_type == "application/json" else None
            return r.status, body, r.headers

    async def close(self):
        await self.s.close()


async def token(c: Client, user: str, password: str) -> dict:
    code, body, _ = await c.req("POST", "/auth/token", data={"username": user, "password": password})
    assert code == 200, body
    return {"Authorization": f"Bearer {body['access_token']}"}


async def ensure_users(c: Client, n: int) -> list[dict]:
    sem = asyncio.Semaphore(8)

    async def one(i):
        name = f"load-{i:03d}"
        async with sem:
            code, body, _ = await c.req("POST", "/auth/register", json={"username": name, "password": PASSWORD})
            assert code in (201, 409), body   # 409: exists from an earlier run
            return await token(c, name, PASSWORD)

    return await asyncio.gather(*(one(i) for i in range(n)))


async def new_show(c, admin, rows=10, per_row=10) -> tuple[int, list[int]]:
    code, body, _ = await c.req("POST", "/shows", headers=admin, json={
        "name": f"load {time.time():.0f}", "starts_at": "2026-12-31T19:00:00Z", "rows": rows, "seats_per_row": per_row})
    assert code == 201, body
    sid = body["id"]
    _, seats, _ = await c.req("GET", f"/shows/{sid}/seats")
    return sid, [s["id"] for s in seats]


async def phase_holds(c, admin, users, rounds, hot, rng, rate_window) -> list[dict]:
    rows = []
    for n_strategy, strategy in enumerate(("naive", "pessimistic", "atomic")):
        if n_strategy:
            # Each user sends `rounds` holds per strategy; wait out the per-user rate-limit
            # window so the next strategy isn't measured against 429s from the previous one.
            await asyncio.sleep(rate_window + 1)
        codes, lat, oversold, wall = Counter(), [], 0, 0.0
        for _ in range(rounds):
            sid, seat_ids = await new_show(c, admin)
            block = seat_ids[:hot]
            wants = [block[i:i + 2] for i in (rng.randrange(0, hot - 1) for _ in users)]
            go = asyncio.Event()

            async def one(h, seats):
                await go.wait()
                t0 = time.perf_counter()
                code, body, _ = await c.req("POST", f"/shows/{sid}/holds?strategy={strategy}",
                                            json={"seat_ids": seats}, headers=h)
                return code, (body["seat_ids"] if code == 201 else None), time.perf_counter() - t0

            tasks = [asyncio.create_task(one(h, w)) for h, w in zip(users, wants)]
            await asyncio.sleep(0.2)            # let every task reach the starting line
            t0 = time.perf_counter()
            go.set()
            results = await asyncio.gather(*tasks)
            wall += time.perf_counter() - t0
            claims = Counter(s for code, ids, _ in results if code == 201 for s in ids)
            oversold += sum(1 for n in claims.values() if n > 1)
            codes.update(code for code, _, _ in results)
            lat += [t for _, _, t in results]
        n = len(users) * rounds
        rows.append({"strategy": strategy, "oversold": oversold, "ok": codes[201], "conflict": codes[409],
                     "other": n - codes[201] - codes[409], "p50": pct(lat, 50), "p95": pct(lat, 95),
                     "rps": n / wall})
        print(f"  {strategy}: {dict(codes)}")
    return rows


async def phase_reads(c, admin, writer, clients, seconds) -> dict:
    sid, seat_ids = await new_show(c, admin, 20, 25)    # 500 seats, a mid-size hall
    await c.req("POST", "/admin/stats/reset", headers=admin)
    stop = time.perf_counter() + seconds
    lat, hits, errors, writes = [], Counter(), 0, 0

    async def reader():
        nonlocal errors
        while time.perf_counter() < stop:
            t0 = time.perf_counter()
            code, _, headers = await c.req("GET", f"/shows/{sid}/seats")
            if code != 200:
                errors += 1
                continue
            lat.append(time.perf_counter() - t0)
            hits[headers.get("X-Cache")] += 1

    async def write_loop():
        nonlocal writes
        seat = seat_ids[-1]
        while time.perf_counter() < stop:
            code, body, _ = await c.req("POST", f"/shows/{sid}/holds", json={"seat_ids": [seat]}, headers=writer)
            if code == 201:
                await c.req("DELETE", f"/holds/{body['hold_token']}", headers=writer)
                writes += 2
            await asyncio.sleep(2.0)    # under the hold rate limit (5 per 10 s)

    t0 = time.perf_counter()
    await asyncio.gather(write_loop(), *(reader() for _ in range(clients)))
    wall = time.perf_counter() - t0
    _, st, _ = await c.req("GET", "/admin/stats", headers=admin)
    return {"requests": len(lat), "rps": len(lat) / wall, "p50": pct(lat, 50), "p95": pct(lat, 95),
            "errors": errors, "cache_hits": hits["HIT"], "db_reads": st.get("seatmap_db_reads"),
            "seat_changes": writes, "cache_setting": st.get("seatmap_cache")}


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8010")   # not "localhost": on Windows it tries IPv6 first
    ap.add_argument("--rate-window", type=int, default=10, help="the API's HOLD_RATE_WINDOW in seconds")
    ap.add_argument("--phase", choices=["holds", "reads", "all"], default="all")
    ap.add_argument("--users", type=int, default=100)
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--hot", type=int, default=20)
    ap.add_argument("--clients", type=int, default=50)
    ap.add_argument("--seconds", type=int, default=15)
    ap.add_argument("--label", default="")
    ap.add_argument("--admin", default="admin")
    ap.add_argument("--admin-password", default="admin-demo-pass")
    args = ap.parse_args()

    c = Client(args.url, max(args.users, args.clients) + 10)
    try:
        admin = await token(c, args.admin, args.admin_password)
        out = {"label": args.label}
        if args.phase in ("holds", "all"):
            print(f"registering/logging in {args.users} users ...")
            users = await ensure_users(c, args.users)
            print("hold race ...")
            out["holds"] = await phase_holds(c, admin, users, args.rounds, args.hot, random.Random(42), args.rate_window)
            print(f"\n{args.users} users at once x {args.rounds} rounds, 2 seats each from a {args.hot}-seat block, over HTTP\n")
            print("| Strategy | Oversold seats | Holds granted | 409 taken | Other | p50 ms | p95 ms | Requests/s |")
            print("|---|---|---|---|---|---|---|---|")
            for r in out["holds"]:
                print(f"| {r['strategy']} | {r['oversold']} | {r['ok']} | {r['conflict']} | {r['other']} | "
                      f"{r['p50']:.0f} | {r['p95']:.0f} | {r['rps']:.0f} |")
        if args.phase in ("reads", "all"):
            writer = (await ensure_users(c, 1))[0]
            print(f"\nseat-map reads: {args.clients} clients for {args.seconds}s ...")
            r = await phase_reads(c, admin, writer, args.clients, args.seconds)
            out["reads"] = r
            print(f"| {args.label or ('cache on' if r['cache_setting'] else 'cache off')} | {r['rps']:.0f} req/s | "
                  f"p50 {r['p50']:.0f} ms | p95 {r['p95']:.0f} ms | {r['requests']} reads -> {r['db_reads']} DB queries | "
                  f"{r['seat_changes']} seat changes | errors {r['errors']} |")
        runs = ROOT / "docs" / "load_test_runs.jsonl"
        runs.parent.mkdir(exist_ok=True)
        with open(runs, "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M"), **{k: v for k, v in vars(args).items() if "password" not in k}, **out}) + "\n")
    finally:
        await c.close()


if __name__ == "__main__":
    asyncio.run(main())
