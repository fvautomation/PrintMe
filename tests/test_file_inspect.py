"""Looking inside a print file before printing it (#47), and showing the same
report to an approver for a file someone attached to a request (#48).

Runs against the real sample export in tests/fixtures, because the whole point is
what a Bambu Studio `.gcode.3mf` actually contains — a hand-built archive would
only prove that the parser matches the fixture I invented for it. The two figures
worth naming here:

  * the objects' footprint excludes the prime tower, which is on the plate but is
    not part of anything being made;
  * per-filament settings are narrowed to the filaments the plate really uses, so
    a four-slot AMS doesn't report four nozzle temperatures for a two-colour print.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from auth.models import ADMIN, OPERATOR, REQUESTER
from core.database import SessionLocal
from files import service as files_service
from files.threemf import analyze

FIXTURE = Path(__file__).parent / "fixtures" / "sample.gcode.3mf"
pytestmark = pytest.mark.skipif(not FIXTURE.exists(),
                                reason="no sample 3mf fixture")


# --- the parse itself -------------------------------------------------------
def test_analyze_reads_the_plate_geometry():
    a = analyze(FIXTURE)
    assert a.ok, a.error
    p = a.plate
    assert p.index == 1
    assert p.height_mm and p.height_mm > 0      # from the gcode's max_z_height
    assert p.layers and p.layers > 1            # "total layer number"
    assert p.footprint_mm and len(p.footprint_mm) == 2
    assert p.size_mm == (*p.footprint_mm, p.height_mm)


def test_the_prime_tower_is_not_part_of_the_objects_footprint():
    """bbox_all covers the whole bed including the wipe tower; a multi-filament
    plate would otherwise read as far bigger than the parts on it."""
    p = analyze(FIXTURE).plate
    assert p.bed_footprint_mm is not None
    assert p.footprint_mm[1] < p.bed_footprint_mm[1]
    assert [o.name for o in p.objects] == ["Door Cover - Door Slide"]


def test_analyze_reads_the_slicer_settings():
    labels = {label: value for label, value in analyze(FIXTURE).plate.settings}
    assert labels["Print profile"] == "0.30mm Standard @BBL H2S 0.6 nozzle"
    assert labels["Layer height"] == "0.3 mm"
    assert labels["Infill"] == "15%"
    assert labels["Walls"] == "2"
    # Off, and said so: `support_type` keeps its last value when supports are
    # disabled, so reading that key alone reports supports on a plate with none.
    assert labels["Supports"] == "off"


def test_per_filament_settings_are_narrowed_to_the_ones_in_use():
    """The plate uses filaments 2 and 3 of four, so it has two nozzle
    temperatures — not the whole AMS's worth, and not just the first."""
    labels = {label: value for label, value in analyze(FIXTURE).plate.settings}
    assert labels["Nozzle temp"] == "260 / 270 \N{DEGREE SIGN}C"
    assert labels["Bed temp"] == "90 \N{DEGREE SIGN}C"      # duplicates collapse


def test_an_unknown_plate_falls_back_to_the_first():
    assert analyze(FIXTURE, plate=7).plate.index == 1


def test_a_file_that_is_not_a_3mf_reports_why():
    a = analyze(b"not a zip at all")
    assert not a.ok and a.error and a.plate is None


# --- the endpoint ----------------------------------------------------------
def _upload(client):
    resp = client.post("/api/files/upload", files={
        "file": ("sample.gcode.3mf", FIXTURE.read_bytes(),
                 "application/octet-stream")})
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def test_analysis_endpoint_returns_a_full_report(client_as):
    c = client_as(OPERATOR)
    pf = _upload(c)
    body = c.get(f"/api/files/{pf['id']}/analysis").json()
    assert body["ok"] is True
    assert body["plate"]["prediction_s"] > 0
    assert body["plate"]["settings"], "expected the settings sheet"
    assert body["plate_indexes"] == [1]
    assert body["file"]["name"] == "sample.gcode.3mf"
    # Which machines it fits — the placement half of the question (#48).
    verdicts = {f["model"]: f["fits"] for f in body["plate"]["fits"]}
    assert verdicts["H2D"] is True


def test_analysis_of_an_unverified_file_explains_itself(client_as):
    """Nothing was parsed out of it, so there is nothing to show — and the verify
    error is the answer the person is actually looking for."""
    c = client_as(OPERATOR)
    resp = c.post("/api/files/upload",
                  files={"file": ("broken.3mf", b"not a zip", "application/octet-stream")})
    pf = resp.json()
    body = c.get(f"/api/files/{pf['id']}/analysis").json()
    assert body["ok"] is False and body["error"]
    assert body["plate"] is None


def test_analysis_is_staff_only(client_as):
    c = client_as(OPERATOR)
    pf = _upload(c)
    r = client_as(REQUESTER, username="just-asking")
    assert r.get(f"/api/files/{pf['id']}/analysis").status_code == 403


def test_thumbnail_can_be_asked_for_a_specific_plate(client_as):
    c = client_as(OPERATOR)
    pf = _upload(c)
    ok = c.get(f"/api/files/{pf['id']}/thumbnail?plate=1")
    assert ok.status_code == 200 and ok.headers["content-type"] == "image/png"
    # An index the file doesn't have falls back to its first plate rather than
    # 404ing a preview that does exist.
    assert c.get(f"/api/files/{pf['id']}/thumbnail?plate=9").status_code == 200


def test_one_plate_run_is_reported_separately_from_the_file_total(client_as):
    """`total_time_s` sums every plate in the export; a job prints one (#44)."""
    c = client_as(OPERATOR)
    pf = _upload(c)
    assert pf["plate_time_s"] and pf["plate_time_s"] <= pf["total_time_s"]
    assert pf["plate_weight_g"] and pf["plate_weight_g"] <= pf["total_weight_g"]


# --- the approver's view of an attachment (#48) -----------------------------
def _request_with(client, name, data):
    rid = client.post("/api/requests",
                      json={"part_text": "a widget", "quantity": 1}).json()["id"]
    att = client.post(f"/api/requests/{rid}/attachments",
                      files={"file": (name, data, "application/octet-stream")})
    assert att.status_code == 201, att.text
    return rid, att.json()["id"]


def test_an_attached_sliced_3mf_gets_the_whole_print_report(client_as):
    c = client_as(ADMIN)
    rid, aid = _request_with(c, "sample.3mf", FIXTURE.read_bytes())
    body = c.get(f"/api/requests/{rid}/attachments/{aid}/analysis").json()
    assert body["measurement"]["sliced"] is True
    assert body["slice_report"]["ok"] is True
    assert body["slice_report"]["plate"]["prediction_s"] > 0
    assert body["slice_report"]["plate"]["settings"]


def test_an_attached_stl_is_measured(client_as):
    import struct
    stl = (b"h".ljust(80, b"\0") + struct.pack("<I", 1)
           + struct.pack("<12fH", 0, 0, 1, 0, 0, 0, 30, 0, 0, 30, 40, 5, 0))
    c = client_as(ADMIN)
    rid, aid = _request_with(c, "bracket.stl", stl)
    body = c.get(f"/api/requests/{rid}/attachments/{aid}/analysis").json()
    assert body["measurement"]["size_mm"] == [30.0, 40.0, 5.0]
    assert body["slice_report"] is None          # nothing sliced it
    assert {f["model"]: f["fits"] for f in body["measurement"]["fits"]}["A1"] is True


def test_measuring_an_attachment_is_staff_only(client_as):
    """A requester may read their own attachment back; measuring it is the
    approver's question, and it reads the whole file off disk."""
    staff = client_as(ADMIN)
    rid, aid = _request_with(staff, "bracket.stl", b"x" * 200)
    r = client_as(REQUESTER, username="asker")
    assert r.get(f"/api/requests/{rid}/attachments/{aid}/analysis").status_code == 403


def test_an_unreadable_attachment_reports_instead_of_failing(client_as):
    c = client_as(ADMIN)
    rid, aid = _request_with(c, "bracket.step", b"nonsense, not a step file")
    body = c.get(f"/api/requests/{rid}/attachments/{aid}/analysis").json()
    assert body["measurement"]["ok"] is False
    assert body["measurement"]["error"]


def test_analysis_refuses_an_attachment_from_another_request(client_as):
    """The parent id is checked, not just routed on — the same rule the download
    route follows."""
    c = client_as(ADMIN)
    rid, aid = _request_with(c, "a.stl", b"x" * 100)
    other = c.post("/api/requests",
                   json={"part_text": "something else", "quantity": 1}).json()["id"]
    assert c.get(f"/api/requests/{other}/attachments/{aid}/analysis").status_code == 404


def test_a_deleted_file_on_disk_is_a_404_not_a_500(client_as):
    c = client_as(ADMIN)
    rid, aid = _request_with(c, "a.stl", b"x" * 100)
    with SessionLocal() as db:
        from queue_requests import service as req_service
        att = req_service.get_attachment(db, aid)
        req_service.attachment_path(att).unlink()
    assert c.get(f"/api/requests/{rid}/attachments/{aid}/analysis").status_code == 404


def test_uploads_land_where_the_analysis_looks_for_them(client_as):
    """Guards the one assumption the endpoint makes about storage: it re-opens
    the stored bytes by path rather than keeping anything in the row."""
    c = client_as(OPERATOR)
    pf = _upload(c)
    with SessionLocal() as db:
        stored = files_service.stored_path(files_service.get_file(db, pf["id"]))
    assert stored.exists()
