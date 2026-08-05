"""Printer CRUD — framework-agnostic DB logic."""
from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from printers.models import Printer
from printers.schemas import PrinterCreate, PrinterUpdate

logger = logging.getLogger(__name__)


def list_printers(db: Session) -> list[Printer]:
    return list(db.scalars(select(Printer).order_by(Printer.name)))


def get(db: Session, printer_id: int) -> Printer | None:
    return db.get(Printer, printer_id)


def get_by_name(db: Session, name: str) -> Printer | None:
    return db.scalar(select(Printer).where(Printer.name == name))


def create(db: Session, data: PrinterCreate) -> Printer:
    printer = Printer(
        name=data.name,
        model=data.model,
        ip_address=data.ip_address,
        access_code=data.access_code,
        serial=data.serial,
        enabled=data.enabled,
    )
    db.add(printer)
    db.commit()
    db.refresh(printer)
    return printer


def update(db: Session, printer: Printer, data: PrinterUpdate) -> Printer:
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(printer, field, value)
    db.commit()
    db.refresh(printer)
    return printer


class PrinterInUseError(Exception):
    """Raised when a printer can't be deleted because a print is running on it."""


def delete(db: Session, printer: Printer) -> None:
    """Delete a printer while preserving its job history.

    Jobs are the durable audit log that stats derive from (see stats/service.py),
    so retiring a printer must NOT take its production history with it. Mirrors
    files.service.delete_file:

      * an ACTIVE (starting/printing) job blocks the delete,
      * still-QUEUED jobs are just pending intent and are removed,
      * terminal jobs (success/failed/cancelled) keep their rows with
        printer_id cleared to NULL — part_id + quantity are denormalized onto
        the job, so parts-produced totals survive.

    Clearing the references first also means the FK's ON DELETE RESTRICT never
    fires; it stays as a safety net so a forgotten reference errors loudly
    instead of silently cascading the history away.
    """
    # Local import avoids a printers<->jobs import cycle.
    from jobs.models import ACTIVE_STATES, QUEUED, Job

    jobs = list(db.scalars(select(Job).where(Job.printer_id == printer.id)))
    if any(j.status in ACTIVE_STATES for j in jobs):
        raise PrinterInUseError(
            "This printer is running a job right now — cancel it first.")
    kept = 0
    for job in jobs:
        if job.status == QUEUED:
            db.delete(job)          # pending intent for a now-deleted printer
        else:
            job.printer_id = None   # keep the history row; clear the reference
            kept += 1

    # Flush the reference-clearing before deleting the parent rather than relying
    # on the unit of work to order the statements: RESTRICT is checked per
    # statement, so the UPDATE/DELETE on jobs must reach SQLite first.
    db.flush()
    db.delete(printer)
    db.commit()
    logger.info("printer %s deleted; %s history job(s) retained", printer.id, kept)
