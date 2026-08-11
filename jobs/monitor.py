"""JobMonitor — daemon thread that turns printer telemetry into job outcomes.

Watches each printer that has a PRINTING job and, per architecture.md's daemon-
thread background model, records success/failure from gcode_state:

  * gcode_state RUNNING/PAUSE/PREPARE/SLICING  -> mark that we've seen the print
    actually running (guards against a stale FINISH from the previous print).
  * FINISH, or progress reaching 100%  -> SUCCESS  (credits quantity to the part).
  * FAILED                             -> FAILED   (records the error code).
  * IDLE after running (no FINISH/100%) -> FAILED  (stopped on the printer).

Completion is detected by FINISH *or* 100% progress: gcode_state is delta-merged
and flips FINISH->IDLE quickly, so a 3s poll can miss the transient FINISH —
progress holds at 100 through the finish/cooldown window and is the reliable
signal that keeps a completed print from being left stuck in PRINTING (#18).

The same sweep also **adopts externally-started prints** (#22): a printer that
is running a print PrintMe never started (Bambu Studio, Handy, the touchscreen,
or a print already underway when the app booted) gets a job row opened for it,
so the log book and every stats aggregate stay complete. From that point the
print is tracked exactly like a queued one.

Offline printers are left alone (no false failures); the job resumes tracking
when telemetry returns.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta

from sqlalchemy import select

from core.config import settings
from core.database import SessionLocal
from jobs import service
from jobs.models import PRINTING, TERMINAL_STATES
from printers.manager import manager
from printers.models import Printer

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
        # printer_id -> subtask_name of the print we just concluded on it.
        # A job is often concluded at 100% *while gcode_state is still RUNNING*
        # (the cooldown window), so without this the very next sweep would
        # re-adopt the same physical print as a bogus "external" job. Keyed by
        # subtask_name rather than a plain flag so that a genuinely different
        # print started right afterwards is still picked up immediately.
        self._cooling: dict[int, str | None] = {}
        # job id -> time.monotonic() when a sweep first observed the job in
        # PRINTING without having seen it actually running yet. The start
        # grace (below) is measured from this rather than from
        # `job.started_at`, a wall-clock DB column: on a host whose clock
        # steps backwards (#24), `datetime.now() - job.started_at` can be
        # wrong by the same magnitude as the grace itself. A process restart
        # loses this dict and simply restarts the grace for any job still
        # waiting to be seen running — safer than trusting a wall-clock
        # delta across the gap.
        self._start_seen: dict[int, float] = {}

    def note_concluded(self, printer_id: int | None,
                       subtask_name: str | None) -> None:
        """Suppress re-adoption on `printer_id` for the print named here (#F02).

        The sweep sets this for itself whenever it concludes a job, but a job can
        also leave PRINTING from a *request* thread — cancel_job — and the sweep
        never sees that transition at all. What it sees three seconds later is a
        printer still reporting RUNNING with no active job against it, which is
        the exact signature of a print started outside PrintMe. So it adopted the
        print the operator had just cancelled, inherited the part and quantity by
        matching the filename, and credited production for it when the print
        ended: one cancel, two rows, objects counted that nobody kept.

        Keyed by name rather than a flag so a genuinely different print started
        straight afterwards is still picked up immediately.
        """
        if printer_id is not None:
            self._cooling[printer_id] = subtask_name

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
            active_ids = {job.id for job in active}
            # Jobs that left PRINTING since the last sweep (concluded, or the
            # row vanished) no longer need grace tracking — drop them so this
            # dict cannot grow without bound over a long-running process.
            for job_id in list(self._start_seen):
                if job_id not in active_ids:
                    self._start_seen.pop(job_id, None)

            for job in active:
                status = manager.status(job.printer_id)
                if status is None or not status.online:
                    continue
                gs = (status.gcode_state or "").upper()

                pct = status.progress_pct
                done = pct is not None and pct >= 100

                if gs in _RUNNING_STATES:
                    # Print is actually running — now terminal states are trustworthy.
                    first_running_sweep = not job.seen_running
                    if first_running_sweep:
                        job.seen_running = True
                        db.commit()
                        self._start_seen.pop(job.id, None)  # grace no longer applies
                    # 100% while still "running" (final cooldown) IS completion.
                    # Catch it now, before the state can flip to IDLE and the
                    # percent reset, so a finished print is never left stuck.
                    #
                    # But not on the sweep that first sees it run: progress is
                    # delta-merged and survives between prints, so it can still
                    # hold 100 from the print before (#F03) — which concluded a
                    # just-started job as a 0-second success and let the real
                    # print run untracked. start_job clears that value; this is
                    # the second line of defence for a print started outside
                    # PrintMe, or one whose clear was lost to a restart.
                    if done and not first_running_sweep:
                        service.mark_success(db, job)
                elif job.seen_running:
                    # No longer running after we saw it run -> the print ended.
                    # Detect completion by FINISH *or* 100% progress: gcode_state
                    # is delta-merged and flips FINISH->IDLE quickly, so a 3s poll
                    # can miss the transient FINISH. Progress stays at 100 through
                    # the whole finish/cooldown window, so it's the reliable signal.
                    if gs == "FINISH" or done:
                        service.mark_success(db, job)
                    elif gs == "FAILED":
                        service.mark_failed(db, job, str(status.error_code or ""))
                    elif gs == "IDLE":
                        # Fell back to idle without FINISH/100% -> stopped or
                        # cancelled on the printer itself.
                        service.mark_failed(db, job,
                                            str(status.error_code or "") or "stopped")
                    # any other transient state: wait for the next poll
                elif not job.seen_running:
                    # Haven't seen it run yet. A FINISH/FAILED here is almost always
                    # STALE state left over from the previous print — do NOT conclude
                    # immediately (this caused false failures). Only after a grace
                    # period, if the printer never left the failed/idle state, treat
                    # it as a rejected start.
                    #
                    # Elapsed time is measured with time.monotonic() from the sweep
                    # that first observed this job PRINTING-but-not-yet-running (see
                    # `self._start_seen` in __init__), not from `job.started_at` — a
                    # wall-clock DB column compared against `datetime.now()` is
                    # exactly as unreliable as the ~25s clock oscillation the grace
                    # itself is sized for (#24).
                    first_seen = self._start_seen.setdefault(job.id, time.monotonic())
                    elapsed = time.monotonic() - first_seen
                    if gs in ("FAILED", "IDLE") and elapsed > _START_GRACE.total_seconds():
                        code = str(status.error_code or "")
                        service.mark_failed(db, job, code)
                        logger.warning("job %s: never started (printer %s, error %s) "
                                       "— marked failed", job.id, gs, code)

                if job.status in TERMINAL_STATES and job.printer_id is not None:
                    # Block re-adopting this same print during its cooldown.
                    self._cooling[job.printer_id] = status.subtask_name
                    self._start_seen.pop(job.id, None)

            if settings.track_external_prints:
                self._adopt_external(db)

    # --- externally-started prints (#22) ------------------------------------
    def _adopt_external(self, db) -> None:
        """Open a log entry for any printer running a print we didn't start."""
        # Materialized: record_external_start commits inside the loop, which
        # would otherwise expire the rows mid-iteration.
        printer_ids = list(db.scalars(
            select(Printer.id).where(Printer.enabled.is_(True))))
        for printer_id in printer_ids:
            status = manager.status(printer_id)
            if status is None or not status.online:
                continue
            gs = (status.gcode_state or "").upper()

            if gs not in _RUNNING_STATES:
                # Idle/finished/failed — the printer has settled, so a print
                # started after this point is genuinely a new one.
                self._cooling.pop(printer_id, None)
                continue
            if printer_id in self._cooling:
                if self._cooling[printer_id] == status.subtask_name:
                    continue        # still the print we just closed out
                self._cooling.pop(printer_id)   # a different print is running
            # A print sitting at 100% is finishing, not starting. Second line of
            # defence for the cooldown window when `_cooling` was lost to a
            # restart: adopting there would duplicate a job we already closed.
            pct = status.progress_pct
            if pct is not None and pct >= 100:
                continue
            if service.active_job_for_printer(db, printer_id):
                continue  # PrintMe started this one; already being tracked

            service.record_external_start(db, printer_id, status)


monitor = JobMonitor()
