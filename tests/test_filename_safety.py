"""Filenames must be safe to hand to the printer's FTP control channel.

`original_filename` is reused verbatim as the remote name in `STOR <name>`
(printers/ftp_client.upload), so a CR/LF injects a second FTP command and a path
separator escapes the SD card root. Uploads and renames both go through
normalize_filename, and ftp_client re-checks at the chokepoint.
"""
from __future__ import annotations

import pytest

from files.service import normalize_filename
from printers.ftp_client import _check_remote_name


@pytest.mark.parametrize("raw", [
    "evil\r\nDELE important.gcode.3mf",
    "../../escape.gcode.3mf",
    "..\\..\\escape.gcode.3mf",
    "sub/dir/part.gcode.3mf",
    "nul\x00byte.gcode.3mf",
    "bell\x07.gcode.3mf",
])
def test_normalize_strips_unsafe_characters(raw):
    out = normalize_filename(raw)
    assert out.endswith(".gcode.3mf")
    for bad in ("\r", "\n", "/", "\\", "\x00", "\x07"):
        assert bad not in out
    # Whatever survives must pass the chokepoint check.
    _check_remote_name(out)


def test_normalize_keeps_ordinary_names():
    assert normalize_filename("bracket v2.gcode.3mf") == "bracket v2.gcode.3mf"
    assert normalize_filename("plate.3mf") == "plate.gcode.3mf"
    assert normalize_filename("no-extension") == "no-extension.gcode.3mf"


def test_normalize_falls_back_when_nothing_survives():
    assert normalize_filename("///.gcode.3mf") == "untitled.gcode.3mf"
    assert normalize_filename("   ") == "untitled.gcode.3mf"


@pytest.mark.parametrize("bad", [
    "a\r\nDELE x.gcode.3mf",
    "../x.gcode.3mf",
    "dir/x.gcode.3mf",
    "back\\slash.gcode.3mf",
    " leading.gcode.3mf",
    "trailing.gcode.3mf ",
    "",
])
def test_ftp_chokepoint_rejects_unsafe_names(bad):
    with pytest.raises(ValueError):
        _check_remote_name(bad)


def test_ftp_chokepoint_accepts_normal_name():
    _check_remote_name("bracket v2.gcode.3mf")
