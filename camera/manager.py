"""CameraManager — owns the go2rtc subprocess (the on-demand 'worker process'
from architecture.md), restreaming each printer's RTSP feed to the browser.

Generates a go2rtc.yaml from the enabled printers, launches go2rtc via
subprocess.Popen, and regenerates + restarts it when printers change. go2rtc +
bundled ffmpeg live under the local runtime dir (NOT OneDrive).
"""
from __future__ import annotations

import logging
import subprocess
import threading

import httpx
from sqlalchemy import select

from core.config import settings
from core.database import SessionLocal
from printers.models import Printer

logger = logging.getLogger(__name__)

# Models that expose an RTSP (rtsps) chamber stream over LAN.
RTSP_MODELS = {"H2D", "H2S", "X1", "X1C", "X1E", "P2", "P2S"}


def stream_name(printer_id: int) -> str:
    return f"printer-{printer_id}"


def api_host() -> str:
    """host:port the *app* uses to reach go2rtc's API.

    settings.go2rtc_api is a bind spec, so it may be a wildcard. Normalize any
    wildcard to loopback: go2rtc is only ever reached from inside this process
    (see camera/router.py — the browser never talks to it directly, because its
    config holds the printers' access codes and its API has no auth).
    """
    host, _, port = settings.go2rtc_api.rpartition(":")
    if host in ("", "0.0.0.0", "::", "[::]", "*"):
        host = "127.0.0.1"
    return f"{host}:{port}"


def mjpeg_stream_name(printer_id: int) -> str:
    """Companion stream the live view watches (#26).

    The printer only speaks H.264, which a plain <img> can't render, so go2rtc
    transcodes a second stream to MJPEG. It's a separate stream rather than a
    query on the first one because go2rtc only spins the ffmpeg process up while
    something is consuming it — nobody watching costs nothing.
    """
    return f"printer-{printer_id}-mjpeg"


def mjpeg_source(printer_id: int) -> str:
    src = f"ffmpeg:{stream_name(printer_id)}#video=mjpeg"
    args = (settings.go2rtc_mjpeg_args or "").strip()
    return f"{src}#raw={args}" if args else src


def rtsp_source(p: Printer) -> str | None:
    if (p.model or "").upper() not in RTSP_MODELS:
        return None
    return f"rtsps://bblp:{p.access_code}@{p.ip_address}:322/streaming/live/1"


class CameraManager:
    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    # --- lifecycle ---
    def start(self) -> None:
        if not settings.camera_enabled:
            logger.info("camera disabled (CAMERA_ENABLED=false)")
            return
        if not settings.go2rtc_bin_path.exists():
            logger.warning("go2rtc binary not found at %s — camera disabled. "
                           "Download it to that path to enable video.",
                           settings.go2rtc_bin_path)
            return
        self._write_config()
        self._spawn()

    def stop(self) -> None:
        with self._lock:
            self._kill()

    def sync(self) -> None:
        """Regenerate config + restart go2rtc to reflect printer changes."""
        if not settings.camera_enabled or not settings.go2rtc_bin_path.exists():
            return
        with self._lock:
            self._write_config()
            self._kill()
            self._spawn()

    # --- internals ---
    def _spawn(self) -> None:
        try:
            self._proc = subprocess.Popen(
                [str(settings.go2rtc_bin_path), "-config",
                 str(settings.go2rtc_config_path)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            logger.info("go2rtc started (pid %s)", self._proc.pid)
        except OSError as exc:
            logger.warning("failed to start go2rtc: %r", exc)
            self._proc = None

    def _kill(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None

    def _write_config(self) -> None:
        with SessionLocal() as db:
            printers = list(db.scalars(
                select(Printer).where(Printer.enabled.is_(True))
            ))
        lines = [
            "api:",
            f"  listen: \"{_loopback_listen()}\"",
            "log:",
            "  level: warn",
            "ffmpeg:",
            f"  bin: {settings.ffmpeg_bin_path.as_posix()}",
            "streams:",
        ]
        count = 0
        for p in printers:
            src = rtsp_source(p)
            if src:
                lines.append(f"  {stream_name(p.id)}: {src}")
                # Quoted: the source contains '#' and spaces, which bare YAML
                # would read as a comment.
                lines.append(f"  {mjpeg_stream_name(p.id)}: \"{mjpeg_source(p.id)}\"")
                count += 1
        settings.go2rtc_config_path.parent.mkdir(parents=True, exist_ok=True)
        settings.go2rtc_config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        logger.info("wrote go2rtc config with %s stream(s)", count)

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def mjpeg_url(self, printer_id: int) -> str:
        """Upstream MJPEG stream URL for the authenticated proxy in the router.

        Internal only — the browser reaches it through our own origin (see
        camera/router.py), so go2rtc's port never has to be published. Points at
        the transcoded companion stream, not the raw H.264 one, so a plain <img>
        can render it at the tuned bitrate.
        """
        return (f"http://{api_host()}/api/stream.mjpeg"
                f"?src={mjpeg_stream_name(printer_id)}")

    def snapshot(self, printer_id: int, timeout: float = 8.0) -> bytes | None:
        """Fetch a single JPEG frame from go2rtc (server-side proxy)."""
        if not self.is_running():
            return None
        url = (f"http://{api_host()}/api/frame.jpeg"
               f"?src={stream_name(printer_id)}")
        try:
            r = httpx.get(url, timeout=timeout)
            if r.status_code == 200 and r.content[:2] == b"\xff\xd8":
                return r.content
        except httpx.HTTPError:
            pass
        return None


def _loopback_listen() -> str:
    """settings.go2rtc_api, normalized for the config's `listen:` line so it
    can never bind beyond loopback — a stale/operator-supplied routable value
    (e.g. the previous release's documented "0.0.0.0:1984") would otherwise
    silently re-expose go2rtc's unauthenticated API and every printer's LAN
    access code (see the GO2RTC_API docstring in core/config.py). Mirrors
    api_host()'s wildcard normalization; unlike api_host() (called on every
    camera request) this logs when it had to override an operator's value, so
    the reason a routable GO2RTC_API stopped working is visible.
    """
    host, _, port = settings.go2rtc_api.rpartition(":")
    if host in ("", "0.0.0.0", "::", "[::]", "*"):
        logger.warning(
            "GO2RTC_API=%r would bind go2rtc's unauthenticated API (which "
            "carries every printer's LAN access code) to all interfaces — "
            "overriding to loopback (127.0.0.1). Update GO2RTC_API in .env "
            "to silence this.", settings.go2rtc_api)
        host = "127.0.0.1"
    return f"{host}:{port}"


manager = CameraManager()
