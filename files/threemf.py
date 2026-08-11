"""Parse + verify a Bambu `.gcode.3mf` (a zip). Framework-agnostic and
unit-testable. Grounded in a real Bambu Studio H2D export (see spikes/inspect_3mf).

The metadata source of truth is `Metadata/slice_info.config` (XML): each <plate>
carries `prediction` (seconds), `weight` (g), <object> entries (count = plate
quantity), and <filament> usage. `Metadata/plate_N.gcode` is the print target.

Two levels of reading, deliberately separate:

  * `parse_3mf` — the **verification** parse, run once at upload and stored on the
    `PrintFile` row. It reads only what the app needs to decide whether the file
    is printable and what it will produce, so it stays cheap and its output is
    small enough to keep in the database.
  * `analyze` — the **inspection** parse (#47), run on demand when someone opens
    a file to look at it. It goes much deeper: the plate's bounding box, its
    height and layer count, and the slicer settings out of the gcode's config
    block. None of that is stored: it lives in the file, it is only ever read by
    a human, and keeping a copy in the DB would need a migration and a backfill
    to answer a question that one zip read answers exactly.
"""
from __future__ import annotations

import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from files.zipsafe import MAX_CONFIG_BYTES, MemberTooLarge, read_member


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


def plate_of(plates: list[dict], index: int | None) -> dict | None:
    """The serialized plate dict at `index` (the shape in `PrintFile.plates_json`).

    Exposed on its own because the file-level totals are the *sum over every
    plate*: a two-plate project's `total_time_s` is not what one plate run costs,
    and the queue is ordered on what the next print will actually take (#44).
    Returns None for an unknown index — the caller decides what to fall back to,
    since "no such plate" and "this plate takes no time" are different answers.
    """
    for plate in plates:
        if plate.get("index") == index:
            return plate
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
            ms = ET.fromstring(read_member(zf, "Metadata/model_settings.config",
                                           MAX_CONFIG_BYTES))
            for plate in ms.findall("plate"):
                meta = {m.get("key"): m.get("value") for m in plate.findall("metadata")}
                idx = _int(meta.get("plater_id"))
                if idx is not None:
                    if meta.get("gcode_file"):
                        gcode_by_index[idx] = meta["gcode_file"]
                    if meta.get("thumbnail_file"):
                        thumb_by_index[idx] = meta["thumbnail_file"]
        except (ET.ParseError, MemberTooLarge):
            # Best-effort either way: this member only supplies the gcode and
            # thumbnail paths, and the fallbacks below cover it being absent.
            pass

    try:
        root = ET.fromstring(read_member(zf, "Metadata/slice_info.config",
                                         MAX_CONFIG_BYTES))
    except ET.ParseError as exc:
        info.error = f"corrupt slice_info.config: {exc}"
        return info
    except MemberTooLarge as exc:
        # A verification failure, not a crash: the row keeps the reason and the
        # file simply never becomes printable (#58).
        info.error = str(exc)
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


# ---------------------------------------------------------------------------
# Inspection (#47): everything a person wants to see before pressing Start.
#
# "Can I look at the file in the browser first?" — yes, to the extent the export
# allows. A Bambu `.gcode.3mf` carries a rendered preview of the plate, the
# bounding box of everything on it, and the *entire* resolved slicer config (545
# keys in a real H2S export). It does not carry the model mesh, so this is a
# preview and a settings sheet, not a 3D viewer or a gcode simulator.
#
# Read on demand from the stored bytes rather than at upload: nothing here is
# aggregated or queried, so storing it would buy a migration and a backfill and
# answer no question that opening the zip doesn't.
# ---------------------------------------------------------------------------

# Bambu Studio writes the plate's own bounding box to `Metadata/plate_N.json`
# (referenced from model_settings.config as pattern_bbox_file): `bbox_all` covers
# everything on the bed and `bbox_objects` breaks it down per object, both as
# [x0, y0, x1, y1] in millimetres.
_BBOX_JSON = "Metadata/plate_{}.json"

# The prime/wipe tower is on the plate but is not part of anything being made, so
# it is excluded from the objects' own footprint — otherwise every multi-filament
# plate reads as much larger than the parts on it.
_NOT_AN_OBJECT = ("wipe_tower",)

# The gcode's leading comment blocks. HEADER_BLOCK is a dozen summary lines;
# CONFIG_BLOCK is the resolved profile as `; key = value`. Both sit at the very
# start of the file, before EXECUTABLE_BLOCK_START, so the whole read stops at
# CONFIG_BLOCK_END rather than streaming a 200 MB print.
_CONFIG_END = "; CONFIG_BLOCK_END"

# Bounds on that streamed read (#58). The member itself cannot be capped — a
# plate's gcode is legitimately hundreds of megabytes — so the *scan* is what is
# bounded instead. A real export is ~12 header lines and ~550 config lines, and
# the longest config value in an H2D profile is a few hundred characters; these
# are far above both. Without them, a file that simply never writes
# CONFIG_BLOCK_END fills `config` with as many keys as it has lines, and a file
# with no newline at all is one `readline` of the whole member.
_MAX_HEAD_LINES = 10_000
_MAX_HEAD_LINE_BYTES = 64 * 1024

# Curated slicer settings, in the order they're shown. 545 keys is a data dump,
# not an answer: these are the ones that change what comes off the plate or
# whether it should be printed here at all. `fmt` is how the raw value is made
# readable — see `_fmt_setting`.
_SETTINGS: tuple[tuple[str, str, str], ...] = (
    ("print_settings_id", "Print profile", ""),
    ("printer_settings_id", "Sliced for", ""),
    ("nozzle_diameter", "Nozzle", "mm"),
    ("layer_height", "Layer height", "mm"),
    ("initial_layer_print_height", "First layer", "mm"),
    ("wall_loops", "Walls", ""),
    ("wall_generator", "Wall generator", "word"),
    ("sparse_infill_density", "Infill", ""),
    ("sparse_infill_pattern", "Infill pattern", "word"),
    ("top_shell_layers", "Solid layers on top", ""),
    ("bottom_shell_layers", "Solid layers on bottom", ""),
    ("brim_type", "Brim", "word"),
    ("enable_prime_tower", "Prime tower", "yesno"),
    ("spiral_mode", "Vase mode", "yesno"),
    ("ironing_type", "Ironing", "word"),
    ("seam_position", "Seam", "word"),
    ("curr_bed_type", "Build plate", ""),
    ("nozzle_temperature", "Nozzle temp", "degC"),
    ("hot_plate_temp", "Bed temp", "degC"),
    ("outer_wall_speed", "Outer wall speed", "mm/s"),
    ("travel_speed", "Travel speed", "mm/s"),
)


# Supports, broken out (#51). The one-line summary above answers "does this plate
# have supports?"; these answer the questions that follow, which are the ones that
# decide whether the plate should be printed as sliced: how far off the part they
# sit (a top gap left at a layer height welds them on), what they are printed in,
# and how much of the bed they will claim. Every one of these keys *keeps its last
# value when supports are switched off*, which is why the whole list is only ever
# read for a plate whose `enable_support` is on — see `support_settings`.
_SUPPORT_SETTINGS: tuple[tuple[str, str, str], ...] = (
    ("support_type", "Type", "word"),
    ("support_style", "Style", "word"),
    ("support_threshold_angle", "Overhang threshold", "deg"),
    ("support_on_build_plate_only", "On the bed only", "yesno"),
    ("support_filament", "Printed in", "filament"),
    ("support_interface_filament", "Interface printed in", "filament"),
    ("support_top_z_distance", "Gap above the part", "mm"),
    ("support_bottom_z_distance", "Gap below the part", "mm"),
    ("support_object_xy_distance", "Gap at the sides", "mm"),
    ("support_base_pattern", "Pattern", "word"),
    ("support_base_pattern_spacing", "Pattern spacing", "mm"),
    ("support_interface_top_layers", "Interface layers, top", ""),
    ("support_interface_bottom_layers", "Interface layers, bottom", ""),
    ("support_interface_spacing", "Interface spacing", "mm"),
    ("support_expansion", "Expansion", "mm"),
    ("raft_layers", "Raft layers", ""),
    ("tree_support_branch_angle", "Branch angle", "deg"),
    ("tree_support_branch_diameter", "Branch diameter", "mm"),
    ("tree_support_wall_count", "Branch walls", ""),
)

# Tree geometry is meaningless for grid/snug supports, and the keys are present
# either way, so they are shown only when the plate is actually using a tree.
_TREE_PREFIX = "tree_support_"


@dataclass
class ObjectReport:
    """One thing on the plate, as the slicer laid it out."""
    name: str
    # Footprint on the bed in mm. Height isn't per-object in the export — only
    # the plate's overall max_z is — so this is two dimensions, not three.
    size_mm: tuple[float, float] | None = None
    layer_height: float | None = None


@dataclass
class PlateReport:
    index: int
    prediction_s: int | None = None
    weight_g: float | None = None
    object_count: int = 0
    objects: list[ObjectReport] = field(default_factory=list)
    filaments: list[dict] = field(default_factory=list)
    # The parts' own footprint, prime tower excluded, and everything on the bed.
    footprint_mm: tuple[float, float] | None = None
    bed_footprint_mm: tuple[float, float] | None = None
    height_mm: float | None = None
    layers: int | None = None
    bed_type: str | None = None
    nozzle_mm: float | None = None
    supports: str | None = None
    thumbnail: str | None = None
    # (label, value) pairs, presentation-ready. Empty when the plate's gcode
    # carries no config block (an old export, or one from another slicer).
    settings: list[tuple[str, str]] = field(default_factory=list)
    # The same shape for the support profile (#51). Empty when this plate has no
    # supports — the keys are still in the config, but they describe the last
    # plate that did, so reporting them would invent supports that aren't there.
    support_settings: list[tuple[str, str]] = field(default_factory=list)

    @property
    def size_mm(self) -> tuple[float, float, float] | None:
        """The parts' bounding box: their footprint plus the plate's height."""
        if self.footprint_mm is None or self.height_mm is None:
            return None
        return (self.footprint_mm[0], self.footprint_mm[1], self.height_mm)


@dataclass
class Analysis:
    ok: bool = False
    error: str | None = None
    client_version: str | None = None
    printer_model_id: str | None = None
    # Every plate the file holds, so the caller can offer a switcher.
    plate_indexes: list[int] = field(default_factory=list)
    # The one plate that was inspected.
    plate: PlateReport | None = None


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _bbox_size(box) -> tuple[float, float] | None:
    """[x0, y0, x1, y1] -> (width, depth) in mm, rounded to a tenth."""
    if not isinstance(box, (list, tuple)) or len(box) < 4:
        return None
    nums = [_f(v) for v in box[:4]]
    if any(n is None for n in nums):
        return None
    return (round(abs(nums[2] - nums[0]), 1), round(abs(nums[3] - nums[1]), 1))


def _union(boxes: list) -> list | None:
    """Smallest [x0, y0, x1, y1] containing every box given."""
    valid = [[_f(v) for v in b[:4]] for b in boxes
             if isinstance(b, (list, tuple)) and len(b) >= 4
             and all(_f(v) is not None for v in b[:4])]
    if not valid:
        return None
    return [min(b[0] for b in valid), min(b[1] for b in valid),
            max(b[2] for b in valid), max(b[3] for b in valid)]


def _read_bbox(zf: zipfile.ZipFile, index: int) -> dict:
    # MemberTooLarge (#58) is a ValueError and lands here with the rest: an
    # unreadable bbox costs the inspector its footprint figures, and the plate
    # image, settings and print figures still answer the question it was opened
    # for. Logged inside read_member, so it isn't silent.
    try:
        loaded = json.loads(read_member(zf, _BBOX_JSON.format(index),
                                        MAX_CONFIG_BYTES))
    except (KeyError, OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _read_gcode_head(zf: zipfile.ZipFile,
                     path: str | None) -> tuple[dict, dict]:
    """(header summary, resolved config) from the front of a plate's gcode.

    Streamed and stopped at CONFIG_BLOCK_END: the config block is ~550 lines at
    the head of a file whose body can be hundreds of megabytes, and none of the
    body is wanted here. Bounded by line count and line length as well, so a
    file that never writes that marker stops anyway (#58).
    """
    header: dict[str, str] = {}
    config: dict[str, str] = {}
    if not path:
        return header, config
    try:
        with zf.open(path) as raw:
            stream = io.TextIOWrapper(raw, encoding="utf-8", errors="replace")
            in_config = False
            for _ in range(_MAX_HEAD_LINES):
                line = stream.readline(_MAX_HEAD_LINE_BYTES)
                if not line:
                    break                       # end of the member
                line = line.rstrip("\n")
                if line.startswith(_CONFIG_END):
                    break
                if line.startswith("; CONFIG_BLOCK_START"):
                    in_config = True
                    continue
                if not line.startswith(";"):
                    if line.strip():
                        break       # real gcode: there was no config block
                    continue
                body = line[2:] if line.startswith("; ") else line[1:]
                if in_config:
                    if " = " in body:
                        key, value = body.split(" = ", 1)
                        config[key.strip()] = value
                elif ": " in body:
                    # "total layer number: 25", and the two-in-one time line
                    # "model printing time: 17m 49s; total estimated time: 35m".
                    for chunk in body.split("; "):
                        if ": " in chunk:
                            key, value = chunk.split(": ", 1)
                            header[key.strip()] = value.strip()
    except (KeyError, OSError, zipfile.BadZipFile, UnicodeError):
        return header, config
    return header, config


def _split_per_filament(value: str) -> list[str]:
    """A per-filament setting is one value per project filament.

    Bambu uses ';' for string lists (`filament_type`) and ',' for numeric ones
    (`nozzle_temperature`), so both are accepted; a single value comes back as a
    one-item list, which the caller treats as "not per filament".
    """
    parts = value.split(";") if ";" in value else value.split(",")
    return [p.strip().strip('"') for p in parts]


def _pick(value: str, used: list[int]) -> str:
    """Narrow a per-filament setting to the filaments this plate actually uses.

    A four-slot AMS gives `nozzle_temperature = 270,260,270,230` whatever the
    plate prints in; showing all four is noise and showing the first is wrong.
    `used` holds tool indexes (the sliced filament `id` - 1). Duplicates collapse,
    so a plate on two slots of the same filament reads as one temperature.
    """
    parts = _split_per_filament(value)
    if len(parts) <= 1:
        return parts[0] if parts else ""
    chosen = [parts[i] for i in used if 0 <= i < len(parts)] if used else parts
    out: list[str] = []
    for c in chosen:
        if c and c not in out:
            out.append(c)
    return " / ".join(out)


def _fil_name(value: str, filaments: list[dict]) -> str:
    """A support-filament setting is a slot number, not a material.

    Bambu writes `support_filament = 0` for "whatever the model is printed in";
    anything else is the 1-based project filament, which only means something
    once the material loaded in it is read off beside it.
    """
    n = _int_of(value)
    if n is None:
        return value
    if n == 0:
        return "same as the model"
    match = next((f for f in filaments if str(f.get("fid") or "") == str(n)), None)
    kind = (match.get("type") or "").strip() if match else ""
    return f"filament {n}" + (f" ({kind})" if kind else "")


def _fmt_setting(raw: str, fmt: str, used: list[int],
                 filaments: list[dict] | None = None) -> str:
    value = _pick(raw, used)
    if not value:
        return ""
    if fmt == "yesno":
        return {"1": "yes", "0": "no"}.get(value, value)
    if fmt == "word":
        return value.replace("_", " ")
    if fmt in ("mm", "mm/s"):
        return f"{value} {fmt}"
    if fmt == "degC":
        return f"{value} \N{DEGREE SIGN}C"
    if fmt == "deg":
        return f"{value}\N{DEGREE SIGN}"
    if fmt == "filament":
        return _fil_name(value, filaments or [])
    return value


def _support_summary(config: dict) -> str | None:
    """Supports as one line, because three keys separately say nothing.

    `support_type` keeps its last value when supports are switched off, so
    reading it alone reports "tree(auto)" for a plate with no supports at all.
    """
    if config.get("enable_support") is None and "support_type" not in config:
        return None
    if not _supports_on(config):
        return "off"
    out = (config.get("support_type") or "").replace("_", " ") or "on"
    style = (config.get("support_style") or "").replace("_", " ")
    if style and style.lower() != "default":
        out += f", {style}"
    if config.get("support_threshold_angle"):
        out += f", from {config['support_threshold_angle']}\N{DEGREE SIGN}"
    return out


def _supports_on(config: dict) -> bool:
    return (config.get("enable_support") or "0").strip() not in ("0", "", "false")


def support_settings(config: dict,
                     filaments: list[dict] | None = None) -> list[tuple[str, str]]:
    """The support profile in full, for a plate that actually has supports (#51).

    Nothing here is reported for a plate with `enable_support` off. Bambu keeps
    the whole support block at whatever it was last set to, so a plate sliced
    with supports switched off still carries `support_type = tree(auto)` and a
    30-degree threshold — printing that as a settings sheet would describe
    supports that will never be laid down. `_support_summary` has the same
    problem and answers it the same way; this is that answer, itemised.

    `filaments` is the plate's own filament list, so `support_filament` can be
    reported as the material in that slot rather than as a bare index.
    """
    if not config or not _supports_on(config):
        return []
    tree = "tree" in (f"{config.get('support_type', '')} "
                      f"{config.get('support_style', '')}").lower()
    out: list[tuple[str, str]] = []
    for key, label, fmt in _SUPPORT_SETTINGS:
        if key.startswith(_TREE_PREFIX) and not tree:
            continue
        raw = config.get(key)
        if raw is None:
            continue
        # `used` is empty on purpose: none of these is a per-filament list, and
        # narrowing one to the plate's tools would truncate a real value.
        value = _fmt_setting(raw, fmt, [], filaments)
        if value:
            out.append((label, value))
    return out


def _settings_list(config: dict, used: list[int]) -> list[tuple[str, str]]:
    if not config:
        return []
    out: list[tuple[str, str]] = []
    for key, label, fmt in _SETTINGS:
        raw = config.get(key)
        if raw is not None:
            value = _fmt_setting(raw, fmt, used)
            if value:
                out.append((label, value))
        # Supports sit beside the shell/infill settings they belong with rather
        # than at the end, so they go in as soon as we pass the last of them.
        if key == "bottom_shell_layers":
            supports = _support_summary(config)
            if supports:
                out.append(("Supports", supports))
    return out


def _int_of(text: str | None) -> int | None:
    if not text:
        return None
    m = re.search(r"-?\d+", text)
    return int(m.group()) if m else None


def analyze(source: str | Path | bytes, plate: int | None = None) -> Analysis:
    """Everything readable about one plate of a sliced Bambu 3mf (#47).

    `plate` picks which plate to report on, defaulting to the first — a
    multi-plate export is several different prints in one file, with different
    sizes, times and sometimes different filaments.
    """
    info = parse_3mf(source)
    if not info.ok:
        return Analysis(ok=False, error=info.error)
    out = Analysis(ok=True, client_version=info.client_version,
                   printer_model_id=info.printer_model_id,
                   plate_indexes=[p.index for p in info.plates])
    target = next((p for p in info.plates if p.index == plate), info.plates[0])

    report = PlateReport(
        index=target.index,
        prediction_s=target.prediction_s,
        weight_g=target.weight_g,
        object_count=target.object_count,
        thumbnail=target.thumbnail,
        filaments=[{"fid": f.fid, "type": f.type, "color": f.color,
                    "used_g": f.used_g, "used_m": f.used_m}
                   for f in target.filaments],
    )
    # Tool indexes in use, for narrowing the per-filament settings below.
    used = sorted({int(f.fid) - 1 for f in target.filaments
                   if (f.fid or "").isdigit()})
    out.plate = report

    try:
        opened = (zipfile.ZipFile(io.BytesIO(source))
                  if isinstance(source, bytes) else zipfile.ZipFile(source))
    except (zipfile.BadZipFile, FileNotFoundError, OSError) as exc:
        # parse_3mf just succeeded on these bytes, so this is a disappearing
        # file rather than a bad one. Report the plate we have and say so.
        out.error = f"could not re-read the archive: {exc}"
        return out

    with opened as zf:
        bbox = _read_bbox(zf, target.index)
        report.bed_footprint_mm = _bbox_size(bbox.get("bbox_all"))
        objects = [o for o in (bbox.get("bbox_objects") or [])
                   if isinstance(o, dict)]
        real = [o for o in objects
                if (o.get("name") or "").lower() not in _NOT_AN_OBJECT]
        report.footprint_mm = (_bbox_size(_union([o.get("bbox") for o in real]))
                               or report.bed_footprint_mm)
        for o in real:
            lh = _f(o.get("layer_height"))
            report.objects.append(ObjectReport(
                name=o.get("name") or "object",
                size_mm=_bbox_size(o.get("bbox")),
                layer_height=round(lh, 2) if lh else None))
        report.bed_type = bbox.get("bed_type")
        nozzle = _f(bbox.get("nozzle_diameter"))
        report.nozzle_mm = round(nozzle, 2) if nozzle else None

        header, config = _read_gcode_head(zf, target.gcode_path)

    report.height_mm = _f(header.get("max_z_height"))
    report.layers = _int_of(header.get("total layer number"))
    report.settings = _settings_list(config, used)
    report.supports = _support_summary(config)
    report.support_settings = support_settings(config, report.filaments)
    # The plate json's bed name is a slug ("textured_plate"); the gcode's is the
    # printable one ("Textured PEI Plate"), so it wins when both are there.
    report.bed_type = config.get("curr_bed_type") or report.bed_type
    if config.get("nozzle_diameter"):
        report.nozzle_mm = _f(_pick(config["nozzle_diameter"], used)) \
            or report.nozzle_mm
    return out
