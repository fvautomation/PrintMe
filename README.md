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
`.env`. go2rtc listens on **loopback only** (`GO2RTC_API`, default
`127.0.0.1:1984`) and must stay that way: its generated config embeds each
printer's LAN access code in the `rtsps://bblp:<code>@…` source URL, and its API
has no authentication. Both snapshots and the live view are proxied through
PrintMe's own session-authenticated endpoints, so the browser never talks to
go2rtc directly.

The live view is MJPEG (`/api/printers/{id}/camera/stream`) rather than WebRTC:
WebRTC would need go2rtc's signalling websocket and media port reachable from the
browser, which is what leaked the credentials. MJPEG costs more bandwidth and
latency; restoring WebRTC would mean proxying go2rtc's websocket through the app.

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
