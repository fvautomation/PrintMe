from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from auth import oauth, service
from auth.models import REQUESTER
from core.database import get_db
from core.templates import templates

logger = logging.getLogger(__name__)

router = APIRouter()


def _post_login_redirect(role: str) -> str:
    """Requesters land on the requests page; staff on the dashboard."""
    return "/requests" if role == REQUESTER else "/"


def _start_session(request: Request, user) -> None:
    request.session["user_id"] = user.id
    request.session["username"] = user.username
    request.session["role"] = user.role


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: str | None = None):
    return templates.TemplateResponse(
        request, "login.html",
        {"error": error, "ms_enabled": oauth.microsoft_configured()},
    )


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    user = service.authenticate(db, username, password)
    if not user:
        return templates.TemplateResponse(
            request, "login.html",
            {"error": "Invalid username or password",
             "ms_enabled": oauth.microsoft_configured()},
            status_code=401,
        )
    _start_session(request, user)
    return RedirectResponse(url=_post_login_redirect(user.role), status_code=302)


@router.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=302)


# --- Microsoft (Entra ID) OAuth — inert until configured (#12) ---
@router.get("/login/microsoft", name="microsoft_login")
async def microsoft_login(request: Request):
    if not oauth.microsoft_configured():
        return RedirectResponse(url="/login?error=Microsoft+login+is+not+configured",
                                status_code=302)
    from core.config import settings
    redirect_uri = settings.ms_redirect_uri or str(
        request.url_for("microsoft_callback"))
    return await oauth.authorize_redirect(request, redirect_uri)


@router.get("/auth/microsoft/callback", name="microsoft_callback")
async def microsoft_callback(request: Request, db: Session = Depends(get_db)):
    if not oauth.microsoft_configured():
        return RedirectResponse(url="/login", status_code=302)
    try:
        claims = await oauth.fetch_claims(request)
    except Exception as exc:  # noqa: BLE001 - surface any OAuth failure on the login page
        logger.warning("Microsoft OAuth callback failed: %r", exc)
        return RedirectResponse(url="/login?error=Microsoft+sign-in+failed",
                                status_code=302)
    sub = claims.get("sub") or ""
    email = claims.get("email") or claims.get("preferred_username")
    name = claims.get("name")
    user = service.upsert_oauth_user(db, sub=sub, email=email, name=name)
    _start_session(request, user)
    return RedirectResponse(url=_post_login_redirect(user.role), status_code=302)
