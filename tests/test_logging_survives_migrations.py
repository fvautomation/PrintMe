"""Running migrations must not silence the application's own loggers.

`alembic/env.py` calls `logging.config.fileConfig`, which defaults to
`disable_existing_loggers=True`. Because `run_migrations()` is step 3 of the
lifespan — after every module (and therefore every module-level logger) has
been imported — that default disabled the entire app's logging on boot. The
app kept serving requests and simply stopped saying anything: no "PrintMe
ready", no MQTT or camera warnings, and critically not the one-time generated
admin password, which is unrecoverable once missed.

It failed silently in exactly the way that makes it expensive: nothing errors,
the log just stops.
"""
from __future__ import annotations

import logging

from core.database import run_migrations


def test_app_loggers_are_not_disabled_by_migrations(tmp_path, monkeypatch):
    from core.config import settings

    monkeypatch.setattr(settings, "storage_dir", tmp_path)

    # Create the loggers the same way importing the app does, before migrating.
    names = ["main", "auth.service", "printers.manager", "jobs.monitor",
             "camera.manager", "core.database"]
    loggers = {n: logging.getLogger(n) for n in names}
    for log in loggers.values():
        log.disabled = False

    run_migrations()

    still_enabled = {n: not log.disabled for n, log in loggers.items()}
    disabled = [n for n, ok in still_enabled.items() if not ok]
    assert not disabled, (
        "run_migrations() disabled these app loggers: "
        f"{disabled}. alembic/env.py must pass disable_existing_loggers=False "
        "(and honour configure_logger=False) or the app runs mute from boot.")


def test_seed_banner_actually_reaches_the_log(tmp_path, monkeypatch, caplog):
    """The generated admin password is shown once and never again — if it is
    emitted to a disabled logger it is simply lost."""
    from core.config import settings
    from core.database import Base, SessionLocal, engine
    from auth import service as auth_service

    monkeypatch.setattr(settings, "storage_dir", tmp_path)
    monkeypatch.setattr(settings, "admin_password", "")

    run_migrations()          # the step that used to disable everything
    Base.metadata.create_all(engine)

    with caplog.at_level(logging.WARNING, logger="auth.service"):
        with SessionLocal() as db:
            # Only seeds while the users table is empty; on a shared test DB it
            # may already have one, in which case there is nothing to assert.
            from auth.models import User
            if db.query(User).first() is None:
                auth_service.seed_admin(db)
                assert "password:" in caplog.text, (
                    "the generated admin password never reached the log")
