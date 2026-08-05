# Entra Auth + `viewer` Role Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a `viewer` role that can see the fleet and submit part requests but cannot start prints, move all authorization onto FastAPI dependencies, add an admin `/users` page, and make Entra (Microsoft) login safe to enable.

**Architecture:** `AuthMiddleware` answers "who are you" — it resolves the live role from the DB into `request.state` and owns nothing else. Per-endpoint `Depends(require_role(...))` answers "may you do this", and a guard test walking `app.routes` fails the suite if any route omits a gate. Role authority is a strict order: `requester < viewer < operator < admin`.

**Tech Stack:** FastAPI, SQLAlchemy 2.x, Alembic (SQLite, `batch_alter_table`), Jinja2, pytest, Starlette `TestClient`.

**Spec:** `docs/superpowers/specs/2026-07-24-entra-auth-and-viewer-role-design.md` — §4 is the authoritative route→role table.

## Global Constraints

- Python 3.11+ syntax; every module starts with `from __future__ import annotations`.
- Schema changes go through Alembic only — never `create_all()` in app code. New revision's `down_revision` is `a7e2c4f8b031`.
- SQLite cannot ALTER a constraint: use `op.batch_alter_table` for column drops.
- Roles: `admin`, `operator`, `viewer`, `requester`. `ROLE_ORDER` ascending = `(REQUESTER, VIEWER, OPERATOR, ADMIN)`.
- `STAFF_ROLES` stays `(ADMIN, OPERATOR)` — `queue_requests` depends on this meaning.
- Authorization is declared per endpoint in `dependencies=[...]`. Never re-add role rules to middleware.
- Never read `role` from the session cookie. The session holds `user_id` only.
- Follow the feature-package layout: `models` / `schemas` / `service` / `router`, services framework-agnostic.
- Escape all interpolated values in templates with the existing `esc()` helper from `static/js/app.js`.
- Existing tests must keep passing. Run `pytest` (config in `pytest.ini`, `pythonpath = .`).

---

### Task 1: Role hierarchy vocabulary

**Files:**
- Create: `auth/permissions.py`
- Modify: `auth/models.py:12-17`
- Test: `tests/test_permissions.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `auth.models.VIEWER = "viewer"`; `auth.models.ROLES` = 4-tuple. `auth.permissions.ROLE_ORDER: tuple[str, ...]`, `role_at_least(role: str | None, minimum: str) -> bool`, `require_role(minimum: str) -> Callable[[Request], str]`, and the four singletons `require_requester`, `require_viewer`, `require_operator`, `require_admin`. Each dependency built by `require_role` carries attribute `__printme_min_role__: str`.

- [ ] **Step 1: Write the failing test**

```python
"""Role hierarchy. `requester < viewer < operator < admin`."""
from __future__ import annotations

import pytest

from auth.models import ADMIN, OPERATOR, REQUESTER, ROLES, VIEWER
from auth.permissions import ROLE_ORDER, require_admin, require_role, role_at_least


def test_all_four_roles_registered():
    assert set(ROLES) == {ADMIN, OPERATOR, VIEWER, REQUESTER}
    assert ROLE_ORDER == (REQUESTER, VIEWER, OPERATOR, ADMIN)


@pytest.mark.parametrize("role,minimum,expected", [
    (ADMIN, ADMIN, True), (ADMIN, OPERATOR, True), (ADMIN, VIEWER, True), (ADMIN, REQUESTER, True),
    (OPERATOR, ADMIN, False), (OPERATOR, OPERATOR, True), (OPERATOR, VIEWER, True), (OPERATOR, REQUESTER, True),
    (VIEWER, ADMIN, False), (VIEWER, OPERATOR, False), (VIEWER, VIEWER, True), (VIEWER, REQUESTER, True),
    (REQUESTER, ADMIN, False), (REQUESTER, OPERATOR, False), (REQUESTER, VIEWER, False), (REQUESTER, REQUESTER, True),
])
def test_role_at_least_full_matrix(role, minimum, expected):
    assert role_at_least(role, minimum) is expected


@pytest.mark.parametrize("role", [None, "", "superuser", "Admin"])
def test_unknown_role_grants_nothing(role):
    """An unrecognised DB value must never grant access."""
    assert role_at_least(role, REQUESTER) is False


def test_unknown_minimum_is_a_programming_error():
    with pytest.raises(ValueError):
        role_at_least(ADMIN, "wizard")


def test_dependencies_are_tagged_with_their_minimum():
    assert require_admin.__printme_min_role__ == ADMIN
    assert require_role(VIEWER).__printme_min_role__ == VIEWER
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_permissions.py -v`
Expected: FAIL — `ImportError: cannot import name 'VIEWER' from 'auth.models'`

- [ ] **Step 3: Add `VIEWER` to `auth/models.py`**

Replace lines 10-17 (the role constants block):

```python
# Roles (authority order, least to most): a requester can only submit part/queue
# requests; a viewer can additionally see the fleet read-only but cannot start a
# print; an operator can run the fleet and approve requests; an admin can do
# everything including managing printers and users.
ADMIN = "admin"
OPERATOR = "operator"
VIEWER = "viewer"
REQUESTER = "requester"
ROLES = (ADMIN, OPERATOR, VIEWER, REQUESTER)
# Roles that may run the fleet + approve/reject requests ("staff").
STAFF_ROLES = (ADMIN, OPERATOR)
```

- [ ] **Step 4: Write `auth/permissions.py`**

```python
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
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `pytest tests/test_permissions.py -v`
Expected: PASS (23 tests — 16 matrix cases, 4 unknown-role cases, 3 singular)

- [ ] **Step 6: Commit**

```bash
git add auth/permissions.py auth/models.py tests/test_permissions.py
git commit -m "feat(auth): add viewer role and role-hierarchy dependencies"
```

---

### Task 2: `users.is_active` and drop the duplicated `is_admin` column

**Files:**
- Create: `alembic/versions/b8f3d1a05c47_users_is_active_drop_is_admin.py`
- Modify: `auth/models.py` (User), `auth/service.py:62-73` (`create_user`), `auth/service.py:115-127` (`seed_admin`)
- Test: `tests/test_user_model.py`

**Interfaces:**
- Consumes: `auth.models.ROLES`, `ADMIN` (Task 1).
- Produces: `User.is_active: bool` column (default True); `User.is_admin` becomes a read-only property returning `role == ADMIN`. `create_user(db, username, password, role=REQUESTER, email=None, oauth_sub=None) -> User` signature unchanged.

- [ ] **Step 1: Write the failing test**

```python
"""User model: is_admin derives from role, is_active defaults on."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
from auth.models import ADMIN, OPERATOR, REQUESTER, VIEWER, User
from auth import service as auth_service


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


@pytest.mark.parametrize("role,expected", [
    (ADMIN, True), (OPERATOR, False), (VIEWER, False), (REQUESTER, False),
])
def test_is_admin_derives_from_role(db, role, expected):
    u = auth_service.create_user(db, f"u-{role}", "pw", role=role)
    assert u.is_admin is expected


def test_is_admin_is_read_only(db):
    u = auth_service.create_user(db, "u1", "pw", role=REQUESTER)
    with pytest.raises(AttributeError):
        u.is_admin = True


def test_new_users_are_active(db):
    assert auth_service.create_user(db, "u2", "pw").is_active is True


def test_viewer_is_not_staff(db):
    assert auth_service.create_user(db, "u3", "pw", role=VIEWER).is_staff is False


def test_create_user_rejects_unknown_role(db):
    with pytest.raises(ValueError):
        auth_service.create_user(db, "u4", "pw", role="wizard")


def test_seed_admin_creates_an_active_admin(db):
    auth_service.seed_admin(db)
    admin = db.query(User).one()
    assert admin.role == ADMIN and admin.is_admin and admin.is_active
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_user_model.py -v`
Expected: FAIL — `test_is_admin_is_read_only` fails (column is writable) and `test_new_users_are_active` errors on the missing `is_active` attribute.

- [ ] **Step 3: Update the `User` model**

In `auth/models.py`, delete the `is_admin` column line and add `is_active`, then add the property. The resulting class body:

```python
class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # OAuth users have no local password; password_hash is empty for them.
    password_hash: Mapped[str] = mapped_column(String(255), default="")
    role: Mapped[str] = mapped_column(String(20), default=REQUESTER, index=True)
    # A disabled account is treated as unauthenticated by AuthMiddleware.
    is_active: Mapped[bool] = mapped_column(Boolean, default=True,
                                            server_default=text("1"))
    # Email + external-identity subject, used to map a Microsoft login to a user.
    email: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    oauth_sub: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    @property
    def is_admin(self) -> bool:
        """Derived, not stored. A separate column duplicated `role` and the two
        could disagree; read-only means no code path can desynchronise them."""
        return self.role == ADMIN

    @property
    def is_staff(self) -> bool:
        return self.role in STAFF_ROLES
```

Update the imports at the top of the file to include `Boolean` and `text`:

```python
from sqlalchemy import Boolean, DateTime, String, func, text
```

- [ ] **Step 4: Stop assigning `is_admin` in `auth/service.py`**

`is_admin` is now a read-only property, so both writers raise `AttributeError` until changed.

In `create_user`, remove the `is_admin=(role == ADMIN),` line so the constructor reads:

```python
    user = User(
        username=username,
        password_hash=hash_password(password) if password else "",
        role=role,
        email=email,
        oauth_sub=oauth_sub,
    )
```

In `seed_admin`, remove `is_admin=True,`:

```python
    admin = User(
        username=settings.admin_username,
        password_hash=hash_password(settings.admin_password),
        role=ADMIN,
    )
```

- [ ] **Step 5: Write the migration**

```python
"""users: add is_active, drop the duplicated is_admin column

`is_admin` duplicated `role` and the two could disagree; it becomes a derived
read-only property on the model (auth/models.py). `is_active` lets an admin
disable an account without deleting it — AuthMiddleware treats a disabled
account as unauthenticated.

Revision ID: b8f3d1a05c47
Revises: a7e2c4f8b031
Create Date: 2026-07-24 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b8f3d1a05c47'
down_revision: Union[str, None] = 'a7e2c4f8b031'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(sa.Column('is_active', sa.Boolean(),
                                      nullable=False, server_default='1'))
    # Defensive no-op on a healthy DB (c2a4b8d0e6f1 already did this), but
    # repairs any row where the two sources of truth had drifted before the
    # column goes away for good.
    op.execute("UPDATE users SET role = 'admin' WHERE is_admin = 1 AND role != 'admin'")
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_column('is_admin')


def downgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(sa.Column('is_admin', sa.Boolean(),
                                      nullable=False, server_default='0'))
    op.execute("UPDATE users SET is_admin = 1 WHERE role = 'admin'")
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_column('is_active')
```

- [ ] **Step 6: Run the full suite**

Run: `pytest -v`
Expected: PASS. `tests/test_requests.py:59-60` asserts on `is_admin` and must still pass — the property preserves the read interface.

- [ ] **Step 7: Verify the migration applies to a real DB**

```bash
rm -rf /tmp/printme-migration-check && \
STORAGE_DIR=/tmp/printme-migration-check python -c "
from core.database import run_migrations; run_migrations()"
STORAGE_DIR=/tmp/printme-migration-check python -c "
import sqlite3
cols = [r[1] for r in sqlite3.connect('/tmp/printme-migration-check/app.db')
        .execute('PRAGMA table_info(users)')]
print(cols)
assert 'is_active' in cols and 'is_admin' not in cols, cols
print('migration OK')"
```

Expected: prints the column list then `migration OK`.

- [ ] **Step 8: Commit**

```bash
git add auth/models.py auth/service.py alembic/versions/b8f3d1a05c47_users_is_active_drop_is_admin.py tests/test_user_model.py
git commit -m "feat(auth): add users.is_active, derive is_admin from role"
```

---

### Task 3: Middleware resolves the live role; test harness for HTTP-level tests

**Files:**
- Modify: `auth/middleware.py` (rewrite), `auth/router.py:24-27` (`_start_session`)
- Create: `tests/conftest.py`
- Test: `tests/test_auth_middleware.py`

**Interfaces:**
- Consumes: `User.is_active`, `User.role` (Task 2).
- Produces: `request.state.user_id: int | None`, `request.state.role: str | None`, `request.state.username: str | None` on every request. `tests/conftest.py` exports fixtures `app_db` (fresh schema on the real engine), `client` (unauthenticated `TestClient`), and `client_as` — a callable `client_as(role, username=None, password="pw") -> TestClient` logged in as a newly created user with that role. The returned client carries `.user_id: int` and `.username: str` attributes, so a test may hold several clients at once without them clobbering each other.

**Note on the harness:** existing tests only exercise services against in-memory SQLite. These are the first tests to drive the app over HTTP. `TestClient(app)` is constructed *without* a `with` block on purpose — entering it runs `lifespan`, which starts MQTT clients, the job monitor and the go2rtc subprocess. We create the schema ourselves instead.

- [ ] **Step 1: Write `tests/conftest.py`**

```python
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

import pytest  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from core.database import Base, SessionLocal, engine  # noqa: E402
import auth.models            # noqa: E402,F401
import printers.models        # noqa: E402,F401
import files.models           # noqa: E402,F401
import jobs.models            # noqa: E402,F401
import queue_requests.models  # noqa: E402,F401
from auth import service as auth_service  # noqa: E402
from main import app  # noqa: E402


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
```

- [ ] **Step 2: Write the failing test**

Scope note: these tests cover only what middleware itself decides —
authentication. Whether a *role* opens a given endpoint is Task 4's business,
and its tests live there, because no endpoint is gated yet at this point in the
plan.

```python
"""AuthMiddleware: authentication only, with the role read live from the DB."""
from __future__ import annotations

import base64

from auth.models import OPERATOR, VIEWER, User
from core.database import SessionLocal


def test_unauthenticated_html_redirects_to_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login"


def test_unauthenticated_api_gets_401(client):
    assert client.get("/api/printers").status_code == 401


def test_health_is_public(client):
    assert client.get("/health").status_code == 200


def test_disabled_account_is_treated_as_unauthenticated(client_as):
    """Middleware decides this on its own — no role gate involved."""
    c = client_as(OPERATOR)
    assert c.get("/api/jobs").status_code == 200

    with SessionLocal() as db:
        db.get(User, c.user_id).is_active = False
        db.commit()

    assert c.get("/api/jobs").status_code == 401


def test_deleted_account_is_treated_as_unauthenticated(client_as):
    c = client_as(OPERATOR)
    with SessionLocal() as db:
        db.delete(db.get(User, c.user_id))
        db.commit()
    assert c.get("/api/jobs").status_code == 401


def test_disabled_account_is_logged_out_of_pages_too(client_as):
    c = client_as(VIEWER)
    with SessionLocal() as db:
        db.get(User, c.user_id).is_active = False
        db.commit()
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login"


def test_request_state_carries_the_live_identity(client_as):
    """The nav renders from request.state, so it must be populated."""
    c = client_as(VIEWER, username="nav-probe")
    body = c.get("/requests").text
    assert "nav-probe" in body


def test_session_does_not_carry_the_role(client_as):
    """Only user_id belongs in the cookie; anything else goes stale."""
    c = client_as(VIEWER)
    raw = c.cookies.get("session") or ""
    assert raw, "expected a session cookie"
    payload = raw.split(".")[0]
    payload += "=" * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - unreadable is also fine
        decoded = ""
    assert "viewer" not in decoded and "role" not in decoded
```

- [ ] **Step 3: Run test to verify it fails**

Run: `pytest tests/test_auth_middleware.py -v`
Expected: FAIL — `test_disabled_account_is_treated_as_unauthenticated` returns 200 rather than 401 (middleware never checks `is_active`), and `test_session_does_not_carry_the_role` finds `role` in the cookie.

- [ ] **Step 4: Rewrite `auth/middleware.py`**

```python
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
```

- [ ] **Step 5: Stop putting role and username in the session**

Replace `_start_session` in `auth/router.py`:

```python
def _start_session(request: Request, user) -> None:
    """Only the user id goes in the cookie. Role and username are read from the
    DB per request (AuthMiddleware) so they can never go stale."""
    request.session["user_id"] = user.id
```

- [ ] **Step 6: Make templates read the resolved identity**

`templates/base.html` uses `request.session.get('role')` and `('username')`, both now absent from the cookie — they come off `request.state`, populated in Step 4. Replace the nav block (lines 10-29) with:

```html
  {% if request.state.user_id %}
  {% set role = request.state.role %}
  <nav class="topbar">
    <a class="brand" href="/">PrintMe</a>
    <input type="checkbox" id="nav-toggle" class="nav-toggle" hidden>
    <label for="nav-toggle" class="nav-burger" aria-label="Toggle menu">☰</label>
    <div class="nav-links">
      {% if role in ('admin', 'operator', 'viewer') %}
      <a href="/">Dashboard</a>
      <a href="/printers">Printers</a>
      <a href="/jobs">Jobs</a>
      <a href="/stats">Stats</a>
      {% endif %}
      {% if role in ('admin', 'operator') %}
      <a href="/files">Files</a>
      {% endif %}
      <a href="/requests">Requests</a>
      {% if role == 'admin' %}
      <a href="/users">Users</a>
      {% endif %}
    </div>
    <div class="nav-user">
      <span>{{ request.state.username or '' }}</span>
      <a href="/logout">Logout</a>
    </div>
  </nav>
  {% endif %}
```

- [ ] **Step 7: Run tests**

Run: `pytest tests/test_auth_middleware.py -v`
Expected: PASS (8 tests)

Also run the whole suite — dropping `role`/`username` from the session is a
breaking change for anything that read them: `pytest -v`. Expect
`tests/test_requests.py` to still pass (it tests services, not HTTP).

- [ ] **Step 8: Commit**

```bash
git add auth/middleware.py auth/router.py templates/base.html tests/conftest.py tests/test_auth_middleware.py
git commit -m "feat(auth): resolve role from DB per request, drop role from session"
```

---

### Task 4: Gate every endpoint, and a guard test that proves it

**Files:**
- Modify: `main.py`, `printers/router.py`, `files/router.py`, `jobs/router.py`, `camera/router.py`, `stats/router.py`
- Test: `tests/test_route_gating.py`

**Interfaces:**
- Consumes: `require_requester`/`require_viewer`/`require_operator`/`require_admin` and the `__printme_min_role__` tag (Task 1); `request.state.role` (Task 3).
- Produces: every route carries a role gate. `tests/test_route_gating.py::PUBLIC_PATHS` is the allowlist any new public route must be added to.

Apply the spec §4 table exactly. `queue_requests` and `users` are Tasks 5 and 8.

- [ ] **Step 1: Write the failing guard + matrix test**

```python
"""Every route declares a minimum role, and the tiers behave as specified.

The guard test is the fail-closed mechanism: a new endpoint with no gate fails
the suite instead of silently shipping open.
"""
from __future__ import annotations

import pytest
from fastapi.routing import APIRoute

from auth.models import ADMIN, OPERATOR, REQUESTER, VIEWER, User
from core.database import SessionLocal
from main import app

# Routes intentionally reachable without a session.
PUBLIC_PATHS = {
    "/health", "/login", "/logout", "/login/microsoft",
    "/auth/microsoft/callback", "/static", "/openapi.json", "/docs",
    "/docs/oauth2-redirect", "/redoc",
}


def _min_role_of(route: APIRoute) -> str | None:
    for dep in route.dependant.dependencies:
        minimum = getattr(dep.call, "__printme_min_role__", None)
        if minimum is not None:
            return minimum
    return None


def _api_routes():
    return [r for r in app.routes if isinstance(r, APIRoute)]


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


# (method, path, minimum-role) — mirrors spec §4.
#
# GET /api/printers/{id}/camera/stream is deliberately absent: it is a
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
    ("GET", "/api/parts", VIEWER),
    ("POST", "/api/parts", OPERATOR),
    ("PUT", "/api/parts/1", OPERATOR),
    ("DELETE", "/api/parts/1", OPERATOR),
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
    """The /api/parts prefix hole: the old gate allowed every method."""
    c = client_as(REQUESTER)
    assert c.get("/api/parts").status_code == 403       # requester < viewer
    assert c.post("/api/parts", json={"name": "x"}).status_code == 403
    assert c.put("/api/parts/1", json={"name": "x"}).status_code == 403
    assert c.delete("/api/parts/1").status_code == 403


def test_viewer_can_read_parts(client_as):
    assert client_as(VIEWER).get("/api/parts").status_code == 200
```

- [ ] **Step 2: Run to verify it fails**

Run: `pytest tests/test_route_gating.py -v`
Expected: FAIL — `test_every_route_declares_a_minimum_role` lists every route.

- [ ] **Step 3: Gate `main.py`**

Add the import and gate the dashboard:

```python
from auth.permissions import require_viewer
```

```python
@app.get("/", response_class=HTMLResponse,
         dependencies=[Depends(require_viewer)])
def dashboard(request: Request):
    return templates.TemplateResponse(request, "dashboard.html", {})
```

Add `Depends` to the existing `from fastapi import FastAPI, Request` import. Leave `/health` ungated.

- [ ] **Step 4: Gate `printers/router.py`**

Add `from auth.permissions import require_admin, require_operator, require_viewer` and `Depends` to the fastapi import, then add to each decorator:

| Decorator | Add |
| --- | --- |
| `@router.get("/printers", ...)` | `dependencies=[Depends(require_viewer)]` |
| `@router.get("/api/printers", ...)` | `dependencies=[Depends(require_viewer)]` |
| `@router.post("/api/printers", ...)` | `dependencies=[Depends(require_admin)]` |
| `@router.get("/api/printers/{printer_id}", ...)` | `dependencies=[Depends(require_viewer)]` |
| `@router.put("/api/printers/{printer_id}", ...)` | `dependencies=[Depends(require_admin)]` |
| `@router.delete("/api/printers/{printer_id}", ...)` | `dependencies=[Depends(require_admin)]` |
| `@router.get("/api/printers/{printer_id}/status", ...)` | `dependencies=[Depends(require_viewer)]` |
| `@router.post("/api/printers/{printer_id}/command")` | `dependencies=[Depends(require_operator)]` |

Example of the resulting form:

```python
@router.post("/api/printers", response_model=PrinterRead, status_code=201,
             dependencies=[Depends(require_admin)])
def api_create(data: PrinterCreate, db: Session = Depends(get_db)):
```

- [ ] **Step 5: Gate `files/router.py`**

Add `from auth.permissions import require_operator, require_viewer`. Every route gets `dependencies=[Depends(require_operator)]` **except** `GET /api/parts`, which gets `require_viewer` — the request form needs the part list:

```python
@router.get("/api/parts", response_model=list[PartRead],
            dependencies=[Depends(require_viewer)])
def api_list_parts(db: Session = Depends(get_db)):
```

Routes taking `require_operator`: `GET /files`, `GET /api/files`, `POST /api/files/upload`, `GET|PATCH|DELETE /api/files/{file_id}`, `GET /api/files/{file_id}/thumbnail`, `POST /api/files/{file_id}/transfer`, `POST /api/parts`, `PUT /api/parts/{part_id}`, `DELETE /api/parts/{part_id}`.

- [ ] **Step 6: Gate `jobs/router.py`**

Add `from auth.permissions import require_operator, require_viewer`.

`require_viewer`: `GET /jobs`, `GET /api/jobs`, `GET /api/jobs/backlog`, `GET /api/jobs/{job_id}`.

`require_operator`: `POST /api/jobs`, `POST /api/jobs/{job_id}/assign`, `POST /api/jobs/{job_id}/start`, `POST /api/printers/{printer_id}/start-next`, `POST /api/jobs/{job_id}/cancel`, `DELETE /api/jobs/{job_id}`, `POST /api/printers/{printer_id}/queue/reorder`.

- [ ] **Step 7: Gate `camera/router.py` and `stats/router.py`**

Every route in both takes `dependencies=[Depends(require_viewer)]`.

- [ ] **Step 8: Run tests**

Run: `pytest tests/test_route_gating.py -v`
Expected: PASS. `queue_requests` routes will still be reported by the guard test — that is Task 5, so expect its failure to name only `/requests` and `/api/requests*`.

- [ ] **Step 9: Commit**

```bash
git add main.py printers/router.py files/router.py jobs/router.py camera/router.py stats/router.py tests/test_route_gating.py
git commit -m "feat(auth): declare a minimum role on every endpoint"
```

---

### Task 5: Move `queue_requests` onto the shared gate

**Files:**
- Modify: `queue_requests/router.py:24-36, 63-124`
- Test: `tests/test_requests_authz.py`

**Interfaces:**
- Consumes: `require_operator`, `require_requester` (Task 1); `request.state` (Task 3).
- Produces: `queue_requests/router.py` no longer defines `_require_staff`; `_actor` reads `request.state`.

- [ ] **Step 1: Write the failing test**

```python
"""Request-inbox authorization after moving to the shared dependency."""
from __future__ import annotations

from auth.models import ADMIN, OPERATOR, REQUESTER, VIEWER


def test_requester_can_use_the_request_surface(client_as):
    c = client_as(REQUESTER)
    assert c.get("/requests", follow_redirects=False).status_code == 200
    assert c.get("/api/requests").status_code == 200
    r = c.post("/api/requests", json={"part_text": "a widget", "quantity": 2})
    assert r.status_code == 201


def test_viewer_can_also_submit(client_as):
    c = client_as(VIEWER)
    assert c.post("/api/requests",
                  json={"part_text": "a widget", "quantity": 1}).status_code == 201


def test_requester_cannot_approve_or_reject(client_as):
    c = client_as(REQUESTER)
    assert c.post("/api/requests/1/approve", json={"file_id": 1}).status_code == 403
    assert c.post("/api/requests/1/reject", json={}).status_code == 403


def test_viewer_cannot_approve(client_as):
    c = client_as(VIEWER)
    assert c.post("/api/requests/1/approve", json={"file_id": 1}).status_code == 403


def test_requester_only_sees_their_own_requests(client_as):
    mine = client_as(REQUESTER, username="req-a")
    mine.post("/api/requests", json={"part_text": "mine", "quantity": 1})
    other = client_as(REQUESTER, username="req-b")
    assert other.get("/api/requests").json() == []


def test_operator_sees_all_requests(client_as):
    req = client_as(REQUESTER, username="req-c")
    req.post("/api/requests", json={"part_text": "theirs", "quantity": 1})
    op = client_as(OPERATOR, username="op-a")
    assert len(op.get("/api/requests").json()) == 1


def test_requester_can_withdraw_only_their_own(client_as):
    a = client_as(REQUESTER, username="req-d")
    rid = a.post("/api/requests", json={"part_text": "x", "quantity": 1}).json()["id"]
    b = client_as(REQUESTER, username="req-e")
    assert b.delete(f"/api/requests/{rid}").status_code == 403
    assert a.delete(f"/api/requests/{rid}").status_code == 204
```

- [ ] **Step 2: Run to verify it fails**

Run: `pytest tests/test_requests_authz.py -v`
Expected: FAIL — `_actor` reads `request.session.get("role")`, now absent, so staff checks misbehave and `requester_id` filtering breaks.

- [ ] **Step 3: Rewrite the helpers**

In `queue_requests/router.py`, delete `_require_staff` and replace the helper block (lines 24-36) with:

```python
from auth.models import STAFF_ROLES, User
from auth.permissions import require_operator, require_requester


def _actor(request: Request) -> tuple[int | None, str]:
    """(user_id, role) for the current request, as resolved by AuthMiddleware."""
    return getattr(request.state, "user_id", None), \
        getattr(request.state, "role", "") or ""


def _is_staff(role: str) -> bool:
    return role in STAFF_ROLES
```

Keep `_enrich` unchanged.

- [ ] **Step 4: Gate the routes and drop the inline staff checks**

- `GET /requests` → `dependencies=[Depends(require_requester)]`
- `GET /api/requests` → `dependencies=[Depends(require_requester)]`
- `POST /api/requests` → `dependencies=[Depends(require_requester)]`
- `DELETE /api/requests/{request_id}` → `dependencies=[Depends(require_requester)]` (the ownership check inside the handler stays — it is business logic, not a role rule)
- `POST /api/requests/{request_id}/approve` → `dependencies=[Depends(require_operator)]`, and delete the `_require_staff(request)` call from its body
- `POST /api/requests/{request_id}/reject` → `dependencies=[Depends(require_operator)]`, and delete the `_require_staff(request)` call from its body

Also fix the latent signature bug on `api_list` — `request: Request = None` gives a parameter a default that must always be supplied. Reorder so it has no default:

```python
@router.get("/api/requests", response_model=list[RequestRead],
            dependencies=[Depends(require_requester)])
def api_list(request: Request, status: str | None = None,
             db: Session = Depends(get_db)):
```

- [ ] **Step 5: Run tests**

Run: `pytest tests/test_requests_authz.py tests/test_route_gating.py -v`
Expected: PASS — the guard test now reports no ungated routes except `/users*` (Task 8).

- [ ] **Step 6: Commit**

```bash
git add queue_requests/router.py tests/test_requests_authz.py
git commit -m "refactor(requests): use the shared role dependency"
```

---

### Task 6: HTML-friendly 401/403 responses

**Files:**
- Modify: `main.py`
- Test: `tests/test_error_redirects.py`

**Interfaces:**
- Consumes: `request.state.role` (Task 3).
- Produces: an exception handler for `StarletteHTTPException`; `/api/*` responses are unchanged JSON.

- [ ] **Step 1: Write the failing test**

```python
"""A 403 on a page should send the user somewhere useful, not raw JSON."""
from __future__ import annotations

from auth.models import ADMIN, OPERATOR, REQUESTER, VIEWER


def test_viewer_hitting_a_staff_page_is_redirected_home(client_as):
    r = client_as(VIEWER).get("/files", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/"


def test_requester_hitting_a_viewer_page_is_redirected_to_requests(client_as):
    r = client_as(REQUESTER).get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/requests"


def test_api_403_stays_json(client_as):
    r = client_as(VIEWER).get("/api/files")
    assert r.status_code == 403
    assert r.json()["detail"] == "Not authorized"


def test_redirects_terminate(client_as):
    """A redirect must land somewhere the role can actually load."""
    assert client_as(REQUESTER).get("/", follow_redirects=True).status_code == 200
    assert client_as(VIEWER).get("/files", follow_redirects=True).status_code == 200


def test_genuine_404_is_untouched(client_as):
    assert client_as(ADMIN).get("/api/printers/9999").status_code == 404
```

- [ ] **Step 2: Run to verify it fails**

Run: `pytest tests/test_error_redirects.py -v`
Expected: FAIL — the page 403s with JSON instead of redirecting.

- [ ] **Step 3: Add the handler to `main.py`**

```python
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import RedirectResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from auth.models import REQUESTER


@app.exception_handler(StarletteHTTPException)
async def auth_aware_http_exception_handler(request: Request,
                                            exc: StarletteHTTPException):
    """Turn an auth failure on a page into a redirect.

    APIs keep their JSON body so static/js/app.js error handling is unchanged.
    This is presentation only — the dependencies already refused the request.
    """
    is_page = not request.url.path.startswith("/api/")
    if is_page and exc.status_code == 401:
        return RedirectResponse("/login", status_code=302)
    if is_page and exc.status_code == 403:
        role = getattr(request.state, "role", None)
        # Send them to the most capable page their role can actually load.
        return RedirectResponse("/requests" if role == REQUESTER else "/",
                                status_code=302)
    return await http_exception_handler(request, exc)
```

- [ ] **Step 4: Run tests**

Run: `pytest tests/test_error_redirects.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add main.py tests/test_error_redirects.py
git commit -m "feat(auth): redirect page-level 401/403 instead of returning JSON"
```

---

### Task 7: Entra hardening — pin the tenant, drop email matching

**Files:**
- Modify: `auth/oauth.py:23-27`, `auth/service.py:76-105` (`upsert_oauth_user`), `auth/router.py:75-90` (callback), `.env.example:18-27`
- Test: `tests/test_oauth_security.py`

**Interfaces:**
- Consumes: `create_user`, `REQUESTER` (Tasks 1-2).
- Produces: `microsoft_configured() -> bool` additionally requires a pinned tenant. `upsert_oauth_user(db, *, sub, email, name) -> User` matches on `oauth_sub` only and raises `ValueError` on a blank `sub`.

- [ ] **Step 1: Write the failing test**

```python
"""OAuth must not be a route to an existing account's privileges."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
from auth.models import ADMIN, REQUESTER, User
from auth import oauth
from auth import service as auth_service
from core.config import settings


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


@pytest.fixture
def oauth_enabled(monkeypatch):
    monkeypatch.setattr(settings, "ms_oauth_enabled", True)
    monkeypatch.setattr(settings, "ms_client_id", "cid")
    monkeypatch.setattr(settings, "ms_client_secret", "secret")


@pytest.mark.parametrize("tenant", ["common", "organizations", "consumers", ""])
def test_multi_tenant_values_refuse_to_enable_oauth(oauth_enabled, monkeypatch,
                                                    tenant):
    """With 'common', any Microsoft account on earth can complete the flow."""
    monkeypatch.setattr(settings, "ms_tenant_id", tenant)
    assert oauth.microsoft_configured() is False


def test_a_pinned_tenant_enables_oauth(oauth_enabled, monkeypatch):
    monkeypatch.setattr(settings, "ms_tenant_id",
                        "8f4c1e22-0000-4a1b-9c3d-abcdef123456")
    assert oauth.microsoft_configured() is True


def test_oauth_never_adopts_an_existing_account_by_email(db):
    """The takeover path: matching on email handed over that account's role."""
    admin = auth_service.create_user(db, "boss", "pw", role=ADMIN,
                                     email="boss@corp.com")

    user = auth_service.upsert_oauth_user(db, sub="ms-outsider-1",
                                          email="boss@corp.com", name="Not Boss")

    assert user.id != admin.id
    assert user.role == REQUESTER
    assert db.get(User, admin.id).oauth_sub is None


def test_repeat_login_matches_on_subject(db):
    first = auth_service.upsert_oauth_user(db, sub="ms-1",
                                           email="a@corp.com", name="A")
    again = auth_service.upsert_oauth_user(db, sub="ms-1",
                                           email="a@corp.com", name="A")
    assert first.id == again.id


def test_email_change_is_tracked_on_the_same_subject(db):
    first = auth_service.upsert_oauth_user(db, sub="ms-2", email="old@corp.com",
                                           name="B")
    again = auth_service.upsert_oauth_user(db, sub="ms-2", email="new@corp.com",
                                            name="B")
    assert first.id == again.id and again.email == "new@corp.com"


def test_new_oauth_users_get_the_lowest_role(db):
    assert auth_service.upsert_oauth_user(
        db, sub="ms-3", email="c@corp.com", name="C").role == REQUESTER


def test_blank_subject_is_rejected(db):
    with pytest.raises(ValueError):
        auth_service.upsert_oauth_user(db, sub="", email="d@corp.com", name="D")


def test_usernames_stay_unique_across_similar_emails(db):
    a = auth_service.upsert_oauth_user(db, sub="ms-4", email="sam@corp.com",
                                       name="Sam")
    b = auth_service.upsert_oauth_user(db, sub="ms-5", email="sam@other.com",
                                       name="Sam")
    assert a.username != b.username
```

- [ ] **Step 2: Run to verify it fails**

Run: `pytest tests/test_oauth_security.py -v`
Expected: FAIL — `test_multi_tenant_values_refuse_to_enable_oauth` and `test_oauth_never_adopts_an_existing_account_by_email` both fail.

- [ ] **Step 3: Pin the tenant in `auth/oauth.py`**

```python
# Tenant values that let ANY Microsoft account (personal or any organisation)
# complete the flow. Combined with user provisioning that would mean anyone on
# the internet can obtain an account here, so we refuse to enable OAuth at all
# rather than degrade quietly.
_MULTI_TENANT = {"common", "organizations", "consumers"}


def microsoft_configured() -> bool:
    """True only when the operator has supplied real, single-tenant creds."""
    tenant = (settings.ms_tenant_id or "").strip().lower()
    if not (settings.ms_oauth_enabled and settings.ms_client_id
            and settings.ms_client_secret):
        return False
    if tenant in _MULTI_TENANT or not tenant:
        logger.error(
            "Microsoft login is enabled but MS_TENANT_ID is %r — refusing to "
            "start the flow. Set it to your tenant GUID; a multi-tenant value "
            "would let any Microsoft account sign in.",
            settings.ms_tenant_id)
        return False
    return True
```

- [ ] **Step 4: Match on subject only in `auth/service.py`**

Replace `upsert_oauth_user` entirely:

```python
def upsert_oauth_user(db: Session, *, sub: str, email: str | None,
                      name: str | None) -> User:
    """Find or create the local user backing a Microsoft (OAuth) identity.

    Matched ONLY by external subject. Email is deliberately NOT used to adopt a
    pre-existing local account: an email claim is an assertion about identity,
    not proof of it, so matching on it let any Microsoft account whose email
    happened to equal a local admin's inherit that admin's role. Linking an
    Entra identity to an existing account is an explicit admin action instead
    (users.service.link_oauth_identity).

    New users always get the least-privileged role; an admin promotes them.
    """
    if not sub:
        raise ValueError("OAuth subject (sub) is required")

    user = db.scalar(select(User).where(User.oauth_sub == sub))
    if user is not None:
        if email and user.email != email:
            user.email = email
            db.commit()
        return user

    base = (email or name or "user").split("@")[0][:56] or "user"
    username = base
    n = 1
    while get_by_username(db, username):
        n += 1
        username = f"{base}{n}"
    user = create_user(db, username, password=None, role=REQUESTER,
                       email=email, oauth_sub=sub)
    logger.info("Provisioned OAuth user '%s' (%s) as %s", username, email,
                REQUESTER)
    return user
```

- [ ] **Step 5: Require the claims in the callback**

In `auth/router.py`'s `microsoft_callback`, replace the claim-extraction block:

```python
    sub = claims.get("sub") or ""
    email = claims.get("email") or claims.get("preferred_username")
    name = claims.get("name")
    if not sub or not email:
        logger.warning("Microsoft OAuth callback missing sub/email claims")
        return RedirectResponse(url="/login?error=Microsoft+sign-in+failed",
                                status_code=302)
    user = service.upsert_oauth_user(db, sub=sub, email=email, name=name)
```

- [ ] **Step 6: Update `.env.example`**

Replace the `MS_TENANT_ID` line and add a note:

```
# MUST be your tenant GUID. 'common' / 'organizations' / 'consumers' are
# REFUSED: they would let any Microsoft account in the world sign in.
MS_TENANT_ID=
# A first Entra sign-in always creates a NEW least-privileged 'requester'
# account — it never adopts an existing local account by email. An admin
# promotes or links it from /users.
```

- [ ] **Step 7: Run tests**

Run: `pytest tests/test_oauth_security.py -v`
Expected: PASS

- [ ] **Step 8: Commit**

```bash
git add auth/oauth.py auth/service.py auth/router.py .env.example tests/test_oauth_security.py
git commit -m "fix(auth): pin Entra tenant and stop adopting accounts by email"
```

---

### Task 8: `/users` admin API

**Files:**
- Create: `users/__init__.py`, `users/schemas.py`, `users/service.py`, `users/router.py`
- Modify: `main.py` (include the router)
- Test: `tests/test_users_admin.py`

**Interfaces:**
- Consumes: `User`, `ROLES`, `ADMIN` (Tasks 1-2); `require_admin` (Task 1).
- Produces:
  - `users.service.list_users(db) -> list[User]`
  - `users.service.update_user(db, user, *, role=None, is_active=None, actor_id) -> User`
  - `users.service.link_oauth_identity(db, target, source, actor_id) -> User`
  - `users.service.UserAdminError(Exception)`
  - Endpoints `GET /users`, `GET /api/users`, `POST /api/users`, `PATCH /api/users/{id}`, `POST /api/users/{id}/link-oauth`.

- [ ] **Step 1: Write the failing test**

```python
"""Admin user management, including the guardrails that prevent lockout."""
from __future__ import annotations

import pytest

from auth.models import ADMIN, OPERATOR, REQUESTER, VIEWER, User
from core.database import SessionLocal


def _users(client):
    return {u["username"]: u for u in client.get("/api/users").json()}


def test_only_admins_reach_the_users_api(client_as):
    assert client_as(OPERATOR).get("/api/users").status_code == 403
    assert client_as(VIEWER).get("/api/users").status_code == 403
    assert client_as(REQUESTER).get("/api/users").status_code == 403
    assert client_as(ADMIN).get("/api/users").status_code == 200


def test_listing_exposes_no_password_hash(client_as):
    body = client_as(ADMIN).get("/api/users").json()
    assert body and all("password_hash" not in u for u in body)


def test_admin_can_promote_a_user(client_as):
    c = client_as(ADMIN, username="admin-1")
    with SessionLocal() as db:
        from auth import service as auth_service
        target = auth_service.create_user(db, "newbie", "pw", role=REQUESTER)
        tid = target.id
    r = c.patch(f"/api/users/{tid}", json={"role": VIEWER})
    assert r.status_code == 200 and r.json()["role"] == VIEWER


def test_cannot_demote_the_last_admin(client_as):
    c = client_as(ADMIN, username="only-admin")
    r = c.patch(f"/api/users/{c.user_id}", json={"role": VIEWER})
    assert r.status_code == 409
    assert "last admin" in r.json()["detail"].lower()


def test_cannot_disable_yourself(client_as):
    c = client_as(ADMIN, username="admin-2")
    r = c.patch(f"/api/users/{c.user_id}", json={"is_active": False})
    assert r.status_code == 409


def test_cannot_change_your_own_role(client_as):
    c = client_as(ADMIN, username="admin-3")
    r = c.patch(f"/api/users/{c.user_id}", json={"role": OPERATOR})
    assert r.status_code == 409


def test_rejects_an_unknown_role(client_as):
    c = client_as(ADMIN, username="admin-4")
    with SessionLocal() as db:
        from auth import service as auth_service
        tid = auth_service.create_user(db, "t1", "pw").id
    assert c.patch(f"/api/users/{tid}", json={"role": "wizard"}).status_code == 422


def test_admin_can_create_a_local_user(client_as):
    c = client_as(ADMIN, username="admin-5")
    r = c.post("/api/users", json={"username": "fresh", "password": "pw",
                                   "role": OPERATOR})
    assert r.status_code == 201 and r.json()["role"] == OPERATOR


def test_duplicate_username_is_rejected(client_as):
    c = client_as(ADMIN, username="admin-6")
    c.post("/api/users", json={"username": "dupe", "password": "pw"})
    assert c.post("/api/users",
                  json={"username": "dupe", "password": "pw"}).status_code == 409


def test_link_oauth_moves_the_identity_and_removes_the_source(client_as):
    c = client_as(ADMIN, username="admin-7")
    with SessionLocal() as db:
        from auth import service as auth_service
        local = auth_service.create_user(db, "jason.local", "pw", role=ADMIN)
        entra = auth_service.upsert_oauth_user(db, sub="ms-abc",
                                               email="jason@corp.com",
                                               name="Jason")
        local_id, entra_id = local.id, entra.id

    r = c.post(f"/api/users/{local_id}/link-oauth", json={"source_id": entra_id})
    assert r.status_code == 200

    with SessionLocal() as db:
        assert db.get(User, local_id).oauth_sub == "ms-abc"
        assert db.get(User, local_id).email == "jason@corp.com"
        assert db.get(User, local_id).role == ADMIN   # keeps its authority
        assert db.get(User, entra_id) is None         # source consumed


def test_link_refuses_when_the_source_has_history(client_as):
    """Deleting an account with request history would rewrite that history."""
    c = client_as(ADMIN, username="admin-8")
    with SessionLocal() as db:
        from auth import service as auth_service
        from queue_requests.models import PartRequest
        local = auth_service.create_user(db, "target-1", "pw", role=OPERATOR)
        entra = auth_service.upsert_oauth_user(db, sub="ms-def",
                                               email="e@corp.com", name="E")
        db.add(PartRequest(requester_id=entra.id, part_text="x", quantity=1))
        db.commit()
        local_id, entra_id = local.id, entra.id

    r = c.post(f"/api/users/{local_id}/link-oauth", json={"source_id": entra_id})
    assert r.status_code == 409

    with SessionLocal() as db:
        assert db.get(User, entra_id) is not None


def test_link_refuses_a_source_with_no_oauth_identity(client_as):
    c = client_as(ADMIN, username="admin-9")
    with SessionLocal() as db:
        from auth import service as auth_service
        local = auth_service.create_user(db, "target-2", "pw")
        plain = auth_service.create_user(db, "plain-1", "pw")
        local_id, plain_id = local.id, plain.id
    r = c.post(f"/api/users/{local_id}/link-oauth", json={"source_id": plain_id})
    assert r.status_code == 409
```

- [ ] **Step 2: Run to verify it fails**

Run: `pytest tests/test_users_admin.py -v`
Expected: FAIL — every request 404s; `users/` does not exist.

- [ ] **Step 3: Write `users/schemas.py`**

```python
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from auth.models import ROLES


class UserRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    username: str
    email: str | None
    role: str
    is_active: bool
    created_at: datetime
    # Derived for the UI: a local account can reset a password, an Entra one
    # cannot. password_hash itself is never exposed.
    auth_type: str = "local"


class UserCreate(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1)
    role: str = "requester"

    # A field_validator (not model_post_init): pydantic wraps validator errors
    # into a ValidationError, which FastAPI turns into a 422. A ValueError
    # raised from model_post_init propagates uncaught and 500s instead.
    @field_validator("role")
    @classmethod
    def _known_role(cls, v: str) -> str:
        if v not in ROLES:
            raise ValueError(f"Unknown role {v!r}; expected one of {ROLES}")
        return v


class UserUpdate(BaseModel):
    role: str | None = None
    is_active: bool | None = None

    @field_validator("role")
    @classmethod
    def _known_role(cls, v: str | None) -> str | None:
        if v is not None and v not in ROLES:
            raise ValueError(f"Unknown role {v!r}; expected one of {ROLES}")
        return v


class LinkOAuthRequest(BaseModel):
    # The auto-provisioned Entra account whose identity moves onto the target.
    source_id: int
```

- [ ] **Step 4: Write `users/service.py`**

```python
"""User administration. Framework-agnostic.

Guardrails live here rather than in the router so they hold for every caller,
including scripts.
"""
from __future__ import annotations

import logging

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from auth.models import ADMIN, ROLES, User

logger = logging.getLogger(__name__)


class UserAdminError(Exception):
    """Expected user-administration failure (mapped to HTTP 409)."""


def list_users(db: Session) -> list[User]:
    return list(db.scalars(select(User).order_by(User.username)))


def get(db: Session, user_id: int) -> User | None:
    return db.get(User, user_id)


def _active_admin_count(db: Session) -> int:
    return db.scalar(
        select(func.count()).select_from(User)
        .where(User.role == ADMIN, User.is_active.is_(True))
    ) or 0


def update_user(db: Session, user: User, *, role: str | None = None,
                is_active: bool | None = None, actor_id: int | None) -> User:
    """Change a user's role and/or enabled state.

    Refuses the two changes that can lock everyone out of the app: removing the
    final active admin, and editing your own authority.
    """
    if role is not None and role not in ROLES:
        raise UserAdminError(f"Unknown role '{role}'")

    if user.id == actor_id and (role is not None or is_active is False):
        raise UserAdminError(
            "You cannot change your own role or disable your own account.")

    losing_admin = (
        (role is not None and role != ADMIN and user.role == ADMIN)
        or (is_active is False and user.role == ADMIN and user.is_active)
    )
    if losing_admin and _active_admin_count(db) <= 1:
        raise UserAdminError(
            "This is the last admin — promote another user first.")

    if role is not None:
        user.role = role
    if is_active is not None:
        user.is_active = is_active
    db.commit()
    db.refresh(user)
    logger.info("user %s updated by %s (role=%s active=%s)", user.id, actor_id,
                user.role, user.is_active)
    return user


def link_oauth_identity(db: Session, target: User, source: User,
                        actor_id: int | None) -> User:
    """Move `source`'s Entra identity onto `target`, then delete `source`.

    Used when someone with an existing local account signs in via Entra for the
    first time: that sign-in provisions a fresh account, and an admin adopts its
    identity here. Deliberately narrow — this is a link primitive, not a general
    account merge, so it refuses any source that owns history.
    """
    if source.id == target.id:
        raise UserAdminError("Source and target are the same account.")
    if not source.oauth_sub:
        raise UserAdminError("That account has no Microsoft identity to link.")
    if target.oauth_sub:
        raise UserAdminError(
            f"'{target.username}' is already linked to a Microsoft identity.")

    # Local import avoids a users<->queue_requests import cycle.
    from queue_requests.models import PartRequest

    referenced = db.scalar(
        select(func.count()).select_from(PartRequest).where(
            (PartRequest.requester_id == source.id)
            | (PartRequest.decided_by_id == source.id))
    ) or 0
    if referenced:
        raise UserAdminError(
            f"'{source.username}' has {referenced} request(s) attached and "
            "cannot be consumed — disable it instead.")

    target.oauth_sub = source.oauth_sub
    if source.email:
        target.email = source.email
    db.delete(source)
    db.commit()
    db.refresh(target)
    logger.info("linked Microsoft identity %s onto user %s (by %s)",
                target.oauth_sub, target.id, actor_id)
    return target
```

- [ ] **Step 5: Write `users/router.py`**

```python
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from auth import service as auth_service
from auth.permissions import require_admin
from core.database import get_db
from core.templates import templates
from users import service
from users.schemas import LinkOAuthRequest, UserCreate, UserRead, UserUpdate
from users.service import UserAdminError

router = APIRouter()


def _read(user) -> UserRead:
    out = UserRead.model_validate(user)
    out.auth_type = "entra" if user.oauth_sub else "local"
    return out


@router.get("/users", response_class=HTMLResponse, include_in_schema=False,
            dependencies=[Depends(require_admin)])
def users_page(request: Request):
    return templates.TemplateResponse(request, "users.html", {})


@router.get("/api/users", response_model=list[UserRead],
            dependencies=[Depends(require_admin)])
def api_list(db: Session = Depends(get_db)):
    return [_read(u) for u in service.list_users(db)]


@router.post("/api/users", response_model=UserRead, status_code=201,
             dependencies=[Depends(require_admin)])
def api_create(data: UserCreate, db: Session = Depends(get_db)):
    try:
        user = auth_service.create_user(db, data.username, data.password,
                                        role=data.role)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return _read(user)


@router.patch("/api/users/{user_id}", response_model=UserRead,
              dependencies=[Depends(require_admin)])
def api_update(user_id: int, data: UserUpdate, request: Request,
               db: Session = Depends(get_db)):
    user = service.get(db, user_id)
    if not user:
        raise HTTPException(404, "User not found")
    try:
        user = service.update_user(db, user, role=data.role,
                                   is_active=data.is_active,
                                   actor_id=request.state.user_id)
    except UserAdminError as exc:
        raise HTTPException(409, str(exc))
    return _read(user)


@router.post("/api/users/{user_id}/link-oauth", response_model=UserRead,
             dependencies=[Depends(require_admin)])
def api_link_oauth(user_id: int, data: LinkOAuthRequest, request: Request,
                   db: Session = Depends(get_db)):
    target = service.get(db, user_id)
    source = service.get(db, data.source_id)
    if not target or not source:
        raise HTTPException(404, "User not found")
    try:
        target = service.link_oauth_identity(db, target, source,
                                            actor_id=request.state.user_id)
    except UserAdminError as exc:
        raise HTTPException(409, str(exc))
    return _read(target)
```

- [ ] **Step 6: Create `users/__init__.py` (empty) and register the router**

In `main.py`, add the import and include:

```python
from users.router import router as users_router
```

```python
app.include_router(users_router)
```

- [ ] **Step 7: Add the `/users` routes to the gating test**

In `tests/test_route_gating.py`, extend `MATRIX` so the guard and matrix tests
cover the new router:

```python
MATRIX += [
    ("GET", "/users", ADMIN),
    ("GET", "/api/users", ADMIN),
    ("POST", "/api/users", ADMIN),
    ("PATCH", "/api/users/1", ADMIN),
    ("POST", "/api/users/1/link-oauth", ADMIN),
]
```

- [ ] **Step 8: Run tests**

Run: `pytest tests/test_users_admin.py tests/test_route_gating.py -v`
Expected: PASS, and `test_every_route_declares_a_minimum_role` now reports zero ungated routes across the whole app.

- [ ] **Step 9: Commit**

```bash
git add users/ main.py tests/test_users_admin.py tests/test_route_gating.py
git commit -m "feat(users): admin user management with lockout guardrails"
```

---

### Task 9: `/users` page

**Files:**
- Create: `templates/users.html`
- Test: manual (page render is covered by `GET /users` in the gating test)

**Interfaces:**
- Consumes: `GET/POST /api/users`, `PATCH /api/users/{id}`, `POST /api/users/{id}/link-oauth` (Task 8); `esc()` from `static/js/app.js`.
- Produces: nothing other tasks depend on.

- [ ] **Step 1: Write `templates/users.html`**

Follow `templates/printers.html`'s structure. Every interpolated value goes through `esc()`.

```html
{% extends "base.html" %}
{% block title %}Users — PrintMe{% endblock %}
{% block content %}
<div class="page-head">
  <h1>Users</h1>
  <button id="add-btn" class="btn">+ Add user</button>
</div>
<div id="status" class="muted"></div>
<div class="tbl-wrap">
<table class="tbl">
  <thead><tr><th>User</th><th>Email</th><th>Sign-in</th><th>Role</th>
    <th>Active</th><th></th></tr></thead>
  <tbody id="users-body"></tbody>
</table>
</div>

<dialog id="add-dialog">
  <form id="add-form">
    <h2>Add a local user</h2>
    <label>Username<input id="in-username" required></label>
    <label>Password<input id="in-password" type="password" required></label>
    <label>Role<select id="in-role">
      <option value="requester">requester — submit requests only</option>
      <option value="viewer">viewer — see the fleet, cannot start prints</option>
      <option value="operator">operator — run the fleet</option>
      <option value="admin">admin — everything</option>
    </select></label>
    <div class="dialog-actions">
      <button type="button" id="add-cancel" class="btn ghost">Cancel</button>
      <button class="btn">Create</button>
    </div>
    <div id="add-error" class="alert-error" style="display:none"></div>
  </form>
</dialog>

<style>
.page-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:18px}
.tbl{width:100%;border-collapse:collapse;font-size:14px}
.tbl th{text-align:left;color:var(--muted);font-size:12px;padding:8px;border-bottom:1px solid var(--border)}
.tbl td{padding:8px;border-bottom:1px solid var(--border)}
.badge{font-size:11px;padding:2px 8px;border-radius:999px;border:1px solid var(--border)}
.badge.entra{background:rgba(59,130,246,.15);color:#93c5fd;border-color:#3b82f6}
.inactive{opacity:.5}
dialog{background:var(--panel);color:var(--text);border:1px solid var(--border);border-radius:12px;padding:24px;width:380px}
dialog::backdrop{background:#000a}
dialog form{display:flex;flex-direction:column;gap:12px}
dialog label{display:flex;flex-direction:column;gap:5px;font-size:13px;color:var(--muted)}
.dialog-actions{display:flex;gap:8px;justify-content:flex-end}
</style>
{% endblock %}

{% block scripts %}
<script>
const ROLES = ['requester', 'viewer', 'operator', 'admin'];
let users = [];

function setStatus(t){ document.getElementById('status').textContent = t; }

async function loadAll(){
  users = await api('/api/users');
  render();
}

function render(){
  const body = document.getElementById('users-body');
  body.innerHTML = '';
  for (const u of users) {
    const tr = document.createElement('tr');
    if (!u.is_active) tr.className = 'inactive';
    const opts = ROLES.map(r =>
      `<option value="${esc(r)}" ${r === u.role ? 'selected' : ''}>${esc(r)}</option>`
    ).join('');
    tr.innerHTML = `
      <td>${esc(u.username)}</td>
      <td class="muted">${esc(u.email || '—')}</td>
      <td>${u.auth_type === 'entra'
             ? '<span class="badge entra">Microsoft</span>'
             : '<span class="badge">local</span>'}</td>
      <td><select class="role-sel" data-id="${esc(u.id)}">${opts}</select></td>
      <td><input type="checkbox" class="active-chk" data-id="${esc(u.id)}"
                 ${u.is_active ? 'checked' : ''}></td>
      <td><div class="rowbtns" data-id="${esc(u.id)}"></div></td>`;
    body.appendChild(tr);

    // Offer "adopt identity" on unlinked local accounts when a spare Entra
    // account exists — the rollout path when someone's first Entra sign-in
    // created a second account.
    const spare = users.filter(o => o.auth_type === 'entra' && o.id !== u.id);
    if (u.auth_type === 'local' && spare.length) {
      const btn = document.createElement('button');
      btn.className = 'btn sm ghost';
      btn.textContent = 'Link Microsoft…';
      btn.onclick = () => linkPrompt(u, spare);
      tr.querySelector('.rowbtns').appendChild(btn);
    }
  }

  body.querySelectorAll('.role-sel').forEach(s => s.onchange = () =>
    patch(s.dataset.id, { role: s.value }));
  body.querySelectorAll('.active-chk').forEach(c => c.onchange = () =>
    patch(c.dataset.id, { is_active: c.checked }));
}

async function patch(id, payload){
  setStatus('Saving…');
  try {
    await api(`/api/users/${id}`, { method: 'PATCH', body: JSON.stringify(payload) });
    setStatus('✓ Saved.');
  } catch (e) { setStatus('✗ ' + e.message); }
  loadAll();
}

async function linkPrompt(target, spare){
  const choice = prompt(
    `Adopt which Microsoft identity into "${target.username}"?\n\n` +
    spare.map(s => `${s.id}: ${s.username} (${s.email || 'no email'})`).join('\n') +
    '\n\nEnter the id:');
  if (!choice) return;
  setStatus('Linking…');
  try {
    await api(`/api/users/${target.id}/link-oauth`,
              { method: 'POST', body: JSON.stringify({ source_id: +choice }) });
    setStatus('✓ Linked.');
  } catch (e) { setStatus('✗ ' + e.message); }
  loadAll();
}

const dlg = document.getElementById('add-dialog');
document.getElementById('add-btn').onclick = () => {
  document.getElementById('add-error').style.display = 'none';
  dlg.showModal();
};
document.getElementById('add-cancel').onclick = () => dlg.close();
document.getElementById('add-form').addEventListener('submit', async e => {
  e.preventDefault();
  const err = document.getElementById('add-error');
  err.style.display = 'none';
  try {
    await api('/api/users', { method: 'POST', body: JSON.stringify({
      username: document.getElementById('in-username').value,
      password: document.getElementById('in-password').value,
      role: document.getElementById('in-role').value,
    })});
    dlg.close();
    document.getElementById('add-form').reset();
    loadAll();
  } catch (ex) { err.textContent = ex.message; err.style.display = 'block'; }
});

loadAll();
</script>
{% endblock %}
```

- [ ] **Step 2: Verify the page renders**

Run: `pytest tests/test_route_gating.py -k "users or matrix" -v`
Expected: PASS — `GET /users` returns 200 for admin, 403 below.

- [ ] **Step 3: Commit**

```bash
git add templates/users.html
git commit -m "feat(users): admin users page"
```

---

### Task 10: Hide controls a viewer cannot use

**Files:**
- Modify: `templates/jobs.html`, `templates/printers.html`, `templates/requests.html`, `templates/dashboard.html`
- Test: `tests/test_viewer_ui.py`

**Interfaces:**
- Consumes: `request.state.role` (Task 3).
- Produces: nothing other tasks depend on.

The server already refuses these actions; hiding them stops the UI offering what it will reject.

- [ ] **Step 1: Write the failing test**

```python
"""A viewer's pages must not render controls the server will refuse."""
from __future__ import annotations

from auth.models import ADMIN, OPERATOR, VIEWER


def test_viewer_jobs_page_has_no_action_controls(client_as):
    html = client_as(VIEWER).get("/jobs").text
    assert "CAN_OPERATE = false" in html
    assert "+ Add to queue" not in html


def test_operator_jobs_page_has_action_controls(client_as):
    html = client_as(OPERATOR).get("/jobs").text
    assert "CAN_OPERATE = true" in html
    assert "+ Add to queue" in html


def test_viewer_nav_hides_files_and_users(client_as):
    html = client_as(VIEWER).get("/").text
    assert 'href="/files"' not in html
    assert 'href="/users"' not in html
    assert 'href="/printers"' in html


def test_admin_nav_shows_users(client_as):
    assert 'href="/users"' in client_as(ADMIN).get("/").text
```

- [ ] **Step 2: Run to verify it fails**

Run: `pytest tests/test_viewer_ui.py -v`
Expected: FAIL — `CAN_OPERATE` is not defined anywhere.

- [ ] **Step 3: Expose the capability flag to page scripts**

In `templates/jobs.html`, at the top of the `{% block scripts %}` `<script>`:

```javascript
const CAN_OPERATE = {{ 'true' if request.state.role in ('admin', 'operator') else 'false' }};
```

Wrap the add button in `{% block content %}`:

```html
{% if request.state.role in ('admin', 'operator') %}
<button id="add-btn" class="btn">+ Add to queue</button>
{% endif %}
```

Guard the button's handler, since the element no longer exists for a viewer.
Replace the whole `document.getElementById('add-btn').onclick = () => {…}`
assignment (currently at `templates/jobs.html:216-224`) with:

```javascript
const addBtn = document.getElementById('add-btn');
if (addBtn) addBtn.onclick = () => {
  document.getElementById('sel-printer').innerHTML=
    '<option value="">— General queue —</option>'
    +printers.map(p=>`<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('');
  document.getElementById('in-copies').value=1;
  const vf=files.filter(f=>f.verified);
  document.getElementById('sel-file').innerHTML=vf.map(f=>`<option value="${esc(f.id)}" data-plate="${esc(f.selected_plate)}" data-qty="${esc(f.quantity_per_print)}">${esc(f.original_filename)}</option>`).join('');
  syncFileDefaults(); dlg.showModal();
};
```

The dialog's `add-cancel` and `add-form` handlers below it also reference
elements inside the `{% if %}`-gated markup only if you moved the `<dialog>`;
leave the `<dialog>` outside the conditional so those keep resolving, and only
the trigger button is conditional.

- [ ] **Step 4: Suppress the per-row action controls**

In `render()`, the start/cancel/reorder/delete markup becomes conditional. Replace the `.pq-head` start-next button interpolation with:

```javascript
        ${CAN_OPERATE ? `<button class="btn sm start-next" ${(queue.length&&!active&&s.online)?'':'disabled'}>▶ Start next</button>` : ''}
```

In the active-job block, the cancel button:

```javascript
        ${CAN_OPERATE ? `<button class="btn sm danger cancel" data-id="${esc(active.id)}">Cancel</button>` : ''}
```

In the queue-row block, replace the four buttons with:

```javascript
        ${CAN_OPERATE ? `
        <button class="btn sm ghost up" data-id="${esc(j.id)}" ${i===0?'disabled':''}>▲</button>
        <button class="btn sm ghost down" data-id="${esc(j.id)}" ${i===queue.length-1?'disabled':''}>▼</button>
        <button class="btn sm start-one" data-id="${esc(j.id)}" ${(!active&&s.online)?'':'disabled'}>Start</button>
        <button class="btn sm ghost del" data-id="${esc(j.id)}">✕</button>` : ''}
```

The `el.querySelector('.start-next').onclick = …` line then needs a null guard:

```javascript
    const startNext = el.querySelector('.start-next');
    if (startNext) startNext.onclick=()=>act(`/api/printers/${p.id}/start-next`,'POST');
```

Apply the same `${CAN_OPERATE ? … : ''}` treatment to the backlog row's assign `<select>` and delete button in `renderBacklog()`.

- [ ] **Step 5: Do the same for the other pages**

- `templates/printers.html`: add the same `CAN_OPERATE` constant plus `const CAN_ADMIN = {{ 'true' if request.state.role == 'admin' else 'false' }};`. Gate pause/resume/stop on `CAN_OPERATE`, and add/edit/delete-printer on `CAN_ADMIN`.
- `templates/requests.html`: replace `const STAFF = ROLE !== 'requester';` with `const STAFF = {{ 'true' if request.state.role in ('admin', 'operator') else 'false' }};` — the old expression would treat a viewer as staff and render approve/reject buttons that 403.
- `templates/dashboard.html`: no action controls; no change needed beyond the nav already handled in Task 3.

- [ ] **Step 6: Run the full suite**

Run: `pytest -v`
Expected: PASS, all tasks' tests green.

- [ ] **Step 7: Commit**

```bash
git add templates/jobs.html templates/printers.html templates/requests.html tests/test_viewer_ui.py
git commit -m "feat(ui): hide controls a viewer's role cannot use"
```

---

### Task 11: Documentation

**Files:**
- Modify: `README.md`, `architecture.md`, `todos.md`, `todos_log.md`

- [ ] **Step 1: Document the role model in `README.md`**

Add this section after the existing auth/setup content:

```markdown
## Roles

Four roles, each a superset of the one below it. An admin assigns them from
`/users`.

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

`viewer` is for people who need to see the shop floor and request parts but must
not drive the machines. `requester` sees only the request form.

## Microsoft (Entra ID) login

Set `MS_OAUTH_ENABLED=true`, `MS_CLIENT_ID`, `MS_CLIENT_SECRET`, and
`MS_TENANT_ID` in `.env`, with a Web redirect URI of
`<your-base-url>/auth/microsoft/callback` in the Azure app registration.
Scopes: `openid email profile` — no group claims needed, since roles are
assigned in-app.

`MS_TENANT_ID` **must be your tenant GUID.** `common`, `organizations` and
`consumers` are refused outright: they would let any Microsoft account in the
world sign in.

A first Entra sign-in always creates a **new** least-privileged `requester`
account. It never adopts an existing local account by email — an email claim is
an assertion of identity, not proof of it, and matching on it would let any
account whose email equalled an admin's inherit that admin's role. To attach an
Entra identity to an existing local account, use "Link Microsoft…" on `/users`.
```

- [ ] **Step 2: Document the authorization pattern in `architecture.md`**

Add a section after "Request Pipeline (middleware order)":

```markdown
## Authorization

Two layers, each owning its rule exactly once:

- **`AuthMiddleware`** answers *who are you*. It resolves the user from the
  session's `user_id`, reads the live role from the DB, and puts `user_id` /
  `role` / `username` on `request.state`. It makes no role→resource decisions.
- **`Depends(require_role(...))`** answers *may you do this*, declared per
  endpoint. `auth/permissions.py` holds the ordered hierarchy
  (`requester < viewer < operator < admin`).

Role never travels in the session cookie: a cookie value that must be
authoritative is one that will go stale, and promotion has to take effect on the
next request.

`tests/test_route_gating.py` walks `app.routes` and fails if any route lacks a
gate, so a new endpoint cannot ship ungated. Add genuinely public paths to that
test's `PUBLIC_PATHS`.

The HTML pages are empty shells — all data arrives over the JSON APIs, so the
API gates are the security boundary and the page-level redirect is UX only.
```

- [ ] **Step 3: Close out the todo**

Mark #22 done in `todos.md` and add a `## Triaged 2026-07-24 (batch 5 — #22)` entry to `todos_log.md` summarising the role model, the dependency-based gate, the guard test, and the Entra hardening.

- [ ] **Step 4: Commit**

```bash
git add README.md architecture.md todos.md todos_log.md
git commit -m "docs: document the role model and authorization pattern"
```

---

## Verification

Before declaring done:

```bash
pytest -v                        # everything green
grep -rn "is_admin" --include="*.py" . | grep -v alembic/  # only the property
grep -rn "session.get('role')\|session\[.role.\]" .        # no hits
grep -rn "_REQUESTER_PREFIXES" .                           # no hits
```

Then, against a running container: log in as each of the four roles and confirm
a viewer sees the dashboard, printers, jobs and stats with no Start button, can
submit a request, and gets redirected away from `/files`.
