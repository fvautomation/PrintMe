"""Unit tests for the HMS / print-error decoder (printers/errors.py, #14)."""
from __future__ import annotations

from printers import errors
from printers.status import parse_status


def test_format_hms_entry_builds_canonical_code_and_url():
    # 0x0300_0100 attr, 0x0001_0007 code -> fatal (high word == 1).
    alert = errors.format_hms_entry(0x03000100, 0x00010007)
    assert alert["code"] == "HMS_0300_0100_0001_0007"
    assert alert["severity"] == "fatal"
    assert alert["url"].endswith("/0300-0100-0001-0007")


def test_severity_from_code_high_word():
    assert errors.hms_severity(0x00020000) == "serious"
    assert errors.hms_severity(0x00030000) == "common"
    assert errors.hms_severity(0x00040000) == "info"
    assert errors.hms_severity(0x00090000) == "unknown"


def test_zero_entry_is_dropped():
    assert errors.format_hms_entry(0, 0) is None
    assert errors.parse_hms([{"attr": 0, "code": 0}]) == []


def test_parse_hms_accepts_string_codes_and_skips_junk():
    out = errors.parse_hms([
        {"attr": "50331904", "code": "65543"},   # decimal strings
        "not-a-dict",
        {"attr": 0, "code": 0},
    ])
    assert len(out) == 1
    assert out[0]["code"].startswith("HMS_")


def test_format_print_error():
    assert errors.format_print_error(0, "0") is None
    assert errors.format_print_error(None, None) is None
    assert errors.format_print_error(83935249) == "0x0500C011"
    # Falls back to mc_print_error_code when print_error is 0.
    assert errors.format_print_error(0, "83935249") == "0x0500C011"


def test_parse_status_surfaces_alerts():
    raw = {
        "gcode_state": "RUNNING",
        "print_error": 0,
        "hms": [{"attr": 0x03000100, "code": 0x00030007}],
    }
    st = parse_status(1, raw, online=True)
    assert len(st.hms) == 1
    assert st.hms[0].severity == "common"
    assert st.print_error_text is None
    assert st.has_alerts is True


def test_parse_status_no_alerts_when_clean():
    st = parse_status(1, {"gcode_state": "RUNNING", "print_error": 0}, online=True)
    assert st.hms == []
    assert st.has_alerts is False
