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
from collections.abc import AsyncIterator

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.orm import Session

from auth.permissions import require_viewer
from camera.manager import manager, mjpeg_stream_name, rtsp_source, stream_name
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
    # A disabled printer has no streams in go2rtc.yaml — camera.manager.sync()
    # filters on `enabled` when it writes the config — so the proxy would ask
    # for a stream that isn't there and the page would report "Live stream
    # dropped — close and reopen to retry", advice that can never work (#F17).
    # Say why up front instead.
    if not p.enabled:
        reason = f"{p.name} is disabled — enable it to use the camera"
    elif not has_rtsp:
        reason = f"{p.model} has no LAN RTSP stream"
    else:
        reason = None
    return {
        "available": reason is None and manager.is_running(),
        "stream": stream_name(printer_id),
        "mjpeg_stream": mjpeg_stream_name(printer_id),
        # Same-origin, session-authenticated stream — see the module docstring.
        # No go2rtc port in the browser.
        "url": f"/api/printers/{printer_id}/camera/stream.mjpeg",
        "reason": reason,
    }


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


@router.get("/api/printers/{printer_id}/camera/stream.mjpeg",
            dependencies=[Depends(require_viewer)])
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
