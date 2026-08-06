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

    # --- Build provenance (baked into the image at build time; see Dockerfile).
    # In a bare dev checkout these stay "unknown" and core.version falls back to
    # reading the git worktree directly.
    git_sha: str = "unknown"
    build_time: str = "unknown"

    # --- Sessions / auth ---
    secret_key: str = "change-me"
    session_max_age: int = 60 * 60 * 24 * 14  # 14 days
    session_https_only: bool = False

    # --- Default admin (seeded on first boot) ---
    admin_username: str = "admin"
    admin_password: str = "changeme"

    # --- Microsoft (Entra ID) OAuth login (#12) ---
    # Disabled until an Azure app registration is created and these are filled
    # in. `ms_tenant_id` may be a tenant GUID or 'common'/'organizations'.
    ms_oauth_enabled: bool = False
    ms_client_id: str = ""
    ms_client_secret: str = ""
    ms_tenant_id: str = "common"
    # Absolute redirect/callback URL registered in Azure. If blank it's derived
    # from the incoming request (fine behind a single, stable hostname).
    ms_redirect_uri: str = ""

    # --- Storage ---
    storage_dir: Path = Path("./storage")

    # --- Bambu LAN defaults ---
    bambu_mqtt_port: int = 8883
    bambu_ftp_port: int = 990

    # How long a printer keeps counting as online across a dropped MQTT socket
    # (#29). Paho reconnects in about a second, and reporting that gap made the
    # card strobe ONLINE/OFFLINE and the JobMonitor stop watching the print on
    # every blip. A printer that is really off still goes offline, one window
    # later — set 0 to report the raw socket state.
    printer_offline_grace: float = 15.0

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
    go2rtc_api: str = "127.0.0.1:1984"   # go2rtc API/UI bind (host:port)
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
