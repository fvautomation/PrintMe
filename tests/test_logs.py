"""The in-app error log.

The deployment host has no shell available to the people who use PrintMe, so
this is the only path an error has to the person who can act on it. Every test
here pins a property that, if it broke, would break silently — a log that
quietly stores nothing looks exactly like an app with no errors.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

import pytest

from auth.models import ADMIN, OPERATOR, VIEWER
from core.config import settings
from core.database import SessionLocal
from logs import service
from logs.capture import capture
from logs.models import SOURCE_CLIENT, SOURCE_SERVER, LogEntry


@pytest.fixture
def capturing(app_db):
    """Install the handler the way configure_logging() does, without touching
    the rest of the root logger config (pytest's caplog lives there too)."""
    root = logging.getLogger()
    saved, saved_level = root.handlers[:], root.level
    root.setLevel(logging.DEBUG)
    handler = capture.install(logging.WARNING)
    capture.db_ready()
    yield handler
    capture.flush(2.0)
    capture.stop()
    root.handlers[:] = saved
    root.setLevel(saved_level)


def stored(**filters) -> list[LogEntry]:
    capture.flush(2.0)
    with SessionLocal() as db:
        q = db.query(LogEntry)
        for key, value in filters.items():
            q = q.filter(getattr(LogEntry, key) == value)
        return q.order_by(LogEntry.id).all()


# --- capture ------------------------------------------------------------
def test_a_warning_is_stored(capturing):
    logging.getLogger("printers.manager").warning("Printer %s unreachable", 3)

    rows = stored(logger="printers.manager")
    assert len(rows) == 1
    assert rows[0].message == "Printer 3 unreachable"
    assert rows[0].level == "WARNING"
    assert rows[0].source == SOURCE_SERVER
    assert rows[0].count == 1


def test_info_is_below_the_capture_level(capturing):
    logging.getLogger("jobs.monitor").info("started watching printer 1")
    assert stored(logger="jobs.monitor") == []


def test_a_storm_collapses_into_one_row_with_a_count(capturing):
    """An MQTT reconnect loop emits the same line hundreds of times a minute.
    Appended blindly it buries every other problem on the page."""
    log = logging.getLogger("printers.manager")
    for _ in range(25):
        log.error("MQTT socket closed, reconnecting")

    rows = stored(logger="printers.manager")
    assert len(rows) == 1
    assert rows[0].count == 25


def test_different_messages_stay_separate_rows(capturing):
    """The other half of collapsing: two printers failing is two problems, and
    fingerprinting on the "%s" template would have shown one."""
    log = logging.getLogger("printers.manager")
    log.error("Printer %s unreachable", 3)
    log.error("Printer %s unreachable", 4)

    rows = stored(logger="printers.manager")
    assert {r.message for r in rows} == {"Printer 3 unreachable",
                                        "Printer 4 unreachable"}


def test_an_exception_keeps_its_traceback(capturing):
    log = logging.getLogger("files.service")
    try:
        raise ValueError("bad 3mf")
    except ValueError:
        log.exception("Could not parse the upload")

    rows = stored(logger="files.service")
    assert len(rows) == 1
    assert "ValueError: bad 3mf" in rows[0].traceback
    assert "test_logs.py" in rows[0].traceback


def test_an_unformattable_message_is_stored_rather_than_dropped(capturing):
    """A "%s" with a missing argument raises when the record is formatted. The
    record still has to land somewhere — a broken log *call* must not swallow
    the failure it was reporting.

    Handed straight to the handler rather than logged: pytest's own capture
    handler re-raises formatting errors, so a plain .warning() here would fail
    in the test rig before reaching the code under test.
    """
    capturing.emit(logging.LogRecord(
        "stats.service", logging.WARNING, __file__, 1,
        "missing arg %s %s", ("only-one",), None))

    rows = stored(logger="stats.service")
    assert len(rows) == 1
    assert "unformattable" in rows[0].message


def test_a_failing_write_never_reaches_the_caller(capturing, monkeypatch):
    """Capture runs inside every failure path in the app. If it can raise, one
    bug becomes two and the second one is invisible."""
    import core.database

    def broken_session(*_a, **_kw):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(core.database, "SessionLocal", broken_session)
    before = capture.stats()["write_failures"]

    logging.getLogger("printers.manager").error("something went wrong")
    capture.flush(2.0)

    assert capture.stats()["write_failures"] > before
    # And the app keeps logging afterwards, once the DB is back.
    monkeypatch.undo()
    logging.getLogger("printers.manager").error("and again")
    assert [r.message for r in stored(logger="printers.manager")] == ["and again"]


# --- request context ----------------------------------------------------
def test_a_crashing_endpoint_records_the_request_and_the_user(capturing,
                                                              client_as,
                                                              monkeypatch):
    """"It 500s sometimes" is unactionable. The row has to say which request,
    which user, and where in the code."""
    from users import service as users_service

    def boom(_db):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(users_service, "list_users", boom)
    c = client_as(ADMIN, username="crash-admin")
    with pytest.raises(RuntimeError):
        c.get("/api/users")

    rows = [r for r in stored() if r.path == "/api/users"]
    assert len(rows) == 1, "expected exactly one row for one crash"
    assert rows[0].level == "ERROR"
    assert rows[0].method == "GET"
    assert rows[0].username == "crash-admin"
    assert "RuntimeError: kaboom" in rows[0].traceback


def test_the_uvicorn_echo_of_a_captured_crash_is_not_stored_twice(capturing):
    """Starlette re-raises after our middleware has logged, so uvicorn logs the
    same exception again. One crash must be one row — the one with the request
    context, not a bare duplicate."""
    from logs import context

    exc = RuntimeError("kaboom")
    try:
        raise exc
    except RuntimeError:
        logging.getLogger("logs.context").exception("Unhandled error serving GET /x")
        context.mark_captured(exc)
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")

    rows = stored()
    assert len(rows) == 1
    assert rows[0].logger == "logs.context"


def test_request_context_middleware_is_the_innermost_layer():
    """It reads request.state.username, which AuthMiddleware sets — so it has to
    run inside AuthMiddleware. Starlette prepends on add_middleware, so the
    first-added (innermost) middleware is last in user_middleware."""
    from logs.context import RequestContextMiddleware
    from main import app

    assert app.user_middleware[-1].cls is RequestContextMiddleware


# --- browser-reported errors -------------------------------------------
def test_a_browser_error_is_stored_against_its_page_and_user(capturing, client_as):
    c = client_as(VIEWER, username="floor-viewer")
    resp = c.post("/api/logs/client", json={
        "message": "TypeError: renderQueue is not a function",
        "level": "ERROR",
        "page": "/jobs",
        "stack": "at renderQueue (/jobs:120:5)",
    })
    assert resp.status_code == 202 and resp.json()["accepted"] is True

    rows = stored(source=SOURCE_CLIENT)
    assert len(rows) == 1
    assert rows[0].message.startswith("TypeError:")
    assert rows[0].path == "/jobs"
    assert rows[0].username == "floor-viewer"
    assert rows[0].traceback == "at renderQueue (/jobs:120:5)"


def test_a_browser_cannot_file_a_critical(capturing, client_as):
    resp = client_as(VIEWER).post("/api/logs/client",
                                 json={"message": "x", "level": "CRITICAL"})
    assert resp.status_code == 422


def test_browser_reports_are_rate_limited(capturing, client_as, monkeypatch):
    """A page stuck in a render loop can post thousands a minute, and the
    endpoint is reachable by the least-privileged role in the app."""
    monkeypatch.setattr(settings, "log_client_rate_per_min", 1)
    service.client_limiter.reset()
    c = client_as(VIEWER)

    first = c.post("/api/logs/client", json={"message": "one"}).json()
    second = c.post("/api/logs/client", json={"message": "two"}).json()

    assert first["accepted"] is True
    # Not an error status: the caller is an error handler in a page that has
    # already gone wrong. Handing it a failure is how you get a loop.
    assert second == {"accepted": False, "reason": "rate-limited"}
    service.client_limiter.reset()


def test_browser_reports_can_be_switched_off(capturing, client_as, monkeypatch):
    monkeypatch.setattr(settings, "log_client_reports", False)
    resp = client_as(VIEWER).post("/api/logs/client", json={"message": "x"})
    assert resp.json() == {"accepted": False, "reason": "disabled"}
    assert stored(source=SOURCE_CLIENT) == []


# --- retention ----------------------------------------------------------
def _make(db, *, when, level="ERROR", message="x"):
    db.add(LogEntry(created_at=when, last_seen=when, count=1, level=level,
                    levelno=logging.getLevelName(level), source=SOURCE_SERVER,
                    logger="t", message=message, fingerprint=message))


def test_prune_enforces_the_row_cap_oldest_first(app_db, monkeypatch):
    monkeypatch.setattr(settings, "log_max_rows", 5)
    monkeypatch.setattr(settings, "log_retention_days", 0)
    now = datetime.now()
    with SessionLocal() as db:
        for i in range(12):
            _make(db, when=now - timedelta(minutes=i), message=f"m{i}")
        db.commit()

        assert service.prune(db) == 7
        db.commit()
        kept = {e.message for e in db.query(LogEntry).all()}

    assert kept == {"m0", "m1", "m2", "m3", "m4"}, "the newest rows must survive"


def test_prune_drops_entries_past_the_retention_window(app_db, monkeypatch):
    monkeypatch.setattr(settings, "log_retention_days", 14)
    monkeypatch.setattr(settings, "log_max_rows", 0)
    now = datetime.now()
    with SessionLocal() as db:
        _make(db, when=now - timedelta(days=20), message="ancient")
        _make(db, when=now - timedelta(days=2), message="recent")
        db.commit()

        assert service.prune(db) == 1
        db.commit()
        assert [e.message for e in db.query(LogEntry).all()] == ["recent"]


# --- API + page ---------------------------------------------------------
def test_the_api_filters_by_level_and_source(capturing, client_as):
    logging.getLogger("printers.manager").warning("a warning")
    logging.getLogger("printers.manager").error("an error")
    capture.flush(2.0)
    c = client_as(ADMIN)

    warnings_and_up = c.get("/api/logs?min_level=WARNING").json()
    errors_only = c.get("/api/logs?min_level=ERROR").json()
    client_only = c.get("/api/logs?source=client&min_level=WARNING").json()

    assert {e["message"] for e in warnings_and_up["entries"]} == {"a warning", "an error"}
    assert [e["message"] for e in errors_only["entries"]] == ["an error"]
    assert client_only["entries"] == []


def test_an_unknown_level_is_a_400_not_a_500(capturing, client_as):
    assert client_as(ADMIN).get("/api/logs?min_level=LOUD").status_code == 400


def test_the_export_is_a_plain_text_attachment(capturing, client_as):
    logging.getLogger("files.service").error("upload failed")
    capture.flush(2.0)

    resp = client_as(ADMIN).get("/api/logs/export.txt")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert "attachment" in resp.headers["content-disposition"]
    assert "upload failed" in resp.text


def test_clearing_stored_entries_leaves_the_file_alone(capturing, client_as,
                                                       tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_dir", tmp_path)
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    settings.log_file.write_text("2026-08-06 10:00:00 ERROR [x] on disk\n",
                                encoding="utf-8")
    logging.getLogger("files.service").error("in the database")
    capture.flush(2.0)
    c = client_as(ADMIN)

    assert c.delete("/api/logs").json()["deleted"] >= 1
    assert c.get("/api/logs?min_level=WARNING").json()["entries"] == []
    # The rotating file is the copy that survives a wiped table — and the only
    # one that exists if the DB is what broke.
    assert "on disk" in c.get("/api/logs/file").json()["text"]


def test_diagnostics_reports_the_schema_and_storage_state(capturing, client_as):
    d = client_as(ADMIN).get("/api/logs/diagnostics").json()

    assert d["app"]["version"]
    # The failure this panel exists to name: a deploy whose migrations never
    # ran, where features added by the missing revision 500 on absent columns.
    assert "up_to_date" in d["schema"]
    assert d["schema"]["missing_tables"] == []
    assert d["storage"]["storage_writable"] is True
    assert d["storage"]["uploads_writable"] is True
    # Reported separately from uploads/: a read-only request_uploads/ breaks
    # only the request inbox, and must not hide behind a green Uploads row.
    assert d["storage"]["request_uploads_writable"] is True
    assert d["capture"]["installed"] is True


def test_the_log_file_is_written_and_readable_through_the_api(app_db, tmp_path,
                                                             monkeypatch):
    """The third copy: independent of the database on purpose, because a boot
    that dies in the migrations never gets to write a row."""
    from core.logging_config import configure_logging

    monkeypatch.setattr(settings, "storage_dir", tmp_path)
    root = logging.getLogger()
    saved, saved_level = root.handlers[:], root.level
    try:
        configure_logging()
        logging.getLogger("main").info("PrintMe ready on 0.0.0.0:8887")
        logging.getLogger("main").error("and then it fell over")
        for h in root.handlers:
            h.flush()

        tail = service.tail_log_file(50)
        assert tail["exists"] is True
        # INFO too: the context *before* the error is most of the diagnosis.
        assert "PrintMe ready" in tail["text"]
        assert "and then it fell over" in tail["text"]
    finally:
        capture.flush(1.0)
        capture.stop()
        root.handlers[:] = saved
        root.setLevel(saved_level)


def test_tail_says_so_when_there_is_no_file_yet(app_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_dir", tmp_path / "nothing-here")
    tail = service.tail_log_file(10)
    assert tail["exists"] is False and tail["text"] == ""
    assert "writable" in tail["error"]


def test_the_page_loads_for_an_admin_only(client_as):
    assert client_as(ADMIN).get("/logs").status_code == 200
    assert client_as(OPERATOR).get("/logs", follow_redirects=False
                                   ).status_code in (403, 302)


def test_only_an_admin_sees_logs_in_the_nav(client_as):
    assert 'href="/logs"' in client_as(ADMIN).get("/").text
    assert 'href="/logs"' not in client_as(OPERATOR).get("/").text
