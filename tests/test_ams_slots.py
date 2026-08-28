"""Choosing which AMS slot a print takes its material from (#54).

Matching by material and colour (tests/test_ams_mapping.py) answers "is the
filament this plate needs loaded somewhere?". It cannot answer the question that
gets asked standing at the machine — *which* of the two PLA spools should this
print burn down, the nearly-empty one so it gets finished off, or the full one so
a 9-hour print doesn't run out at 3am. That is a decision about the shop, not
about the file, so an explicit choice is taken as given.

Three properties matter, and each has a test below:

  * an override is taken as given and never re-matched, so it also silences the
    "not loaded in any tray" block for that filament — there is nothing left to
    resolve;
  * everything *not* overridden still auto-matches exactly as before;
  * a bad choice is refused before any side effect, because the next thing
    start_job does is push a file onto an SD card.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from jobs.service import (
    JobError,
    _ams_mapping_for,
    ams_plan,
    resolve_slots,
    tray_label,
)
from printers.schemas import AMSTray, PrinterStatus


def _pf(filaments, index=1):
    return SimpleNamespace(
        plates_json=json.dumps([{"index": index, "filaments": filaments}]))


def _tray(unit, slot, type_, color, empty=False):
    return AMSTray(unit=unit, slot=slot, type=type_, color=color, empty=empty)


# Two indistinguishable PLA spools: the case auto-matching cannot decide and a
# person can. Global trays 0 and 2.
TWO_REDS = [_tray(0, 0, "PLA", "FF0000FF"), _tray(0, 2, "PLA", "FF0000FF")]
ONE_RED = _pf([{"fid": "1", "type": "PLA", "color": "#FF0000"}])


# --- the mapping honours an explicit slot ----------------------------------- #

def test_a_chosen_tray_wins_over_the_matcher():
    auto = _ams_mapping_for(ONE_RED, 1, TWO_REDS).mapping
    assert auto == [0]                                   # lowest matching tray
    assert _ams_mapping_for(ONE_RED, 1, TWO_REDS, slots={0: 2}).mapping == [2]


def test_filaments_left_out_still_auto_match():
    """Choosing one slot must not turn the other filaments into identity maps."""
    pf = _pf([{"fid": "1", "type": "PLA", "color": "#FF0000"},
              {"fid": "2", "type": "ASA", "color": "#000000"}])
    trays = [_tray(0, 0, "ASA", "000000FF"), _tray(0, 1, "PLA", "FF0000FF")]
    res = _ams_mapping_for(pf, 1, trays, slots={0: 3})
    assert res.mapping == [3, 0]        # tool 0 as told, tool 1 matched to ASA
    assert res.unmatched == []


def test_an_overridden_filament_is_never_reported_unmatched():
    """This is what makes the chooser the *fix* for the ⚠ AMS badge rather than
    another way to hit it: the material isn't loaded anywhere the matcher would
    accept, and saying which tray to use settles it without forcing."""
    pf = _pf([{"fid": "1", "type": "ASA", "color": "#000000"}])
    trays = [_tray(0, 1, "PLA", "000000FF")]
    assert [f["type"] for f in _ams_mapping_for(pf, 1, trays).unmatched] == ["ASA"]
    res = _ams_mapping_for(pf, 1, trays, slots={0: 1})
    assert res.mapping == [1] and res.unmatched == []


def test_no_slots_is_exactly_the_old_behaviour():
    for slots in (None, {}):
        assert _ams_mapping_for(ONE_RED, 1, TWO_REDS, slots=slots).mapping == [0]


# --- validating a choice ---------------------------------------------------- #

def test_a_tray_the_printer_does_not_have_is_refused():
    with pytest.raises(JobError, match="no AMS tray"):
        resolve_slots(ONE_RED, 1, {0: 7}, TWO_REDS)


def test_an_empty_tray_is_refused_by_its_own_name():
    trays = [*TWO_REDS, _tray(0, 3, None, None, empty=True)]
    with pytest.raises(JobError, match="A4 is empty"):
        resolve_slots(ONE_RED, 1, {0: 3}, trays)


def test_a_filament_the_plate_does_not_use_is_refused():
    """Silently dropping it would accept an instruction and not carry it out."""
    with pytest.raises(JobError, match="does not use filament 3"):
        resolve_slots(ONE_RED, 1, {2: 0}, TWO_REDS)


def test_choosing_a_slot_with_no_ams_state_is_refused():
    with pytest.raises(JobError, match="not reporting any AMS trays"):
        resolve_slots(ONE_RED, 1, {0: 0}, [])


def test_a_plate_with_no_filament_info_has_nothing_to_map():
    with pytest.raises(JobError, match="no filament information"):
        resolve_slots(SimpleNamespace(plates_json=None), 1, {0: 0}, TWO_REDS)


def test_resolve_slots_does_not_judge_the_material():
    """It used to allow a mismatch with a log line, on the theory that picking it
    in a dialog showing both materials was the confirmation. #61 overturned that
    — but the check moved rather than being added here, because an auto-matched
    or force-fallback tray can be just as wrong as a chosen one. This function
    still answers only "can that tray be named at all";
    tests/test_material_guard.py holds the refusal."""
    pf = _pf([{"fid": "1", "type": "ASA", "color": "#000000"}])
    trays = [_tray(0, 0, "PLA", "000000FF")]
    assert resolve_slots(pf, 1, {0: 0}, trays) == {0: 0}


def test_nothing_chosen_needs_no_printer_at_all():
    """The overwhelmingly common start sends no slots, and must not start
    demanding live AMS state to do it."""
    assert resolve_slots(ONE_RED, 1, None, None) == {}


# --- the plan the chooser is built from ------------------------------------- #

def _status(online=True, trays=()):
    return PrinterStatus(printer_id=1, online=online, ams=list(trays))


def test_the_plan_defaults_to_what_the_matcher_would_do():
    """The dialog's "Auto" has to be provably the tray the print would use, so
    it comes from the same resolver start_job calls."""
    plan = ams_plan(ONE_RED, 1, _status(trays=TWO_REDS))
    assert [f.tool for f in plan.filaments] == [0]
    assert plan.filaments[0].tray == 0
    assert [t.tray for t in plan.trays] == [0, 2]
    assert [t.label for t in plan.trays] == ["A1", "A3"]


def test_the_plan_says_so_when_nothing_matches():
    """`_ams_mapping_for` falls back to an identity map, which is a tool index
    that merely looks like a tray. Reporting it as the default would show a tray
    the print is not going to use."""
    pf = _pf([{"fid": "1", "type": "ASA", "color": "#000000"}])
    plan = ams_plan(pf, 1, _status(trays=[_tray(0, 1, "PLA", "000000FF")]))
    assert plan.filaments[0].tray is None
    assert plan.filaments[0].label == "ASA (#000000)"


def test_an_offline_printer_offers_no_trays():
    plan = ams_plan(ONE_RED, 1, _status(online=False, trays=TWO_REDS))
    assert plan.trays == []
    assert plan.filaments[0].tray is None


def test_a_deleted_file_leaves_the_trays_readable():
    """file_id is NULL once the source file is deleted (#17). There is nothing to
    map, but which spools are in is still a fair question."""
    plan = ams_plan(None, 1, _status(trays=TWO_REDS))
    assert plan.filaments == [] and len(plan.trays) == 2


def test_multi_ams_units_are_lettered_the_way_the_machine_labels_them():
    assert tray_label(_tray(0, 0, "PLA", None)) == "A1"
    assert tray_label(_tray(1, 3, "PLA", None)) == "B4"
    # Which is the same numbering the ams_mapping value is derived from.
    plan = ams_plan(ONE_RED, 1, _status(trays=[_tray(1, 2, "PLA", "FF0000FF")]))
    assert plan.trays[0].tray == 6 and plan.trays[0].label == "B3"


# --- start_job: where the choice is applied, and when it is refused --------- #
# Ordering is the point. start_job commits STARTING and pushes the file to an SD
# card over a blocking FTP transfer; a slot that cannot be honoured has to be
# refused *before* that, or a rejected start leaves a file on the machine and a
# row that has to be requeued.

@pytest.fixture
def started(db, printer, monkeypatch):
    """start_job against a printer that answers, with the transfer stubbed out.

    Returns (start, transfers) — call `start(job, **kw)` and read `transfers` to
    see whether the file was pushed.
    """
    from jobs import service as jobs_service

    transfers: list[str] = []
    monkeypatch.setattr(jobs_service, "ftp_upload",
                        lambda *a, **k: transfers.append(a[3] if len(a) > 3 else ""))
    monkeypatch.setattr(jobs_service.manager, "get_client",
                        lambda pid: SimpleNamespace(
                            connected=True, forget_print_progress=lambda: None,
                            clean_print_error=lambda: None,
                            start_print=lambda *a, **k: True))
    monkeypatch.setattr(jobs_service.manager, "status",
                        lambda pid: _status(trays=TWO_REDS))
    return jobs_service.start_job, transfers


@pytest.fixture
def db():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from core.database import Base
    import auth.models          # noqa: F401
    import printers.models      # noqa: F401
    import files.models         # noqa: F401
    import jobs.models          # noqa: F401

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


@pytest.fixture
def printer(db):
    from printers.models import Printer

    p = Printer(name="P1", model="H2D", ip_address="10.0.0.9", access_code="x")
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


@pytest.fixture
def queued(db, printer):
    from files.models import PrintFile
    from jobs.models import QUEUED, Job

    f = PrintFile(original_filename="clip.gcode.3mf", stored_name="u1",
                  sha256="a" * 64, size_bytes=1, verified=True, plate_count=1,
                  plates_json=json.dumps([{"index": 1, "filaments": [
                      {"fid": "1", "type": "PLA", "color": "#FF0000"}]}]),
                  selected_plate=1)
    db.add(f)
    db.commit()
    job = Job(printer_id=printer.id, file_id=f.id, plate=1, quantity=1,
              use_ams=True, remote_name="clip.gcode.3mf", status=QUEUED,
              position=1)
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def test_a_chosen_slot_reaches_the_printer(db, queued, started):
    from jobs.models import PRINTING

    start, transfers = started
    job = start(db, queued, slots={0: 2})
    assert job.status == PRINTING
    assert transfers == ["clip.gcode.3mf"]


def test_a_slot_the_printer_does_not_have_is_refused_before_the_transfer(db, queued,
                                                                        started):
    from jobs.models import QUEUED

    start, transfers = started
    with pytest.raises(JobError, match="no AMS tray"):
        start(db, queued, slots={0: 7})
    assert transfers == [], "the file must not be pushed for a start that failed"
    assert queued.status == QUEUED, "and the job must still be queued"


def test_slots_are_refused_for_a_job_queued_without_the_ams(db, queued, started):
    """`use_ams=False` sends `ams_mapping:[255]` — the external spool. Accepting a
    tray for it would be accepting an instruction and dropping it."""
    start, transfers = started
    queued.use_ams = False
    db.commit()
    with pytest.raises(JobError, match="without the AMS"):
        start(db, queued, slots={0: 0})
    assert transfers == []
    # Without slots, that same job starts exactly as it always did.
    assert start(db, queued).status == "printing"
