"""Measuring a design file without slicing it (#48).

The approver's question is "how big is this and which machine takes it", and the
only source is the file itself. These fix the shape of the answer per format —
including the two places it is deliberately not exact: STEP is measured from CAD
control points, and STL has no units to read.
"""
from __future__ import annotations

import io
import json
import struct
import zipfile
from pathlib import Path

import pytest

from files.geometry import measure
from printers import hardware

FIXTURE = Path(__file__).parent / "fixtures" / "sample.gcode.3mf"


def _binary_stl(triangles: list[tuple[tuple[float, float, float], ...]]) -> bytes:
    out = [b"a solid, in binary".ljust(80, b"\0"), struct.pack("<I", len(triangles))]
    for tri in triangles:
        out.append(struct.pack("<12fH", 0.0, 0.0, 1.0,
                               *tri[0], *tri[1], *tri[2], 0))
    return b"".join(out)


def _box_triangles(x, y, z):
    """Two triangles spanning the corners of an x*y*z box — enough for a bbox."""
    return [((0, 0, 0), (x, 0, 0), (x, y, 0)),
            ((0, 0, z), (x, y, z), (0, y, z))]


# --- STL --------------------------------------------------------------------
def test_binary_stl_bounding_box():
    m = measure(_binary_stl(_box_triangles(10, 20, 30)), "part.stl")
    assert m.ok and m.size_mm == (10.0, 20.0, 30.0)
    assert m.triangles == 2
    # STL carries no unit anywhere in the format; every slicer assumes mm and so
    # does this, but it says so rather than implying it measured them.
    assert "assumed" in (m.units or "")


def test_binary_stl_ignores_the_facet_normal():
    """A normal is a direction, not a point — counting it as one would inflate
    every box by up to 1 mm in each axis."""
    data = bytearray(_binary_stl(_box_triangles(10, 20, 30)))
    # Point the first facet's normal well outside the model.
    struct.pack_into("<3f", data, 84, -500.0, -500.0, -500.0)
    assert measure(bytes(data), "part.stl").size_mm == (10.0, 20.0, 30.0)


def test_ascii_stl_bounding_box():
    ascii_stl = b"""solid box
 facet normal 0 0 1
  outer loop
   vertex 0 0 0
   vertex 12.5 0 0
   vertex 12.5 4 2.25
  endloop
 endfacet
endsolid box
"""
    m = measure(ascii_stl, "part.stl")
    assert m.ok and m.size_mm == (12.5, 4.0, 2.25)
    assert m.triangles == 1


def test_an_ascii_stl_is_not_read_as_binary():
    """Bytes 80-84 of an ASCII STL are just text, and can unpack to a plausible
    triangle count — the text marker has to win."""
    padded = b"solid " + b"x" * 120 + b"\n facet normal 0 0 1\n  vertex 1 2 3\n"
    assert measure(padded, "part.stl").ok


def test_an_empty_file_is_reported_not_raised():
    m = measure(b"", "part.stl")
    assert not m.ok and "empty" in (m.error or "")


def test_garbage_is_reported_not_raised():
    m = measure(b"this is not a mesh at all", "part.stl")
    assert not m.ok and m.error


# --- 3MF --------------------------------------------------------------------
_NS = 'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'


def _project_3mf(unit="millimeter", transform=None, size=(10, 20, 30)) -> bytes:
    x, y, z = size
    item = (f'<item objectid="1" transform="{transform}"/>' if transform
            else '<item objectid="1"/>')
    model = f"""<?xml version="1.0"?>
<model {_NS} unit="{unit}">
 <resources>
  <object id="1" type="model"><mesh><vertices>
    <vertex x="0" y="0" z="0"/><vertex x="{x}" y="0" z="0"/>
    <vertex x="{x}" y="{y}" z="{z}"/>
  </vertices><triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object>
 </resources>
 <build>{item}</build>
</model>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("3D/3dmodel.model", model)
    return buf.getvalue()


def test_3mf_project_bounding_box():
    m = measure(_project_3mf(), "widget.3mf")
    assert m.ok and m.size_mm == (10.0, 20.0, 30.0)
    assert m.triangles == 1 and m.units == "millimeter"
    assert m.sliced is False


def test_3mf_units_are_honoured():
    """A 3mf authored in inches is not a 10 mm part."""
    m = measure(_project_3mf(unit="inch", size=(1, 2, 3)), "widget.3mf")
    assert m.size_mm == (25.4, 50.8, 76.2)


def test_3mf_build_transform_is_applied():
    """Measured as placed: a part scaled x2 on the plate prints twice the size."""
    scale2 = "2 0 0 0 2 0 0 0 2 0 0 0"
    m = measure(_project_3mf(transform=scale2), "widget.3mf")
    assert m.size_mm == (20.0, 40.0, 60.0)


def test_3mf_translation_does_not_change_the_size():
    moved = "1 0 0 0 1 0 0 0 1 100 100 5"
    assert measure(_project_3mf(transform=moved), "w.3mf").size_mm == (10.0, 20.0, 30.0)


@pytest.mark.skipif(not FIXTURE.exists(), reason="no sample 3mf fixture")
def test_a_sliced_export_says_so_instead_of_guessing():
    """A sliced 3mf has no model mesh — its real figures come from
    `threemf.analyze`, and the caller is told to go there."""
    m = measure(FIXTURE.read_bytes(), "sample.3mf")
    assert m.sliced is True
    assert not m.ok            # nothing to measure, and it doesn't pretend


# --- STEP -------------------------------------------------------------------
def _step(points, extra="") -> bytes:
    body = "".join(
        f"#{i+10}=CARTESIAN_POINT('',({x},{y},{z}));\n"
        for i, (x, y, z) in enumerate(points))
    return (f"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n{extra}{body}"
            "ENDSEC;\nEND-ISO-10303-21;\n").encode()


def test_step_bounding_box_is_approximate_but_present():
    m = measure(_step([(0, 0, 0), (40, 10, 2.5), (-10, 5, 0)]), "bracket.step")
    assert m.ok and m.size_mm == (50.0, 10.0, 2.5)
    # BREP has no mesh: the box comes off the explicit points, which for spline
    # geometry can sit outside the surface. Flagged rather than quietly trusted.
    assert m.approximate is True


def test_step_in_inches_is_converted():
    m = measure(_step([(0, 0, 0), (1, 2, 3)],
                      extra="#1=CONVERSION_BASED_UNIT('INCH',#2);\n"), "b.stp")
    assert m.units == "inch" and m.size_mm == (25.4, 50.8, 76.2)


def test_step_two_dimensional_points_are_not_model_coordinates():
    """Parameter-space points on a surface are 2D CARTESIAN_POINTs; treating them
    as coordinates would fold a stray parametric value into the box."""
    data = _step([(0, 0, 0), (5, 5, 5)],
                 extra="#9=CARTESIAN_POINT('',(9999.0,9999.0));\n")
    assert measure(data, "b.step").size_mm == (5.0, 5.0, 5.0)


def test_a_non_step_file_named_step_is_reported():
    m = measure(b"just some text, no header", "bracket.step")
    assert not m.ok and "STEP" in (m.error or "")


# --- placement (#48) --------------------------------------------------------
def test_fits_tries_both_plate_orientations():
    """A long part turned 90 degrees on the bed is the same part."""
    assert hardware.fits("X1C", (240, 100, 50)) is True
    assert hardware.fits("X1C", (100, 240, 50)) is True


def test_fits_refuses_what_is_too_tall():
    assert hardware.fits("X1C", (50, 50, 300)) is False
    assert hardware.fits("H2D", (50, 50, 300)) is True


def test_fits_keeps_a_margin_off_the_bed_edge():
    """Nothing prints hard against the edge — brim, prime tower and toolhead
    clearance all need room, so a part the exact width of the bed doesn't fit."""
    x, y, z = hardware.BUILD_VOLUMES["X1C"]
    assert hardware.fits("X1C", (x, y, z)) is False
    assert hardware.fits("X1C", (x - hardware.EDGE_MARGIN_MM,
                                 y - hardware.EDGE_MARGIN_MM, z)) is True


def test_an_unknown_model_or_size_has_no_verdict():
    """"Unknown" is not "no" — a wrong fit verdict is worse than none."""
    assert hardware.fits("SomeOtherPrinter", (10, 10, 10)) is None
    assert hardware.fits("X1C", None) is None
