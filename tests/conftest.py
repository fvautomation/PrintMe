"""Shared fixtures for HTTP-level tests.

STORAGE_DIR must be set before core.config is imported, because Settings is
built at import time and cached with lru_cache. pytest imports conftest before
test modules, so this is the earliest safe place.
"""
from __future__ import annotations

import os
import tempfile

os.environ.setdefault("STORAGE_DIR", tempfile.mkdtemp(prefix="printme-tests-"))
os.environ.setdefault("SECRET_KEY", "test-secret-key")
# TestClient talks to the app over plain http://testserver (see
# starlette.testclient) — with the Secure-by-default cookie (core/config.py)
# a real browser would refuse to send it back, and so would httpx's
# cookiejar, breaking every fixture below that logs in and reuses the client.
# This is exactly the "local plain-HTTP dev" case session_https_only's
# docstring calls out, which is what the whole test suite is.
os.environ.setdefault("SESSION_HTTPS_ONLY", "false")

import pytest  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from auth.throttle import throttle  # noqa: E402
from core.database import Base, SessionLocal, engine  # noqa: E402
import auth.models            # noqa: E402,F401
import printers.models        # noqa: E402,F401
import files.models           # noqa: E402,F401
import jobs.models            # noqa: E402,F401
import logs.models            # noqa: E402,F401
import queue_requests.models  # noqa: E402,F401
from auth import service as auth_service  # noqa: E402
from main import app  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_login_throttle():
    """auth.throttle.throttle is a process-wide singleton (deliberately, so
    state survives across requests) — without this, failed-login tests would
    leak counters into each other, and enough of them sharing TestClient's
    fixed "testclient" IP could eventually 429 an unrelated test's login."""
    throttle.reset()
    yield
    throttle.reset()


@pytest.fixture
def app_db():
    """Fresh schema on the real engine — middleware uses SessionLocal directly,
    so it cannot be swapped via dependency_overrides."""
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield
    Base.metadata.drop_all(engine)


@pytest.fixture
def client(app_db):
    # No `with`: entering the context runs lifespan, which would start MQTT
    # clients, the job monitor and go2rtc.
    return TestClient(app)


@pytest.fixture
def client_as(app_db):
    """Log in as a freshly created user with the given role.

    The id and name are attached to the returned client, not to the factory, so
    a test can hold two clients at once (e.g. two requesters) without the
    second overwriting the first's identity.
    """
    def _login(role: str, username: str | None = None, password: str = "pw"):
        name = username or f"user-{role}"
        with SessionLocal() as db:
            user = auth_service.create_user(db, name, password, role=role)
            user_id = user.id
        c = TestClient(app)
        resp = c.post("/login", data={"username": name, "password": password},
                      follow_redirects=False)
        assert resp.status_code == 302, resp.text
        c.user_id = user_id
        c.username = name
        return c
    return _login
