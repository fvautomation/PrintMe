"""The numbers on one page have to agree with each other (#F11/#F12/#F23/#F24).

Stats renders three views of the same jobs — tiles, a per-printer table and a
printer x part matrix — and states outright that a matrix row adds up to that
printer's figures above. Each test here is a case where two of those views
disagreed.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models            # noqa: F401
import printers.models        # noqa: F401
import files.models           # noqa: F401
import jobs.models            # noqa: F401
import queue_requests.models  # noqa: F401
from jobs.models import CANCELLED, SUCCESS, Job
from printers.models import Printer
from files.models import Part
from reports import service as reports_service
from stats import service as stats_service


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


def _printer(db, name):
    p = Printer(name=name, model="H2D", ip_address=f"10.0.0.{len(name)}",
                access_code="x")
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


def _part(db, name):
    p = Part(name=name)
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


def _print(db, printer_id, part_id, minutes, quantity=1, status=SUCCESS,
           day=None):
    end = datetime.combine(day or date.today(), datetime.min.time()) \
        + timedelta(hours=12)
    db.add(Job(printer_id=printer_id, part_id=part_id, plate=1,
               quantity=quantity, use_ams=False, remote_name="x.gcode.3mf",
               status=status, started_at=end - timedelta(minutes=minutes),
               ended_at=end))
    db.commit()


# --- the matrix footer must add up the same way the row does (#F11) ---------

def test_column_totals_match_the_per_printer_table(db):
    """Footers summed the *rounded* display cells, so the error compounded once
    per row: twenty 20-minute prints came out ~10% under the same printer's
    figure in the table above."""
    p = _printer(db, "P1")
    for i in range(20):
        _print(db, p.id, _part(db, f"Part {i}").id, minutes=20)

    matrix = stats_service.printer_part_matrix(db)
    table = stats_service.printer_stats(db)

    assert matrix["printer_totals"][0]["hours"] == table[0]["print_hours"]
    assert matrix["totals"]["hours"] == table[0]["print_hours"]


def test_the_grand_total_matches_the_summary_tile(db):
    p = _printer(db, "P1")
    for i in range(20):
        _print(db, p.id, _part(db, f"Part {i}").id, minutes=20)

    assert stats_service.printer_part_matrix(db)["totals"]["hours"] == \
        stats_service.summary(db)["total_print_hours"]


# --- a deleted printer's work still has to appear somewhere (#F12) ----------

def test_work_from_a_deleted_printer_gets_a_retired_column(db):
    """Printer deletion keeps history with printer_id NULL. Those jobs were
    dropped from the grid, so it contradicted the tiles beside it and a part
    only printed on the retired machine lost its row altogether."""
    keep = _printer(db, "P2")
    alpha, beta = _part(db, "Alpha"), _part(db, "Beta")
    _print(db, None, alpha.id, minutes=120, quantity=5)     # deleted printer
    _print(db, keep.id, beta.id, minutes=60, quantity=3)

    matrix = stats_service.printer_part_matrix(db)
    summary = stats_service.summary(db)

    names = [r["name"] for r in matrix["rows"]]
    assert "Alpha" in names and "Beta" in names
    assert matrix["printers"][-1]["retired"] is True
    assert matrix["totals"]["parts"] == 8
    assert matrix["totals"]["hours"] == summary["total_print_hours"] == 3.0


def test_no_retired_column_when_every_printer_still_exists(db):
    p = _printer(db, "P1")
    _print(db, p.id, _part(db, "Alpha").id, minutes=60)
    matrix = stats_service.printer_part_matrix(db)
    assert len(matrix["printers"]) == 1
    assert "retired" not in matrix["printers"][0]


# --- a cancelled print is not production (#F23) -----------------------------

def test_a_cancelled_print_is_not_a_part_with_production(db):
    """Cancelling sets ended_at, so the row is inside the window. Counting its
    part made the tile read "1" above a table saying "Nothing produced"."""
    p = _printer(db, "P1")
    _print(db, p.id, _part(db, "Alpha").id, minutes=30, status=CANCELLED)

    summary = stats_service.summary(db, start=date.today(), end=date.today())
    assert summary["unique_parts"] == 0
    assert stats_service.part_stats(db, start=date.today(), end=date.today()) == []


# --- stats and reports must report the same hours (#F24) -------------------

def test_reports_hours_match_stats_for_a_print_with_no_start(db):
    """Reports counted hours only when both timestamps existed; stats fell back
    to the file's slice estimate. Same window, same jobs, different answers."""
    p = _printer(db, "P1")
    part = _part(db, "Alpha")
    _print(db, p.id, part.id, minutes=60)
    # A repaired/adopted row: an end, but no start.
    db.add(Job(printer_id=p.id, part_id=part.id, plate=1, quantity=1,
               use_ams=False, remote_name="y.gcode.3mf", status=SUCCESS,
               started_at=None,
               ended_at=datetime.combine(date.today(), datetime.min.time())
               + timedelta(hours=12)))
    db.commit()

    report = reports_service.production_report(db, start=date.today(),
                                               end=date.today())
    report_hours = round(report["totals"]["hours"], 1)
    assert report_hours == stats_service.summary(
        db, start=date.today(), end=date.today())["total_print_hours"]
