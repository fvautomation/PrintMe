# PrintMe

Self-hosted fleet manager for Bambu Lab printers (built for the **H2 series**,
LAN-only). Upload verified `.gcode.3mf`, queue and start prints across multiple
printers from one place, watch the live camera, see live telemetry (nozzle/bed
temps, AMS filaments, progress), and track success/fail stats plus **total parts
printed per unique part**.

Built on the FastAPI skeleton in [architecture.md](architecture.md): FastAPI +
Uvicorn, SQLite/WAL + SQLAlchemy + Alembic-on-boot, `pydantic-settings` from
`.env`, session-cookie auth, feature-package layout, server-rendered Jinja2 UI.

## Requirements

- Python 3.11+ (developed on 3.14)
- Each printer in **LAN Mode → Developer Mode** (see [docs/bambu-lan-protocol.md](docs/bambu-lan-protocol.md)),
  with its **LAN access code** and **LAN Mode Liveview** enabled for the camera.
- For video: bundled `go2rtc.exe` + `ffmpeg.exe` (see Camera below).

## Setup

```bash
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env          # then edit it (see below)
```

Edit `.env`:
- `SECRET_KEY` — `python -c "import secrets; print(secrets.token_hex(32))"`
- `ADMIN_PASSWORD` — your login password (user is `admin`). Leave it blank and
  one is generated for you and printed once in the startup log — see
  "Default admin password" below.
- **`STORAGE_DIR`** — ⚠️ **must be OUTSIDE any cloud-synced folder** (OneDrive /
  Dropbox / Google Drive). Sync engines move/dehydrate files under the running
  app and can corrupt SQLite. Use e.g. `C:/Users/<you>/AppData/Local/PrintMe/storage`.
  The app logs a warning at startup if it detects a synced path.

### Default admin password

`ADMIN_PASSWORD` has no built-in default anymore — a fixed password shared by
every install is worse than no default. If it's left blank (or still says the
old `changeme` from a stale `.env`), a random one is generated with `secrets`
and logged **once**, in a hard-to-miss banner, the first time the app boots
with an empty users table:

```
==================================================================
  No ADMIN_PASSWORD was configured (or it was left at the old
  default "changeme"), so a random admin password was generated:

      username: admin
      password: <random>

  This will NOT be shown again. ...
==================================================================
```

Watch `docker logs` (or the console) on first boot and capture it, or just set
`ADMIN_PASSWORD` yourself before the first run. This only ever runs while the
users table is empty, so it never touches an existing install.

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

An admin can reset a **local** account's password from `/users` ("Set password…"),
which is the answer to "an operator forgot theirs" — previously that needed
`reset_admin_password.py` behind a `docker exec`. Accounts that sign in with
Microsoft have no such control: their credentials live in the directory, and a
local password on one would be a second, quieter way in.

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

## Run

```bash
.venv\Scripts\python main.py
```

Open http://localhost:8887 and log in (`admin` / your `ADMIN_PASSWORD`).
Migrations run automatically on boot; the default admin is seeded on first start.

⚠️ **Running locally over plain http (`python main.py` on `http://localhost`)
you MUST set `SESSION_HTTPS_ONLY=false` in `.env`.** The session cookie is
`Secure` by default (see below), and a browser silently refuses to send a
`Secure` cookie back over plain http — login will appear to succeed (you get
redirected) but every following page bounces you straight back to `/login`
with no error. This has cost people an afternoon of debugging; if login looks
like it's silently failing, check this first.

## Deploying behind a reverse proxy (HTTPS)

PrintMe is designed to sit behind a TLS-terminating reverse proxy (e.g.
[Caddy](https://caddyserver.com/)) rather than terminate HTTPS itself. Two
settings matter for that:

- **`SESSION_HTTPS_ONLY`** — leave this at its default (`true`) in any real
  deployment, so the session cookie carries the `Secure` flag. Only set it
  `false` for local plain-HTTP dev (see above).
- **`FORWARDED_ALLOW_IPS`** — uvicorn only trusts `X-Forwarded-Proto` /
  `X-Forwarded-For` from the client IPs listed here (its own default, and
  this app's default, is `127.0.0.1`). In Docker, a proxy on the bridge
  network does NOT connect from `127.0.0.1`, so left at the default those
  headers are silently ignored, with two consequences:
  - `request.url_for()` and any absolutely-generated URL come out as
    `http://…` even though the client is on `https://…`.
  - Anything that keys or throttles by client IP (e.g. the login throttle,
    `auth/throttle.py`) sees every request as coming from the proxy, which
    collapses a per-IP limit into one shared global one.

  Set it to the proxy's address, or `*` when the app is reachable **only**
  through that proxy (never exposed directly on a routable interface).

- **`MS_REDIRECT_URI`** — behind a proxy, set this explicitly to the public
  `https://<your-domain>/auth/microsoft/callback` URL rather than leaving it
  blank to be derived from the incoming request. Azure requires an exact
  match against the registered redirect URI and rejects `http://` for
  anything other than `localhost`; a derived URL behind a proxy that didn't
  set `FORWARDED_ALLOW_IPS` would come out as `http://…` and Azure would
  refuse it.

## Using it

1. **Printers** — add each printer (name, model, IP, LAN access code). Live
   status, temps, AMS, and camera appear on the card. The serial auto-discovers.
   **Print speed** is on the card too: Bambu offers four profiles (Silent /
   Standard / Sport / Ludicrous), so the control steps between them with − and +
   and shows the live feed rate the printer reports. It works mid-print — that's
   the point — and while idle it sets the profile the next print starts in.
   A printer whose MQTT link keeps dropping says so on its card (with a reconnect
   count), instead of just blinking OFFLINE; see `PRINTER_OFFLINE_GRACE` below.
2. **Files** — upload the `.gcode.3mf` exported from Bambu Studio
   ("Export plate sliced file"). It's parsed/verified (plates, objects, filament,
   time, thumbnail) and filed against a **Part** taken from its file name, so
   per-part totals aggregate across re-slices without anything to remember:
   `tray-clip.gcode.3mf`, `tray-clip_v2.gcode.3mf` and `tray-clip_plate_1.gcode.3mf`
   all land on *tray clip*, while `hinge_left` and `hinge_right` stay separate.
   Change the *Part* column on any file if a guess was wrong. **Folders** group
   parts however you like — drag a part onto a folder, or use the folder select on
   the part's own row. Folders are organisation only; no total reads them.
   The upload dialog can settle both up front: name the part there (or pick one
   from the list) and choose the folder, which defaults to whichever folder the
   tree is browsing. Leave it alone and you get the old behaviour — a part named
   after each file. A part that already exists keeps the folder it's in; the tree
   is where a part gets moved.
   **Parts live in this table**, not in a dialog beside it: the grey row above each
   set of revisions *is* the part, and the ✎ / ✕ on it rename, renumber, re-file or
   delete it. *+ New part* is only for the other order of events — the part is
   known (it has a number, it belongs in a folder) before anything is sliced for
   it. A part with no revisions yet is still listed, so it can't get lost.
   **Look inside a file** before printing it: the 🔍 on a row (or its thumbnail)
   opens the plate preview Bambu Studio baked in, the size of what's on it
   (W × D × H in mm, prime tower excluded), print time, filament, layer count, and
   the profile it was sliced with — layer height, walls, infill, brim,
   temperatures. A plate that has **supports** gets its own section for them: type
   and style, the overhang threshold, the gap left above, below and to the side of
   the part, what they are printed in, and the interface layers — the settings that
   decide whether supports come off cleanly. A plate with no supports says just
   that, because a Bambu export leaves the whole support block at whatever it was
   last set to, and itemising it would describe supports that never get laid down.
   Multi-plate exports have a picture and a set of figures per
   plate. It is read out of the stored file when you open it, so files uploaded
   long before this existed show just as much. It is not a 3D viewer: a sliced
   export contains no model mesh, only the rendered preview and the gcode.
   The same inspector opens from a queue row on the Jobs page.
3. **Jobs** — add a file to a printer's queue, reorder freely, and **explicitly
   Start** (nothing auto-starts). On `FINISH` the job is logged success and the
   plate's object count is credited to the part; on `FAILED` the error is logged.
   Queued work is not stuck where it was put: *Move to…* on any queued row sends
   it to another printer or back to the general queue, and the general queue's
   *Assign to…* sends it out again. A print that is already running stays on its
   machine — cancel it first.
   **Reorder by dragging** a row up or down its queue, including the general
   queue; ▲▼ still move one place at a time, which is the route on a phone or a
   keyboard. Dragging stays inside one queue — sending work to another machine is
   *Move to…*, because a queue position means nothing in a queue it isn't in.
   Every queued row carries **how long it will take and what it prints in** —
   the slicer's estimate for *that job's plate*, not the file's all-plate total —
   and the **🔍** beside its name opens the same file inspector the Files page has,
   at that job's plate, so "is this the right thing, sliced the right way?" can be
   answered without leaving the queue.
   Each queue heads with its own total — "5 queued · 12h 40m (760 min) · ≈1.2 days"
   — so print order can be chosen on time and spools instead of on file names. The
   days figure divides by `QUEUE_PRINT_HOURS_PER_DAY` (default 24, round-the-clock;
   set it to a staffed shift if plates only get changed while someone is in). A job
   whose file was never sliced has no estimate, so a total containing one reads as
   `12h 40m+` — a floor, never a quiet under-report.
   **Filament slots**: a print's filaments are matched to AMS trays on material and
   colour, which is right whenever one tray holds what the plate needs. When two
   hold the same thing and it matters which spool gets used down, *Slots…* on the
   row (or clicking the ⚠ AMS warning, which is the same dialog) names the tray for
   each filament and starts the print. The choice applies to that start only — it
   isn't saved on the job, because which spool to run down is about the machine as
   it stands right now.
4. **Log book** (bottom of the Jobs page) — every print the machines run, not
   just PrintMe's own. A print started from Bambu Studio, Bambu Handy or the
   printer's touchscreen is adopted from telemetry and logged too, tagged
   `external`, with its print time measured and its filament/part filled in
   automatically when the print matches a file in your library. Bambu's LAN
   protocol never reports grams consumed, so for prints that match nothing you
   can click the filament figure and type it in. Turn the whole thing off with
   `TRACK_EXTERNAL_PRINTS=false`.
   A print that matched nothing also has **no part**, so it shows as machine
   hours and no production. Click its **Part / File** cell to say what it made:
   pick a part (or create one from the same dialog) and the number of objects
   that came off the plate. If the same print has been running unfiled for
   weeks, one tick of *also file the other N* classifies the lot in one go.
   Picking *— no part —* un-files it again, which also puts its count back to
   zero — a part and what it produced always move together.
   **Log past print** back-fills history that predates PrintMe (or ran on a
   machine it wasn't watching): pick the date, printer, part and quantity, and
   the material, filament and print time are estimated from the part's newest
   sliced file — scaled to the quantity — for you to correct. A part that isn't
   in the library yet can be created from the same dialog, which is the usual
   case for old prints whose 3mf was never uploaded. These rows are tagged
   `manual` and count exactly like any other print.
5. **Stats** / **Dashboard** — fleet overview, per-printer hours and parts, and
   total parts produced per unique part. **Parts per printer** is the grid of
   which parts came off which machine, switchable between parts, hours and
   prints. Everything on the page is all-time by default and can be narrowed to
   a date range (the range lives in the page URL, so it can be bookmarked).
   External prints count toward machine time and filament; they only add to
   parts produced when they matched a library file.

   **Every figure is per plate run, not per file.** A job prints one plate, so
   the filament and time it is credited with are that plate's — a two-plate
   project's `total_weight_g` is both plates added together and would over-state
   either one. The estimate shown on the queue and the figure the finished print
   is booked at come from the same accessor, so they cannot drift apart.

   Work done on a printer that has since been **deleted** keeps its history, and
   appears in the *Parts per printer* grid under a **Retired** column — so the
   grid always reconciles with the tiles above it.
   A print that **isn't filed against a part** still shows up, under the name of
   the file it printed (or the name the printer gave the task), marked *not filed*
   at the end of both part tables — with a tile counting how many there are. It
   ran, so it's on the page; say what it made from the Jobs log book and it moves
   up into that part's own row.
6. **Reports** — the same numbers for *a period you choose* and *the parts you
   pick*: a stacked-bar (or line) chart over days/weeks/months, totals per part,
   and a CSV export. Prints land in the period they finished in. The current
   report is in the page URL, so a report can be bookmarked or pasted to someone.
7. **Requests** — how everyone else asks for a print, including people who can
   see nothing else in the app. Two ways to ask, and a request can use both:
   * **Something we've printed before** — pick it from the *Part* list. Parts
     with a sliced file ready are grouped under *Printed before* and show their
     material; approving one is a single click, because the file already exists.
   * **A design you already have** — attach the **STEP**, **STL** or **Bambu
     Studio `.3mf` project**, up to five files per request. PrintMe doesn't
     slice, so this is a handoff: staff download the attachment straight from
     the request row, slice it, upload the resulting `.gcode.3mf` on **Files**,
     then approve the request against that file. The approve dialog lists the
     attachments for exactly that reason.
   * **A file you sliced yourself** — attach the **`.gcode.3mf`** and there's no
     handoff: it already has toolpaths, so the approver clicks *Add to library &
     print this* on its report in the approve dialog and queues those exact
     bytes. No download-and-re-upload, and no chance of approving against the
     wrong file on the way back. It's the approver's click, not yours — sending
     the file doesn't put it in the library — and the file is re-checked at that
     point, so a project `.3mf` mislabelled as a slice is refused rather than
     queued.

   **Approving always names a file explicitly** — nothing is pre-selected. Files
   for the requested part are grouped first when the request picked one; an
   attachment request has no part, so the list is newest-upload-first, which puts
   the file you just sliced for it at the top. The decision note records which
   file was queued, so the choice is checkable afterwards from the request row.

   **One approval per request, however many times the button is pressed.** A
   request is claimed out of *pending* in the same step that queues it, so two
   overlapping decisions can't both land — the second is refused with
   "Request already approved" rather than putting a duplicate set of plate runs
   on the queue behind the first.

   **The approve dialog measures what was attached**, because a filename says
   nothing about the object and the two questions in front of the approver are
   "how urgent" and "which machine". For every attachment it shows the bounding
   box in millimetres and which printer models that fits (build volumes are a
   reference table in `printers/hardware.py` — add a model there if you add one to
   the Printers page). STL and 3MF are measured exactly, and 3MF honours the units
   and build transforms the file declares. STEP has no mesh to measure, so its box
   is taken from the CAD geometry's own coordinates and shown as *about*. An
   attachment that is itself a **sliced** `.gcode.3mf` gets the full treatment
   instead — print time, filament, and the whole slicer profile, the same report
   the Files page shows, plus the button that files it into the library. The
   dialog also states the machine time an approval commits ("About 21h 20m of
   machine time (1h 47m a plate)").

   Attachments are kept apart from the print library on purpose — a STEP file
   can never be mistaken for something a printer could run. Staff (and the
   person who sent it) can download an attachment at any time; nobody else can.
   *Measuring* one is staff-only: it reads the whole file off disk, and it is the
   approver's question.
   Files can be added or removed while a request is still pending, and are
   frozen once it's approved or rejected.

## Logs (admin) — when something doesn't work on the server

The production host is a server most people here have no shell on, so
`docker logs printme` is not a debugging option for the person who actually hit
the bug. **/logs** (admin-only, in the nav) is that view from inside the app:

* **Health checks** first, because they explain the whole class of "this feature
  is broken on the server but fine locally": the running version and commit, the
  **schema revision the database is on vs. the one this code wants**, any table
  or column the models expect and the DB doesn't have, whether `STORAGE_DIR` and
  the uploads directory are actually writable, free space, and whether the log
  capture itself is healthy. A deploy whose migrations never ran boots fine and
  then 500s on every feature the missing revision added — this panel names that
  in one line instead of leaving it to be inferred.
* **Every error, stored.** WARNING and above from the app (with the traceback,
  the request, and the user it happened to), *plus browser-side errors* — a JS
  exception, a rejected promise, a failed API call — posted back by the page.
  That last part is what makes "the upload button does nothing" visible at all;
  half of those failures never reach the server to be logged. Identical records
  inside a short window collapse into one row with a count, so one reconnect
  storm can't bury the other three problems.
* **The raw log file** (`<STORAGE_DIR>/logs/printme.log`, rotated) is readable
  from the same page. It carries INFO-level context — what the app was doing
  just *before* the error — and it is what you read when the database is the
  broken thing, including a boot that died in the migrations.
* **Download .txt** dumps the current filter for pasting into a bug report.
  **Clear stored** wipes the table for a clean baseline before reproducing
  something; it deliberately leaves the file on disk alone.

Errors keep going to stdout exactly as before, so nothing changes for whoever
*does* have the host. Retention and levels are tunable — see `LOG_*` in
`.env.example`.

## Printer connection

Each printer holds one MQTT connection, reconnected automatically. A reconnect
takes about a second, and reporting that gap as OFFLINE made healthy printers
appear to flicker and stopped job tracking on every blip — so a printer keeps
counting as online for **`PRINTER_OFFLINE_GRACE`** seconds (default `15`) after a
drop. Set it to `0` to see the raw socket state.

The drops are not hidden: the card shows a reconnect count, a link that drops 3+
times in 5 minutes is flagged as unstable on the card, and every drop is logged as
a WARNING with the reason code and how long the session lasted. If a printer keeps
flapping, the usual cause is **two PrintMe instances pointed at the same printer**
(e.g. a container plus a local `python main.py`); the printer's broker also stalls
under heavy camera/FTP load, so `CAMERA_ENABLED=false` is a quick way to rule that
half out.

## Camera (go2rtc)

Video uses a bundled [go2rtc](https://github.com/AlexxIT/go2rtc) subprocess that
restreams each printer's `rtsps://…:322` feed, transcoded via bundled ffmpeg.
Place both binaries in `<STORAGE_DIR>/../bin/` (i.e. `.../PrintMe/bin/`):
`go2rtc.exe` and `ffmpeg.exe`. Overridable via `GO2RTC_BIN` / `FFMPEG_BIN` in
`.env`.

go2rtc listens on **loopback only** (`GO2RTC_API`, default `127.0.0.1:1984`) and
must stay that way: its generated config embeds each printer's LAN access code in
the `rtsps://bblp:<code>@…` source URL, and its API has no authentication. Both
the card snapshots and the live view are proxied through PrintMe's own
session-authenticated endpoints, so **the browser never talks to go2rtc** and the
app works over a single port (and over HTTPS, and on a phone).

Each printer gets two go2rtc streams: `printer-N` (the raw H.264 restream) and
`printer-N-mjpeg`, an ffmpeg transcode the live view plays in a plain `<img>` at
`/api/printers/{id}/camera/stream.mjpeg`. The transcode only runs while someone is
watching; `GO2RTC_MJPEG_ARGS` tunes its rate/size (default
`-r 6 -q:v 7 -vf scale=-2:720` ≈ 330 KB/s).

MJPEG rather than WebRTC: WebRTC would need go2rtc's signalling websocket and
media port reachable from the browser, which is what leaked the credentials.
MJPEG costs more bandwidth and latency; restoring WebRTC would mean proxying
go2rtc's websocket through the app.

## Moving to another host

Git carries only code — **no data**. Parts, uploaded `.gcode.3mf` files, the job
log book (including externally-started prints), printers, users and requests all
live in the Docker volume `printme-data` (`/data/storage` inside it), and `.env`
is gitignored. Three things have to travel: the repo, `.env`, and a data snapshot.

```powershell
.\scripts\backup-data.ps1        # -> .\backups\printme-data-<utc>.tar.gz
```

Safe to run while prints are going: the DB is copied through SQLite's
online-backup API, so the snapshot is consistent without stopping the app.
Both file trees go in the same archive — the sliced `.gcode.3mf` library
(`uploads/`) and the STEP/STL/3mf files attached to requests
(`request_uploads/`) — alongside a `manifest.json` of row/file counts to verify
against after the restore.

On the new host, after `git clone` and copying `.env` across by hand (re-check
`SECRET_KEY`, `ADMIN_PASSWORD`, `SESSION_HTTPS_ONLY`; `STORAGE_DIR` is ignored
under Docker — the image sets it):

```bash
./scripts/restore-data.sh printme-data-<utc>.tar.gz   # restore-data.ps1 on Windows
docker compose up -d --build
```

Restore refuses to clobber a volume that already has a database unless given
`--force`/`-Force`, and even then it renames the old `storage/` to
`storage.pre-restore-<utc>` rather than deleting it. Nothing in the DB stores an
absolute path (a `PrintFile` keeps only its uuid filename), so a Windows-host
snapshot restores cleanly onto a Linux server.

If the snapshot came from an older deploy, Alembic migrates it forward on the new
host's first boot — the usual path, and the archive is the rollback point if a
migration goes wrong. Check what's pending before you start:
`docker compose run --rm printme alembic current` vs `alembic heads`.

Not included, deliberately: `go2rtc.yaml` (regenerated on boot), the app's stdout
logs (they live in Docker's log driver) and `storage/logs/printme.log` (rotating,
and superseded by the next boot). The print history you care about is rows in
`app.db`, which does travel — and so does the stored error log behind /logs,
since that is a table in the same file.

## Tests

```bash
.venv\Scripts\python -m pytest
```

## Layout

```
main.py            FastAPI app + lifespan (ordered startup)
core/              config, database, logging, templates
auth/              session-cookie login, admin seed
printers/          PrinterManager (MQTT daemon threads), FTPS client, CRUD, telemetry
files/             .3mf parse/verify, Part + PrintFile, upload/transfer
jobs/              queue + lifecycle, JobMonitor (success/fail + external-print logging),
                   hand-logged past prints
camera/            go2rtc subprocess manager + snapshot proxy
logs/              error capture (DB + rotating file), browser error ingest, /logs diagnostics
stats/             aggregation over the jobs table (all-time or a date range) + parts x printer
reports/           windowed/bucketed version of the same aggregation + CSV
docs/              bambu-lan-protocol.md (H2D-verified MQTT/FTP/RTSP reference)
spikes/            throwaway hardware-validation scripts
```
