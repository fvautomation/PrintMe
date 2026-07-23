"""Decode Bambu printer error telemetry into human-facing alerts.

Isolated + framework-agnostic (like `status.py`) so it can be unit-tested against
captured payloads. Two error channels ride the `print` MQTT report:

* ``hms`` — an array of Health-Management-System alerts, each ``{attr, code}``
  (two 32-bit ints). These are the "error messages" surfaced on the printer's
  screen (spool runout, door open, temperature faults, …).
* ``print_error`` / ``mc_print_error_code`` — a single active print fault code.

We don't ship Bambu's (large, frequently-updated, online) code→text table. Instead
we normalize each alert to its canonical dotted code, classify severity from the
code's high word, and link to Bambu's wiki page for the exact wording — the same
approach the Home Assistant integration uses.
"""
from __future__ import annotations

# Severity is encoded in the high 16 bits of the HMS `code` word.
_SEVERITY = {1: "fatal", 2: "serious", 3: "common", 4: "info"}

_WIKI = "https://wiki.bambulab.com/en/x1/troubleshooting/hmscode"


def _to_int(v) -> int | None:
    """Coerce a telemetry value (int, or decimal/hex string) to int."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            return int(s, 16) if s.lower().startswith("0x") else int(s)
        except ValueError:
            try:
                return int(s, 16)
            except ValueError:
                return None
    return None


def _code_string(attr: int, code: int, sep: str = "_") -> str:
    """Canonical 4-group code, e.g. '0300_0100_0002_0007' (or dashed for URLs)."""
    return sep.join(
        f"{part:04X}"
        for part in (
            (attr >> 16) & 0xFFFF, attr & 0xFFFF,
            (code >> 16) & 0xFFFF, code & 0xFFFF,
        )
    )


def hms_severity(code: int) -> str:
    return _SEVERITY.get((code >> 16) & 0xFFFF, "unknown")


def format_hms_entry(attr: int, code: int) -> dict | None:
    """One `{attr, code}` HMS entry -> alert dict, or None if it's a no-op (0/0)."""
    if not attr and not code:
        return None
    dotted = _code_string(attr, code)
    return {
        "code": f"HMS_{dotted}",
        "severity": hms_severity(code),
        "attr": attr,
        "raw_code": code,
        "url": f"{_WIKI}/{_code_string(attr, code, sep='-')}",
    }


def parse_hms(raw_hms) -> list[dict]:
    """Normalize the report's `hms` array into a list of alert dicts."""
    if not isinstance(raw_hms, list):
        return []
    out: list[dict] = []
    for item in raw_hms:
        if not isinstance(item, dict):
            continue
        attr = _to_int(item.get("attr")) or 0
        code = _to_int(item.get("code")) or 0
        alert = format_hms_entry(attr, code)
        if alert:
            out.append(alert)
    return out


def format_print_error(print_error, error_code=None) -> str | None:
    """Active print-fault code as a hex string, or None when there's no fault.

    `print_error` is the numeric fault; `mc_print_error_code` is a fallback that
    some models populate instead. Zero / empty means "no active error".
    """
    for value in (print_error, error_code):
        code = _to_int(value)
        if code:
            return f"0x{code:08X}"
    return None
