from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from auth.permissions import require_operator, require_viewer
from core.config import settings
from core.database import get_db
from core.templates import templates
from files.models import Part, PrintFile
from jobs import service
from jobs.models import QUEUED, Job, effective_filament_g
from jobs.schemas import (
    AssignRequest,
    JobCreate,
    JobLogUpdate,
    JobRead,
    ManualPrintCreate,
    PartGuessRead,
    ReorderRequest,
    StartRequest,
)
from jobs.service import AmsMappingError, JobError
from printers.manager import manager
from printers.models import Printer

router = APIRouter()

_UNSET = object()


def _enrich(db: Session, job: Job, status=_UNSET) -> JobRead:
    out = JobRead.model_validate(job)
    printer = db.get(Printer, job.printer_id) if job.printer_id else None
    pf = db.get(PrintFile, job.file_id) if job.file_id else None
    part = db.get(Part, job.part_id) if job.part_id else None
    out.printer_name = printer.name if printer else None
    out.file_name = pf.original_filename if pf else None
    out.part_name = part.name if part else None
    # Log-book figures (#22): same filament rule stats uses, so the history row
    # and the totals can never disagree. None = unknown, not "zero grams".
    grams = effective_filament_g(job, pf)
    out.filament_used_g = round(grams, 1) if grams else None
    # What one run of this job's plate is expected to cost (#44). The queue shows
    # it so print order can be chosen on time and filament instead of on names.
    est = service.plate_estimate(pf, job.plate)
    out.estimated_time_s = est.time_s
    out.estimated_filament_g = round(est.weight_g, 1) if est.weight_g else None
    # What to *show* as the filament type: the hand-entered one if there is one
    # (#31), else whatever the print's own plate was sliced in, else the part's.
    # `material` stays the raw override so the edit round-trip is unambiguous.
    mats = est.materials or (part.materials if part else [])
    out.materials = mats
    out.material_label = job.material or (mats[0] if mats else None)
    if job.started_at and job.ended_at:
        out.duration_s = max(0, int((job.ended_at - job.started_at).total_seconds()))
    # Passive AMS preflight for queued AMS jobs assigned to a printer. `status`
    # may be supplied by the caller (cached per printer for list views).
    if job.status == QUEUED and job.use_ams and job.printer_id is not None:
        if status is _UNSET:
            status = manager.status(job.printer_id)
        out.ams_missing = service.ams_preflight(pf, job.plate, status)
    return out


# --- HTML page ---
@router.get("/jobs", response_class=HTMLResponse, include_in_schema=False,
            dependencies=[Depends(require_viewer)])
def jobs_page(request: Request):
    # The days-of-printing figure a queue's total is turned into (#52) rests on
    # one assumption, and it is a deployment's, not the page's — so it comes from
    # config rather than being a number in the JavaScript, and the page says what
    # it used.
    return templates.TemplateResponse(request, "jobs.html", {
        "queue_hours_per_day": settings.queue_print_hours_per_day,
    })


# --- API ---
@router.get("/api/jobs", response_model=list[JobRead],
            dependencies=[Depends(require_viewer)])
def api_list(printer_id: int | None = None, status: str | None = None,
             view: str | None = None, limit: int = 200,
             db: Session = Depends(get_db)):
    """Jobs, newest first.

    `view=open` returns every unfinished job with no limit — the queues are a
    work list and must be shown whole. `view=history` returns terminal rows
    only, capped by `limit`. Without `view` it is the old mixed list, which is
    what silently truncated the queue behind a big bulk add (#F09).
    """
    jobs = service.list_jobs(
        db, printer_id, status,
        limit=None if view == "open" else max(1, min(limit, 1000)),
        open_only=view == "open", history_only=view == "history")
    status_cache: dict[int | None, object] = {}

    def _status_for(pid: int | None):
        # pid may be None for backlog jobs (#13); manager.status() maps that to
        # None rather than a bogus "offline printer 0".
        if pid not in status_cache:
            status_cache[pid] = manager.status(pid)
        return status_cache[pid]

    return [_enrich(db, j, _status_for(j.printer_id)) for j in jobs]


@router.get("/api/jobs/backlog", response_model=list[JobRead],
            dependencies=[Depends(require_viewer)])
def api_backlog(db: Session = Depends(get_db)):
    """The general queue — jobs not yet assigned to a printer (#13)."""
    return [_enrich(db, j) for j in service.backlog(db)]


@router.post("/api/jobs", response_model=list[JobRead], status_code=201,
             dependencies=[Depends(require_operator)])
def api_create(data: JobCreate, db: Session = Depends(get_db)):
    """Queue 1+ jobs. printer_id omitted => general backlog; copies => bulk (#16)."""
    try:
        jobs = service.create_jobs(db, data)
    except JobError as exc:
        raise HTTPException(400, str(exc))
    return [_enrich(db, j) for j in jobs]


@router.post("/api/jobs/{job_id}/assign", response_model=JobRead,
             dependencies=[Depends(require_operator)])
def api_assign(job_id: int, req: AssignRequest, db: Session = Depends(get_db)):
    """Move a queued job between queues: onto a printer, or `printer_id: null`
    back to the general queue (#13, #43)."""
    job = service.get(db, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    try:
        job = service.move_to_queue(db, job, req.printer_id)
    except JobError as exc:
        raise HTTPException(409, str(exc))
    return _enrich(db, job)


@router.post("/api/jobs/manual", response_model=JobRead, status_code=201,
             dependencies=[Depends(require_operator)])
def api_log_past_print(data: ManualPrintCreate, db: Session = Depends(get_db)):
    """Log a print that already happened, so old production counts (#31)."""
    try:
        job = service.record_manual_print(
            db, printer_id=data.printer_id, printed_on=data.printed_on,
            quantity=data.quantity, part_id=data.part_id,
            part_name=data.part_name, filament_g=data.filament_g,
            minutes=data.minutes, material=data.material, status=data.status,
            note=data.note)
    except JobError as exc:
        raise HTTPException(400, str(exc))
    return _enrich(db, job)


@router.get("/api/jobs/manual/guess", response_model=PartGuessRead,
            dependencies=[Depends(require_operator)])
def api_manual_guess(part_id: int, quantity: int = 1,
                     db: Session = Depends(get_db)):
    """Filament / time / material to prefill for a past print of this part.

    The form asks for this rather than computing it in JavaScript, so the number
    shown and the number the API would fall back to are the same one.
    """
    if not db.get(Part, part_id):
        raise HTTPException(404, "Part not found")
    return PartGuessRead(**service.guess_for_part(db, part_id, quantity)._asdict())


@router.patch("/api/jobs/{job_id}", response_model=JobRead,
              dependencies=[Depends(require_operator)])
def api_update_log(job_id: int, req: JobLogUpdate, db: Session = Depends(get_db)):
    """Edit a print's log-book fields — filament, material, note (#22), the
    part/quantity a finished print is credited to (#35), and the printer, date,
    duration and outcome (#39)."""
    job = service.get(db, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    try:
        job = service.update_log(db, job, filament_g=req.filament_g,
                                 note=req.note,
                                 clear_filament=req.clear_filament,
                                 material=req.material,
                                 part_id=req.part_id,
                                 part_name=req.part_name,
                                 clear_part=req.clear_part,
                                 quantity=req.quantity,
                                 printer_id=req.printer_id,
                                 printed_on=req.printed_on,
                                 minutes=req.minutes,
                                 status=req.status)
    except JobError as exc:
        raise HTTPException(400, str(exc))
    return _enrich(db, job)


@router.get("/api/jobs/{job_id}", response_model=JobRead,
            dependencies=[Depends(require_viewer)])
def api_get(job_id: int, db: Session = Depends(get_db)):
    job = service.get(db, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    return _enrich(db, job)


def _ams_conflict(exc: AmsMappingError) -> HTTPException:
    # 409 with a structured detail so the UI can offer "Start anyway" (force).
    return HTTPException(409, {
        "message": str(exc),
        "code": "ams_unmatched",
        "missing": exc.missing,
        "forceable": True,
    })


@router.get("/api/jobs/{job_id}/ams", dependencies=[Depends(require_operator)])
def api_ams_plan(job_id: int, db: Session = Depends(get_db)):
    """Where this job's filaments would come from, and what else is loaded (#54).

    Drives the slot chooser: each of the plate's filaments with the tray
    auto-matching resolved for it, plus every tray the printer is reporting so
    another one can be named. Read live — a tray reloaded thirty seconds ago has
    to show up, or the choice is being made against yesterday's spools.
    """
    job = service.get(db, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    pf = db.get(PrintFile, job.file_id) if job.file_id else None
    status = manager.status(job.printer_id) if job.printer_id is not None else None
    plan = service.ams_plan(pf, job.plate, status)
    return {
        "job_id": job.id,
        "plate": job.plate,
        # False = this job prints off the external spool; there is nothing to
        # pick, and `start` refuses slots for it.
        "use_ams": job.use_ams,
        "online": bool(status and status.online),
        "filaments": [f._asdict() for f in plan.filaments],
        "trays": [t._asdict() for t in plan.trays],
    }


@router.post("/api/jobs/{job_id}/start", response_model=JobRead,
             dependencies=[Depends(require_operator)])
def api_start(job_id: int, force: bool = False, req: StartRequest | None = None,
              db: Session = Depends(get_db)):
    """Start a queued job. An optional body pins filaments to AMS trays (#54)."""
    job = service.get(db, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    try:
        job = service.start_job(db, job, force=force,
                                slots=req.slots if req else None)
    except AmsMappingError as exc:
        raise _ams_conflict(exc)
    except JobError as exc:
        raise HTTPException(409, str(exc))
    return _enrich(db, job)


@router.post("/api/printers/{printer_id}/start-next", response_model=JobRead,
             dependencies=[Depends(require_operator)])
def api_start_next(printer_id: int, force: bool = False,
                   db: Session = Depends(get_db)):
    try:
        job = service.start_next(db, printer_id, force=force)
    except AmsMappingError as exc:
        raise _ams_conflict(exc)
    except JobError as exc:
        raise HTTPException(409, str(exc))
    return _enrich(db, job)


@router.post("/api/jobs/{job_id}/cancel", response_model=JobRead,
             dependencies=[Depends(require_operator)])
def api_cancel(job_id: int, db: Session = Depends(get_db)):
    job = service.get(db, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    try:
        job = service.cancel_job(db, job)
    except JobError as exc:
        raise HTTPException(409, str(exc))
    return _enrich(db, job)


@router.delete("/api/jobs/{job_id}", status_code=204,
               dependencies=[Depends(require_operator)])
def api_delete(job_id: int, db: Session = Depends(get_db)):
    job = service.get(db, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    try:
        service.delete_job(db, job)
    except JobError as exc:
        raise HTTPException(409, str(exc))


@router.post("/api/printers/{printer_id}/queue/reorder",
             dependencies=[Depends(require_operator)])
def api_reorder(printer_id: int, req: ReorderRequest, db: Session = Depends(get_db)):
    service.reorder(db, printer_id, req.job_ids)
    return {"ok": True}


@router.post("/api/jobs/backlog/reorder", dependencies=[Depends(require_operator)])
def api_reorder_backlog(req: ReorderRequest, db: Session = Depends(get_db)):
    """Order the general queue (#53).

    Its own route rather than `printer_id=null` on the one above, because that
    path spells the printer into the URL. The backlog has always been *stored*
    in an order — `backlog()` sorts on `position`, `_next_position` numbers into
    it — there was simply no way to say what that order should be until dragging
    arrived, so the pile came out oldest-first whatever anyone wanted next.
    """
    service.reorder(db, None, req.job_ids)
    return {"ok": True}
