"""Printing the file the requester actually sent (#60).

Most attachments can't be printed and never could: there is no slicer here, so a
STEP or an STL is a handoff. An already-sliced `.gcode.3mf` is the case that was
being handled as though it were one anyway — the approver downloaded it and
uploaded the identical bytes back before the queue would take it. These tests
pin the shortcut and, just as much, its edges: what must still be refused, who
may do it, and that a promoted file is an ordinary library revision afterwards.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from auth.models import ADMIN, OPERATOR, REQUESTER
from core.database import SessionLocal
from files.models import PrintFile

FIXTURE = Path(__file__).parent / "fixtures" / "sample.gcode.3mf"
pytestmark = pytest.mark.skipif(not FIXTURE.exists(),
                                reason="no sample 3mf fixture")


def _request_with(client, name, data, **kw):
    body = {"part_text": "a widget", "quantity": 1, **kw}
    rid = client.post("/api/requests", json=body).json()["id"]
    att = client.post(f"/api/requests/{rid}/attachments",
                      files={"file": (name, data, "application/octet-stream")})
    assert att.status_code == 201, att.text
    return rid, att.json()["id"]


def _promote(client, rid, aid):
    return client.post(f"/api/requests/{rid}/attachments/{aid}/promote")


# --- the shortcut -----------------------------------------------------------
def test_a_sliced_attachment_becomes_a_verified_library_file(client_as):
    c = client_as(OPERATOR)
    rid, aid = _request_with(c, "clip.gcode.3mf", FIXTURE.read_bytes())

    resp = _promote(c, rid, aid)
    assert resp.status_code == 201, resp.text
    pf = resp.json()
    # Verified, with the plate metadata the queue needs — not a bare row.
    assert pf["verified"] is True
    assert pf["quantity_per_print"] >= 1
    assert pf["plate_count"] >= 1
    assert pf["original_filename"] == "clip.gcode.3mf"
    # And it's in the library, so the approve dropdown can see it.
    assert pf["id"] in [f["id"] for f in c.get("/api/files").json()]


def test_the_promoted_file_can_be_approved_straight_away(client_as):
    """The point of the whole thing: attach, promote, approve, and there is a
    real job on the queue against those bytes."""
    c = client_as(ADMIN)
    rid, aid = _request_with(c, "clip.gcode.3mf", FIXTURE.read_bytes(),
                             quantity=1)
    fid = _promote(c, rid, aid).json()["id"]

    resp = c.post(f"/api/requests/{rid}/approve",
                  json={"file_id": fid, "printer_id": None, "copies": 1})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "approved"
    # The decision note names the file (#54), which is now the requester's own.
    assert "clip.gcode.3mf" in resp.json()["decision_note"]
    jobs = c.get("/api/jobs").json()
    assert [j["file_id"] for j in jobs] == [fid]


def test_the_bytes_are_not_copied_twice(client_as):
    """`save_upload` dedupes on sha256, so promoting a file the library already
    holds hands back the revision that's there instead of a twin."""
    c = client_as(OPERATOR)
    data = FIXTURE.read_bytes()
    up = c.post("/api/files/upload",
                files={"file": ("clip.gcode.3mf", data, "application/octet-stream")})
    assert up.status_code == 201, up.text

    rid, aid = _request_with(c, "clip.gcode.3mf", data)
    assert _promote(c, rid, aid).json()["id"] == up.json()["id"]
    with SessionLocal() as db:
        assert db.query(PrintFile).count() == 1


def test_promoting_twice_is_idempotent(client_as):
    """A second click — or a retried POST — must not fork the library."""
    c = client_as(OPERATOR)
    rid, aid = _request_with(c, "clip.gcode.3mf", FIXTURE.read_bytes())
    first = _promote(c, rid, aid).json()["id"]
    assert _promote(c, rid, aid).json()["id"] == first
    with SessionLocal() as db:
        assert db.query(PrintFile).count() == 1


def test_it_lands_on_the_part_the_request_named(client_as):
    """"Here's a new version of the bracket" is a part *and* a file, and that
    combination is the one place the request itself says where this belongs."""
    c = client_as(OPERATOR)
    part = c.post("/api/parts", json={"name": "bracket"})
    assert part.status_code == 201, part.text
    pid = part.json()["id"]
    rid, aid = _request_with(c, "unrelated-name.gcode.3mf", FIXTURE.read_bytes(),
                             part_id=pid, part_text=None)
    assert _promote(c, rid, aid).json()["part_id"] == pid


def test_with_no_part_named_one_is_derived_from_the_filename(client_as):
    c = client_as(OPERATOR)
    rid, aid = _request_with(c, "tray clip.gcode.3mf", FIXTURE.read_bytes())
    pf = _promote(c, rid, aid).json()
    assert pf["part_id"]
    names = {p["id"]: p["name"] for p in c.get("/api/parts").json()}
    assert names[pf["part_id"]] == "tray clip"


# --- what still has to go through the slicer --------------------------------
def test_an_stl_is_refused_and_says_why(client_as):
    """No toolpaths in it, and no slicer here to make any. The refusal has to
    name the next step, not just fail."""
    import struct
    stl = (b"h".ljust(80, b"\0") + struct.pack("<I", 1)
           + struct.pack("<12fH", 0, 0, 1, 0, 0, 0, 30, 0, 0, 30, 40, 5, 0))
    c = client_as(OPERATOR)
    rid, aid = _request_with(c, "bracket.stl", stl)
    resp = _promote(c, rid, aid)
    assert resp.status_code == 400
    assert "slice" in resp.json()["detail"].lower()
    assert c.get("/api/files").json() == []


def test_a_step_is_refused(client_as):
    c = client_as(OPERATOR)
    rid, aid = _request_with(c, "bracket.step", b"ISO-10303-21;")
    assert _promote(c, rid, aid).status_code == 400


def test_an_unsliced_3mf_project_is_refused_and_leaves_nothing_behind(client_as):
    """The extension alone can't be trusted: a Bambu *project* is also a `.3mf`.
    `save_upload` keeps an unverified upload on purpose, so the parse has to
    happen before it — otherwise a refusal still litters the library with a dead
    row and an auto-created part."""
    c = client_as(OPERATOR)
    rid, aid = _request_with(c, "project.3mf", b"PK\x03\x04 not really a zip")
    resp = _promote(c, rid, aid)
    assert resp.status_code == 400
    assert "sliced" in resp.json()["detail"]
    assert c.get("/api/files").json() == []
    assert c.get("/api/parts").json() == []


def test_missing_bytes_are_a_400_not_a_500(client_as):
    from queue_requests import service as req_service

    c = client_as(OPERATOR)
    rid, aid = _request_with(c, "clip.gcode.3mf", FIXTURE.read_bytes())
    with SessionLocal() as db:
        req_service.attachment_path(req_service.get_attachment(db, aid)).unlink()
    assert _promote(c, rid, aid).status_code == 400


# --- who may do it ----------------------------------------------------------
def test_a_requester_cannot_put_their_own_file_in_the_library(client_as):
    """The whole trust model of the inbox: a requester asks, an approver decides.
    Promoting is a library write, so it is the approver's click even though the
    bytes came from the requester."""
    r = client_as(REQUESTER, username="promoter")
    rid, aid = _request_with(r, "clip.gcode.3mf", FIXTURE.read_bytes())
    assert _promote(r, rid, aid).status_code == 403
    with SessionLocal() as db:
        assert db.query(PrintFile).count() == 0


def test_an_attachment_from_another_request_is_a_404(client_as):
    """Same parent check every other attachment route makes."""
    c = client_as(OPERATOR)
    rid, aid = _request_with(c, "clip.gcode.3mf", FIXTURE.read_bytes())
    other = c.post("/api/requests",
                   json={"part_text": "something else", "quantity": 1}).json()["id"]
    assert _promote(c, other, aid).status_code == 404


# --- the label in the inbox -------------------------------------------------
def test_a_sliced_export_is_labelled_as_one(client_as):
    """"3mf project" on a file that is a finished print sends the approver to the
    slicer for nothing."""
    c = client_as(REQUESTER, username="labeller")
    _, aid = _request_with(c, "clip.gcode.3mf", FIXTURE.read_bytes())
    atts = c.get("/api/requests").json()[0]["attachments"]
    assert [a["kind"] for a in atts if a["id"] == aid] == ["sliced 3mf"]
