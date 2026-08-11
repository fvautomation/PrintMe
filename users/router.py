from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from auth import service as auth_service
from auth.permissions import require_admin
from core.database import get_db
from core.templates import templates
from users import service
from users.schemas import (
    LinkOAuthRequest,
    PasswordReset,
    UserCreate,
    UserRead,
    UserUpdate,
)
from users.service import UserAdminError

router = APIRouter()


def _read(user) -> UserRead:
    out = UserRead.model_validate(user)
    out.auth_type = "entra" if user.oauth_sub else "local"
    return out


@router.get("/users", response_class=HTMLResponse, include_in_schema=False,
            dependencies=[Depends(require_admin)])
def users_page(request: Request):
    return templates.TemplateResponse(request, "users.html", {})


@router.get("/api/users", response_model=list[UserRead],
            dependencies=[Depends(require_admin)])
def api_list(db: Session = Depends(get_db)):
    return [_read(u) for u in service.list_users(db)]


@router.post("/api/users", response_model=UserRead, status_code=201,
             dependencies=[Depends(require_admin)])
def api_create(data: UserCreate, db: Session = Depends(get_db)):
    try:
        user = auth_service.create_user(db, data.username, data.password,
                                        role=data.role)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return _read(user)


@router.patch("/api/users/{user_id}", response_model=UserRead,
              dependencies=[Depends(require_admin)])
def api_update(user_id: int, data: UserUpdate, request: Request,
               db: Session = Depends(get_db)):
    user = service.get(db, user_id)
    if not user:
        raise HTTPException(404, "User not found")
    try:
        user = service.update_user(db, user, role=data.role,
                                   is_active=data.is_active,
                                   actor_id=request.state.user_id)
    except UserAdminError as exc:
        raise HTTPException(409, str(exc))
    return _read(user)


@router.post("/api/users/{user_id}/password", response_model=UserRead,
             dependencies=[Depends(require_admin)])
def api_set_password(user_id: int, data: PasswordReset,
                     db: Session = Depends(get_db)):
    """Reset a local account's password (#F28).

    Admin-only and no current-password check: this is the "an operator forgot
    theirs" path, not self-service. An admin who can already change roles and
    disable accounts can lock anyone out anyway, so requiring the old password
    would protect nothing and leave the app with no in-app remedy at all.
    """
    user = service.get(db, user_id)
    if not user:
        raise HTTPException(404, "User not found")
    try:
        user = service.set_password(db, user, data.password)
    except UserAdminError as exc:
        raise HTTPException(409, str(exc))
    return _read(user)


@router.post("/api/users/{user_id}/link-oauth", response_model=UserRead,
             dependencies=[Depends(require_admin)])
def api_link_oauth(user_id: int, data: LinkOAuthRequest, request: Request,
                   db: Session = Depends(get_db)):
    target = service.get(db, user_id)
    source = service.get(db, data.source_id)
    if not target or not source:
        raise HTTPException(404, "User not found")
    try:
        target = service.link_oauth_identity(db, target, source,
                                            actor_id=request.state.user_id)
    except UserAdminError as exc:
        raise HTTPException(409, str(exc))
    return _read(target)
