"""Request-inbox authorization after moving to the shared dependency."""
from __future__ import annotations

from auth.models import ADMIN, OPERATOR, REQUESTER, VIEWER
from core.database import SessionLocal
from files.models import PrintFile


def _make_verified_file(stored_name: str) -> int:
    """Insert a verified PrintFile directly via the app's real engine/session,
    the same one AuthMiddleware and the router use, and return its id.

    approve() requires a verified file (queue_requests.service.approve) and
    jobs.service.create_jobs independently re-checks pf.verified, so a real
    row is needed rather than a mock.
    """
    with SessionLocal() as db:
        pf = PrintFile(original_filename="widget.gcode.3mf",
                       stored_name=stored_name, sha256=stored_name.ljust(64, "0"),
                       size_bytes=1, verified=True)
        db.add(pf)
        db.commit()
        db.refresh(pf)
        return pf.id


def test_requester_can_use_the_request_surface(client_as):
    c = client_as(REQUESTER)
    assert c.get("/requests", follow_redirects=False).status_code == 200
    assert c.get("/api/requests").status_code == 200
    r = c.post("/api/requests", json={"part_text": "a widget", "quantity": 2})
    assert r.status_code == 201


def test_viewer_can_also_submit(client_as):
    c = client_as(VIEWER)
    assert c.post("/api/requests",
                  json={"part_text": "a widget", "quantity": 1}).status_code == 201


def test_requester_cannot_approve_or_reject(client_as):
    c = client_as(REQUESTER)
    assert c.post("/api/requests/1/approve", json={"file_id": 1}).status_code == 403
    assert c.post("/api/requests/1/reject", json={}).status_code == 403


def test_viewer_cannot_approve(client_as):
    c = client_as(VIEWER)
    assert c.post("/api/requests/1/approve", json={"file_id": 1}).status_code == 403


def test_requester_only_sees_their_own_requests(client_as):
    mine = client_as(REQUESTER, username="req-a")
    mine.post("/api/requests", json={"part_text": "mine", "quantity": 1})
    other = client_as(REQUESTER, username="req-b")
    assert other.get("/api/requests").json() == []


def test_operator_sees_all_requests(client_as):
    req = client_as(REQUESTER, username="req-c")
    req.post("/api/requests", json={"part_text": "theirs", "quantity": 1})
    op = client_as(OPERATOR, username="op-a")
    assert len(op.get("/api/requests").json()) == 1


def test_requester_can_withdraw_only_their_own(client_as):
    a = client_as(REQUESTER, username="req-d")
    rid = a.post("/api/requests", json={"part_text": "x", "quantity": 1}).json()["id"]
    b = client_as(REQUESTER, username="req-e")
    assert b.delete(f"/api/requests/{rid}").status_code == 403
    assert a.delete(f"/api/requests/{rid}").status_code == 204


def test_operator_can_approve_a_request(client_as):
    """Positive-path proof: this is the exact route that silently 403'd for
    every role, including admins, when _actor read the (now-empty) session."""
    requester = client_as(REQUESTER, username="req-f")
    rid = requester.post("/api/requests",
                         json={"part_text": "gadget", "quantity": 1}).json()["id"]
    file_id = _make_verified_file("authz-op-approve")
    op = client_as(OPERATOR, username="op-b")
    r = op.post(f"/api/requests/{rid}/approve",
                json={"file_id": file_id, "printer_id": None})
    assert r.status_code == 200
    assert r.json()["status"] == "approved"


def test_approve_never_picks_a_file_for_you(client_as):
    """The API has no default file, so a dialog that forgets to make the operator
    choose fails loudly instead of queueing whatever was first in the list — the
    bug that put unrelated prints in the queue for attachment requests."""
    requester = client_as(REQUESTER, username="req-nofile")
    rid = requester.post("/api/requests",
                         json={"part_text": "gadget", "quantity": 1}).json()["id"]
    op = client_as(OPERATOR, username="op-nofile")
    assert op.post(f"/api/requests/{rid}/approve", json={}).status_code == 422
    assert op.post(f"/api/requests/{rid}/approve",
                   json={"file_id": None}).status_code == 422


def test_operator_can_reject_a_request(client_as):
    requester = client_as(REQUESTER, username="req-g")
    rid = requester.post("/api/requests",
                         json={"part_text": "gadget", "quantity": 1}).json()["id"]
    op = client_as(OPERATOR, username="op-c")
    r = op.post(f"/api/requests/{rid}/reject", json={"note": "no thanks"})
    assert r.status_code == 200
    assert r.json()["status"] == "rejected"


def test_admin_can_approve_a_request(client_as):
    """Proves the gate is role >= operator, not role == operator."""
    requester = client_as(REQUESTER, username="req-h")
    rid = requester.post("/api/requests",
                         json={"part_text": "gadget", "quantity": 1}).json()["id"]
    file_id = _make_verified_file("authz-admin-approve")
    admin = client_as(ADMIN, username="admin-a")
    r = admin.post(f"/api/requests/{rid}/approve",
                   json={"file_id": file_id, "printer_id": None})
    assert r.status_code == 200
    assert r.json()["status"] == "approved"
