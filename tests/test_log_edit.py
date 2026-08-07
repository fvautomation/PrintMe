"""Correcting a recorded print — printer, day, duration, outcome (#39).

Filing a print against a part (#35) covered *what* it made; this covers the rest
of the row. Both cases are the same underlying situation: nothing that observed
the print is authoritative. A back-filled print is typed from memory, and an
adopted one carries whatever the printer happened to report, so a wrong machine,
a wrong day or a "success" that actually scrapped is a normal thing to find.

The rule worth pinning is that duration and date are *not* stored — the row has
a started/ended pair and everything derives from it — so editing either one has
to land on those two columns without disturbing the other:

  * a new day keeps the print's time of day and carries its duration with it;
  * a new duration keeps the end and moves the start;
  * a row that never had a start keeps not having one, because "unknown" is not
    "zero minutes".

And demoting a success to failed/cancelled zeroes what it produced, since the
objects came off a plate that, as now recorded, never finished.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from files.models import Part
from jobs import router as jobs_router
from jobs import service
from jobs.models import (
    CANCELLED,
    FAILED,
    QUEUED,
    SOURCE_EXTERNAL,
    SOURCE_MANUAL,
    SUCCESS,
    Job,
)
from jobs.schemas import JobLogUpdate
from jobs.service import JobError
from printers.models import Printer


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


@pytest.fixture
def printer(db):
    p = Printer(name="P1", model="H2D", ip_address="10.0.0.9", access_code="x")
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


@pytest.fixture
def other_printer(db):
    p = Printer(name="P2", model="H2D", ip_address="10.0.0.8", access_code="x")
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


ENDED = datetime(2026, 6, 12, 17, 40)


def logged(db, printer, *, status=SUCCESS, minutes=90, ended=ENDED,
           part_id=None, quantity=3) -> Job:
    """A finished print sitting in the log book, ready to be corrected."""
    job = Job(printer_id=printer.id, file_id=None, part_id=part_id, plate=1,
              quantity=quantity, use_ams=False, remote_name="tray_clip_v3",
              source=SOURCE_EXTERNAL, status=status, position=0,
              seen_running=True,
              started_at=None if ended is None else ended - timedelta(minutes=minutes),
              ended_at=ended)
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


# --- the clock ------------------------------------------------------------- #

def test_a_new_duration_moves_the_start_and_leaves_the_end(db, printer):
    job = logged(db, printer, minutes=90)
    service.update_log(db, job, minutes=45)

    assert job.ended_at == ENDED
    assert job.started_at == ENDED - timedelta(minutes=45)


def test_a_new_day_carries_the_duration_and_the_time_of_day(db, printer):
    """The print finished when it finished; only the day was wrong."""
    job = logged(db, printer, minutes=90)
    service.update_log(db, job, printed_on=date(2026, 6, 5))

    assert job.ended_at == datetime(2026, 6, 5, 17, 40)
    assert job.started_at == datetime(2026, 6, 5, 16, 10)


def test_the_day_and_the_duration_can_change_together(db, printer):
    job = logged(db, printer, minutes=90)
    service.update_log(db, job, printed_on=date(2026, 6, 5), minutes=30)

    assert job.ended_at == datetime(2026, 6, 5, 17, 40)
    assert job.started_at == datetime(2026, 6, 5, 17, 10)


def test_a_hand_logged_print_keeps_its_midday_end(db, printer):
    """record_manual_print ends at midday so a long print lands in the right
    day's bucket; moving the date must not drift that."""
    job = service.record_manual_print(db, printer.id, date(2026, 6, 1),
                                      quantity=1, part_name="Tray clip",
                                      minutes=120)
    service.update_log(db, job, printed_on=date(2026, 5, 30))

    assert job.ended_at == datetime(2026, 5, 30, service.MANUAL_END_HOUR)
    assert job.started_at == datetime(2026, 5, 30, service.MANUAL_END_HOUR - 2)


def test_a_row_with_no_start_does_not_gain_a_zero_duration(db, printer):
    """An unknown duration stays unknown — 0 would read as "it took no time"."""
    job = logged(db, printer, ended=ENDED)
    job.started_at = None
    db.commit()

    service.update_log(db, job, printed_on=date(2026, 6, 5))

    assert job.started_at is None
    assert job.ended_at == datetime(2026, 6, 5, 17, 40)


def test_a_row_with_no_end_lands_at_midday_of_the_day_given(db, printer):
    job = logged(db, printer, ended=None)
    service.update_log(db, job, printed_on=date(2026, 6, 5), minutes=60)

    assert job.ended_at == datetime(2026, 6, 5, service.MANUAL_END_HOUR)
    assert job.started_at == datetime(2026, 6, 5, service.MANUAL_END_HOUR - 1)


def test_the_duration_is_what_the_api_reads_back(db, printer):
    job = logged(db, printer, minutes=90)
    out = jobs_router.api_update_log(job.id, JobLogUpdate(minutes=45), db)
    assert out.duration_s == 45 * 60


# --- the machine and the outcome ------------------------------------------- #

def test_a_print_can_move_to_another_printer(db, printer, other_printer):
    job = logged(db, printer)
    service.update_log(db, job, printer_id=other_printer.id)
    assert job.printer_id == other_printer.id


def test_demoting_a_success_zeroes_what_it_produced(db, printer):
    part = Part(name="Bracket")
    db.add(part)
    db.commit()
    job = logged(db, printer, part_id=part.id, quantity=4)

    service.update_log(db, job, status=FAILED)

    assert job.status == FAILED
    # The part stays — "this was the bracket run that failed" is worth keeping.
    assert job.part_id == part.id
    assert job.quantity == 0


def test_a_failed_print_promoted_to_success_can_be_given_its_count(db, printer):
    part = Part(name="Bracket")
    db.add(part)
    db.commit()
    job = logged(db, printer, status=FAILED, part_id=part.id, quantity=0)

    service.update_log(db, job, status=SUCCESS, quantity=4)

    assert (job.status, job.quantity) == (SUCCESS, 4)


def test_a_quantity_of_zero_survives_a_save_that_resends_the_part(db, printer):
    """The row editor sends every field on every save, so re-sending the part a
    print is already filed under must not bump a deliberate 0 back to 1."""
    part = Part(name="Bracket")
    db.add(part)
    db.commit()
    job = logged(db, printer, part_id=part.id, quantity=3)

    service.update_log(db, job, part_id=part.id, quantity=0)

    assert job.quantity == 0


# --- what it refuses ------------------------------------------------------- #

@pytest.mark.parametrize("kwargs, message", [
    ({"printed_on": date.today() + timedelta(days=1)}, "future"),
    ({"minutes": -1}, "Print time"),
    ({"minutes": 60 * 24 * 31}, "Print time"),
    ({"status": "printing"}, "Outcome"),
    ({"status": "nonsense"}, "Outcome"),
    ({"printer_id": 4242}, "Printer not found"),
])
def test_rejects_nonsense(db, printer, kwargs, message):
    job = logged(db, printer)
    with pytest.raises(JobError, match=message):
        service.update_log(db, job, **kwargs)


def test_a_rejected_edit_leaves_the_clock_alone(db, printer):
    job = logged(db, printer, minutes=90)
    with pytest.raises(JobError):
        service.update_log(db, job, minutes=60 * 24 * 31)

    db.rollback()
    assert job.started_at == ENDED - timedelta(minutes=90)


def test_a_running_print_is_not_editable_this_way(db, printer):
    """Its clock and its outcome belong to the monitor until it finishes."""
    job = Job(printer_id=printer.id, plate=1, quantity=1, remote_name="q.3mf",
              status=QUEUED, position=0)
    db.add(job)
    db.commit()
    with pytest.raises(JobError, match="finished"):
        service.update_log(db, job, minutes=30)


def test_the_api_rejects_a_bad_edit_with_a_400(db, printer):
    job = logged(db, printer)
    with pytest.raises(HTTPException) as exc:
        jobs_router.api_update_log(job.id, JobLogUpdate(status="printing"), db)
    assert exc.value.status_code == 400


# --- everything at once ---------------------------------------------------- #

def test_one_save_corrects_the_whole_row(db, printer, other_printer):
    """What the dialog actually sends: every field, every time."""
    job = logged(db, printer, quantity=0)
    out = jobs_router.api_update_log(job.id, JobLogUpdate(
        printer_id=other_printer.id, printed_on=date(2026, 6, 5), minutes=45,
        status=SUCCESS, quantity=6, part_name="Tray clip", material="PETG",
        filament_g=31.5, note=" ran hot "), db)

    assert out.printer_name == "P2"
    assert out.duration_s == 45 * 60
    assert out.ended_at == datetime(2026, 6, 5, 17, 40)
    assert (out.quantity, out.part_name) == (6, "Tray clip")
    assert (out.material, out.filament_g, out.note) == ("PETG", 31.5, "ran hot")


def test_a_manual_print_edited_to_cancelled_stops_counting(db, printer):
    job = service.record_manual_print(db, printer.id, date(2026, 6, 1),
                                      quantity=40, part_name="Tray clip",
                                      minutes=600)
    assert job.quantity == 40

    service.update_log(db, job, status=CANCELLED)

    assert (job.source, job.status, job.quantity) == (SOURCE_MANUAL, CANCELLED, 0)
