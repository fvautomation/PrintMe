"""JobMonitor — daemon thread that turns printer telemetry into job outcomes.

Watches each printer that has a PRINTING job and, per architecture.md's daemon-
thread background model, records success/failure from gcode_state:

  * gcode_state RUNNING/PAUSE/PREPARE/SLICING  -> mark that we've seen the print
    actually running (guards against a stale FINISH from the previous print).
  * FINISH (after running)  -> SUCCESS  (credits quantity to the part).
  * FAILED                  -> FAILED   (records the error code).

Offline printers are left alone (no false failures); the job resumes tracking
when telemetry returns.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta

from core.database import SessionLocal
from jobs import service
from jobs.models import PRINTING
from printers.manager import manager

logger = logging.getLogger(__name__)

_RUNNING_STATES = {"RUNNING", "PAUSE", "PREPARE", "SLICING"}
_POLL_SECONDS = 3.0
# Grace period after start before a FAILED/idle state (with no observed running)
# is treated as a rejected start rather than stale state from a previous print.
_START_GRACE = timedelta(seconds=25)


class JobMonitor:
    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="job-monitor",
                                        daemon=True)
        self._thread.start()
        logger.info("JobMonitor started")

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        logger.info("JobMonitor stopped")

    def _loop(self) -> None:
        while not self._stop.wait(_POLL_SECONDS):
            try:
                self._sweep()
            except Exception:  # noqa: BLE001 — never let the monitor die
                logger.exception("JobMonitor sweep error")

    def _sweep(self) -> None:
        with SessionLocal() as db:
            active = service.list_jobs(db, status=PRINTING)
            for job in active:
                status = manager.status(job.printer_id)
                if status is None or not status.online:
                    continue
                gs = (status.gcode_state or "").upper()

                if gs in _RUNNING_STATES:
                    # Print is actually running — now terminal states are trustworthy.
                    if not job.seen_running:
                        job.seen_running = True
                        db.commit()
                elif job.seen_running and gs == "FINISH":
                    service.mark_success(db, job)
                elif job.seen_running and gs == "FAILED":
                    service.mark_failed(db, job, str(status.error_code or ""))
                elif not job.seen_running:
                    # Haven't seen it run yet. A FINISH/FAILED here is almost always
                    # STALE state left over from the previous print — do NOT conclude
                    # immediately (this caused false failures). Only after a grace
                    # period, if the printer never left the failed/idle state, treat
                    # it as a rejected start.
                    started = job.started_at or datetime.now()
                    if gs in ("FAILED", "IDLE") and datetime.now() - started > _START_GRACE:
                        code = str(status.error_code or "")
                        service.mark_failed(db, job, code)
                        logger.warning("job %s: never started (printer %s, error %s) "
                                       "— marked failed", job.id, gs, code)


monitor = JobMonitor()
