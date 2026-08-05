# Entra ID auth + a view-only `viewer` role — design

**Item:** #25  (renumbered twice on merge — main shipped #22 for external prints and #23 for reports)
**Date:** 2026-07-24
**Status:** awaiting review

## Problem

Joel (IT) asked for PrintMe access where "IT admins and anyone else [get] just a
view and requester (parts scheduler) but unable to actually start a print
remotely." The current three roles can't express that:

| Role | Today |
| --- | --- |
| `admin` | everything |
| `operator` | everything except nothing — same surface as admin in practice |
| `requester` | confined to `/requests`; sees nothing else |

There is no tier that can see the fleet but not drive it. A `requester` is
blind; an `operator` can start prints.

Two existing defects fall inside this work and are fixed here rather than
separately, because both rewrite the same authorization gate:

1. **`requester` can write to `/api/parts`.** `auth/middleware.py` whitelists
   the `/api/parts` *prefix* for requesters, but that prefix carries POST, PUT
   and DELETE (`files/router.py`). A requester can create, rename and delete
   parts; deleting one `SET NULL`s `jobs.part_id` and detaches production
   history. The gate is prefix-based and has no concept of HTTP method.
2. **Role is trusted from the session cookie.** `auth/router._start_session`
   copies `role` into the session and both gates read it from there, so a
   promotion or demotion takes up to `SESSION_MAX_AGE` (14 days) to take
   effect. That is tolerable while no promotion mechanism exists; it is not
   once promoting people becomes a routine admin action, which this design
   introduces.

Separately, OAuth cannot be switched on safely as written — see
[Entra hardening](#5-entra-hardening).

## Role model

Four roles, strictly ordered. Each tier is a superset of the one below it.

```
admin  >  operator  >  viewer  >  requester
```

| Capability | admin | operator | viewer | requester |
| --- | :-: | :-: | :-: | :-: |
| Submit part requests | yes | yes | yes | yes |
| View dashboard / printers / queues / stats / camera | yes | yes | yes | — |
| Approve or reject requests | yes | yes | — | — |
| Upload files, edit parts, queue jobs, reorder | yes | yes | — | — |
| **Start / cancel a print** | yes | yes | — | — |
| Pause / resume / stop, transfer to SD | yes | yes | — | — |
| Create / edit / delete printers | yes | — | — | — |
| Manage users and roles | yes | — | — | — |

`viewer` is the new tier and the one Joel's people get. `requester` is kept for
people who should only see the request form and not the shop floor.

**Not in scope:** removing remote start for everyone. Joel's constraint is
about who may start a print, not that starting from the web is unsafe in
principle. `operator` and `admin` keep it.

## Architecture

### Why dependencies, not middleware

FastAPI's documented mechanism for enforcing permissions is dependency
injection — on the function, in the path-operation decorator's
`dependencies=[...]`, or on an `APIRouter`, the last being recommended
specifically for applying a requirement across a group of endpoints. Middleware
is not what the framework reaches for, and the existing prefix table is exactly
the failure it invites: a parallel description of the routes that drifts out of
sync with them, which is how the `/api/parts` write hole appeared.

Authorization therefore moves entirely to dependencies. Middleware keeps only
the jobs it is genuinely right for.

**Every rule lives in exactly one place.** We explicitly do *not* keep role
rules in both layers "for defence in depth" — duplicated policy means two
sources of truth that drift, which is the bug we are fixing.

### Division of responsibility

| Layer | Owns | Does NOT own |
| --- | --- | --- |
| `AuthMiddleware` | Is there a valid session? Is the account active? Resolve the live role. Redirect HTML to `/login`, return 401 for `/api/*`. | Any role→resource decision |
| Dependencies | Every role→resource decision | Authentication |
| Exception handler | Turning a 401/403 on an HTML route into a redirect | Any decision |

The HTML pages are empty shells — all data arrives over the JSON APIs. **The API
dependencies are the security boundary; the page redirect is UX only.** Nobody
should later mistake the redirect for protection.

### Fail-closed rule

Router-level `dependencies=[...]` always execute for every route in the router,
and a per-endpoint dependency can only *add* checks — it cannot loosen an
inherited one. So "gate the router at its strictest tier and widen per endpoint"
is not expressible in FastAPI, and mixed-tier routers (printers, files, jobs,
requests) are the majority here.

Authorization is therefore declared **per endpoint**, in each path operation's
`dependencies=[...]`:

```python
@router.post("/api/jobs/{job_id}/start", response_model=JobRead,
             dependencies=[Depends(require_operator)])
```

The fail-closed property is recovered mechanically instead of structurally, by a
guard test that walks `app.routes` and asserts every route either appears in an
explicit public allowlist or carries exactly one `require_role` dependency:

```python
def test_every_route_declares_authorization():
    for route in app.routes:
        if getattr(route, "path", None) in PUBLIC_PATHS:
            continue
        assert _min_role_of(route) is not None, f"{route.path} has no role gate"
```

`require_role` tags each dependency it builds with `__printme_min_role__`, so
the test recognises them by attribute rather than by identity. A new endpoint
added with no gate fails the suite — a build-time error instead of a silent
hole. This is stronger than the structural version: it cannot be satisfied by
accident.

### Role resolution

`AuthMiddleware` reads the user once per request and stashes the result:

```python
request.state.user_id
request.state.role       # live, from the DB — never from the cookie
```

Dependencies read `request.state.role`; they do not re-query. One indexed
`SELECT` per request, which matches `architecture.md`'s existing convention
("read from the DB each request. The DB is the source of truth") and makes
promotion take effect on the next request.

The session cookie keeps only `user_id`. `username` and `role` are dropped from
it — a cookie value that must be authoritative is a cookie value that will go
stale.

## Components

### 1. `auth/permissions.py` (new)

The whole authorization vocabulary, framework-thin:

```python
ROLE_ORDER = (REQUESTER, VIEWER, OPERATOR, ADMIN)   # ascending authority

def role_at_least(role: str, minimum: str) -> bool
def require_role(minimum: str)   # -> FastAPI dependency, raises 403
require_viewer   = require_role(VIEWER)
require_operator = require_role(OPERATOR)
require_admin    = require_role(ADMIN)
```

`role_at_least` is pure and unit-testable with no HTTP involved.

### 2. `auth/models.py`

- Add `VIEWER = "viewer"`; `ROLES` becomes the four.
- `STAFF_ROLES` stays `(ADMIN, OPERATOR)` — "staff" continues to mean "may
  approve requests and drive the fleet", which `queue_requests` already relies
  on.
- Add `is_active: bool = True`. A disabled account is treated as
  unauthenticated.
- **Drop `is_admin`.** It duplicates `role` and the two can disagree
  (`create_user` derives one from the other today). Replaced by a property:
  ```python
  @property
  def is_admin(self) -> bool:
      return self.role == ADMIN
  ```
  Read-only, so no code path can set them inconsistently. Because it is
  read-only, the two sites that currently *assign* it must stop doing so —
  `auth/service.py:66` (`create_user`) and `auth/service.py:122`
  (`seed_admin`) — or they raise `AttributeError`. Every other reference is a
  read and keeps working unchanged.

### 3. `auth/middleware.py`

Delete `_REQUESTER_PREFIXES` entirely. What remains:

- `_PUBLIC_PREFIXES` unchanged (`/login`, `/logout`, `/auth/microsoft`,
  `/static`, `/health`, `/favicon`).
- No session → redirect HTML to `/login`, 401 JSON for `/api/*`.
- Session present → load the user. Missing or `is_active=False` → clear the
  session and treat as unauthenticated.
- Set `request.state.user_id` / `request.state.role`.

### 4. Route gating

Declared per endpoint. The complete policy — every route in the app, and the
authoritative reference for the guard test and the role-matrix test:

| Route | Method | Minimum role |
| --- | --- | --- |
| `/health` | GET | **public** |
| `/login` | GET, POST | **public** |
| `/logout` | GET | **public** |
| `/login/microsoft` | GET | **public** |
| `/auth/microsoft/callback` | GET | **public** |
| `/static/*` | GET | **public** |
| `/` (dashboard) | GET | viewer |
| `/printers` | GET | viewer |
| `/api/printers` | GET | viewer |
| `/api/printers` | POST | admin |
| `/api/printers/{id}` | GET | viewer |
| `/api/printers/{id}` | PUT, DELETE | admin |
| `/api/printers/{id}/status` | GET | viewer |
| `/api/printers/{id}/command` | POST | operator |
| `/api/printers/{id}/camera` | GET | viewer |
| `/api/printers/{id}/camera/stream` | GET | viewer |
| `/api/printers/{id}/camera/snapshot` | GET | viewer |
| `/jobs` | GET | viewer |
| `/api/jobs` | GET | viewer |
| `/api/jobs/backlog` | GET | viewer |
| `/api/jobs/{id}` | GET | viewer |
| `/api/jobs` | POST | operator |
| `/api/jobs/{id}/assign` | POST | operator |
| `/api/jobs/{id}/start` | POST | **operator** ← Joel's line |
| `/api/jobs/{id}/cancel` | POST | operator |
| `/api/jobs/{id}` | DELETE | operator |
| `/api/printers/{id}/start-next` | POST | **operator** ← Joel's line |
| `/api/printers/{id}/queue/reorder` | POST | operator |
| `/stats` | GET | viewer |
| `/api/stats/summary` | GET | viewer |
| `/api/stats/printers` | GET | viewer |
| `/api/stats/parts` | GET | viewer |
| `/files` | GET | operator |
| `/api/files` | GET | operator |
| `/api/files/upload` | POST | operator |
| `/api/files/{id}` | GET, PATCH, DELETE | operator |
| `/api/files/{id}/thumbnail` | GET | operator |
| `/api/files/{id}/transfer` | POST | operator |
| `/api/parts` | GET | viewer |
| `/api/parts` | POST | operator |
| `/api/parts/{id}` | PUT, DELETE | **operator** ← defect 1 fix |
| `/requests` | GET | requester |
| `/api/requests` | GET, POST | requester |
| `/api/requests/{id}` | DELETE | requester (service checks ownership) |
| `/api/requests/{id}/approve` | POST | operator |
| `/api/requests/{id}/reject` | POST | operator |
| `/users` | GET | admin |
| `/api/users` | GET, POST | admin |
| `/api/users/{id}` | PATCH | admin |
| `/api/users/{id}/link-oauth` | POST | admin |

`require_requester` is the "any authenticated user" tier — it is the floor, so
it grants to all four roles.

Everything not listed keeps its router's tier. Note `start`, `start-next`,
`cancel`, `reorder`, `assign`, `POST /api/jobs` and `DELETE /api/jobs/{id}` are
all unlisted, so they stay at `operator` — this is the line Joel asked for.

`queue_requests/router.py`'s hand-rolled `_require_staff` / `_actor` helpers are
replaced by the shared dependency, and its `_actor` reads
`request.state` instead of the session.

### 5. Entra hardening

Required before `MS_OAUTH_ENABLED=true`, because as written OAuth is an account
takeover path:

- **Pin the tenant.** `microsoft_configured()` returns `False` and logs an error
  if `ms_tenant_id` is `common`, `organizations`, `consumers`, or blank. With
  `common`, *any* Microsoft account in the world can complete the flow.
- **Drop email auto-matching.** `upsert_oauth_user` currently falls back to
  `get_by_email` and returns that account with its existing role, so a
  Microsoft account whose email claim matches a local admin inherits admin.
  Matching becomes `oauth_sub`-only.
- **Least privilege on provision.** A first-time Entra login always creates a
  fresh `requester`. An admin promotes from `/users`. Each new IT person
  therefore needs one admin action — accepted deliberately over auto-granting a
  tier from an unverified claim.
- Require both `sub` and an email claim; reject the callback otherwise.

Rollout consequence, called out because it will surprise: signing in with Entra
as Jason produces a *new* `requester` account, not the existing local admin.
The existing local login keeps working throughout; use it to promote or link.

### 6. `/users` page (admin only)

New `users/` feature package following the standard
`models`/`schemas`/`service`/`router` layout (the `User` model stays in `auth/`
where it already lives).

| Endpoint | Purpose |
| --- | --- |
| `GET /users` | page |
| `GET /api/users` | list: username, email, role, active, auth type (local/Entra), created |
| `POST /api/users` | create a local user |
| `PATCH /api/users/{id}` | change `role` and/or `is_active` |
| `POST /api/users/{id}/link-oauth` | adopt a pending Entra identity |

**Linking**, given auto-matching is gone. `link-oauth` takes the id of an
auto-created Entra account, moves its `oauth_sub` + `email` onto the target
account, and deletes the source. It **refuses** if the source account is
referenced by any `part_requests` row (`requester_id` or `decided_by_id`) — a
freshly provisioned account never is, and refusing avoids silent history
rewrites. This is a link primitive, not a general account merge.

Guardrails, enforced in the service so they hold for any caller:

- Cannot remove the last active admin (demote or disable) — locks everyone out.
- Cannot disable or demote your own account — same reason, faster.
- Role must be in `ROLES`.

### 7. UI

- `templates/base.html` nav is driven by the resolved role, not
  `!= 'requester'`: viewers see Dashboard / Printers / Jobs / Stats / Requests;
  Files and the new Users link are staff/admin.
- Action controls a viewer cannot use are not rendered — Start, Cancel, ▲▼,
  ✕, Assign, "+ Add to queue", and the approve/reject buttons. The gate is
  server-side; hiding them is so the UI doesn't offer what it will refuse.
- The page templates receive the role via `request.state.role`.

### 8. Exception handler

```python
@app.exception_handler(StarletteHTTPException)
```

For 401/403 on a non-`/api/` path, redirect to `/login` (401) or the role's
landing page (403) instead of rendering raw JSON. API paths keep JSON so
`static/js/app.js` error handling is unchanged.

## Data flow

Request → `SessionMiddleware` decodes cookie → `AuthMiddleware` resolves user
and role from DB into `request.state` → router-level dependency checks tier →
per-endpoint dependency may widen → handler → service.

Entra login: `/login/microsoft` → Microsoft (pinned tenant) →
`/auth/microsoft/callback` → verify `sub` + email → `upsert_oauth_user` matches
on `oauth_sub` only → session gets `user_id` → land on `/requests`.

## Migrations

One revision, `down_revision` = `a7e2c4f8b031` (the printer-FK fix):

1. `users.is_active` — `Boolean`, `nullable=False`, `server_default='1'`.
2. Backfill `role='admin' WHERE is_admin=1` — already done by
   `c2a4b8d0e6f1`, repeated defensively as a no-op for DBs where the two drifted.
3. Drop `users.is_admin` via `batch_alter_table`.

Downgrade re-adds `is_admin` and repopulates it from `role`.

## Testing

The role matrix has **zero** coverage today, which is why both defects survived.

- `tests/test_permissions.py` — unit tests for `role_at_least` across all
  16 ordered pairs.
- `tests/test_route_gating.py` — the important one. Holds both the guard test
  above and the role matrix. Parametrized over
  (role × endpoint × method) with a TestClient and a stubbed session,
  asserting the expected status for every row in the gating tables above.
  Explicitly includes: `viewer` gets 403 on `POST /api/jobs/{id}/start`,
  `requester` gets 403 on `POST`/`PUT`/`DELETE /api/parts` (defect 1), and
  `viewer` gets 200 on `GET /api/parts`.
- `tests/test_users_admin.py` — promotion takes effect on the next request
  (defect 2); last-admin and self-demotion guardrails; `link-oauth` success and
  its refusal when the source is referenced.
- `tests/test_oauth_security.py` — `microsoft_configured()` is False for
  `common`/`organizations`/blank; `upsert_oauth_user` does **not** match an
  existing account by email; a new OAuth user lands on `requester`.

Existing suites must keep passing unchanged. `tests/test_requests.py:59-60`
asserts on `is_admin`, which keeps working because the property preserves the
read interface — that assertion is a useful check that the property behaves like
the column did.

## Risks

| Risk | Mitigation |
| --- | --- |
| Dropping `is_admin` breaks a writer we missed | The property keeps all *read* sites working; the two known *write* sites are named above. `grep -rn is_admin` before the migration to confirm no others |
| Per-request DB read on every request | One indexed lookup on a SQLite LAN app; matches the documented convention |
| Locking everyone out via role change | Last-active-admin and self-demotion guardrails, enforced in the service |
| A new endpoint added later with no dependency | The guard test walking `app.routes` fails the suite until it declares a tier |
| Entra misconfiguration silently enabling wide access | Tenant pin refuses to enable OAuth at all rather than degrading quietly |

## Open questions

None. Azure app registration to be created by Jason; the redirect URI is
`<base-url>/auth/microsoft/callback` and the app needs `openid email profile`
only — no group claims, since roles are assigned in-app.
