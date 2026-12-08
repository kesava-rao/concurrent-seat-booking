"""Settings, read from environment variables so Docker, tests and CI can each set their own."""

from __future__ import annotations

import os
import secrets


def _bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(int(default))).lower() in ("1", "true", "yes")


DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql+psycopg://seats:seats@localhost:5433/seats")
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6380/0")

# JWT. With no JWT_SECRET set, a random one is made per process: tokens then stop working
# after a restart, which is safe for local runs. Production must set JWT_SECRET.
JWT_SECRET = os.environ.get("JWT_SECRET") or secrets.token_urlsafe(32)
JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_MINUTES = int(os.environ.get("ACCESS_TOKEN_MINUTES", "30"))

# Booking rules
HOLD_MINUTES = int(os.environ.get("HOLD_MINUTES", "5"))
MAX_SEATS_PER_USER_PER_SHOW = int(os.environ.get("MAX_SEATS_PER_USER_PER_SHOW", "10"))

# Redis-backed protections. Both fail open: if Redis is down, requests are allowed and
# PostgreSQL still guarantees correctness.
SEATMAP_CACHE = _bool("SEATMAP_CACHE", True)
SEATMAP_CACHE_TTL = int(os.environ.get("SEATMAP_CACHE_TTL", "30"))
HOLD_RATE_LIMIT = int(os.environ.get("HOLD_RATE_LIMIT", "5"))        # hold attempts per user ...
HOLD_RATE_WINDOW = int(os.environ.get("HOLD_RATE_WINDOW", "10"))     # ... per this many seconds
LOGIN_RATE_LIMIT = int(os.environ.get("LOGIN_RATE_LIMIT", "10"))     # failed-or-not logins per username per minute

# The naive (buggy) strategy exists to demonstrate the race. Off unless asked for.
ALLOW_NAIVE = _bool("ALLOW_NAIVE", False)

# Optional admin account created at startup (used by docker-compose for the demo).
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")

DB_POOL_SIZE = int(os.environ.get("DB_POOL_SIZE", "50"))
DB_MAX_OVERFLOW = int(os.environ.get("DB_MAX_OVERFLOW", "50"))
