"""Part/queue request logic (#12). Framework-agnostic.

Approving a request bridges into the queue system: it creates the print job(s)
in the general backlog (or a chosen printer's queue), reusing jobs.service so
requests, bulk-add, and the general queue all share one code path.

Attachments (STEP/STL/Bambu project) live here too rather than in `files`: they
are un-sliced design files, not library revisions, and mixing them into the
print-file code path is exactly the mistake the separate table exists to stop.
"""
from __future__ import annotations

import hashlib
import logging
import uuid
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from core.config import settings
from files.models import Part, PrintFile
from jobs import service as jobs_service
from jobs.schemas import JobCreate
from queue_requests.models import (
    APPROVED,
    PENDING,
    REJECTED,
    PartRequest,
    RequestAttachment,
)
from queue_requests.schemas import ApproveRequest, RequestCreate

logger = logging.getLogger(__name__)

# What a requester may attach. Extensions, not content sniffing: none of these
# is executed or parsed by the app — the bytes are stored, handed back to staff
# on download, and opened in a slicer. The list is the *point* of the check, so
# an arbitrary upload endpoint doesn't fall out of the request inbox.
ALLOWED_EXTENSIONS: tuple[str, ...] = (".step", ".stp", ".stl", ".3mf")
# Per request. High enough for "here's the part and its two mating pieces",
# low enough that the inbox can't be used as a file dump.
MAX_ATTACHMENTS = 5

# A request's quantity is a raw part count — "I need 2500 clips" — not a number
# of prints (#42). It matches `jobs.service.MAX_MANUAL_QUANTITY`, so what can be
# asked for and what can be recorded as produced use the same ceiling.
MAX_REQUEST_QUANTITY = 10_000


class RequestError(Exception):
    """Expected request-operation failure (mapped to HTTP 4xx)."""


def get(db: Session, request_id: int) -> PartRequest | None:
    return db.get(PartRequest, request_id)


def list_requests(db: Session, status: str | None = None,
                  requester_id: int | None = None) -> list[PartRequest]:
    # Attachments come along: every row is serialised with them, so one extra
    # query beats one per request in the staff inbox.
    stmt = select(PartRequest).options(selectinload(PartRequest.attachments))
    if status is not None:
        stmt = stmt.where(PartRequest.status == status)
    if requester_id is not None:
        stmt = stmt.where(PartRequest.requester_id == requester_id)
    # Pending first, then most-recently created.
    stmt = stmt.order_by(
        (PartRequest.status != PENDING), PartRequest.created_at.desc()
    )
    return list(db.scalars(stmt))


def create_request(db: Session, requester_id: int | None,
                   data: RequestCreate) -> PartRequest:
    """Create a pending request.

    Every request has to say what it's for, in words: a part, or free text.
    Attachments don't satisfy that and can't — they're uploaded against a
    request id, so they don't exist yet at this point. An attachment-only
    submission therefore arrives with `part_text` set to the file's name, which
    the request form fills in (templates/requests.html). That keeps the inbox
    readable — "bracket.step ×2" — instead of showing a row with no subject.
    """
    if data.part_id is None and not (data.part_text and data.part_text.strip()):
        raise RequestError("Choose a part, describe it, or attach a file")
    if data.part_id is not None and not db.get(Part, data.part_id):
        raise RequestError("Part not found")
    if data.quantity < 1 or data.quantity > MAX_REQUEST_QUANTITY:
        raise RequestError(
            f"Quantity must be between 1 and {MAX_REQUEST_QUANTITY:,}")
    req = PartRequest(
        requester_id=requester_id,
        part_id=data.part_id,
        part_text=(data.part_text or "").strip() or None,
        quantity=data.quantity,
        note=(data.note or "").strip() or None,
        status=PENDING,
    )
    db.add(req)
    db.commit()
    db.refresh(req)
    return req


def plate_runs(quantity: int, per_print: int, rounding: str = "up") -> int:
    """Whole plate runs covering `quantity` parts at `per_print` parts a plate.

    A plate is indivisible, so a request rarely divides evenly: 10 clips off a
    4-up plate is either 3 runs (12, two spare) or 2 runs (8, two short). Which
    one is a judgement about the part — spares are free on a clip and expensive
    on a 9-hour housing — so it's the approver's call, not a rule here.

    Never returns 0: approving a request has to queue *something*, so a request
    smaller than one plate is one plate however it's rounded.
    """
    per = max(1, per_print or 1)
    if rounding == "down":
        return max(1, quantity // per)
    return max(1, -(-quantity // per))


def approve(db: Session, req: PartRequest, decider_id: int,
            data: ApproveRequest) -> PartRequest:
    """Queue the print(s) that fill `req`.

    The request holds a part count; the queue holds plate runs. The conversion
    happens here, against the file actually being printed — the requester asked
    for 40 clips and has no idea the plate is 4-up. An explicit `copies` is
    taken as plate runs and overrides the conversion entirely.
    """
    if req.status != PENDING:
        raise RequestError(f"Request already {req.status}")
    pf = db.get(PrintFile, data.file_id)
    if not pf:
        raise RequestError("File not found")
    if not pf.verified:
        raise RequestError("That file failed verification; cannot queue it")
    per_print = max(1, pf.quantity_per_print or 1)
    if data.copies is not None:
        copies = data.copies
    else:
        # Capped rather than refused: a 10,000-part ask is legitimate, queueing
        # 10,000 rows at once isn't (jobs.service.MAX_COPIES). The shortfall is
        # spelled out in the decision note instead of silently vanishing.
        copies = min(plate_runs(req.quantity, per_print, data.rounding),
                     jobs_service.MAX_COPIES)
    try:
        jobs = jobs_service.create_jobs(db, JobCreate(
            printer_id=data.printer_id, file_id=data.file_id, copies=copies,
        ))
    except jobs_service.JobError as exc:
        raise RequestError(str(exc))

    where = "general queue" if data.printer_id is None else f"printer {data.printer_id}"
    req.status = APPROVED
    req.decided_by_id = decider_id
    req.decided_at = datetime.now()
    note = (data.note or "").strip()
    # Say what the runs actually produce whenever it isn't the number asked for,
    # so "approved" never quietly means "approved, 400 short".
    made = len(jobs) * per_print
    detail = ""
    if made != req.quantity:
        detail = f" That's {made} of the {req.quantity} requested."
    elif per_print > 1:
        detail = f" {made} parts at {per_print} per plate."
    # Name the file. "Queued 3× to the general queue" is not checkable by anyone:
    # the requester cannot see the library and the approver has already moved on,
    # so a print queued against the wrong file reads exactly like a right one
    # until it comes off the plate. The filename is the one thing that makes the
    # decision auditable from the request row itself.
    req.decision_note = (
        f"Queued {len(jobs)}× of {pf.original_filename} to the {where}.{detail}"
        + (f" {note}" if note else "")
    )
    db.commit()
    db.refresh(req)
    logger.info("request %s: approved by user %s -> %s job(s)",
                req.id, decider_id, len(jobs))
    return req


def reject(db: Session, req: PartRequest, decider_id: int,
           note: str | None) -> PartRequest:
    if req.status != PENDING:
        raise RequestError(f"Request already {req.status}")
    req.status = REJECTED
    req.decided_by_id = decider_id
    req.decided_at = datetime.now()
    req.decision_note = (note or "").strip() or None
    db.commit()
    db.refresh(req)
    logger.info("request %s: rejected by user %s", req.id, decider_id)
    return req


def delete_request(db: Session, req: PartRequest) -> None:
    """Delete a request and any design files attached to it.

    The rows go with the cascade; the bytes don't, so they're unlinked here.
    Disk first: a file left behind after a successful delete is invisible
    litter, while a deleted file whose row survived would render as a broken
    download forever.
    """
    for att in list(req.attachments):
        _unlink(att)
    db.delete(req)
    db.commit()


# --- Attachments (STEP / STL / Bambu project) ---
def _extension(filename: str) -> str:
    """The allowlisted extension `filename` ends with, or "" if none does."""
    lower = filename.lower().strip()
    for ext in ALLOWED_EXTENSIONS:
        if lower.endswith(ext):
            return ext
    return ""


def _display_name(filename: str) -> str:
    """A safe version of the uploader's filename, kept for display + download.

    Path separators and non-printables are stripped: this string is echoed in a
    `Content-Disposition` header and rendered into the staff inbox, and it comes
    from the least-privileged role in the app. The extension is re-appended from
    the allowlist match rather than trusted, so the stored copy and the
    downloaded copy always agree about what kind of file this is.
    """
    ext = _extension(filename)
    stem = filename[: -len(ext)] if ext else filename
    stem = stem.replace("\\", "/").split("/")[-1]
    stem = "".join(ch for ch in stem if ch.isprintable() and ch not in '"')
    stem = stem.strip(" .")[:120] or "attachment"
    return f"{stem}{ext}"


def attachment_path(att: RequestAttachment) -> Path:
    return settings.request_uploads_dir / att.stored_name


def _unlink(att: RequestAttachment) -> None:
    try:
        attachment_path(att).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("could not delete attachment bytes for %s: %r", att.id, exc)


def get_attachment(db: Session, attachment_id: int) -> RequestAttachment | None:
    return db.get(RequestAttachment, attachment_id)


def save_attachment(db: Session, req: PartRequest, filename: str,
                    data: bytes) -> RequestAttachment:
    """Store a design file against `req`.

    Rejects anything outside `ALLOWED_EXTENSIONS`, an empty file, and more than
    `MAX_ATTACHMENTS` per request. Re-uploading identical bytes returns the row
    that's already there instead of a duplicate — a double-click on the file
    picker shouldn't produce the same STL twice in the staff inbox.
    """
    ext = _extension(filename or "")
    if not ext:
        raise RequestError(
            "Attach a STEP, STL or 3MF project file "
            f"({', '.join(ALLOWED_EXTENSIONS)})")
    if not data:
        raise RequestError("That file is empty")
    if len(req.attachments) >= MAX_ATTACHMENTS:
        raise RequestError(f"A request can hold at most {MAX_ATTACHMENTS} files")

    sha = hashlib.sha256(data).hexdigest()
    for existing in req.attachments:
        if existing.sha256 == sha:
            logger.info("request %s: attachment dedupe, %s matches %s",
                        req.id, filename, existing.id)
            return existing

    settings.request_uploads_dir.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4().hex}{ext}"
    (settings.request_uploads_dir / stored_name).write_bytes(data)

    att = RequestAttachment(
        request_id=req.id,
        original_filename=_display_name(filename),
        stored_name=stored_name,
        sha256=sha,
        size_bytes=len(data),
    )
    db.add(att)
    db.commit()
    db.refresh(att)
    logger.info("request %s: attached %s (%s bytes)",
                req.id, att.original_filename, att.size_bytes)
    return att


def delete_attachment(db: Session, att: RequestAttachment) -> None:
    _unlink(att)
    db.delete(att)
    db.commit()
