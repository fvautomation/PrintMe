"""POST /login (#4): the throttle is actually wired in, end to end.

tests/conftest.py resets the process-wide auth.throttle.throttle singleton
before/after every test, so these don't leak into each other.
"""
from __future__ import annotations

from starlette.testclient import TestClient

from auth import service as auth_service
from auth.throttle import MAX_FAILURES
from core.database import SessionLocal
from main import app


def _bad_login(c, username="nobody", password="wrong"):
    return c.post("/login", data={"username": username, "password": password},
                 follow_redirects=False)


def test_wrong_password_returns_401_below_threshold(client):
    r = _bad_login(client)
    assert r.status_code == 401
    assert "Invalid username or password" in r.text


def test_exceeding_the_threshold_returns_429_with_retry_after(client):
    for _ in range(MAX_FAILURES):
        r = _bad_login(client)
        assert r.status_code == 401
    r = _bad_login(client)
    assert r.status_code == 429
    assert "Retry-After" in r.headers
    assert int(r.headers["Retry-After"]) > 0
    assert "Too many attempts" in r.text


def test_block_message_does_not_reveal_whether_the_username_exists(app_db):
    """Same throttled response for a real username and a made-up one."""
    with SessionLocal() as db:
        auth_service.create_user(db, "real-user", "correct-password")

    c1 = TestClient(app, client=("10.0.0.1", 1))
    c2 = TestClient(app, client=("10.0.0.2", 2))
    for _ in range(MAX_FAILURES):
        _bad_login(c1, username="real-user")
    for _ in range(MAX_FAILURES):
        _bad_login(c2, username="totally-made-up")

    r1 = _bad_login(c1, username="real-user")
    r2 = _bad_login(c2, username="totally-made-up")
    assert r1.status_code == r2.status_code == 429
    # Strip the per-attempt Retry-After value; the rendered body must match.
    assert r1.text == r2.text


def test_a_blocked_username_does_not_block_a_different_username_or_ip(app_db):
    with SessionLocal() as db:
        auth_service.create_user(db, "victim", "correct-password")
        auth_service.create_user(db, "bystander", "correct-password")

    attacker = TestClient(app, client=("10.1.1.1", 1))
    bystander_client = TestClient(app, client=("10.1.1.2", 2))

    for _ in range(MAX_FAILURES):
        _bad_login(attacker, username="victim")
    assert _bad_login(attacker, username="victim").status_code == 429

    # Different username, different IP: unaffected.
    r = bystander_client.post(
        "/login", data={"username": "bystander", "password": "correct-password"},
        follow_redirects=False)
    assert r.status_code == 302


def test_successful_login_clears_the_username_counter(app_db):
    with SessionLocal() as db:
        auth_service.create_user(db, "flaky-typist", "correct-password")

    c = TestClient(app, client=("10.2.2.2", 1))
    for _ in range(MAX_FAILURES - 1):
        r = _bad_login(c, username="flaky-typist")
        assert r.status_code == 401

    r = c.post("/login",
              data={"username": "flaky-typist", "password": "correct-password"},
              follow_redirects=False)
    assert r.status_code == 302

    # A fresh client (different IP, so its own IP counter starts at 0) doing
    # one more near-threshold run of failures for the SAME username must not
    # be blocked. If the username counter had NOT been cleared by the login
    # above, it would already sit at MAX_FAILURES-1 and this loop's very
    # first attempt would push it over the threshold and 429 immediately.
    c2 = TestClient(app, client=("10.2.2.3", 1))
    for _ in range(MAX_FAILURES - 1):
        r = _bad_login(c2, username="flaky-typist")
        assert r.status_code == 401
