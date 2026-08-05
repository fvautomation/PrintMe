"""AuthMiddleware — authentication, and nothing else.

Runs after SessionMiddleware has populated request.session. It answers exactly
one question: who is making this request? The answer lands on request.state for
the authorization dependencies in auth/permissions.py to act on.

Role rules deliberately do NOT live here. The previous prefix table was a
parallel description of the routes that drifted out of sync with them — that is
how a requester ended up able to POST/PUT/DELETE /api/parts.
"""
from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse

from auth.models import User
from core.database import SessionLocal

# Paths reachable without a session.
_PUBLIC_PREFIXES = ("/login", "/logout", "/auth/microsoft", "/static",
                    "/health", "/favicon")


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        request.state.user_id = None
        request.state.role = None
        request.state.username = None

        path = request.url.path
        if any(path.startswith(p) for p in _PUBLIC_PREFIXES):
            return await call_next(request)

        user_id = request.session.get("user_id")
        if user_id is not None:
            # Read the role live: the DB is the source of truth, so a promotion
            # or a disable takes effect on the very next request.
            with SessionLocal() as db:
                user = db.get(User, user_id)
                if user is not None and user.is_active:
                    request.state.user_id = user.id
                    request.state.role = user.role
                    request.state.username = user.username

        if request.state.user_id is None:
            request.session.clear()
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Not authenticated"},
                                    status_code=401)
            return RedirectResponse(url="/login", status_code=302)

        return await call_next(request)
