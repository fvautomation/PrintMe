"""JobMonitor completion detection (#18).

The monitor must conclude a running print reliably even when the transient
gcode_state=FINISH is missed by a poll: 100% progress is treated as completion,
and a drop to IDLE after running (without FINISH/100%) is a stop. Drives
_sweep() against an isolated in-memory DB with a fake printer manager.
"""
from __future__ import annotations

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
