"""Choosing the part and folder at upload time (#36).

Before this, an upload always derived its part from the file name and always
left it unfiled, so a freshly sliced object meant three trips: upload it, rename
the guessed part in the parts dialog, then drag it into a folder in the tree.
The upload dialog asks both questions up front.

The rules worth pinning, because each one is a way to quietly wreck the library:

  * a part that already exists **keeps its folder**, whether it was picked from
    the list or matched by name — re-filing it because someone happened to be
    browsing another folder would reorganize the tree behind their back;
  * a name is matched case-insensitively before anything is created, so naming
    a part that exists can never split its produced total across two spellings;
  * validation happens before the bytes are written, so a rejected upload leaves
    neither a stray part nor an orphaned file on disk.
"""
from __future__ import annotations

import io

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from auth.models import OPERATOR
from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from files import service
from files.models import Part, PartFolder, PrintFile
from files.service import UploadTargetError

# Not a real 3mf: verification fails and the file is still filed, which is the
# behaviour these tests care about. See test_part_grouping.
BAD_3MF = b"not a zip"


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    """`uploads_dir` is derived from `storage_dir`, so redirect the root."""
    from core.config import settings
    monkeypatch.setattr(settings, "storage_dir", tmp_path)
    return tmp_path / "uploads"


@pytest.fixture
def folder(db):
    f = PartFolder(name="Brackets")
    db.add(f)
    db.commit()
    db.refresh(f)
    return f


# --- naming the part ------------------------------------------------------- #

def test_a_name_creates_the_part_and_files_it(db, uploads, folder):
    pf = service.save_upload(db, "export_final_2.gcode.3mf", BAD_3MF,
                             part_name="  Tray clip  ", folder_id=folder.id)

    assert pf.part.name == "Tray clip"           # not the name guessed from the file
    assert pf.part.folder_id == folder.id


def test_a_name_that_exists_is_reused_whatever_the_casing(db, uploads, folder):
    """Otherwise "tray clip" becomes a second part and splits the produced total."""
    existing = Part(name="Tray Clip")
    db.add(existing)
    db.commit()

    pf = service.save_upload(db, "whatever.gcode.3mf", BAD_3MF,
                             part_name="tray clip", folder_id=folder.id)

    assert pf.part_id == existing.id
    assert db.scalar(select(Part).where(Part.name == "Tray Clip")).folder_id is None
    assert db.query(Part).count() == 1


def test_an_existing_part_is_picked_by_id(db, uploads, folder):
    part = Part(name="Bracket")
    db.add(part)
    db.commit()

    pf = service.save_upload(db, "unrelated_name.gcode.3mf", BAD_3MF,
                             part_id=part.id, folder_id=folder.id)

    assert pf.part_id == part.id
    # It is filed already; uploading a revision while browsing another folder
    # must not move it. Dragging it in the tree is how a part gets moved.
    assert part.folder_id is None


# --- leaving it alone ------------------------------------------------------ #

def test_the_default_is_still_a_part_named_after_the_file(db, uploads):
    pf = service.save_upload(db, "tray-clip_v2.gcode.3mf", BAD_3MF)
    assert pf.part.name == "tray clip"
    assert pf.part.folder_id is None


def test_a_folder_alone_files_the_part_the_file_name_created(db, uploads, folder):
    """The common case: browse a folder, upload into it, let the name stand."""
    pf = service.save_upload(db, "tray-clip_v2.gcode.3mf", BAD_3MF,
                             folder_id=folder.id)
    assert pf.part.name == "tray clip"
    assert pf.part.folder_id == folder.id


def test_a_folder_never_moves_a_part_that_already_exists(db, uploads, folder):
    first = service.save_upload(db, "tray-clip.gcode.3mf", BAD_3MF)
    second = service.save_upload(db, "tray-clip_v2.gcode.3mf", b"different bytes",
                                 folder_id=folder.id)

    assert second.part_id == first.part_id
    assert second.part.folder_id is None


def test_auto_part_off_still_wins(db, uploads, folder):
    pf = service.save_upload(db, "tray-clip.gcode.3mf", BAD_3MF, auto_part=False,
                             folder_id=folder.id)
    assert pf.part_id is None
    assert db.scalars(select(Part)).all() == []


# --- re-uploading the same bytes ------------------------------------------- #

def test_a_dedupe_hit_is_re_filed_when_a_part_was_named(db, uploads):
    """Re-uploading the same file *and* naming a part is how someone corrects
    where it's filed; ignoring that would look like the dialog did nothing."""
    first = service.save_upload(db, "tray-clip.gcode.3mf", BAD_3MF)
    again = service.save_upload(db, "tray-clip.gcode.3mf", BAD_3MF,
                                part_name="Tray clip mk2")

    assert again.id == first.id                  # still one file
    assert again.part.name == "Tray clip mk2"
    assert db.query(PrintFile).count() == 1


def test_a_dedupe_hit_is_left_alone_by_the_default(db, uploads):
    """A derived name is a guess, not an instruction — it must not re-file
    something the user already corrected by hand."""
    first = service.save_upload(db, "tray-clip.gcode.3mf", BAD_3MF)
    corrected = Part(name="Hand-filed")
    db.add(corrected)
    db.commit()
    first.part_id = corrected.id
    db.commit()

    again = service.save_upload(db, "tray-clip.gcode.3mf", BAD_3MF)
    assert again.part_id == corrected.id


# --- what it refuses ------------------------------------------------------- #

@pytest.mark.parametrize("kwargs, message", [
    ({"part_id": 4242}, "Part not found"),
    ({"folder_id": 4242}, "Folder not found"),
    ({"part_name": "x" * 121}, "too long"),
])
def test_rejects_an_unknown_target(db, uploads, kwargs, message):
    with pytest.raises(UploadTargetError, match=message):
        service.save_upload(db, "tray-clip.gcode.3mf", BAD_3MF, **kwargs)


def test_a_rejected_upload_writes_nothing(db, uploads):
    """Validation runs before the bytes hit the disk, so a bad target can't
    leave an orphaned file behind with no row pointing at it."""
    with pytest.raises(UploadTargetError):
        service.save_upload(db, "tray-clip.gcode.3mf", BAD_3MF, folder_id=4242)

    assert db.query(PrintFile).count() == 0
    assert db.query(Part).count() == 0
    assert not uploads.exists() or not list(uploads.iterdir())


# --- the HTTP surface ------------------------------------------------------ #
# The multipart form is the whole reason this endpoint is awkward: every optional
# field arrives as a string, and a blank one used to be a 422 that said nothing.

def _upload(client, name, data, **fields):
    return client.post("/api/files/upload",
                       files={"file": (name, io.BytesIO(data),
                                       "application/octet-stream")},
                       data=fields)


def test_api_creates_the_named_part_in_the_folder(client_as):
    c = client_as(OPERATOR)
    fid = c.post("/api/folders", json={"name": "Brackets"}).json()["id"]

    r = _upload(c, "slice.gcode.3mf", b"api-named-part",
                part_name="Tray clip", folder_id=str(fid))
    assert r.status_code == 201

    part = next(p for p in c.get("/api/parts").json() if p["name"] == "Tray clip")
    assert part["id"] == r.json()["part_id"]
    assert part["folder_id"] == fid


def test_api_treats_blank_fields_as_absent(client_as):
    """A select left on its default posts "", which an `int | None` parameter
    rejects with a 422 — the upload would fail for choosing nothing."""
    c = client_as(OPERATOR)
    r = _upload(c, "tray-clip.gcode.3mf", b"api-blank-fields",
                part_id="", part_name="", folder_id="")
    assert r.status_code == 201
    assert r.json()["part_id"] is not None       # still auto-filed by name


def test_api_rejects_an_unknown_folder_with_a_400(client_as):
    c = client_as(OPERATOR)
    r = _upload(c, "slice.gcode.3mf", b"api-bad-folder", folder_id="4242")
    assert r.status_code == 400
    assert "Folder not found" in r.text


def test_api_rejects_a_non_numeric_id_with_a_400(client_as):
    c = client_as(OPERATOR)
    r = _upload(c, "slice.gcode.3mf", b"api-bad-id", part_id="abc")
    assert r.status_code == 400
