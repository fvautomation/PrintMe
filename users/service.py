"""User administration. Framework-agnostic.

Guardrails live here rather than in the router so they hold for every caller,
including scripts.
"""
from __future__ import annotations

import logging

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from auth import service as auth_service
from auth.models import ADMIN, ROLES, User

logger = logging.getLogger(__name__)


class UserAdminError(Exception):
    """Expected user-administration failure (mapped to HTTP 409)."""


def list_users(db: Session) -> list[User]:
    return list(db.scalars(select(User).order_by(User.username)))


def get(db: Session, user_id: int) -> User | None:
    return db.get(User, user_id)


def _active_admin_count(db: Session) -> int:
    return db.scalar(
        select(func.count()).select_from(User)
        .where(User.role == ADMIN, User.is_active.is_(True))
    ) or 0


def set_password(db: Session, user: User, password: str) -> User:
    """Set a local account's password (#F28).

    `UserRead.auth_type` has always told the UI which accounts *can* have their
    password reset, but nothing could do it: the only remedy for a forgotten
    operator password was `reset_admin_password.py` behind a `docker exec`, on a
    host the README notes nobody has a shell on.

    Refused for an Entra account — its credentials live in Microsoft's directory
    and a local hash here would be a second, quieter way in. Refused for a blank
    password for the same reason `authenticate` treats an empty hash as
    unusable: an account with no password is not a locked account.
    """
    if not (password or "").strip():
        raise UserAdminError("Give a password")
    # `oauth_sub` is what UserRead.auth_type is derived from (users/router.py).
    if user.oauth_sub:
        raise UserAdminError(
            "This account signs in with Microsoft — its password is managed there")
    user.password_hash = auth_service.hash_password(password)
    db.commit()
    db.refresh(user)
    logger.info("user %s: password reset", user.id)
    return user


def update_user(db: Session, user: User, *, role: str | None = None,
                is_active: bool | None = None, actor_id: int | None) -> User:
    """Change a user's role and/or enabled state.

    Refuses the two changes that can lock everyone out of the app: removing the
    final active admin, and editing your own authority.
    """
    if role is not None and role not in ROLES:
        raise UserAdminError(f"Unknown role '{role}'")

    # Checked before the self-change guard below: when both apply (the sole
    # admin editing their own authority), "last admin" is the more specific
    # and more actionable message — "promote someone else" vs. an opaque
    # "can't touch yourself" that doesn't say why.
    # Both halves require the account to be *live*: `_active_admin_count` counts
    # only active admins, so demoting or disabling an already-disabled admin
    # takes no authority away from anyone and cannot be what leaves the app
    # without one. Without the `user.is_active` on the first clause, disabling
    # admin B and then tidying up by demoting B was refused with "This is the
    # last admin" while A — the actual last admin — sat untouched (#F27).
    losing_admin = user.is_active and (
        (role is not None and role != ADMIN and user.role == ADMIN)
        or (is_active is False and user.role == ADMIN)
    )
    if losing_admin and _active_admin_count(db) <= 1:
        raise UserAdminError(
            "This is the last admin — promote another user first.")

    if user.id == actor_id and (role is not None or is_active is False):
        raise UserAdminError(
            "You cannot change your own role or disable your own account.")

    if role is not None:
        user.role = role
    if is_active is not None:
        user.is_active = is_active
    db.commit()
    db.refresh(user)
    logger.info("user %s updated by %s (role=%s active=%s)", user.id, actor_id,
                user.role, user.is_active)
    return user


def link_oauth_identity(db: Session, target: User, source: User,
                        actor_id: int | None) -> User:
    """Move `source`'s Entra identity onto `target`, then delete `source`.

    Used when someone with an existing local account signs in via Entra for the
    first time: that sign-in provisions a fresh account, and an admin adopts its
    identity here. Deliberately narrow — this is a link primitive, not a general
    account merge, so it refuses any source that owns history.
    """
    if source.id == target.id:
        raise UserAdminError("Source and target are the same account.")
    if not source.oauth_sub:
        raise UserAdminError("That account has no Microsoft identity to link.")
    if target.oauth_sub:
        raise UserAdminError(
            f"'{target.username}' is already linked to a Microsoft identity.")

    # Checked before the self-target guard below, mirroring update_user: when
    # both apply (the sole admin linking their own identity away), "last
    # admin" is the more specific, more actionable message — it says why,
    # rather than just refusing to touch yourself.
    losing_admin = source.role == ADMIN and source.is_active
    if losing_admin and _active_admin_count(db) <= 1:
        raise UserAdminError(
            "This is the last admin — promote another user first.")

    if source.id == actor_id:
        raise UserAdminError("You cannot link your own account away.")

    # Local import avoids a users<->queue_requests import cycle.
    from queue_requests.models import PartRequest

    referenced = db.scalar(
        select(func.count()).select_from(PartRequest).where(
            (PartRequest.requester_id == source.id)
            | (PartRequest.decided_by_id == source.id))
    ) or 0
    if referenced:
        raise UserAdminError(
            f"'{source.username}' has {referenced} request(s) attached and "
            "cannot be consumed — disable it instead.")

    target.oauth_sub = source.oauth_sub
    if source.email:
        target.email = source.email
    db.delete(source)
    db.commit()
    db.refresh(target)
    logger.info("linked Microsoft identity %s onto user %s (by %s)",
                target.oauth_sub, target.id, actor_id)
    return target
