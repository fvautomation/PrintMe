"""SecurityHeadersMiddleware — a handful of defensive response headers that
are safe to set unconditionally on every response, regardless of route.

Deliberately NOT included: Content-Security-Policy. Every page template in
templates/ uses inline <script> blocks, so a meaningful CSP would require a
template refactor to move that JS into static files and add nonces/hashes;
shipping `script-src 'unsafe-inline'` instead would satisfy a scanner without
providing any real protection. Add a real CSP only alongside that refactor,
not before it.
"""
from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        return response
