"""PrintMe — Bambu printer fleet manager.

Entry point + FastAPI app. Everything hangs off the `lifespan` async context
manager, which runs the ordered startup sequence described in architecture.md.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from auth import service as auth_service
from auth.middleware import AuthMiddleware
from auth.models import REQUESTER
from auth.permissions import ROLE_ORDER, require_viewer
from auth.router import router as auth_router
from auth.session import ClockTolerantSessionMiddleware
from camera.manager import manager as camera_manager
from camera.router import router as camera_router
from core.config import settings
from core.database import SessionLocal, run_migrations
from core.logging_config import configure_logging
from core.security_headers import SecurityHeadersMiddleware
from core.templates import templates
from core.version import version_info
from files.router import router as files_router
from jobs.monitor import monitor as job_monitor
from jobs.router import router as jobs_router
from logs.capture import capture as log_capture
from logs.context import RequestContextMiddleware
from logs.router import router as logs_router
from printers.manager import manager as printer_manager
from printers.router import router as printers_router
from queue_requests.router import router as requests_router
from reports.router import router as reports_router
from stats.router import router as stats_router
from users.router import router as users_router

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 1. Logging
    configure_logging()
    _v = version_info()
    logger.info("Starting PrintMe v%s (commit %s, built %s)...",
                _v["version"], _v["git_sha"], _v["build_time"])

    # 2. Storage directories
    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    settings.request_uploads_dir.mkdir(parents=True, exist_ok=True)
    _sync = next((m for m in ("OneDrive", "Dropbox", "Google Drive")
                  if m.lower() in str(settings.storage_dir.resolve()).lower()), None)
    if _sync:
        logger.warning("STORAGE_DIR is inside a %s-synced folder (%s) — cloud sync "
                       "can move/dehydrate files under the app and corrupt SQLite. "
                       "Move STORAGE_DIR to a local, non-synced path.",
                       _sync, settings.storage_dir)

    # 3. DB migrations
    run_migrations()
    # Only now does log_entries certainly exist: release the queued boot
    # records to the writer thread (see logs/capture.py).
    log_capture.db_ready()

    # 4/5. Seed default admin + built-in records
    with SessionLocal() as db:
        auth_service.seed_admin(db)

    # 7. Start background monitors + worker threads.
    printer_manager.start()   # per-printer MQTT clients
    job_monitor.start()       # watches gcode_state -> job success/fail
    camera_manager.start()    # go2rtc subprocess restreaming camera feeds
    # 8. Register event loop with background components — (added when needed)

    logger.info("PrintMe ready on %s:%s", settings.app_host, settings.app_port)
    yield

    # Shutdown — reverse dependency order.
    camera_manager.stop()
    job_monitor.stop()
    printer_manager.stop()
    logger.info("Shutting down PrintMe.")
    # Last: anything the components said on their way down is worth storing.
    log_capture.stop()


app = FastAPI(title="PrintMe", lifespan=lifespan)

# Middleware: last added is outermost (runs first).
# RequestContextMiddleware is added first, making it the innermost layer: it
# runs after AuthMiddleware has resolved who the caller is, so a stored log
# record can name the user and the request that produced it.
app.add_middleware(RequestContextMiddleware)
app.add_middleware(AuthMiddleware)  # enforce auth
app.add_middleware(
    ClockTolerantSessionMiddleware,   # populate request.session
    secret_key=settings.secret_key,
    max_age=settings.session_max_age,
    https_only=settings.session_https_only,
)
app.add_middleware(SecurityHeadersMiddleware)  # outer — stamps every response

app.mount("/static", StaticFiles(directory="static"), name="static")

# Routers (thin; delegate to services).
app.include_router(auth_router)
app.include_router(printers_router)
app.include_router(files_router)
app.include_router(jobs_router)
app.include_router(camera_router)
app.include_router(stats_router)
app.include_router(reports_router)
app.include_router(requests_router)
app.include_router(users_router)
app.include_router(logs_router)


@app.exception_handler(StarletteHTTPException)
async def auth_aware_http_exception_handler(request: Request,
                                            exc: StarletteHTTPException):
    """Turn an auth failure on a page into a redirect.

    APIs keep their JSON body so static/js/app.js error handling is unchanged.
    This is presentation only — the dependencies already refused the request.
    """
    is_page = not request.url.path.startswith("/api/")
    if is_page and exc.status_code == 401:
        return RedirectResponse("/login", status_code=302)
    if is_page and exc.status_code == 403:
        role = getattr(request.state, "role", None)
        if role not in ROLE_ORDER:
            # An unrecognised role is refused everywhere, including "/" — if
            # we sent it there like a known role it would 403 again and loop
            # (ERR_TOO_MANY_REDIRECTS). Clear the stale session and send it to
            # login instead.
            request.session.clear()
            return RedirectResponse("/login", status_code=302)
        # Send them to the most capable page their role can actually load.
        return RedirectResponse("/requests" if role == REQUESTER else "/",
                                status_code=302)
    return await http_exception_handler(request, exc)


@app.get("/health")
def health():
    return {"status": "ok", **version_info()}


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """Browsers fetch /favicon.ico from the root regardless of the <link> tags."""
    return FileResponse("static/favicon.ico", media_type="image/x-icon")


@app.get("/", response_class=HTMLResponse,
         dependencies=[Depends(require_viewer)])
def dashboard(request: Request):
    return templates.TemplateResponse(request, "dashboard.html", {})


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=settings.debug,
        log_config=None,
        # See core/config.py:forwarded_allow_ips. uvicorn's own default here
        # is "127.0.0.1", which is wrong once a reverse proxy in a Docker
        # bridge network sits in front of this process.
        forwarded_allow_ips=settings.forwarded_allow_ips,
    )
