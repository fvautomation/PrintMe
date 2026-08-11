"""Measure a design file without slicing it (#48).

An approver looking at "please print 40 of these, here's my STL" needs to know
how big the thing is before they can decide anything: whether it fits a machine
at all, whether it's a 20-minute clip or a two-day housing, whether it should go
on the big printer. None of that is in the request — and the app has no slicer,
so the only source is the file itself.

So this measures the *geometry*: a bounding box in millimetres, and how the file
says it's built. Deliberately not a slicer and not a renderer — no volume, no
print time, no support analysis. A bounding box answers the placement question,
and everything else is a judgement the approver was already making.

Per format:

  * **STL** (binary or ASCII) — exact. Every vertex is read; STL carries no
    units, so millimetres are assumed, which is what every slicer assumes too.
  * **3MF** — exact, and unit-aware (`<model unit=…>`). Build transforms are
    applied, so a rotated or scaled instance measures as placed. A *sliced*
    Bambu export is detected and handed to `threemf.analyze` instead, which
    knows far more about it.
  * **STEP** — approximate. STEP is boundary representation: there is no mesh to
    measure, so the box is taken over the file's explicit `CARTESIAN_POINT`
    coordinates. For the planar/cylindrical geometry of a mechanical part that is
    the right answer; spline control points can sit slightly outside the surface
    they define, so the figure is flagged `approximate` and shown as "about".

Framework-agnostic and unit-testable: everything here takes bytes or a path.
"""
from __future__ import annotations

import io
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path

from files.zipsafe import MAX_MODEL_BYTES, MemberTooLarge, read_member

# 3MF core namespace. The spec pins it, so matching on it (rather than stripping
# every namespace) keeps a same-named element from some other schema out.
_3MF_NS = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"

# `<model unit="...">` -> millimetres per unit. The 3MF default is millimetre.
_UNIT_MM = {"micron": 0.001, "millimeter": 1.0, "centimeter": 10.0,
            "inch": 25.4, "foot": 304.8, "meter": 1000.0}

# A component tree deeper than this is either pathological or a cycle a
# hand-built file could contain; either way, stop rather than recurse forever.
_MAX_DEPTH = 8


@dataclass
class Measurement:
    """What could be worked out about a design file. `ok` gates everything else."""
    kind: str                           # "stl" / "3mf" / "step" / the extension
    ok: bool = False
    error: str | None = None
    # Bounding box in millimetres, (x, y, z) — the part's own extent, not the
    # bed footprint it would be given.
    size_mm: tuple[float, float, float] | None = None
    triangles: int | None = None        # meshes only
    objects: int | None = None          # bodies / build items the file declares
    # What the source said its units were, once known. STL never says.
    units: str | None = None
    # True when the box is derived rather than measured — see the STEP note.
    approximate: bool = False
    # A 3MF that is a sliced Bambu export, not a project: `threemf.analyze` has
    # the real answers for it (time, filament, settings), so the caller should
    # ask that instead of treating this as the whole story.
    sliced: bool = False

    @property
    def longest_mm(self) -> float | None:
        return round(max(self.size_mm), 1) if self.size_mm else None


def _fail(kind: str, error: str) -> Measurement:
    return Measurement(kind=kind, ok=False, error=error)


def extension_of(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return "stl" if ext == "stl" else "step" if ext in ("step", "stp") else ext


def measure(data: bytes, filename: str) -> Measurement:
    """Measure `data`, dispatching on what `filename` says it is.

    The extension is the dispatch, not a trust boundary — each parser validates
    its own input and reports a plain error rather than raising, because this is
    called on a file someone else uploaded and "we couldn't read it" is a normal
    outcome that belongs on screen.
    """
    kind = extension_of(filename)
    if not data:
        return _fail(kind, "the file is empty")
    try:
        if kind == "stl":
            return _measure_stl(data)
        if kind == "3mf":
            return _measure_3mf(data)
        if kind == "step":
            return _measure_step(data)
    except Exception as exc:                                    # noqa: BLE001
        # A malformed upload must not 500 the approver's page. The message is
        # shown, so it says what was being attempted.
        return _fail(kind, f"could not read this {kind or 'file'}: {exc}")
    return _fail(kind, f"no measurement for a .{kind} file" if kind
                 else "unknown file type")


def measure_path(path: str | Path, filename: str) -> Measurement:
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        return _fail(extension_of(filename), f"file is not readable: {exc}")
    return measure(data, filename)


# --- bounding box bookkeeping ---
class _Box:
    """Running min/max over points. Empty until something is added."""

    __slots__ = ("lo", "hi", "n")

    def __init__(self) -> None:
        self.lo = [float("inf")] * 3
        self.hi = [float("-inf")] * 3
        self.n = 0

    def add(self, x: float, y: float, z: float) -> None:
        self.n += 1
        for i, v in enumerate((x, y, z)):
            if v < self.lo[i]:
                self.lo[i] = v
            if v > self.hi[i]:
                self.hi[i] = v

    def size(self, scale: float = 1.0) -> tuple[float, float, float] | None:
        if not self.n:
            return None
        return tuple(round((self.hi[i] - self.lo[i]) * scale, 2)  # type: ignore
                     for i in range(3))


# --- STL ---
# One binary triangle: 3 floats of normal, 9 of vertices, 1 uint16 attribute.
# Exactly 50 bytes with '<' (no alignment padding), which is what lets
# iter_unpack stride the whole array in C instead of a slice per triangle.
_STL_TRI = struct.Struct("<12fH")
_STL_HEADER = 84                    # 80-byte comment + uint32 triangle count


def _measure_stl(data: bytes) -> Measurement:
    count = (struct.unpack_from("<I", data, 80)[0]
             if len(data) >= _STL_HEADER else 0)
    binary = len(data) >= _STL_HEADER + 50 * count and count > 0
    # An ASCII STL also has bytes at offset 80, which may read as a plausible
    # count, so the text marker wins when it's there.
    if data[:5].lower() == b"solid" and b"facet" in data[:2048]:
        binary = False
    return _stl_binary(data, count) if binary else _stl_ascii(data)


def _stl_binary(data: bytes, count: int) -> Measurement:
    box = _Box()
    body = memoryview(data)[_STL_HEADER:_STL_HEADER + 50 * count]
    for rec in _STL_TRI.iter_unpack(body):
        # rec[0:3] is the facet normal — a direction, not a point on the model.
        box.add(rec[3], rec[4], rec[5])
        box.add(rec[6], rec[7], rec[8])
        box.add(rec[9], rec[10], rec[11])
    size = box.size()
    if size is None:
        return _fail("stl", "the mesh has no triangles")
    return Measurement(kind="stl", ok=True, size_mm=size, triangles=count,
                       objects=1, units="mm (assumed)")


_ASCII_VERTEX = re.compile(
    rb"vertex\s+(\S+)\s+(\S+)\s+(\S+)", re.I)


def _stl_ascii(data: bytes) -> Measurement:
    box = _Box()
    solids = data.lower().count(b"solid ")
    for m in _ASCII_VERTEX.finditer(data):
        try:
            box.add(float(m.group(1)), float(m.group(2)), float(m.group(3)))
        except ValueError:
            continue                        # a stray non-numeric vertex line
    size = box.size()
    if size is None:
        return _fail("stl", "no vertices found — is this really an STL?")
    return Measurement(kind="stl", ok=True, size_mm=size,
                       triangles=box.n // 3, objects=max(1, solids // 2),
                       units="mm (assumed)")


# --- 3MF ---
def _floats(text: str | None, want: int) -> list[float] | None:
    if not text:
        return None
    parts = text.replace(",", " ").split()
    if len(parts) != want:
        return None
    try:
        return [float(p) for p in parts]
    except ValueError:
        return None


def _apply(t: list[float] | None, x: float, y: float,
           z: float) -> tuple[float, float, float]:
    """Apply a 3MF `transform` (a 4x3 matrix, row by row) to one point.

    The spec's matrix has the three basis vectors as its first three rows and the
    translation as the fourth, with points as row vectors on the left — so a
    coordinate mixes the *column* of each row, not the row.
    """
    if t is None:
        return x, y, z
    return (x * t[0] + y * t[3] + z * t[6] + t[9],
            x * t[1] + y * t[4] + z * t[7] + t[10],
            x * t[2] + y * t[5] + z * t[8] + t[11])


def _measure_3mf(data: bytes) -> Measurement:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        return _fail("3mf", f"not a valid 3mf/zip: {exc}")
    with zf:
        names = set(zf.namelist())
        # A sliced export is a different animal — it has real print figures, and
        # the caller should read those instead of a bounding box.
        sliced = "Metadata/slice_info.config" in names
        model = next((n for n in ("3D/3dmodel.model",)
                      if n in names), None)
        if model is None:
            # Some writers put the model elsewhere; take the first .model there is.
            model = next((n for n in names if n.lower().endswith(".model")), None)
        if model is None:
            return Measurement(kind="3mf", ok=False, sliced=sliced,
                               error="no 3D model part inside the 3mf")
        # The one member here that is legitimately large — 3MF stores vertices
        # as XML — and the one an approver opens on a requester's upload, so it
        # is capped rather than read on trust (#58).
        try:
            root = ET.fromstring(read_member(zf, model, MAX_MODEL_BYTES))
        except MemberTooLarge as exc:
            return Measurement(
                kind="3mf", ok=False, sliced=sliced,
                error=f"too big to measure here: {exc}. Download it and check "
                      "the size in the slicer.")

    unit = (root.get("unit") or "millimeter").lower()
    scale = _UNIT_MM.get(unit, 1.0)

    # id -> (vertices, [(child_object_id, transform)])
    meshes: dict[str, list[tuple[float, float, float]]] = {}
    children: dict[str, list[tuple[str, list[float] | None]]] = {}
    for obj in root.iter(f"{_3MF_NS}object"):
        oid = obj.get("id")
        if oid is None:
            continue
        verts: list[tuple[float, float, float]] = []
        for v in obj.iter(f"{_3MF_NS}vertex"):
            try:
                verts.append((float(v.get("x") or 0), float(v.get("y") or 0),
                              float(v.get("z") or 0)))
            except ValueError:
                continue
        if verts:
            meshes[oid] = verts
        kids = [(c.get("objectid") or "", _floats(c.get("transform"), 12))
                for c in obj.iter(f"{_3MF_NS}component")]
        if kids:
            children[oid] = [(k, t) for k, t in kids if k]

    box = _Box()
    tris = sum(1 for _ in root.iter(f"{_3MF_NS}triangle"))

    def walk(oid: str, t: list[float] | None, depth: int) -> None:
        if depth > _MAX_DEPTH:
            return
        for x, y, z in meshes.get(oid, ()):
            box.add(*_apply(t, x, y, z))
        for kid, kt in children.get(oid, ()):
            # Composed transforms are not multiplied here: one level of instance
            # placement covers every file a slicer writes, and getting matrix
            # composition subtly wrong would silently mis-measure. The child's
            # own transform wins, the parent's applies when the child has none.
            walk(kid, kt or t, depth + 1)

    items = [(i.get("objectid") or "", _floats(i.get("transform"), 12))
             for i in root.iter(f"{_3MF_NS}item")]
    items = [(o, t) for o, t in items if o]
    if items:
        for oid, t in items:
            walk(oid, t, 0)
    else:
        # No build section: measure the geometry as authored. Better than
        # refusing — plenty of 3mf writers leave the build plate empty.
        for oid in meshes:
            walk(oid, None, 0)

    size = box.size(scale)
    if size is None:
        return Measurement(kind="3mf", ok=False, sliced=sliced,
                           error="no mesh geometry found in the 3mf")
    return Measurement(kind="3mf", ok=True, size_mm=size, triangles=tris or None,
                       objects=len(items) or len(meshes) or None,
                       units=unit, sliced=sliced)


# --- STEP ---
# Explicit 3D points. Two-coordinate CARTESIAN_POINTs (parameter-space points on
# a surface) don't match, which is exactly right — they aren't model coordinates.
_STEP_POINT = re.compile(
    r"CARTESIAN_POINT\s*\(\s*'[^']*'\s*,\s*\(\s*"
    r"(-?[\d.]+(?:[eE][-+]?\d+)?)\s*,\s*"
    r"(-?[\d.]+(?:[eE][-+]?\d+)?)\s*,\s*"
    r"(-?[\d.]+(?:[eE][-+]?\d+)?)\s*\)", re.I)
_STEP_INCH = re.compile(r"CONVERSION_BASED_UNIT\s*\(\s*'INCH'", re.I)
_STEP_SOLID = re.compile(r"MANIFOLD_SOLID_BREP\s*\(", re.I)


def _measure_step(data: bytes) -> Measurement:
    text = data.decode("utf-8", "replace")
    if "ISO-10303" not in text[:4096] and "HEADER" not in text[:4096]:
        return _fail("step", "no STEP header found — is this really a STEP file?")
    inch = bool(_STEP_INCH.search(text))
    box = _Box()
    for m in _STEP_POINT.finditer(text):
        try:
            box.add(float(m.group(1)), float(m.group(2)), float(m.group(3)))
        except ValueError:
            continue
    size = box.size(25.4 if inch else 1.0)
    if size is None:
        return _fail("step", "no coordinates found in the file")
    return Measurement(kind="step", ok=True, size_mm=size,
                       objects=len(_STEP_SOLID.findall(text)) or None,
                       units="inch" if inch else "mm",
                       approximate=True)
