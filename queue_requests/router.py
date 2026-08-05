from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from auth.models import STAFF_ROLES, User
from auth.permissions import require_operator, require_requester
from core.database import get_db
from core.templates import templates
from files.models import Part
from queue_requests import service
from queue_requests.models import PENDING, PartRequest
from queue_requests.schemas import (
    ApproveRequest,
    RejectRequest,
    RequestCreate,
    RequestRead,
)
from queue_requests.service import RequestError

router = APIRouter()


def _actor(request: Request) -> tuple[int | None, str]:
    """(user_id, role) for the current request, as resolved by AuthMiddleware."""
    return getattr(request.state, "user_id", None), \
        getattr(request.state, "role", "") or ""


def _is_staff(role: str) -> bool:
    return role in STAFF_ROLES


def _enrich(db: Session, req: PartRequest) -> RequestRead:
    out = RequestRead.model_validate(req)
    if req.requester_id:
        u = db.get(User, req.requester_id)
        out.requester_name = u.username if u else None
    if req.decided_by_id:
        u = db.get(User, req.decided_by_id)
        out.decided_by_name = u.username if u else None
    part_label = req.part_text
    if req.part_id:
        part = db.get(Part, req.part_id)
        if part:
            out.part_name = part.name
            part_label = part.name
    out.label = f"{part_label or 'part'} ×{req.quantity}"
    return out


# --- HTML page ---
@router.get("/requests", response_class=HTMLResponse, include_in_schema=False,
            dependencies=[Depends(require_requester)])
def requests_page(request: Request):
    return templates.TemplateResponse(request, "requests.html", {})


# --- API ---
@router.get("/api/requests", response_model=list[RequestRead],
            dependencies=[Depends(require_requester)])
def api_list(request: Request, status: str | None = None,
             db: Session = Depends(get_db)):
    user_id, role = _actor(request)
    # Requesters only ever see their own requests.
    requester_id = None if _is_staff(role) else user_id
    reqs = service.list_requests(db, status=status, requester_id=requester_id)
    return [_enrich(db, r) for r in reqs]


@router.post("/api/requests", response_model=RequestRead, status_code=201,
             dependencies=[Depends(require_requester)])
def api_create(data: RequestCreate, request: Request,
               db: Session = Depends(get_db)):
    user_id, _ = _actor(request)
    try:
        req = service.create_request(db, user_id, data)
    except RequestError as exc:
        raise HTTPException(400, str(exc))
    return _enrich(db, req)


@router.post("/api/requests/{request_id}/approve", response_model=RequestRead,
             dependencies=[Depends(require_operator)])
def api_approve(request_id: int, data: ApproveRequest, request: Request,
                db: Session = Depends(get_db)):
    req = service.get(db, request_id)
    if not req:
        raise HTTPException(404, "Request not found")
    user_id, _ = _actor(request)
    try:
        req = service.approve(db, req, user_id, data)
    except RequestError as exc:
        raise HTTPException(409, str(exc))
    return _enrich(db, req)


@router.post("/api/requests/{request_id}/reject", response_model=RequestRead,
             dependencies=[Depends(require_operator)])
def api_reject(request_id: int, data: RejectRequest, request: Request,
               db: Session = Depends(get_db)):
    req = service.get(db, request_id)
    if not req:
        raise HTTPException(404, "Request not found")
    user_id, _ = _actor(request)
    try:
        req = service.reject(db, req, user_id, data.note)
    except RequestError as exc:
        raise HTTPException(409, str(exc))
    return _enrich(db, req)


@router.delete("/api/requests/{request_id}", status_code=204,
               dependencies=[Depends(require_requester)])
def api_delete(request_id: int, request: Request, db: Session = Depends(get_db)):
    req = service.get(db, request_id)
    if not req:
        raise HTTPException(404, "Request not found")
    user_id, role = _actor(request)
    # Staff can delete any; a requester may withdraw only their own pending one.
    if not _is_staff(role):
        if req.requester_id != user_id or req.status != PENDING:
            raise HTTPException(403, "You can only withdraw your own pending request")
    service.delete_request(db, req)
