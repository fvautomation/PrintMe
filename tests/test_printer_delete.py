"""Printer deletion vs. job history + stats.

Deleting a printer used to cascade-delete every job that referenced it, silently
wiping that printer's production history and the parts-produced totals stats
derive from it. Printers now follow the same contract as files (#17): terminal
jobs are kept with printer_id cleared, queued jobs are removed as pending
intent, and an active print blocks the delete. Uses in-memory SQLite so no live
printer is needed.
"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
import queue_requests.models  # noqa: F401
from files.models import Part, PrintFile
from jobs.models import CANCELLED, PRINTING, QUEUED, STARTING, SUCCESS, Job
from printers import service as printers_service
from printers.models import Printer
from printers.service import PrinterInUseError
from stats import service as stats_service


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})

    # The cascade/restrict behaviour under test is enforced by SQLite itself, so
    # the pragma has to be on — production sets it in core.database.
    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


def _printer(db, name="P1") -> Printer:
    p = Printer(name=name, ip_address="10.0.0.5", access_code="abc")
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


def _part_and_file(db) -> tuple[Part, PrintFile]:
    part = Part(name="Bracket")
    db.add(part)
    db.commit()
    pf = PrintFile(original_filename="b.gcode.3mf", stored_name="s.3mf",
                   sha256="b" * 64, size_bytes=1, verified=True,
                   part_id=part.id, total_weight_g=12.5, total_time_s=3600)
    db.add(pf)
    db.commit()
    db.refresh(part)
    db.refresh(pf)
    return part, pf


def _job(db, printer, pf, part, status, quantity=1) -> Job:
    j = Job(printer_id=printer.id if printer else None, file_id=pf.id,
            part_id=part.id, plate=1, quantity=quantity,
            remote_name=pf.original_filename, status=status)
    db.add(j)
    db.commit()
    db.refresh(j)
    return j


def test_terminal_jobs_survive_printer_delete(db):
    p = _printer(db)
    part, pf = _part_and_file(db)
    done = _job(db, p, pf, part, SUCCESS, quantity=4)

    printers_service.delete(db, p)

    kept = db.get(Job, done.id)
    assert kept is not None, "history job was deleted with its printer"
    assert kept.printer_id is None
    assert kept.quantity == 4 and kept.part_id == part.id


def test_parts_produced_survives_printer_delete(db):
    p = _printer(db)
    part, pf = _part_and_file(db)
    _job(db, p, pf, part, SUCCESS, quantity=4)
    _job(db, p, pf, part, SUCCESS, quantity=3)

    before = stats_service.summary(db)["total_parts_produced"]
    assert before == 7

    printers_service.delete(db, p)
    db.expire_all()

    assert stats_service.summary(db)["total_parts_produced"] == 7
    produced = {r["name"]: r["produced"] for r in stats_service.part_stats(db)}
    assert produced["Bracket"] == 7


def test_queued_jobs_removed_on_printer_delete(db):
    p = _printer(db)
    part, pf = _part_and_file(db)
    queued = _job(db, p, pf, part, QUEUED)

    printers_service.delete(db, p)

    assert db.get(Job, queued.id) is None, "queued job should not become backlog"


@pytest.mark.parametrize("status", [PRINTING, STARTING])
def test_active_job_blocks_printer_delete(db, status):
    p = _printer(db)
    part, pf = _part_and_file(db)
    _job(db, p, pf, part, status)

    with pytest.raises(PrinterInUseError):
        printers_service.delete(db, p)

    db.rollback()
    assert db.get(Printer, p.id) is not None


def test_cancelled_job_is_kept_as_history(db):
    p = _printer(db)
    part, pf = _part_and_file(db)
    j = _job(db, p, pf, part, CANCELLED)

    printers_service.delete(db, p)

    assert db.get(Job, j.id) is not None
    assert db.get(Job, j.id).printer_id is None


def test_summary_counts_backlog_and_detached_jobs(db):
    """summary() must aggregate over jobs, not sum per-printer rows."""
    p = _printer(db)
    part, pf = _part_and_file(db)
    _job(db, p, pf, part, SUCCESS, quantity=2)
    _job(db, None, pf, part, QUEUED)          # backlog: never had a printer

    printers_service.delete(db, p)
    db.expire_all()

    s = stats_service.summary(db)
    assert s["total_parts_produced"] == 2
    assert s["total_success"] == 1
    # 1 detached success + 1 backlog job still on the books.
    assert s["total_jobs"] == 2
    assert db.scalar(select(Job).where(Job.status == QUEUED)) is not None
