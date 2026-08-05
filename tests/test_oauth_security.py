"""OAuth must not be a route to an existing account's privileges."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
from auth.models import ADMIN, REQUESTER, User
from auth import oauth
from auth import service as auth_service
from core.config import settings


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


@pytest.fixture
def oauth_enabled(monkeypatch):
    monkeypatch.setattr(settings, "ms_oauth_enabled", True)
    monkeypatch.setattr(settings, "ms_client_id", "cid")
    monkeypatch.setattr(settings, "ms_client_secret", "secret")


@pytest.mark.parametrize("tenant", ["common", "organizations", "consumers", ""])
def test_multi_tenant_values_refuse_to_enable_oauth(oauth_enabled, monkeypatch,
                                                    tenant):
    """With 'common', any Microsoft account on earth can complete the flow."""
    monkeypatch.setattr(settings, "ms_tenant_id", tenant)
    assert oauth.microsoft_configured() is False


def test_a_pinned_tenant_enables_oauth(oauth_enabled, monkeypatch):
    monkeypatch.setattr(settings, "ms_tenant_id",
                        "8f4c1e22-0000-4a1b-9c3d-abcdef123456")
    assert oauth.microsoft_configured() is True


@pytest.mark.parametrize("tenant", ["", "common", "organizations", "consumers"])
def test_registry_refuses_the_fail_open_common_default(oauth_enabled, monkeypatch,
                                                        tenant):
    """Deferred #6: _registry() used to fall back to tenant='common' when
    MS_TENANT_ID was unset -- precisely the value microsoft_configured()
    refuses, i.e. a fail-open default sitting inside the control the branch
    added. It must raise instead of silently building a multi-tenant
    registry."""
    monkeypatch.setattr(settings, "ms_tenant_id", tenant)
    with pytest.raises(RuntimeError):
        oauth._registry()


def test_get_by_email_primitive_was_removed():
    """The branch removed email-based account matching by design (see
    test_oauth_never_adopts_an_existing_account_by_email above). Leaving
    get_by_email loaded with no callers invites someone to re-fire it."""
    assert not hasattr(auth_service, "get_by_email")


def test_oauth_never_adopts_an_existing_account_by_email(db):
    """The takeover path: matching on email handed over that account's role."""
    admin = auth_service.create_user(db, "boss", "pw", role=ADMIN,
                                     email="boss@corp.com")

    user = auth_service.upsert_oauth_user(db, sub="ms-outsider-1",
                                          email="boss@corp.com", name="Not Boss")

    assert user.id != admin.id
    assert user.role == REQUESTER
    assert db.get(User, admin.id).oauth_sub is None


def test_repeat_login_matches_on_subject(db):
    first = auth_service.upsert_oauth_user(db, sub="ms-1",
                                           email="a@corp.com", name="A")
    again = auth_service.upsert_oauth_user(db, sub="ms-1",
                                           email="a@corp.com", name="A")
    assert first.id == again.id


def test_email_change_is_tracked_on_the_same_subject(db):
    first = auth_service.upsert_oauth_user(db, sub="ms-2", email="old@corp.com",
                                           name="B")
    again = auth_service.upsert_oauth_user(db, sub="ms-2", email="new@corp.com",
                                            name="B")
    assert first.id == again.id and again.email == "new@corp.com"


def test_new_oauth_users_get_the_lowest_role(db):
    assert auth_service.upsert_oauth_user(
        db, sub="ms-3", email="c@corp.com", name="C").role == REQUESTER


def test_blank_subject_is_rejected(db):
    with pytest.raises(ValueError):
        auth_service.upsert_oauth_user(db, sub="", email="d@corp.com", name="D")


def test_usernames_stay_unique_across_similar_emails(db):
    a = auth_service.upsert_oauth_user(db, sub="ms-4", email="sam@corp.com",
                                       name="Sam")
    b = auth_service.upsert_oauth_user(db, sub="ms-5", email="sam@other.com",
                                       name="Sam")
    assert a.username != b.username
