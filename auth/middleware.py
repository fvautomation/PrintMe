"""AuthMiddleware — inner middleware that enforces a logged-in session + roles.

Runs after SessionMiddleware has populated request.session. Unauthenticated
requests to protected paths are redirected to /login (HTML) or 401 (API/JSON).
A *requester* (least-privileged role, #12) is confined to the request-submission
surface; everything else is staff-only.
"""
from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse

from auth.models import REQUESTER

# Paths reachable without a session.
_PUBLIC_PREFIXES = ("/login", "/logout", "/auth/microsoft", "/static",
                    "/health", "/favicon")

# Paths a logged-in requester is allowed to reach. Everything else is staff-only.
_REQUESTER_PREFIXES = ("/requests", "/api/requests", "/api/parts", "/logout")


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if any(path.startswith(p) for p in _PUBLIC_PREFIXES):
            return await call_next(request)

        if request.session.get("user_id") is None:
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Not authenticated"}, status_code=401)
            return RedirectResponse(url="/login", status_code=302)

        # Role gate: requesters may only use the request-submission surface.
        if request.session.get("role") == REQUESTER:
            if not any(path.startswith(p) for p in _REQUESTER_PREFIXES):
                if path.startswith("/api/"):
                    return JSONResponse({"detail": "Not authorized"}, status_code=403)
                return RedirectResponse(url="/requests", status_code=302)

        return await call_next(request)
