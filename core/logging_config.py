"""Centralized logging setup, called first in the startup sequence.

Three destinations, in increasing order of durability (see logs/__init__.py for
why the app needs more than stdout):

  stdout            whoever has the host — unchanged behaviour.
  rotating file     <storage_dir>/logs/printme.log, everything at the root
                    level, so INFO context around a failure survives a restart.
  log_entries table WARNING and up, structured and queryable, rendered by /logs.

Attaching the DB handler here — before migrations run — is deliberate: records
queue until logs.capture is told the schema exists, so a warning emitted during
boot is not the one class of record the page can never show.
"""
from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from core.config import settings

_FORMAT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"


def _capture_level() -> int:
    """LOG_CAPTURE_LEVEL, falling back to WARNING rather than exploding on a
    typo — a bad value here must not stop the app from booting."""
    level = logging.getLevelName((settings.log_capture_level or "").upper())
    return level if isinstance(level, int) else logging.WARNING


def configure_logging() -> None:
    level = logging.DEBUG if settings.debug else logging.INFO
    # The root level is a floor every handler sits behind: a record filtered out
    # here never reaches one, so lowering only the capture handler could not get
    # it back. That is why LOG_CAPTURE_LEVEL=DEBUG — documented as the setting
    # "for a specific hunt" — captured nothing below WARNING while the
    # diagnostics panel cheerfully reported "DEBUG and up" (#F26). Take the
    # lower of the two so asking for DEBUG on the /logs page actually gets it.
    level = min(level, _capture_level())
    root = logging.getLogger()
    root.setLevel(level)

    # Avoid duplicate handlers on reload. File handlers are closed as they go,
    # or a --reload cycle leaks a descriptor on the same rotating file (and on
    # Windows the leaked one blocks the rotation rename).
    for h in list(root.handlers):
        root.removeHandler(h)
        if isinstance(h, logging.FileHandler):
            try:
                h.close()
            except OSError:
                pass

    formatter = logging.Formatter(_FORMAT, datefmt=_DATEFMT)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    root.addHandler(handler)

    # Rotating file. A failure to open it must not take the app down — it is a
    # diagnostic aid, and a read-only STORAGE_DIR is itself something you want
    # to find out about from a running app rather than a boot loop.
    try:
        settings.log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            settings.log_file,
            maxBytes=max(1, settings.log_file_max_mb) * 1024 * 1024,
            backupCount=max(0, settings.log_file_backups),
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "Could not open the log file %s (%s) — logs will only go to stdout "
            "and the database, so they will not survive a container rebuild.",
            settings.log_file, exc)

    # Database capture, for the /logs page. Imported here rather than at module
    # scope: core.logging_config is imported by main before the app's own
    # packages, and the handler pulls in the ORM models.
    from logs.capture import capture
    capture.install(_capture_level())

    # Quiet noisy third parties a touch.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    # Recent alembic announces every autogenerate plugin it registers — a dozen
    # INFO lines on every boot, which is a dozen lines of real startup context
    # pushed out of the window /logs shows. The migration messages themselves
    # (alembic.runtime.migration) are untouched.
    logging.getLogger("alembic.runtime.plugins").setLevel(logging.WARNING)
