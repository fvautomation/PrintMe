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

### Step 1 vs step 3: don't let Alembic own logging

Step 3 runs `alembic upgrade head` **in-process**, and `alembic/env.py` ends with
the boilerplate `fileConfig(config.config_file_name)`. Left unguarded that undoes
step 1 completely: `logging.config.fileConfig` replaces the root handlers with
whatever `alembic.ini` declares (here: a **WARNING**-level `stderr` handler) and
defaults to `disable_existing_loggers=True`, which switches off every logger
object already created during import — i.e. every module logger in the app.

The app then runs silently from boot onward. Not "less verbose": *silent*. This
went unnoticed for two weeks because the container log looked plausible — it
simply stopped at `Running database migrations`, and every `logger.info` /
`logger.warning` after that point went nowhere, including the printer
connect/disconnect trail that #29 needed.

`env.py` therefore only calls `fileConfig` when nothing has configured logging
yet (`not logging.getLogger().handlers`), which is true for the Alembic CLI and
false for the embedded call. Any future in-process use of a library that reads a
logging config file needs the same guard.

### Step 1 before step 3, and the boot records that fall between them

Step 1 also attaches the handler that stores WARNING-and-up in the `log_entries`
table (see *Observability* below) — before step 3 has created that table. Rather
than start capturing later and lose the boot window (which includes a failure
*in* the migration, and the one-time generated admin password), the handler
queues records and the writer thread waits for `log_capture.db_ready()`, called
immediately after `run_migrations()`. Records emitted before the schema existed
are written the moment it does.

The rotating file handler is attached in step 1 too, and needs no such gate — it
is the copy that survives a boot which never reaches step 3 at all.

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
app.add_middleware(RequestContextMiddleware) # innermost — tags log records with this request
app.add_middleware(AuthMiddleware)          # checks session, redirects to /login
app.add_middleware(SessionMiddleware, ...)  # outer — must run first to populate request.session
```

So every request: `SessionMiddleware` (decode signed cookie) → `AuthMiddleware`
(enforce auth / redirect) → `RequestContextMiddleware` → route handler.

`RequestContextMiddleware` is added **first** on purpose, which makes it the
innermost layer: it reads `request.state.username`, which `AuthMiddleware` has
only just resolved. It puts method/path/user in a `ContextVar` so any log record
emitted while serving the request can be stored with it, without threading a
request object through every service — and it logs unhandled exceptions there,
which is the only place they are still holdable together with their context.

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

## File Library: parts, folders, and grouping

**A Part is the unit everything totals against.** Files are revisions of a part;
jobs credit a part; reports and stats aggregate by part. A file with no part is
invisible to all of it.

**So the upload picks the part, not the user.** `files.service.part_for_upload`
derives a part name from the uploaded file name and creates it on first sight.
Uploading is the only way a file enters the library, so doing it there makes the
totals correct by default instead of correct-if-someone-remembers the *Part*
dropdown. A wrong guess costs one dropdown change; a forgotten assignment
silently drops the part out of every report.

**The uploader can override the guess up front** (#36). `POST /api/files/upload`
takes optional `part_id` / `part_name` / `folder_id` form fields, resolved by
`resolve_upload_part` before a byte is written, so a bad target is a 400 rather
than an orphaned file. `part_id` picks an existing part, `part_name` names one
(matched case-insensitively first, created if new), and neither falls back to the
derived name. `folder_id` files a part the upload *creates* — a part that already
exists keeps its own folder, because moving it just because the uploader was
browsing elsewhere would reorganize the tree behind their back. Every optional
field arrives from multipart as a string, so `_form_int` treats a blank one as
absent; a select left on its default would otherwise 422 the whole upload.

The name rule (`part_name_from_filename`) strips only what identifies a
*revision*, so revisions collapse onto one part and genuinely different objects
stay apart:

| Uploaded | Part |
| --- | --- |
| `tray-clip.gcode.3mf` | `tray clip` |
| `tray-clip_v2.gcode.3mf`, `tray-clip-rev3.gcode.3mf`, `tray clip (1).gcode.3mf` | `tray clip` |
| `hinge_v2_PETG.gcode.3mf`, `hinge_PETG_v2.gcode.3mf` | `hinge PETG` |
| `clip_plate_1.gcode.3mf` | `clip` |
| `hinge_left.gcode.3mf`, `hinge_right.gcode.3mf` | two parts |

- Version tokens (`v2`, `ver2`, `rev3`, `revision2`, `v1.2`) go wherever they
  appear — slicer names come out in either order. Bare words (`copy`, `final`,
  `new`, `old`) go **only in last position**: `bracket final` is a revision of
  `bracket`, but `final assembly` is a part in its own right.
- `plate N` is Bambu Studio's export suffix, not part identity — without
  stripping it every project becomes `<name> plate 1`. The cost: a multi-plate
  project whose plates really are different parts needs them reassigned by hand.
- No strip is allowed to empty the name — a file called `plate_1.gcode.3mf` is
  filed as `plate 1`, not `untitled`.
- Matching an existing part is **case-insensitive** (`get_part_by_name`).
  `parts.name` is UNIQUE but SQLite compares case-sensitively, so a naive lookup
  would insert a second "Tray clip" and split the produced total across the two.
- Renaming a file afterwards does **not** re-file it. It is already grouped, and
  silently moving it would move print history with it.
- An unverified upload is filed too: a bad slice is re-exported under the same
  name and should land on the same part rather than leave a stray one behind.

**Folders group parts, not files** (`part_folders`, self-FK `parent_id`). A part
lives in at most one folder and its revisions are shown under it, so there is one
tree rather than two that could disagree about where a revision belongs. Folders
are organisation only — no total, report or queue reads them. Auto-created parts
are unfiled unless the upload named a folder (#36).

- Deleting a folder never deletes contents: its parts become unfiled and its
  sub-folders move up to *its* parent, so removing one level of a deep tree
  doesn't flatten the rest.
- `update_folder` refuses a move into the folder's own descendant — that detaches
  the subtree from the root and everything inside disappears from the UI.
  `descendant_ids` is iterative and cycle-guarded so a hand-edited row can't hang
  a request.
- Sibling-name uniqueness is enforced in the service, not by a constraint: SQLite
  treats NULLs as distinct, so `UNIQUE(parent_id, name)` would silently not apply
  to root folders, and half a rule is worse than none.
- The files page renders folder → part → revisions. Dragging a part group onto a
  folder files it; the folder select in the parts dialog is the same operation for
  keyboard and touch.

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
  `move_to_queue()` sets `printer_id` (appending to the destination);
  `create_jobs()` accepts `printer_id=None` to queue into the backlog.
- `jobs/router.py` — `GET /api/jobs/backlog`, `POST /api/jobs`
  (`printer_id` omitted ⇒ backlog), `POST /api/jobs/{id}/assign`.
- `templates/jobs.html` — the "General queue" section with the per-row
  *Assign to…* control, rendered from the same `/api/jobs` payload as the
  per-printer queues, which carry the matching *Move to…* control.

**Moving work is one operation in every direction (#43).** Because a queue *is*
`printer_id`, `move_to_queue(job, printer_id)` covers backlog → printer,
printer → backlog (a machine goes down, the work goes back on the pile) and
printer → printer directly, with no round trip through the backlog and no
second endpoint: `POST /api/jobs/{id}/assign` takes `printer_id: null` for the
general queue. `printer_id` is required, not defaulted — a move with no stated
destination is a client bug, and defaulting it would answer that bug by
emptying a printer's queue. Only a `queued` job moves (a running print belongs
to the machine it is on), and a move to the queue the job is already in is a
no-op rather than a shuffle to the back. The ▲▼ buttons order work *within* a
queue; `reorder()` is still what repositions it after a move.

**Ordering within a queue is drag-and-drop, ▲▼ and `reorder()` (#53).**
`reorder(printer_id, job_ids)` takes `printer_id=None` for the general queue like
everything else here (`POST /api/jobs/backlog/reorder`), which is what finally
gives the backlog a stated order — it was always *stored* in one and had no way to
be told what it should be, so it came out oldest-first whatever anyone meant to
pull onto a machine next. Ids not in the named queue are ignored rather than
refused: the page sends the order it was showing, and a row someone else started
or moved in the meantime is not a reason to drop the rest of the change. The ▲▼
buttons stay, and not as a fallback — HTML5 drag and drop exists on neither a
touch screen nor a keyboard, and this page gets used on a phone next to a machine.
Dragging *between* queues is deliberately not a move, for the reason the select
was chosen in the first place.

**A queue's cost is time, minutes and days (#44, #52).** Each row carries the
slicer's estimate for *its own plate*; the header adds them up, spells the total
out in minutes, and divides by `QUEUE_PRINT_HOURS_PER_DAY` to say how many days of
printing that is — which is the question a deep queue actually raises. That one
assumption is config, not a constant in the page's JavaScript, and the tooltip
names the number it used. A queue holding a job whose file was never sliced shows
`12h 40m+`: a floor, never a quiet under-report.

Three paths put work into the backlog, all funnelling through
`jobs.service.create_jobs`: the jobs-page add dialog, the files page's
"Queue on… → General queue", and an approved part request
(`queue_requests/service.py`). `start_job()` refuses an unassigned job — a job
must be pulled onto a printer before it can print.

### Looking inside a queued print (#50)

"Is this the right thing, sliced the right way?" is asked at the *queue* — the list
you are about to commit a machine to — not in the file library. So the file
inspector (`GET /api/files/{id}/analysis`, see `files/threemf.py`) opens from a
queue row as well as a file row, at **that job's own plate**: on a multi-plate
export plate 2 is a different print with a different time and often a different
filament, so the file's first plate would be the wrong answer.

That made it a shared component rather than page code:
`templates/_inspector.html` (the dialog) + `static/js/inspector.js` (all of the
rendering) + the `.ins-*` rules in `app.css`, included by both `files.html` and
`jobs.html`. It reads **no page state** — no `files` array, no page-local
formatter — because the two pages hold different things; every figure, including
the file's own name and size, comes out of the analysis response.
`tests/test_pages.py` pins all four pieces agreeing, and
`tests/test_template_scripts.py` now parses `static/js/*.js` too: a syntax error
in a shared script is the same silent-and-total failure as one in a page's inline
block, and it takes two pages instead of one.

### One figure per plate, including the count (#59)

Everything a queue row shows about what a print costs is read at *the job's own
plate* through `PrintFile._for_plate` — `time_for_plate`, `weight_for_plate`,
and now `objects_for_plate`. The last one was the gap: `quantity_per_print` is a
single editable column on the file row, seeded from the **selected** plate, and
it was the default for every plate. Queueing plate 2 of a project therefore
credited plate 1's object count, so a job that made 2 was recorded as making 8
and the part total drifted by the difference every time it ran — silently, since
nothing about the row looked wrong.

`create_jobs` now defaults from the plate it will actually run, keeping
`quantity_per_print` for the plate it describes (it is editable, so it is a
deliberate answer for that one — "one of these two comes off scrap"), and
falling back to it when the named plate declares no count of its own. An
explicit `quantity` is still taken as given: this fixed a stale default, it did
not remove the field.

The other half is the dialog, because the client is what *sent* the stale
number. `Plate` is a free number input wired only to the file select, so Qty
stayed on the plate you had moved away from; `FileRead.objects_by_plate` carries
the per-plate counts to the page and `syncPlateQty` follows what is typed.
Absent plates in that map mean "not parsed", not "zero objects", so the field is
left alone rather than filled with a made-up number.

### Which AMS tray a print pulls from (#54)

`ams_mapping` is resolved by matching each of the plate's filaments to a loaded
tray on material and colour (`_ams_mapping_for`), which is right whenever one tray
holds what the plate needs, and cannot decide the case where it matters most: two
spools of the same stuff, one nearly out. That is a judgement about the shop, not
about the file, so:

- `POST /api/jobs/{id}/start` takes an optional `slots` body — `{tool: tray}`,
  keyed by tool index (`fid-1`, the index `ams_mapping` itself is built on), valued
  by global tray (`unit × 4 + slot`). Anything omitted still auto-matches, so an
  empty body is exactly the old behaviour.
- `GET /api/jobs/{id}/ams` (`service.ams_plan`) builds the chooser from the *same*
  resolver `start_job` calls, so the dialog's "Auto" is provably the tray the print
  would use. It reports `tray: None` where matching found nothing — the identity
  fallback is a tool index that merely looks like a tray, and offering it as the
  default would name a tray the print is not going to use.
- An overridden tool is never reported `unmatched`, which is what makes the chooser
  the *fix* for the ⚠ AMS badge rather than another way to hit it.
- Choices are validated (`resolve_slots`) **before** the FTP transfer, since the
  next thing `start_job` does is push a file onto an SD card. It answers only
  "can that tray be named at all" — it exists, it holds something, the plate uses
  that filament. Whether it holds the *right* material is asked separately (below).
- Nothing is stored on the job. "Take it from A3" is about the machine as it stands;
  a queued job carrying it would still say A3 after three reloads. `start-next`
  therefore offers no slots — it doesn't know which job it is about to run.

#### The wrong material cannot be started (#61)

`material_conflicts` is asked of the *finished* `ams_mapping`, not of how it was
resolved, because every route to it can be wrong the same way and only one was
ever checked. Auto-matching disqualifies a mismatched tray, so it never lands
there; the two that did are a tray named by hand, and — the one that ruined a
print — the identity fallback taken when `force` waves past "not loaded in any
AMS tray". Identity means tool 0 goes to A1 whatever A1 holds, so forcing an
ABS-GF plate on a machine whose A1 held TPU printed it in TPU.

The rule is a *positive disagreement*: both the plate filament and the tray must
name a material, and the names must differ. It raises a plain `JobError`, never
`AmsMappingError`, so the UI offers no *Start anyway* — a missing spool is the
operator's call to overrule, a wrong one is not. A slot the AMS cannot identify
reports no material and therefore never conflicts, which keeps the case #61
asked to preserve: a spool nobody told the AMS about still prints. Note the
consequence recorded in `todos_log.md` — `printers/status.py` derives `empty`
from `tray_type`, so "empty" and "holds something unidentified" are one state in
the telemetry, and the chooser can only offer the latter through `force`.

---

## Requests: two ways to ask, one way to print

`/requests` is the surface for the least-privileged role. A requester says what
they want in one of two ways, and a request may use both:

| Way in | Column / table | What approval costs |
| --- | --- | --- |
| Pick a part we've printed before | `part_requests.part_id` | one click — a verified `.gcode.3mf` already exists |
| Attach a design (STEP/STL/`.3mf` project) | `request_attachments` | staff download → slice → upload to `/files` → approve |
| Attach a file you sliced yourself (`.gcode.3mf`) | `request_attachments` | one click — the approver files it into the library, then approves (#60) |

**A request is a part count; the queue is plate runs (#42).** `part_requests.quantity`
is what the requester actually wants — "2500 clips", up to
`service.MAX_REQUEST_QUANTITY` (10,000, the same ceiling as
`jobs.service.MAX_MANUAL_QUANTITY`, so what can be asked for and what can be
recorded as produced agree). The requester has no idea the plate is 4-up, and
shouldn't need one: `service.plate_runs()` does the conversion at approval,
against the file actually being printed, exactly as `guess_for_part()` does for
a back-filled print.

- **Rounding is the approver's call, not a rule.** A plate is indivisible, so 10
  clips off a 4-up plate is either 3 runs (12, two spare) or 2 runs (8, two
  short). Which is right depends on the part — spares are free on a clip and
  expensive on a 9-hour housing — so `ApproveRequest.rounding` offers both and
  the dialog shows what each yields. An explicit `copies` is taken as plate runs
  and overrides the conversion entirely.
- **Never zero.** A request smaller than one plate still queues one plate;
  approving something has to queue something.
- **The ask and the queue are bounded separately.** `jobs.service.MAX_COPIES`
  (500) caps one bulk add or one approval, because a queue is a work list people
  reorder by hand and 10,000 rows in it is not one. A derived run count is capped
  rather than refused, and the shortfall is spelled out in `decision_note` — an
  approval never quietly means "approved, 400 short".

**Attachments are not print files, and the schema says so.** A STEP or STL — or
a Bambu Studio `.3mf` *project*, which is a source file, not a sliced plate —
lives in its own table and its own directory
(`settings.request_uploads_dir`, i.e. `<storage>/request_uploads`), never in
`print_files` / `<storage>/uploads`. That separation is the whole design:

- The app has no slicer. Nothing in `request_attachments` is parsed, verified,
  or printable, so a row that *looked* like a `PrintFile` would be a lie the
  queue could act on.
- `files/service.py` only ever reads `print_files`, and `jobs` can only
  reference one. An attachment therefore cannot reach a printer by accident.
- `<storage>/uploads` is the FTP staging area — every name in it is a candidate
  remote filename on an SD card. Design files have no business there.

Approval is unchanged by any of this: `approve()` still demands a verified
`PrintFile`. The staff path for a *design* attachment is download → slice →
upload on `/files` → approve against that file, and the approve dialog lists the
attachments precisely so that missing step is visible rather than a dead end.

**An already-sliced attachment is the one case where "just print what they sent"
is honest, so it does (#60).** A `.gcode.3mf` has toolpaths; the slicer trip
would produce the same bytes back, under the same sha256, with a chance to pick
the wrong file on the way. `service.promote_attachment()` copies it into the
library through `files.service.save_upload()` — the one door in, so it is parsed,
verified, given its plate metadata and filed onto a Part (the request's own part
if it named one) exactly like any upload — and the approve dialog selects the
result. What this deliberately does *not* do:

- **It does not make the queue read `request_attachments`.** A print still runs a
  verified `PrintFile`, and the separation above is intact. Promotion is a copy
  into the library, not a shortcut around it; the attachment stays on the request
  as the evidence behind the decision.
- **It is not automatic, and it is not the requester's.** The route is
  `require_operator`: a requester attaching a `.gcode.3mf` cannot put a printable
  revision in the library, and the person answering for the print is the one who
  clicks. The bytes are re-parsed at that point, so a `.3mf` that is really a
  project is refused with the slicer named — and refused *before* `save_upload`,
  which keeps an unverified upload on purpose and would otherwise leave a dead
  library row and an auto-created part behind every rejection.

Authorization is per-request, not per-role: `/api/requests` already hides other
people's rows from a requester, but every by-id attachment route re-checks
owner-or-staff, and the download re-checks that the attachment belongs to the
request in the path — otherwise owning request 5 would read attachment 99. A
requester may add and remove files only while the request is `pending`; after a
decision the attachments are the evidence behind it, readable but frozen.

Two things bound the surface: an extension allowlist
(`service.ALLOWED_EXTENSIONS`) and a per-request count
(`service.MAX_ATTACHMENTS`), on top of the shared `MAX_UPLOAD_MB` size limit
that `files/router.py` also enforces by reading in chunks. The stored name is a
uuid plus the *matched* extension, never the uploader's own string; the
uploader's name survives only as `original_filename`, sanitized on the way in
because it is echoed in a `Content-Disposition` header and rendered into the
staff inbox by the lowest-privileged role in the app.

Deleting a request unlinks its bytes (`service.delete_request`) — the FK cascade
takes the rows, but nothing in SQLite touches the disk.

---

## Print Log Book (one table for every print)

The `jobs` table is the durable record of everything the machines printed, not
just what PrintMe launched. A **`source`** column distinguishes the two ways a
row is born:

| `source` | Created by | When |
| --- | --- | --- |
| `queue` | `jobs.service.start_job` | user starts a queued job |
| `external` | `jobs.service.record_external_start`, called by the JobMonitor | printer is seen running a print PrintMe didn't start |
| `manual` | `jobs.service.record_manual_print`, from `POST /api/jobs/manual` | someone back-fills a print that already happened (#31) |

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
   parts-produced with unknown objects. That guess is only ever the *starting*
   state: `PATCH /api/jobs/{id}` files a finished print against a part after the
   fact (#35, `part_id` / `part_name` / `clear_part` / `quantity`), which is how
   an unmatched print stops being anonymous machine time. The two fields move
   together on purpose — filing a successful print bumps a zero quantity to 1,
   and un-filing one zeroes it — because a part with no count is classified and
   still counts nothing, while a count with no part is production that appears
   in the fleet total and in no part row. Only terminal jobs may be re-filed: a
   queued job takes its part from the file it will print, and `start_job` would
   overwrite the edit.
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

### Back-filled history (#31)

Prints that ran before PrintMe existed leave no telemetry to adopt, so they are
typed in: `record_manual_print()` writes an already-terminal row with a real
`started_at`/`ended_at` pair (end at midday, start backed off by the entered
duration) so it lands in every aggregate — and in the right report bucket —
without a single `if source == 'manual'` anywhere downstream.

- **The figures are guessed, then owned by the user.** `guess_for_part()` reads
  the part's newest *verified* file and scales its weight/time by
  `quantity ÷ quantity_per_print`, because 40 clips off a 4-up plate is ten plate
  runs. The form fetches that guess from `GET /api/jobs/manual/guess` rather than
  computing it in JavaScript, so the number shown is provably the number the API
  would fall back to. Whatever is submitted is what gets stored: a hand-logged
  row keeps `file_id = NULL`, since the revision that actually ran may never have
  been uploaded and pointing at today's file would be a guess dressed as a fact.
- **`jobs.material`** is the filament type for a print with no file to read it
  out of — the one place a fileless part's material is written down. It is a
  fallback only: `stats.service.part_stats` still prefers `Part.materials` from
  the slice data (see *Part material is derived*, below).
- **A name with no match creates the part**, through
  `files.service.get_part_by_name` / `create_part`, so back-filling can't mint a
  second "tray clip" next to "Tray clip" and split the produced total.
- Validation runs before anything is written, so a rejected entry never leaves a
  half-created part behind.

---

## A job's status is never read-then-written (#55 / #56)

Every print is driven by two threads that never speak to each other: a **request
thread** (Start, Cancel) and the **JobMonitor sweep**, each on its own Session.
So `if job.status == X: job.status = Y` is only ever correct when nothing else
is writing the row — and something else always is. Both writers land, the second
one wins blind, and nothing records that the first happened.

The rule is therefore: **every status change is a compare-and-set**, through
`jobs.service._transition(db, job, to, expect=(...))`, which UPDATEs
`WHERE id = ? AND status IN expect` and reports whether it matched a row. Same
shape as `queue_requests.service._claim` (#49) for the same reason — the UPDATE
is the lock, since SQLite takes the write lock when it runs, so the loser waits
and then matches nothing. Losing returns False rather than raising, because what
it means differs per caller: refusing a start is a 409, a dropped completion is
a log line.

Where that bites:

- **Starting.** `start_job` does every read first (queued? assigned? printer
  connected? filaments loaded?), then claims `queued -> starting`, and only then
  touches anything the outside world can see — the printer, the FTP upload, the
  start command. The claim is the line between the two halves. Before it moved
  there the guards were separated from the write by AMS resolution and a
  two-second recovery sleep, so a double-clicked Start ran the second half
  twice: two uploads, two `start_print`s, two non-terminal rows.
- **Finishing.** `cancel_job`, `mark_success` and `mark_failed` all guard on the
  status they move *from*. Cancelling in the few seconds the sweep sees a print
  finish used to be a coin toss between recording a completed print as
  `cancelled` (its part credit silently lost) and a cancelled one as `success`
  (production counted that never happened).
- **Mid-start cancel.** The FTP transfer is long enough to cancel during, so the
  `starting -> printing` write and `_requeue`'s `starting -> queued` release are
  both conditional too. A cancel that lands mid-upload stands, and the printer
  is told to stop rather than being left running a print whose row says
  cancelled.

**One printer, one active job**, enforced by the partial unique index
`uq_jobs_one_active_per_printer` on `jobs (printer_id) WHERE status IN
('starting','printing')`. A per-row compare-and-set cannot cover this half:
starting two *different* jobs on one machine gives each writer its own row to
claim, and `active_job_for_printer` told both of them the truth — the printer
was free when they asked. Partial, so the thousands of terminal history rows a
printer accumulates stay outside it; `printer_id IS NULL` is exempt by SQLite's
rule that NULLs are distinct, which is right, because NULL means the general
backlog or a history row whose printer was deleted. The `IntegrityError` it
raises is caught in `start_job` and reported as the same "Printer is busy"
the pre-check gives, and in `record_external_start` as "don't adopt", so a
sweep that crossed a start never duplicates a row.

---

## A zip member is never read on trust (#58)

A `.3mf` is a zip, and `zf.read(name)` decompresses a whole member with no
ceiling. `MAX_UPLOAD_MB` (200 by default) bounds the **compressed** upload; the
compression ratio does the rest, so a few hundred KB on disk becomes as much
memory as the sender likes. PrintMe is a single process — an OOM is not a failed
request, it is the app going away for everyone mid-print, JobMonitor included.
And it is not self-inflicted: uploading is open to `requester`, the
lowest-privileged role, while a request attachment is parsed server-side when an
**approver** opens the inspect dialog.

So every read of a member goes through `files.zipsafe.read_member(zf, name,
limit)`, which checks the declared `ZipInfo.file_size` from the central
directory — free to read — and refuses before decompressing anything. The caps
live in that one module: `MAX_CONFIG_BYTES` for the XML/JSON metadata,
`MAX_THUMBNAIL_BYTES` for the baked plate preview, `MAX_MODEL_BYTES` for
`3D/3dmodel.model`, the one member that is legitimately large because 3MF stores
vertices as XML.

Two things worth knowing about the shape of it:

- **No compression-ratio check.** Python's `ZipExtFile` already stops
  decompressing at the declared `file_size`, so a header that lies low cannot
  overrun the cap; a ratio rule would only catch members already inside their
  cap, while legitimate 3mf metadata is repetitive XML that compresses 50:1.
  The absolute cap is the check that holds.
- **Refusal is an outcome, not a crash.** An oversized `slice_info.config` is a
  verification failure with a reason on `PrintFile.verify_error`, exactly like
  any other unusable upload. A bad `model_settings.config` degrades (the parse
  already has fallbacks for it being absent); a bad bbox costs the inspector its
  footprint figures and nothing else; an oversized mesh tells the approver to
  check the size in the slicer.

`_read_gcode_head` is the exception that proves the rule: a plate's gcode is
legitimately hundreds of megabytes, so the member cannot be capped and the
*scan* is bounded instead — `_MAX_HEAD_LINES` and `_MAX_HEAD_LINE_BYTES`, since
a file that simply never writes `CONFIG_BLOCK_END` would otherwise fill the
config dict with a key per line, and one with no newline at all is a single
`readline` of the whole member.

---

## "Online" is a judgement, not a socket (#29)

Each printer has one long-lived MQTT connection, and paho reconnects it
automatically with backoff. That reconnect takes about a second, during which
paho's `connected` flag is false — but nothing about the printer has changed.

Publishing that flag as `online` made a *recovering* link indistinguishable from
a dead printer, and two consumers acted on it every time: the printer card (2 s
poll) strobed between the real state and `OFFLINE`, and the **JobMonitor skips
offline printers on purpose** — so completion detection got worse the more the
link flapped, which is the opposite of what a retry mechanism should buy you.

So the two questions are answered separately:

- `PrinterStatus.online` — *is the printer there?* `PrinterMQTTClient.is_online()`
  says yes while connected, and keeps saying yes for `PRINTER_OFFLINE_GRACE`
  seconds (15 by default) after a live connection dropped. A printer that is
  genuinely powered off still goes offline, one grace window later. The window is
  only armed once a connection has actually succeeded, so a wrong IP or access
  code never claims to be up.
- `PrinterStatus.link` — *how solid is the connection?* Reconnect count, drops
  inside a 5-minute window, a `flapping` flag, the last disconnect reason, the
  last connect error and the age of the newest report. The grace window hides the
  strobe; this is what stops it hiding the fault. A flapping link says so on the
  card, and every drop is a WARNING in the log with the session's uptime.

Two safeguards keep the link itself from being self-inflicted: client ids carry a
per-process random token (a shared id makes two instances evict each other in a
loop — see docs/bambu-lan-protocol.md), and `stop()` disconnects *before*
`loop_stop()`, since the network thread is what writes the DISCONNECT packet.

Starting a print still requires `client.connected` strictly — publishing needs a
live socket, and failing fast with "not connected" beats dropping the command.

## Reporting (derived, never stored)

`stats/` answers "what have we made, and on which machine"; `reports/` answers
"what did we make over time, per part" for **a window and a subset of parts**
(#23). Both are pure aggregations over `jobs` — there is no reporting table, no
rollup job and no cache, so a report can never disagree with the log book, and
editing/deleting a job changes every past report accordingly. `reports/` has no
`models.py` or migration for that reason.

`stats/` takes an **optional** `start`/`end` (#31): omit both and it's all of
time (the default the page loads), give them and every figure counts only prints
that *finished* in the range — the same `ended_at` timeline `reports/` buckets on.
A window therefore excludes queued and running jobs, which have no `ended_at`
and so belong to no period yet. Two consequences are deliberate: all-time
`part_stats` lists every part in the library (a part at zero answers "has this
ever printed?"), while a window keeps only parts with activity in it; and
`printer_stats` always lists every printer, so the fleet doesn't change shape as
the range moves.

**Machine hours are credited per job**, `_job_seconds()`: the wall clock if the
row has one, else the file's slice estimate. Per job rather than per printer,
because `printer_part_matrix()` (parts x printer, successful prints only) has to
add up to the per-printer row on the same page — a printer-level "use estimates
only if nothing is timed" fallback made the two tables contradict each other as
soon as one row lacked a duration. Prints with no part collapse into one
`UNMATCHED_LABEL` row so the matrix's hours still reconcile.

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

**Part material is derived the same way.** A part's material is not a column:
`PrintFile.materials` reads the filament types off the selected plate in the
stored slice data (`files.threemf.materials_of`), and `Part.materials` rolls that
up over the part's file revisions, newest first. The .gcode.3mf already states
what it prints in, so a stored field would only add something to fall out of date
when a revision is re-sliced in a different filament. The cost is that a part
with no file assigned reports no material — that's the honest answer, and it's
shown as such in the parts dialog. The one exception is a part that exists only
because its history was back-filled: it has no file to read, so `part_stats`
falls back to the `jobs.material` values recorded on its prints (#31). Every
parts surface carries it: `/api/parts`,
`/api/files`, the stats table, a report's series and the report CSV. Anything
listing many parts must eager-load `Part.files` (see `files.service.list_parts`)
or the property lazy-loads once per part.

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
- One table is explicitly **bounded**: `log_entries` (see *Observability*) is
  pruned to `LOG_RETENTION_DAYS` / `LOG_MAX_ROWS` by the writer thread. It shares
  this file with the fleet's real data, so an unbounded diagnostic log would be a
  way to run the volume out of space — and a render loop can produce a lot of
  rows in an afternoon.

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

## Observability: the log has to reach the person who hit the bug

The production host is a server the users have no shell on. `docker logs` is
therefore not a debugging channel for anyone except whoever administers the box,
and "a feature is broken on the server" arrives as a sentence with no evidence
attached. `logs/` exists to close that gap. Three destinations, deliberately
independent so a failure in one still leaves evidence in another:

| destination | level | survives | read by |
|---|---|---|---|
| stdout | root level | container lifetime | whoever has the host |
| `<storage>/logs/printme.log`, rotating | root level (INFO up) | restarts | `/logs` → *Raw log file* |
| `log_entries` table | `LOG_CAPTURE_LEVEL` (WARNING) | restores, it's in `app.db` | `/logs` main table |

Design constraints, in priority order — this code runs *inside every failure path
in the app*, so its own failure modes matter more than its completeness:

1. **It cannot raise.** A throwing handler turns one bug into two and hides the
   second (logging swallows handler exceptions).
2. **It cannot block a request.** Records go through a bounded queue to a daemon
   writer thread. Inline writes would be worse than slow: SQLite serialises
   writers, so a warning logged inside a request's own write transaction would
   wait on a lock its own connection holds, until the 30s busy timeout.
3. **It cannot recurse.** Records from `logs.capture` are never captured, so a
   failure to store a log line cannot generate another log line to store.

Dropping a record is always preferable to violating any of those — and nothing is
truly lost, because stdout and the file already have it.

Two further properties are what make the page readable rather than merely
complete:

- **Rows are problems, not occurrences.** Identical records inside
  `LOG_DEDUPE_WINDOW_S` collapse into one row with a `count`. The fingerprint is
  taken over the *formatted* message, not the `%s` template: collapsing
  "printer 3 unreachable" into "printer 4 unreachable" would hide half the fleet
  behind one row, while a reconnect storm still collapses to one line.
- **Browser errors are first-class.** A JS exception, a rejected promise or a
  failed `api()` call never reaches the server on its own, and that is exactly
  the population behind "the button does nothing". `static/js/app.js` posts them
  to `POST /api/logs/client` (requester-and-up — the page that broke usually
  broke for someone who is not an admin), capped per page load, rate-limited
  per process, and de-duplicated like everything else.

Reading the log is admin-only: entries carry tracebacks, file paths and other
users' request paths.

**The diagnostics panel** answers the question the error log cannot: *is the
running process the code and schema I think it is?* Version and commit, the DB's
Alembic revision vs. this code's head, any table/column the models expect and the
DB lacks, whether the storage and upload directories are genuinely writable
(attempted, not `os.access`), free space, and the capture pipeline's own counters.
It exists because of a specific failure shape: an image that builds, deploys and
boots perfectly onto a database the migrations never reached, where every feature
the missing revision added answers 500 on a column that isn't there — and nothing
anywhere else in the UI says so.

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

### Editing can strand a running job too (#57)

The same rule reaches past deletes. `printers.service.update` was a bare
`setattr` loop over whatever was supplied, and three of those fields decide
whether PrintMe can still see the machine: change `ip_address` or
`access_code`, or untick `enabled`, and `manager.sync()` tears the MQTT client
down — while `JobMonitor._sweep` skips a printer it has no status for. The job
it was watching then sits in PRINTING with no `ended_at` forever: not failed,
not finished, just abandoned, and only fixable by finding it and cancelling it
by hand.

So `CONNECTION_FIELDS` is guarded with the same `ACTIVE_STATES` check and the
same `PrinterInUseError` → 409 that `delete()` uses. Narrowly, though: it fires
only when the value actually **changes**, so re-submitting a form with its
fields untouched still works, and name/model/serial stay freely editable
mid-print because `sync()` never reads them. Refusing a rename because a print
is running would be its own bug.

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
