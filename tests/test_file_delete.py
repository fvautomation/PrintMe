"""File deletion vs. job history (#17).

Deleting a file must succeed even when jobs reference it: terminal jobs are the
durable audit log and are kept (file_id cleared to NULL), queued jobs are pending
intent and removed, and an active print blocks the delete. Uses in-memory SQLite
so no live printer is needed.
"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from files import service as files_service
from files.models import PrintFile
from files.service import FileInUseError
from jobs.models import CANCELLED, FAILED, PRINTING, QUEUED, STARTING, SUCCESS, Job


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


def _file(db) -> PrintFile:
    f = PrintFile(original_filename="clip.gcode.3mf", stored_name="nope.3mf",
                  sha256="a" * 64, size_bytes=1, verified=True)
    db.add(f)
    db.commit()
    db.refresh(f)
    return f


def _job(db, pf, status, **kw) -> Job:
    j = Job(printer_id=None, file_id=pf.id, part_id=None, plate=1, quantity=1,
            use_ams=True, remote_name=pf.original_filename, status=status, **kw)
    db.add(j)
    db.commit()
    db.refresh(j)
    return j


@pytest.mark.parametrize("status", [SUCCESS, FAILED, CANCELLED])
def test_terminal_job_kept_with_file_id_cleared(db, status):
    pf = _file(db)
    job = _job(db, pf, status)
    files_service.delete_file(db, pf)
    assert db.get(PrintFile, pf.id) is None            # file gone
    kept = db.get(Job, job.id)
    assert kept is not None and kept.file_id is None    # history preserved
    assert kept.status == status


def test_queued_job_removed_with_file(db):
    pf = _file(db)
    job = _job(db, pf, QUEUED)
    files_service.delete_file(db, pf)
    assert db.get(Job, job.id) is None                  # pending intent dropped
    assert db.get(PrintFile, pf.id) is None


@pytest.mark.parametrize("status", [STARTING, PRINTING])
def test_active_job_blocks_delete(db, status):
    pf = _file(db)
    _job(db, pf, status)
    with pytest.raises(FileInUseError):
        files_service.delete_file(db, pf)
    assert db.get(PrintFile, pf.id) is not None         # file kept
