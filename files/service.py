"""File library + Part business logic. Framework-agnostic."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import uuid
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.config import settings
from files.models import Part, PrintFile
from files.schemas import FileUpdate, PartCreate, PartUpdate
from files.threemf import parse_3mf

logger = logging.getLogger(__name__)


# --- Parts ---
def list_parts(db: Session) -> list[Part]:
    return list(db.scalars(select(Part).order_by(Part.name)))


def get_part(db: Session, part_id: int) -> Part | None:
    return db.get(Part, part_id)


def get_part_by_name(db: Session, name: str) -> Part | None:
    return db.scalar(select(Part).where(Part.name == name))


def create_part(db: Session, data: PartCreate) -> Part:
    part = Part(name=data.name, number=data.number, description=data.description)
    db.add(part)
    db.commit()
    db.refresh(part)
    return part


def update_part(db: Session, part: Part, data: PartUpdate) -> Part:
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(part, field, value)
    db.commit()
    db.refresh(part)
    return part


def delete_part(db: Session, part: Part) -> None:
    db.delete(part)
    db.commit()


# --- Files ---
def list_files(db: Session) -> list[PrintFile]:
    return list(db.scalars(select(PrintFile).order_by(PrintFile.uploaded_at.desc())))


def get_file(db: Session, file_id: int) -> PrintFile | None:
    return db.get(PrintFile, file_id)


def stored_path(pf: PrintFile) -> Path:
    return settings.uploads_dir / pf.stored_name


def _plate_object_count(plates: list[dict], plate_index: int) -> int:
    for p in plates:
        if p.get("index") == plate_index:
            return int(p.get("object_count") or 1)
    return int(plates[0].get("object_count") or 1) if plates else 1


def save_upload(db: Session, original_filename: str, data: bytes) -> PrintFile:
    """Persist an uploaded .gcode.3mf, parse + verify it, store metadata."""
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    # The client-supplied filename becomes the printer's remote name, so it goes
    # through the same sanitizer as a rename rather than being trusted as-is.
    original_filename = normalize_filename(original_filename)
    sha = hashlib.sha256(data).hexdigest()

    # Dedupe: identical bytes already uploaded -> return the existing record.
    existing = db.scalar(select(PrintFile).where(PrintFile.sha256 == sha))
    if existing:
        logger.info("upload dedupe: %s matches file %s", original_filename, existing.id)
        return existing

    stored_name = f"{uuid.uuid4().hex}.gcode.3mf"
    dest = settings.uploads_dir / stored_name
    dest.write_bytes(data)

    pf = PrintFile(
        original_filename=original_filename,
        stored_name=stored_name,
        sha256=sha,
        size_bytes=len(data),
    )

    info = parse_3mf(data)
    if not info.ok:
        pf.verified = False
        pf.verify_error = info.error
    else:
        plates = [dataclasses.asdict(p) for p in info.plates]
        pf.verified = True
        pf.verify_error = None
        pf.plate_count = len(info.plates)
        pf.total_objects = info.total_objects
        pf.total_weight_g = round(info.total_weight_g, 2)
        pf.total_time_s = info.total_time_s
        pf.printer_model_id = info.printer_model_id
        pf.plates_json = json.dumps(plates)
        pf.selected_plate = info.plates[0].index
        pf.quantity_per_print = _plate_object_count(plates, pf.selected_plate)

    db.add(pf)
    db.commit()
    db.refresh(pf)
    return pf


def _sanitize_stem(stem: str) -> str:
    """Strip anything that must never reach the printer's FTP control channel.

    The stored name is reused verbatim as the remote filename in
    `STOR <remote_name>` (printers/ftp_client.upload), so an embedded CR/LF
    would inject a second FTP command and a path separator would escape the SD
    card root. Control characters go too — they have no place in a filename.
    """
    stem = stem.replace("\\", "/").split("/")[-1]
    stem = "".join(ch for ch in stem if ch.isprintable())
    return stem.strip(" .")


def normalize_filename(name: str) -> str:
    """Keep the .gcode.3mf suffix — it's reused verbatim as the printer's remote
    filename, and Bambu firmware needs the extension. Blank falls back to a stem."""
    name = name.strip()
    lower = name.lower()
    if lower.endswith(".gcode.3mf"):
        stem = name[: -len(".gcode.3mf")]
    elif lower.endswith(".3mf"):
        stem = name[: -len(".3mf")]
    else:
        stem = name
    stem = _sanitize_stem(stem) or "untitled"
    return f"{stem}.gcode.3mf"


def update_file(db: Session, pf: PrintFile, data: FileUpdate) -> PrintFile:
    payload = data.model_dump(exclude_unset=True)
    if "original_filename" in payload and payload["original_filename"] is not None:
        payload["original_filename"] = normalize_filename(payload["original_filename"])
    # If the plate changed and quantity wasn't explicitly set, recompute default.
    if "selected_plate" in payload and "quantity_per_print" not in payload and pf.plates_json:
        plates = json.loads(pf.plates_json)
        payload["quantity_per_print"] = _plate_object_count(plates, payload["selected_plate"])
    for field, value in payload.items():
        setattr(pf, field, value)
    db.commit()
    db.refresh(pf)
    return pf


class FileInUseError(Exception):
    """Raised when a file can't be deleted because a print is using it now."""


def delete_file(db: Session, pf: PrintFile) -> None:
    """Delete a file and its on-disk bytes.

    Jobs are the durable audit log (stats derive from them), so terminal jobs
    (success/failed/cancelled) keep their rows with file_id cleared to NULL —
    part_id + quantity are denormalized, so parts-produced totals survive. Any
    still-QUEUED jobs for this file are just pending intent and are removed. An
    ACTIVE (starting/printing) job blocks deletion (#17).
    """
    # Local import avoids a files<->jobs import cycle.
    from jobs.models import ACTIVE_STATES, QUEUED, Job

    jobs = list(db.scalars(select(Job).where(Job.file_id == pf.id)))
    if any(j.status in ACTIVE_STATES for j in jobs):
        raise FileInUseError(
            "This file is being printed right now — cancel the job first.")
    for job in jobs:
        if job.status == QUEUED:
            db.delete(job)          # pending intent for a now-deleted file
        else:
            job.file_id = None      # keep the history row; clear the reference

    # Flush the reference-clearing before deleting the parent: file_id is
    # ON DELETE RESTRICT and the check is per statement, so the UPDATE/DELETE on
    # jobs must reach SQLite ahead of the DELETE on print_files.
    db.flush()

    try:
        stored_path(pf).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("could not delete file bytes for %s: %r", pf.id, exc)
    db.delete(pf)
    db.commit()


def plates_detail(pf: PrintFile) -> list[dict]:
    return json.loads(pf.plates_json) if pf.plates_json else []
