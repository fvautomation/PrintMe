"""User model: is_admin derives from role, is_active defaults on."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
from auth.models import ADMIN, OPERATOR, REQUESTER, VIEWER, User
from auth import service as auth_service


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


@pytest.mark.parametrize("role,expected", [
    (ADMIN, True), (OPERATOR, False), (VIEWER, False), (REQUESTER, False),
])
def test_is_admin_derives_from_role(db, role, expected):
    u = auth_service.create_user(db, f"u-{role}", "pw", role=role)
    assert u.is_admin is expected


def test_is_admin_is_read_only(db):
    u = auth_service.create_user(db, "u1", "pw", role=REQUESTER)
    with pytest.raises(AttributeError):
        u.is_admin = True


def test_new_users_are_active(db):
    assert auth_service.create_user(db, "u2", "pw").is_active is True


def test_viewer_is_not_staff(db):
    assert auth_service.create_user(db, "u3", "pw", role=VIEWER).is_staff is False


def test_create_user_rejects_unknown_role(db):
    with pytest.raises(ValueError):
        auth_service.create_user(db, "u4", "pw", role="wizard")


def test_seed_admin_creates_an_active_admin(db):
    auth_service.seed_admin(db)
    admin = db.query(User).one()
    assert admin.role == ADMIN and admin.is_admin and admin.is_active
