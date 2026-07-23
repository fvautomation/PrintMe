"""Auth business logic: password hashing (PBKDF2-SHA256 via stdlib), user
lookup, authentication, and admin seeding. Framework-agnostic."""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from auth.models import ADMIN, REQUESTER, ROLES, User
from core.config import settings

logger = logging.getLogger(__name__)

_ITERATIONS = 240_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _ITERATIONS)
    return f"pbkdf2_sha256${_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        assert algo == "pbkdf2_sha256"
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt_hex), int(iters)
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except (ValueError, AssertionError):
        return False


def get_by_username(db: Session, username: str) -> User | None:
    return db.scalar(select(User).where(User.username == username))


def get_by_id(db: Session, user_id: int) -> User | None:
    return db.get(User, user_id)


def get_by_email(db: Session, email: str) -> User | None:
    return db.scalar(select(User).where(User.email == email))


def list_users(db: Session) -> list[User]:
    return list(db.scalars(select(User).order_by(User.username)))


def create_user(db: Session, username: str, password: str | None,
                role: str = REQUESTER, email: str | None = None,
                oauth_sub: str | None = None) -> User:
    if role not in ROLES:
        raise ValueError(f"Unknown role '{role}'")
    if get_by_username(db, username):
        raise ValueError("A user with that username already exists")
    user = User(
        username=username,
        password_hash=hash_password(password) if password else "",
        role=role,
        is_admin=(role == ADMIN),
        email=email,
        oauth_sub=oauth_sub,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def upsert_oauth_user(db: Session, *, sub: str, email: str | None,
                      name: str | None) -> User:
    """Find or create the local user backing a Microsoft (OAuth) identity.

    Matched first by external subject, then by email (linking a pre-existing
    local account). New OAuth users default to the least-privileged role.
    """
    user = db.scalar(select(User).where(User.oauth_sub == sub)) if sub else None
    if user is None and email:
        user = get_by_email(db, email)
    if user is None:
        base = (email or name or "user").split("@")[0][:56] or "user"
        username = base
        n = 1
        while get_by_username(db, username):
            n += 1
            username = f"{base}{n}"
        user = create_user(db, username, password=None, role=REQUESTER,
                           email=email, oauth_sub=sub)
        logger.info("Provisioned OAuth user '%s' (%s)", username, email)
    else:
        # Keep the external subject / email linked and current.
        changed = False
        if sub and user.oauth_sub != sub:
            user.oauth_sub, changed = sub, True
        if email and user.email != email:
            user.email, changed = email, True
        if changed:
            db.commit()
    return user


def authenticate(db: Session, username: str, password: str) -> User | None:
    user = get_by_username(db, username)
    if user and verify_password(password, user.password_hash):
        return user
    return None


def seed_admin(db: Session) -> None:
    """Create the default admin from config if no users exist yet."""
    if db.scalar(select(User).limit(1)):
        return
    admin = User(
        username=settings.admin_username,
        password_hash=hash_password(settings.admin_password),
        is_admin=True,
        role=ADMIN,
    )
    db.add(admin)
    db.commit()
    logger.info("Seeded default admin user '%s'", settings.admin_username)
