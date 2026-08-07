"""Filing an already-recorded print against a part (#35).

The row this exists for is the external print the JobMonitor adopted but could
not match to a library file: it is stored `part_id=NULL, quantity=0` on purpose
(#22), so it contributes machine hours and no production. Whoever ran it knows
what came off the plate, and the log book is where they say so.

The rule worth pinning is that the part and the count move *together*. A part
with quantity 0 is classified and still counts nothing — the exact surprise this
feature is meant to remove — and a quantity with no part is production credited
to the fleet total that appears in no part row. So filing a successful print
bumps a zero quantity to 1, and un-filing one puts the quantity back to 0.
"""
from __future__ import annotations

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
    SUCCESS,
    Job,
)
from jobs.schemas import JobLogUpdate
from jobs.service import JobError
from printers.models import Printer
from stats import service as stats_service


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


def unmatched(db, printer, name="tray_clip_v3", status=SUCCESS) -> Job:
    """An adopted external print that matched nothing — no part, nothing made."""
    job = Job(printer_id=printer.id, file_id=None, part_id=None, plate=1,
              quantity=0, use_ams=True, remote_name=name,
              source=SOURCE_EXTERNAL, status=status, position=0,
              seen_running=True)
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


# --- filing it ------------------------------------------------------------- #

def test_files_an_unmatched_print_against_an_existing_part(db, printer):
    part = Part(name="Bracket", number="B-1")
    db.add(part)
    db.commit()
    job = unmatched(db, printer)

    service.update_log(db, job, part_id=part.id, quantity=4)

    assert job.part_id == part.id
    assert job.quantity == 4


def test_a_new_part_name_creates_the_part(db, printer):
    """A print of something whose 3mf was never uploaded is the common case."""
    job = unmatched(db, printer)
    service.update_log(db, job, part_name="  Tray clip  ", quantity=2)

    created = db.get(Part, job.part_id)
    assert created.name == "Tray clip"


def test_filing_two_prints_under_one_name_reuses_the_part(db, printer):
    """What the "file the other N the same way" pass does — it must not leave
    one part per print behind, whatever the casing."""
    a, b = unmatched(db, printer), unmatched(db, printer)
    service.update_log(db, a, part_name="Tray clip", quantity=1)
    service.update_log(db, b, part_name="tray clip", quantity=1)

    assert a.part_id == b.part_id
    assert db.query(Part).count() == 1


def test_filing_a_successful_print_gives_it_a_count(db, printer):
    """Filed but still 0 objects would classify the print and count nothing —
    the surprise this feature exists to remove."""
    job = unmatched(db, printer)
    service.update_log(db, job, part_name="Tray clip")
    assert job.quantity == 1


def test_a_failed_print_is_filed_but_produced_nothing(db, printer):
    job = unmatched(db, printer, status=FAILED)
    service.update_log(db, job, part_name="Tray clip", quantity=6)

    assert db.get(Part, job.part_id).name == "Tray clip"
    assert job.quantity == 0


def test_re_filing_moves_the_production(db, printer):
    right, wrong = Part(name="Bracket"), Part(name="Spacer")
    db.add_all([right, wrong])
    db.commit()
    job = unmatched(db, printer)
    service.update_log(db, job, part_id=wrong.id, quantity=4)
    service.update_log(db, job, part_id=right.id)

    assert job.part_id == right.id
    assert job.quantity == 4          # unchanged: only the part was corrected


def test_un_filing_clears_the_count_too(db, printer):
    part = Part(name="Bracket")
    db.add(part)
    db.commit()
    job = unmatched(db, printer)
    service.update_log(db, job, part_id=part.id, quantity=4)

    service.update_log(db, job, clear_part=True)

    assert job.part_id is None
    # Otherwise 4 objects of nothing survive in the fleet total, in no part row.
    assert job.quantity == 0


def test_the_other_log_fields_still_edit(db, printer):
    """Filament / material / note are unchanged by the part edit (#22, #31)."""
    job = unmatched(db, printer)
    service.update_log(db, job, filament_g=31.5, material="PETG", note=" x ")
    assert (job.filament_g, job.material, job.note) == (31.5, "PETG", "x")
    assert job.part_id is None and job.quantity == 0


# --- it counts ------------------------------------------------------------- #

def test_a_filed_print_starts_counting_toward_the_part(db, printer):
    job = unmatched(db, printer)
    assert stats_service.summary(db)["total_parts_produced"] == 0

    service.update_log(db, job, part_name="Tray clip", quantity=4)

    rows = {r["name"]: r for r in stats_service.part_stats(db)}
    assert rows["Tray clip"]["produced"] == 4
    assert stats_service.summary(db)["total_parts_produced"] == 4


# --- what it refuses ------------------------------------------------------- #

def test_a_queued_job_cannot_be_re_filed(db, printer):
    """It takes its part from the file it will print, and start_job would be the
    thing overwriting the edit."""
    job = Job(printer_id=printer.id, part_id=None, plate=1, quantity=1,
              remote_name="queued.3mf", status=QUEUED, position=0)
    db.add(job)
    db.commit()
    with pytest.raises(JobError, match="finished"):
        service.update_log(db, job, part_name="Tray clip")


@pytest.mark.parametrize("kwargs, message", [
    ({"part_id": 4242}, "Part not found"),
    ({"part_name": "x" * 121}, "too long"),
    ({"part_name": "Tray clip", "quantity": -1}, "Quantity"),
    ({"part_name": "Tray clip", "quantity": 10_001}, "Quantity"),
])
def test_rejects_nonsense(db, printer, kwargs, message):
    job = unmatched(db, printer)
    with pytest.raises(JobError, match=message):
        service.update_log(db, job, **kwargs)


def test_a_rejected_edit_creates_no_part(db, printer):
    job = unmatched(db, printer)
    with pytest.raises(JobError):
        service.update_log(db, job, part_name="Brand new", quantity=-1)
    assert db.query(Part).count() == 0


# --- the API surface ------------------------------------------------------- #

def test_api_files_a_print_and_labels_it(db, printer):
    job = unmatched(db, printer)
    out = jobs_router.api_update_log(
        job.id, JobLogUpdate(part_name="Tray clip", quantity=3), db)

    assert out.part_name == "Tray clip"
    assert out.quantity == 3


def test_api_un_files_a_print(db, printer):
    job = unmatched(db, printer)
    jobs_router.api_update_log(job.id, JobLogUpdate(part_name="Tray clip"), db)
    out = jobs_router.api_update_log(job.id, JobLogUpdate(clear_part=True), db)

    assert out.part_id is None
    assert out.quantity == 0


def test_api_rejects_a_bad_edit_with_a_400(db, printer):
    job = unmatched(db, printer)
    with pytest.raises(HTTPException) as exc:
        jobs_router.api_update_log(job.id, JobLogUpdate(part_id=4242), db)
    assert exc.value.status_code == 400


def test_api_is_404_for_an_unknown_job(db):
    with pytest.raises(HTTPException) as exc:
        jobs_router.api_update_log(4242, JobLogUpdate(clear_part=True), db)
    assert exc.value.status_code == 404


def test_a_cancelled_print_can_still_be_labelled(db, printer):
    """Useful for "this was the bracket run that failed" — it just never counts."""
    job = unmatched(db, printer, status=CANCELLED)
    service.update_log(db, job, part_name="Bracket", quantity=5)
    assert db.get(Part, job.part_id).name == "Bracket"
    assert job.quantity == 0
