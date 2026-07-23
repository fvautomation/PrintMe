"""Part/queue request logic (#12). Framework-agnostic.

Approving a request bridges into the queue system: it creates the print job(s)
in the general backlog (or a chosen printer's queue), reusing jobs.service so
requests, bulk-add, and the general queue all share one code path.
"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from files.models import Part, PrintFile
from jobs import service as jobs_service
from jobs.schemas import JobCreate
from queue_requests.models import APPROVED, PENDING, REJECTED, PartRequest
from queue_requests.schemas import ApproveRequest, RequestCreate

logger = logging.getLogger(__name__)


class RequestError(Exception):
    """Expected request-operation failure (mapped to HTTP 4xx)."""


def get(db: Session, request_id: int) -> PartRequest | None:
    return db.get(PartRequest, request_id)


def list_requests(db: Session, status: str | None = None,
                  requester_id: int | None = None) -> list[PartRequest]:
    stmt = select(PartRequest)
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
    if data.part_id is None and not (data.part_text and data.part_text.strip()):
        raise RequestError("Choose a part or describe what you'd like printed")
    if data.part_id is not None and not db.get(Part, data.part_id):
        raise RequestError("Part not found")
    if data.quantity < 1 or data.quantity > 99:
        raise RequestError("Quantity must be between 1 and 99")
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


def approve(db: Session, req: PartRequest, decider_id: int,
            data: ApproveRequest) -> PartRequest:
    if req.status != PENDING:
        raise RequestError(f"Request already {req.status}")
    pf = db.get(PrintFile, data.file_id)
    if not pf:
        raise RequestError("File not found")
    if not pf.verified:
        raise RequestError("That file failed verification; cannot queue it")
    copies = data.copies if data.copies is not None else req.quantity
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
    req.decision_note = (
        f"Queued {len(jobs)}× to the {where}." + (f" {note}" if note else "")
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
    db.delete(req)
    db.commit()
