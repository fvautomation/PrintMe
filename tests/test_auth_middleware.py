"""AuthMiddleware: authentication only, with the role read live from the DB."""
from __future__ import annotations

import base64
from unittest.mock import AsyncMock

from auth.models import OPERATOR, VIEWER, User
from core.database import SessionLocal


def test_unauthenticated_html_redirects_to_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login"


def test_unauthenticated_api_gets_401(client):
    assert client.get("/api/printers").status_code == 401


def test_health_is_public(client):
    assert client.get("/health").status_code == 200


def test_disabled_account_is_treated_as_unauthenticated(client_as):
    """Middleware decides this on its own — no role gate involved."""
    c = client_as(OPERATOR)
    assert c.get("/api/jobs").status_code == 200

    with SessionLocal() as db:
        db.get(User, c.user_id).is_active = False
        db.commit()

    assert c.get("/api/jobs").status_code == 401


def test_deleted_account_is_treated_as_unauthenticated(client_as):
    c = client_as(OPERATOR)
    with SessionLocal() as db:
        db.delete(db.get(User, c.user_id))
        db.commit()
    assert c.get("/api/jobs").status_code == 401


def test_disabled_account_is_logged_out_of_pages_too(client_as):
    c = client_as(VIEWER)
    with SessionLocal() as db:
        db.get(User, c.user_id).is_active = False
        db.commit()
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login"


def test_request_state_carries_the_live_identity(client_as):
    """The nav renders from request.state, so it must be populated."""
    c = client_as(VIEWER, username="nav-probe")
    body = c.get("/requests").text
    assert "nav-probe" in body


def test_disabled_user_cannot_log_in_with_password(client_as, client):
    """I6: authenticate() used to ignore is_active, so login succeeded and set
    a session; AuthMiddleware then rejected the (still disabled) user on
    every following request and bounced it back to /login -- an infinite,
    unexplained loop rather than a clean rejection at the login form."""
    c = client_as(OPERATOR, username="disable-me")
    with SessionLocal() as db:
        db.get(User, c.user_id).is_active = False
        db.commit()

    r = client.post("/login", data={"username": "disable-me", "password": "pw"},
                    follow_redirects=False)
    assert r.status_code == 401
    # No session was ever established for the disabled account.
    assert client.get("/api/jobs").status_code == 401


def test_disabled_oauth_user_is_rejected_not_looped(client, monkeypatch):
    """Same bug, OAuth path: upsert_oauth_user used to hand back the existing
    (disabled) user with no is_active check, which the callback would then
    start a session for."""
    from auth import oauth as oauth_module
    from auth import service as auth_service

    with SessionLocal() as db:
        user = auth_service.upsert_oauth_user(db, sub="ms-disabled-1",
                                              email="d@corp.com", name="D")
        user.is_active = False
        db.commit()

    monkeypatch.setattr(oauth_module, "microsoft_configured", lambda: True)
    monkeypatch.setattr(
        oauth_module, "fetch_claims",
        AsyncMock(return_value={"sub": "ms-disabled-1", "email": "d@corp.com"}))

    r = client.get("/auth/microsoft/callback", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"].startswith("/login")
    assert "disabled" in r.headers["location"].lower()
    # No session was established -- a retry of any page must not loop, it
    # must land on /login same as any other unauthenticated request.
    assert client.get("/api/jobs").status_code == 401


def test_session_does_not_carry_the_role(client_as):
    """Only user_id belongs in the cookie; anything else goes stale."""
    c = client_as(VIEWER)
    raw = c.cookies.get("session") or ""
    assert raw, "expected a session cookie"
    payload = raw.split(".")[0]
    payload += "=" * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - unreadable is also fine
        decoded = ""
    assert "viewer" not in decoded and "role" not in decoded
