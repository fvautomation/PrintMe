"""Every route declares a minimum role, and the tiers behave as specified.

The guard test is the fail-closed mechanism: a new endpoint with no gate fails
the suite instead of silently shipping open.
"""
from __future__ import annotations

import pytest
from fastapi import routing as fastapi_routing
from fastapi.routing import APIRoute

from auth.models import ADMIN, OPERATOR, REQUESTER, VIEWER, User
from core.database import SessionLocal
from main import app

# Routes intentionally reachable without a session.
PUBLIC_PATHS = {
    "/health", "/login", "/logout", "/login/microsoft",
    "/auth/microsoft/callback", "/static", "/openapi.json", "/docs",
    "/docs/oauth2-redirect", "/redoc",
    # Browsers fetch /favicon.ico from the root before any session exists — on
    # the login page itself. It serves a static asset and reads nothing.
    "/favicon.ico",
}


def _min_role_of(route) -> str | None:
    for dep in route.dependant.dependencies:
        minimum = getattr(dep.call, "__printme_min_role__", None)
        if minimum is not None:
            return minimum
    return None


def _api_routes():
    # This FastAPI version (0.140+) wraps include_router()'d routers in a lazy
    # _IncludedRouter rather than flattening them into app.routes, so a plain
    # `isinstance(r, APIRoute)` walk over app.routes only sees routes declared
    # directly on `app` (e.g. /health, /). iter_route_contexts() is FastAPI's
    # own helper for recovering the full, effective route list (it's what
    # openapi generation walks) and each yielded context's .dependant is the
    # merged Dependant, so _min_role_of keeps working unchanged.
    return [ctx for ctx in fastapi_routing.iter_route_contexts(app.routes)
            if isinstance(ctx.original_route, APIRoute)]


def test_every_route_declares_a_minimum_role():
    ungated = [f"{sorted(r.methods)} {r.path}" for r in _api_routes()
               if r.path not in PUBLIC_PATHS and _min_role_of(r) is None]
    assert not ungated, (
        "These routes have no authorization dependency. Add one from "
        "auth.permissions, or add the path to PUBLIC_PATHS if it is "
        f"deliberately public:\n  " + "\n  ".join(ungated))


def test_public_paths_have_no_gate():
    """Guards against the allowlist drifting into a way to silence the check."""
    for r in _api_routes():
        if r.path in PUBLIC_PATHS:
            assert _min_role_of(r) is None, f"{r.path} is gated but allowlisted"


def test_route_walk_is_not_vacuous():
    """Guard the guard.

    Everything above depends on `_api_routes()` actually enumerating the whole
    app. FastAPI has already changed this once — included routers stopped being
    flattened into `app.routes` — and a naive `isinstance(r, APIRoute)` walk
    over `app.routes` now finds only the two routes declared directly on `app`.
    Had the traversal not been fixed, `test_every_route_declares_a_minimum_role`
    would have passed while checking almost nothing.

    So assert the walk is still finding a whole app, not a handful. The floor is
    deliberately well under the real count (~40 distinct paths) so ordinary
    route additions and removals don't trip it, while a collapse of the
    traversal does.
    """
    routes = _api_routes()
    assert len(routes) >= 30, (
        f"route walk found only {len(routes)} routes — the traversal in "
        "_api_routes() has likely broken against this FastAPI version, which "
        "would leave the authorization guard passing while checking nothing")
    paths = {r.path for r in routes}
    for sensitive in ("/api/jobs/{job_id}/start", "/api/parts/{part_id}",
                      "/api/files/upload"):
        assert sensitive in paths, (
            f"{sensitive} is missing from the route walk — the guard cannot "
            "protect a route it cannot see")


# (method, path, minimum-role) — mirrors spec §4.
#
# GET /api/printers/{id}/camera/stream.mjpeg is deliberately absent: it is a
# long-lived MJPEG proxy and an allowed role would hang the test run. The guard
# test still requires it to declare a tier, which is the part that matters.
MATRIX = [
    ("GET", "/", VIEWER),
    ("GET", "/printers", VIEWER),
    ("GET", "/api/printers", VIEWER),
    ("POST", "/api/printers", ADMIN),
    ("GET", "/api/printers/1", VIEWER),
    ("PUT", "/api/printers/1", ADMIN),
    ("DELETE", "/api/printers/1", ADMIN),
    ("GET", "/api/printers/1/status", VIEWER),
    ("POST", "/api/printers/1/command", OPERATOR),
    ("GET", "/api/printers/1/camera", VIEWER),
    ("GET", "/api/printers/1/camera/snapshot", VIEWER),
    ("GET", "/jobs", VIEWER),
    ("GET", "/api/jobs", VIEWER),
    ("GET", "/api/jobs/backlog", VIEWER),
    ("GET", "/api/jobs/1", VIEWER),
    ("POST", "/api/jobs", OPERATOR),
    ("PATCH", "/api/jobs/1", OPERATOR),
    ("POST", "/api/jobs/1/assign", OPERATOR),
    ("POST", "/api/jobs/1/start", OPERATOR),
    ("POST", "/api/jobs/1/cancel", OPERATOR),
    ("DELETE", "/api/jobs/1", OPERATOR),
    ("POST", "/api/printers/1/start-next", OPERATOR),
    ("POST", "/api/printers/1/queue/reorder", OPERATOR),
    ("GET", "/stats", VIEWER),
    ("GET", "/api/stats/summary", VIEWER),
    ("GET", "/api/stats/printers", VIEWER),
    ("GET", "/api/stats/parts", VIEWER),
    ("GET", "/files", OPERATOR),
    ("GET", "/api/files", OPERATOR),
    ("POST", "/api/files/upload", OPERATOR),
    ("GET", "/api/files/1", OPERATOR),
    ("PATCH", "/api/files/1", OPERATOR),
    ("DELETE", "/api/files/1", OPERATOR),
    ("GET", "/api/files/1/thumbnail", OPERATOR),
    ("POST", "/api/files/1/transfer", OPERATOR),
    ("GET", "/api/parts", REQUESTER),
    ("POST", "/api/parts", OPERATOR),
    ("PUT", "/api/parts/1", OPERATOR),
    ("DELETE", "/api/parts/1", OPERATOR),
]

MATRIX += [
    ("GET", "/reports", VIEWER),
    ("GET", "/api/reports/production", VIEWER),
    ("GET", "/api/reports/production.csv", VIEWER),
]

# Part folders (#24), print speed (#28), the printer x part matrix and the
# hand-logged past print (#31), all added in parallel with the role work.
MATRIX += [
    ("POST", "/api/printers/1/speed", OPERATOR),
    ("GET", "/api/folders", OPERATOR),
    ("POST", "/api/folders", OPERATOR),
    ("PUT", "/api/folders/1", OPERATOR),
    ("DELETE", "/api/folders/1", OPERATOR),
    ("GET", "/api/stats/matrix", VIEWER),
    ("POST", "/api/jobs/manual", OPERATOR),
    ("GET", "/api/jobs/manual/guess", OPERATOR),
]

# Looking inside a print file (#47/#50), ordering the general queue (#53) and
# choosing which AMS slot a print pulls from (#54). The inspector is operator-only
# because it reads the file library, which a viewer cannot reach at all — and the
# queue's magnifier is hidden from a viewer for that reason rather than left to
# 403 when clicked.
MATRIX += [
    ("GET", "/api/files/1/analysis", OPERATOR),
    ("POST", "/api/jobs/backlog/reorder", OPERATOR),
    ("GET", "/api/jobs/1/ams", OPERATOR),
]

# The in-app error log (/logs). Reading it is admin-only — entries carry
# tracebacks and other users' request paths — but *reporting* a browser error is
# open to every signed-in role, which is the whole point: the page that broke
# usually broke for someone who is not an admin.
MATRIX += [
    ("GET", "/logs", ADMIN),
    ("GET", "/api/logs", ADMIN),
    ("DELETE", "/api/logs", ADMIN),
    ("GET", "/api/logs/diagnostics", ADMIN),
    ("GET", "/api/logs/file", ADMIN),
    ("GET", "/api/logs/export.txt", ADMIN),
    ("POST", "/api/logs/client", REQUESTER),
]

MATRIX += [
    ("GET", "/users", ADMIN),
    ("GET", "/api/users", ADMIN),
    ("POST", "/api/users", ADMIN),
    ("PATCH", "/api/users/1", ADMIN),
    ("POST", "/api/users/1/link-oauth", ADMIN),
    # Sets any local account's credentials (#F28) — admin, like the rest of the
    # page it lives on.
    ("POST", "/api/users/1/password", ADMIN),
]

ROLES_ASC = [REQUESTER, VIEWER, OPERATOR, ADMIN]


@pytest.mark.parametrize("method,path,minimum", MATRIX)
@pytest.mark.parametrize("role", ROLES_ASC)
def test_matrix_authorizes_exactly_the_intended_tiers(client_as, role,
                                                      method, path, minimum):
    """Refused below the tier; reached above it.

    Above the line we assert only 'not refused' — the request may 404 or 422 on
    missing rows or absent bodies, which is fine: this test is about the gate,
    not the handler.

    Below the line, an API path answers 403. A *page* answers 403 too until
    Task 6 adds the redirect handler, after which it answers 302 — so both are
    accepted here, and tests/test_error_redirects.py pins the exact redirect
    behaviour instead.
    """
    c = client_as(role)
    resp = c.request(method, path, follow_redirects=False)
    allowed = ROLES_ASC.index(role) >= ROLES_ASC.index(minimum)
    if allowed:
        assert resp.status_code != 403, f"{role} should reach {method} {path}"
    elif path.startswith("/api/"):
        assert resp.status_code == 403, (
            f"{role} must NOT reach {method} {path} (got {resp.status_code})")
    else:
        assert resp.status_code in (403, 302), (
            f"{role} must NOT reach the {path} page (got {resp.status_code})")


def test_promotion_takes_effect_without_relogin(client_as):
    """The old bug: role was copied into the session cookie, so a promotion
    took up to SESSION_MAX_AGE (14 days) to apply."""
    c = client_as(VIEWER)
    assert c.get("/api/files").status_code == 403

    with SessionLocal() as db:
        db.get(User, c.user_id).role = OPERATOR
        db.commit()

    assert c.get("/api/files").status_code == 200


def test_demotion_takes_effect_without_relogin(client_as):
    c = client_as(OPERATOR)
    assert c.get("/api/files").status_code == 200

    with SessionLocal() as db:
        db.get(User, c.user_id).role = VIEWER
        db.commit()

    assert c.get("/api/files").status_code == 403


def test_viewer_cannot_start_a_print(client_as):
    """Joel's constraint, stated as its own test so it cannot be lost in a
    refactor of the matrix."""
    c = client_as(VIEWER)
    assert c.post("/api/jobs/1/start").status_code == 403
    assert c.post("/api/printers/1/start-next").status_code == 403


def test_requester_cannot_write_parts_but_can_read_them(client_as):
    """The /api/parts prefix hole: the old gate allowed every method.

    Reading is allowed at the requester tier — it populates the
    request-submission form, which every role may use — but the write routes
    stay operator-and-up."""
    c = client_as(REQUESTER)
    assert c.get("/api/parts").status_code == 200
    assert c.post("/api/parts", json={"name": "x"}).status_code == 403
    assert c.put("/api/parts/1", json={"name": "x"}).status_code == 403
    assert c.delete("/api/parts/1").status_code == 403


def test_viewer_can_read_parts(client_as):
    assert client_as(VIEWER).get("/api/parts").status_code == 200
