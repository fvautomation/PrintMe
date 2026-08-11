"""Deletes that quietly reached into work elsewhere (#F05/#F06/#F07/#F13/#F14).

Every foreign key pointing at a part is ON DELETE SET NULL, so a part delete
always succeeded and silently changed two things its confirmation never
mentioned. A file delete removed the prints queued from it with nothing said.
Both are still allowed — this pins what has to survive, and what has to be
asked about first.
"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.database import Base
import auth.models            # noqa: F401
import printers.models        # noqa: F401
import files.models           # noqa: F401
import jobs.models            # noqa: F401
import queue_requests.models  # noqa: F401
from files import service as files_service
from files.models import Part, PartFolder, PrintFile
from files.schemas import FolderCreate, PartCreate, PartUpdate
from files.service import PartError
from jobs import service as jobs_service
from jobs.models import QUEUED, SUCCESS, Job
from jobs.schemas import JobCreate
from queue_requests import service as requests_service
from queue_requests.models import PENDING, PartRequest
from queue_requests.schemas import RequestCreate


@pytest.fixture
def db():
    """Matches production's connection setup — core/database.py turns
    `foreign_keys` ON per connection, and every ON DELETE rule in this file is
    inert without it."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def _fks(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


@pytest.fixture
def part(db):
    p = Part(name="Tray clip")
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


@pytest.fixture
def pf(db, part):
    f = PrintFile(original_filename="clip.gcode.3mf", stored_name="u1",
                  sha256="a" * 64, size_bytes=1, verified=True,
                  part_id=part.id, selected_plate=1, quantity_per_print=1)
    db.add(f)
    db.commit()
    db.refresh(f)
    return f


# --- deleting a part must leave the request still saying what it wants (#F05) --

def test_deleting_a_part_keeps_the_request_readable(db, part):
    """The request form sends no free text when a part is picked, so nulling
    part_id left the staff inbox showing "part x40" — a pending request naming
    nothing, and an approve dialog with no part to group its file list by."""
    req = requests_service.create_request(
        db, None, RequestCreate(part_id=part.id, quantity=40))
    assert req.part_text is None

    files_service.delete_part(db, part)

    db.refresh(req)
    assert req.part_id is None          # the part really is gone
    assert req.part_text == "Tray clip"  # but the row still says what was asked
    assert req.status == PENDING


def test_a_request_that_typed_its_own_text_keeps_that_text(db, part):
    """Only a request with nothing else to show borrows the part's name."""
    req = requests_service.create_request(
        db, None, RequestCreate(part_id=part.id, part_text="the wide one",
                                quantity=2))
    files_service.delete_part(db, part)
    db.refresh(req)
    assert req.part_text == "the wide one"


# --- queued prints for a deleted part credit nothing, so say so (#F06) --------

def test_part_delete_impact_counts_the_queued_prints(db, part, pf):
    jobs_service.create_jobs(db, JobCreate(file_id=pf.id, copies=3))
    impact = files_service.part_delete_impact(db, part)
    assert impact["queued_jobs"] == 3
    assert impact["files"] == 1


def test_a_finished_print_is_not_counted_as_pending_work(db, part, pf):
    """Terminal rows are history — they keep their credit and are not a reason
    to warn about anything."""
    job = jobs_service.create_jobs(db, JobCreate(file_id=pf.id))[0]
    job.status = SUCCESS
    db.commit()
    assert files_service.part_delete_impact(db, part)["queued_jobs"] == 0


# --- deleting a file destroys the prints queued from it (#F07) ---------------

def test_queued_jobs_for_file_counts_what_the_delete_would_take(db, pf):
    jobs_service.create_jobs(db, JobCreate(file_id=pf.id, copies=10))
    assert files_service.queued_jobs_for_file(db, pf) == 10


def test_the_count_ignores_finished_prints(db, pf):
    job = jobs_service.create_jobs(db, JobCreate(file_id=pf.id))[0]
    job.status = SUCCESS
    db.commit()
    assert files_service.queued_jobs_for_file(db, pf) == 0


# --- part names are stored the way they are looked up (#F13) -----------------

def test_a_pasted_name_with_trailing_space_is_not_a_second_part(db):
    """Only the query was stripped, never the stored value, so "Tray clip "
    never matched "Tray clip" and the next upload made a second part with the
    produced totals split across the two."""
    files_service.create_part(db, PartCreate(name="Tray clip "))
    assert files_service.get_part_by_name(db, "Tray clip") is not None
    with pytest.raises(PartError, match="already exists"):
        files_service.create_part(db, PartCreate(name="tray clip"))


def test_inner_whitespace_is_normalised_too(db):
    p = files_service.create_part(db, PartCreate(name="  Tray   clip  "))
    assert p.name == "Tray clip"


def test_a_blank_name_is_refused(db):
    for blank in ("", "   ", "\t\n"):
        with pytest.raises(PartError, match="Give the part a name"):
            files_service.create_part(db, PartCreate(name=blank))


def test_renaming_onto_another_parts_name_is_refused(db):
    files_service.create_part(db, PartCreate(name="Alpha"))
    beta = files_service.create_part(db, PartCreate(name="Beta"))
    with pytest.raises(PartError, match="already exists"):
        files_service.update_part(db, beta, PartUpdate(name="alpha"))


def test_recapitalising_a_part_is_still_allowed(db):
    p = files_service.create_part(db, PartCreate(name="bracket"))
    assert files_service.update_part(db, p, PartUpdate(name="Bracket")).name \
        == "Bracket"


# --- deleting a folder must not leave two identical siblings (#F14) ----------

def test_promoting_children_does_not_create_two_folders_with_one_name(db):
    """Delete "A" while both /Jigs and /A/Jigs exist and the tree used to end up
    with two indistinguishable "Jigs" rows — the exact state every rename and
    move refuses."""
    files_service.create_folder(db, FolderCreate(name="Jigs"))
    a = files_service.create_folder(db, FolderCreate(name="A"))
    files_service.create_folder(db, FolderCreate(name="Jigs", parent_id=a.id))

    files_service.delete_folder(db, a)

    roots = sorted(f.name for f in files_service.list_folders(db))
    assert roots == ["Jigs", "Jigs (2)"]
    assert len(set(roots)) == len(roots)


def test_a_child_with_no_clash_keeps_its_name(db):
    a = files_service.create_folder(db, FolderCreate(name="A"))
    files_service.create_folder(db, FolderCreate(name="Fixtures", parent_id=a.id))
    files_service.delete_folder(db, a)
    assert [f.name for f in files_service.list_folders(db)] == ["Fixtures"]
