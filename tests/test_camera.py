"""Live view (#26).

The live view used to be go2rtc's own player page in an iframe on port 1984,
which only worked where that port happened to be published and reachable. It's
now an MJPEG stream proxied through the app's own origin, which needs two things
to hold: go2rtc must be told to produce an MJPEG transcode per printer (a plain
<img> can't decode the H.264 restream), and the endpoint must refuse cleanly —
not hang or 500 — when there's no camera to proxy.
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.config import settings
from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from camera import manager as cam
from camera import router as cam_router
from printers.models import Printer


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


def _printer(db, model="H2D", **kw) -> Printer:
    p = Printer(name=kw.pop("name", "P1"), model=model,
                ip_address="10.0.3.90", access_code="abcd1234", **kw)
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


# --- stream naming / sources ------------------------------------------------
def test_mjpeg_is_a_separate_stream_from_the_restream():
    """Separate names matter: go2rtc only runs the transcode while that stream
    has a consumer, so nobody watching costs no ffmpeg process."""
    assert cam.stream_name(3) == "printer-3"
    assert cam.mjpeg_stream_name(3) == "printer-3-mjpeg"


def test_mjpeg_source_transcodes_the_restream_with_the_configured_args(monkeypatch):
    monkeypatch.setattr(settings, "go2rtc_mjpeg_args", "-r 6 -q:v 7")
    assert cam.mjpeg_source(2) == "ffmpeg:printer-2#video=mjpeg#raw=-r 6 -q:v 7"


def test_mjpeg_source_without_args_is_a_bare_transcode(monkeypatch):
    """Empty args = full rate/size; the '#raw=' fragment must not be emitted at
    all, or ffmpeg gets an empty argument list."""
    monkeypatch.setattr(settings, "go2rtc_mjpeg_args", "  ")
    assert cam.mjpeg_source(2) == "ffmpeg:printer-2#video=mjpeg"


def test_mjpeg_url_points_at_the_internal_go2rtc_api(monkeypatch):
    monkeypatch.setattr(settings, "go2rtc_api", "127.0.0.1:1984")
    assert cam.manager.mjpeg_url(7) == (
        "http://127.0.0.1:1984/api/stream.mjpeg?src=printer-7-mjpeg")


# --- generated go2rtc config ------------------------------------------------
def _write_config_for(db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "go2rtc_config", tmp_path / "go2rtc.yaml")
    monkeypatch.setattr(cam, "SessionLocal", lambda: _NoCloseSession(db))
    cam.manager._write_config()
    return settings.go2rtc_config_path.read_text(encoding="utf-8")


class _NoCloseSession:
    """Hands the test's session to code that owns it with a `with` block."""

    def __init__(self, session):
        self._s = session

    def __enter__(self):
        return self._s

    def __exit__(self, *exc):
        return False


def test_config_has_a_restream_and_a_transcode_per_printer(db, monkeypatch, tmp_path):
    _printer(db, name="Alpha")
    _printer(db, name="Beta")
    text = _write_config_for(db, monkeypatch, tmp_path)
    assert "  printer-1: rtsps://bblp:abcd1234@10.0.3.90:322/streaming/live/1" in text
    assert "  printer-1-mjpeg: \"ffmpeg:printer-1#video=mjpeg" in text
    assert "  printer-2-mjpeg: \"ffmpeg:printer-2#video=mjpeg" in text


def test_transcode_source_is_quoted(db, monkeypatch, tmp_path):
    """The source contains '#' and spaces — unquoted, YAML reads the rest of the
    line as a comment and go2rtc silently gets a source with no arguments."""
    monkeypatch.setattr(settings, "go2rtc_mjpeg_args", "-r 6 -vf scale=-2:720")
    _printer(db)
    line = [ln for ln in _write_config_for(db, monkeypatch, tmp_path).splitlines()
            if "mjpeg" in ln][0]
    assert line == '  printer-1-mjpeg: "ffmpeg:printer-1#video=mjpeg#raw=-r 6 -vf scale=-2:720"'


def test_printer_without_a_lan_camera_gets_neither_stream(db, monkeypatch, tmp_path):
    _printer(db, model="A1")
    text = _write_config_for(db, monkeypatch, tmp_path)
    assert "printer-1" not in text


def test_disabled_printer_is_left_out(db, monkeypatch, tmp_path):
    _printer(db, enabled=False)
    assert "printer-1" not in _write_config_for(db, monkeypatch, tmp_path)


# --- endpoints --------------------------------------------------------------
def test_camera_info_advertises_our_own_url(db, monkeypatch):
    """The page must never be handed a go2rtc host/port again."""
    p = _printer(db)
    monkeypatch.setattr(cam.manager, "is_running", lambda: True)
    info = cam_router.camera_info(p.id, db)
    assert info["available"] is True
    assert info["url"] == f"/api/printers/{p.id}/camera/stream.mjpeg"
    assert "port" not in info


def test_camera_info_explains_a_model_with_no_stream(db, monkeypatch):
    p = _printer(db, model="A1")
    monkeypatch.setattr(cam.manager, "is_running", lambda: True)
    info = cam_router.camera_info(p.id, db)
    assert info["available"] is False
    assert "no LAN RTSP" in info["reason"]


def test_camera_info_says_a_disabled_printer_has_no_stream(db, monkeypatch):
    """sync() writes go2rtc.yaml from the *enabled* printers only (see
    test_disabled_printer_is_left_out above), so the stream genuinely isn't
    there — but `available` ignored `enabled` and the page kept a working Live
    button. Clicking it reached the proxy, asked go2rtc for a stream that does
    not exist, and reported "Live stream dropped — close and reopen to retry":
    advice that can never succeed (#F17).
    """
    p = _printer(db, enabled=False)
    monkeypatch.setattr(cam.manager, "is_running", lambda: True)
    info = cam_router.camera_info(p.id, db)
    assert info["available"] is False
    assert "disabled" in info["reason"]


def _stream(printer_id, db):
    return asyncio.run(cam_router.camera_stream(printer_id, db))


def test_stream_404s_for_an_unknown_printer(db):
    with pytest.raises(HTTPException) as e:
        _stream(999, db)
    assert e.value.status_code == 404


def test_stream_503s_for_a_model_with_no_camera(db):
    p = _printer(db, model="P1S")
    with pytest.raises(HTTPException) as e:
        _stream(p.id, db)
    assert e.value.status_code == 503


def test_stream_503s_when_go2rtc_is_not_running(db, monkeypatch):
    """No connection is attempted at all — the browser gets an error instead of
    an <img> hanging on a socket that will never produce a frame."""
    p = _printer(db)
    monkeypatch.setattr(cam.manager, "is_running", lambda: False)
    with pytest.raises(HTTPException) as e:
        _stream(p.id, db)
    assert e.value.status_code == 503
