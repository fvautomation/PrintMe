"""Logging prints started outside PrintMe (#22).

A print launched from Bambu Studio, Bambu Handy or the printer's touchscreen
never passes through start_job, so nothing used to record it. The JobMonitor now
adopts those prints from telemetry as `source='external'` jobs. The risk that
makes these tests worth having is *duplicate* adoption: a job is concluded at
100% while gcode_state is still RUNNING (the cooldown window), so a naive sweep
would immediately re-adopt the very print it just closed out.
"""
from __future__ import annotations

from datetime import datetime, timedelta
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
from files.models import Part, PrintFile
from jobs import service
from jobs.models import (
    PRINTING,
    SOURCE_EXTERNAL,
    SOURCE_QUEUE,
    SUCCESS,
    Job,
    effective_filament_g,
)
from jobs.monitor import JobMonitor
from printers.models import Printer
from stats import service as stats_service


@pytest.fixture
def Session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, future=True)
    Base.metadata.drop_all(engine)


@pytest.fixture
def printer(Session):
    with Session() as db:
        p = Printer(name="P1", model="H2D", ip_address="10.0.0.9",
                    access_code="x", enabled=True)
        db.add(p)
        db.commit()
        db.refresh(p)
        return p.id


def _status(gcode_state="RUNNING", progress_pct=5, subtask_name="handmade",
            remaining_min=60, online=True):
    return SimpleNamespace(online=online, gcode_state=gcode_state,
                           progress_pct=progress_pct, remaining_min=remaining_min,
                           subtask_name=subtask_name, error_code=None)


def _wire(monkeypatch, Session, status):
    """Point the monitor at the test DB and a single fake printer status."""
    monkeypatch.setattr(monitor_mod, "SessionLocal", Session)
    holder = SimpleNamespace(status=status)
    monkeypatch.setattr(monitor_mod, "manager",
                        SimpleNamespace(status=lambda pid: holder.status))
    return holder


def _jobs(Session):
    """Every job row, newest first — the log book as the UI would read it."""
    with Session() as db:
        return service.list_jobs(db)


# --- adoption ---------------------------------------------------------------
def test_running_print_is_adopted_as_external_job(monkeypatch, Session, printer):
    _wire(monkeypatch, Session, _status())
    JobMonitor()._sweep()

    logged = _jobs(Session)
    assert len(logged) == 1
    job = logged[0]
    assert job.source == SOURCE_EXTERNAL
    assert job.status == PRINTING
    assert job.printer_id == printer
    assert job.remote_name == "handmade"
    assert job.seen_running is True          # only adopted while actually running


def test_idle_printer_is_not_adopted(monkeypatch, Session, printer):
    _wire(monkeypatch, Session, _status(gcode_state="IDLE", progress_pct=0))
    JobMonitor()._sweep()
    assert _jobs(Session) == []


def test_offline_printer_is_not_adopted(monkeypatch, Session, printer):
    _wire(monkeypatch, Session, _status(online=False))
    JobMonitor()._sweep()
    assert _jobs(Session) == []


def test_printme_started_job_is_not_double_logged(monkeypatch, Session, printer):
    with Session() as db:
        db.add(Job(printer_id=printer, file_id=None, plate=1, quantity=1,
                   remote_name="ours.gcode.3mf", status=PRINTING,
                   source=SOURCE_QUEUE, seen_running=True,
                   started_at=datetime.now()))
        db.commit()

    _wire(monkeypatch, Session, _status(subtask_name="ours.gcode.3mf"))
    JobMonitor()._sweep()

    assert len(_jobs(Session)) == 1
    assert _jobs(Session)[0].source == SOURCE_QUEUE


def test_adoption_disabled_by_setting(monkeypatch, Session, printer):
    _wire(monkeypatch, Session, _status())
    monkeypatch.setattr(monitor_mod.settings, "track_external_prints", False)
    JobMonitor()._sweep()
    assert _jobs(Session) == []


# --- the cooldown window (the duplicate-adoption trap) ----------------------
def test_completed_print_is_not_readopted_during_cooldown(monkeypatch, Session,
                                                          printer):
    """Job concluded at 100% while still RUNNING must not respawn as external."""
    with Session() as db:
        db.add(Job(printer_id=printer, file_id=None, plate=1, quantity=1,
                   remote_name="ours.gcode.3mf", status=PRINTING,
                   source=SOURCE_QUEUE, seen_running=True,
                   started_at=datetime.now()))
        db.commit()

    holder = _wire(monkeypatch, Session,
                   _status(subtask_name="ours.gcode.3mf", progress_pct=100))
    mon = JobMonitor()
    mon._sweep()                       # completes the job (100% while RUNNING)
    mon._sweep()                       # printer still RUNNING at 100%
    mon._sweep()

    logged = _jobs(Session)
    assert len(logged) == 1, "the finished print was logged again as external"
    assert logged[0].status == SUCCESS

    # Only once the printer settles and a *new* print starts do we log again.
    holder.status = _status(gcode_state="IDLE", progress_pct=0,
                            subtask_name="ours.gcode.3mf")
    mon._sweep()
    holder.status = _status(subtask_name="something-else")
    mon._sweep()
    assert len(_jobs(Session)) == 2


def test_a_different_print_right_after_is_adopted(monkeypatch, Session, printer):
    """No idle gap observed, but the printer reports a different task."""
    with Session() as db:
        db.add(Job(printer_id=printer, file_id=None, plate=1, quantity=1,
                   remote_name="first", status=PRINTING, source=SOURCE_QUEUE,
                   seen_running=True, started_at=datetime.now()))
        db.commit()

    holder = _wire(monkeypatch, Session,
                   _status(subtask_name="first", progress_pct=100))
    mon = JobMonitor()
    mon._sweep()                                   # first job -> SUCCESS
    holder.status = _status(subtask_name="second", progress_pct=3)
    mon._sweep()

    logged = _jobs(Session)
    assert len(logged) == 2
    assert {j.remote_name for j in logged} == {"first", "second"}


def test_adopted_print_completes_like_a_queue_job(monkeypatch, Session, printer):
    holder = _wire(monkeypatch, Session, _status(progress_pct=10))
    mon = JobMonitor()
    mon._sweep()
    holder.status = _status(gcode_state="FINISH", progress_pct=100)
    mon._sweep()

    job = _jobs(Session)[0]
    assert job.status == SUCCESS
    assert job.ended_at is not None


# --- matching an external print to the file library -------------------------
def test_matched_print_inherits_part_and_quantity(monkeypatch, Session, printer):
    with Session() as db:
        part = Part(name="Bracket", number="B-1")
        db.add(part)
        db.commit()
        db.add(PrintFile(part_id=part.id, original_filename="Bracket_v3.gcode.3mf",
                         stored_name="u1", sha256="a" * 64, size_bytes=1,
                         verified=True, total_weight_g=42.0, total_time_s=1800,
                         quantity_per_print=4))
        db.commit()

    # Bambu reports the task name without the extension.
    _wire(monkeypatch, Session, _status(subtask_name="Bracket_v3"))
    JobMonitor()._sweep()

    job = _jobs(Session)[0]
    assert job.source == SOURCE_EXTERNAL
    assert job.part_id is not None
    assert job.quantity == 4
    with Session() as db:
        pf = db.get(PrintFile, job.file_id)
        assert effective_filament_g(job, pf) == 42.0


def test_unmatched_print_credits_no_parts(monkeypatch, Session, printer):
    _wire(monkeypatch, Session, _status(subtask_name="somebody's test cube"))
    JobMonitor()._sweep()

    job = _jobs(Session)[0]
    assert job.file_id is None
    assert job.part_id is None
    assert job.quantity == 0          # unknown object -> not counted as a part


def test_match_ignores_case_and_extension(Session):
    with Session() as db:
        db.add(PrintFile(original_filename="Clip.gcode.3mf", stored_name="u1",
                         sha256="a" * 64, size_bytes=1, verified=True))
        db.add(PrintFile(original_filename="unverified.gcode.3mf", stored_name="u2",
                         sha256="b" * 64, size_bytes=1, verified=False))
        db.commit()

        assert service.match_file_by_name(db, "clip").original_filename == \
            "Clip.gcode.3mf"
        assert service.match_file_by_name(db, "CLIP.3mf") is not None
        assert service.match_file_by_name(db, "unverified") is None
        assert service.match_file_by_name(db, None) is None
        assert service.match_file_by_name(db, "no-such-thing") is None


# --- joining a print part-way through ---------------------------------------
def test_started_at_is_back_dated_from_progress():
    now = datetime(2026, 7, 27, 12, 0, 0)
    # 25% done with 90 min left => 30 min elapsed.
    assert service.estimate_started_at(now, 25, 90) == now - timedelta(minutes=30)


@pytest.mark.parametrize("pct,remaining", [(0, 60), (100, 0), (50, None), (50, 0)])
def test_started_at_falls_back_to_now_without_usable_telemetry(pct, remaining):
    now = datetime(2026, 7, 27, 12, 0, 0)
    assert service.estimate_started_at(now, pct, remaining) == now


def test_adopting_a_print_in_progress_records_the_real_elapsed_time(
        monkeypatch, Session, printer):
    holder = _wire(monkeypatch, Session, _status(progress_pct=50, remaining_min=60))
    mon = JobMonitor()
    mon._sweep()                                    # joined half way through
    holder.status = _status(gcode_state="FINISH", progress_pct=100)
    mon._sweep()

    job = _jobs(Session)[0]
    elapsed = (job.ended_at - job.started_at).total_seconds()
    assert 3500 < elapsed < 3700, "should log ~1h, not the seconds we watched"


# --- hand-entered filament --------------------------------------------------
def test_filament_override_and_clear(Session, printer):
    with Session() as db:
        job = Job(printer_id=printer, plate=1, quantity=0, remote_name="cube",
                  status=SUCCESS, source=SOURCE_EXTERNAL)
        db.add(job)
        db.commit()

        service.update_log(db, job, filament_g=18.5, note="test cube")
        assert job.filament_g == 18.5
        assert job.note == "test cube"
        assert effective_filament_g(job, None) == 18.5

        service.update_log(db, job, clear_filament=True)
        assert job.filament_g is None
        assert effective_filament_g(job, None) == 0.0


def test_filament_override_rejects_nonsense(Session, printer):
    with Session() as db:
        job = Job(printer_id=printer, plate=1, quantity=0, remote_name="cube",
                  status=SUCCESS, source=SOURCE_EXTERNAL)
        db.add(job)
        db.commit()
        with pytest.raises(service.JobError):
            service.update_log(db, job, filament_g=-5)


def test_override_wins_over_the_files_weight(Session, printer):
    pf = SimpleNamespace(total_weight_g=42.0)
    job = Job(printer_id=printer, plate=1, quantity=1, remote_name="x",
              status=SUCCESS, filament_g=10.0)
    assert effective_filament_g(job, pf) == 10.0


# --- API shape --------------------------------------------------------------
def test_enrich_exposes_log_book_fields(Session, printer):
    from jobs.router import _enrich

    with Session() as db:
        ended = datetime.now()
        job = Job(printer_id=printer, plate=1, quantity=0, remote_name="test cube",
                  status=SUCCESS, source=SOURCE_EXTERNAL, filament_g=18.5,
                  started_at=ended - timedelta(minutes=45), ended_at=ended)
        db.add(job)
        db.commit()

        out = _enrich(db, job, None)
        assert out.source == SOURCE_EXTERNAL
        assert out.filament_used_g == 18.5
        assert out.duration_s == 45 * 60
        # No file or part: the UI falls back to the printer-reported task name.
        assert out.file_name is None and out.remote_name == "test cube"


def test_enrich_reports_unknown_filament_as_none(Session, printer):
    from jobs.router import _enrich

    with Session() as db:
        job = Job(printer_id=printer, plate=1, quantity=0, remote_name="cube",
                  status=SUCCESS, source=SOURCE_EXTERNAL)
        db.add(job)
        db.commit()
        # Unknown, not "0 g" — the row is prompting to be filled in.
        assert _enrich(db, job, None).filament_used_g is None


# --- stats ------------------------------------------------------------------
def test_external_prints_add_time_and_filament_but_not_parts(Session, printer):
    with Session() as db:
        ended = datetime.now()
        db.add(Job(printer_id=printer, plate=1, quantity=0, remote_name="cube",
                   status=SUCCESS, source=SOURCE_EXTERNAL, filament_g=30.0,
                   started_at=ended - timedelta(hours=2), ended_at=ended))
        db.commit()

        rows = stats_service.printer_stats(db)
        assert rows[0]["parts_produced"] == 0
        assert rows[0]["filament_g"] == 30.0
        assert rows[0]["print_hours"] == 2.0
        assert rows[0]["external"] == 1
        assert stats_service.summary(db)["total_external"] == 1
