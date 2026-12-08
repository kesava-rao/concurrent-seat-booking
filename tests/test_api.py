"""HTTP level: login, JWT checks, who may do what, cache headers, rate limits, the demo endpoint."""

from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi.testclient import TestClient

from seatbooking import auth, config
from seatbooking.api import app


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def login(client, username, password):
    r = client.post("/auth/token", data={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture
def admin(client, make_account):
    make_account("boss", "admin-pass-123", is_admin=True)
    return login(client, "boss", "admin-pass-123")


@pytest.fixture
def show_id(client, admin):
    r = client.post("/shows", headers=admin,
                    json={"name": "Concert", "starts_at": "2026-12-20T19:00:00Z", "rows": 3, "seats_per_row": 4})
    assert r.status_code == 201
    return r.json()["id"]


def register_and_login(client, name, password="password-123"):
    assert client.post("/auth/register", json={"username": name, "password": password}).status_code == 201
    return login(client, name, password)


# ---------------------------------------------------------------- accounts and tokens

def test_register_login_me(client):
    h = register_and_login(client, "Priya")
    me = client.get("/me", headers=h).json()
    assert me["username"] == "priya" and me["is_admin"] is False


def test_register_rejects_duplicates_and_weak_input(client):
    register_and_login(client, "rahul")
    assert client.post("/auth/register", json={"username": "RAHUL", "password": "password-123"}).status_code == 409
    assert client.post("/auth/register", json={"username": "x", "password": "password-123"}).status_code == 422
    assert client.post("/auth/register", json={"username": "short", "password": "1234567"}).status_code == 422
    assert client.post("/auth/register", json={"username": "bad name!", "password": "password-123"}).status_code == 400


def test_wrong_password_and_unknown_user_look_the_same(client, make_account):
    make_account("alice", "correct-horse-1")
    a = client.post("/auth/token", data={"username": "alice", "password": "wrong-pass-1"})
    b = client.post("/auth/token", data={"username": "nobody", "password": "wrong-pass-1"})
    assert a.status_code == b.status_code == 401
    assert a.json() == b.json()


def test_password_is_stored_hashed(db, make_account):
    u = make_account("carol", "correct-horse-1")
    assert u.password_hash.startswith("$2") and "correct-horse-1" not in u.password_hash


def test_protected_endpoints_need_a_valid_token(client, show_id, db, make_account):
    body = {"seat_ids": [1]}
    assert client.post(f"/shows/{show_id}/holds", json=body).status_code == 401
    assert client.post(f"/shows/{show_id}/holds", json=body,
                       headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401

    user = make_account("dave", "correct-horse-1")
    expired = auth.create_access_token(user, minutes=-1)
    r = client.post(f"/shows/{show_id}/holds", json=body, headers={"Authorization": f"Bearer {expired}"})
    assert r.status_code == 401 and "expired" in r.json()["detail"]

    forged = jwt.encode({"sub": str(user.id), "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
                        "some-other-secret-0123456789-0123456789", algorithm="HS256")
    assert client.post(f"/shows/{show_id}/holds", json=body,
                       headers={"Authorization": f"Bearer {forged}"}).status_code == 401

    unsigned = jwt.encode({"sub": str(user.id), "exp": 9999999999}, None, algorithm="none")
    assert client.post(f"/shows/{show_id}/holds", json=body,
                       headers={"Authorization": f"Bearer {unsigned}"}).status_code == 401


def test_only_admins_create_shows_and_run_demos(client, show_id):
    h = register_and_login(client, "eve")
    body = {"name": "X", "starts_at": "2026-12-20T19:00:00Z", "rows": 1, "seats_per_row": 1}
    assert client.post("/shows", json=body, headers=h).status_code == 403
    assert client.post(f"/admin/shows/{show_id}/simulate", json={}, headers=h).status_code == 403
    assert client.get("/admin/stats", headers=h).status_code == 403


def test_login_rate_limit(client, make_account, monkeypatch):
    monkeypatch.setattr(config, "LOGIN_RATE_LIMIT", 3)
    make_account("frank", "correct-horse-1")
    codes = [client.post("/auth/token", data={"username": "frank", "password": "guess-0000"}).status_code
             for _ in range(4)]
    assert codes == [401, 401, 401, 429]


# ---------------------------------------------------------------- booking over HTTP

def test_full_booking_flow(client, show_id):
    priya, rahul = register_and_login(client, "priya"), register_and_login(client, "rahul")

    seats = client.get(f"/shows/{show_id}/seats").json()
    assert len(seats) == 12 and seats[0]["seat"] == "A1"
    ids = [seats[0]["id"], seats[1]["id"]]

    hold = client.post(f"/shows/{show_id}/holds", json={"seat_ids": ids}, headers=priya)
    assert hold.status_code == 201
    assert client.post(f"/shows/{show_id}/holds", json={"seat_ids": ids}, headers=rahul).status_code == 409

    view = client.get(f"/shows/{show_id}/seats", headers=priya).json()
    assert view[0]["status"] == "held" and view[0]["mine"] is True
    assert client.get(f"/shows/{show_id}/seats", headers=rahul).json()[0]["mine"] is False

    token = hold.json()["hold_token"]
    # Rahul learns the token somehow: he still can't confirm or release Priya's hold.
    assert client.post(f"/holds/{token}/confirm", headers={**rahul, "Idempotency-Key": "rahul-key-1"}).status_code == 409
    assert client.delete(f"/holds/{token}", headers=rahul).status_code == 409

    key = {**priya, "Idempotency-Key": "priya-key-1"}
    r1 = client.post(f"/holds/{token}/confirm", headers=key)
    r2 = client.post(f"/holds/{token}/confirm", headers=key)
    assert r1.status_code == r2.status_code == 201
    assert r1.json()["booking_id"] == r2.json()["booking_id"]

    bid = r1.json()["booking_id"]
    assert [s["seat"] for s in client.get(f"/bookings/{bid}", headers=priya).json()["seats"]] == ["A1", "A2"]
    assert client.get(f"/bookings/{bid}", headers=rahul).status_code == 404
    assert client.get("/me/bookings", headers=priya).json()[0]["seats"] == ["A1", "A2"]
    assert client.post(f"/holds/{token}/confirm", headers=priya).status_code == 422   # missing Idempotency-Key
    assert client.get("/shows/9999/seats").status_code == 404


def test_seat_map_cache_header(client, show_id):
    assert client.get(f"/shows/{show_id}/seats").headers["X-Cache"] == "MISS"
    assert client.get(f"/shows/{show_id}/seats").headers["X-Cache"] == "HIT"


def test_hold_rate_limit_returns_429_with_retry_after(client, show_id, monkeypatch):
    monkeypatch.setattr(config, "HOLD_RATE_LIMIT", 2)
    monkeypatch.setattr(config, "HOLD_RATE_WINDOW", 60)
    h = register_and_login(client, "grace")
    codes = [client.post(f"/shows/{show_id}/holds", json={"seat_ids": [999]}, headers=h) for _ in range(3)]
    assert [c.status_code for c in codes] == [404, 404, 429]
    assert int(codes[2].headers["Retry-After"]) > 0


def test_naive_strategy_can_be_switched_off(client, show_id, monkeypatch):
    monkeypatch.setattr(config, "ALLOW_NAIVE", False)
    h = register_and_login(client, "heidi")
    seat = client.get(f"/shows/{show_id}/seats").json()[0]["id"]
    r = client.post(f"/shows/{show_id}/holds?strategy=naive", json={"seat_ids": [seat]}, headers=h)
    assert r.status_code == 400


@pytest.mark.parametrize("strategy", ["pessimistic", "atomic"])
def test_rush_demo_never_oversells(client, admin, strategy):
    sid = client.post("/shows", headers=admin, json={"name": "Rush", "starts_at": "2026-12-20T19:00:00Z",
                                                     "rows": 5, "seats_per_row": 10}).json()["id"]
    r = client.post(f"/admin/shows/{sid}/simulate", headers=admin,
                    json={"buyers": 60, "strategy": strategy, "hot_seats": 12}).json()
    assert r["oversold_seats"] == 0 and r["told_yes"] >= 1
    assert r["told_yes"] + r["told_taken"] + r["other_errors"] == 60
    held = [s for s in client.get(f"/shows/{sid}/seats").json() if s["status"] == "held"]
    assert len(held) == 2 * r["told_yes"]
