"""AuthMiddleware — inner middleware that enforces a logged-in session.

Runs after SessionMiddleware has populated request.session. Unauthenticated
requests to protected paths are redirected to /login (HTML) or 401 (API/JSON).
"""
from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse

# Paths reachable without a session.
_PUBLIC_PREFIXES = ("/login", "/logout", "/static", "/health", "/favicon")


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if any(path.startswith(p) for p in _PUBLIC_PREFIXES):
            return await call_next(request)

        if request.session.get("user_id") is None:
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Not authenticated"}, status_code=401)
            return RedirectResponse(url="/login", status_code=302)

        return await call_next(request)
