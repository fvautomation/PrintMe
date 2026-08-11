"""Single source of truth for configuration.

All config comes from environment variables loaded from a `.env` file (see
architecture.md — the file is mounted/read directly, not injected as OS env
vars, so the app can read *and* rewrite it). Nothing else in the codebase reads
os.environ directly.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- App ---
    app_host: str = "0.0.0.0"
    app_port: int = 8887
    debug: bool = False
    # uvicorn only trusts X-Forwarded-Proto/X-Forwarded-For from these client
    # IPs (passed straight through as `forwarded_allow_ips`; uvicorn's own
    # default is "127.0.0.1"). Behind a reverse proxy (e.g. Caddy) running in
    # a separate Docker network namespace, the proxy connects from its bridge
    # IP, not 127.0.0.1 — left at the default, those headers are silently
    # ignored, which has two consequences: request.url_for() and friends
    # generate http:// URLs even though the client is on https://, and
    # anything that throttles/keys by client IP (see auth/throttle.py) sees
    # every request as coming from the proxy, collapsing per-IP limits into
    # one global one. Set this to the proxy's address, or "*" when the app is
    # reachable ONLY through that proxy (never exposed directly).
    forwarded_allow_ips: str = "127.0.0.1"

    # --- Build provenance (baked into the image at build time; see Dockerfile).
    # In a bare dev checkout these stay "unknown" and core.version falls back to
    # reading the git worktree directly.
    git_sha: str = "unknown"
    build_time: str = "unknown"

    # --- Sessions / auth ---
    secret_key: str = "change-me"
    session_max_age: int = 60 * 60 * 24 * 14  # 14 days
    # Secure by default so the session cookie always carries the `Secure`
    # flag. Only set this false for local plain-HTTP development (e.g.
    # `python main.py` on http://localhost) — a browser silently refuses to
    # send a Secure cookie back over plain http, which makes login look like
    # it silently failed. Any real deployment sits behind HTTPS (see Caddy
    # notes in README.md) and must leave this true.
    session_https_only: bool = True

    # --- Default admin (seeded on first boot) ---
    admin_username: str = "admin"
    # Left blank on purpose: a fixed default password is identical on every
    # install. When empty (or still the literal "changeme" from an older
    # .env), auth.service.seed_admin generates a random one instead and logs
    # it once. Set this explicitly to pick your own.
    admin_password: str = ""

    # --- Microsoft (Entra ID) OAuth login (#12) ---
    # Disabled until an Azure app registration is created and these are filled
    # in. `ms_tenant_id` MUST be your specific tenant GUID — 'common' /
    # 'organizations' / 'consumers' are refused (see auth/oauth.py) because
    # they'd let any Microsoft account in the world sign in.
    ms_oauth_enabled: bool = False
    ms_client_id: str = ""
    ms_client_secret: str = ""
    ms_tenant_id: str = ""
    # Absolute redirect/callback URL registered in Azure. If blank it's derived
    # from the incoming request (fine behind a single, stable hostname).
    ms_redirect_uri: str = ""

    # --- Storage ---
    storage_dir: Path = Path("./storage")
    # Uploads larger than this are rejected with 413 before the whole file is
    # held in memory (files/router.py reads in chunks and aborts early).
    max_upload_mb: int = 200

    # --- Logging / the in-app error log (/logs) ---
    # This app is deployed to a host its users have no shell on, so errors have
    # to be readable from inside the app itself. See logs/__init__.py.
    # Level at and above which records are stored in the database. INFO makes
    # the page a firehose; DEBUG is for a specific hunt and will churn rows.
    log_capture_level: str = "WARNING"
    # Rotating full-detail file under <storage_dir>/logs. Independent of the
    # DB copy on purpose: it is what you read when the DB is the broken thing.
    log_file_max_mb: int = 5
    log_file_backups: int = 3
    # Bounds on the stored table. It shares the SQLite file with the fleet's
    # real data, so an unbounded error log is a way to fill the volume.
    log_retention_days: int = 14
    log_max_rows: int = 5000
    # Of `log_max_rows`, the most that may be browser-sourced. Any signed-in
    # user can POST client errors, and every distinct message is its own row, so
    # without a separate ceiling a scripted caller could push the table to its
    # cap and evict every server-side WARNING and ERROR older than the flood —
    # emptying the one copy operators can reach (#F18). 0 disables the sub-cap.
    log_max_client_rows: int = 1000
    # Identical records arriving within this window become one row with a
    # count, instead of burying every other problem. 0 disables collapsing.
    log_dedupe_window_s: int = 60
    # Browser-side errors (window.onerror, rejected promises, failed API calls)
    # POSTed back by static/js/app.js. This is how a control that does nothing
    # when clicked becomes visible at all; turn it off to stop accepting them.
    log_client_reports: bool = True
    log_client_rate_per_min: int = 60

    # --- Bambu LAN defaults ---
    bambu_mqtt_port: int = 8883
    bambu_ftp_port: int = 990

    # How long a printer keeps counting as online across a dropped MQTT socket
    # (#29). Paho reconnects in about a second, and reporting that gap made the
    # card strobe ONLINE/OFFLINE and the JobMonitor stop watching the print on
    # every blip. A printer that is really off still goes offline, one window
    # later — set 0 to report the raw socket state.
    printer_offline_grace: float = 15.0

    # Hours a day the fleet is actually expected to be printing. It exists only
    # to turn a queue's total print time into a number of days (#52): "26h 15m
    # queued" doesn't answer "will this be done this week?" and 24 does. Left at
    # round-the-clock, because a queue deep enough to ask has the machines run
    # overnight; set it to the length of a staffed shift where plates only get
    # changed while someone is in, and every days figure follows.
    queue_print_hours_per_day: float = 24.0

    # Log prints started outside PrintMe (Bambu Studio / Handy / touchscreen)
    # by adopting them from printer telemetry, so the log book and stats are
    # complete (#22). Turn off to record only prints PrintMe itself started.
    track_external_prints: bool = True

    # --- Camera / go2rtc ---
    camera_enabled: bool = True
    # If unset, these default to <storage_dir>/../bin/... and <storage_dir>/../go2rtc.yaml
    go2rtc_bin: Path | None = None
    ffmpeg_bin: Path | None = None
    go2rtc_config: Path | None = None
    # go2rtc API/UI bind (host:port). KEEP THIS ON LOOPBACK: go2rtc's generated
    # config embeds each printer's LAN access code in its rtsps:// source URL and
    # its API has no authentication, so a routable bind hands those credentials
    # to anyone who can reach the port. The browser gets camera frames through
    # the app's authenticated proxy instead (camera/router.py).
    go2rtc_api: str = "127.0.0.1:1984"
    # ffmpeg arguments for the MJPEG transcode the live view consumes (#26). The
    # untouched transcode of an H2D chamber cam runs ~1.2 MB/s; these bring it to
    # ~330 KB/s at 720p, which is what makes the live view usable over WiFi. Set
    # empty for full rate/resolution.
    go2rtc_mjpeg_args: str = "-r 6 -q:v 7 -vf scale=-2:720"

    # --- Derived paths ---
    @property
    def db_path(self) -> Path:
        return self.storage_dir / "app.db"

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.db_path.as_posix()}"

    @property
    def uploads_dir(self) -> Path:
        return self.storage_dir / "uploads"

    @property
    def request_uploads_dir(self) -> Path:
        """Source files (STEP/STL/Bambu project) attached to a part request.

        Deliberately *not* `uploads_dir`. That directory holds verified
        `.gcode.3mf` the app will FTP to a printer's SD card; these are
        un-sliced design files nobody can print. Keeping them in separate trees
        means a stray STL can never be picked up as a printable revision.
        """
        return self.storage_dir / "request_uploads"

    @property
    def log_dir(self) -> Path:
        return self.storage_dir / "logs"

    @property
    def log_file(self) -> Path:
        return self.log_dir / "printme.log"

    @property
    def runtime_dir(self) -> Path:
        """Local (non-synced) dir holding bundled binaries + go2rtc config."""
        return self.storage_dir.parent

    @property
    def go2rtc_bin_path(self) -> Path:
        return self.go2rtc_bin or (self.runtime_dir / "bin" / "go2rtc.exe")

    @property
    def ffmpeg_bin_path(self) -> Path:
        return self.ffmpeg_bin or (self.runtime_dir / "bin" / "ffmpeg.exe")

    @property
    def go2rtc_config_path(self) -> Path:
        return self.go2rtc_config or (self.runtime_dir / "go2rtc.yaml")


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
