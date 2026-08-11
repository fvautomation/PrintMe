"""The support profile in the print details (#51).

The plate's one-line `Supports` summary answers "does this have supports?". These
cover the questions that follow — how far off the part they sit, what they are
printed in, how much of the bed they claim — because those are what decide whether
a plate should be printed as sliced, and the gcode already states every one of
them.

The trap this is mostly guarding: **Bambu leaves the whole support block at
whatever it was last set to.** A plate sliced with supports switched off still
carries `support_type = tree(auto)` and a 30-degree threshold, so a settings sheet
built by reading those keys describes supports that will never be laid down. That
is the same bug `_support_summary` was written to avoid, and the itemised list has
to avoid it too.

Driven off config dicts rather than the sample export, because the fixture has
supports *off* — which is the one case tests/test_file_inspect.py already pins.
"""
from __future__ import annotations

from files.threemf import support_settings

ON = {
    "enable_support": "1",
    "support_type": "tree(auto)",
    "support_style": "tree_slim",
    "support_threshold_angle": "30",
    "support_on_build_plate_only": "0",
    "support_filament": "0",
    "support_interface_filament": "3",
    "support_top_z_distance": "0.2",
    "support_bottom_z_distance": "0.2",
    "support_object_xy_distance": "0.35",
    "support_base_pattern": "default",
    "support_interface_top_layers": "2",
    "raft_layers": "0",
    "tree_support_branch_angle": "45",
    "tree_support_branch_diameter": "5",
    "tree_support_wall_count": "0",
}


def _sheet(config, filaments=None) -> dict[str, str]:
    return dict(support_settings(config, filaments))


def test_a_plate_with_supports_off_reports_nothing():
    """The keys are all still there, describing the last plate that had them."""
    off = {**ON, "enable_support": "0"}
    assert support_settings(off) == []
    # And it is `enable_support` that decides it, not the presence of a type.
    assert support_settings({"support_type": "tree(auto)"}) == []


def test_a_plate_with_no_config_block_at_all_reports_nothing():
    assert support_settings({}) == []


def test_the_geometry_that_decides_whether_supports_come_off():
    sheet = _sheet(ON)
    assert sheet["Type"] == "tree(auto)"
    assert sheet["Style"] == "tree slim"
    assert sheet["Overhang threshold"] == "30\N{DEGREE SIGN}"
    assert sheet["Gap above the part"] == "0.2 mm"
    assert sheet["Gap below the part"] == "0.2 mm"
    assert sheet["Gap at the sides"] == "0.35 mm"


def test_order_follows_the_declared_list_not_the_config_dict():
    """The sheet is read top to bottom, so type and style come before spacings
    however the slicer happened to write the keys out."""
    labels = [label for label, _ in support_settings(ON)]
    assert labels.index("Type") < labels.index("Style") < labels.index("Gap above the part")


def test_tree_geometry_is_only_shown_for_a_tree():
    """`tree_support_*` is in the config whatever the style is, and branch angle
    means nothing for a grid."""
    assert "Branch angle" in _sheet(ON)
    grid = {**ON, "support_type": "normal(auto)", "support_style": "grid"}
    sheet = _sheet(grid)
    assert "Branch angle" not in sheet
    assert "Branch diameter" not in sheet
    assert sheet["Style"] == "grid"          # the rest is still reported


def test_support_filament_is_reported_as_a_material_not_an_index():
    """`support_filament` is a slot number: 0 means "same as the model" and
    anything else is the 1-based project filament, which only means something
    with the material loaded in it beside it."""
    filaments = [{"fid": "1", "type": "PLA"}, {"fid": "3", "type": "PLA-S"}]
    sheet = _sheet(ON, filaments)
    assert sheet["Printed in"] == "same as the model"
    assert sheet["Interface printed in"] == "filament 3 (PLA-S)"


def test_a_support_filament_with_no_matching_slice_entry_still_reads():
    """The plate may not use the slot the support setting names — the index is
    the project's, not the plate's — so it degrades to the number."""
    assert _sheet(ON, [{"fid": "1", "type": "PLA"}])["Interface printed in"] \
        == "filament 3"


def test_a_yes_no_key_is_words_not_a_digit():
    assert _sheet(ON)["On the bed only"] == "no"
    assert _sheet({**ON, "support_on_build_plate_only": "1"})["On the bed only"] == "yes"


def test_keys_the_export_does_not_carry_are_simply_absent():
    """An older Bambu Studio writes fewer of these; a missing key is not a blank
    row claiming the setting is empty."""
    lean = {"enable_support": "1", "support_type": "normal(auto)"}
    assert _sheet(lean) == {"Type": "normal(auto)"}
