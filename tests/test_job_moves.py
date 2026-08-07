"""HTTP-level contract for moving a queued job between queues (#43).

`POST /api/jobs/{id}/assign` is one endpoint for every direction — onto a
printer, back to the general queue, or straight from one printer to another —
because a queue is only ever `jobs.printer_id`. These pin the two things the
service tests can't see: that `printer_id: null` is accepted and means the
general queue, and that *omitting* it is a 422 rather than a silent unassign.
"""
from __future__ import annotations

import pytest

from core.database import SessionLocal
from files.models import PrintFile
from jobs.models import PRINTING, QUEUED, Job
from printers.models import Printer


@pytest.fixture
def op(client_as):
    return client_as("operator")


def _printer(name: str, ip: str) -> int:
    with SessionLocal() as db:
        p = Printer(name=name, model="H2D", ip_address=ip, access_code="x")
        db.add(p)
        db.commit()
        return p.id


def _job(printer_id: int | None, status: str = QUEUED, position: int = 1) -> int:
    with SessionLocal() as db:
        f = PrintFile(original_filename="clip.gcode.3mf", stored_name="u1",
                      sha256="a" * 64, size_bytes=1, verified=True)
        db.add(f)
        db.commit()
        job = Job(printer_id=printer_id, file_id=f.id, plate=1, quantity=1,
                  remote_name="clip.gcode.3mf", status=status, position=position)
        db.add(job)
        db.commit()
        return job.id


def test_move_off_a_printer_into_the_general_queue(op):
    pid = _printer("P1", "10.0.0.9")
    jid = _job(pid)
    r = op.post(f"/api/jobs/{jid}/assign", json={"printer_id": None})
    assert r.status_code == 200
    assert r.json()["printer_id"] is None
    assert [j["id"] for j in op.get("/api/jobs/backlog").json()] == [jid]


def test_move_straight_from_one_printer_to_another(op):
    a, b = _printer("P1", "10.0.0.9"), _printer("P2", "10.0.0.10")
    jid = _job(a)
    r = op.post(f"/api/jobs/{jid}/assign", json={"printer_id": b})
    assert r.status_code == 200
    assert r.json()["printer_id"] == b
    # It never passed through the backlog on the way.
    assert op.get("/api/jobs/backlog").json() == []


def test_a_move_with_no_destination_is_rejected(op):
    """Omitting printer_id is a client bug; defaulting it to None would answer
    that bug by quietly emptying a printer's queue."""
    jid = _job(_printer("P1", "10.0.0.9"))
    assert op.post(f"/api/jobs/{jid}/assign", json={}).status_code == 422


def test_a_running_print_cannot_be_moved(op):
    jid = _job(_printer("P1", "10.0.0.9"), status=PRINTING)
    r = op.post(f"/api/jobs/{jid}/assign", json={"printer_id": None})
    assert r.status_code == 409
    assert "not queued" in r.json()["detail"]


def test_move_to_an_unknown_printer_is_rejected(op):
    jid = _job(None)
    assert op.post(f"/api/jobs/{jid}/assign",
                   json={"printer_id": 4242}).status_code == 409
