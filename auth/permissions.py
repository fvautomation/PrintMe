"""Role hierarchy and the dependencies that enforce it.

Authorization lives here and ONLY here. Middleware answers "who are you";
these dependencies answer "may you do this". Keeping role rules out of
middleware is deliberate — a prefix table parallel to the routes is what let a
requester write to /api/parts (see the design doc).
"""
from __future__ import annotations

from fastapi import HTTPException, Request

from auth.models import ADMIN, OPERATOR, REQUESTER, VIEWER

# Ascending authority — a role's index IS its privilege level.
ROLE_ORDER: tuple[str, ...] = (REQUESTER, VIEWER, OPERATOR, ADMIN)


def role_at_least(role: str | None, minimum: str) -> bool:
    """True when `role` carries at least `minimum`'s authority.

    An unknown or missing role grants nothing rather than raising: a typo or a
    stale value in the users table must fail closed, not error out or slip
    through.
    """
    if minimum not in ROLE_ORDER:
        raise ValueError(f"Unknown minimum role {minimum!r}")
    if role not in ROLE_ORDER:
        return False
    return ROLE_ORDER.index(role) >= ROLE_ORDER.index(minimum)


def require_role(minimum: str):
    """Build a dependency that 403s unless the caller's live role suffices.

    Reads the role that AuthMiddleware resolved from the DB onto
    request.state — never from the session cookie, which goes stale.
    """
    if minimum not in ROLE_ORDER:
        raise ValueError(f"Unknown minimum role {minimum!r}")

    def _dependency(request: Request) -> str:
        role = getattr(request.state, "role", None)
        if not role_at_least(role, minimum):
            raise HTTPException(403, "Not authorized")
        return role

    # Tag it so tests/test_route_gating.py can recognise a gated route by
    # attribute instead of by function identity.
    _dependency.__printme_min_role__ = minimum
    _dependency.__name__ = f"require_{minimum}"
    return _dependency


require_requester = require_role(REQUESTER)   # "any authenticated user"
require_viewer = require_role(VIEWER)
require_operator = require_role(OPERATOR)
require_admin = require_role(ADMIN)
