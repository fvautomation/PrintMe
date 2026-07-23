"""Regression tests for ams_mapping construction and AMS tray matching.

The array is indexed by tool index (sliced filament `id` - 1, because the
embedded gcode issues `T<id-1>` tool changes); the value is the AMS tray. A
plate that skips low filament ids must still produce entries at the higher
indices, with unused slots padded with -1 -- otherwise the printer cannot
resolve a tray for the used tools and AMS mapping fails.

Tray values are resolved by matching filament type + color against the
printer's live AMS state, so the mapping stays correct when trays are reloaded
in a different order.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from jobs.service import _ams_mapping_for, ams_preflight
from printers.schemas import AMSTray, PrinterStatus


def _pf(filaments, index=1):
    return SimpleNamespace(
        plates_json=json.dumps([{"index": index, "filaments": filaments}])
    )


def _tray(unit, slot, type_, color, empty=False):
    return AMSTray(unit=unit, slot=slot, type=type_, color=color, empty=empty)


def _map(pf, plate=1, trays=None):
    return _ams_mapping_for(pf, plate, trays).mapping


# --- array construction (no live AMS state) ---

def test_plate_skipping_filament_id_1_pads_leading_slot():
    # Matches tests/fixtures/sample.gcode.3mf: uses filament ids 2 and 3,
    # gcode issues T1 and T2, so entries must land at indices 1 and 2.
    assert _map(_pf([{"fid": "2"}, {"fid": "3"}])) == [-1, 1, 2]


def test_single_filament_id_1():
    assert _map(_pf([{"fid": "1"}])) == [0]


def test_out_of_order_filaments_land_at_their_tool_index():
    assert _map(_pf([{"fid": "3"}, {"fid": "1"}])) == [0, -1, 2]


def test_bad_or_missing_fid_is_skipped():
    assert _map(_pf([{"fid": None}, {"fid": "2"}])) == [-1, 1]


def test_no_plate_info_falls_back():
    assert _map(SimpleNamespace(plates_json=None)) == [0]
    assert _map(_pf([])) == [0]


# --- live-tray matching (type + color) ---

def test_matches_by_type_and_color_regardless_of_tray_order():
    # Fixture plate: T1 = ASA black, T2 = ABS-GF white. Spools are loaded in the
    # OPPOSITE slots, so an identity map would print with the wrong filaments.
    pf = _pf([{"fid": "2", "type": "ASA", "color": "#000000"},
              {"fid": "3", "type": "ABS-GF", "color": "#FFFFFF"}])
    trays = [_tray(0, 0, "ABS-GF", "FFFFFFFF"),   # global tray 0
             _tray(0, 1, "ASA", "000000FF")]      # global tray 1
    assert _map(pf, trays=trays) == [-1, 1, 0]


def test_type_match_wins_when_color_differs():
    # Only one ASA tray; color doesn't match but material does -> still used.
    pf = _pf([{"fid": "1", "type": "ASA", "color": "#00FF00"}])
    trays = [_tray(0, 0, "PLA", "00FF00FF"),      # right color, wrong material
             _tray(0, 2, "ASA", "AA0000FF")]      # right material, wrong color
    assert _map(pf, trays=trays) == [2]


def test_multi_ams_uses_global_tray_index():
    pf = _pf([{"fid": "1", "type": "PLA", "color": "#123456"}])
    trays = [_tray(1, 2, "PLA", "123456FF")]      # unit 1, slot 2 -> 1*4+2 = 6
    assert _map(pf, trays=trays) == [6]


def test_empty_trays_are_never_matched():
    pf = _pf([{"fid": "1", "type": "PLA", "color": "#123456"}])
    trays = [_tray(0, 0, None, None, empty=True),
             _tray(0, 3, "PLA", "123456FF")]
    assert _map(pf, trays=trays) == [3]


def test_distinct_filaments_prefer_distinct_trays():
    # Two PLA spools, different colors; each filament should claim its own tray.
    pf = _pf([{"fid": "1", "type": "PLA", "color": "#FF0000"},
              {"fid": "2", "type": "PLA", "color": "#0000FF"}])
    trays = [_tray(0, 0, "PLA", "0000FFFF"),   # blue -> global 0
             _tray(0, 1, "PLA", "FF0000FF")]   # red  -> global 1
    assert _map(pf, trays=trays) == [1, 0]


def test_identical_filaments_may_share_one_tray():
    # Same material+color used for two tools, only one matching tray loaded.
    pf = _pf([{"fid": "1", "type": "PLA", "color": "#FF0000"},
              {"fid": "2", "type": "PLA", "color": "#FF0000"}])
    trays = [_tray(0, 2, "PLA", "FF0000FF")]
    assert _map(pf, trays=trays) == [2, 2]


# --- unmatched reporting (drives the UI "start anyway" prompt) ---

def test_incompatible_material_is_reported_and_falls_back_to_identity():
    # ASA needed but only PLA loaded: identity fallback, and reported unmatched.
    pf = _pf([{"fid": "2", "type": "ASA", "color": "#000000"}])
    trays = [_tray(0, 0, "PLA", "000000FF")]
    res = _ams_mapping_for(pf, 1, trays)
    assert res.mapping == [-1, 1]
    assert [f["type"] for f in res.unmatched] == ["ASA"]


def test_no_ams_state_does_not_report_unmatched():
    # Nothing to match against -> silent identity fallback, no false alarms.
    pf = _pf([{"fid": "1", "type": "ASA", "color": "#000000"}])
    res = _ams_mapping_for(pf, 1, trays=None)
    assert res.mapping == [0]
    assert res.unmatched == []


def test_all_empty_trays_counts_as_no_ams_state():
    pf = _pf([{"fid": "1", "type": "ASA", "color": "#000000"}])
    res = _ams_mapping_for(pf, 1, trays=[_tray(0, 0, None, None, empty=True)])
    assert res.unmatched == []


def test_partial_match_reports_only_the_missing_filament():
    # PLA matches, ASA doesn't -> only ASA is reported.
    pf = _pf([{"fid": "1", "type": "PLA", "color": "#FF0000"},
              {"fid": "2", "type": "ASA", "color": "#000000"}])
    trays = [_tray(0, 0, "PLA", "FF0000FF")]
    res = _ams_mapping_for(pf, 1, trays)
    assert res.mapping[0] == 0          # PLA -> tray 0
    assert res.mapping[1] == 1          # ASA -> identity fallback
    assert [f["type"] for f in res.unmatched] == ["ASA"]


# --- ams_preflight (drives the passive queue badge) ---

def _status(online, trays):
    return PrinterStatus(printer_id=1, online=online, ams=trays)


def test_preflight_none_when_not_applicable():
    pf = _pf([{"fid": "1", "type": "ASA", "color": "#000000"}])
    assert ams_preflight(None, 1, _status(True, [])) is None          # no file
    assert ams_preflight(pf, 1, None) is None                         # no status
    assert ams_preflight(pf, 1, _status(False, [])) is None           # offline


def test_preflight_empty_when_all_loaded():
    pf = _pf([{"fid": "1", "type": "PLA", "color": "#FF0000"}])
    status = _status(True, [_tray(0, 0, "PLA", "FF0000FF")])
    assert ams_preflight(pf, 1, status) == []


def test_preflight_lists_missing_labels():
    pf = _pf([{"fid": "1", "type": "PLA", "color": "#FF0000"},
              {"fid": "2", "type": "ASA", "color": "#000000"}])
    status = _status(True, [_tray(0, 0, "PLA", "FF0000FF")])
    assert ams_preflight(pf, 1, status) == ["ASA (#000000)"]
