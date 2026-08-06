"""Request context for log records, and capture of unhandled exceptions.

A stored error is only useful if it says *what was being done*. Threading a
request object down through every service and helper to reach a logging call is
not worth it, so the request is put in a ContextVar instead and read back by
logs.capture when a record arrives.
"""
from __future__ import annotations

import logging
from contextvars import ContextVar

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

logger = logging.getLogger(__name__)

_request_ctx: ContextVar[dict | None] = ContextVar("printme_request_ctx",
                                                  default=None)

_MAX_PATH = 300
_MAX_UA = 300


def current_context() -> dict:
    """Method/path/username of the request being served, or {} outside one."""
    return _request_ctx.get() or {}


def mark_captured(exc: BaseException) -> None:
    """Remember that this exception has already been logged with its context."""
    try:
        exc.__printme_logged__ = True   # type: ignore[attr-defined]
    except Exception:       # noqa: BLE001 — exotic exceptions can refuse attrs
        pass


def already_captured(exc: BaseException | None) -> bool:
    return bool(getattr(exc, "__printme_logged__", False))


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Innermost middleware: tags records, and logs what would otherwise be a
    bare 500 in uvicorn's output.

    It is added *first* in main.py, which makes it the innermost layer — by the
    time it runs, AuthMiddleware has already resolved request.state.username,
    so the context can name the user. The trade-off is that a crash in an outer
    middleware (session decoding, say) is outside this scope; that one still
    reaches the log through uvicorn's own handler, just without the context.
    """

    async def dispatch(self, request: Request, call_next):
        token = _request_ctx.set({
            "method": request.method,
            "path": request.url.path[:_MAX_PATH],
            "username": getattr(request.state, "username", None),
            "user_agent": (request.headers.get("user-agent") or "")[:_MAX_UA] or None,
        })
        try:
            return await call_next(request)
        except Exception as exc:
            # Log first, mark second. Our own record is emitted (and captured)
            # by this call while the flag is still unset; uvicorn's "Exception
            # in ASGI application" for the same exception arrives after the
            # flag is set and is dropped by logs.capture, so one crash is one
            # row — the one that knows which request caused it.
            logger.exception("Unhandled error serving %s %s",
                             request.method, request.url.path)
            mark_captured(exc)
            raise
        finally:
            _request_ctx.reset(token)
