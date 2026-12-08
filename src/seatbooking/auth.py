"""Accounts and login: bcrypt password hashes and short-lived JWT access tokens.

Flow:
  POST /auth/register  {username, password}       -> creates the user (password stored as a bcrypt hash)
  POST /auth/token     form: username, password    -> {"access_token": "<JWT>", "token_type": "bearer"}
  Every protected call: header  Authorization: Bearer <JWT>

The JWT is signed (HS256) with JWT_SECRET and carries the user id ("sub") and an expiry ("exp").
The server checks the signature and the expiry on every request; it keeps no session table.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import config
from .db import User
from .errors import BookingError

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{3,32}$")


class AuthError(BookingError):
    status_code = 401


class Forbidden(BookingError):
    status_code = 403


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def check_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), hashed.encode())
    except ValueError:  # malformed hash, or a password over bcrypt's 72-byte limit
        return False


# A real hash of a random password, checked when the username doesn't exist, so a wrong
# username takes as long as a wrong password and usernames can't be discovered by timing.
_DUMMY_HASH = hash_password("timing-equaliser-not-a-real-password")


def validate_new_password(password: str) -> None:
    if len(password) < 8:
        raise BookingError("password must be at least 8 characters")
    if len(password.encode()) > 72:
        raise BookingError("password must be at most 72 bytes (bcrypt limit)")


def register(db: Session, username: str, password: str, is_admin: bool = False) -> User:
    if not USERNAME_RE.match(username):
        raise BookingError("username: 3-32 letters, digits, '_', '.' or '-'")
    validate_new_password(password)
    user = User(username=username.lower(), password_hash=hash_password(password), is_admin=is_admin)
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        err = BookingError("username already taken")
        err.status_code = 409
        raise err from None
    return user


def authenticate(db: Session, username: str, password: str) -> User:
    user = db.scalar(select(User).where(User.username == username.lower()))
    if user is None:
        check_password(password, _DUMMY_HASH)
        raise AuthError("wrong username or password")
    if not check_password(password, user.password_hash):
        raise AuthError("wrong username or password")
    return user


def create_access_token(user: User, minutes: int | None = None) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user.id),
        "name": user.username,
        "admin": user.is_admin,
        "iat": now,
        "exp": now + timedelta(minutes=minutes if minutes is not None else config.ACCESS_TOKEN_MINUTES),
    }
    return jwt.encode(payload, config.JWT_SECRET, algorithm=config.JWT_ALGORITHM)


def user_from_token(db: Session, token: str) -> User:
    try:
        # algorithms is a fixed list: a token that says "alg": "none" or anything else is rejected.
        payload = jwt.decode(token, config.JWT_SECRET, algorithms=[config.JWT_ALGORITHM],
                             options={"require": ["exp", "sub"]})
    except jwt.ExpiredSignatureError:
        raise AuthError("token expired, log in again") from None
    except jwt.InvalidTokenError:
        raise AuthError("invalid token") from None
    user = db.get(User, int(payload["sub"]))
    if user is None:  # account deleted after the token was issued
        raise AuthError("invalid token")
    return user


def ensure_admin(db: Session, username: str | None, password: str | None) -> None:
    """Create the admin account from settings if it doesn't exist yet (demo convenience)."""
    if not username or not password:
        return
    if db.scalar(select(User).where(User.username == username.lower())) is None:
        try:
            register(db, username, password, is_admin=True)
        except BookingError:
            pass  # another worker created it at the same moment
