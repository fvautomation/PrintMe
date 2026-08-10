"""Stats aggregation (#19 / #21 regressions, plus the #31 window and matrix).

Two things broke the dashboard once prints actually started completing:
`part_stats` assumed `max(iif(..., ended_at, NULL))` came back as a datetime
(SQLite drops the column type through the aggregate and returns a string), and
`printer_stats` looked up a NULL `file_id` left behind by a deleted file. Both
made `/api/stats/summary` 500, which blanked the whole dashboard.

The later half of the file covers #31: an optional date window over every
figure, and the parts x printer matrix — whose rows have to add up to the
per-printer table, or the two tables on one page contradict each other.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from files.models import Part, PrintFile
from jobs.models import FAILED, QUEUED, SOURCE_EXTERNAL, SUCCESS, Job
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


def test_print_hours_fall_back_to_the_slice_estimate_per_job(db, fixtures):
    """A job with no start/end pair still cost machine time.

    The fallback is per job, not per printer: a printer with one timed print and
    one untimed one must count both, or its hours silently under-report as soon
    as a single row has a duration.
    """
    printer, part, pf = fixtures
    _success(db, printer, part, pf.id, datetime(2026, 7, 24, 9, 0, 0))   # 1 h actual
    untimed = Job(printer_id=printer.id, file_id=pf.id, part_id=part.id, plate=1,
                  quantity=1, remote_name="clip.gcode.3mf", status=SUCCESS,
                  ended_at=datetime(2026, 7, 25, 9, 0, 0))
    db.add(untimed)
    db.commit()

    assert service.printer_stats(db)[0]["print_hours"] == 2.0   # 1 actual + 1 est


# --- date window (#31) ----------------------------------------------------- #

def test_window_keeps_only_prints_that_finished_in_it(db, fixtures):
    printer, part, pf = fixtures
    _success(db, printer, part, pf.id, datetime(2026, 6, 10, 9, 0, 0))
    _success(db, printer, part, pf.id, datetime(2026, 7, 24, 9, 0, 0))

    june = service.summary(db, date(2026, 6, 1), date(2026, 6, 30))
    assert june["total_success"] == 1
    assert june["total_parts_produced"] == 3
    assert service.summary(db)["total_parts_produced"] == 6    # all time


def test_window_bounds_include_both_end_days(db, fixtures):
    printer, part, pf = fixtures
    _success(db, printer, part, pf.id, datetime(2026, 6, 1, 0, 30, 0))
    _success(db, printer, part, pf.id, datetime(2026, 6, 30, 23, 30, 0))

    s = service.summary(db, date(2026, 6, 1), date(2026, 6, 30))
    assert s["total_success"] == 2


def test_window_may_be_open_ended(db, fixtures):
    printer, part, pf = fixtures
    _success(db, printer, part, pf.id, datetime(2026, 6, 10, 9, 0, 0))
    _success(db, printer, part, pf.id, datetime(2026, 7, 24, 9, 0, 0))

    assert service.summary(db, date(2026, 7, 1), None)["total_success"] == 1
    assert service.summary(db, None, date(2026, 6, 30))["total_success"] == 1


def test_a_window_excludes_unfinished_jobs(db, fixtures):
    """A queued job has no ended_at, so it can't be counted against a period."""
    printer, part, pf = fixtures
    db.add(Job(printer_id=printer.id, file_id=pf.id, part_id=part.id, plate=1,
               quantity=3, remote_name="clip.gcode.3mf", status=QUEUED))
    db.commit()

    assert service.printer_stats(db)[0]["total_jobs"] == 1          # all time
    assert service.printer_stats(db, date(2026, 1, 1),
                                 date(2026, 12, 31))[0]["total_jobs"] == 0


def test_a_window_drops_parts_with_no_activity(db, fixtures):
    """All-time, a part at zero answers "has this ever printed?"; in a window
    200 flat-zero rows would bury the ones that actually ran."""
    printer, part, pf = fixtures
    db.add(Part(name="Never printed"))
    db.commit()
    _success(db, printer, part, pf.id, datetime(2026, 6, 10, 9, 0, 0))

    assert len(service.part_stats(db)) == 2
    windowed = service.part_stats(db, date(2026, 6, 1), date(2026, 6, 30))
    assert [r["name"] for r in windowed] == ["Bracket"]


def test_every_printer_is_listed_even_with_an_empty_window(db, fixtures):
    printer, part, pf = fixtures
    rows = service.printer_stats(db, date(2026, 1, 1), date(2026, 1, 31))
    assert [r["name"] for r in rows] == ["P1"]
    assert rows[0]["total_jobs"] == 0 and rows[0]["success_rate"] is None


# --- parts x printer matrix (#31) ------------------------------------------ #

def test_matrix_splits_production_by_printer(db, fixtures):
    printer, part, pf = fixtures
    other = Printer(name="P2", model="X1C", ip_address="10.0.0.10",
                    access_code="y")
    db.add(other)
    db.commit()
    _success(db, printer, part, pf.id, datetime(2026, 6, 10, 9, 0, 0))
    _success(db, other, part, pf.id, datetime(2026, 6, 11, 9, 0, 0))
    _success(db, other, part, pf.id, datetime(2026, 6, 12, 9, 0, 0))

    m = service.printer_part_matrix(db)
    assert [p["name"] for p in m["printers"]] == ["P1", "P2"]
    assert len(m["rows"]) == 1
    row = m["rows"][0]
    assert row["name"] == "Bracket"
    assert [c["parts"] for c in row["cells"]] == [3, 6]
    assert [c["hours"] for c in row["cells"]] == [1.0, 2.0]
    assert row["totals"] == {"parts": 9, "prints": 3, "hours": 3.0}
    assert [t["parts"] for t in m["printer_totals"]] == [3, 6]
    assert m["totals"] == {"parts": 9, "prints": 3, "hours": 3.0}


def test_matrix_rows_reconcile_with_the_per_printer_table(db, fixtures):
    printer, part, pf = fixtures
    _success(db, printer, part, pf.id, datetime(2026, 6, 10, 9, 0, 0))
    # An external print that matched no file: machine time, no part (#22).
    db.add(Job(printer_id=printer.id, file_id=None, part_id=None, plate=1,
               quantity=0, remote_name="mystery", source=SOURCE_EXTERNAL,
               status=SUCCESS, started_at=datetime(2026, 6, 11, 8, 0, 0),
               ended_at=datetime(2026, 6, 11, 10, 0, 0)))
    db.commit()

    m = service.printer_part_matrix(db)
    p = service.printer_stats(db)[0]
    assert m["printer_totals"][0]["parts"] == p["parts_produced"]
    assert m["printer_totals"][0]["hours"] == p["print_hours"]
    # The part-less print is its own row, last, so the hours still add up — and
    # it is named after what actually ran rather than lumped as "unmatched" (#46).
    assert m["rows"][-1]["part_id"] is None
    assert m["rows"][-1]["unfiled"] is True
    assert m["rows"][-1]["name"] == "mystery"
    assert m["rows"][-1]["totals"]["hours"] == 2.0


def test_matrix_leaves_out_parts_with_no_production(db, fixtures):
    printer, part, pf = fixtures
    db.add(Part(name="Never printed"))
    db.commit()
    _success(db, printer, part, pf.id, datetime(2026, 6, 10, 9, 0, 0))

    assert [r["name"] for r in service.printer_part_matrix(db)["rows"]] == ["Bracket"]


def test_matrix_counts_successes_only(db, fixtures):
    printer, part, pf = fixtures
    db.add(Job(printer_id=printer.id, file_id=pf.id, part_id=part.id, plate=1,
               quantity=3, remote_name="clip.gcode.3mf", status=FAILED,
               started_at=datetime(2026, 6, 10, 8, 0, 0),
               ended_at=datetime(2026, 6, 10, 9, 0, 0)))
    db.commit()

    assert service.printer_part_matrix(db)["rows"] == []


def test_matrix_honours_the_window(db, fixtures):
    printer, part, pf = fixtures
    _success(db, printer, part, pf.id, datetime(2026, 6, 10, 9, 0, 0))
    _success(db, printer, part, pf.id, datetime(2026, 7, 24, 9, 0, 0))

    m = service.printer_part_matrix(db, date(2026, 6, 1), date(2026, 6, 30))
    assert m["totals"]["parts"] == 3


# --- prints with no part keep their identity (#46) ------------------------- #

def _unfiled(db, printer, ended: datetime, *, file_id=None, name="mystery",
             quantity=0, status=SUCCESS) -> Job:
    """A print that ran but is credited to no part: an external one that matched
    nothing, or a queue print of a file nobody has filed yet."""
    job = Job(printer_id=printer.id, file_id=file_id, part_id=None, plate=1,
              quantity=quantity, remote_name=name, source=SOURCE_EXTERNAL,
              status=status, started_at=ended - timedelta(hours=1), ended_at=ended)
    db.add(job)
    db.commit()
    return job


def test_unfiled_prints_are_listed_under_the_file_they_printed(db, fixtures):
    printer, part, pf = fixtures
    _unfiled(db, printer, datetime(2026, 6, 10, 9, 0, 0), file_id=pf.id,
             name="whatever the printer called it", quantity=2)

    rows = [r for r in service.part_stats(db) if r["unfiled"]]
    assert len(rows) == 1
    # The *file* name, not the printer's task name: it's the name that leads
    # back to something in the library.
    assert rows[0]["name"] == "clip.gcode.3mf"
    assert rows[0]["part_id"] is None and rows[0]["file_id"] == pf.id
    assert rows[0]["produced"] == 2 and rows[0]["successful_prints"] == 1


def test_unfiled_prints_of_one_file_are_one_row(db, fixtures):
    """Thirty weekly prints of the same file are one line, not thirty."""
    printer, part, pf = fixtures
    for day in (10, 11, 12):
        _unfiled(db, printer, datetime(2026, 6, day, 9, 0, 0), file_id=pf.id,
                 quantity=2)
    _unfiled(db, printer, datetime(2026, 6, 13, 9, 0, 0), file_id=pf.id,
             status=FAILED)

    rows = [r for r in service.part_stats(db) if r["unfiled"]]
    assert len(rows) == 1
    assert rows[0]["produced"] == 6
    assert rows[0]["successful_prints"] == 3 and rows[0]["failed_prints"] == 1
    assert rows[0]["last_printed"].startswith("2026-06-12T")


def test_unfiled_prints_with_no_file_group_by_the_printers_name(db, fixtures):
    """An adopted print that matched nothing has only the task name to go on —
    and case is not a difference worth splitting a row over."""
    printer, part, pf = fixtures
    _unfiled(db, printer, datetime(2026, 6, 10, 9, 0, 0), name="Bracket jig")
    _unfiled(db, printer, datetime(2026, 6, 11, 9, 0, 0), name="bracket jig")
    _unfiled(db, printer, datetime(2026, 6, 12, 9, 0, 0), name="something else")

    rows = [r for r in service.part_stats(db) if r["unfiled"]]
    assert sorted(r["name"] for r in rows) == ["Bracket jig", "something else"]


def test_a_queued_unfiled_job_is_not_production(db, fixtures):
    """Intent is not history: an all-zero row would read as a print that made
    nothing, when nothing has run at all."""
    printer, part, pf = fixtures
    db.add(Job(printer_id=printer.id, file_id=pf.id, part_id=None, plate=1,
               quantity=2, remote_name="clip.gcode.3mf", status=QUEUED))
    db.commit()

    assert [r for r in service.part_stats(db) if r["unfiled"]] == []


def test_unfiled_rows_come_after_the_parts(db, fixtures):
    printer, part, pf = fixtures
    _success(db, printer, part, pf.id, datetime(2026, 6, 10, 9, 0, 0))
    _unfiled(db, printer, datetime(2026, 6, 11, 9, 0, 0), name="mystery",
             quantity=99)   # more "produced" than the part, still listed after

    rows = service.part_stats(db)
    assert [r["unfiled"] for r in rows] == [False, True]


def test_unfiled_prints_honour_the_window(db, fixtures):
    printer, part, pf = fixtures
    _unfiled(db, printer, datetime(2026, 6, 10, 9, 0, 0), name="mystery")
    _unfiled(db, printer, datetime(2026, 7, 24, 9, 0, 0), name="mystery")

    june = service.unfiled_stats(db, date(2026, 6, 1), date(2026, 6, 30))
    assert len(june) == 1 and june[0]["successful_prints"] == 1


def test_matrix_gives_each_unfiled_file_its_own_row(db, fixtures):
    printer, part, pf = fixtures
    _success(db, printer, part, pf.id, datetime(2026, 6, 10, 9, 0, 0))
    _unfiled(db, printer, datetime(2026, 6, 11, 9, 0, 0), file_id=pf.id)
    _unfiled(db, printer, datetime(2026, 6, 12, 9, 0, 0), name="mystery")

    m = service.printer_part_matrix(db)
    assert [(r["name"], r["unfiled"]) for r in m["rows"]] == [
        ("Bracket", False), ("clip.gcode.3mf", True), ("mystery", True)]
    # …and the hours still reconcile with the per-printer table, which is what
    # the single lumped row was there for.
    assert m["printer_totals"][0]["hours"] == service.printer_stats(db)[0]["print_hours"]


def test_summary_counts_prints_still_waiting_to_be_filed(db, fixtures):
    printer, part, pf = fixtures
    _success(db, printer, part, pf.id, datetime(2026, 6, 10, 9, 0, 0))
    _unfiled(db, printer, datetime(2026, 6, 11, 9, 0, 0), name="mystery")
    _unfiled(db, printer, datetime(2026, 6, 12, 9, 0, 0), name="mystery",
             status=FAILED)

    assert service.summary(db)["total_unfiled"] == 2


def test_matrix_with_no_printers_is_empty_not_an_error(db):
    m = service.printer_part_matrix(db)
    assert m == {"printers": [], "rows": [], "printer_totals": [],
                 "totals": {"parts": 0, "prints": 0, "hours": 0.0}}
