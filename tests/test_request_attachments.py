"""Design files attached to a part request: STEP/STL/Bambu project uploads.

HTTP-level, because most of what matters here is authorization and the type
allowlist, both of which live in the router/service pair rather than in a model.
"""
from __future__ import annotations

from auth.models import ADMIN, OPERATOR, REQUESTER
from core.config import settings
from core.database import SessionLocal
from queue_requests import service
from queue_requests.models import RequestAttachment
from queue_requests.service import MAX_ATTACHMENTS


def _new_request(client, **kw) -> int:
    body = {"part_text": "a widget", "quantity": 1, **kw}
    resp = client.post("/api/requests", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _attach(client, request_id, name="bracket.step", data=b"ISO-10303-21;"):
    return client.post(f"/api/requests/{request_id}/attachments",
                       files={"file": (name, data, "application/octet-stream")})


# --- upload ---
def test_requester_can_attach_a_step_file(client_as):
    c = client_as(REQUESTER)
    rid = _new_request(c)
    resp = _attach(c, rid)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["original_filename"] == "bracket.step"
    assert body["kind"] == "step"
    assert body["size_bytes"] == len(b"ISO-10303-21;")
    # …and it comes back on the request it belongs to.
    listed = c.get("/api/requests").json()
    assert [a["id"] for a in listed[0]["attachments"]] == [body["id"]]


def test_every_allowed_type_is_accepted(client_as):
    c = client_as(REQUESTER)
    rid = _new_request(c)
    for i, name in enumerate(("a.step", "b.STP", "c.stl", "d.3mf")):
        # Distinct bytes: identical content dedupes onto one row by design.
        resp = _attach(c, rid, name=name, data=b"x" * (i + 1))
        assert resp.status_code == 201, f"{name}: {resp.text}"
    assert len(c.get("/api/requests").json()[0]["attachments"]) == 4


def test_kind_labels(client_as):
    c = client_as(REQUESTER)
    rid = _new_request(c)
    assert _attach(c, rid, "a.stl", b"1").json()["kind"] == "stl"
    assert _attach(c, rid, "b.3mf", b"2").json()["kind"] == "3mf project"
    assert _attach(c, rid, "c.STP", b"3").json()["kind"] == "step"


def test_disallowed_extension_is_refused(client_as):
    c = client_as(REQUESTER)
    rid = _new_request(c)
    for name in ("payload.exe", "notes.txt", "model.stl.zip", "noextension"):
        resp = _attach(c, rid, name=name, data=b"whatever")
        assert resp.status_code == 400, f"{name} was accepted"


def test_empty_file_is_refused(client_as):
    c = client_as(REQUESTER)
    rid = _new_request(c)
    assert _attach(c, rid, "empty.stl", b"").status_code == 400


def test_identical_bytes_dedupe_onto_one_row(client_as):
    c = client_as(REQUESTER)
    rid = _new_request(c)
    first = _attach(c, rid, "clip.stl", b"solid").json()
    again = _attach(c, rid, "clip.stl", b"solid").json()
    assert first["id"] == again["id"]
    assert len(c.get("/api/requests").json()[0]["attachments"]) == 1


def test_attachment_count_is_capped(client_as):
    c = client_as(REQUESTER)
    rid = _new_request(c)
    for i in range(MAX_ATTACHMENTS):
        assert _attach(c, rid, f"p{i}.stl", bytes([i])).status_code == 201
    over = _attach(c, rid, "one-too-many.stl", b"\xff")
    assert over.status_code == 400
    assert "at most" in over.json()["detail"]


def test_path_traversal_in_the_filename_is_stripped(client_as):
    """The name is echoed in Content-Disposition and rendered in the staff
    inbox, and it comes from the least-privileged role."""
    c = client_as(REQUESTER)
    rid = _new_request(c)
    name = _attach(c, rid, "../../etc/passwd.stl", b"x").json()["original_filename"]
    assert name == "passwd.stl"


def test_display_name_sanitizer():
    """Unit-level: httpx percent-encodes a quote in the multipart header, so a
    quote can't be delivered through the HTTP tests above — but a hand-rolled
    client can send one, and it would break the Content-Disposition header."""
    assert service._display_name('sep\\arate/pa"rt.STL') == "part.stl"
    assert service._display_name("a\r\nb.stl") == "ab.stl"
    assert service._display_name("...stl") == "attachment.stl"
    # Not an allowlisted type — the caller rejects it; the name still can't
    # carry a path out of the uploads directory.
    assert "/" not in service._display_name("../../x.exe")


def test_stored_name_is_a_uuid_not_the_uploaders(client_as):
    c = client_as(REQUESTER)
    rid = _new_request(c)
    aid = _attach(c, rid, "bracket.step", b"x").json()["id"]
    with SessionLocal() as db:
        att = db.get(RequestAttachment, aid)
        assert att.stored_name.endswith(".step")
        assert "bracket" not in att.stored_name
        # And it lands outside the printable-file tree, so it can never be
        # picked up as a library revision.
        assert service.attachment_path(att).parent == settings.request_uploads_dir
        assert settings.request_uploads_dir != settings.uploads_dir


def test_oversize_upload_is_refused(client_as, monkeypatch):
    c = client_as(REQUESTER)
    rid = _new_request(c)
    monkeypatch.setattr(settings, "max_upload_mb", 1)
    resp = _attach(c, rid, "huge.stl", b"x" * (2 * 1024 * 1024))
    assert resp.status_code == 413


# --- authorization ---
def test_another_requester_cannot_read_or_touch_the_files(client_as):
    mine = client_as(REQUESTER, username="att-a")
    rid = _new_request(mine)
    aid = _attach(mine, rid, "secret.stl", b"x").json()["id"]

    other = client_as(REQUESTER, username="att-b")
    assert other.get(f"/api/requests/{rid}/attachments/{aid}").status_code == 403
    assert other.post(f"/api/requests/{rid}/attachments",
                      files={"file": ("x.stl", b"y")}).status_code == 403
    assert other.delete(f"/api/requests/{rid}/attachments/{aid}").status_code == 403


def test_staff_can_download_what_a_requester_attached(client_as):
    req = client_as(REQUESTER, username="att-c")
    rid = _new_request(req)
    aid = _attach(req, rid, "bracket.step", b"ISO-10303-21;").json()["id"]

    for role in (OPERATOR, ADMIN):
        staff = client_as(role, username=f"att-staff-{role}")
        resp = staff.get(f"/api/requests/{rid}/attachments/{aid}")
        assert resp.status_code == 200
        assert resp.content == b"ISO-10303-21;"
        assert "bracket.step" in resp.headers["content-disposition"]


def test_the_owner_can_download_their_own(client_as):
    c = client_as(REQUESTER)
    rid = _new_request(c)
    aid = _attach(c, rid, "bracket.step", b"data").json()["id"]
    assert c.get(f"/api/requests/{rid}/attachments/{aid}").content == b"data"


def test_attachment_id_is_checked_against_its_request(client_as):
    """Owning request A must not grant access to request B's attachment."""
    a = client_as(REQUESTER, username="att-d")
    b = client_as(REQUESTER, username="att-e")
    rid_a, rid_b = _new_request(a), _new_request(b)
    aid_b = _attach(b, rid_b, "theirs.stl", b"x").json()["id"]
    # a owns rid_a, so ownership passes — the parent check is what refuses it.
    assert a.get(f"/api/requests/{rid_a}/attachments/{aid_b}").status_code == 404


def test_requester_cannot_change_files_after_a_decision(client_as):
    req = client_as(REQUESTER, username="att-f")
    rid = _new_request(req)
    aid = _attach(req, rid, "bracket.step", b"x").json()["id"]

    op = client_as(OPERATOR, username="att-op")
    assert op.post(f"/api/requests/{rid}/reject", json={"note": "no"}).status_code == 200

    assert _attach(req, rid, "another.stl", b"y").status_code == 409
    assert req.delete(f"/api/requests/{rid}/attachments/{aid}").status_code == 409
    # …but the evidence is still readable by the person who sent it.
    assert req.get(f"/api/requests/{rid}/attachments/{aid}").status_code == 200


# --- deletion ---
def test_deleting_an_attachment_removes_the_bytes(client_as):
    c = client_as(REQUESTER)
    rid = _new_request(c)
    aid = _attach(c, rid, "bracket.step", b"x").json()["id"]
    with SessionLocal() as db:
        path = service.attachment_path(db.get(RequestAttachment, aid))
    assert path.exists()

    assert c.delete(f"/api/requests/{rid}/attachments/{aid}").status_code == 204
    assert not path.exists()
    assert c.get("/api/requests").json()[0]["attachments"] == []


def test_withdrawing_a_request_takes_its_files_with_it(client_as):
    c = client_as(REQUESTER)
    rid = _new_request(c)
    aid = _attach(c, rid, "bracket.step", b"x").json()["id"]
    with SessionLocal() as db:
        path = service.attachment_path(db.get(RequestAttachment, aid))

    assert c.delete(f"/api/requests/{rid}").status_code == 204
    assert not path.exists()
    with SessionLocal() as db:
        assert db.get(RequestAttachment, aid) is None


def test_download_of_missing_bytes_is_a_404_not_a_500(client_as):
    c = client_as(REQUESTER)
    rid = _new_request(c)
    aid = _attach(c, rid, "bracket.step", b"x").json()["id"]
    with SessionLocal() as db:
        service.attachment_path(db.get(RequestAttachment, aid)).unlink()
    assert c.get(f"/api/requests/{rid}/attachments/{aid}").status_code == 404
