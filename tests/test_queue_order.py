"""Ordering a queue, over HTTP (#53).

Dragging a row is a client-side gesture; what it commits is the whole new order of
one queue, which is what these pin. Two things are new here and neither is
cosmetic:

  * **the general queue can be ordered at all.** It was always *stored* in an
    order — `backlog()` sorts on `position` and `_next_position` numbers into it —
    but there was no ▲▼ and no endpoint, so the pile came out oldest-first
    whatever anyone meant to pull onto a machine next.
  * **an order that names a job from somewhere else is not a refusal.** The page
    sends the order it was showing, and between the render and the drop someone
    else may have started or moved a row; dropping the rest of the change over
    that would be worse than applying it.

Dragging *between* queues is deliberately not a thing — that is "Move to…"
(tests/test_job_moves.py) for the reasons in architecture.md (#43) — so there is
nothing to test here about it.
"""
from __future__ import annotations

import pytest

from core.database import SessionLocal
from files.models import PrintFile
from jobs import service
from jobs.models import QUEUED, Job
from printers.models import Printer


@pytest.fixture
def op(client_as):
    return client_as("operator")


def _printer(name="P1", ip="10.0.0.9") -> int:
    with SessionLocal() as db:
        p = Printer(name=name, model="H2D", ip_address=ip, access_code="x")
        db.add(p)
        db.commit()
        return p.id


def _queue(printer_id: int | None, n: int) -> list[int]:
    """n queued jobs in positions 1..n. `stored_name` is UNIQUE, so each call
    brings its own file — a test may fill two queues."""
    with SessionLocal() as db:
        tag = f"u{db.query(PrintFile).count() + 1}"
        f = PrintFile(original_filename="clip.gcode.3mf", stored_name=tag,
                      sha256=tag.ljust(64, "a"), size_bytes=1, verified=True)
        db.add(f)
        db.commit()
        ids = []
        for i in range(1, n + 1):
            job = Job(printer_id=printer_id, file_id=f.id, plate=1, quantity=1,
                      remote_name="clip.gcode.3mf", status=QUEUED, position=i)
            db.add(job)
            db.commit()
            ids.append(job.id)
        return ids


def _order_of(printer_id: int) -> list[int]:
    """A printer's queue in queue order.

    Straight off the rows, not off `/api/jobs?printer_id=…`: that list is newest
    first (it feeds the log book too) and the page sorts it by position itself, so
    reading order out of it would prove nothing about position.
    """
    with SessionLocal() as db:
        return [j.id for j in service.queue_for_printer(db, printer_id)]


# --- a printer's queue ------------------------------------------------------- #

def test_a_row_dragged_to_the_front_lands_there(op):
    pid = _printer()
    a, b, c = _queue(pid, 3)
    r = op.post(f"/api/printers/{pid}/queue/reorder", json={"job_ids": [c, a, b]})
    assert r.status_code == 200
    with SessionLocal() as db:
        assert [j.id for j in db.query(Job).order_by(Job.position).all()] == [c, a, b]


def test_an_id_from_another_queue_is_ignored_not_refused(op):
    """Applying the order that was on screen beats refusing all of it because one
    row moved out from under it."""
    one, two = _printer("P1", "10.0.0.9"), _printer("P2", "10.0.0.10")
    a, b = _queue(one, 2)
    (elsewhere,) = _queue(two, 1)
    r = op.post(f"/api/printers/{one}/queue/reorder",
                json={"job_ids": [b, elsewhere, a]})
    assert r.status_code == 200
    assert _order_of(one) == [b, a]
    # And the outsider kept the position it had in its own queue.
    with SessionLocal() as db:
        assert db.get(Job, elsewhere).position == 1


# --- the general queue ------------------------------------------------------- #

def test_the_general_queue_can_be_ordered(op):
    a, b, c = _queue(None, 3)
    assert [j["id"] for j in op.get("/api/jobs/backlog").json()] == [a, b, c]
    r = op.post("/api/jobs/backlog/reorder", json={"job_ids": [c, b, a]})
    assert r.status_code == 200
    assert [j["id"] for j in op.get("/api/jobs/backlog").json()] == [c, b, a]


def test_ordering_the_backlog_leaves_printer_queues_alone(op):
    """The two are one table separated only by `printer_id`, so a reorder that
    reached across it would silently renumber a machine's work list."""
    pid = _printer()
    on_printer = _queue(pid, 2)
    backlog = _queue(None, 2)
    op.post("/api/jobs/backlog/reorder",
            json={"job_ids": list(reversed(backlog))})
    assert _order_of(pid) == on_printer


def test_ordering_a_queue_is_operator_work(client_as):
    viewer = client_as("viewer")
    assert viewer.post("/api/jobs/backlog/reorder",
                       json={"job_ids": []}).status_code == 403
    assert viewer.post("/api/printers/1/queue/reorder",
                       json={"job_ids": []}).status_code == 403
