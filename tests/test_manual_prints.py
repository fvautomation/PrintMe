"""Hand-logged historical prints (#31).

Prints that ran before PrintMe — or on a machine it wasn't watching — are typed
into the log book as ordinary job rows with `source='manual'`, created already
terminal. The rules worth pinning:

  * the figures are *guessed* from the part's newest verified file and scaled to
    the quantity, but every one of them is overridable;
  * a name with no match creates the part (a back-fill is exactly when the part
    isn't in the library yet) while never creating a second casing of one that is;
  * the entry lands in every stats aggregate with no special-casing, because it
    is a normal job row with a real started_at/ended_at pair.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from files.models import Part, PrintFile
from jobs import router as jobs_router
from jobs import service
from jobs.models import FAILED, SOURCE_MANUAL, SUCCESS
from jobs.schemas import ManualPrintCreate
from jobs.service import JobError
from printers.models import Printer
from stats import router as stats_router
from stats import service as stats_service


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


PLATES = json.dumps([{"index": 1, "filaments": [{"fid": 1, "type": "ASA",
                                                 "used_g": 40.0}]}])


@pytest.fixture
def fixtures(db):
    """A printer, a part, and a 4-up plate that costs 40 g and 2 h per run."""
    printer = Printer(name="P1", model="H2D", ip_address="10.0.0.9",
                      access_code="x")
    part = Part(name="Bracket", number="B-1")
    db.add_all([printer, part])
    db.commit()
    pf = PrintFile(original_filename="bracket.gcode.3mf", stored_name="u1",
                   sha256="a" * 64, size_bytes=1, verified=True,
                   total_weight_g=40.0, total_time_s=7200, quantity_per_print=4,
                   plates_json=PLATES, part_id=part.id)
    db.add(pf)
    db.commit()
    for obj in (printer, part, pf):
        db.refresh(obj)
    return printer, part, pf


# --- the guess ------------------------------------------------------------- #

def test_guess_comes_from_the_newest_verified_file(db, fixtures):
    printer, part, pf = fixtures
    g = service.guess_for_part(db, part.id, quantity=4)
    assert g.filament_g == 40.0
    assert g.minutes == 120.0
    assert g.material == "ASA"
    assert g.source_file == "bracket.gcode.3mf"


def test_guess_scales_with_quantity(db, fixtures):
    """40 objects off a 4-up plate is ten plate runs of filament and time."""
    printer, part, pf = fixtures
    g = service.guess_for_part(db, part.id, quantity=40)
    assert g.filament_g == 400.0
    assert g.minutes == 1200.0


def test_guess_prefers_the_newest_revision(db, fixtures):
    printer, part, pf = fixtures
    newer = PrintFile(original_filename="bracket_v2.gcode.3mf", stored_name="u2",
                      sha256="b" * 64, size_bytes=1, verified=True,
                      total_weight_g=55.0, total_time_s=3600,
                      quantity_per_print=4, part_id=part.id,
                      uploaded_at=datetime(2026, 8, 1, 9, 0, 0))
    pf.uploaded_at = datetime(2026, 7, 1, 9, 0, 0)
    db.add(newer)
    db.commit()

    assert service.guess_for_part(db, part.id, 4).filament_g == 55.0


def test_guess_ignores_unverified_files(db, fixtures):
    printer, part, pf = fixtures
    pf.verified = False
    db.commit()
    g = service.guess_for_part(db, part.id, 4)
    assert (g.filament_g, g.minutes, g.material, g.source_file) == \
        (None, None, None, None)


def test_guess_is_empty_for_a_part_with_no_file(db, fixtures):
    printer, part, pf = fixtures
    bare = Part(name="Spacer")
    db.add(bare)
    db.commit()
    assert service.guess_for_part(db, bare.id, 10).filament_g is None


# --- recording ------------------------------------------------------------- #

def test_records_a_terminal_job_with_the_guessed_figures(db, fixtures):
    printer, part, pf = fixtures
    job = service.record_manual_print(db, printer.id, date(2026, 6, 15),
                                      quantity=8, part_id=part.id)
    assert job.source == SOURCE_MANUAL
    assert job.status == SUCCESS
    assert job.quantity == 8
    assert job.part_id == part.id
    assert job.printer_id == printer.id
    # No file link: the revision that actually ran may not be in the library, so
    # the figures live on the row itself.
    assert job.file_id is None
    assert job.filament_g == 80.0          # two runs of a 4-up 40 g plate
    assert job.material == "ASA"
    # A real started/ended pair, because that's what stats aggregate on.
    assert job.ended_at == datetime(2026, 6, 15, 12, 0, 0)
    assert job.ended_at - job.started_at == timedelta(hours=4)


def test_explicit_figures_override_the_guess(db, fixtures):
    printer, part, pf = fixtures
    job = service.record_manual_print(db, printer.id, date(2026, 6, 15),
                                      quantity=8, part_id=part.id,
                                      filament_g=12.5, minutes=30,
                                      material="PETG", note=" pre-PrintMe ")
    assert job.filament_g == 12.5
    assert job.material == "PETG"
    assert job.ended_at - job.started_at == timedelta(minutes=30)
    assert job.note == "pre-PrintMe"


def test_zero_figures_are_kept_not_re_guessed(db, fixtures):
    """0 g is an answer ("I don't want this counted"), not a missing value."""
    printer, part, pf = fixtures
    job = service.record_manual_print(db, printer.id, date(2026, 6, 15),
                                      quantity=1, part_id=part.id,
                                      filament_g=0, minutes=0)
    assert job.filament_g == 0
    assert job.started_at == job.ended_at


def test_a_failed_past_print_credits_no_parts(db, fixtures):
    printer, part, pf = fixtures
    job = service.record_manual_print(db, printer.id, date(2026, 6, 15),
                                      quantity=8, part_id=part.id,
                                      status=FAILED)
    assert job.status == FAILED
    assert job.quantity == 0


def test_a_new_part_name_creates_the_part(db, fixtures):
    printer, part, pf = fixtures
    job = service.record_manual_print(db, printer.id, date(2026, 6, 1),
                                      quantity=3, part_name=" Tray clip ",
                                      material="PLA", minutes=45)
    created = db.get(Part, job.part_id)
    assert created.name == "Tray clip"
    assert job.remote_name == "Tray clip"
    # Nothing to estimate from, so the entered figures are all there is.
    assert job.material == "PLA"
    assert job.filament_g is None


def test_an_existing_name_reuses_the_part_whatever_the_casing(db, fixtures):
    """Otherwise "bracket" becomes a second part and splits the produced total."""
    printer, part, pf = fixtures
    job = service.record_manual_print(db, printer.id, date(2026, 6, 1),
                                      quantity=1, part_name="bracket")
    assert job.part_id == part.id
    assert db.query(Part).count() == 1


def test_material_is_recorded_when_the_part_has_no_sliced_file(db, fixtures):
    printer, part, pf = fixtures
    service.record_manual_print(db, printer.id, date(2026, 6, 1), quantity=2,
                                part_name="Spacer", material="TPU")
    rows = {r["name"]: r for r in stats_service.part_stats(db)}
    assert rows["Spacer"]["materials"] == ["TPU"]
    # A part with a file still reads its material out of the 3mf.
    assert rows["Bracket"]["materials"] == ["ASA"]


# --- validation ------------------------------------------------------------ #

@pytest.mark.parametrize("kwargs, message", [
    ({"printer_id": 999}, "Printer not found"),
    ({"status": "cancelled"}, "success"),
    ({"quantity": -1}, "Quantity"),
    ({"quantity": 10_001}, "Quantity"),
    ({"printed_on": date.today() + timedelta(days=1)}, "future"),
    ({"filament_g": -5}, "Filament"),
    ({"filament_g": 100_001}, "Filament"),
    ({"minutes": 60 * 24 * 31}, "Print time"),
    ({"part_id": 4242}, "Part not found"),
    ({"part_id": None, "part_name": "  "}, "Pick a part"),
    ({"part_id": None, "part_name": "x" * 121}, "too long"),
])
def test_rejects_nonsense(db, fixtures, kwargs, message):
    printer, part, pf = fixtures
    args = {"printer_id": printer.id, "printed_on": date(2026, 6, 1),
            "quantity": 1, "part_id": part.id}
    args.update(kwargs)
    with pytest.raises(JobError, match=message):
        service.record_manual_print(db, **args)


def test_nothing_is_written_when_the_entry_is_rejected(db, fixtures):
    printer, part, pf = fixtures
    with pytest.raises(JobError):
        service.record_manual_print(db, printer.id, date(2026, 6, 1), quantity=1,
                                    part_name="Brand new", status="cancelled")
    # The part must not survive a rejected entry — validation runs first.
    assert db.query(Part).count() == 1


# --- it counts ------------------------------------------------------------- #

def test_a_past_print_lands_in_the_stats(db, fixtures):
    printer, part, pf = fixtures
    service.record_manual_print(db, printer.id, date(2026, 6, 15), quantity=8,
                                part_id=part.id)

    row = stats_service.printer_stats(db)[0]
    assert row["success"] == 1
    assert row["manual"] == 1
    assert row["parts_produced"] == 8
    assert row["filament_g"] == 80.0
    assert row["print_hours"] == 4.0

    s = stats_service.summary(db)
    assert s["total_manual"] == 1
    assert s["total_parts_produced"] == 8
    assert s["total_print_hours"] == 4.0


# --- the API surface ------------------------------------------------------- #
# Exercised through the router functions (the app has no HTTP test rig), which is
# where JobError becomes a 400 and where the log row gets its display material.

def test_api_logs_a_past_print_and_labels_its_material(db, fixtures):
    printer, part, pf = fixtures
    out = jobs_router.api_log_past_print(
        ManualPrintCreate(printer_id=printer.id, printed_on=date(2026, 6, 15),
                          quantity=8, part_id=part.id), db)
    assert out.source == SOURCE_MANUAL
    assert out.part_name == "Bracket"
    assert out.printer_name == "P1"
    assert out.filament_used_g == 80.0
    assert out.duration_s == 4 * 3600
    assert out.material_label == "ASA"


def test_api_rejects_a_bad_entry_with_a_400(db, fixtures):
    printer, part, pf = fixtures
    with pytest.raises(HTTPException) as exc:
        jobs_router.api_log_past_print(
            ManualPrintCreate(printer_id=printer.id, printed_on=date(2026, 6, 15),
                              quantity=1, part_id=4242), db)
    assert exc.value.status_code == 400


def test_api_guess_is_404_for_an_unknown_part(db, fixtures):
    with pytest.raises(HTTPException) as exc:
        jobs_router.api_manual_guess(part_id=4242, quantity=1, db=db)
    assert exc.value.status_code == 404


def test_api_guess_returns_the_prefill(db, fixtures):
    printer, part, pf = fixtures
    g = jobs_router.api_manual_guess(part_id=part.id, quantity=4, db=db)
    assert (g.filament_g, g.minutes, g.material) == (40.0, 120.0, "ASA")


def test_stats_api_rejects_a_backwards_window(db):
    with pytest.raises(HTTPException) as exc:
        stats_router.api_printer_stats(start=date(2026, 7, 1),
                                       end=date(2026, 6, 1), db=db)
    assert exc.value.status_code == 400


def test_update_log_can_correct_the_material(db, fixtures):
    printer, part, pf = fixtures
    job = service.record_manual_print(db, printer.id, date(2026, 6, 15),
                                      quantity=1, part_id=part.id)
    service.update_log(db, job, material="PETG-CF")
    assert job.material == "PETG-CF"
    service.update_log(db, job, material="")     # back to the file's figure
    assert job.material is None
