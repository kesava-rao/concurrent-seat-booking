"""HTTP API. Thin layer: check who is calling, validate input, call service.py, map errors to status codes."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, Header, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import text

from . import auth, cache, config, demo, service
from .db import SessionLocal, User, init_db

STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    db = SessionLocal()
    try:
        auth.ensure_admin(db, config.ADMIN_USERNAME, config.ADMIN_PASSWORD)
    finally:
        db.close()
    yield


app = FastAPI(title="Concurrent Seat Booking", lifespan=lifespan,
              description="Seat booking that stays correct when many people click the same seat at once. "
                          "Use **Authorize** with a registered username and password to call protected endpoints.")
app.mount("/static", StaticFiles(directory=STATIC), name="static")

oauth2 = OAuth2PasswordBearer(tokenUrl="/auth/token", auto_error=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def optional_user(token: str | None = Depends(oauth2), db=Depends(get_db)) -> User | None:
    return auth.user_from_token(db, token) if token else None


def current_user(token: str | None = Depends(oauth2), db=Depends(get_db)) -> User:
    if not token:
        raise auth.AuthError("log in first: send Authorization: Bearer <token>")
    return auth.user_from_token(db, token)


def admin_user(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise auth.Forbidden("admin only")
    return user


@app.exception_handler(service.BookingError)
def booking_error(_, exc: service.BookingError):
    headers = {}
    if exc.status_code == 401:
        headers["WWW-Authenticate"] = "Bearer"
    if isinstance(exc, cache.RateLimited):
        headers["Retry-After"] = str(exc.retry_after)
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)}, headers=headers)


# ---------------------------------------------------------------- schemas

class RegisterIn(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=8, max_length=72)


class ShowIn(BaseModel):
    name: str = Field(min_length=1, max_length=200, description="Event title; an existing title gets another showtime")
    starts_at: datetime
    rows: int = Field(ge=1, le=26)
    seats_per_row: int = Field(ge=1, le=100)


class HoldIn(BaseModel):
    seat_ids: list[int] = Field(min_length=1, max_length=10)


class SimulateIn(BaseModel):
    buyers: int = Field(100, ge=2, le=200)
    strategy: str = Field("atomic", pattern="^(naive|pessimistic|atomic)$")
    hot_seats: int = Field(20, ge=2, le=100)


# ---------------------------------------------------------------- pages and health

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/health")
def health(db=Depends(get_db)):
    db.execute(text("select 1"))
    return {"ok": True, "redis": "up" if cache.is_up() else "down (running without cache and rate limits)"}


# ---------------------------------------------------------------- auth

@app.post("/auth/register", status_code=201)
def register(body: RegisterIn, db=Depends(get_db)):
    user = auth.register(db, body.username, body.password)
    return {"id": user.id, "username": user.username}


@app.post("/auth/token")
def login(form: OAuth2PasswordRequestForm = Depends(), db=Depends(get_db)):
    cache.check_login_rate(form.username)
    user = auth.authenticate(db, form.username, form.password)
    return {"access_token": auth.create_access_token(user), "token_type": "bearer",
            "expires_in": config.ACCESS_TOKEN_MINUTES * 60, "username": user.username, "is_admin": user.is_admin}


@app.get("/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "username": user.username, "is_admin": user.is_admin}


@app.get("/me/bookings")
def my_bookings(user: User = Depends(current_user), db=Depends(get_db)):
    return service.list_bookings(db, user.id)


# ---------------------------------------------------------------- shows and seats

@app.get("/events")
def events(db=Depends(get_db)):
    """Events (movies, concerts, plays) with their showtimes."""
    return service.list_events(db)


@app.get("/shows")
def shows(db=Depends(get_db)):
    """Every showtime, in time order."""
    return service.list_shows(db)


@app.post("/shows", status_code=201)
def create_show(body: ShowIn, _: User = Depends(admin_user), db=Depends(get_db)):
    show = service.create_show(db, body.name, body.starts_at, body.rows, body.seats_per_row)
    return {"id": show.id, "event_id": show.event_id, "name": show.name, "starts_at": show.starts_at}


@app.get("/shows/{show_id}/seats")
def seats(show_id: int, user: User | None = Depends(optional_user), db=Depends(get_db)):
    rows, source = service.seat_map(db, show_id, user.id if user else None)
    # JSONResponse directly: returning the list would make FastAPI run jsonable_encoder over
    # every value of every seat first, which was most of the time spent on a cache hit.
    return JSONResponse(rows, headers={"X-Cache": "HIT" if source == "cache" else "MISS",
                                       "Cache-Control": "no-store"})


@app.post("/shows/{show_id}/holds", status_code=201)
def hold(
    show_id: int,
    body: HoldIn,
    strategy: str = Query("atomic", pattern="^(naive|pessimistic|atomic)$"),
    user: User = Depends(current_user),
    db=Depends(get_db),
):
    if strategy == "naive" and not config.ALLOW_NAIVE:
        raise service.BookingError("the naive strategy is a demo of the race condition and is turned off")
    cache.check_hold_rate(user.id)
    r = service.hold_seats(db, show_id, body.seat_ids, user.id, strategy)
    return {"hold_token": r.hold_token, "seat_ids": r.seat_ids, "expires_at": r.expires_at}


@app.post("/holds/{hold_token}/confirm", status_code=201)
def confirm(
    hold_token: str,
    idempotency_key: str = Header(..., min_length=8, max_length=64),
    user: User = Depends(current_user),
    db=Depends(get_db),
):
    b = service.confirm_hold(db, hold_token, user.id, idempotency_key)
    return {"booking_id": b.id, "show_id": b.show_id}


@app.delete("/holds/{hold_token}")
def release(hold_token: str, user: User = Depends(current_user), db=Depends(get_db)):
    return {"released": service.release_hold(db, hold_token, user.id)}


@app.get("/bookings/{booking_id}")
def booking(booking_id: int, user: User = Depends(current_user), db=Depends(get_db)):
    b, seats_ = service.get_booking(db, booking_id, user.id, user.is_admin)
    return {"booking_id": b.id, "show_id": b.show_id, "seats": seats_, "booked_at": b.created_at}


# ---------------------------------------------------------------- admin

@app.post("/admin/shows/{show_id}/simulate")
def simulate(show_id: int, body: SimulateIn, _: User = Depends(admin_user)):
    """Fire N simulated buyers at the same instant, each wanting 2 adjacent seats from the
    first `hot_seats` free seats. Shows on the seat map what each strategy does under a rush."""
    if body.strategy == "naive" and not config.ALLOW_NAIVE:
        raise service.BookingError("the naive strategy is turned off (ALLOW_NAIVE=0)")
    return demo.rush(show_id, body.buyers, body.strategy, body.hot_seats)


@app.get("/admin/stats")
def stats(_: User = Depends(admin_user)):
    return cache.stats()


@app.post("/admin/stats/reset")
def stats_reset(_: User = Depends(admin_user)):
    cache.reset_stats()
    return cache.stats()
