"""Parse + verify a Bambu `.gcode.3mf` (a zip). Framework-agnostic and
unit-testable. Grounded in a real Bambu Studio H2D export (see spikes/inspect_3mf).

The metadata source of truth is `Metadata/slice_info.config` (XML): each <plate>
carries `prediction` (seconds), `weight` (g), <object> entries (count = plate
quantity), and <filament> usage. `Metadata/plate_N.gcode` is the print target.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Filament:
    fid: str | None = None
    type: str | None = None
    color: str | None = None
    used_g: float | None = None
    used_m: float | None = None


@dataclass
class Plate:
    index: int
    gcode_path: str | None = None
    thumbnail: str | None = None
    prediction_s: int | None = None      # estimated print time (seconds)
    weight_g: float | None = None
    object_count: int = 0                # non-skipped <object> entries
    object_names: list[str] = field(default_factory=list)
    filaments: list[Filament] = field(default_factory=list)


@dataclass
class ThreeMFInfo:
    ok: bool = False
    error: str | None = None
    client_version: str | None = None
    printer_model_id: str | None = None
    plates: list[Plate] = field(default_factory=list)

    @property
    def total_objects(self) -> int:
        return sum(p.object_count for p in self.plates)

    @property
    def total_weight_g(self) -> float:
        return sum(p.weight_g or 0.0 for p in self.plates)

    @property
    def total_time_s(self) -> int:
        return sum(p.prediction_s or 0 for p in self.plates)


def _fl(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def materials_of(plates: list[dict], selected_plate: int | None = None) -> list[str]:
    """Distinct filament types on `selected_plate` ("PLA", "ASA", "PETG-CF"…).

    Takes the serialized plate dicts (the shape stored in `PrintFile.plates_json`)
    so the material is always read back from the slicer's own `slice_info.config`
    rather than from a field a human has to keep in sync with the file.

    Only the selected plate counts — that's the one that actually prints — but an
    unknown index falls back to every plate rather than reporting no material.
    Filaments the plate maps but never extrudes (used_g 0) are left out.
    """
    chosen = [p for p in plates if p.get("index") == selected_plate] or plates
    out: list[str] = []
    for plate in chosen:
        for fil in plate.get("filaments") or []:
            mat = (fil.get("type") or "").strip().upper()
            used = fil.get("used_g")
            if not mat or (used is not None and used <= 0):
                continue
            if mat not in out:
                out.append(mat)
    return out


def parse_3mf(source: str | Path | bytes) -> ThreeMFInfo:
    info = ThreeMFInfo()
    try:
        if isinstance(source, bytes):
            import io
            zf = zipfile.ZipFile(io.BytesIO(source))
        else:
            zf = zipfile.ZipFile(source)
    except (zipfile.BadZipFile, FileNotFoundError, OSError) as exc:
        info.error = f"not a valid 3mf/zip: {exc}"
        return info
    with zf:
        return _parse_open_3mf(zf, info)


def _parse_open_3mf(zf: zipfile.ZipFile, info: ThreeMFInfo) -> ThreeMFInfo:
    names = set(zf.namelist())
    if "Metadata/slice_info.config" not in names:
        info.error = "missing Metadata/slice_info.config (not a sliced Bambu 3mf?)"
        return info

    # Map plate index -> gcode/thumbnail from model_settings.config (best-effort).
    gcode_by_index: dict[int, str] = {}
    thumb_by_index: dict[int, str] = {}
    if "Metadata/model_settings.config" in names:
        try:
            ms = ET.fromstring(zf.read("Metadata/model_settings.config"))
            for plate in ms.findall("plate"):
                meta = {m.get("key"): m.get("value") for m in plate.findall("metadata")}
                idx = _int(meta.get("plater_id"))
                if idx is not None:
                    if meta.get("gcode_file"):
                        gcode_by_index[idx] = meta["gcode_file"]
                    if meta.get("thumbnail_file"):
                        thumb_by_index[idx] = meta["thumbnail_file"]
        except ET.ParseError:
            pass

    try:
        root = ET.fromstring(zf.read("Metadata/slice_info.config"))
    except ET.ParseError as exc:
        info.error = f"corrupt slice_info.config: {exc}"
        return info

    for hi in root.findall("./header/header_item"):
        if hi.get("key") == "X-BBL-Client-Version":
            info.client_version = hi.get("value")

    for plate_el in root.findall("plate"):
        meta = {m.get("key"): m.get("value") for m in plate_el.findall("metadata")}
        idx = _int(meta.get("index")) or (len(info.plates) + 1)
        if info.printer_model_id is None and meta.get("printer_model_id"):
            info.printer_model_id = meta["printer_model_id"]

        objects = [o for o in plate_el.findall("object")
                   if (o.get("skipped") or "false").lower() != "true"]
        filaments = [
            Filament(
                fid=f.get("id"),
                type=f.get("type"),
                color=f.get("color"),
                used_g=_fl(f.get("used_g")),
                used_m=_fl(f.get("used_m")),
            )
            for f in plate_el.findall("filament")
        ]

        plate = Plate(
            index=idx,
            gcode_path=gcode_by_index.get(idx, f"Metadata/plate_{idx}.gcode"),
            thumbnail=thumb_by_index.get(idx, f"Metadata/plate_{idx}.png"),
            prediction_s=_int(meta.get("prediction")),
            weight_g=_fl(meta.get("weight")),
            object_count=len(objects),
            object_names=[o.get("name") or "object" for o in objects],
            filaments=filaments,
        )
        # Only trust a gcode_path that actually exists in the archive.
        if plate.gcode_path not in names:
            alt = f"Metadata/plate_{idx}.gcode"
            plate.gcode_path = alt if alt in names else None
        info.plates.append(plate)

    if not info.plates:
        info.error = "no plates found"
        return info
    if not any(p.gcode_path for p in info.plates):
        info.error = "no embedded plate gcode found"
        return info

    info.ok = True
    return info
