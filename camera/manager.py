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
            f"  listen: \"{_port(settings.go2rtc_api)}\"",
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
        """go2rtc's MJPEG endpoint for this printer. Internal only — the browser
        reaches it through our own origin (see camera/router.py), so go2rtc's port
        never has to be published or routable from the LAN."""
        return (f"http://{settings.go2rtc_api}/api/stream.mjpeg"
                f"?src={mjpeg_stream_name(printer_id)}")

    def snapshot(self, printer_id: int, timeout: float = 8.0) -> bytes | None:
        """Fetch a single JPEG frame from go2rtc (server-side proxy)."""
        if not self.is_running():
            return None
        url = (f"http://{settings.go2rtc_api}/api/frame.jpeg"
               f"?src={stream_name(printer_id)}")
        try:
            r = httpx.get(url, timeout=timeout)
            if r.status_code == 200 and r.content[:2] == b"\xff\xd8":
                return r.content
        except httpx.HTTPError:
            pass
        return None


def _port(hostport: str) -> str:
    # go2rtc's listen wants ":PORT" or "HOST:PORT"; keep as given.
    return hostport if ":" in hostport else f":{hostport}"


manager = CameraManager()
