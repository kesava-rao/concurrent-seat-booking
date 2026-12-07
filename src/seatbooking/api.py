"""HTTP API. Thin layer: validate input, call service.py, map errors to status codes."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import service
from .db import SessionLocal, init_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(title="Concurrent Seat Booking", lifespan=lifespan)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@app.exception_handler(service.BookingError)
def booking_error(_, exc: service.BookingError):
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


class ShowIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    starts_at: datetime
    rows: int = Field(ge=1, le=26)
    seats_per_row: int = Field(ge=1, le=100)


class HoldIn(BaseModel):
    seat_ids: list[int] = Field(min_length=1, max_length=10)


class ConfirmIn(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)


@app.post("/shows", status_code=201)
def create_show(body: ShowIn, db=Depends(get_db)):
    show = service.create_show(db, body.name, body.starts_at, body.rows, body.seats_per_row)
    return {"id": show.id, "name": show.name}


@app.get("/shows/{show_id}/seats")
def seats(show_id: int, db=Depends(get_db)):
    return [
        {"id": s.id, "seat": f"{s.row_label}{s.number}", "status": s.status}
        for s in service.list_seats(db, show_id)
    ]


@app.post("/shows/{show_id}/holds", status_code=201)
def hold(
    show_id: int,
    body: HoldIn,
    strategy: str = Query("atomic", pattern="^(naive|pessimistic|atomic)$"),
    db=Depends(get_db),
):
    r = service.hold_seats(db, show_id, body.seat_ids, strategy)
    return {"hold_token": r.hold_token, "seat_ids": r.seat_ids, "expires_at": r.expires_at}


@app.post("/holds/{hold_token}/confirm", status_code=201)
def confirm(
    hold_token: str,
    body: ConfirmIn,
    idempotency_key: str = Header(..., min_length=8, max_length=64),
    db=Depends(get_db),
):
    b = service.confirm_hold(db, hold_token, body.user_id, idempotency_key)
    return {"booking_id": b.id, "show_id": b.show_id, "user_id": b.user_id}


@app.delete("/holds/{hold_token}")
def release(hold_token: str, db=Depends(get_db)):
    return {"released": service.release_hold(db, hold_token)}


@app.get("/bookings/{booking_id}")
def booking(booking_id: int, db=Depends(get_db)):
    b, seat_ids = service.get_booking(db, booking_id)
    return {"booking_id": b.id, "show_id": b.show_id, "user_id": b.user_id, "seat_ids": seat_ids}


@app.get("/health")
def health():
    return {"ok": True}
