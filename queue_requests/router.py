from __future__ import annotations

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import FileResponse, HTMLResponse
from sqlalchemy.orm import Session

from auth.models import STAFF_ROLES, User
from auth.permissions import require_operator, require_requester
from core.config import settings
from core.database import get_db
from core.templates import templates
from files import geometry, threemf
# For the two serializers that shape an analysis payload: the approver's view of
# a sliced attachment has to be the same shape as the Files page's (#47/#48), and
# duplicating them is how the two quietly stop matching.
from files import router as files_router
from files.models import Part
from files.schemas import FileRead
from queue_requests import service
from queue_requests.models import PENDING, PartRequest, RequestAttachment
from queue_requests.schemas import (
    ApproveRequest,
    AttachmentRead,
    RejectRequest,
    RequestCreate,
    RequestRead,
)
from queue_requests.service import RequestError

router = APIRouter()

# Same chunked read as files/router.py: an oversized upload is refused without
# the whole thing ever being held in memory.
_UPLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MiB


def _actor(request: Request) -> tuple[int | None, str]:
    """(user_id, role) for the current request, as resolved by AuthMiddleware."""
    return getattr(request.state, "user_id", None), \
        getattr(request.state, "role", "") or ""


def _is_staff(role: str) -> bool:
    return role in STAFF_ROLES


def _require_own_or_staff(req: PartRequest, user_id: int | None, role: str) -> None:
    """403 unless the caller is staff or the request's own author.

    `/api/requests` already hides other people's requests from a requester, but
    every by-id route has to re-check: the id is guessable, and an attachment
    download hands back a file someone else uploaded.
    """
    if not _is_staff(role) and req.requester_id != user_id:
        raise HTTPException(403, "That isn't your request")


def _require_editable(req: PartRequest, user_id: int | None, role: str) -> None:
    """As above, plus: a requester may only change a request still pending.

    Once staff have decided, the attachments are the evidence behind that
    decision — the requester can still read them, but not swap them out.
    """
    _require_own_or_staff(req, user_id, role)
    if not _is_staff(role) and req.status != PENDING:
        raise HTTPException(409, f"This request was already {req.status}")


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
def api_delete(request_id: int, request: Request, confirm_queued: bool = False,
               db: Session = Depends(get_db)):
    req = service.get(db, request_id)
    if not req:
        raise HTTPException(404, "Request not found")
    user_id, role = _actor(request)
    # Staff can delete any; a requester may withdraw only their own pending one.
    if not _is_staff(role):
        if req.requester_id != user_id or req.status != PENDING:
            raise HTTPException(403, "You can only withdraw your own pending request")
    # Deleting an approved request leaves its prints in the queue but destroys
    # the note saying why they are there, and nothing on the queue would show
    # the loss (#F29). Say so once and let the caller mean it.
    queued = service.queued_for_request(db, req)
    if queued and not confirm_queued:
        raise HTTPException(409, {
            "message": f"{queued} print{'s' if queued != 1 else ''} approved for "
                       "this request are still queued. Deleting it leaves them "
                       "on the queue with nothing recording what they are for.",
            "code": "request_has_queued_jobs",
            "queued": queued,
            "confirmable": True,
        })
    service.delete_request(db, req)


# --- Attachments: the design file a requester already has ---
# Every route here is `require_requester` — attaching what you want printed is
# part of asking for it — and then narrowed per-request by the helpers above.
def _load(db: Session, request_id: int, attachment_id: int
          ) -> tuple[PartRequest, RequestAttachment]:
    """The request and one of *its* attachments, or 404.

    The parent id is checked, not just used for routing: without it, anyone who
    owns request 5 could read attachment 99 by asking for
    `/api/requests/5/attachments/99`.
    """
    req = service.get(db, request_id)
    if not req:
        raise HTTPException(404, "Request not found")
    att = service.get_attachment(db, attachment_id)
    if not att or att.request_id != req.id:
        raise HTTPException(404, "Attachment not found")
    return req, att


@router.post("/api/requests/{request_id}/attachments",
             response_model=AttachmentRead, status_code=201,
             dependencies=[Depends(require_requester)])
async def api_add_attachment(request_id: int, request: Request,
                             file: UploadFile = File(...),
                             db: Session = Depends(get_db)):
    req = service.get(db, request_id)
    if not req:
        raise HTTPException(404, "Request not found")
    user_id, role = _actor(request)
    _require_editable(req, user_id, role)

    max_bytes = settings.max_upload_mb * 1024 * 1024
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_UPLOAD_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                413, f"File exceeds the {settings.max_upload_mb} MB upload limit")
        chunks.append(chunk)

    try:
        return service.save_attachment(db, req, file.filename or "",
                                       b"".join(chunks))
    except RequestError as exc:
        raise HTTPException(400, str(exc))


@router.get("/api/requests/{request_id}/attachments/{attachment_id}",
            dependencies=[Depends(require_requester)])
def api_download_attachment(request_id: int, attachment_id: int, request: Request,
                            db: Session = Depends(get_db)):
    """Hand the original bytes back — this is how staff get the file into a slicer."""
    req, att = _load(db, request_id, attachment_id)
    user_id, role = _actor(request)
    _require_own_or_staff(req, user_id, role)
    path = service.attachment_path(att)
    if not path.exists():
        raise HTTPException(404, "That file is no longer on disk")
    # octet-stream + attachment: never let a browser try to render an upload
    # from the least-privileged role inline. `original_filename` is sanitized on
    # the way in (service._display_name), including the quote character.
    return FileResponse(path, media_type="application/octet-stream",
                        filename=att.original_filename)


@router.get("/api/requests/{request_id}/attachments/{attachment_id}/analysis",
            dependencies=[Depends(require_operator)])
def api_analyse_attachment(request_id: int, attachment_id: int,
                           db: Session = Depends(get_db)):
    """What can be worked out about an attached design file (#48).

    An approver has to decide priority and placement from a STEP or an STL, and
    the request itself says nothing about the object — so measure it: a bounding
    box in millimetres, and which printer models that fits. Staff only: this
    reads bytes off disk and takes as long as the file is big, and it is the
    approver's question.

    A *sliced* 3mf is a different case and gets the full treatment — it carries
    print time, filament and the whole slicer profile, exactly like a library
    file does on the Files page (#47).
    """
    _, att = _load(db, request_id, attachment_id)
    path = service.attachment_path(att)
    if not path.exists():
        raise HTTPException(404, "That file is no longer on disk")

    out: dict = {"attachment_id": att.id, "name": att.original_filename,
                 "kind": att.kind, "size_bytes": att.size_bytes,
                 "slice_report": None}
    m = geometry.measure_path(path, att.original_filename)
    out["measurement"] = {
        "ok": m.ok, "error": m.error, "kind": m.kind,
        "size_mm": m.size_mm, "longest_mm": m.longest_mm,
        "triangles": m.triangles, "objects": m.objects, "units": m.units,
        "approximate": m.approximate, "sliced": m.sliced,
        "fits": files_router._fit_verdicts(m.size_mm),
    }
    if m.sliced:
        report = threemf.analyze(path)
        out["slice_report"] = {
            "ok": report.ok, "error": report.error,
            "printer_model_id": report.printer_model_id,
            "plate_indexes": report.plate_indexes,
            "plate": files_router._plate_facts(report.plate),
        }
    return out


@router.post("/api/requests/{request_id}/attachments/{attachment_id}/promote",
             response_model=FileRead, status_code=201,
             dependencies=[Depends(require_operator)])
def api_promote_attachment(request_id: int, attachment_id: int,
                           db: Session = Depends(get_db)):
    """Copy an already-sliced attachment into the file library (#60).

    Staff only, and an approver's decision rather than an automatic one: a
    requester attaching a `.gcode.3mf` should not be able to put a printable
    revision in the library on their own, and the person answering for the print
    is the one clicking this. The response is a `FileRead` so the approve dialog
    can select the new file without reloading the page.

    201 even when the bytes were already in the library: `save_upload` dedupes on
    sha256, and "you already have this" is not a failure the approver has to do
    anything about — the file they need is in the response either way.
    """
    req, att = _load(db, request_id, attachment_id)
    try:
        return service.promote_attachment(db, req, att)
    except RequestError as exc:
        raise HTTPException(400, str(exc))


@router.delete("/api/requests/{request_id}/attachments/{attachment_id}",
               status_code=204, dependencies=[Depends(require_requester)])
def api_delete_attachment(request_id: int, attachment_id: int, request: Request,
                          db: Session = Depends(get_db)):
    req, att = _load(db, request_id, attachment_id)
    user_id, role = _actor(request)
    _require_editable(req, user_id, role)
    service.delete_attachment(db, att)
