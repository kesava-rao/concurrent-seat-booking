# Concurrent Seat Booking System

A seat-booking backend for shows, built to answer one question: **when 100 people click the same seat at the same moment, how do you make sure exactly one of them gets it?**

**Stack:** Python, FastAPI, PostgreSQL 16, SQLAlchemy 2.0, Docker Compose, pytest

## How booking works

1. **Hold:** the user picks seats and gets a `hold_token` valid for 5 minutes, like a cart.
2. **Confirm:** the user confirms the hold with an `Idempotency-Key` header and gets a booking.
3. A hold that is neither confirmed nor released expires, and its seats become available again. Expired holds are reclaimed lazily, inside the same query that takes free seats, so no background job is needed.

| Method | Path | What it does |
|---|---|---|
| POST | `/shows` | Create a show with a grid of seats |
| GET | `/shows/{id}/seats` | Seat map with status |
| POST | `/shows/{id}/holds?strategy=atomic` | Hold seats, all or nothing |
| POST | `/holds/{token}/confirm` | Confirm a hold (`Idempotency-Key` header required) |
| DELETE | `/holds/{token}` | Release a hold |
| GET | `/bookings/{id}` | Booking details |

## Three ways to hold a seat

The hold step is implemented three ways so they can be compared ([service.py](src/seatbooking/service.py)):

- **naive:** `SELECT` the seats, check them in Python, then `UPDATE`. Two requests can both read "available" before either writes. This is the bug.
- **pessimistic:** `SELECT ... FOR UPDATE ORDER BY id`. Rows are locked before checking, and the fixed lock order prevents deadlocks.
- **atomic:** one conditional `UPDATE ... WHERE status = 'available' ... RETURNING id`. PostgreSQL re-checks the `WHERE` clause after waiting for a row lock, so only one request can match each seat. If it gets fewer seats than requested, it rolls back (all or nothing).

## Results

`python scripts/benchmark.py`: 100 concurrent users × 5 rounds. Each user requests 2 adjacent seats from a 20-seat "hot" block, so requests overlap heavily. PostgreSQL 16 ran in Docker on a Windows 11 laptop.

| Strategy | Oversold seats | Successful holds | Conflicts (409) | p50 ms | p95 ms | Requests/s |
|---|---|---|---|---|---|---|
| naive | **93** | 246 | 254 | 247.9 | 1324.1 | 43 |
| pessimistic | **0** | 42 | 458 | 227.1 | 284.1 | 300 |
| atomic | **0** | 43 | 457 | 318.0 | 384.5 | 223 |

- The naive strategy handed out 246 holds when at most 50 are possible (5 rounds × 10 pairs), so 93 seats were sold to more than one person. In the test suite, it let **30 of 40 users** win the same single seat.
- Both safe strategies oversold **0** seats.
- On this setup, pessimistic locking was faster than the atomic `UPDATE`. One likely reason: when the atomic version loses part of a multi-seat request, it rolls back and runs a second query to explain which seats failed. These numbers come from one machine with Python threads as clients, so treat them as a comparison between strategies, not as production throughput.

## Correctness guarantees and tests

20 tests ([tests/](tests/)), all run against real PostgreSQL:

- Exactly **one winner** when 40 threads race for one seat (pessimistic and atomic).
- Overlapping 3-seat requests from 40 threads never give one seat to two users, and no seat is left held by a token nobody received.
- 20 concurrent retries of the same confirm with the same idempotency key create **exactly one booking**.
- All-or-nothing holds, hold expiry and reclaim, release, booked seats can't be re-held, seats from another show are rejected, and the full HTTP flow end to end.
- Database-level safety net: `booking_seats.seat_id` is `UNIQUE`, so even an application bug cannot attach one seat to two bookings.

## Run it

```bash
docker compose up -d --build            # API on :8000, Postgres on :5433
# API docs: http://localhost:8000/docs

python -m venv .venv && .venv/Scripts/pip install -r requirements.txt
.venv/Scripts/python -m pytest -q       # needs the db container running
.venv/Scripts/python scripts/benchmark.py --users 100 --rounds 5
```

## Limits and what I'd do next

- **No authentication.** `user_id` is passed in the request body. A real system would take it from a login token.
- **One database.** Every hold goes through one PostgreSQL primary. At ticket-sale scale, the next steps are a queue or waiting room in front of hot shows, and partitioning seats by show.
- **Lazy expiry.** Expired holds look "held" in the seat map until someone tries to take the seat. A small cleanup job, or computing status at read time, would fix the display.
- **Payments are not modelled.** Confirm stands in for "payment succeeded". In practice, the hold would be extended while payment runs, and confirmed by the payment webhook.
