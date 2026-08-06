"""The logging handler that persists WARNING-and-up into the database.

Three properties matter more than anything else here, because this code runs
*inside* every failure path in the app:

1. It can never raise. A handler that throws turns one bug into two, and the
   second one is invisible (logging swallows handler errors).
2. It can never block a request. The write goes through a bounded queue to a
   daemon thread. Writing inline would be worse than slow: SQLite serialises
   writers, so a warning logged in the middle of a request's own write
   transaction would sit waiting on a lock its own connection holds until the
   30s busy timeout expired.
3. It can never recurse. Records from this module are ignored, so a failure to
   store a log line cannot generate another log line to store.

Dropped-on-the-floor is always preferable to any of those. Everything the
handler declines to store is still on stdout and in the rotating file, so
nothing is lost outright.
"""
from __future__ import annotations

import hashlib
import logging
import queue
import threading
import time
import traceback as tb_mod
from datetime import datetime, timedelta

from core.config import settings
from logs import context
from logs.models import SOURCE_CLIENT, SOURCE_SERVER, LogEntry

logger = logging.getLogger(__name__)

# Records from this module are never captured — see the recursion note above.
# Narrowly this module, NOT the whole `logs.` package: logs.context is where
# unhandled request exceptions are logged, and those are the single most
# important thing on the page.
_SELF = __name__

_QUEUE_MAX = 2000          # ~1 MB of pending records, worst case
_BATCH_MAX = 200
_PRUNE_EVERY = 100         # rows inserted between retention sweeps
_WRITE_FAIL_LOG_EVERY = 50  # don't narrate every failure of a broken DB

_MAX_MESSAGE = 4000
_MAX_TRACEBACK = 20000
_MAX_LOGGER = 120
_MAX_LOCATION = 200

_local = threading.local()


def _clip(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    value = str(value)
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _fingerprint(source: str, logger_name: str, levelno: int, message: str,
                 location: str | None, traceback_text: str | None) -> str:
    """Identity of a *problem*, as opposed to an occurrence of one.

    The formatted message is part of it, not the "%s"-template: collapsing
    "printer 3 unreachable" into "printer 4 unreachable" would hide half the
    fleet behind one row. Identical repeats — which is what a storm produces —
    still collapse.
    """
    # The exception's own last line ("TypeError: ...") distinguishes two
    # failures logged with the same message text.
    exc_line = ""
    if traceback_text:
        lines = [ln for ln in traceback_text.strip().splitlines() if ln.strip()]
        if lines:
            exc_line = lines[-1].strip()
    raw = "\x1f".join((source, logger_name, str(levelno), message,
                       location or "", exc_line))
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()


class LogCapture:
    """Owns the queue, the writer thread and the counters behind /logs."""

    def __init__(self) -> None:
        self._queue: queue.Queue[dict] = queue.Queue(maxsize=_QUEUE_MAX)
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        # Writes wait for this. configure_logging() runs as step 1 of the
        # lifespan and migrations as step 3, so early boot records — including
        # a failure *in* the migration — are queued before log_entries is
        # guaranteed to exist, and drained once it does.
        self._db_ready = threading.Event()
        self._handler: DatabaseLogHandler | None = None
        self._lock = threading.Lock()
        # Accepted but not yet written. Counted separately from the queue's own
        # size because a record the writer has taken off the queue but not yet
        # committed is still un-stored — and flush() would otherwise report
        # "drained" in that window, which is precisely when a test looks.
        self._pending = 0
        self._written = 0
        self._collapsed = 0
        self._dropped = 0
        self._write_failures = 0
        self._last_error: str | None = None
        self._since_prune = 0

    # --- installation ---------------------------------------------------
    def install(self, level: int) -> "DatabaseLogHandler":
        """Attach the handler to the root logger, replacing any previous one."""
        root = logging.getLogger()
        for existing in [h for h in root.handlers
                         if isinstance(h, DatabaseLogHandler)]:
            root.removeHandler(existing)
        handler = DatabaseLogHandler(self, level)
        root.addHandler(handler)
        self._handler = handler
        self._start_writer()
        return handler

    def _start_writer(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stopping.clear()
            self._thread = threading.Thread(target=self._run, name="log-writer",
                                            daemon=True)
            self._thread.start()

    def db_ready(self) -> None:
        """Called once migrations have run: the table is there, start writing."""
        self._db_ready.set()

    def stop(self, timeout: float = 2.0) -> None:
        self._stopping.set()
        self._db_ready.set()     # unblock a writer still waiting on migrations
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=timeout)

    def flush(self, timeout: float = 5.0) -> bool:
        """Block until everything accepted so far is written (or give up).

        Used by the page's refresh — the difference between "reproduce it,
        refresh, see it" and "refresh twice" — and by the tests.
        """
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                if self._pending == 0:
                    return True
            if self._stopping.is_set() or not (self._thread
                                               and self._thread.is_alive()):
                return False    # nothing is left to drain the backlog
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)

    # --- ingestion ------------------------------------------------------
    def record(self, *, level: str, levelno: int, logger_name: str, message: str,
               traceback_text: str | None = None, source: str = SOURCE_SERVER,
               location: str | None = None, method: str | None = None,
               path: str | None = None, username: str | None = None,
               user_agent: str | None = None,
               when: datetime | None = None) -> bool:
        """Queue one entry. Returns False if it was dropped (queue full)."""
        message = _clip(message, _MAX_MESSAGE) or ""
        traceback_text = _clip(traceback_text, _MAX_TRACEBACK)
        logger_name = _clip(logger_name, _MAX_LOGGER) or "?"
        location = _clip(location, _MAX_LOCATION)
        payload = {
            "level": level,
            "levelno": levelno,
            "logger": logger_name,
            "message": message,
            "traceback": traceback_text,
            "source": source,
            "location": location,
            "method": method,
            "path": path,
            "username": username,
            "user_agent": user_agent,
            "when": when or datetime.now(),
            "fingerprint": _fingerprint(source, logger_name, levelno, message,
                                        location, traceback_text),
        }
        with self._lock:
            self._pending += 1
        try:
            self._queue.put_nowait(payload)
        except queue.Full:
            with self._lock:
                self._pending -= 1
            self._dropped += 1
            return False
        return True

    # --- writer thread --------------------------------------------------
    def _run(self) -> None:
        self._db_ready.wait()
        if self._stopping.is_set():
            return
        self._prune_quietly()     # apply retention once per boot
        while not self._stopping.is_set():
            try:
                first = self._queue.get(timeout=0.25)
            except queue.Empty:
                continue
            batch = [first]
            while len(batch) < _BATCH_MAX:
                try:
                    batch.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            try:
                self._write(batch)
            finally:
                # Written, collapsed or lost to a broken database — either way
                # these are no longer in flight, and flush() must not hang.
                with self._lock:
                    self._pending -= len(batch)

    def _write(self, batch: list[dict]) -> None:
        from core.database import SessionLocal   # deferred: import cycle at boot

        try:
            window = timedelta(seconds=max(0, settings.log_dedupe_window_s))
            with SessionLocal() as db:
                # Rows added earlier in this same batch. The session runs with
                # autoflush=False, so a just-added row is invisible to the
                # query below — without this, a storm arriving inside one batch
                # (which is exactly how a storm arrives) inserts a row per
                # occurrence instead of collapsing.
                pending: dict[str, LogEntry] = {}
                for payload in batch:
                    when = payload["when"]
                    fingerprint = payload["fingerprint"]
                    existing = None
                    if window:
                        existing = pending.get(fingerprint)
                        if existing is not None and existing.last_seen < when - window:
                            existing = None
                        if existing is None:
                            existing = (
                                db.query(LogEntry)
                                .filter(LogEntry.fingerprint == fingerprint,
                                        LogEntry.last_seen >= when - window)
                                .order_by(LogEntry.last_seen.desc())
                                .first()
                            )
                    if existing is not None:
                        existing.count += 1
                        # max(): a backwards clock step (#32) must not make the
                        # window shrink and start splitting a live storm.
                        existing.last_seen = max(existing.last_seen, when)
                        pending[fingerprint] = existing
                        self._collapsed += 1
                        continue
                    entry = LogEntry(
                        created_at=when,
                        last_seen=when,
                        count=1,
                        level=payload["level"],
                        levelno=payload["levelno"],
                        source=payload["source"],
                        logger=payload["logger"],
                        location=payload["location"],
                        message=payload["message"],
                        traceback=payload["traceback"],
                        method=payload["method"],
                        path=payload["path"],
                        username=payload["username"],
                        user_agent=payload["user_agent"],
                        fingerprint=fingerprint,
                    )
                    db.add(entry)
                    pending[fingerprint] = entry
                    self._written += 1
                    self._since_prune += 1
                db.commit()
        except Exception as exc:            # noqa: BLE001 — see module docstring
            self._write_failures += 1
            self._last_error = f"{type(exc).__name__}: {exc}"
            if self._write_failures == 1 or self._write_failures % _WRITE_FAIL_LOG_EVERY == 0:
                # Goes to stdout and the rotating file; this logger is excluded
                # from capture, so it cannot feed itself.
                logger.error("Could not persist %d log record(s) (failure #%d): %s",
                             len(batch), self._write_failures, self._last_error)
            return
        if self._since_prune >= _PRUNE_EVERY:
            self._prune_quietly()

    def _prune_quietly(self) -> None:
        from core.database import SessionLocal
        from logs import service

        self._since_prune = 0
        try:
            with SessionLocal() as db:
                removed = service.prune(db)
                db.commit()
            if removed:
                logger.debug("Pruned %d old log entries", removed)
        except Exception as exc:            # noqa: BLE001
            self._last_error = f"prune: {type(exc).__name__}: {exc}"

    # --- introspection --------------------------------------------------
    def stats(self) -> dict:
        handler = self._handler
        return {
            "installed": handler is not None,
            "level": logging.getLevelName(handler.level) if handler else None,
            "db_ready": self._db_ready.is_set(),
            "writer_alive": bool(self._thread and self._thread.is_alive()),
            "queued": self._pending,
            "written": self._written,
            "collapsed": self._collapsed,
            "dropped": self._dropped,
            "write_failures": self._write_failures,
            "last_error": self._last_error,
        }


class DatabaseLogHandler(logging.Handler):
    def __init__(self, capture: LogCapture, level: int) -> None:
        super().__init__(level)
        self._capture = capture

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if getattr(_local, "emitting", False):
                return          # a record produced while storing a record
            if record.name == _SELF or record.name.startswith(_SELF + "."):
                return
            exc = record.exc_info[1] if record.exc_info else None
            if context.already_captured(exc):
                # RequestContextMiddleware already stored this exception with
                # the request that caused it; this is uvicorn's echo of it.
                return
            _local.emitting = True
            self._capture.record(**self._payload(record))
        except Exception:                   # noqa: BLE001
            self.handleError(record)
        finally:
            _local.emitting = False

    def _payload(self, record: logging.LogRecord) -> dict:
        try:
            message = record.getMessage()
        except Exception as exc:            # noqa: BLE001 — bad %-args
            message = f"<unformattable log message {record.msg!r}: {exc}>"

        parts = []
        if record.exc_info:
            parts.append("".join(tb_mod.format_exception(*record.exc_info)))
        elif record.exc_text:
            parts.append(record.exc_text)
        if record.stack_info:
            parts.append(record.stack_info)
        traceback_text = "\n".join(parts) if parts else None

        ctx = context.current_context()
        return {
            "level": record.levelname,
            "levelno": record.levelno,
            "logger_name": record.name,
            "message": message,
            "traceback_text": traceback_text,
            "source": SOURCE_SERVER,
            "location": f"{record.module}.{record.funcName}:{record.lineno}",
            "method": ctx.get("method"),
            "path": ctx.get("path"),
            "username": ctx.get("username"),
            # Not stored for server records: it is the same string on every row
            # of a browsing session and says nothing about the failure.
            "user_agent": None,
            "when": datetime.fromtimestamp(record.created),
        }


capture = LogCapture()


def record_client_error(*, message: str, level: str = "ERROR",
                        page: str | None = None, stack: str | None = None,
                        username: str | None = None,
                        user_agent: str | None = None) -> bool:
    """Store a browser-side error. Shares the queue, dedupe and pruning."""
    levelno = logging.ERROR if level.upper() == "ERROR" else logging.WARNING
    return capture.record(
        level=logging.getLevelName(levelno),
        levelno=levelno,
        logger_name="browser",
        message=message,
        traceback_text=stack,
        source=SOURCE_CLIENT,
        location=page,
        path=page,
        username=username,
        user_agent=user_agent,
    )
