# Architecture — Technical Backbone

This document describes the *mechanical* architecture of the app: what libraries
run it, how it boots, what ports it binds, how the containers are wired, and how
requests flow. It deliberately ignores the domain (cameras / AI / models) — this
is meant to be reused as a skeleton for an unrelated project.

---

## Stack

| Concern | Choice |
|---|---|
| Language | Python 3.11 |
| Web framework | FastAPI |
| ASGI server | Uvicorn (`uvicorn[standard]`) |
| ASGI toolkit | Starlette (middleware, sessions, static files, streaming responses) |
| Templating | Jinja2 (server-rendered HTML pages) |
| ORM | SQLAlchemy 2.x |
| DB migrations | Alembic |
| Database | SQLite (single file, WAL mode) |
| Config | pydantic-settings (env vars → typed `Settings` object) |
| Env loading | python-dotenv (`.env` file) |
| Auth / sessions | Starlette `SessionMiddleware` + `itsdangerous` signed cookies; `authlib` for OAuth |
| Password hashing | PBKDF2-SHA256 (stdlib `hashlib`) |
| Background jobs / cron | APScheduler (`BackgroundScheduler` + `CronTrigger`) |
| Inter-service HTTP | httpx (async client) |
| Package installer (build) | `uv` (fast pip replacement) inside Docker |
| Containerization | Docker + Docker Compose |
| Tests | pytest |

The frontend is **server-rendered**: Jinja2 HTML templates + a static folder of
plain JS/CSS. There is no SPA build step. Pages call JSON API endpoints from the
browser.

---

## Process / Service Topology

Two independent processes, each its own FastAPI + Uvicorn app, each its own
Docker container, joined on one Docker bridge network:

```
┌──────────────────────────────────────────────────────────────┐
│  Docker bridge network:  app-net                              │
│                                                                │
│  ┌───────────────────────────┐    ┌────────────────────────┐  │
│  │  main app                 │    │  worker service        │  │
│  │  container: app-main      │    │  container: app-worker │  │
│  │  FastAPI + Uvicorn        │    │  FastAPI + Uvicorn     │  │
│  │  listens :8000 (in cont.) │    │  listens :8001         │  │
│  │  host-published 8887→8000 │    │  internal only         │  │
│  │  restart: always          │    │  restart: "no"         │  │
│  └───────────────────────────┘    └────────────────────────┘  │
│          │  httpx  ───────────────────►  /health /status /...  │
└──────────────────────────────────────────────────────────────┘
```

- **Main app** — the always-on service. Serves the web UI, all REST APIs, holds
  the DB, runs background worker threads, and orchestrates the worker service.
- **Worker service** — a heavyweight, on-demand job runner. Kept as a *separate
  process* so a long, CPU/GPU-bound blocking call never stalls the main app's
  async event loop. It is single-purpose: accept one job, run it, report status.
  `restart: "no"` — it's only up while a job runs.

### Why two processes
The heavy work is synchronous and long-running. Running it in-process would block
the ASGI event loop. So it's isolated behind an HTTP boundary. The main app talks
to it two ways:
1. **HTTP** (httpx) — submit job, poll `/status`, fetch logs, cancel.
2. **Process liveness** — when run locally the main app launches the worker as a
   `subprocess.Popen` and checks `poll()`; in Docker it uses `docker start/stop`.

The main app detects its environment by checking for `/.dockerenv` and switches
between the subprocess path and the docker-CLI path automatically.

---

## Ports

| Port | Where | Purpose |
|---|---|---|
| `8000` | main app, inside container | Uvicorn bind (`APP_PORT`) |
| `8887` | host | Published mapping `8887:8000` — this is the public URL |
| `8001` | worker, inside container | Uvicorn bind; reachable only on the bridge network by service name |

Services address each other by **Docker service name**, not IP —
e.g. the main app calls `http://worker:8001`.

---

## Startup Sequence (main app)

Everything hangs off a FastAPI **`lifespan`** async context manager. On boot:

1. Configure logging.
2. Create storage directories on disk.
3. Run DB migrations — `alembic upgrade head` (called in code, not shell).
4. Seed default admin user if none exists.
5. Seed any built-in DB records / templates.
6. Load config + persisted state from the DB.
7. Start background monitor threads and boot any long-lived worker threads.
8. Register the running asyncio event loop with background components so threads
   can schedule async work back onto the loop.
9. Start APScheduler for periodic jobs (e.g. a weekly cron task).
10. `yield` — app now serves requests.

On shutdown (after `yield`): stop the scheduler, stop monitors, stop all worker
threads, in reverse dependency order.

Entry point:

```python
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host=settings.app_host, port=settings.app_port,
                reload=settings.debug, log_config=None)
```

The Docker image `CMD` is simply `python main.py`.

---

## Request Pipeline (middleware order)

Middleware is added in FastAPI so the **last added is outermost** (runs first):

```python
app.add_middleware(AuthMiddleware)          # inner — checks session, redirects to /login
app.add_middleware(SessionMiddleware, ...)  # outer — must run first to populate request.session
```

So every request: `SessionMiddleware` (decode signed cookie) → `AuthMiddleware`
(enforce auth / redirect) → route handler.

- Session cookie is signed (`SECRET_KEY`), has a max age, and an
  `https_only` flag driven by config.
- Static files mounted at `/static`; Jinja2 templates render the HTML pages.
- REST routers are modular — each feature package exposes an `APIRouter` and
  `main.py` does `app.include_router(...)` for each.

---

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

Gating is declared **per endpoint** (`dependencies=[Depends(require_role(...))]`
on each route), deliberately not at the router/`include_router` level: those
dependencies always execute for every route in the router and can't be loosened
for one path, and several routers here mix tiers (e.g. `/api/parts` is
readable by `viewer` but writable only by `operator`).

`tests/test_route_gating.py` walks the app's routes and fails if any lacks a
gate, so a new endpoint cannot ship ungated. Add genuinely public paths to that
test's `PUBLIC_PATHS`. The walk itself is asserted non-vacuous by
`test_route_walk_is_not_vacuous`: FastAPI stopped flattening `include_router`'d
routers into `app.routes`, so a naive `isinstance(r, APIRoute)` walk over
`app.routes` now finds only 2 of the app's ~40 routes; the test pins a floor so
a future FastAPI change that silently collapses the walk fails loudly instead
of leaving the guard checking almost nothing.

The HTML pages are empty shells — all data arrives over the JSON APIs, so the
API gates are the security boundary and the page-level redirect (a 403 on a
page becomes a redirect to somewhere the caller's role can load) is UX only,
not protection.

Role management itself (`/users`, admin-only) refuses two mutations to prevent
an admin from locking the fleet out of admin access: removing the last active
admin, and an admin changing their own role or disabling their own account.

---

## Application Structure Pattern

The codebase follows a consistent **feature-package** convention. Each feature
folder contains the same file roles:

```
<feature>/
  models.py     SQLAlchemy ORM models  (inherit shared Base)
  schemas.py    Pydantic request/response schemas
  service.py    Business logic / DB CRUD  (no framework coupling)
  router.py     FastAPI APIRouter — thin, delegates to service.py
  worker.py     (optional) background thread doing continuous work
  manager.py    (optional) singleton owning all workers of that type
```

Cross-cutting infrastructure lives in `core/`:

```
core/
  config.py     Settings (pydantic-settings) — single source of truth for env
  database.py   SQLAlchemy engine, SessionLocal, Base, run_migrations()
  logging_config.py
```

### Key design conventions
- **No shared in-memory app state across requests** — read from the DB each
  request. The DB is the source of truth.
- **Managers are singletons**, imported as module globals, not stored on the app.
  Long-running background work lives in daemon **threads** owned by a manager,
  not in the async event loop.
- **Services are framework-agnostic** — routers stay thin and delegate; services
  do the DB and logic work and can be unit-tested without HTTP.

---

## Print Queue Model

There is **one** queue table (`jobs`) and **no** separate general-queue entity.
A job's `printer_id` decides which queue it is in:

| `printer_id` | Meaning |
| --- | --- |
| set | that printer's queue, ordered by `position` |
| `NULL` | the **general queue** (backlog) — not yet assigned to any printer |

Everything lives in the `jobs/` feature package:

- `jobs/service.py` — the logic. `backlog()` selects `printer_id IS NULL AND
  status='queued'`; `queue_for_printer()` is the same query for one printer;
  `_next_position()` numbers within whichever of the two the job belongs to;
  `assign_to_printer()` moves a backlog job onto a printer (appending to its
  queue); `create_jobs()` accepts `printer_id=None` to queue into the backlog.
- `jobs/router.py` — `GET /api/jobs/backlog`, `POST /api/jobs`
  (`printer_id` omitted ⇒ backlog), `POST /api/jobs/{id}/assign`.
- `templates/jobs.html` — the "General queue" section with the per-row
  *Assign to…* control, rendered from the same `/api/jobs` payload as the
  per-printer queues.

Three paths put work into the backlog, all funnelling through
`jobs.service.create_jobs`: the jobs-page add dialog, the files page's
"Queue on… → General queue", and an approved part request
(`queue_requests/service.py`). `start_job()` refuses an unassigned job — a job
must be pulled onto a printer before it can print.

---

## Print Log Book (one table for every print)

The `jobs` table is the durable record of everything the machines printed, not
just what PrintMe launched. A **`source`** column distinguishes the two ways a
row is born:

| `source` | Created by | When |
| --- | --- | --- |
| `queue` | `jobs.service.start_job` | user starts a queued job |
| `external` | `jobs.service.record_external_start`, called by the JobMonitor | printer is seen running a print PrintMe didn't start |

Externally-started prints (Bambu Studio, Bambu Handy, the touchscreen, or a
print already running when the app booted) are **adopted** rather than tracked
separately: `JobMonitor._adopt_external()` opens a row already in `PRINTING`
with `seen_running=True`, and from that point the normal completion detection
closes it out. The payoff is that stats, history and the UI keep aggregating
over exactly one table — there is no parallel bookkeeping to keep in sync.

Three things make adoption safe:

1. **No double-logging during cooldown.** A job is concluded at 100% *while
   gcode_state is still RUNNING*, so a naive sweep would immediately re-adopt
   the print it just closed. The monitor keeps `_cooling: {printer_id ->
   subtask_name}` and refuses to adopt while the printer still reports the task
   it just finished. Keying on the task name (not a plain flag) means a
   genuinely different print started right afterwards is still picked up. A
   secondary guard skips adoption at `progress_pct >= 100`, covering the case
   where `_cooling` was lost to a restart mid-cooldown.
2. **Identifying what was printed.** `match_file_by_name()` matches the
   printer-reported `subtask_name` against verified `PrintFile`s (extension and
   case insensitive, newest upload first, compared on the first 60 characters
   because the printer truncates). A match inherits the file's part, quantity,
   filament weight and time estimate; no match logs the print with
   `quantity=0` and `part_id=NULL`, so it counts machine time but never inflates
   parts-produced with unknown objects.
3. **Honest timings.** A print adopted part-way through would otherwise be
   logged as lasting only as long as we watched it. `estimate_started_at()`
   back-dates `started_at` from percent-complete and minutes-remaining
   (`elapsed = remaining × pct / (100 − pct)`), falling back to "now" when
   there's nothing usable to extrapolate from.

Filament follows one rule everywhere, `jobs.models.effective_filament_g()`: a
per-job `filament_g` override wins, else the linked file's parsed 3mf weight,
else unknown. The override exists because Bambu's LAN MQTT never reports grams
consumed — an unmatched external print has no weight until someone enters it
via `PATCH /api/jobs/{id}`. Stats and the API read through the same helper so
the history row and the totals cannot disagree.

Adoption is switched by `TRACK_EXTERNAL_PRINTS` (default on).

---

## Reporting (derived, never stored)

`stats/` answers "what have we made, ever"; `reports/` answers the same question
for **a window and a subset of parts** (#23). Both are pure aggregations over
`jobs` — there is no reporting table, no rollup job and no cache, so a report can
never disagree with the log book, and editing/deleting a job changes every past
report accordingly. `reports/` has no `models.py` or migration for that reason.

- Time axis: a print is counted in the bucket its **`ended_at`** falls in, so one
  job is in exactly one bucket. Only SUCCESS (credits parts/filament/time) and
  FAILED (counted alongside) are history; queued/printing/cancelled are ignored.
- Buckets are generated from the requested range, not from the data, so quiet
  periods are drawn as gaps instead of vanishing from the chart. `auto`
  granularity picks day/week/month by window length; `MAX_BUCKETS` refuses a
  range that would render thousands of bars.
- A week/month bucket at the edge of the window is a *partial* bucket: the axis
  label is the bucket's start, but only jobs inside the requested range are
  counted in it.
- Filament goes through `jobs.models.effective_filament_g` — the same helper the
  stats page and the API use, so the three can't drift.
- The frontend chart is hand-rolled SVG in `templates/reports.html`. No chart
  library: the app is LAN-only with no CDN reachable and no build step, and this
  keeps that property.

---

## Database

- SQLite file on disk (`sqlite:///./storage/app.db`).
- SQLAlchemy engine created with `check_same_thread=False` (many threads share
  it) and a lock `timeout`. **WAL journal mode** is enabled on every connection
  via a `connect` event listener, for concurrent reads while writing.
- `foreign_keys=ON` pragma set per connection.
- Schema is managed **only** through Alembic migrations (`alembic/versions/`),
  run automatically at startup — never `create_all()`.
- `get_db()` is a FastAPI dependency yielding a session with guaranteed
  rollback-on-error and close.

---

## Configuration

- All config comes from **environment variables**, centralized in one
  pydantic-settings `Settings` class (`core/config.py`). Nothing reads
  `os.environ` ad hoc.
- Values are supplied via a `.env` file.
- **Important Docker nuance:** the main container mounts `.env` as a *bind-
  mounted file* rather than using compose `env_file`. This is deliberate — with
  `env_file`, compose injects the values as OS env vars, and pydantic-settings
  prioritizes OS env vars over the file, which would break writing settings back
  to `.env` at runtime. Mounting the file lets the app read *and* rewrite it and
  reload live.

---

## Docker

### Images
Both images are `python:3.11-slim`, build with the same pattern:

```dockerfile
FROM python:3.11-slim
WORKDIR /app
RUN apt-get install <system libs>          # native deps
RUN pip install uv                         # fast installer
RUN uv venv /opt/venv && ENV PATH=/opt/venv/bin:$PATH
RUN uv pip install <heavy dep>             # separate layer for caching
COPY requirements.txt . && uv pip install -r requirements.txt
COPY . .
EXPOSE <port>
CMD ["python", "main.py"]
```

Heavy/large dependencies are installed in their own layer *before* copying app
code, so code changes don't invalidate the expensive install layer.

### Compose wiring
- Both services join one user-defined bridge network (`driver: bridge`) and
  address each other by service name.
- Both **bind-mount a shared host `./storage` directory** to `/app/storage`, so
  files written by one service are immediately visible to the other. No separate
  volumes.
- Main service:
  - `ports: "8887:8000"` (host:container)
  - `restart: always`
  - mounts the Docker socket (`/var/run/docker.sock`) so it can start/stop the
    sibling container via the docker CLI
  - has a `healthcheck` hitting `/health`
- Worker service:
  - no published port (internal only)
  - `restart: "no"` (started on demand)
  - `healthcheck` hitting its `/status`

### Healthchecks
Each service exposes a lightweight endpoint (`/health`, `/status`) that compose
polls with `curl` on an interval. Also used by the main app to confirm the worker
is up after starting it.

---

## Background Work Model

Three distinct mechanisms, used for different needs:

1. **Daemon threads** (owned by singleton managers) — continuous, long-lived
   loops that run alongside the web server in the same process. Started in
   `lifespan`, stopped on shutdown.
2. **APScheduler** — time-based recurring jobs (cron-style), e.g. a weekly task.
3. **Separate process (worker service)** — one-shot heavy jobs, isolated behind
   HTTP so they can't block the event loop.

Threads that need to run async coroutines (e.g. the ones the worker triggers)
are handed the main event loop reference during startup so they can schedule work
back onto it safely from outside the loop.

---

## Streaming Responses

Long-lived / chunked HTTP is done with Starlette's `StreamingResponse` driven by
an async generator that `yield`s bytes and `await asyncio.sleep(...)` between
chunks — used for continuous multipart streams and any push-style endpoint.

The camera live view is the worked example: the sidecar's HTTP API is bound to
**loopback only**, and the app re-streams it through a session-authenticated
endpoint. The generator owns the upstream response and closes it in a `finally`,
so a client disconnect tears down the upstream fetch too.

**Rule of thumb:** if a sidecar's config holds credentials, or its API has no
auth of its own, it binds loopback and the app proxies it. Publishing the
sidecar's port would put those credentials on the network, bypassing the app's
session auth entirely.

---

## Deleting Things That History Points At

Stats are a live aggregation over the `jobs` table — there are no separate
counters — so a job row is the durable audit record of production. Anything a
job references therefore cannot be hard-deleted out from under it.

Both deletable parents follow the same contract (`files.service.delete_file`,
`printers.service.delete`):

| Referencing job | What happens |
| --- | --- |
| ACTIVE (starting/printing) | blocks the delete (`*InUseError` → HTTP 409) |
| QUEUED | deleted — it's only pending intent |
| terminal (success/failed/cancelled) | **kept**, with its FK column set NULL |

`quantity` and `part_id` are denormalized onto the job at creation, so the
history row keeps its full stats value after the reference is cleared.

The FKs are `ON DELETE RESTRICT`, deliberately **not** CASCADE: the service
clears every reference before deleting, so RESTRICT never fires in normal
operation — it exists so a forgotten reference errors loudly instead of silently
destroying history. A NULL `printer_id` is consequently ambiguous by design
(backlog job *or* retired printer) and is disambiguated by `status`.

Corollary for aggregates: never compute a fleet total by summing per-printer
rows — that silently drops both backlog jobs and history whose printer is gone.
Aggregate over `jobs` directly (`stats.service.summary`).

---

## Summary of the Reusable Skeleton

- FastAPI + Uvicorn, one `main.py` with a `lifespan` doing ordered startup.
- SQLite + SQLAlchemy + Alembic; migrate on boot; DB is source of truth.
- pydantic-settings from a mounted `.env`.
- Session cookie auth via two ordered middlewares.
- Feature packages of `models / schemas / service / router (+ worker / manager)`.
- Jinja2 server-rendered pages + `/static` + JSON APIs.
- Two Docker containers on one bridge network, shared bind-mounted storage,
  main service published on a host port, heavy work offloaded to an on-demand
  sibling process addressed over httpx by service name.
- Background work via daemon threads + APScheduler; the heavy blocking job runs
  out-of-process.
```
