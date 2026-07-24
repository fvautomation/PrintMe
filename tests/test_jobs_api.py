"""Jobs router enrichment with unassigned / orphaned jobs (#21).

`GET /api/jobs` asked the PrinterManager for the status of every job's printer.
For a general-backlog job (`printer_id` NULL, #13) that meant `manager.status(None)`,
which built `PrinterStatus(printer_id=None)` and raised a pydantic ValidationError
-> 500. The jobs page then froze with an empty file list, so "Add to queue" did
nothing. Exercises the router helper directly (no MQTT, no HTTP).
"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from files.models import PrintFile
from jobs.models import QUEUED, SUCCESS, Job
from jobs.router import _enrich
from printers.manager import manager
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
def pf(db):
    f = PrintFile(original_filename="clip.gcode.3mf", stored_name="u1",
                  sha256="a" * 64, size_bytes=1, verified=True)
    db.add(f)
    db.commit()
    db.refresh(f)
    return f


def _job(db, **kw) -> Job:
    kw.setdefault("status", QUEUED)
    job = Job(plate=1, quantity=1, remote_name="clip.gcode.3mf", **kw)
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def test_manager_status_of_no_printer_is_none():
    """A missing printer id is 'no status', not an offline printer."""
    assert manager.status(None) is None


def test_manager_status_of_unknown_printer_is_offline():
    st = manager.status(4242)
    assert st is not None and st.printer_id == 4242 and st.online is False


def test_enrich_backlog_job(db, pf):
    """An unassigned AMS job must enrich without touching printer status."""
    job = _job(db, printer_id=None, file_id=pf.id, use_ams=True)
    out = _enrich(db, job, manager.status(job.printer_id))
    assert out.printer_id is None
    assert out.printer_name is None
    assert out.file_name == "clip.gcode.3mf"
    assert out.ams_missing is None      # no printer -> preflight doesn't apply


def test_enrich_job_with_deleted_file(db):
    """file_id is NULL after the source file is deleted (#17)."""
    printer = Printer(name="P1", model="H2D", ip_address="10.0.0.9",
                      access_code="x")
    db.add(printer)
    db.commit()
    job = _job(db, printer_id=printer.id, file_id=None, status=SUCCESS)

    out = _enrich(db, job, manager.status(job.printer_id))
    assert out.file_id is None
    assert out.file_name is None
    assert out.printer_name == "P1"
