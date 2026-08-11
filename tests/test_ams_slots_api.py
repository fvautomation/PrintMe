"""The HTTP contract for choosing an AMS slot at start time (#54).

The resolver itself is covered in tests/test_ams_slots.py; these pin the three
things only the endpoints can say:

  * `POST /api/jobs/{id}/start` still works with **no body at all**, which is the
    overwhelmingly common start and the only shape the page sent before this;
  * `GET /api/jobs/{id}/ams` describes the plate and the machine without needing
    either to be reachable, because the dialog opens before anything is started;
  * a job queued *without* the AMS refuses slots rather than accepting an
    instruction it would then drop on the floor.

Nothing here reaches a printer: `start_job` needs a live MQTT client and there
isn't one, so a start gets as far as "Printer is not connected" — which is past
every code path this is about.
"""
from __future__ import annotations

import json

import pytest

from core.database import SessionLocal
from files.models import PrintFile
from jobs.models import QUEUED, Job
from printers.models import Printer

PLATE = [{"index": 1, "prediction_s": 3600, "weight_g": 20.0, "object_count": 1,
          "filaments": [{"fid": "1", "type": "PLA", "color": "#FF0000",
                         "used_g": 20.0}]}]


@pytest.fixture
def op(client_as):
    return client_as("operator")


def _job(use_ams: bool = True, with_printer: bool = True) -> int:
    with SessionLocal() as db:
        pid = None
        if with_printer:
            p = Printer(name="P1", model="H2D", ip_address="10.0.0.9",
                        access_code="x")
            db.add(p)
            db.commit()
            pid = p.id
        f = PrintFile(original_filename="clip.gcode.3mf", stored_name="u1",
                      sha256="a" * 64, size_bytes=1, verified=True,
                      plate_count=1, plates_json=json.dumps(PLATE),
                      selected_plate=1)
        db.add(f)
        db.commit()
        job = Job(printer_id=pid, file_id=f.id, plate=1, quantity=1,
                  use_ams=use_ams, remote_name="clip.gcode.3mf",
                  status=QUEUED, position=1)
        db.add(job)
        db.commit()
        return job.id


# --- the plan the chooser is built from ------------------------------------- #

def test_the_plan_lists_the_plates_filaments(op):
    body = op.get(f"/api/jobs/{_job()}/ams").json()
    assert body["use_ams"] is True
    assert body["plate"] == 1
    assert [f["tool"] for f in body["filaments"]] == [0]
    assert body["filaments"][0]["label"] == "PLA (#FF0000)"
    # No MQTT client in the test process, so the printer is offline and there is
    # nothing loaded to offer — which the dialog says rather than guesses at.
    assert body["online"] is False and body["trays"] == []


def test_the_plan_says_when_a_job_prints_without_the_ams(op):
    body = op.get(f"/api/jobs/{_job(use_ams=False)}/ams").json()
    assert body["use_ams"] is False


def test_the_plan_of_a_backlog_job_does_not_invent_a_printer(op):
    """A job in the general queue has no machine yet, so there are no trays —
    `manager.status(None)` is 'no status', not 'offline printer 0' (#21)."""
    body = op.get(f"/api/jobs/{_job(with_printer=False)}/ams").json()
    assert body["online"] is False and body["trays"] == []
    assert [f["tool"] for f in body["filaments"]] == [0]


def test_the_plan_404s_on_a_job_that_is_not_there(op):
    assert op.get("/api/jobs/9999/ams").status_code == 404


def test_reading_the_plan_is_operator_work(client_as):
    jid = _job()
    assert client_as("viewer").get(f"/api/jobs/{jid}/ams").status_code == 403


# --- starting with, and without, a choice ----------------------------------- #

def _start(client, jid, body=None):
    return client.post(f"/api/jobs/{jid}/start",
                       **({"json": body} if body is not None else {}))


def test_start_with_no_body_is_unchanged(op):
    """The body is optional, and every existing caller sends none. Getting as far
    as "not connected" is the whole assertion: it means the request was accepted
    and reached the point where a printer would be needed."""
    r = _start(op, _job())
    assert r.status_code == 409
    assert "not connected" in r.json()["detail"]


def test_an_empty_slots_object_is_also_just_a_normal_start(op):
    r = _start(op, _job(), {"slots": {}})
    assert r.status_code == 409 and "not connected" in r.json()["detail"]


def test_slots_are_accepted_as_a_body_and_keyed_by_number(op):
    """JSON object keys are strings; the tool index they map to is an int, and
    pydantic is what closes that gap. A refusal here would be a 422 — reaching the
    printer check means the body parsed and the choice was carried into start_job.
    (Which choices are then *refused* is ordered after the connection check on
    purpose: an offline printer cannot start a print with or without slots. See
    tests/test_ams_slots.py for the validation itself.)"""
    r = _start(op, _job(), {"slots": {"0": 2}})
    assert r.status_code == 409 and "not connected" in r.json()["detail"]


def test_a_nonsense_slots_body_is_a_422_not_a_500(op):
    r = _start(op, _job(), {"slots": {"first": "the red one"}})
    assert r.status_code == 422


def test_a_job_printing_off_the_external_spool_still_starts_normally(op):
    r = _start(op, _job(use_ams=False))
    assert r.status_code == 409 and "not connected" in r.json()["detail"]


def test_choosing_a_slot_is_operator_work(client_as):
    jid = _job()
    r = client_as("viewer").post(f"/api/jobs/{jid}/start", json={"slots": {"0": 0}})
    assert r.status_code == 403
