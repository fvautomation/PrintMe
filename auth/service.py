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


class AccountDisabledError(Exception):
    """Raised when a disabled account tries to sign in via OAuth.

    The local-password path just returns None from authenticate() (login.html
    already renders a generic "invalid" message for that), but the OAuth
    callback has no such fallback of its own — without this the caller would
    hand back a live session for a disabled user, which is exactly what
    AuthMiddleware then bounces back to /login on every subsequent request,
    forever, with no explanation.
    """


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

    Matched ONLY by external subject. Email is deliberately NOT used to adopt a
    pre-existing local account: an email claim is an assertion about identity,
    not proof of it, so matching on it let any Microsoft account whose email
    happened to equal a local admin's inherit that admin's role. Linking an
    Entra identity to an existing account is an explicit admin action instead
    (users.service.link_oauth_identity).

    New users always get the least-privileged role; an admin promotes them.
    """
    if not sub:
        raise ValueError("OAuth subject (sub) is required")

    user = db.scalar(select(User).where(User.oauth_sub == sub))
    if user is not None:
        if not user.is_active:
            raise AccountDisabledError(user.username)
        if email and user.email != email:
            user.email = email
            db.commit()
        return user

    base = (email or name or "user").split("@")[0][:56] or "user"
    username = base
    n = 1
    while get_by_username(db, username):
        n += 1
        username = f"{base}{n}"
    user = create_user(db, username, password=None, role=REQUESTER,
                       email=email, oauth_sub=sub)
    logger.info("Provisioned OAuth user '%s' (%s) as %s", username, email,
                REQUESTER)
    return user


def authenticate(db: Session, username: str, password: str) -> User | None:
    user = get_by_username(db, username)
    if user and user.is_active and verify_password(password, user.password_hash):
        return user
    return None


_UNSET_ADMIN_PASSWORD = "changeme"  # the old hardcoded default; treat as unset too


def seed_admin(db: Session) -> None:
    """Create the default admin from config if no users exist yet.

    Only runs when the users table is completely empty, so this never touches
    an existing install — flipping ADMIN_PASSWORD's default (or changing this
    function) has no effect once an admin has already been seeded once.

    If ADMIN_PASSWORD is blank, or still the old hardcoded "changeme" default
    from a stale .env, a fixed password shared by every install is worse than
    no default at all — so instead a random one is generated, seeded, and
    logged exactly once. It is not stored anywhere else; if it's lost, reset
    it via the admin CLI/DB rather than expecting it to reappear in the logs.
    """
    if db.scalar(select(User).limit(1)):
        return
    password = settings.admin_password
    generated = not password or password == _UNSET_ADMIN_PASSWORD
    if generated:
        password = secrets.token_urlsafe(18)
    admin = User(
        username=settings.admin_username,
        password_hash=hash_password(password),
        role=ADMIN,
    )
    db.add(admin)
    db.commit()
    logger.info("Seeded default admin user '%s'", settings.admin_username)
    if generated:
        logger.warning(
            "\n"
            "==================================================================\n"
            "  No ADMIN_PASSWORD was configured (or it was left at the old\n"
            "  default \"changeme\"), so a random admin password was generated:\n"
            "\n"
            "      username: %s\n"
            "      password: %s\n"
            "\n"
            "  This will NOT be shown again. Log in now and either change it or\n"
            "  set ADMIN_PASSWORD in .env before this container/process is\n"
            "  recreated (seed_admin only runs once, while the users table is\n"
            "  empty, so a lost password otherwise requires a manual DB reset).\n"
            "==================================================================",
            settings.admin_username, password,
        )
