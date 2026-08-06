from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from sqlalchemy.orm import Session

from auth.permissions import require_admin, require_requester
from core.config import settings
from core.database import get_db
from core.templates import templates
from logs import service
from logs.capture import capture, record_client_error
from logs.schemas import ClientErrorCreate, LogEntryRead
from logs.service import LogQueryError

router = APIRouter()

_Level = Query("WARNING", description="Minimum level: DEBUG..CRITICAL, or blank for all.")
_Source = Query(None, description="server | client. Omit for both.")
_Search = Query(None, max_length=200, description="Substring of message, logger, path or traceback.")
_Hours = Query(None, ge=1, le=24 * 90, description="Only entries last seen within this many hours.")
_Limit = Query(200, ge=1, le=1000)
_Offset = Query(0, ge=0)
_Lines = Query(200, ge=1, le=5000, description="Lines from the end of the rotating log file.")

# The writer thread is asynchronous by design (see logs/capture.py), so an error
# triggered a moment ago may still be in the queue when the page asks for it.
# Waiting a beat here is the difference between "reproduce it, refresh, see it"
# and "refresh twice".
_FLUSH_WAIT = 1.0


def _filters(min_level, source, search, hours) -> dict:
    since = datetime.now() - timedelta(hours=hours) if hours else None
    return {"min_level": min_level or None, "source": source,
            "search": search, "since": since}


# --- HTML page ---
@router.get("/logs", response_class=HTMLResponse, include_in_schema=False,
            dependencies=[Depends(require_admin)])
def logs_page(request: Request):
    return templates.TemplateResponse(request, "logs.html", {})


# --- Log API ---
# Admin-only throughout: entries carry tracebacks, file paths and other users'
# request paths. Reporting one (below) is open to every signed-in role, because
# the whole point is to hear about a page that broke for someone else.
@router.get("/api/logs", dependencies=[Depends(require_admin)])
def api_list(min_level: str = _Level, source: str | None = _Source,
             search: str | None = _Search, hours: int | None = _Hours,
             limit: int = _Limit, offset: int = _Offset,
             db: Session = Depends(get_db)):
    capture.flush(_FLUSH_WAIT)
    filters = _filters(min_level, source, search, hours)
    try:
        entries = service.list_entries(db, limit=limit, offset=offset, **filters)
    except LogQueryError as exc:
        raise HTTPException(400, str(exc))
    return {
        "entries": [LogEntryRead.model_validate(e) for e in entries],
        "counts_24h": service.level_counts(db,
                                          since=datetime.now() - timedelta(hours=24)),
        "total_rows": service.total_rows(db),
        "truncated": len(entries) == limit,
    }


@router.get("/api/logs/diagnostics", dependencies=[Depends(require_admin)])
def api_diagnostics(db: Session = Depends(get_db)):
    return service.diagnostics(db)


@router.get("/api/logs/file", dependencies=[Depends(require_admin)])
def api_log_file(lines: int = _Lines):
    """Tail of the rotating file — the copy that survives a broken database."""
    return service.tail_log_file(lines)


@router.get("/api/logs/export.txt", response_class=PlainTextResponse,
            include_in_schema=False, dependencies=[Depends(require_admin)])
def api_export(min_level: str = _Level, source: str | None = _Source,
               search: str | None = _Search, hours: int | None = _Hours,
               limit: int = Query(1000, ge=1, le=1000),
               db: Session = Depends(get_db)):
    capture.flush(_FLUSH_WAIT)
    try:
        entries = service.list_entries(db, limit=limit, **_filters(
            min_level, source, search, hours))
    except LogQueryError as exc:
        raise HTTPException(400, str(exc))
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return PlainTextResponse(
        service.entries_as_text(entries) or "(no entries matched)\n",
        headers={"Content-Disposition":
                 f'attachment; filename="printme-logs-{stamp}.txt"'})


@router.delete("/api/logs", dependencies=[Depends(require_admin)])
def api_clear(min_level: str | None = Query(None), db: Session = Depends(get_db)):
    try:
        deleted = service.clear(db, min_level=min_level)
    except LogQueryError as exc:
        raise HTTPException(400, str(exc))
    return {"deleted": deleted}


@router.post("/api/logs/client", status_code=202,
             dependencies=[Depends(require_requester)])
def api_report_client_error(data: ClientErrorCreate, request: Request):
    """Ingest a browser-side error.

    Returns 202 with `accepted` rather than an error when a report is dropped:
    the caller is an error handler in a page that has already gone wrong, and
    giving it a failing request to handle is how you get a loop.
    """
    if not settings.log_client_reports:
        return {"accepted": False, "reason": "disabled"}
    if not service.client_limiter.allow(settings.log_client_rate_per_min):
        return {"accepted": False, "reason": "rate-limited"}
    accepted = record_client_error(
        message=data.message,
        level=data.level,
        page=data.page,
        stack=data.stack,
        username=getattr(request.state, "username", None),
        user_agent=(request.headers.get("user-agent") or "")[:300] or None,
    )
    return {"accepted": accepted, "reason": None if accepted else "queue-full"}
