"""A 3mf member is never read on trust (#58).

Every path that looks inside an uploaded zip used to call `zf.read(name)`, which
decompresses the whole member with no ceiling. `max_upload_mb` bounds the
*compressed* upload at 200 MB; a compression ratio turns that into as much
memory as the attacker likes. The app is a single process, so an OOM is not a
failed request — it is the app going away for everyone mid-print, JobMonitor
included.

It is also not a self-inflicted wound: uploading is open to `requester`, the
lowest-privileged role, and a request attachment is parsed server-side when an
**approver** opens the inspect dialog.

The zips below are real bombs, built here rather than described: a few hundred
bytes on disk, hundreds of megabytes if anything decompresses them. Every test
asserts two things — a refusal with a reason, and that the process is still
standing to make it.
"""
from __future__ import annotations

import io
import json
import zipfile

import pytest

from files import geometry, threemf
from files.zipsafe import (
    MAX_CONFIG_BYTES,
    MAX_MODEL_BYTES,
    MemberTooLarge,
    read_member,
)

# 512 MB of one repeated byte. Stored deflated, it is a few hundred bytes on
# disk — the whole point — so building it costs nothing but reading it would
# cost half a gigabyte.
BOMB_BYTES = 512 * 1024 * 1024


def _bomb(zf: zipfile.ZipFile, name: str, size: int = BOMB_BYTES) -> None:
    zf.writestr(name, b"\0" * size, zipfile.ZIP_DEFLATED)


def _slice_info(plates=1) -> str:
    body = "".join(f"""
        <plate>
          <metadata key="index" value="{i}"/>
          <metadata key="prediction" value="3600"/>
          <metadata key="weight" value="20.0"/>
          <object identify_id="1" name="clip" skipped="false"/>
        </plate>""" for i in range(1, plates + 1))
    return f"<config>{body}</config>"


def _valid_3mf(extra=None) -> bytes:
    """A minimal export that parses, so a test can add one bad member to it."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Metadata/slice_info.config", _slice_info())
        zf.writestr("Metadata/plate_1.gcode", "; total layer number: 25\n")
        if extra:
            extra(zf)
    return buf.getvalue()


# --- the reader itself ------------------------------------------------------ #

def test_an_oversized_member_is_refused_before_it_is_decompressed():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        _bomb(zf, "Metadata/slice_info.config")
    packed = buf.getvalue()

    assert len(packed) < 1024 * 1024, "the bomb should be tiny on disk"
    with zipfile.ZipFile(io.BytesIO(packed)) as zf:
        with pytest.raises(MemberTooLarge):
            read_member(zf, "Metadata/slice_info.config", MAX_CONFIG_BYTES)


def test_the_refusal_says_how_big_and_what_the_limit_was():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        _bomb(zf, "Metadata/slice_info.config")
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        with pytest.raises(MemberTooLarge) as exc:
            read_member(zf, "Metadata/slice_info.config", MAX_CONFIG_BYTES)
    assert "512.0 MB" in str(exc.value) and "4 MB limit" in str(exc.value)


def test_a_member_within_its_cap_still_reads():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Metadata/slice_info.config", "<config/>")
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        assert read_member(zf, "Metadata/slice_info.config",
                           MAX_CONFIG_BYTES) == b"<config/>"


def test_a_missing_member_still_raises_keyerror():
    """Callers already handle KeyError for an absent member; the cap must not
    change that into something else."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.txt", "x")
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        with pytest.raises(KeyError):
            read_member(zf, "Metadata/slice_info.config", MAX_CONFIG_BYTES)


# --- the verification parse (upload, and approving an attachment) ----------- #

def test_a_bomb_in_slice_info_fails_verification_rather_than_the_process():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        _bomb(zf, "Metadata/slice_info.config")
        zf.writestr("Metadata/plate_1.gcode", "; x\n")

    info = threemf.parse_3mf(buf.getvalue())

    assert info.ok is False
    assert "over the" in (info.error or ""), info.error


def test_a_bomb_in_model_settings_does_not_stop_the_file_verifying():
    """That member only supplies gcode/thumbnail paths, and the parse already
    falls back when it is absent — so a bad one must degrade, not fail the
    upload of a file that is otherwise fine."""
    data = _valid_3mf(lambda zf: _bomb(zf, "Metadata/model_settings.config"))

    info = threemf.parse_3mf(data)

    assert info.ok is True
    assert info.plates[0].gcode_path == "Metadata/plate_1.gcode"   # the fallback


def test_the_error_is_recorded_on_the_row_like_any_other_bad_file(tmp_path,
                                                                  monkeypatch):
    """`verify_error` is what the Files page shows, so the reason has to reach
    it rather than being a 500 the uploader can do nothing with."""
    from core.config import settings
    from files import service as files_service

    monkeypatch.setattr(settings, "storage_dir", tmp_path)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        _bomb(zf, "Metadata/slice_info.config")

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from core.database import Base
    import auth.models          # noqa: F401
    import printers.models      # noqa: F401
    import files.models         # noqa: F401
    import jobs.models          # noqa: F401

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, future=True)() as db:
        pf = files_service.save_upload(db, "bomb.gcode.3mf", buf.getvalue())
        assert pf.verified is False
        assert "over the" in (pf.verify_error or ""), pf.verify_error


# --- the inspection parse (#47) --------------------------------------------- #

def test_a_bomb_in_the_bbox_costs_the_footprint_and_nothing_else():
    """The inspector's other answers — the plate figures, the settings — come
    from members that are fine, so one bad one must not blank the page."""
    def add(zf):
        _bomb(zf, "Metadata/plate_1.json")

    report = threemf.analyze(_valid_3mf(add))

    assert report.ok is True
    assert report.plate.footprint_mm is None
    assert report.plate.prediction_s == 3600      # still there


def test_a_real_bbox_is_still_read():
    def add(zf):
        zf.writestr("Metadata/plate_1.json",
                    json.dumps({"bbox_all": [0, 0, 50, 20]}))

    report = threemf.analyze(_valid_3mf(add))
    assert report.plate.bed_footprint_mm == (50.0, 20.0)


def test_a_gcode_head_that_never_ends_is_still_bounded():
    """No CONFIG_BLOCK_END and a config key on every line: the scan used to run
    to the end of a member that can legitimately be hundreds of megabytes,
    filling a dict with a key per line."""
    offered = threemf._MAX_HEAD_LINES + 5_000
    lines = "".join(f"; key_{i} = {i}\n" for i in range(offered))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode",
                    "; CONFIG_BLOCK_START\n" + lines)

    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        _, config = threemf._read_gcode_head(zf, "Metadata/plate_1.gcode")

    # Bounded by the line cap, not by how many keys the file offered.
    assert len(config) <= threemf._MAX_HEAD_LINES
    assert len(config) < offered


def test_a_gcode_head_with_no_newline_at_all_is_bounded_too():
    """One `readline` over a member with no line breaks is the whole member."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode",
                    "; CONFIG_BLOCK_START\n; k = " + "v" * (4 * 1024 * 1024))

    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        _, config = threemf._read_gcode_head(zf, "Metadata/plate_1.gcode")

    for value in config.values():
        assert len(value) <= threemf._MAX_HEAD_LINE_BYTES


# --- measuring an attachment (#48), which an approver triggers -------------- #

def test_a_bomb_model_is_refused_with_something_the_approver_can_act_on():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        _bomb(zf, "3D/3dmodel.model")

    m = geometry.measure(buf.getvalue(), "part.3mf")

    assert m.ok is False
    assert "too big to measure here" in (m.error or "")
    assert "slicer" in (m.error or "")


def test_a_normal_model_still_measures():
    """The cap must not be in the way of the files this is for."""
    model = (
        '<model unit="millimeter" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        '<resources><object id="1" type="model"><mesh><vertices>'
        '<vertex x="0" y="0" z="0"/><vertex x="10" y="20" z="30"/>'
        '<vertex x="0" y="20" z="0"/>'
        '</vertices><triangles>'
        '<triangle v1="0" v2="1" v3="2"/>'
        '</triangles></mesh></object></resources>'
        '<build><item objectid="1"/></build></model>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("3D/3dmodel.model", model)

    m = geometry.measure(buf.getvalue(), "part.3mf")

    assert m.ok is True
    assert m.size_mm == (10.0, 20.0, 30.0)


def test_the_model_cap_is_well_above_a_real_mesh():
    """A guard against tightening this into an outage: 32 MB of 3MF XML is a
    mesh with millions of vertices, far past anything that arrives on a print
    request."""
    assert MAX_MODEL_BYTES >= 16 * 1024 * 1024


# --- the thumbnail endpoint ------------------------------------------------- #

def test_an_oversized_thumbnail_is_not_served(client_as, tmp_path, monkeypatch):
    from core.config import settings
    from core.database import SessionLocal
    from files import service as files_service

    monkeypatch.setattr(settings, "storage_dir", tmp_path)
    operator = client_as("operator")

    def add(zf):
        _bomb(zf, "Metadata/plate_1.png")
        zf.writestr("Metadata/model_settings.config",
                    '<config><plate>'
                    '<metadata key="plater_id" value="1"/>'
                    '<metadata key="thumbnail_file" value="Metadata/plate_1.png"/>'
                    '</plate></config>')

    with SessionLocal() as db:
        pf = files_service.save_upload(db, "bomb.gcode.3mf", _valid_3mf(add))
        file_id = pf.id

    resp = operator.get(f"/api/files/{file_id}/thumbnail")
    assert resp.status_code == 404
