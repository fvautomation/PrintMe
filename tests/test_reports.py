"""Production reports (#23) — windowed, bucketed aggregation over `jobs`.

The report shares its counting rules with `stats/service.py` (successful jobs
credit `quantity`; filament resolves through `effective_filament_g`), so the
things worth pinning down here are the *windowing* rules: which bucket a print
lands in, that quiet buckets are still emitted, and that part selection /
unmatched-print handling behave.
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
from jobs.models import CANCELLED, FAILED, QUEUED, SOURCE_EXTERNAL, SUCCESS, Job
from printers.models import Printer
from reports import service
from reports.service import ReportError


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


@pytest.fixture
def fx(db):
    printer = Printer(name="P1", model="H2D", ip_address="10.0.0.9", access_code="x")
    bracket = Part(name="Bracket", number="B-1")
    clip = Part(name="Clip", number="C-9")
    pf = PrintFile(original_filename="clip.gcode.3mf", stored_name="u1",
                   sha256="a" * 64, size_bytes=1, verified=True,
                   total_weight_g=10.0, total_time_s=3600)
    db.add_all([printer, bracket, clip, pf])
    db.commit()
    for o in (printer, bracket, clip, pf):
        db.refresh(o)
    return printer, bracket, clip, pf


def _job(db, printer, part, ended: datetime, *, status=SUCCESS, qty=2,
         file_id=None, hours=1, **kw) -> Job:
    job = Job(printer_id=printer.id, file_id=file_id,
              part_id=part.id if part else None, plate=1, quantity=qty,
              remote_name="clip.gcode.3mf", status=status,
              started_at=ended - timedelta(hours=hours), ended_at=ended, **kw)
    db.add(job)
    db.commit()
    return job


# --------------------------------------------------------------------------- #
# Bucketing
# --------------------------------------------------------------------------- #

def test_auto_bucket_scales_with_window():
    d = date(2026, 1, 1)
    assert service.resolve_bucket(d, d + timedelta(days=6)) == service.DAY
    assert service.resolve_bucket(d, d + timedelta(days=100)) == service.WEEK
    assert service.resolve_bucket(d, d + timedelta(days=400)) == service.MONTH
    # An explicit choice is always honoured.
    assert service.resolve_bucket(d, d + timedelta(days=400), "day") == service.DAY


def test_bucket_starts_cover_the_window_including_empty_ones():
    days = service.bucket_starts(date(2026, 7, 1), date(2026, 7, 5), service.DAY)
    assert days == [date(2026, 7, d) for d in (1, 2, 3, 4, 5)]
    # Weeks snap back to Monday; months to the 1st.
    weeks = service.bucket_starts(date(2026, 7, 8), date(2026, 7, 20), service.WEEK)
    assert weeks == [date(2026, 7, 6), date(2026, 7, 13), date(2026, 7, 20)]
    months = service.bucket_starts(date(2025, 11, 20), date(2026, 2, 3), service.MONTH)
    assert months == [date(2025, 11, 1), date(2025, 12, 1),
                      date(2026, 1, 1), date(2026, 2, 1)]


def test_absurd_range_is_rejected_not_rendered():
    with pytest.raises(ReportError):
        service.bucket_starts(date(2000, 1, 1), date(2026, 1, 1), service.DAY)


def test_end_before_start_is_rejected(db, fx):
    with pytest.raises(ReportError):
        service.production_report(db, date(2026, 7, 10), date(2026, 7, 1))


# --------------------------------------------------------------------------- #
# Aggregation
# --------------------------------------------------------------------------- #

def test_counts_land_in_the_bucket_the_print_finished_in(db, fx):
    printer, bracket, clip, pf = fx
    _job(db, printer, bracket, datetime(2026, 7, 2, 9, 0), qty=2, file_id=pf.id)
    _job(db, printer, bracket, datetime(2026, 7, 2, 23, 30), qty=3, file_id=pf.id)
    _job(db, printer, bracket, datetime(2026, 7, 4, 8, 0), qty=1, file_id=pf.id)

    r = service.production_report(db, date(2026, 7, 1), date(2026, 7, 5), bucket="day")
    assert r["buckets"] == ["2026-07-0" + str(d) for d in (1, 2, 3, 4, 5)]
    s = r["series"][0]
    assert s["name"] == "Bracket"
    assert s["parts"] == [0, 5, 0, 1, 0]          # quiet days still charted
    assert s["prints"] == [0, 2, 0, 1, 0]
    assert s["filament_g"] == [0, 20.0, 0, 10.0, 0]
    assert s["hours"] == [0, 2.0, 0, 1.0, 0]
    assert r["totals"]["parts"] == 6
    assert r["totals"]["filament_g"] == 30.0


def test_window_edges_are_inclusive_on_both_days(db, fx):
    printer, bracket, clip, pf = fx
    _job(db, printer, bracket, datetime(2026, 7, 1, 0, 5), qty=1)
    _job(db, printer, bracket, datetime(2026, 7, 3, 23, 59), qty=1)
    _job(db, printer, bracket, datetime(2026, 6, 30, 23, 59), qty=9)   # outside
    _job(db, printer, bracket, datetime(2026, 7, 4, 0, 1), qty=9)      # outside

    r = service.production_report(db, date(2026, 7, 1), date(2026, 7, 3), bucket="day")
    assert r["totals"]["parts"] == 2


def test_failed_counted_separately_and_non_terminal_ignored(db, fx):
    printer, bracket, clip, pf = fx
    _job(db, printer, bracket, datetime(2026, 7, 2, 9, 0), qty=2)
    _job(db, printer, bracket, datetime(2026, 7, 2, 12, 0), status=FAILED, qty=2)
    _job(db, printer, bracket, datetime(2026, 7, 2, 13, 0), status=CANCELLED, qty=2)
    db.add(Job(printer_id=printer.id, part_id=bracket.id, quantity=5,
               remote_name="x", status=QUEUED))
    db.commit()

    r = service.production_report(db, date(2026, 7, 1), date(2026, 7, 5), bucket="day")
    t = r["totals"]
    assert (t["parts"], t["prints"], t["failed"]) == (2, 1, 1)
    assert t["success_rate"] == 50.0


def test_selected_parts_are_reported_even_at_zero(db, fx):
    printer, bracket, clip, pf = fx
    _job(db, printer, bracket, datetime(2026, 7, 2, 9, 0), qty=4)

    # No selection => only parts that actually produced.
    auto = service.production_report(db, date(2026, 7, 1), date(2026, 7, 5))
    assert [s["name"] for s in auto["series"]] == ["Bracket"]

    # Explicit selection => the flat part still gets its (empty) row, so the
    # report answers "did Clip get made?" rather than silently omitting it.
    both = service.production_report(db, date(2026, 7, 1), date(2026, 7, 5),
                                     part_ids=[bracket.id, clip.id])
    assert [s["name"] for s in both["series"]] == ["Bracket", "Clip"]
    assert both["series"][1]["totals"]["parts"] == 0
    # ...and a part that wasn't selected is excluded from the totals.
    only_clip = service.production_report(db, date(2026, 7, 1), date(2026, 7, 5),
                                          part_ids=[clip.id])
    assert only_clip["totals"]["parts"] == 0


def test_unmatched_external_prints_are_opt_in(db, fx):
    """An adopted external print with no matched file (#22) has part_id NULL and
    quantity 0 — machine time only, and only when asked for."""
    printer, bracket, clip, pf = fx
    _job(db, printer, None, datetime(2026, 7, 2, 9, 0), qty=0, hours=2,
         source=SOURCE_EXTERNAL, filament_g=42.0)

    off = service.production_report(db, date(2026, 7, 1), date(2026, 7, 5))
    assert off["series"] == []
    assert off["totals"]["prints"] == 0

    on = service.production_report(db, date(2026, 7, 1), date(2026, 7, 5),
                                   include_unmatched=True)
    assert [s["name"] for s in on["series"]] == ["Unmatched prints"]
    assert on["totals"]["parts"] == 0            # never inflates parts produced
    assert on["totals"]["prints"] == 1
    assert on["totals"]["hours"] == 2.0
    assert on["totals"]["filament_g"] == 42.0    # hand-entered override counts


def test_filament_override_beats_file_weight(db, fx):
    printer, bracket, clip, pf = fx
    _job(db, printer, bracket, datetime(2026, 7, 2, 9, 0), file_id=pf.id,
         filament_g=99.5)
    r = service.production_report(db, date(2026, 7, 1), date(2026, 7, 5))
    assert r["totals"]["filament_g"] == 99.5


def test_deleted_file_keeps_the_job_in_the_report(db, fx):
    """file_id is cleared when a file is deleted (#17); history must survive."""
    printer, bracket, clip, pf = fx
    _job(db, printer, bracket, datetime(2026, 7, 2, 9, 0), qty=3, file_id=None)
    r = service.production_report(db, date(2026, 7, 1), date(2026, 7, 5))
    assert r["totals"]["parts"] == 3
    assert r["totals"]["filament_g"] == 0.0      # only the estimate is lost


def test_monthly_rollup(db, fx):
    printer, bracket, clip, pf = fx
    _job(db, printer, bracket, datetime(2026, 5, 30, 9, 0), qty=1)
    _job(db, printer, bracket, datetime(2026, 7, 1, 9, 0), qty=2)
    r = service.production_report(db, date(2026, 5, 1), date(2026, 7, 31),
                                  bucket="month")
    assert r["buckets"] == ["2026-05-01", "2026-06-01", "2026-07-01"]
    assert r["series"][0]["parts"] == [1, 0, 2]


# --------------------------------------------------------------------------- #
# CSV
# --------------------------------------------------------------------------- #

def test_csv_has_a_row_per_active_bucket_plus_a_total(db, fx):
    printer, bracket, clip, pf = fx
    _job(db, printer, bracket, datetime(2026, 7, 2, 9, 0), qty=2, file_id=pf.id)
    _job(db, printer, clip, datetime(2026, 7, 4, 9, 0), qty=1, file_id=pf.id)

    lines = service.report_csv(
        service.production_report(db, date(2026, 7, 1), date(2026, 7, 5),
                                  bucket="day")).strip().split("\n")
    assert lines[0].startswith("bucket_start,part,")
    assert len(lines) == 4                       # header + 2 active buckets + TOTAL
    # The empty field is `material` — this fixture's file isn't assigned to a
    # part, so there's no slice data to derive one from (see test_materials.py).
    assert lines[1].startswith("2026-07-02,Bracket,B-1,,2,1,0,10.0,1.0")
    assert lines[-1].startswith("TOTAL,,,,3,2,0,20.0,2.0")
