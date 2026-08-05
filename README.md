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
2. **Files** — upload the `.gcode.3mf` exported from Bambu Studio
   ("Export plate sliced file"). It's parsed/verified (plates, objects, filament,
   time, thumbnail). Assign each file to a **Part** so per-part totals aggregate
   across re-slices.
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
5. **Stats** / **Dashboard** — per-printer stats, fleet overview, and total parts
   produced per unique part. External prints count toward machine time and
   filament; they only add to parts produced when they matched a library file.
6. **Reports** — the same numbers for *a period you choose* and *the parts you
   pick*: a stacked-bar (or line) chart over days/weeks/months, totals per part,
   and a CSV export. Prints land in the period they finished in. The current
   report is in the page URL, so a report can be bookmarked or pasted to someone.

## Camera (go2rtc)

Video uses a bundled [go2rtc](https://github.com/AlexxIT/go2rtc) subprocess that
restreams each printer's `rtsps://…:322` feed, transcoded via bundled ffmpeg.
Place both binaries in `<STORAGE_DIR>/../bin/` (i.e. `.../PrintMe/bin/`):
`go2rtc.exe` and `ffmpeg.exe`. Overridable via `GO2RTC_BIN` / `FFMPEG_BIN` in
`.env`. go2rtc listens on `:1984`; the browser connects there directly for the
live player, and snapshots are proxied through PrintMe.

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
jobs/              queue + lifecycle, JobMonitor (success/fail + external-print logging)
camera/            go2rtc subprocess manager + snapshot proxy
stats/             aggregation over the jobs table
reports/           windowed/bucketed version of the same aggregation + CSV
docs/              bambu-lan-protocol.md (H2D-verified MQTT/FTP/RTSP reference)
spikes/            throwaway hardware-validation scripts
```
