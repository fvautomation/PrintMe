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
- `ADMIN_PASSWORD` — your login password (user is `admin`)
- **`STORAGE_DIR`** — ⚠️ **must be OUTSIDE any cloud-synced folder** (OneDrive /
  Dropbox / Google Drive). Sync engines move/dehydrate files under the running
  app and can corrupt SQLite. Use e.g. `C:/Users/<you>/AppData/Local/PrintMe/storage`.
  The app logs a warning at startup if it detects a synced path.

## Run

```bash
.venv\Scripts\python main.py
```

Open http://localhost:8887 and log in (`admin` / your `ADMIN_PASSWORD`).
Migrations run automatically on boot; the default admin is seeded on first start.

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
   parts however you like — drag a part onto a folder, or use the folder select in
   *Manage parts*. Folders are organisation only; no total reads them.
3. **Jobs** — add a file to a printer's queue, reorder freely, and **explicitly
   Start** (nothing auto-starts). On `FINISH` the job is logged success and the
   plate's object count is credited to the part; on `FAILED` the error is logged.
4. **Log book** (bottom of the Jobs page) — every print the machines run, not
   just PrintMe's own. A print started from Bambu Studio, Bambu Handy or the
   printer's touchscreen is adopted from telemetry and logged too, tagged
   `external`, with its print time measured and its filament/part filled in
   automatically when the print matches a file in your library. Bambu's LAN
   protocol never reports grams consumed, so for prints that match nothing you
   can click the filament figure and type it in. Turn the whole thing off with
   `TRACK_EXTERNAL_PRINTS=false`.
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
6. **Reports** — the same numbers for *a period you choose* and *the parts you
   pick*: a stacked-bar (or line) chart over days/weeks/months, totals per part,
   and a CSV export. Prints land in the period they finished in. The current
   report is in the page URL, so a report can be bookmarked or pasted to someone.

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

go2rtc listens on `:1984`, but **the browser never talks to it** — both the card
snapshots and the live view are proxied through PrintMe's own port, so the app
works over a single port (and over HTTPS, and on a phone). Each printer gets two
go2rtc streams: `printer-N` (the raw H.264 restream) and `printer-N-mjpeg`, an
ffmpeg transcode the live view plays in a plain `<img>`. The transcode only runs
while someone is watching; `GO2RTC_MJPEG_ARGS` tunes its rate/size (default
`-r 6 -q:v 7 -vf scale=-2:720` ≈ 330 KB/s).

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
Uploads go in the same archive, alongside a `manifest.json` of row/file counts to
verify against after the restore.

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

Not included, deliberately: `go2rtc.yaml` (regenerated on boot) and the app's
stdout logs (they live in Docker's log driver; the print history you care about
is rows in `app.db`, which does travel).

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
stats/             aggregation over the jobs table (all-time or a date range) + parts x printer
reports/           windowed/bucketed version of the same aggregation + CSV
docs/              bambu-lan-protocol.md (H2D-verified MQTT/FTP/RTSP reference)
spikes/            throwaway hardware-validation scripts
```
