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

Both users were told "you got it". The `naive` strategy does exactly this. Running `pytest -s` prints how many users won one seat (30 of 40 in my run).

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

On my benchmark, both oversold 0 seats, and pessimistic was faster (300 vs 223 requests/s). The atomic version needs fewer round trips when it succeeds, but when it partly fails, it rolls back and runs an extra query to report which seats were taken. The honest answer is "measure it", and I did.

Optimistic locking (a `version` column, update only if the version is unchanged, retry on failure) is a third option. It works well when conflicts are rare, and badly for a hot show where nearly everyone conflicts.

## 6. What is idempotency and why is it on confirm?

A phone on a bad network sends "confirm", the response is lost, and the app retries. Without protection, that could create two bookings or a confusing error. The client sends an `Idempotency-Key`. The server stores it on the booking with a `UNIQUE` constraint, and a retry with the same key returns the existing booking. The test fires 20 simultaneous retries and checks that exactly one booking exists.

## 7. Why holds that expire?

Seats shouldn't stay locked forever because someone closed the tab. `held_until` is checked inside the same query that takes seats, so an expired hold is simply treated as free (lazy expiry). There's no cron job to fail.

## 8. Defence in depth

`booking_seats.seat_id` is `UNIQUE`. Even if the application logic had a bug, the database would refuse to attach one seat to two bookings.

## 9. How would you scale it?

- Put a waiting room or queue in front of hot shows, so the database sees a steady rate instead of a spike.
- Partition by show, since different shows never conflict.
- A Redis lock (`SET seat:5 user NX PX 300000`) is fast for holds, but the database must stay the source of truth for bookings.

## Files

- [src/seatbooking/service.py](src/seatbooking/service.py): all booking logic and the three strategies
- [src/seatbooking/db.py](src/seatbooking/db.py): tables and constraints
- [src/seatbooking/api.py](src/seatbooking/api.py): HTTP endpoints
- [tests/test_concurrency.py](tests/test_concurrency.py): the race tests
- [scripts/benchmark.py](scripts/benchmark.py): strategy comparison
