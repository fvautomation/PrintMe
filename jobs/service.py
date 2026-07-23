"""Job queue + lifecycle logic. Framework-agnostic.

Prints are ALWAYS started by an explicit user command; the queue only records
what a printer should print next and can be freely reordered. Completion is
detected by the JobMonitor from the printer's gcode_state.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from files.models import PrintFile
from files.service import stored_path
from jobs.models import (
    ACTIVE_STATES,
    CANCELLED,
    FAILED,
    PRINTING,
    QUEUED,
    STARTING,
    SUCCESS,
    Job,
)
from jobs.schemas import JobCreate
from printers.ftp_client import upload as ftp_upload
from printers.manager import manager
from printers.models import Printer

logger = logging.getLogger(__name__)


class JobError(Exception):
    """Raised for expected job-operation failures (mapped to HTTP 4xx/409)."""


# --- queries ---
def list_jobs(db: Session, printer_id: int | None = None,
              status: str | None = None, limit: int = 200) -> list[Job]:
    stmt = select(Job)
    if printer_id is not None:
        stmt = stmt.where(Job.printer_id == printer_id)
    if status is not None:
        stmt = stmt.where(Job.status == status)
    stmt = stmt.order_by(Job.created_at.desc()).limit(limit)
    return list(db.scalars(stmt))


def get(db: Session, job_id: int) -> Job | None:
    return db.get(Job, job_id)


def queue_for_printer(db: Session, printer_id: int) -> list[Job]:
    return list(db.scalars(
        select(Job).where(Job.printer_id == printer_id, Job.status == QUEUED)
        .order_by(Job.position, Job.created_at)
    ))


def active_job_for_printer(db: Session, printer_id: int) -> Job | None:
    return db.scalar(
        select(Job).where(Job.printer_id == printer_id,
                          Job.status.in_(ACTIVE_STATES))
    )


# --- create / queue management ---
def create_job(db: Session, data: JobCreate) -> Job:
    pf = db.get(PrintFile, data.file_id)
    if not pf:
        raise JobError("File not found")
    if not pf.verified:
        raise JobError("File failed verification; cannot queue")
    if not db.get(Printer, data.printer_id):
        raise JobError("Printer not found")

    next_pos = (db.scalar(
        select(func.max(Job.position)).where(Job.printer_id == data.printer_id,
                                              Job.status == QUEUED)
    ) or 0) + 1

    job = Job(
        printer_id=data.printer_id,
        file_id=pf.id,
        part_id=pf.part_id,
        plate=data.plate or pf.selected_plate,
        quantity=data.quantity if data.quantity is not None else pf.quantity_per_print,
        use_ams=data.use_ams,
        remote_name=pf.original_filename,
        status=QUEUED,
        position=next_pos,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def reorder(db: Session, printer_id: int, job_ids: list[int]) -> None:
    jobs = {j.id: j for j in queue_for_printer(db, printer_id)}
    for pos, jid in enumerate(job_ids):
        if jid in jobs:
            jobs[jid].position = pos
    db.commit()


def delete_job(db: Session, job: Job) -> None:
    if job.status in ACTIVE_STATES:
        raise JobError("Cannot delete an active job; cancel it first")
    db.delete(job)
    db.commit()


# --- start / cancel (explicit user commands) ---
def _ams_mapping_for(pf: PrintFile, plate: int) -> list[int]:
    """Build the ams_mapping array from the selected plate's filaments.

    ams_mapping is indexed by the print's filament order; the value is the AMS
    tray index. Bambu's sliced filament `id` is 1-based per tray, so tray = id-1.
    Falls back to [0] when no filament info is available.
    """
    if not pf.plates_json:
        return [0]
    plates = json.loads(pf.plates_json)
    target = next((p for p in plates if p.get("index") == plate), plates[0] if plates else None)
    if not target:
        return [0]
    filaments = target.get("filaments") or []
    mapping = []
    for f in filaments:
        try:
            mapping.append(max(0, int(f.get("fid")) - 1))
        except (TypeError, ValueError):
            mapping.append(len(mapping))
    return mapping or [0]


def start_job(db: Session, job: Job) -> Job:
    if job.status != QUEUED:
        raise JobError(f"Job is '{job.status}', not queued")
    if active_job_for_printer(db, job.printer_id):
        raise JobError("Printer is busy with another job")

    printer = db.get(Printer, job.printer_id)
    pf = db.get(PrintFile, job.file_id)
    client = manager.get_client(job.printer_id)
    if client is None or not client.connected:
        raise JobError("Printer is not connected")

    # 0. Clear a lingering FAILED/error state so the printer will accept the job.
    status = manager.status(job.printer_id)
    if status and (status.gcode_state or "").upper() == "FAILED":
        logger.info("job %s: printer in FAILED state, sending clean_print_error",
                    job.id)
        client.clean_print_error()
        time.sleep(2.0)

    # 1. Transfer the file to the SD card (blocking).
    job.status = STARTING
    db.commit()
    try:
        ftp_upload(printer.ip_address, printer.access_code,
                   str(stored_path(pf)), job.remote_name)
    except Exception as exc:  # noqa: BLE001
        job.status = QUEUED  # revert so the user can retry
        db.commit()
        raise JobError(f"File transfer failed: {exc}")

    # 2. Send the MQTT start command.
    ams_mapping = _ams_mapping_for(pf, job.plate) if job.use_ams else [255]
    logger.info("job %s: start_print file=%s plate=%s use_ams=%s ams_mapping=%s",
                job.id, job.remote_name, job.plate, job.use_ams, ams_mapping)
    ok = client.start_print(
        job.remote_name, plate=job.plate, use_ams=job.use_ams,
        ams_mapping=ams_mapping,
        subtask_name=(pf.original_filename or "job")[:60],
    )
    if not ok:
        job.status = QUEUED
        db.commit()
        raise JobError("Printer rejected the start command")

    job.status = PRINTING
    job.started_at = datetime.now()
    job.seen_running = False
    db.commit()
    db.refresh(job)
    logger.info("job %s: started on printer %s (%s)", job.id, job.printer_id,
                job.remote_name)
    return job


def start_next(db: Session, printer_id: int) -> Job:
    queue = queue_for_printer(db, printer_id)
    if not queue:
        raise JobError("Queue is empty")
    return start_job(db, queue[0])


def cancel_job(db: Session, job: Job) -> Job:
    if job.status in (SUCCESS, FAILED, CANCELLED):
        raise JobError("Job already finished")
    if job.status in ACTIVE_STATES:
        client = manager.get_client(job.printer_id)
        if client:
            client.stop_print()
    job.status = CANCELLED
    job.ended_at = datetime.now()
    db.commit()
    db.refresh(job)
    return job


# --- completion (called by JobMonitor) ---
def mark_success(db: Session, job: Job) -> None:
    job.status = SUCCESS
    job.ended_at = datetime.now()
    db.commit()
    logger.info("job %s: SUCCESS (+%s to part %s)", job.id, job.quantity, job.part_id)


def mark_failed(db: Session, job: Job, error_code: str | None) -> None:
    job.status = FAILED
    job.error_code = error_code
    job.ended_at = datetime.now()
    db.commit()
    logger.info("job %s: FAILED (error %s)", job.id, error_code)
