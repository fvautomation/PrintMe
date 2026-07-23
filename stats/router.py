from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from core.database import get_db
from core.templates import templates
from printers import service as printer_service
from printers.manager import manager
from stats import service

router = APIRouter()


@router.get("/stats", response_class=HTMLResponse, include_in_schema=False)
def stats_page(request: Request):
    return templates.TemplateResponse(request, "stats.html", {})


@router.get("/api/stats/summary")
def api_summary(db: Session = Depends(get_db)):
    s = service.summary(db)
    online = sum(
        1 for p in printer_service.list_printers(db)
        if (st := manager.status(p.id)) and st.online
    )
    s["printers_online"] = online
    return s


@router.get("/api/stats/printers")
def api_printer_stats(db: Session = Depends(get_db)):
    return service.printer_stats(db)


@router.get("/api/stats/parts")
def api_part_stats(db: Session = Depends(get_db)):
    return service.part_stats(db)
