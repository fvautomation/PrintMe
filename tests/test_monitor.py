"""JobMonitor completion detection (#18).

The monitor must conclude a running print reliably even when the transient
gcode_state=FINISH is missed by a poll: 100% progress is treated as completion,
and a drop to IDLE after running (without FINISH/100%) is a stop. Drives
_sweep() against an isolated in-memory DB with a fake printer manager.
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
import jobs.monitor as monitor_mod
from jobs.models import FAILED, PRINTING, SUCCESS, Job
from jobs.monitor import JobMonitor

_START_GRACE_SECONDS = monitor_mod._START_GRACE.total_seconds()


@pytest.fixture
def Session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, future=True)
    Base.metadata.drop_all(engine)


def _printing_job(db, seen_running=True) -> Job:
    j = Job(printer_id=1, file_id=1, part_id=None, plate=1, quantity=1,
            use_ams=True, remote_name="x.gcode.3mf", status=PRINTING,
            seen_running=seen_running)
    db.add(j)
    db.commit()
    db.refresh(j)
    return j


def _run_sweep(monkeypatch, Session, gcode_state, progress_pct, seen_running=True):
    with Session() as db:
        job = _printing_job(db, seen_running=seen_running)
        job_id = job.id

    monkeypatch.setattr(monitor_mod, "SessionLocal", Session)
    fake_status = SimpleNamespace(online=True, gcode_state=gcode_state,
                                  progress_pct=progress_pct, error_code=None,
                                  subtask_name="x.gcode.3mf", remaining_min=0)
    monkeypatch.setattr(monitor_mod, "manager",
                        SimpleNamespace(status=lambda pid: fake_status))

    JobMonitor()._sweep()

    with Session() as db:
        return db.get(Job, job_id)


def test_finish_marks_success(monkeypatch, Session):
    job = _run_sweep(monkeypatch, Session, "FINISH", 100)
    assert job.status == SUCCESS


def test_hundred_percent_while_running_marks_success(monkeypatch, Session):
    # Printer still reports RUNNING at 100% (final cooldown) — must not be stuck.
    job = _run_sweep(monkeypatch, Session, "RUNNING", 100)
    assert job.status == SUCCESS


def test_idle_at_hundred_marks_success(monkeypatch, Session):
    # FINISH was missed; state flipped to IDLE but progress still 100.
    job = _run_sweep(monkeypatch, Session, "IDLE", 100)
    assert job.status == SUCCESS


def test_idle_below_hundred_marks_failed(monkeypatch, Session):
    # Stopped/cancelled on the printer before completing.
    job = _run_sweep(monkeypatch, Session, "IDLE", 42)
    assert job.status == FAILED


def test_running_below_hundred_stays_printing(monkeypatch, Session):
    job = _run_sweep(monkeypatch, Session, "RUNNING", 50)
    assert job.status == PRINTING


def test_failed_state_marks_failed(monkeypatch, Session):
    job = _run_sweep(monkeypatch, Session, "FAILED", 80)
    assert job.status == FAILED


# --- start grace measured with time.monotonic(), not job.started_at (#24) ---
#
# `job.started_at` is a wall-clock DB column. On a host whose clock steps
# backwards, `datetime.now() - job.started_at` is unreliable by roughly the
# same amount as the grace window itself, so the monitor tracks the grace
# from `time.monotonic()` at the sweep that first observed the job instead.
# These tests set `started_at` to a value wildly inconsistent with "now" to
# prove wall-clock is not consulted at all.

def _never_started_job(db, started_at: datetime) -> Job:
    j = Job(printer_id=1, file_id=1, part_id=None, plate=1, quantity=1,
            use_ams=True, remote_name="x.gcode.3mf", status=PRINTING,
            seen_running=False, started_at=started_at)
    db.add(j)
    db.commit()
    db.refresh(j)
    return j


def _patch_monitor_env(monkeypatch, Session, gcode_state, progress_pct, now_holder):
    monkeypatch.setattr(monitor_mod, "SessionLocal", Session)
    fake_status = SimpleNamespace(online=True, gcode_state=gcode_state,
                                  progress_pct=progress_pct, error_code=None,
                                  subtask_name="x.gcode.3mf", remaining_min=0)
    monkeypatch.setattr(monitor_mod, "manager",
                        SimpleNamespace(status=lambda pid: fake_status))
    monkeypatch.setattr(monitor_mod.time, "monotonic", lambda: now_holder[0])


@pytest.mark.parametrize("wrong_started_at", [
    datetime(2099, 1, 1),   # far future
    datetime(1970, 1, 2),   # far past
])
def test_never_started_grace_ignores_wrong_started_at(monkeypatch, Session,
                                                       wrong_started_at):
    # With the old wall-clock comparison, a far-future started_at makes the
    # elapsed time massively negative (never expires) and a far-past one
    # makes it massively positive (fails instantly). Neither should happen
    # now — only observed monotonic elapsed time matters.
    with Session() as db:
        job = _never_started_job(db, wrong_started_at)
        job_id = job.id

    now = [1_000.0]
    _patch_monitor_env(monkeypatch, Session, "IDLE", 0, now)
    mon = JobMonitor()

    mon._sweep()  # first observation of this job — starts the grace window
    with Session() as db:
        assert db.get(Job, job_id).status == PRINTING

    now[0] += _START_GRACE_SECONDS - 1  # still inside the grace
    mon._sweep()
    with Session() as db:
        assert db.get(Job, job_id).status == PRINTING

    now[0] += 2  # now past the grace
    mon._sweep()
    with Session() as db:
        assert db.get(Job, job_id).status == FAILED


def test_start_seen_entry_dropped_once_job_is_seen_running(monkeypatch, Session):
    with Session() as db:
        job = _never_started_job(db, datetime(2099, 1, 1))
        job_id = job.id

    now = [1_000.0]
    _patch_monitor_env(monkeypatch, Session, "IDLE", 0, now)
    mon = JobMonitor()
    mon._sweep()
    assert job_id in mon._start_seen  # grace tracking started

    # Printer starts running -> seen_running flips True and the grace no
    # longer applies, so its tracking entry must be dropped (else the dict
    # would grow without bound over the process lifetime).
    _patch_monitor_env(monkeypatch, Session, "RUNNING", 50, now)
    mon._sweep()
    assert job_id not in mon._start_seen


def test_start_seen_entry_dropped_when_job_leaves_printing(monkeypatch, Session):
    with Session() as db:
        job = _never_started_job(db, datetime(2099, 1, 1))
        job_id = job.id

    now = [1_000.0]
    _patch_monitor_env(monkeypatch, Session, "IDLE", 0, now)
    mon = JobMonitor()
    mon._sweep()
    assert job_id in mon._start_seen

    now[0] += _START_GRACE_SECONDS + 1
    mon._sweep()
    with Session() as db:
        assert db.get(Job, job_id).status == FAILED
    assert job_id not in mon._start_seen

    # A later sweep (job no longer PRINTING) prunes any stale leftovers too.
    mon._sweep()
    assert job_id not in mon._start_seen
