"""Camera, log retention, logging level, admin guard and password reset.

(#F17/#F18/#F26/#F27/#F28) — the tail of the workflow audit. Each of these was
a capability the app described but did not have, or a guard that fired on the
wrong condition.
"""
from __future__ import annotations

import logging

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models            # noqa: F401
import printers.models        # noqa: F401
import files.models           # noqa: F401
import jobs.models            # noqa: F401
import logs.models            # noqa: F401
import queue_requests.models  # noqa: F401
from auth import service as auth_service
from auth.models import ADMIN, OPERATOR
from core.config import settings
from logs.models import SOURCE_CLIENT, SOURCE_SERVER, LogEntry
from logs import service as logs_service
from users import service as users_service
from users.service import UserAdminError


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


# --- browser noise must not evict server errors (#F18) ----------------------

def _entry(db, i, source, when):
    from datetime import datetime, timedelta

    db.add(LogEntry(fingerprint=f"{source}-{i}", source=source,
                    logger="x", level="ERROR", levelno=40,
                    message=f"{source} {i}", count=1,
                    created_at=when, last_seen=when))


def test_client_reports_are_capped_before_they_can_evict_server_errors(
        db, monkeypatch):
    """Any signed-in user can POST client errors and every distinct message is
    its own row, so oldest-first eviction let a flood delete every server-side
    error older than it — emptying the one copy operators can reach."""
    from datetime import datetime, timedelta

    base = datetime(2026, 1, 1, 12, 0)
    # 10 server errors, oldest in the table.
    for i in range(10):
        _entry(db, i, SOURCE_SERVER, base + timedelta(seconds=i))
    # 100 newer client reports, as a flood would arrive.
    for i in range(100):
        _entry(db, i, SOURCE_CLIENT, base + timedelta(minutes=1, seconds=i))
    db.commit()

    monkeypatch.setattr(settings, "log_max_client_rows", 20)
    monkeypatch.setattr(settings, "log_max_rows", 50)
    monkeypatch.setattr(settings, "log_retention_days", 0)
    logs_service.prune(db)
    db.commit()

    kept = db.query(LogEntry).all()
    servers = [e for e in kept if e.source == SOURCE_SERVER]
    clients = [e for e in kept if e.source == SOURCE_CLIENT]
    assert len(servers) == 10, "server errors were evicted by browser noise"
    assert len(clients) == 20, "client sub-cap not enforced"


def test_the_overall_cap_still_applies(db, monkeypatch):
    from datetime import datetime, timedelta

    base = datetime(2026, 1, 1, 12, 0)
    for i in range(80):
        _entry(db, i, SOURCE_SERVER, base + timedelta(seconds=i))
    db.commit()
    monkeypatch.setattr(settings, "log_max_client_rows", 20)
    monkeypatch.setattr(settings, "log_max_rows", 50)
    monkeypatch.setattr(settings, "log_retention_days", 0)
    logs_service.prune(db)
    db.commit()
    assert db.query(LogEntry).count() == 50


# --- LOG_CAPTURE_LEVEL=DEBUG has to actually capture DEBUG (#F26) ------------

def test_asking_for_debug_capture_lowers_the_root_level(monkeypatch):
    """The root level is a floor every handler sits behind, so lowering only
    the capture handler could never recover a filtered record — DEBUG captured
    nothing below WARNING while diagnostics reported "DEBUG and up"."""
    from core import logging_config

    monkeypatch.setattr(settings, "log_capture_level", "DEBUG")
    monkeypatch.setattr(settings, "debug", False)
    monkeypatch.setattr(logging_config, "_capture_level", lambda: logging.DEBUG)
    try:
        logging_config.configure_logging()
        assert logging.getLogger().level == logging.DEBUG
    finally:
        logging.getLogger().setLevel(logging.INFO)


def test_a_normal_capture_level_leaves_the_root_at_info(monkeypatch):
    from core import logging_config

    monkeypatch.setattr(settings, "debug", False)
    monkeypatch.setattr(logging_config, "_capture_level", lambda: logging.WARNING)
    try:
        logging_config.configure_logging()
        assert logging.getLogger().level == logging.INFO
    finally:
        logging.getLogger().setLevel(logging.INFO)


# --- the last-admin guard must look at live authority (#F27) ----------------

def test_a_disabled_admin_can_be_demoted(db):
    """B holds no live authority, so demoting B cannot be what leaves the app
    without an admin — A is untouched. This used to 409."""
    a = auth_service.create_user(db, "a", "pw", role=ADMIN)
    b = auth_service.create_user(db, "b", "pw", role=ADMIN)
    users_service.update_user(db, b, is_active=False, actor_id=a.id)

    demoted = users_service.update_user(db, b, role=OPERATOR, actor_id=a.id)
    assert demoted.role == OPERATOR


def test_the_last_active_admin_is_still_protected(db):
    a = auth_service.create_user(db, "a", "pw", role=ADMIN)
    b = auth_service.create_user(db, "b", "pw", role=ADMIN)
    users_service.update_user(db, b, is_active=False, actor_id=a.id)
    # A is now the only active admin; demoting A must still be refused.
    with pytest.raises(UserAdminError, match="last admin"):
        users_service.update_user(db, a, role=OPERATOR, actor_id=b.id)


# --- resetting a local password (#F28) --------------------------------------

def test_an_admin_can_reset_a_local_password(db):
    u = auth_service.create_user(db, "op", "old", role=OPERATOR)
    users_service.set_password(db, u, "new-one")
    assert auth_service.authenticate(db, "op", "new-one") is not None
    assert auth_service.authenticate(db, "op", "old") is None


def test_a_blank_password_is_refused(db):
    u = auth_service.create_user(db, "op", "old", role=OPERATOR)
    with pytest.raises(UserAdminError, match="Give a password"):
        users_service.set_password(db, u, "   ")
    assert auth_service.authenticate(db, "op", "old") is not None


def test_an_entra_account_cannot_be_given_a_local_password(db):
    """Its credentials live in the directory — a hash here would be a second,
    quieter way in."""
    u = auth_service.upsert_oauth_user(db, sub="abc", email="jo@x.com", name="Jo")
    with pytest.raises(UserAdminError, match="Microsoft"):
        users_service.set_password(db, u, "backdoor")
    assert u.password_hash == ""


# --- the reset endpoint is admin-only ---------------------------------------

def test_password_reset_endpoint_is_admin_only(client_as):
    """It can set anyone's credentials, so it sits behind require_admin like
    every other route on this page."""
    op = client_as(OPERATOR)
    target_id = op.user_id
    assert op.post(f"/api/users/{target_id}/password",
                   json={"password": "x"}).status_code == 403
