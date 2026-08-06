"""Bambu print-speed profiles (#28).

Pure + framework-agnostic (like `printers/errors.py`) so the mapping can be
unit-tested without a printer. Bambu exposes speed as four discrete *profiles*,
not a free percentage: the printer reports the active one as `spd_lvl` and its
feed-rate multiplier as `spd_mag`, and accepts a new one via the `print_speed`
command. There is no protocol for "95%", so the app offers exactly what the
machine offers — a step up and a step down through these four.
"""
from __future__ import annotations

SILENT = 1
STANDARD = 2
SPORT = 3
LUDICROUS = 4

MIN_LEVEL = SILENT
MAX_LEVEL = LUDICROUS

# level -> (label, nominal feed-rate %). The percentages are Bambu's own profile
# values, shown as a hint only: the live figure comes from the printer's `spd_mag`.
PROFILES: dict[int, tuple[str, int]] = {
    SILENT: ("Silent", 50),
    STANDARD: ("Standard", 100),
    SPORT: ("Sport", 124),
    LUDICROUS: ("Ludicrous", 166),
}


def is_valid(level: object) -> bool:
    return isinstance(level, int) and not isinstance(level, bool) \
        and level in PROFILES


def name_for(level: object) -> str | None:
    """Label for a reported level, or None if absent/unknown.

    Unknown rather than guessed: firmware is free to add a profile, and inventing
    a name for a level we don't know would be worse than saying nothing.
    """
    if not is_valid(level):
        return None
    return PROFILES[level][0]  # type: ignore[index]


def clamp(level: int) -> int:
    """Pull a stepped level back inside the four profiles.

    Stepping past an end clamps rather than errors: pressing Faster on Ludicrous
    should be a no-op, not a failure dialog.
    """
    return max(MIN_LEVEL, min(MAX_LEVEL, level))


def level_of(raw: dict) -> int | None:
    """The active level from a raw MQTT `print` report, or None if unreported."""
    try:
        level = int(raw.get("spd_lvl"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return level if is_valid(level) else None
