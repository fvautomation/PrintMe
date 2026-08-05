"""auth.service.seed_admin (#2): no shared default admin password.

seed_admin only ever runs against an empty users table (see its docstring),
so these tests use an isolated in-memory engine rather than the shared
`app_db`/`client` fixtures — there is no HTTP surface to this behaviour.
"""
from __future__ import annotations

import re

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from auth import service as auth_service
from auth.models import User
import auth.models  # noqa: F401
from core.database import Base
from core.config import settings


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


def test_admin_password_default_is_blank():
    from core.config import Settings
    assert Settings.model_fields["admin_password"].default == ""


def test_blank_admin_password_generates_a_random_one(db, monkeypatch, caplog):
    monkeypatch.setattr(settings, "admin_password", "")
    with caplog.at_level("WARNING"):
        auth_service.seed_admin(db)
    admin = db.query(User).one()
    assert not auth_service.verify_password("", admin.password_hash)
    assert "generated" in caplog.text.lower()
    assert "not be shown again" in caplog.text.lower()


def test_changeme_admin_password_also_generates_a_random_one(db, monkeypatch, caplog):
    """The old hardcoded default must be treated as "unset" too, so an
    existing .env that still says ADMIN_PASSWORD=changeme is not silently
    trusted as an intentional choice."""
    monkeypatch.setattr(settings, "admin_password", "changeme")
    with caplog.at_level("WARNING"):
        auth_service.seed_admin(db)
    admin = db.query(User).one()
    assert not auth_service.verify_password("changeme", admin.password_hash)
    assert "generated" in caplog.text.lower()


def test_explicit_admin_password_is_used_unchanged(db, monkeypatch, caplog):
    monkeypatch.setattr(settings, "admin_password", "my-explicit-pw")
    with caplog.at_level("WARNING"):
        auth_service.seed_admin(db)
    admin = db.query(User).one()
    assert auth_service.verify_password("my-explicit-pw", admin.password_hash)
    assert "generated" not in caplog.text.lower()


def test_generated_password_is_logged_once_and_actually_works(db, monkeypatch, caplog):
    monkeypatch.setattr(settings, "admin_password", "")
    with caplog.at_level("WARNING"):
        auth_service.seed_admin(db)
    matches = re.findall(r"password:\s*(\S+)", caplog.text)
    assert len(matches) == 1, caplog.text  # logged exactly once
    generated_pw = matches[0]
    assert auth_service.authenticate(db, settings.admin_username, generated_pw) is not None


def test_seed_admin_is_a_no_op_once_any_user_exists(db, monkeypatch):
    """Existing installs are unaffected by this change: seed_admin never
    runs again once the users table is non-empty."""
    auth_service.create_user(db, "someone", "pw")
    monkeypatch.setattr(settings, "admin_password", "")
    auth_service.seed_admin(db)
    usernames = {u.username for u in db.query(User).all()}
    assert usernames == {"someone"}
