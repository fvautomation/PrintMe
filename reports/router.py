from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from sqlalchemy.orm import Session

from auth.permissions import require_viewer
from core.database import get_db
from core.templates import templates
from reports import service
from reports.service import ReportError

router = APIRouter()

# Shared query parameters — the page and the CSV export must report on exactly
# the same window, so they parse it the same way.
_Start = Query(None, description="First day of the window (YYYY-MM-DD).")
_End = Query(None, description="Last day, inclusive (YYYY-MM-DD).")
_Parts = Query(None, description="Repeatable. Omit for every part with production.")
_Bucket = Query(service.AUTO, description="day | week | month | auto")
_Unmatched = Query(False, description="Include prints with no matched part.")


def _window(start: date | None, end: date | None) -> tuple[date, date]:
    """Default to the last 30 days when the caller gives no window."""
    end = end or date.today()
    return (start or end - timedelta(days=29)), end


def _build(db: Session, start, end, part_ids, bucket, include_unmatched) -> dict:
    start, end = _window(start, end)
    try:
        return service.production_report(db, start, end, part_ids, bucket,
                                         include_unmatched)
    except ReportError as e:
        raise HTTPException(400, str(e))


@router.get("/reports", response_class=HTMLResponse, include_in_schema=False,
            dependencies=[Depends(require_viewer)])
def reports_page(request: Request):
    return templates.TemplateResponse(request, "reports.html", {})


@router.get("/api/reports/production", dependencies=[Depends(require_viewer)])
def api_production(
    start: date | None = _Start,
    end: date | None = _End,
    part_ids: list[int] | None = _Parts,
    bucket: str = _Bucket,
    include_unmatched: bool = _Unmatched,
    db: Session = Depends(get_db),
):
    return _build(db, start, end, part_ids, bucket, include_unmatched)


@router.get("/api/reports/production.csv", response_class=PlainTextResponse,
            dependencies=[Depends(require_viewer)],
            include_in_schema=False)
def api_production_csv(
    start: date | None = _Start,
    end: date | None = _End,
    part_ids: list[int] | None = _Parts,
    bucket: str = _Bucket,
    include_unmatched: bool = _Unmatched,
    db: Session = Depends(get_db),
):
    report = _build(db, start, end, part_ids, bucket, include_unmatched)
    return PlainTextResponse(
        service.report_csv(report),
        media_type="text/csv",
        headers={"Content-Disposition":
                 f'attachment; filename="printme-{report["start"]}-to-{report["end"]}.csv"'},
    )
