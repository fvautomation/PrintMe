"""Session cookie Secure flag (#1): defaults to True, and https_only=True
actually produces a `Secure` cookie attribute rather than just being a
config value nobody wires up.
"""
from __future__ import annotations

from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from auth.session import ClockTolerantSessionMiddleware
from core.config import Settings


def test_session_https_only_defaults_to_true():
    """The whole point of #1: ship Secure-by-default, not opt-in."""
    assert Settings.model_fields["session_https_only"].default is True


def _app_with_session(https_only: bool) -> Starlette:
    async def set_session(request):
        request.session["x"] = 1
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/set", set_session)])
    app.add_middleware(ClockTolerantSessionMiddleware, secret_key="k",
                       https_only=https_only)
    return app


def test_https_only_true_sets_the_secure_cookie_attribute():
    c = TestClient(_app_with_session(True))
    r = c.get("/set")
    assert "secure" in r.headers.get("set-cookie", "").lower()


def test_https_only_false_omits_the_secure_cookie_attribute():
    """This is the local plain-HTTP dev escape hatch — must still work."""
    c = TestClient(_app_with_session(False))
    r = c.get("/set")
    assert "secure" not in r.headers.get("set-cookie", "").lower()
