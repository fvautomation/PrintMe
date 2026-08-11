"""Editing a printer must not cut a running print loose (#57).

`delete()` has always refused a printer with an active job. `update()` did not:
it was a bare `setattr` loop over whatever was supplied. Change `ip_address` or
`access_code`, or untick `enabled`, while a print is running and
`printers.manager.sync()` stops the MQTT client — it compares the live client
against the row and tears down anything reconfigured — while
`JobMonitor._sweep` skips a printer it has no status for. The job it was
watching then sits in PRINTING with no `ended_at` forever: not failed, not
finished, just abandoned, and only fixable by finding it and cancelling it by
hand.

The guard has to be narrow, though. Most of an edit is harmless, and refusing
a rename because a print is running would be its own bug — so what is tested
here is as much what stays allowed as what stops.
"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from jobs.models import CANCELLED, PRINTING, QUEUED, STARTING, SUCCESS, Job
from printers import service as printers_service
from printers.models import Printer
from printers.schemas import PrinterUpdate
from printers.service import PrinterInUseError


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


@pytest.fixture
def printer(db):
    p = Printer(name="P1", model="H2D", ip_address="10.0.0.9",
                access_code="abc123", enabled=True)
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


def _job(db, printer, status) -> Job:
    j = Job(printer_id=printer.id, plate=1, quantity=1, use_ams=True,
            remote_name="clip.gcode.3mf", status=status)
    db.add(j)
    db.commit()
    db.refresh(j)
    return j


# --- the edits that would strand the print ---------------------------------- #

@pytest.mark.parametrize("status", [PRINTING, STARTING])
@pytest.mark.parametrize("change", [
    {"ip_address": "10.0.0.10"},
    {"access_code": "different"},
    {"enabled": False},
])
def test_a_connection_edit_is_refused_while_a_print_runs(db, printer, status,
                                                         change):
    _job(db, printer, status)
    with pytest.raises(PrinterInUseError):
        printers_service.update(db, printer, PrinterUpdate(**change))

    db.rollback()
    db.refresh(printer)
    for field, value in change.items():
        assert getattr(printer, field) != value, "the edit was applied anyway"


def test_the_refusal_names_the_printer_and_what_it_would_break(db, printer):
    """The person doing this is an admin on the printers page who cannot see
    the queue — "409" alone tells them nothing about what to do next."""
    _job(db, printer, PRINTING)
    with pytest.raises(PrinterInUseError) as exc:
        printers_service.update(db, printer,
                                PrinterUpdate(ip_address="10.0.0.10"))
    message = str(exc.value)
    assert "P1" in message
    assert "ip address" in message
    assert "cancel" in message.lower()


def test_several_risky_fields_are_listed_together(db, printer):
    _job(db, printer, PRINTING)
    with pytest.raises(PrinterInUseError, match="ip address and access code"):
        printers_service.update(db, printer, PrinterUpdate(
            ip_address="10.0.0.10", access_code="different"))


# --- what must stay editable ------------------------------------------------ #

def test_a_rename_mid_print_is_still_allowed(db, printer):
    """A name is a label. `sync()` never reads it, so nothing about the running
    print changes — and a printer being busy is no reason to refuse a typo fix."""
    _job(db, printer, PRINTING)
    printers_service.update(db, printer, PrinterUpdate(name="Steve"))
    assert printer.name == "Steve"


def test_the_model_is_still_editable_mid_print(db, printer):
    _job(db, printer, PRINTING)
    printers_service.update(db, printer, PrinterUpdate(model="H2S"))
    assert printer.model == "H2S"


def test_resubmitting_the_same_values_is_not_a_change(db, printer):
    """A form that PUTs every field it rendered must not be refused for the
    fields it did not touch."""
    _job(db, printer, PRINTING)
    printers_service.update(db, printer, PrinterUpdate(
        name="P1 renamed", ip_address="10.0.0.9", access_code="abc123",
        enabled=True))
    assert printer.name == "P1 renamed"


@pytest.mark.parametrize("status", [QUEUED, SUCCESS, CANCELLED])
def test_a_printer_that_is_not_printing_is_freely_editable(db, printer, status):
    """Queued work is intent, not a print in progress, and history is history.
    Taking a machine offline to move it is exactly what `enabled` is for."""
    _job(db, printer, status)
    printers_service.update(db, printer, PrinterUpdate(
        ip_address="10.0.0.11", enabled=False))
    assert printer.ip_address == "10.0.0.11" and printer.enabled is False


def test_another_printers_print_does_not_lock_this_one(db, printer):
    other = Printer(name="P2", model="H2D", ip_address="10.0.0.20",
                    access_code="xyz")
    db.add(other)
    db.commit()
    db.refresh(other)
    _job(db, other, PRINTING)

    printers_service.update(db, printer, PrinterUpdate(enabled=False))
    assert printer.enabled is False


# --- over HTTP -------------------------------------------------------------- #

def test_the_api_answers_409_like_a_busy_delete_does(client_as):
    """Same status as deleting a busy printer, so the page can treat the two
    the same way."""
    from core.database import SessionLocal

    admin = client_as("admin")
    created = admin.post("/api/printers", json={
        "name": "P1", "model": "H2D", "ip_address": "10.0.0.9",
        "access_code": "abc"}).json()

    with SessionLocal() as db:
        db.add(Job(printer_id=created["id"], plate=1, quantity=1, use_ams=True,
                   remote_name="clip.gcode.3mf", status=PRINTING))
        db.commit()

    resp = admin.put(f"/api/printers/{created['id']}",
                     json={"ip_address": "10.0.0.10"})
    assert resp.status_code == 409, resp.text
    assert "running a print" in resp.json()["detail"]

    # And the row is untouched.
    assert admin.get(f"/api/printers/{created['id']}").json()["ip_address"] \
        == "10.0.0.9"


def test_the_api_still_renames_a_busy_printer(client_as):
    from core.database import SessionLocal

    admin = client_as("admin")
    created = admin.post("/api/printers", json={
        "name": "P1", "model": "H2D", "ip_address": "10.0.0.9",
        "access_code": "abc"}).json()

    with SessionLocal() as db:
        db.add(Job(printer_id=created["id"], plate=1, quantity=1, use_ams=True,
                   remote_name="clip.gcode.3mf", status=PRINTING))
        db.commit()

    resp = admin.put(f"/api/printers/{created['id']}", json={"name": "Steve"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "Steve"
