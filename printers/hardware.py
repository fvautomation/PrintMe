"""Static facts about printer models that the machines don't report (#48).

Bambu's LAN protocol tells us plenty about a printer's *state* and nothing about
its shape: there is no build-volume field in telemetry. But "will this fit, and
on which machine?" is the first question an approver asks about a design file
someone attached, so the numbers have to come from somewhere.

They come from here — a small reference table of published build volumes, keyed
on the `model` string the Printers page offers. It is a table of specifications,
not measurements: if a model is added to that list, add it here too, and a
printer whose model isn't listed simply doesn't get a fit verdict rather than
getting a wrong one.
"""
from __future__ import annotations

# model -> (x, y, z) build volume in millimetres, as published by Bambu Lab.
BUILD_VOLUMES: dict[str, tuple[int, int, int]] = {
    "H2D": (350, 320, 325),
    "H2S": (350, 320, 325),
    "X1C": (256, 256, 256),
    "P1S": (256, 256, 256),
    "A1": (256, 256, 256),
}

# Nothing is printed hard against the edge of the bed: a brim, a prime tower and
# the toolhead's own clearance all need room. A part measuring the full bed width
# does not fit it in practice, so the check keeps this much back on X and Y.
EDGE_MARGIN_MM = 5.0


def build_volume(model: str | None) -> tuple[int, int, int] | None:
    """The model's build volume, or None if it isn't in the table."""
    if not model:
        return None
    return BUILD_VOLUMES.get(model.strip().upper())


def fits(model: str | None, size_mm) -> bool | None:
    """Whether a part of `size_mm` (x, y, z) fits `model`'s bed.

    Both orientations on the plate are tried: a 300x100 part on a 256x256 bed
    fits turned 90 degrees, and refusing it because the numbers were given in the
    other order would be an answer about the file rather than about the printer.
    Rotation off the bed plane is not considered — laying a tall part down changes
    what supports it needs, which is a slicing decision, not a fit.

    Returns None when there is no volume for the model or no size for the part:
    "unknown" is not "no".
    """
    volume = build_volume(model)
    if volume is None or not size_mm or len(size_mm) < 3:
        return None
    x, y, z = (float(v) for v in size_mm[:3])
    bx, by, bz = volume
    if z > bz:
        return False
    return ((x <= bx - EDGE_MARGIN_MM and y <= by - EDGE_MARGIN_MM)
            or (y <= bx - EDGE_MARGIN_MM and x <= by - EDGE_MARGIN_MM))
