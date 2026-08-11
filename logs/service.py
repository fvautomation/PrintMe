"""Queries, retention, and the diagnostics the /logs page opens with."""
from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import func, inspect
from sqlalchemy.orm import Session

from core.config import settings
from core.database import Base, engine
from core.version import version_info
from logs.capture import capture
from logs.models import SOURCE_CLIENT, SOURCE_SERVER, LogEntry

logger = logging.getLogger(__name__)

LEVELS: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}
SOURCES = (SOURCE_SERVER, SOURCE_CLIENT)

_DELETE_CHUNK = 500        # keep the IN (...) list SQLite-sized


class LogQueryError(ValueError):
    """A filter the caller asked for makes no sense (bad level or source)."""


def level_no(name: str | None) -> int | None:
    if name is None or name == "":
        return None
    try:
        return LEVELS[name.strip().upper()]
    except KeyError:
        raise LogQueryError(
            f"Unknown level {name!r}; expected one of {', '.join(LEVELS)}")


# --- reads ---------------------------------------------------------------
def list_entries(db: Session, *, min_level: str | None = None,
                 source: str | None = None, search: str | None = None,
                 since: datetime | None = None, limit: int = 200,
                 offset: int = 0) -> list[LogEntry]:
    q = db.query(LogEntry)
    minimum = level_no(min_level)
    if minimum is not None:
        q = q.filter(LogEntry.levelno >= minimum)
    if source:
        if source not in SOURCES:
            raise LogQueryError(f"Unknown source {source!r}")
        q = q.filter(LogEntry.source == source)
    if since is not None:
        q = q.filter(LogEntry.last_seen >= since)
    if search:
        like = f"%{search.strip()}%"
        q = q.filter(LogEntry.message.ilike(like)
                     | LogEntry.logger.ilike(like)
                     | LogEntry.path.ilike(like)
                     | LogEntry.traceback.ilike(like))
    # Newest activity first — a row that is still recurring belongs at the top
    # even if it was first seen days ago.
    return (q.order_by(LogEntry.last_seen.desc(), LogEntry.id.desc())
             .limit(max(1, min(limit, 1000))).offset(max(0, offset)).all())


def level_counts(db: Session, *, since: datetime | None = None) -> dict[str, int]:
    """Occurrences (not rows) per level, so a collapsed storm still counts."""
    q = db.query(LogEntry.level, func.sum(LogEntry.count))
    if since is not None:
        q = q.filter(LogEntry.last_seen >= since)
    return {level: int(total or 0) for level, total in q.group_by(LogEntry.level)}


def total_rows(db: Session) -> int:
    return int(db.query(func.count(LogEntry.id)).scalar() or 0)


def newest(db: Session) -> datetime | None:
    return db.query(func.max(LogEntry.last_seen)).scalar()


# --- writes -------------------------------------------------------------
def clear(db: Session, *, min_level: str | None = None) -> int:
    """Delete stored entries. The rotating file is untouched on purpose — the
    page's Clear button is for taking a clean baseline before reproducing a
    bug, not for destroying the only remaining copy of the evidence."""
    q = db.query(LogEntry)
    minimum = level_no(min_level)
    if minimum is not None:
        q = q.filter(LogEntry.levelno >= minimum)
    return int(q.delete(synchronize_session=False))


def prune(db: Session) -> int:
    """Enforce LOG_RETENTION_DAYS and LOG_MAX_ROWS. Called by the writer thread.

    Both bounds exist because the table lives in the same SQLite file as the
    fleet's real data: an unbounded error log is a way to run the volume out of
    space, and a runaway loop can produce a lot of rows in an afternoon.
    """
    removed = 0
    if settings.log_retention_days > 0:
        cutoff = datetime.now() - timedelta(days=settings.log_retention_days)
        removed += int(db.query(LogEntry).filter(LogEntry.last_seen < cutoff)
                       .delete(synchronize_session=False))

    def _evict(excess: int, only_client: bool) -> int:
        """Drop `excess` oldest rows, optionally only browser-sourced ones."""
        gone = 0
        while excess > 0:
            q = db.query(LogEntry.id)
            if only_client:
                q = q.filter(LogEntry.source == SOURCE_CLIENT)
            ids = [row[0] for row in
                   q.order_by(LogEntry.last_seen.asc(), LogEntry.id.asc())
                   .limit(min(excess, _DELETE_CHUNK)).all()]
            if not ids:
                break
            gone += int(db.query(LogEntry).filter(LogEntry.id.in_(ids))
                        .delete(synchronize_session=False))
            excess -= len(ids)
        return gone

    # Browser reports get their own ceiling, enforced first (#F18). Any
    # signed-in user can post them and every distinct message is a new row, so
    # without this a flood of client noise evicts the server-side errors this
    # table exists to surface — oldest-first eviction can't tell the difference.
    client_cap = settings.log_max_client_rows
    if client_cap > 0:
        client_rows = int(db.query(func.count(LogEntry.id))
                          .filter(LogEntry.source == SOURCE_CLIENT).scalar() or 0)
        removed += _evict(client_rows - client_cap, only_client=True)

    cap = settings.log_max_rows
    if cap > 0:
        removed += _evict(total_rows(db) - cap, only_client=False)
    return removed


# --- export -------------------------------------------------------------
def entries_as_text(entries: list[LogEntry]) -> str:
    """Flat text dump — what you paste into a bug report or an email."""
    out: list[str] = []
    for e in entries:
        head = (f"{e.last_seen:%Y-%m-%d %H:%M:%S} {e.level:<8} [{e.logger}]"
                f"{'' if e.count == 1 else f' (x{e.count})'} {e.message}")
        out.append(head)
        client = e.source == SOURCE_CLIENT
        where = " ".join(p for p in (
            f"source={e.source}",
            # A client row's location *is* its page, so it is not repeated.
            f"at={e.location}" if e.location and not client else "",
            f"page={e.path}" if client and e.path else "",
            f"request={e.method} {e.path}" if e.method and e.path else "",
            f"user={e.username}" if e.username else "",
            f"agent={e.user_agent}" if e.user_agent else "",
            f"first_seen={e.created_at:%Y-%m-%d %H:%M:%S}" if e.count > 1 else "",
        ) if p)
        out.append(f"    {where}")
        if e.traceback:
            out.extend(f"    {line}" for line in e.traceback.splitlines())
        out.append("")
    return "\n".join(out)


def tail_log_file(lines: int = 200) -> dict:
    """Last N lines of the rotating file.

    This is the fallback that works when the DB layer is the broken thing —
    including a boot that died in the migrations, before log_entries was
    guaranteed to exist. It is also the only place INFO-level context (what the
    app was doing just *before* the error) survives.
    """
    path = settings.log_file
    info: dict = {"path": str(path), "exists": path.exists(), "lines": lines,
                  "text": "", "size_bytes": 0, "error": None}
    if not path.exists():
        info["error"] = ("No log file yet. It is created on the first boot "
                         "after this feature shipped; check STORAGE_DIR is "
                         "writable if the app has restarted since.")
        return info
    try:
        info["size_bytes"] = path.stat().st_size
        # Read from the end: this file is capped at LOG_FILE_MAX_MB but there
        # is no reason to pull all of it through memory for 200 lines.
        want = min(max(lines, 1), 5000)
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            block = min(size, max(64 * 1024, want * 200))
            fh.seek(size - block)
            raw = fh.read(block)
        text = raw.decode("utf-8", "replace")
        if block < size:
            text = text.split("\n", 1)[-1]      # drop the partial first line
        info["text"] = "\n".join(text.splitlines()[-want:])
    except OSError as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info


# --- diagnostics --------------------------------------------------------
def _writable(path: Path) -> bool:
    """Actually try it. os.access() lies inside containers and on Windows."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path, prefix=".printme-wtest",
                                        delete=True):
            pass
        return True
    except OSError:
        return False


def _alembic_state() -> dict:
    """Is the schema in the DB the schema this code was written against?

    The failure this exists to name: an image deploys fine, boots fine, and
    every feature added by an un-applied migration answers 500 on a column
    that is not there. Nothing on any other page says so.
    """
    state: dict = {"current": None, "head": None, "up_to_date": None,
                   "error": None}
    # Reading the revision makes alembic announce its SQLite dialect at INFO.
    # The page polls this every few seconds, and that chatter would push the
    # real boot messages out of the rotating file for no information gain.
    alembic_log = logging.getLogger("alembic.runtime.migration")
    restore = alembic_log.level
    alembic_log.setLevel(logging.WARNING)
    try:
        from alembic.config import Config
        from alembic.runtime.migration import MigrationContext
        from alembic.script import ScriptDirectory

        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", settings.db_url)
        heads = set(ScriptDirectory.from_config(cfg).get_heads())
        with engine.connect() as conn:
            current = set(MigrationContext.configure(conn).get_current_heads())
        state["current"] = ", ".join(sorted(current)) or "(none)"
        state["head"] = ", ".join(sorted(heads)) or "(none)"
        state["up_to_date"] = current == heads
    except Exception as exc:              # noqa: BLE001 — diagnostics never raise
        state["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        alembic_log.setLevel(restore)
    return state


def _schema_drift() -> dict:
    """Tables/columns the models expect and the database does not have.

    Says the same thing as the revision comparison from the other direction,
    and in the terms the 500 is actually thrown in ("jobs.material").
    """
    drift: dict = {"missing_tables": [], "missing_columns": [], "error": None}
    try:
        # Importing every model module is what populates Base.metadata; done
        # lazily so this module stays importable on its own.
        import auth.models            # noqa: F401
        import files.models           # noqa: F401
        import jobs.models            # noqa: F401
        import logs.models            # noqa: F401
        import printers.models        # noqa: F401
        import queue_requests.models  # noqa: F401

        insp = inspect(engine)
        present = set(insp.get_table_names())
        for name, table in Base.metadata.tables.items():
            if name not in present:
                drift["missing_tables"].append(name)
                continue
            have = {c["name"] for c in insp.get_columns(name)}
            drift["missing_columns"].extend(
                f"{name}.{col.name}" for col in table.columns
                if col.name not in have)
        drift["missing_tables"].sort()
        drift["missing_columns"].sort()
    except Exception as exc:              # noqa: BLE001
        drift["error"] = f"{type(exc).__name__}: {exc}"
    return drift


def diagnostics(db: Session) -> dict:
    """Everything you would run on the host if you could get onto the host."""
    day_ago = datetime.now() - timedelta(days=1)
    storage = settings.storage_dir
    try:
        usage = shutil.disk_usage(storage if storage.exists() else Path("."))
        free_bytes = usage.free
    except OSError:
        free_bytes = None

    try:
        db_size = settings.db_path.stat().st_size
    except OSError:
        db_size = None

    latest = newest(db)
    file_info = {"path": str(settings.log_file),
                 "exists": settings.log_file.exists(),
                 "size_bytes": (settings.log_file.stat().st_size
                                if settings.log_file.exists() else 0)}

    return {
        "app": {**version_info(), "debug": settings.debug,
                "now": datetime.now().isoformat(timespec="seconds")},
        "schema": {**_alembic_state(), **_schema_drift()},
        "storage": {
            "storage_dir": str(storage),
            "storage_writable": _writable(storage),
            "uploads_dir": str(settings.uploads_dir),
            "uploads_writable": _writable(settings.uploads_dir),
            # Separate tree, separate failure: a read-only request_uploads/ only
            # breaks the request inbox, and would otherwise look like "uploads
            # are fine" while every attachment upload 500s.
            "request_uploads_dir": str(settings.request_uploads_dir),
            "request_uploads_writable": _writable(settings.request_uploads_dir),
            "db_path": str(settings.db_path),
            "db_size_bytes": db_size,
            "free_bytes": free_bytes,
        },
        "capture": capture.stats(),
        "log_file": file_info,
        "counts": {
            "rows": total_rows(db),
            "all_time": level_counts(db),
            "last_24h": level_counts(db, since=day_ago),
            "newest": latest.isoformat(timespec="seconds") if latest else None,
        },
    }


# --- client-report rate limiting ----------------------------------------
class _RateLimiter:
    """Process-wide cap on browser-submitted reports.

    A page stuck in a render loop can post thousands of identical errors a
    minute. Dedupe collapses them in the table, but the requests themselves
    still cost something, and the endpoint is reachable by the lowest role in
    the app — so the ceiling is enforced before any work is done.
    """

    def __init__(self) -> None:
        self._hits: deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self, per_minute: int) -> bool:
        if per_minute <= 0:
            return False
        # Monotonic, not wall clock: this host's clock steps backwards (#32),
        # and a backwards step on a wall-clock window disables the limiter.
        now = time.monotonic()
        with self._lock:
            while self._hits and now - self._hits[0] > 60:
                self._hits.popleft()
            if len(self._hits) >= per_minute:
                return False
            self._hits.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


client_limiter = _RateLimiter()
