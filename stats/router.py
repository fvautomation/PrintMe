from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from auth.permissions import require_viewer
from core.database import get_db
from core.templates import templates
from printers import service as printer_service
from printers.manager import manager
from stats import service

router = APIRouter()

# Optional reporting window (#31). Omitted on both sides = all of time, which is
# what the page loads with; every endpoint parses it the same way so the tiles,
# the tables and the matrix can never describe different periods.
_Start = Query(None, description="Count prints that finished on/after this day.")
_End = Query(None, description="Count prints that finished on/before this day.")


def _window(start: date | None, end: date | None) -> tuple[date | None, date | None]:
    if start and end and end < start:
        raise HTTPException(400, "End date is before start date.")
    return start, end


@router.get("/stats", response_class=HTMLResponse, include_in_schema=False,
            dependencies=[Depends(require_viewer)])
def stats_page(request: Request):
    return templates.TemplateResponse(request, "stats.html", {})


@router.get("/api/stats/summary", dependencies=[Depends(require_viewer)])
def api_summary(start: date | None = _Start, end: date | None = _End,
                db: Session = Depends(get_db)):
    start, end = _window(start, end)
    s = service.summary(db, start, end)
    online = sum(
        1 for p in printer_service.list_printers(db)
        if (st := manager.status(p.id)) and st.online
    )
    s["printers_online"] = online
    return s


@router.get("/api/stats/printers", dependencies=[Depends(require_viewer)])
def api_printer_stats(start: date | None = _Start, end: date | None = _End,
                      db: Session = Depends(get_db)):
    start, end = _window(start, end)
    return service.printer_stats(db, start, end)


@router.get("/api/stats/parts", dependencies=[Depends(require_viewer)])
def api_part_stats(start: date | None = _Start, end: date | None = _End,
                   db: Session = Depends(get_db)):
    start, end = _window(start, end)
    return service.part_stats(db, start, end)


@router.get("/api/stats/matrix", dependencies=[Depends(require_viewer)])
def api_printer_part_matrix(start: date | None = _Start, end: date | None = _End,
                            db: Session = Depends(get_db)):
    """Parts produced (and hours spent) per part per printer (#31)."""
    start, end = _window(start, end)
    return service.printer_part_matrix(db, start, end)
