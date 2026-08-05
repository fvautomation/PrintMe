"""Camera endpoints.

Every frame the browser sees is proxied through this router, never fetched from
go2rtc directly. go2rtc's config embeds each printer's LAN access code in its
`rtsps://bblp:<code>@…` source URL and its API has no authentication, so
exposing that port to the network would hand out printer credentials to anyone
who can reach it. Keeping it on loopback and proxying here means camera access
rides the app's own session auth.
"""
from __future__ import annotations

import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.orm import Session

from auth.permissions import require_viewer
from camera.manager import manager, rtsp_source, stream_name
from core.database import get_db
from printers import service as printer_service

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/api/printers/{printer_id}/camera",
            dependencies=[Depends(require_viewer)])
def camera_info(printer_id: int, db: Session = Depends(get_db)):
    p = printer_service.get(db, printer_id)
    if not p:
        raise HTTPException(404, "Printer not found")
    has_rtsp = rtsp_source(p) is not None
    return {
        "available": has_rtsp and manager.is_running(),
        "stream": stream_name(printer_id),
        # Same-origin, session-authenticated stream — see the module docstring.
        "stream_url": f"/api/printers/{printer_id}/camera/stream",
        "reason": None if has_rtsp else f"{p.model} has no LAN RTSP stream",
    }


@router.get("/api/printers/{printer_id}/camera/stream",
            dependencies=[Depends(require_viewer)])
async def camera_stream(printer_id: int, db: Session = Depends(get_db)):
    """Proxy go2rtc's MJPEG stream behind this app's session auth.

    Streamed with StreamingResponse over an async generator per
    architecture.md's continuous-multipart pattern. The upstream response and
    client are closed when the client disconnects and the generator is torn
    down.
    """
    if not printer_service.get(db, printer_id):
        raise HTTPException(404, "Printer not found")
    if not manager.is_running():
        raise HTTPException(503, "Camera stream unavailable")

    client = httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=None))
    try:
        resp = await client.send(
            client.build_request("GET", manager.mjpeg_url(printer_id)),
            stream=True,
        )
    except httpx.HTTPError as exc:
        await client.aclose()
        logger.warning("printer %s: camera stream failed: %r", printer_id, exc)
        raise HTTPException(503, "Camera stream unavailable")
    if resp.status_code != 200:
        await resp.aclose()
        await client.aclose()
        raise HTTPException(503, "Camera stream unavailable")

    async def body():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(
        body(),
        media_type=resp.headers.get("content-type",
                                    "multipart/x-mixed-replace"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/printers/{printer_id}/camera/snapshot",
            dependencies=[Depends(require_viewer)])
def camera_snapshot(printer_id: int, db: Session = Depends(get_db)):
    if not printer_service.get(db, printer_id):
        raise HTTPException(404, "Printer not found")
    jpeg = manager.snapshot(printer_id)
    if jpeg is None:
        raise HTTPException(503, "Camera frame unavailable")
    return Response(jpeg, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})
