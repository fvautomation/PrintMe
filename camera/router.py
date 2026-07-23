from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy.orm import Session

from camera.manager import manager, rtsp_source, stream_name
from core.config import settings
from core.database import get_db
from printers import service as printer_service

router = APIRouter()


@router.get("/api/printers/{printer_id}/camera")
def camera_info(printer_id: int, db: Session = Depends(get_db)):
    p = printer_service.get(db, printer_id)
    if not p:
        raise HTTPException(404, "Printer not found")
    has_rtsp = rtsp_source(p) is not None
    return {
        "available": has_rtsp and manager.is_running(),
        "stream": stream_name(printer_id),
        "port": settings.go2rtc_public_port,
        "reason": None if has_rtsp else f"{p.model} has no LAN RTSP stream",
    }


@router.get("/api/printers/{printer_id}/camera/snapshot")
def camera_snapshot(printer_id: int, db: Session = Depends(get_db)):
    if not printer_service.get(db, printer_id):
        raise HTTPException(404, "Printer not found")
    jpeg = manager.snapshot(printer_id)
    if jpeg is None:
        raise HTTPException(503, "Camera frame unavailable")
    return Response(jpeg, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})
