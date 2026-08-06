from __future__ import annotations

import logging
from collections.abc import AsyncIterator

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.orm import Session

from camera.manager import manager, mjpeg_stream_name, rtsp_source, stream_name
from core.database import get_db
from printers import service as printer_service

logger = logging.getLogger(__name__)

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
        "mjpeg_stream": mjpeg_stream_name(printer_id),
        # Same-origin path the live view plays — no go2rtc port in the browser.
        "url": f"/api/printers/{printer_id}/camera/stream.mjpeg",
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


@router.get("/api/printers/{printer_id}/camera/stream.mjpeg")
async def camera_stream(printer_id: int, db: Session = Depends(get_db)):
    """Live view (#26): go2rtc's MJPEG stream, proxied through our own origin.

    The page used to embed go2rtc's player straight from `:1984`, which only
    worked where that port was published and reachable. Proxying keeps the live
    view on the app's single port — and makes it a plain <img>, which is all a
    phone needs.

    The transcode runs only while this connection is open; the client
    disconnecting closes it (httpx tears the upstream response down when the
    generator is closed), so nobody watching costs nothing.
    """
    p = printer_service.get(db, printer_id)
    if not p:
        raise HTTPException(404, "Printer not found")
    if rtsp_source(p) is None:
        raise HTTPException(503, f"{p.model} has no LAN RTSP stream")
    if not manager.is_running():
        raise HTTPException(503, "Camera service is not running")

    client = httpx.AsyncClient(timeout=httpx.Timeout(15.0, read=None))
    try:
        req = client.build_request("GET", manager.mjpeg_url(printer_id))
        upstream = await client.send(req, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        logger.warning("camera stream for printer %s failed: %r", printer_id, exc)
        raise HTTPException(503, "Camera stream unavailable") from exc
    if upstream.status_code != 200:
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(503, "Camera stream unavailable")

    async def frames() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        except httpx.HTTPError as exc:      # printer/go2rtc dropped mid-stream
            logger.info("camera stream for printer %s ended: %r", printer_id, exc)
        finally:
            await upstream.aclose()
            await client.aclose()

    # Content-Type carries go2rtc's multipart boundary — pass it through verbatim.
    return StreamingResponse(
        frames(),
        media_type=upstream.headers.get("content-type",
                                        "multipart/x-mixed-replace; boundary=frame"),
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
