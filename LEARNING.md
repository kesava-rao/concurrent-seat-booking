# Learning notes: Concurrent Seat Booking

Read this before an interview. Each section is a question you may be asked.

## 1. What is a race condition here?

Two requests run "check, then act" at the same time:

```
User A: SELECT seat 5 -> available
User B: SELECT seat 5 -> available
User A: UPDATE seat 5 -> held by A
User B: UPDATE seat 5 -> held by B   (A's hold is silently overwritten)
```

Both users were told "you got it". The `naive` strategy does exactly this. Running `pytest -s` prints how many users won one seat (30 of 40 in my run). In the rush demo, one seat had 6 "winners".

## 2. Why doesn't a transaction fix it on its own?

PostgreSQL's default isolation level is **READ COMMITTED**. Each statement sees data committed before that statement started. A plain `SELECT` takes no lock, so two transactions can both read "available". A transaction gives atomicity (all or nothing), not mutual exclusion.

## 3. Fix 1: pessimistic locking (`SELECT ... FOR UPDATE`)

`FOR UPDATE` locks the selected rows until the transaction ends. B's `SELECT` waits for A to commit, then reads the new value ("held") and fails cleanly.

- **Why `ORDER BY id`?** Suppose A wants seats 1 and 2 and B wants seats 2 and 1. If each locks its first seat and then waits for the other's, that's a deadlock. Locking in the same order for everyone makes that impossible.
- Cost: requests for the same seat queue up behind each other.

## 4. Fix 2: atomic conditional update

```sql
UPDATE seats SET status='held', hold_token=:t, held_until=:exp
WHERE show_id=:show AND id IN (:ids)
  AND (status='available' OR (status='held' AND held_until < now()))
RETURNING id;
```

The check and the write are one statement. If B's UPDATE has to wait for A's row lock, PostgreSQL re-evaluates the `WHERE` clause after A commits. The seat is now "held", so B's update matches 0 rows. Compare the returned row count with the number of seats requested. If they differ, roll back (all or nothing).

## 5. Which one is better?

On my benchmarks, both oversold 0 seats, and pessimistic was faster both in-process (132 vs 103 requests/s) and over HTTP (p50 1.22 s vs 1.54 s). The atomic version needs fewer round trips when it succeeds, but when it partly fails, it rolls back and runs an extra query to report which seats were taken. The honest answer is "measure it", and I did.

Optimistic locking (a `version` column, update only if the version is unchanged, retry on failure) is a third option. It works well when conflicts are rare, and badly for a hot show where nearly everyone conflicts.

## 6. What is idempotency and why is it on confirm?

A phone on a bad network sends "confirm", the response is lost, and the app retries. Without protection, that could create two bookings or a confusing error. The client sends an `Idempotency-Key`. The server stores it on the booking with a `UNIQUE` constraint, and a retry with the same key returns the existing booking. The test fires 20 simultaneous retries and checks that exactly one booking exists.

## 7. Why holds that expire?

Seats shouldn't stay locked forever because someone closed the tab. `held_until` is checked inside the same query that takes seats, so an expired hold is simply treated as free (lazy expiry). There's no cron job to fail.

The table still says "held" until someone takes the seat, so the seat map works out the status when it's served: held + `held_until` in the past is shown as free. The first version showed those seats as taken.

## 8. Data model: events, showtimes, seats

`events` (what: a movie, concert or play) → `shows` (when: one showtime, `UNIQUE (event_id, starts_at)`) → `seats` (one row per seat per showtime) → `bookings` + `booking_seats`.

Seats belong to a *showtime*, not to the event or the hall, so seat A1 at 6 PM and A1 at 9 PM are different rows and never conflict. Locks and races are therefore per showtime too, and that's what makes "partition by show" a natural way to scale. I moved the live demo database to this model with a SQL migration (create `events`, fill `event_id`, drop the old `name` column) and kept every booking. In a real project that would be an Alembic migration.

## 8b. Defence in depth

`booking_seats.seat_id` is `UNIQUE`. Even if the application logic had a bug, the database would refuse to attach one seat to two bookings.

## 9. How does login work? (JWT + bcrypt)

- **Register:** the password is hashed with **bcrypt** and only the hash is stored. bcrypt is slow on purpose (~0.3 s here) and salts every hash, so a leaked table can't be reversed with lookup tables, and guessing is expensive.
- **Login** (`POST /auth/token`): check the password against the hash, then return a **JWT**: `header.payload.signature`, where the payload is `{"sub": user id, "exp": expiry, ...}` and the signature is HMAC-SHA256 with the server's secret.
- **Every request** sends `Authorization: Bearer <JWT>`. The server re-computes the signature and checks `exp`. No session table is needed, and any worker can check any token.
- **Pitfalls I handled:**
  - Pin the algorithm (`algorithms=["HS256"]`), or a token saying `"alg": "none"` might be accepted. There's a test.
  - Unknown usernames still run a bcrypt check, so response time doesn't reveal which usernames exist.
  - The payload is *encoded*, not encrypted, so anyone can read it. Put nothing secret in it.
- **What JWTs can't do:** you can't revoke one before it expires. That's why it's short (30 min). Real systems add refresh tokens and a deny-list.
- **Authorization vs authentication:** login proves who you are. The ownership checks (only the holder can confirm, `404` for someone else's booking) decide what you may do.

## 10. Why Redis, and what for exactly?

The interview answer: **"Redis makes it faster and harder to abuse. PostgreSQL decides who gets the seat."**

1. **Seat-map cache.** During a sale everyone refreshes the map; it's the busiest read. Measured: cache off 98 req/s with 2,141 database queries, cache on 244 req/s with 25 queries.
2. **Rate limits.** At most 5 hold attempts per user per 10 s, and 10 logins per username per minute. Fixed-window counter: `INCR rl:hold:{user}:{window}` plus `EXPIRE`. Over the limit returns `429` with `Retry-After`.

**Fail open:** if Redis is down, skip the cache and allow requests. The system gets slower, but bookings stay correct. After an error, Redis is skipped for 5 s, so each request doesn't wait for a timeout (a tiny circuit breaker).

Why not use Redis locks for the seats themselves? Then two systems would have to agree, and a Redis restart or failover could lose a lock while PostgreSQL still thinks the seat is free. One source of truth is simpler and provably correct.

## 11. Cache invalidation: the versioned-key trick

The naive way: on a write, `DELETE seatmap:5`. The race:

```
Reader: cache miss, reads the DB (old data) ............ SET seatmap:5 = old data
Writer:                       commits, DELETE seatmap:5
```

The reader puts old data back *after* the delete, and it stays until the TTL.

My way: `seatmap:ver:5` is a counter. A writer commits first, then runs `INCR`. A reader gets the version first, then `seatmap:5:{ver}`. The slow reader stores old data under the *old* version, which nobody asks for any more. A test does exactly this interleaving.

Expiry is computed when serving, so the cached copy can say "held until 10:05" and at 10:06 it's shown as free, with no invalidation needed.

## 12. Cache stampede (single flight)

When the version changes, *every* reader misses at the same moment. With 50 clients, that meant 306 database queries for 16 changes, so the cache barely helped during a busy sale. The fix:

```
miss -> SET seatmap:5:{ver}:lock NX PX 2000
   got the lock -> load from DB, store it, delete the lock
   didn't       -> wait 10 ms, check the cache again (up to ~250 ms), else load it yourself
```

Result: 25 queries for 18 changes. The "else load it yourself" matters: if the lock holder crashes, others don't hang.

## 13. The per-person seat cap and advisory locks

Rule: at most 10 seats held or booked per person per show. The trap: "count my seats, then insert" is the *same race* as the naive hold. Twenty parallel requests from one user all count 0 and all pass.

Fix: `SELECT pg_advisory_xact_lock(user_id, show_id)` at the start of the transaction. An advisory lock is a lock on a number you choose, not a row. Requests with the same (user, show) take turns; different users never block each other. It's released automatically at commit or rollback. The test sends 20 parallel requests for 2 seats each with a cap of 10: exactly 5 succeed.

I used the same tool for app startup: 4 workers each ran `CREATE TABLE`, two collided, and one crashed. Wrapping `create_all` in an advisory lock fixed it. (In production, migrations run once before the app starts, for example with Alembic.)

## 14. Debugging stories from the load test (good interview material)

1. **My load generator was the bottleneck.** The first HTTP numbers were ~50 req/s, even on an endpoint that does nothing. Throughput *fell* as concurrency rose, even for a bare hello-world app. The cause was httpx's async connection pool, which slows down past ~10 concurrent requests. Switching the load test to aiohttp fixed it. Lesson: before trusting a load test, test the load tester on a trivial endpoint.
2. **I was measuring the wrong server.** Another app on my laptop was listening on `127.0.0.1:8000`, while Docker listened on the same port on all addresses. Requests to `127.0.0.1` went to the other app. Lesson: check what's on the port (`netstat -ano`, or look at `/openapi.json`'s title). The API now uses 8010.
3. **`localhost` on Windows** tries IPv6 (`::1`) first, which added ~1 s per new connection. Use `127.0.0.1` in scripts.
4. **FastAPI's `jsonable_encoder`** walked all 500 seats on every cached response. Returning `JSONResponse` directly gave 60% more throughput.

## 15. How would you scale it?

- Put a waiting room or queue in front of hot shows, so the database sees a steady rate instead of a spike.
- Partition by show, since different shows never conflict.
- Read replicas for the seat map once the cache isn't enough. Holds must still go to the primary.
- Push seat changes over WebSockets or server-sent events instead of polling.

## Files

- [src/seatbooking/service.py](src/seatbooking/service.py): booking logic, the three strategies, the seat cap
- [src/seatbooking/auth.py](src/seatbooking/auth.py): bcrypt and JWT
- [src/seatbooking/cache.py](src/seatbooking/cache.py): Redis cache (versioned keys, single flight) and rate limits
- [src/seatbooking/db.py](src/seatbooking/db.py): tables and constraints
- [src/seatbooking/api.py](src/seatbooking/api.py): HTTP endpoints and who may call them
- [src/seatbooking/demo.py](src/seatbooking/demo.py): the rush simulation
- [src/seatbooking/static/index.html](src/seatbooking/static/index.html): the seat-map page
- [tests/](tests/): races, auth, cache, flow
- [scripts/benchmark.py](scripts/benchmark.py) (in-process) and [scripts/load_test.py](scripts/load_test.py) (over HTTP)
