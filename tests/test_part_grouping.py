"""Uploads group themselves onto Parts by file name.

An upload is the only way a file enters the library, so the Part it belongs to is
derived there rather than left to whoever remembers to set the dropdown — an
unassigned file is invisible to every produced-parts total. These tests pin the
name rule (what counts as a revision of the same part vs. a different part) and
that a second upload lands on the part the first one created.
"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from files import service
from files.models import Part
from files.service import part_name_from_filename as derive


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


# --------------------------------------------------------------------------- #
# The name rule
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("filename, expected", [
    ("tray-clip.gcode.3mf", "tray clip"),
    ("tray_clip.gcode.3mf", "tray clip"),
    ("tray clip.3mf", "tray clip"),
    ("  tray-clip.gcode.3mf  ", "tray clip"),
])
def test_separators_and_extension_are_normalized(filename, expected):
    assert derive(filename) == expected


@pytest.mark.parametrize("filename", [
    "tray-clip_v2.gcode.3mf",
    "tray-clip-v10.gcode.3mf",
    "tray-clip_v1.2.gcode.3mf",
    "tray-clip-rev3.gcode.3mf",
    "tray-clip_revision2.gcode.3mf",
    "tray-clip_ver2.gcode.3mf",
    "tray clip (1).gcode.3mf",
    "tray-clip_plate_1.gcode.3mf",
    "tray-clip_v2_plate_2.gcode.3mf",
    "tray-clip_final.gcode.3mf",
    "tray-clip_v3_copy.gcode.3mf",
])
def test_every_revision_marker_lands_on_the_same_part(filename):
    """The whole point: re-slices and re-exports of one object must not each
    invent their own part."""
    assert derive(filename) == "tray clip"


def test_revision_token_is_dropped_from_the_middle_too():
    """Bambu Studio names come out as either order, and both are one object."""
    assert derive("hinge_v2_PETG.gcode.3mf") == "hinge PETG"
    assert derive("hinge_PETG_v2.gcode.3mf") == "hinge PETG"


def test_a_revision_word_that_is_not_last_is_part_of_the_name():
    """"final assembly" is a part; "bracket final" is a revision of "bracket".
    Dropping the word anywhere would rename the first one to "assembly"."""
    assert derive("final assembly.gcode.3mf") == "final assembly"
    assert derive("bracket-final.gcode.3mf") == "bracket"


def test_distinct_objects_stay_distinct():
    # Only revision markers are stripped — nothing else is guessed at.
    assert derive("hinge_left.gcode.3mf") == "hinge left"
    assert derive("hinge_right.gcode.3mf") == "hinge right"
    assert derive("bracket-40mm.gcode.3mf") == "bracket 40mm"


def test_stripping_never_produces_an_empty_name():
    # A part named "" would be unusable in every dropdown it appears in.
    assert derive("v2.gcode.3mf") == "v2"
    assert derive("plate_1.gcode.3mf") == "plate 1"
    assert derive(".gcode.3mf") == "untitled"


def test_case_is_preserved_for_display():
    assert derive("Tray-Clip_v2.gcode.3mf") == "Tray Clip"


# --------------------------------------------------------------------------- #
# Assignment on upload
# --------------------------------------------------------------------------- #

def test_first_upload_creates_the_part(db):
    part = service.part_for_upload(db, "tray-clip.gcode.3mf")
    db.commit()
    assert part.name == "tray clip"
    assert part.folder_id is None            # filing is manual
    assert db.scalars(select(Part)).all() == [part]


def test_second_revision_reuses_the_first_part(db):
    first = service.part_for_upload(db, "tray-clip.gcode.3mf")
    db.commit()
    second = service.part_for_upload(db, "tray-clip_v2.gcode.3mf")
    db.commit()
    assert second.id == first.id
    assert len(db.scalars(select(Part)).all()) == 1


def test_differently_cased_filename_does_not_fork_the_part(db):
    """`parts.name` is UNIQUE but SQLite compares case-sensitively, so a
    case-sensitive lookup would happily create a second "Tray clip" and split the
    produced total across the two."""
    first = service.part_for_upload(db, "tray-clip.gcode.3mf")
    db.commit()
    second = service.part_for_upload(db, "Tray-Clip_v2.gcode.3mf")
    db.commit()
    assert second.id == first.id


def test_upload_matches_a_hand_created_part(db):
    """Someone who made the part first shouldn't end up with a duplicate."""
    existing = Part(name="Tray Clip", number="TC-1")
    db.add(existing)
    db.commit()
    assert service.part_for_upload(db, "tray_clip_v4.gcode.3mf").id == existing.id


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    """`uploads_dir` is derived from `storage_dir`, so redirect the root."""
    from core.config import settings
    monkeypatch.setattr(settings, "storage_dir", tmp_path)
    return tmp_path / "uploads"


def test_save_upload_files_the_new_file_against_a_part(db, uploads):
    # Not a real 3mf: verification fails, and the file is still filed. A failed
    # slice gets re-exported under the same name and must land on the same part.
    pf = service.save_upload(db, "tray-clip_v2.gcode.3mf", b"not a zip")
    assert pf.verified is False
    assert pf.part is not None and pf.part.name == "tray clip"


def test_auto_part_can_be_turned_off(db, uploads):
    pf = service.save_upload(db, "tray-clip.gcode.3mf", b"not a zip", auto_part=False)
    assert pf.part_id is None
    assert db.scalars(select(Part)).all() == []
