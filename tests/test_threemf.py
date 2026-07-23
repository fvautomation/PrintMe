"""Parser tests. The 'real' test runs only if a sample 3mf is present at
tests/fixtures/sample.gcode.3mf (downloaded from the printer during dev)."""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from files.threemf import parse_3mf

FIXTURE = Path(__file__).parent / "fixtures" / "sample.gcode.3mf"


def test_rejects_non_zip():
    info = parse_3mf(b"not a zip file")
    assert not info.ok
    assert "3mf" in (info.error or "")


def test_rejects_zip_without_slice_info():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hello.txt", "hi")
    info = parse_3mf(buf.getvalue())
    assert not info.ok
    assert "slice_info" in (info.error or "")


@pytest.mark.skipif(not FIXTURE.exists(), reason="no sample 3mf fixture")
def test_parses_real_bambu_3mf():
    info = parse_3mf(FIXTURE)
    assert info.ok, info.error
    assert info.plates, "expected at least one plate"
    p = info.plates[0]
    assert p.gcode_path and p.gcode_path.endswith(".gcode")
    assert p.object_count >= 1
    assert p.prediction_s and p.prediction_s > 0
    assert p.weight_g and p.weight_g > 0
    assert info.total_objects >= 1
