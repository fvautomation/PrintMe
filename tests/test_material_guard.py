"""A print must not run out of a tray the AMS says holds something else (#61).

The incident: an ABS-GF plate came off a machine in TPU. Nothing was broken in
the matcher — `_tray_score` disqualifies a TPU tray for an ABS-GF filament, so
the start was correctly refused with "not loaded in any AMS tray". What was
broken is what happened next. That refusal is offered to the operator as *Start
anyway*, and forcing fell back to the slicer's identity map: filament 1 goes to
tray A1, whatever A1 turns out to hold. A1 held TPU.

So the guard is on the *finished* mapping, not on any one way of arriving at it,
because all three ways can point at the wrong tray and only one of them was ever
checked:

  * auto-matching — can't, by construction (`_tray_score` returns -1);
  * a tray named by hand in the chooser — used to be allowed with a log line;
  * the identity fallback taken under `force` — the one that ruined the print.

And the exception #61 asks for, which is why this is a check on materials and
not on trays: a slot the AMS has nothing to say about is *not* a conflict. A
spool nobody told the AMS about reports no type, and printing off one is a thing
people do on purpose. "Refuse a positive disagreement" allows that; "require a
positive agreement" would not.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from jobs.service import JobError, material_conflicts
from printers.schemas import AMSTray, PrinterStatus


def _pf(filaments, index=1):
    return SimpleNamespace(
        plates_json=json.dumps([{"index": index, "filaments": filaments}]))


def _tray(unit, slot, type_, color=None, empty=None):
    # `empty` follows the printer's own rule (printers/status.py): a tray reports
    # empty exactly when it has no material to report.
    return AMSTray(unit=unit, slot=slot, type=type_, color=color,
                   empty=not type_ if empty is None else empty)


# The incident, as data. One ABS-GF filament; the only loaded tray holds TPU.
ABS_GF = _pf([{"fid": "1", "type": "ABS-GF", "color": "#000000"}])
TPU_IN_A1 = [_tray(0, 0, "TPU", "FFFFFFFF")]


# --- the check itself ------------------------------------------------------- #

def test_the_identity_fallback_onto_a_wrong_tray_is_a_conflict():
    """Mapping [0] is what force produces here: tool 0 -> tray 0, which is A1."""
    assert material_conflicts(ABS_GF, 1, [0], TPU_IN_A1) == [
        "filament 1 is ABS-GF but tray A1 holds TPU"]


def test_a_tray_holding_the_right_material_is_no_conflict():
    assert material_conflicts(ABS_GF, 1, [0], [_tray(0, 0, "ABS-GF")]) == []


def test_a_tray_the_ams_cannot_identify_is_no_conflict():
    """The exception #61 asks for. An unidentified spool reports no type, so
    there is no disagreement to refuse — only a claim nobody made."""
    assert material_conflicts(ABS_GF, 1, [0], [_tray(0, 0, None)]) == []


def test_a_plate_that_names_no_material_is_no_conflict():
    """Same rule from the other side: a conflict needs both halves to speak."""
    pf = _pf([{"fid": "1", "color": "#000000"}])
    assert material_conflicts(pf, 1, [0], TPU_IN_A1) == []


def test_comparison_ignores_case_and_padding():
    trays = [_tray(0, 0, " abs-gf ")]
    assert material_conflicts(ABS_GF, 1, [0], trays) == []


def test_every_conflicting_filament_is_named_not_just_the_first():
    """The operator has to fix all of them; reporting one at a time would mean
    a refused start per spool."""
    pf = _pf([{"fid": "1", "type": "ABS-GF"}, {"fid": "2", "type": "PLA"}])
    trays = [_tray(0, 0, "TPU"), _tray(0, 1, "PETG")]
    assert material_conflicts(pf, 1, [0, 1], trays) == [
        "filament 1 is ABS-GF but tray A1 holds TPU",
        "filament 2 is PLA but tray A2 holds PETG"]


def test_a_tool_the_plate_does_not_use_is_not_inspected():
    """`ams_mapping` is padded with -1 for tools this plate skips, and -1 is not
    a tray. Reading it as one would invent a conflict out of the padding."""
    pf = _pf([{"fid": "2", "type": "PLA"}])
    assert material_conflicts(pf, 1, [-1, 0], [_tray(0, 0, "PLA")]) == []


def test_no_ams_state_means_nothing_to_disagree_with():
    """A printer that isn't reporting trays can't be checked, and refusing on
    silence would stop every start made against a reconnecting link."""
    assert material_conflicts(ABS_GF, 1, [0], []) == []
    assert material_conflicts(ABS_GF, 1, [0], None) == []


def test_a_deleted_file_or_an_empty_mapping_checks_nothing():
    assert material_conflicts(None, 1, [0], TPU_IN_A1) == []
    assert material_conflicts(ABS_GF, 1, [], TPU_IN_A1) == []


# --- where it bites: start_job ---------------------------------------------- #
# Same fixtures as tests/test_ams_slots.py, with the printer reporting the TPU
# tray from the incident instead of two PLA spools.

def _status(online=True, trays=()):
    return PrinterStatus(printer_id=1, online=online, ams=list(trays))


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
    """The ABS-GF job from the incident, queued and ready to start."""
    from files.models import PrintFile
    from jobs.models import QUEUED, Job

    f = PrintFile(original_filename="bracket.gcode.3mf", stored_name="u1",
                  sha256="a" * 64, size_bytes=1, verified=True, plate_count=1,
                  plates_json=json.dumps([{"index": 1, "filaments": [
                      {"fid": "1", "type": "ABS-GF", "color": "#000000"}]}]),
                  selected_plate=1)
    db.add(f)
    db.commit()
    job = Job(printer_id=printer.id, file_id=f.id, plate=1, quantity=1,
              use_ams=True, remote_name="bracket.gcode.3mf", status=QUEUED,
              position=1)
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


@pytest.fixture
def machine(monkeypatch):
    """start_job against a printer that answers, with the transfer stubbed.

    Returns `run(trays)` -> (start, transfers, sent): set what the AMS is
    reporting, then call `start(db, job, ...)` and read `transfers` for whether
    the file was pushed and `sent` for the ams_mapping that reached the printer.
    """
    from jobs import service as jobs_service

    def run(trays):
        transfers: list[str] = []
        sent: list[list[int]] = []
        monkeypatch.setattr(
            jobs_service, "ftp_upload",
            lambda *a, **k: transfers.append(a[3] if len(a) > 3 else ""))
        monkeypatch.setattr(
            jobs_service.manager, "get_client",
            lambda pid: SimpleNamespace(
                connected=True, forget_print_progress=lambda: None,
                clean_print_error=lambda: None,
                start_print=lambda *a, **k: sent.append(k["ams_mapping"]) or True))
        monkeypatch.setattr(jobs_service.manager, "status",
                            lambda pid: _status(trays=trays))
        return jobs_service.start_job, transfers, sent

    return run


def test_forcing_past_a_missing_spool_no_longer_prints_it_in_the_wrong_one(
        db, queued, machine):
    """The incident, end to end. Before #61 this started and came off in TPU."""
    from jobs.models import QUEUED

    start, transfers, sent = machine(TPU_IN_A1)
    with pytest.raises(JobError, match="Wrong material"):
        start(db, queued, force=True)
    assert transfers == [] and sent == [], "nothing may reach the machine"
    assert queued.status == QUEUED, "and the job stays startable once fixed"


def test_the_refusal_names_the_filament_the_tray_and_both_materials(db, queued,
                                                                    machine):
    """It is read standing at the printer, so it has to say which spool to pull
    and what to put there — not "material mismatch"."""
    start, _, _ = machine(TPU_IN_A1)
    with pytest.raises(JobError) as exc:
        start(db, queued, force=True)
    for fragment in ("filament 1", "ABS-GF", "A1", "TPU"):
        assert fragment in str(exc.value)


def test_that_refusal_is_not_forceable(db, queued, machine):
    """AmsMappingError is what the UI turns into "Start anyway". A wrong material
    must not be that class, or force would just be offered a second time."""
    from jobs.service import AmsMappingError

    start, _, _ = machine(TPU_IN_A1)
    with pytest.raises(JobError) as exc:
        start(db, queued, force=True)
    assert not isinstance(exc.value, AmsMappingError)


def test_choosing_the_wrong_tray_by_hand_is_refused_before_the_transfer(db, queued,
                                                                       machine):
    """The chooser used to allow this with a warning in the log."""
    from jobs.models import QUEUED

    start, transfers, _ = machine([_tray(0, 0, "TPU"), _tray(0, 1, "ABS-GF")])
    with pytest.raises(JobError, match="Wrong material"):
        start(db, queued, slots={0: 0})
    assert transfers == []
    assert queued.status == QUEUED


def test_the_right_tray_still_starts(db, queued, machine):
    """The guard has to be invisible on every correct start, including the one
    where the operator names the tray themselves."""
    from jobs.models import PRINTING

    start, transfers, sent = machine([_tray(0, 0, "TPU"), _tray(0, 1, "ABS-GF")])
    job = start(db, queued, slots={0: 1})
    assert job.status == PRINTING
    assert transfers == ["bracket.gcode.3mf"] and sent == [[1]]


def test_auto_matching_the_right_tray_still_starts(db, queued, machine):
    from jobs.models import PRINTING

    start, _, sent = machine([_tray(0, 0, "TPU"), _tray(0, 1, "ABS-GF")])
    assert start(db, queued).status == PRINTING
    assert sent == [[1]], "matched to A2 on material, not to A1 on position"


def test_forcing_onto_a_slot_the_ams_cannot_identify_is_still_allowed(db, queued,
                                                                     machine):
    """#61's explicit exception: the ABS-GF is in the machine, the AMS was just
    never told. Nothing contradicts the plate, so the start goes through — this
    is the path that has to survive the refusal above."""
    from jobs.models import PRINTING

    start, transfers, sent = machine([_tray(0, 0, None)])
    assert start(db, queued, force=True).status == PRINTING
    assert transfers == ["bracket.gcode.3mf"] and sent == [[0]]


def test_a_missing_spool_is_still_the_forceable_refusal_first(db, queued, machine):
    """Order matters: "not loaded anywhere" is the operator's call to overrule,
    so it must be what an unforced start says, not the wrong-material one."""
    from jobs.service import AmsMappingError

    start, _, _ = machine(TPU_IN_A1)
    with pytest.raises(AmsMappingError, match="Not loaded in any AMS tray"):
        start(db, queued)


def test_a_job_printing_off_the_external_spool_is_not_material_checked(db, queued,
                                                                      machine):
    """`use_ams=False` sends ams_mapping [255], which indexes no tray at all. The
    spool on the back of the machine is not something the AMS reports on."""
    from jobs.models import PRINTING

    queued.use_ams = False
    db.commit()
    start, _, sent = machine(TPU_IN_A1)
    assert start(db, queued).status == PRINTING
    assert sent == [[255]]
