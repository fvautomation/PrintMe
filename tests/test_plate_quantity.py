"""Queueing a plate credits *that* plate's objects (#59).

`quantity_per_print` is one number on the file row, seeded from the *selected*
plate and editable. The add-to-queue dialog carried it as a single
`data-qty` on each file option and only resynced when the **file** select
changed — so typing a different plate number left Qty on the plate you had just
moved away from, and `create_jobs` took both fields at face value.

Nothing failed. The job queued, printed, and credited the wrong number of
objects to the part on success: a two-up plate recorded as making eight, or an
eight-up recorded as making two, every time it ran, with the part total drifting
by the difference and nothing anywhere saying so.

Fixed on both sides, because they cover different callers: the server defaults
the quantity from the plate the job will actually run (which is also what the
API gets when called directly), and the dialog resyncs Qty when Plate is typed
into (which is what stops a stale number being *sent* explicitly).
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from files.models import PrintFile
from jobs import service
from jobs.schemas import JobCreate


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


@pytest.fixture
def pf(db):
    """Two plates that make different numbers of things — the whole point."""
    f = PrintFile(original_filename="clip.gcode.3mf", stored_name="u1",
                  sha256="a" * 64, size_bytes=1, verified=True, plate_count=2,
                  total_objects=10, selected_plate=1, quantity_per_print=2,
                  plates_json=json.dumps([
                      {"index": 1, "object_count": 2, "prediction_s": 3600},
                      {"index": 2, "object_count": 8, "prediction_s": 7200}]))
    db.add(f)
    db.commit()
    db.refresh(f)
    return f


# --- the server default ----------------------------------------------------- #

def test_a_named_plate_credits_its_own_objects(db, pf):
    job = service.create_job(db, JobCreate(file_id=pf.id, plate=2))
    assert job.quantity == 8, "plate 2 was credited plate 1's object count"


def test_the_selected_plate_keeps_the_editable_figure(db, pf):
    """`quantity_per_print` is a deliberate answer for the plate it describes —
    someone may have set it to 1 because one of the two comes off scrap — so the
    raw object count must not overwrite it."""
    pf.quantity_per_print = 1
    db.commit()
    job = service.create_job(db, JobCreate(file_id=pf.id, plate=1))
    assert job.quantity == 1


def test_omitting_the_plate_is_unchanged(db, pf):
    job = service.create_job(db, JobCreate(file_id=pf.id))
    assert job.plate == 1 and job.quantity == 2


def test_an_explicit_quantity_is_still_taken_as_given(db, pf):
    """The count credited is a judgement the caller is allowed to make — this
    fixes a stale default, it does not take the field away."""
    job = service.create_job(db, JobCreate(file_id=pf.id, plate=2, quantity=3))
    assert job.quantity == 3


def test_a_plate_with_no_parsed_count_falls_back(db):
    """An unknown count is not a zero one. A file stored before per-plate detail
    was parsed must still queue, with the figure the row does carry — refusing
    it, or crediting 0, would both be worse than the file's own answer."""
    f = PrintFile(original_filename="old.gcode.3mf", stored_name="u2",
                  sha256="b" * 64, size_bytes=1, verified=True, plate_count=0,
                  total_objects=4, selected_plate=1, quantity_per_print=4)
    db.add(f)
    db.commit()
    db.refresh(f)

    job = service.create_job(db, JobCreate(file_id=f.id, plate=3))
    assert job.quantity == 4


def test_every_copy_gets_the_same_corrected_quantity(db, pf):
    jobs = service.create_jobs(db, JobCreate(file_id=pf.id, plate=2, copies=3))
    assert [j.quantity for j in jobs] == [8, 8, 8]


# --- what the dialog is given ----------------------------------------------- #

def test_the_file_reports_objects_per_plate(pf):
    assert pf.objects_by_plate == {1: 2, 2: 8}


def test_a_plate_with_no_count_is_absent_rather_than_zero(db):
    """The dialog has to tell "this plate makes 4" from "nothing is known", so
    it can leave the field alone in the second case instead of typing a 0."""
    f = PrintFile(original_filename="part.gcode.3mf", stored_name="u3",
                  sha256="c" * 64, size_bytes=1, verified=True, plate_count=2,
                  selected_plate=1, quantity_per_print=2,
                  plates_json=json.dumps([
                      {"index": 1, "object_count": 2},
                      {"index": 2, "prediction_s": 900}]))
    db.add(f)
    db.commit()
    assert f.objects_by_plate == {1: 2}


def test_an_unverified_file_reports_nothing(db):
    f = PrintFile(original_filename="bad.3mf", stored_name="u4",
                  sha256="d" * 64, size_bytes=1, verified=False)
    db.add(f)
    db.commit()
    assert f.objects_by_plate == {}


def test_the_counts_reach_the_api(client_as, tmp_path, monkeypatch):
    """The dialog builds its options from /api/files, so the per-plate counts
    have to be on that payload or the client half cannot work."""
    from core.config import settings
    from core.database import SessionLocal
    from files.models import PrintFile as PF

    monkeypatch.setattr(settings, "storage_dir", tmp_path)
    operator = client_as("operator")

    with SessionLocal() as db:
        db.add(PF(original_filename="clip.gcode.3mf", stored_name="u9",
                  sha256="e" * 64, size_bytes=1, verified=True, plate_count=2,
                  selected_plate=1, quantity_per_print=2,
                  plates_json=json.dumps([
                      {"index": 1, "object_count": 2},
                      {"index": 2, "object_count": 8}])))
        db.commit()

    payload = operator.get("/api/files").json()
    row = next(f for f in payload if f["original_filename"] == "clip.gcode.3mf")
    assert row["objects_by_plate"] == {"1": 2, "2": 8}


# --- the dialog wiring ------------------------------------------------------ #

def test_the_dialog_resyncs_quantity_when_the_plate_changes():
    """The reported bug in one assertion: Qty was wired to the *file* select
    only. A regression here is invisible until a part total drifts."""
    page = (__import__("pathlib").Path("templates/jobs.html")).read_text(
        encoding="utf-8")
    assert "syncPlateQty" in page
    assert "getElementById('in-plate').addEventListener('input'" in page
    assert "data-objects=" in page
