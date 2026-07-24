"""Stats aggregation (#19 / #21 regressions).

Two things broke the dashboard once prints actually started completing:
`part_stats` assumed `max(iif(..., ended_at, NULL))` came back as a datetime
(SQLite drops the column type through the aggregate and returns a string), and
`printer_stats` looked up a NULL `file_id` left behind by a deleted file. Both
made `/api/stats/summary` 500, which blanked the whole dashboard.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from files.models import Part, PrintFile
from jobs.models import SUCCESS, Job
from printers.models import Printer
from stats import service


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


@pytest.fixture
def fixtures(db):
    printer = Printer(name="P1", model="H2D", ip_address="10.0.0.9", access_code="x")
    part = Part(name="Bracket", number="B-1")
    pf = PrintFile(original_filename="clip.gcode.3mf", stored_name="u1",
                   sha256="a" * 64, size_bytes=1, verified=True,
                   total_weight_g=12.5, total_time_s=3600)
    db.add_all([printer, part, pf])
    db.commit()
    for obj in (printer, part, pf):
        db.refresh(obj)
    return printer, part, pf


def _success(db, printer, part, file_id, ended: datetime) -> Job:
    job = Job(printer_id=printer.id, file_id=file_id, part_id=part.id, plate=1,
              quantity=3, remote_name="clip.gcode.3mf", status=SUCCESS,
              started_at=ended - timedelta(hours=1), ended_at=ended)
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def test_part_stats_last_printed_is_iso_string(db, fixtures):
    printer, part, pf = fixtures
    ended = datetime(2026, 7, 24, 14, 30, 5)
    _success(db, printer, part, pf.id, ended)

    rows = service.part_stats(db)
    assert len(rows) == 1
    assert rows[0]["produced"] == 3
    assert rows[0]["successful_prints"] == 1
    # Must serialize regardless of whether SQLite handed back a str or datetime.
    assert rows[0]["last_printed"].startswith("2026-07-24T14:30:05")


def test_part_stats_no_jobs_yet(db, fixtures):
    assert service.part_stats(db)[0]["last_printed"] is None


def test_summary_survives_deleted_source_file(db, fixtures):
    """A terminal job whose file was deleted keeps file_id NULL (#17)."""
    printer, part, pf = fixtures
    _success(db, printer, part, None, datetime(2026, 7, 24, 9, 0, 0))

    s = service.summary(db)
    assert s["total_success"] == 1
    assert s["total_parts_produced"] == 3
    assert s["total_filament_g"] == 0.0      # file-derived weight is gone
    assert s["total_print_hours"] == 1.0     # actual duration survives


def test_summary_counts_filament_from_linked_file(db, fixtures):
    printer, part, pf = fixtures
    _success(db, printer, part, pf.id, datetime(2026, 7, 24, 9, 0, 0))

    s = service.summary(db)
    assert s["total_filament_g"] == 12.5
    assert s["unique_parts"] == 1
