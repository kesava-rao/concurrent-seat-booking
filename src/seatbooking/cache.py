"""Redis: seat-map cache and rate limits. Nothing here decides who gets a seat.

Rule for this file: Redis makes the system faster and harder to abuse, but PostgreSQL alone
decides who holds or books a seat. So every function here *fails open*: if Redis is down or
slow, the cache is skipped and rate limits allow the request. Bookings stay correct.

Seat-map cache (versioned keys)
-------------------------------
During a sale everyone keeps refreshing the seat map, so it is by far the most frequent read.
  seatmap:ver:{show}          a counter, incremented after every committed change to that show's seats
  seatmap:{show}:{ver}        the seat rows as JSON, cached under the version that was current

A reader takes the version first, then looks up that version's data. A writer commits to
PostgreSQL first and only then increments the version. So a slow reader that loaded old rows
can only store them under an old version number that nobody asks for any more; it cannot
overwrite fresh data. (The simpler "delete the key on write" design has exactly that race.)
Old versions expire on their own after SEATMAP_CACHE_TTL seconds.

When a change moves the version on, the first reader that misses takes a short lock and
reloads; the other readers wait a few milliseconds for its result instead of all querying
PostgreSQL at once (single flight, against a cache stampede).

Expired holds are worked out when the map is served (held + held_until in the past -> available),
not when it is cached, so a cached map never shows a seat as held after its hold ran out.

Rate limits (fixed window counters)
-----------------------------------
  rl:hold:{user}:{window}    INCR, expires with the window. Over the limit -> 429 + Retry-After.
  rl:login:{name}:{window}   same idea against password guessing.
"""

from __future__ import annotations

import json
import logging
import time

import redis

from . import config
from .errors import BookingError

log = logging.getLogger("seatbooking.cache")

_client: redis.Redis | None = None
_down_until = 0.0          # after an error, skip Redis for a few seconds instead of timing out on every call
_DOWN_SECONDS = 5.0


class RateLimited(BookingError):
    status_code = 429

    def __init__(self, message: str, retry_after: int):
        super().__init__(message)
        self.retry_after = retry_after


def client() -> redis.Redis | None:
    global _client
    if time.monotonic() < _down_until:
        return None
    if _client is None:
        _client = redis.Redis.from_url(config.REDIS_URL, socket_timeout=0.25, socket_connect_timeout=0.25,
                                       decode_responses=True)
    return _client


def _failed(e: Exception) -> None:
    global _down_until
    _down_until = time.monotonic() + _DOWN_SECONDS
    log.warning("redis unavailable, failing open for %.0fs: %s", _DOWN_SECONDS, e)


def reset_state() -> None:
    """For tests: forget a previous outage and reconnect with current settings."""
    global _client, _down_until
    _client, _down_until = None, 0.0


def is_up() -> bool:
    r = client()
    if r is None:
        return False
    try:
        return bool(r.ping())
    except redis.RedisError as e:
        _failed(e)
        return False


# ---------------------------------------------------------------- seat map cache

def get_seatmap(show_id: int, load):
    """Return the raw seat rows for a show, from cache when possible.

    load() reads the rows from PostgreSQL; it is called on a cache miss, when the cache is
    turned off, or when Redis is unavailable. Returns (rows, source) where source is
    "cache", "db" or "db (redis down)".
    """
    if not config.SEATMAP_CACHE:
        _count_db_read(show_id)
        return load(), "db"
    r = client()
    if r is None:
        return load(), "db (redis down)"
    try:
        ver = r.get(f"seatmap:ver:{show_id}") or "0"
        key = f"seatmap:{show_id}:{ver}"
        cached = r.get(key)
        if cached is not None:
            return json.loads(cached), "cache"
    except redis.RedisError as e:
        _failed(e)
        return load(), "db (redis down)"

    # Single flight: after a change, every client misses at the same moment. Without this,
    # each of them would query PostgreSQL for the same map (a "cache stampede"). The first
    # request takes a short lock and loads; the others wait briefly for its result.
    try:
        leader = r.set(f"{key}:lock", "1", nx=True, px=2000)
        if not leader:
            for _ in range(25):                       # up to ~250 ms
                time.sleep(0.01)
                cached = r.get(key)
                if cached is not None:
                    return json.loads(cached), "cache"
            # The leader is slow or died: load it ourselves rather than keep the user waiting.
    except redis.RedisError as e:
        _failed(e)
        return load(), "db (redis down)"

    rows = load()
    try:
        # nx: if another request already filled this version, keep theirs (same data).
        r.set(key, json.dumps(rows), ex=config.SEATMAP_CACHE_TTL, nx=True)
        r.incr("stats:seatmap:db_reads")
        if leader:
            r.delete(f"{key}:lock")
    except redis.RedisError as e:
        _failed(e)
    return rows, "db"


def invalidate_seatmap(show_id: int) -> None:
    """Call after the PostgreSQL transaction has committed, never before."""
    r = client()
    if r is None:
        return
    try:
        r.incr(f"seatmap:ver:{show_id}")
    except redis.RedisError as e:
        _failed(e)


def _count_db_read(show_id: int) -> None:
    r = client()
    if r is None:
        return
    try:
        r.incr("stats:seatmap:db_reads")
    except redis.RedisError as e:
        _failed(e)


def stats() -> dict:
    r = client()
    if r is None:
        return {"redis": "down"}
    try:
        return {"redis": "up", "seatmap_db_reads": int(r.get("stats:seatmap:db_reads") or 0),
                "seatmap_cache": config.SEATMAP_CACHE}
    except redis.RedisError as e:
        _failed(e)
        return {"redis": "down"}


def reset_stats() -> None:
    r = client()
    if r is not None:
        try:
            r.delete("stats:seatmap:db_reads")
        except redis.RedisError as e:
            _failed(e)


# ---------------------------------------------------------------- rate limits

def _limit(key_prefix: str, limit: int, window: int, message: str) -> None:
    if limit <= 0:
        return
    r = client()
    if r is None:
        return  # fail open
    now = int(time.time())
    bucket = now // window
    key = f"{key_prefix}:{bucket}"
    try:
        pipe = r.pipeline()
        pipe.incr(key)
        pipe.expire(key, window + 1)
        count = pipe.execute()[0]
    except redis.RedisError as e:
        _failed(e)
        return
    if count > limit:
        raise RateLimited(message, retry_after=(bucket + 1) * window - now)


def check_hold_rate(user_id: int) -> None:
    _limit(f"rl:hold:{user_id}", config.HOLD_RATE_LIMIT, config.HOLD_RATE_WINDOW,
           f"too many hold attempts: at most {config.HOLD_RATE_LIMIT} per {config.HOLD_RATE_WINDOW}s")


def check_login_rate(username: str) -> None:
    _limit(f"rl:login:{username.lower()}", config.LOGIN_RATE_LIMIT, 60,
           "too many login attempts for this username, try again in a minute")
