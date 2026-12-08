# Concurrent Seat Booking System

A seat-booking backend for shows, built around one question: **when 100 people click the same seat at the same moment, how do you make sure exactly one of them gets it?**

**Stack:** Python, FastAPI, PostgreSQL 16, Redis 7, SQLAlchemy 2.0, JWT (PyJWT) + bcrypt, Docker Compose, pytest, GitHub Actions

![Seat map with a live hold](docs/hold.png)

![One movie, many showtimes](docs/showtimes.png)

## What it does

0. **Pick an event and a showtime.** An event (movie, concert, play) has many showtimes, and each showtime has its own seats. The same event can't be scheduled twice at the same moment (`409`).
1. **Log in.** Register, then log in for a JWT valid for 30 minutes. Passwords are stored only as bcrypt hashes.
2. **Pick seats** on a live seat map. It refreshes every 2 seconds and is served from Redis.
3. **Hold** up to 10 seats. They are yours for 5 minutes, like a cart, and nobody else can take them.
4. **Confirm** with an `Idempotency-Key`. A retried confirm (lost response, double click) returns the same booking and never creates a second one.
5. A hold that is neither confirmed nor released **expires**, and its seats become free again with no background job.

Only the person who made a hold can confirm or release it. Only admins can create shows.

| Log in (JWT) | Picking seats: blue = selected, green = yours, grey = booked |
|---|---|
| ![login](docs/login.png) | ![seat map](docs/seat-map.png) |

## Three ways to hold a seat, compared

The hold step is implemented three ways ([service.py](src/seatbooking/service.py)):

- **naive:** `SELECT` the seats, check them in Python, then `UPDATE`. Two requests can both read "available" before either writes. This is the bug, kept on purpose to measure it.
- **pessimistic:** `SELECT … FOR UPDATE ORDER BY id`. Rows are locked before checking, and locking in id order prevents deadlocks.
- **atomic:** one conditional `UPDATE … WHERE status = 'available' … RETURNING id`. PostgreSQL re-checks the `WHERE` clause after waiting for a row lock, so only one request matches each seat. If it gets fewer seats than requested, it rolls back (all or nothing).

| Naive: 14 seats sold to 2+ people, one seat to 9 | Atomic: 0 oversold, one winner per seat |
|---|---|
| ![naive rush](docs/rush-naive.png) | ![atomic rush](docs/rush-atomic.png) |

*The admin "Simulate a rush" button: 100 buyers at the same instant, each wanting 2 adjacent seats from the first 20 free seats.*

## Results

All numbers come from one Windows 11 laptop running the stack in Docker Desktop (4 API workers). Use them to compare strategies and settings, not as production throughput. Every run is logged in [docs/load_test_runs.jsonl](docs/load_test_runs.jsonl).

### Hold race over real HTTP ([scripts/load_test.py](scripts/load_test.py))

100 logged-in users send a hold at the same instant, 5 rounds. Each wants 2 adjacent seats from a 20-seat block, so at most 50 holds can succeed. Oversold seats are counted from the API's own `201` responses.

| Strategy | Oversold seats | Holds granted | Told "taken" (409) | p50 ms | p95 ms |
|---|---|---|---|---|---|
| naive | **26** | 59 | 441 | 1186 | 1344 |
| pessimistic | **0** | 43 | 457 | 1224 | 1458 |
| atomic | **0** | 42 | 458 | 1540 | 1763 |

The in-process benchmark ([scripts/benchmark.py](scripts/benchmark.py)) calls the service directly and removes HTTP from the timing. Same picture: naive oversold **89**, pessimistic and atomic **0**. Pessimistic was faster than atomic in both. When the atomic version loses part of a 2-seat request, it rolls back and runs a second query to report which seats were taken.

A single hold takes about 17 ms on its own. The ~1.2 s p50 above comes from all 100 requests arriving in one burst and queuing for 4 workers and the same 20 rows. That is the situation being tested.

### Seat-map cache (Redis)

50 clients refresh a 500-seat map as fast as they can for 20 s, while another user holds and releases a seat every 2 s (18 changes).

| | Requests/s | p50 ms | p95 ms | PostgreSQL queries for the map |
|---|---|---|---|---|
| Cache off | 98 | 201 | 1380 | 2,141 (one per request) |
| Cache on | **244** | **121** | **498** | **25** |

Two fixes were needed to get there, and both are measured in the run log:
- **Cache stampede.** After each change, all 50 clients missed at once and every one of them queried PostgreSQL: 306 queries for 16 changes. Now the first request to miss takes a short Redis lock and reloads the map while the others wait a few ms for its result (single flight): **25 queries for 18 changes**.
- **Response encoding.** Returning a list made FastAPI run `jsonable_encoder` over all 500 seats on every hit. Returning a `JSONResponse` directly raised cached reads from 131 to 209 req/s.

## How Redis is used, and why it can't break bookings

| Use | How |
|---|---|
| Seat-map cache | **Versioned keys.** A write commits to PostgreSQL, *then* increments `seatmap:ver:{show}`. Readers look up `seatmap:{show}:{ver}`. A slow reader holding old data can only store it under an old version nobody asks for, so it can't overwrite fresh data (the classic "delete on write" race). |
| Expired holds | Worked out when the map is *served*, so a cached map never shows a seat as held after its hold ran out. |
| Hold rate limit | At most 5 hold attempts per user per 10 s (`429` + `Retry-After`). Stops one script from hammering the hot rows. |
| Login rate limit | At most 10 login attempts per username per minute, against password guessing. |

**PostgreSQL alone decides who holds or owns a seat.** If Redis is down, the cache is skipped and the rate limits allow requests (fail open), and every booking guarantee still holds. A test stops Redis and runs the whole flow.

The **10-seats-per-person cap** is enforced in PostgreSQL, not Redis. A transaction-scoped advisory lock on (user, show) makes one user's parallel requests take turns, so 20 parallel requests can't all pass the count. It doesn't slow down other users.

## Security

- Passwords hashed with **bcrypt**. Login runs a dummy hash for unknown usernames, so a wrong username takes as long as a wrong password and usernames can't be found by timing.
- **JWT (HS256)**: signature and expiry checked on every request, and the algorithm is pinned so `alg: none` tokens are rejected. Tests cover expired, forged and unsigned tokens.
- **Ownership checks**: a leaked hold token is useless to anyone else. Someone else's booking returns `404`, not `403`, so ids can't be probed.
- The naive strategy is off unless `ALLOW_NAIVE=1` (on only in the demo compose file).
- The container runs as a non-root user.

## Tests

**48 tests** ([tests/](tests/)), all against real PostgreSQL and Redis, run in CI on every push ([.github/workflows/tests.yml](.github/workflows/tests.yml)):

- **Races:** exactly one winner when 40 threads fight for one seat. Overlapping 3-seat requests never share a seat. 20 simultaneous confirm retries create one booking. One user's 20 parallel requests can't beat the seat cap.
- **Auth:** register and login, duplicate names, wrong password looks like unknown user, expired, forged and unsigned tokens, admin-only endpoints, login rate limit.
- **Ownership:** another user can't confirm or release your hold or see your booking.
- **Cache:** miss then hit, every write invalidates, an expired hold shows free even from cache, a slow reader can't overwrite fresh data, single flight under 30 simultaneous misses, everything works with Redis down.
- **Showtimes:** one event with several showtimes, each with its own seats; a duplicate showtime is rejected.
- **Flow:** all-or-nothing holds, expiry and reclaim, release, booked seats can't be re-held, seats from another show are rejected.
- Database safety net: `booking_seats.seat_id` is `UNIQUE`, so even an application bug can't attach one seat to two bookings.

## Run it

```bash
docker compose up -d --build        # API + seat map on http://localhost:8010, Postgres :5433, Redis :6380
# Seat map: http://localhost:8010   (demo admin: admin / admin-demo-pass; set ADMIN_PASSWORD to change it)
# API docs: http://localhost:8010/docs   (use "Authorize" to log in)

python -m venv .venv && .venv/Scripts/pip install -r requirements-dev.txt
.venv/Scripts/python -m pytest -q                       # uses its own database, seats_test
.venv/Scripts/python scripts/benchmark.py               # in-process, own database, seats_bench
.venv/Scripts/python scripts/load_test.py --phase all   # over HTTP against the running stack
```

| Method | Path | Who | What it does |
|---|---|---|---|
| POST | `/auth/register` | anyone | Create an account |
| POST | `/auth/token` | anyone | Log in (form fields), returns a JWT |
| GET | `/me`, `/me/bookings` | user | Profile and bookings |
| GET | `/events` | anyone | Events with their showtimes and free-seat counts |
| GET | `/shows` | anyone | Every showtime, in time order |
| POST | `/shows` | admin | Add a showtime (an existing title gets another time; a new title creates the event) |
| GET | `/shows/{id}/seats` | anyone | Seat map (`X-Cache: HIT/MISS`; marks your own seats when logged in) |
| POST | `/shows/{id}/holds?strategy=atomic` | user | Hold seats, all or nothing |
| POST | `/holds/{token}/confirm` | holder | Confirm (`Idempotency-Key` header required) |
| DELETE | `/holds/{token}` | holder | Release a hold |
| GET | `/bookings/{id}` | owner/admin | Booking details |
| POST | `/admin/shows/{id}/simulate` | admin | The rush demo |

## Limits and what I'd do next

- **One database.** Every hold goes through one PostgreSQL primary. At real ticket-sale scale, the next steps are a waiting room or queue in front of hot shows, and partitioning by show (different shows never conflict).
- **No refresh tokens or logout.** An access token is valid until it expires (30 min). A real system would add short access tokens, refresh tokens and a revocation list.
- **Payments are not modelled.** Confirm stands in for "payment succeeded". In practice the hold is extended while payment runs and confirmed by the payment provider's webhook.
- **The page polls every 2 s.** Server-sent events or WebSockets would push changes instead, and the cache keeps polling cheap in the meantime.
- **Fixed-window rate limits** allow a burst of up to 2× the limit across a window boundary. A sliding window or token bucket is stricter.
- **The numbers come from one laptop.** The load generator and the server share the same machine.
