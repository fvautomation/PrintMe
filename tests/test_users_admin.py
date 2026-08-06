"""Admin user management, including the guardrails that prevent lockout."""
from __future__ import annotations

import pytest

from auth.models import ADMIN, OPERATOR, REQUESTER, VIEWER, User
from core.database import SessionLocal


def _users(client):
    return {u["username"]: u for u in client.get("/api/users").json()}


def test_only_admins_reach_the_users_api(client_as):
    assert client_as(OPERATOR).get("/api/users").status_code == 403
    assert client_as(VIEWER).get("/api/users").status_code == 403
    assert client_as(REQUESTER).get("/api/users").status_code == 403
    assert client_as(ADMIN).get("/api/users").status_code == 200


def test_listing_exposes_no_password_hash(client_as):
    body = client_as(ADMIN).get("/api/users").json()
    assert body and all("password_hash" not in u for u in body)


def test_admin_can_promote_a_user(client_as):
    c = client_as(ADMIN, username="admin-1")
    with SessionLocal() as db:
        from auth import service as auth_service
        target = auth_service.create_user(db, "newbie", "pw", role=REQUESTER)
        tid = target.id
    r = c.patch(f"/api/users/{tid}", json={"role": VIEWER})
    assert r.status_code == 200 and r.json()["role"] == VIEWER


def test_cannot_demote_the_last_admin(client_as):
    c = client_as(ADMIN, username="only-admin")
    r = c.patch(f"/api/users/{c.user_id}", json={"role": VIEWER})
    assert r.status_code == 409
    assert "last admin" in r.json()["detail"].lower()


def test_cannot_disable_yourself(client_as):
    """Sole admin: the last-admin guard fires first (it also applies here), so
    this pins that branch, not the self-change one — see
    test_cannot_disable_yourself_with_other_admins_present for that branch."""
    c = client_as(ADMIN, username="admin-2")
    r = c.patch(f"/api/users/{c.user_id}", json={"is_active": False})
    assert r.status_code == 409
    assert "last admin" in r.json()["detail"].lower()


def test_cannot_change_your_own_role(client_as):
    """Sole admin: same overlap as above — last-admin guard fires first."""
    c = client_as(ADMIN, username="admin-3")
    r = c.patch(f"/api/users/{c.user_id}", json={"role": OPERATOR})
    assert r.status_code == 409
    assert "last admin" in r.json()["detail"].lower()


def test_cannot_change_your_own_role_with_other_admins_present(client_as):
    """The self-change guard's own case: with a second active admin around,
    the last-admin guard cannot fire, so this is the only test that actually
    reaches the self-change branch for a role edit."""
    c = client_as(ADMIN, username="admin-3b")
    with SessionLocal() as db:
        from auth import service as auth_service
        auth_service.create_user(db, "admin-3b-2", "pw", role=ADMIN)
    r = c.patch(f"/api/users/{c.user_id}", json={"role": OPERATOR})
    assert r.status_code == 409
    assert "cannot change your own role" in r.json()["detail"].lower()


def test_cannot_disable_yourself_with_other_admins_present(client_as):
    """Same as above for is_active: False — proves an admin in a multi-admin
    org still can't lock themselves out, via the self-change branch."""
    c = client_as(ADMIN, username="admin-2b")
    with SessionLocal() as db:
        from auth import service as auth_service
        auth_service.create_user(db, "admin-2b-2", "pw", role=ADMIN)
    r = c.patch(f"/api/users/{c.user_id}", json={"is_active": False})
    assert r.status_code == 409
    assert "cannot change your own role" in r.json()["detail"].lower()


def test_rejects_an_unknown_role(client_as):
    c = client_as(ADMIN, username="admin-4")
    with SessionLocal() as db:
        from auth import service as auth_service
        tid = auth_service.create_user(db, "t1", "pw").id
    assert c.patch(f"/api/users/{tid}", json={"role": "wizard"}).status_code == 422


def test_admin_can_create_a_local_user(client_as):
    c = client_as(ADMIN, username="admin-5")
    r = c.post("/api/users", json={"username": "fresh", "password": "pw",
                                   "role": OPERATOR})
    assert r.status_code == 201 and r.json()["role"] == OPERATOR


def test_duplicate_username_is_rejected(client_as):
    c = client_as(ADMIN, username="admin-6")
    c.post("/api/users", json={"username": "dupe", "password": "pw"})
    assert c.post("/api/users",
                  json={"username": "dupe", "password": "pw"}).status_code == 409


def test_link_oauth_moves_the_identity_and_removes_the_source(client_as):
    c = client_as(ADMIN, username="admin-7")
    with SessionLocal() as db:
        from auth import service as auth_service
        local = auth_service.create_user(db, "jason.local", "pw", role=ADMIN)
        entra = auth_service.upsert_oauth_user(db, sub="ms-abc",
                                               email="jason@corp.com",
                                               name="Jason")
        local_id, entra_id = local.id, entra.id

    r = c.post(f"/api/users/{local_id}/link-oauth", json={"source_id": entra_id})
    assert r.status_code == 200

    with SessionLocal() as db:
        assert db.get(User, local_id).oauth_sub == "ms-abc"
        assert db.get(User, local_id).email == "jason@corp.com"
        assert db.get(User, local_id).role == ADMIN   # keeps its authority
        assert db.get(User, entra_id) is None         # source consumed


def test_link_refuses_when_the_source_has_history(client_as):
    """Deleting an account with request history would rewrite that history."""
    c = client_as(ADMIN, username="admin-8")
    with SessionLocal() as db:
        from auth import service as auth_service
        from queue_requests.models import PartRequest
        local = auth_service.create_user(db, "target-1", "pw", role=OPERATOR)
        entra = auth_service.upsert_oauth_user(db, sub="ms-def",
                                               email="e@corp.com", name="E")
        db.add(PartRequest(requester_id=entra.id, part_text="x", quantity=1))
        db.commit()
        local_id, entra_id = local.id, entra.id

    r = c.post(f"/api/users/{local_id}/link-oauth", json={"source_id": entra_id})
    assert r.status_code == 409

    with SessionLocal() as db:
        assert db.get(User, entra_id) is not None


def test_link_refuses_a_source_with_no_oauth_identity(client_as):
    c = client_as(ADMIN, username="admin-9")
    with SessionLocal() as db:
        from auth import service as auth_service
        local = auth_service.create_user(db, "target-2", "pw")
        plain = auth_service.create_user(db, "plain-1", "pw")
        local_id, plain_id = local.id, plain.id
    r = c.post(f"/api/users/{local_id}/link-oauth", json={"source_id": plain_id})
    assert r.status_code == 409


def test_sole_admin_cannot_link_own_identity_away(client_as):
    """C1: link_oauth_identity deletes `source` with no last-admin and no
    self-target check. As the sole admin, linking your own (Entra-bearing)
    account onto another as the source deletes your own row -> zero admins,
    /users permanently unreachable. The last-admin guard must fire, the same
    as it does for update_user."""
    c = client_as(ADMIN, username="admin-10")
    with SessionLocal() as db:
        target = User(username="target-10", password_hash="", role=OPERATOR)
        db.add(target)
        me = db.get(User, c.user_id)
        me.oauth_sub = "ms-self-10"
        db.commit()
        db.refresh(target)
        target_id = target.id

    r = c.post(f"/api/users/{target_id}/link-oauth", json={"source_id": c.user_id})
    assert r.status_code == 409
    assert "last admin" in r.json()["detail"].lower()
    with SessionLocal() as db:
        assert db.get(User, c.user_id) is not None   # sole admin survives


def test_admin_among_several_still_cannot_link_own_identity_away(client_as):
    """Same self-link attempt, but with a second active admin around so the
    last-admin guard cannot fire — the self-target guard must catch it
    instead."""
    c = client_as(ADMIN, username="admin-11")
    with SessionLocal() as db:
        from auth import service as auth_service
        auth_service.create_user(db, "admin-11-2", "pw", role=ADMIN)
        target = User(username="target-11", password_hash="", role=OPERATOR)
        db.add(target)
        me = db.get(User, c.user_id)
        me.oauth_sub = "ms-self-11"
        db.commit()
        db.refresh(target)
        target_id = target.id

    r = c.post(f"/api/users/{target_id}/link-oauth", json={"source_id": c.user_id})
    assert r.status_code == 409
    assert "cannot link your own account" in r.json()["detail"].lower()
    with SessionLocal() as db:
        assert db.get(User, c.user_id) is not None
