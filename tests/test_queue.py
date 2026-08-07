"""Queue service tests: general backlog, moving work between queues, bulk
copies, start guard (#13 / #15 / #16 / #43). Uses an isolated in-memory SQLite
so no live printer/MQTT is needed."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
# Import all models so their tables register on Base.metadata.
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from files.models import PrintFile
from jobs import service
from jobs.models import PRINTING, QUEUED
from jobs.schemas import JobCreate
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
def pf(db):
    f = PrintFile(original_filename="clip.gcode.3mf", stored_name="u1",
                  sha256="a" * 64, size_bytes=1, verified=True,
                  selected_plate=1, quantity_per_print=2)
    db.add(f)
    db.commit()
    db.refresh(f)
    return f


def test_create_into_general_backlog(db, pf):
    jobs = service.create_jobs(db, JobCreate(file_id=pf.id))  # no printer_id
    assert len(jobs) == 1
    assert jobs[0].printer_id is None
    assert jobs[0].status == QUEUED
    assert jobs[0].quantity == 2          # defaulted from the file
    assert service.backlog(db) == jobs


def test_bulk_copies_creates_n_sequential_positions(db, pf):
    jobs = service.create_jobs(db, JobCreate(file_id=pf.id, copies=3))
    assert len(jobs) == 3
    assert [j.position for j in jobs] == [1, 2, 3]
    assert len(service.backlog(db)) == 3


def test_copies_out_of_range_rejected(db, pf):
    with pytest.raises(JobError):
        service.create_jobs(db, JobCreate(file_id=pf.id, copies=0))
    with pytest.raises(JobError):
        service.create_jobs(db, JobCreate(file_id=pf.id,
                                          copies=service.MAX_COPIES + 1))


def test_assign_moves_from_backlog_to_printer_queue(db, pf, printer):
    job = service.create_job(db, JobCreate(file_id=pf.id))
    assert job.printer_id is None
    service.move_to_queue(db, job, printer.id)
    assert job.printer_id == printer.id
    assert job.position == 1
    assert service.backlog(db) == []
    assert service.queue_for_printer(db, printer.id) == [job]


def test_assign_appends_after_existing_printer_queue(db, pf, printer):
    service.create_jobs(db, JobCreate(file_id=pf.id, printer_id=printer.id, copies=2))
    backlog_job = service.create_job(db, JobCreate(file_id=pf.id))
    service.move_to_queue(db, backlog_job, printer.id)
    assert backlog_job.position == 3      # after the two already queued


def test_assign_to_missing_printer_rejected(db, pf):
    job = service.create_job(db, JobCreate(file_id=pf.id))
    with pytest.raises(JobError):
        service.move_to_queue(db, job, 999)


# --- moving the other way (#43) ---
def test_move_back_to_general_queue(db, pf, printer):
    job = service.create_job(db, JobCreate(file_id=pf.id, printer_id=printer.id))
    service.move_to_queue(db, job, None)
    assert job.printer_id is None
    assert service.queue_for_printer(db, printer.id) == []
    assert service.backlog(db) == [job]


def test_move_back_appends_after_existing_backlog(db, pf, printer):
    service.create_jobs(db, JobCreate(file_id=pf.id, copies=2))   # backlog
    job = service.create_job(db, JobCreate(file_id=pf.id, printer_id=printer.id))
    service.move_to_queue(db, job, None)
    assert job.position == 3
    assert [j.id for j in service.backlog(db)][-1] == job.id


def test_move_printer_to_printer_skips_the_backlog(db, pf, printer):
    other = Printer(name="P2", model="H2D", ip_address="10.0.0.10", access_code="y")
    db.add(other)
    db.commit()
    service.create_jobs(db, JobCreate(file_id=pf.id, printer_id=other.id, copies=2))
    job = service.create_job(db, JobCreate(file_id=pf.id, printer_id=printer.id))
    service.move_to_queue(db, job, other.id)
    assert job.printer_id == other.id
    assert job.position == 3              # appended to P2's queue
    assert service.backlog(db) == []
    assert service.queue_for_printer(db, printer.id) == []


def test_move_to_the_same_queue_does_not_reshuffle(db, pf, printer):
    a, b = service.create_jobs(db, JobCreate(file_id=pf.id, printer_id=printer.id,
                                             copies=2))
    service.move_to_queue(db, a, printer.id)
    assert [j.id for j in service.queue_for_printer(db, printer.id)] == [a.id, b.id]


def test_only_a_queued_job_can_be_moved(db, pf, printer):
    job = service.create_job(db, JobCreate(file_id=pf.id, printer_id=printer.id))
    job.status = PRINTING
    db.commit()
    with pytest.raises(JobError, match="not queued"):
        service.move_to_queue(db, job, None)


def test_start_unassigned_job_is_blocked(db, pf):
    job = service.create_job(db, JobCreate(file_id=pf.id))
    with pytest.raises(JobError, match="assign"):
        service.start_job(db, job)


def test_unverified_file_cannot_queue(db, printer):
    bad = PrintFile(original_filename="bad.3mf", stored_name="u2",
                    sha256="b" * 64, size_bytes=1, verified=False)
    db.add(bad)
    db.commit()
    with pytest.raises(JobError, match="verification"):
        service.create_jobs(db, JobCreate(file_id=bad.id))
