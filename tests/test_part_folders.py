"""Folders in the parts tree.

Folders are organisation only — no total, report or queue reads them — so the
rules worth pinning are the ones that would otherwise lose data or strand it:
a folder can't be moved inside itself (the subtree would vanish from the tree),
deleting one keeps its parts and sub-folders, and sibling names stay unique
because the DB can't enforce that for root folders on SQLite.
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
from files.models import Part, PartFolder, PrintFile
from files.schemas import FolderCreate, FolderUpdate, PartUpdate
from files.service import FolderError


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


def _folder(db, name, parent=None) -> PartFolder:
    return service.create_folder(db, FolderCreate(name=name, parent_id=parent))


# --------------------------------------------------------------------------- #
# Creating
# --------------------------------------------------------------------------- #

def test_folders_nest(db):
    fixtures = _folder(db, "Fixtures")
    jigs = _folder(db, "Jigs", fixtures.id)
    assert jigs.parent_id == fixtures.id
    assert service.descendant_ids(db, fixtures.id) == {fixtures.id, jigs.id}


def test_name_is_trimmed_and_blank_is_refused(db):
    assert _folder(db, "  Trays  ").name == "Trays"
    with pytest.raises(FolderError):
        _folder(db, "   ")


def test_duplicate_sibling_name_is_refused_case_insensitively(db):
    _folder(db, "Trays")
    with pytest.raises(FolderError):
        _folder(db, "trays")


def test_same_name_under_different_parents_is_fine(db):
    a = _folder(db, "A")
    b = _folder(db, "B")
    _folder(db, "Jigs", a.id)
    _folder(db, "Jigs", b.id)       # different place, no ambiguity
    assert len(service.list_folders(db)) == 4


def test_unknown_parent_is_refused(db):
    with pytest.raises(FolderError):
        _folder(db, "Orphan", 999)


# --------------------------------------------------------------------------- #
# Moving
# --------------------------------------------------------------------------- #

def test_folder_moves_to_another_parent(db):
    a, b = _folder(db, "A"), _folder(db, "B")
    service.update_folder(db, b, FolderUpdate(parent_id=a.id))
    assert db.get(PartFolder, b.id).parent_id == a.id


def test_folder_moves_back_to_the_root(db):
    a = _folder(db, "A")
    child = _folder(db, "Child", a.id)
    service.update_folder(db, child, FolderUpdate(parent_id=None))
    assert db.get(PartFolder, child.id).parent_id is None


def test_folder_cannot_be_moved_into_itself(db):
    a = _folder(db, "A")
    with pytest.raises(FolderError):
        service.update_folder(db, a, FolderUpdate(parent_id=a.id))


def test_folder_cannot_be_moved_into_its_own_descendant(db):
    """The subtree would point only at itself and drop off the tree entirely —
    every part inside becomes unreachable in the UI."""
    a = _folder(db, "A")
    b = _folder(db, "B", a.id)
    c = _folder(db, "C", b.id)
    with pytest.raises(FolderError):
        service.update_folder(db, a, FolderUpdate(parent_id=c.id))
    assert db.get(PartFolder, a.id).parent_id is None


def test_rename_keeps_the_parent(db):
    a = _folder(db, "A")
    child = _folder(db, "Child", a.id)
    service.update_folder(db, child, FolderUpdate(name="Renamed"))
    assert (child.name, child.parent_id) == ("Renamed", a.id)


def test_rename_to_its_own_name_is_not_a_clash(db):
    a = _folder(db, "Trays")
    service.update_folder(db, a, FolderUpdate(name="trays"))
    assert a.name == "trays"


# --------------------------------------------------------------------------- #
# Deleting keeps the contents
# --------------------------------------------------------------------------- #

def test_deleting_a_folder_unfiles_its_parts_but_keeps_them(db):
    folder = _folder(db, "Trays")
    part = Part(name="tray clip", folder_id=folder.id)
    db.add(part)
    db.commit()
    service.delete_folder(db, folder)
    kept = db.get(Part, part.id)
    assert kept is not None and kept.folder_id is None


def test_deleting_a_folder_moves_children_up_one_level(db):
    """Up to the deleted folder's own parent, not to the root — deleting one
    level of a deep tree shouldn't flatten what was under it."""
    top = _folder(db, "Fixtures")
    mid = _folder(db, "Jigs", top.id)
    leaf = _folder(db, "Drill", mid.id)
    service.delete_folder(db, mid)
    assert db.get(PartFolder, leaf.id).parent_id == top.id
    assert db.get(PartFolder, top.id) is not None


# --------------------------------------------------------------------------- #
# Parts <-> folders
# --------------------------------------------------------------------------- #

def test_part_is_filed_and_unfiled_through_update_part(db):
    folder = _folder(db, "Trays")
    part = Part(name="tray clip")
    db.add(part)
    db.commit()
    service.update_part(db, part, PartUpdate(folder_id=folder.id))
    assert part.folder_id == folder.id
    service.update_part(db, part, PartUpdate(folder_id=None))
    assert part.folder_id is None


def test_updating_other_part_fields_leaves_the_folder_alone(db):
    """`exclude_unset` matters here: a rename that quietly unfiled the part would
    scatter the tree every time someone fixed a typo."""
    folder = _folder(db, "Trays")
    part = Part(name="tray clip", folder_id=folder.id)
    db.add(part)
    db.commit()
    service.update_part(db, part, PartUpdate(name="tray clip v2"))
    assert part.folder_id == folder.id


def test_a_folder_only_groups_parts(db):
    """Files follow their part, so there's one tree and no way for a revision to
    disagree with its part about where it lives."""
    folder = _folder(db, "Trays")
    part = Part(name="tray clip", folder_id=folder.id)
    db.add(part)
    db.commit()
    assert [p.name for p in db.get(PartFolder, folder.id).parts] == ["tray clip"]
    assert not hasattr(PrintFile, "folder_id")
