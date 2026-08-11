"""Part/queue request tests (#12): submit, approve->queue, reject, validation."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
import queue_requests.models  # noqa: F401
from auth import service as auth_service
from auth.models import ADMIN, OPERATOR, REQUESTER
from files.models import Part, PrintFile
from jobs import service as jobs_service
from queue_requests import service
from queue_requests.models import APPROVED, PENDING, REJECTED
from queue_requests.schemas import ApproveRequest, RequestCreate
from queue_requests.service import RequestError


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


@pytest.fixture
def part(db):
    p = Part(name="Tray clip", number="TC-1")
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


# --- roles ---
def test_create_user_roles_and_is_staff(db):
    admin = auth_service.create_user(db, "a", "pw", role=ADMIN)
    op = auth_service.create_user(db, "o", "pw", role=OPERATOR)
    req = auth_service.create_user(db, "r", "pw", role=REQUESTER)
    assert admin.is_admin and admin.is_staff
    assert op.is_staff and not op.is_admin
    assert not req.is_staff


def test_oauth_user_provisioned_as_requester(db):
    u = auth_service.upsert_oauth_user(db, sub="abc", email="jo@x.com", name="Jo")
    assert u.role == REQUESTER
    assert u.password_hash == ""
    # Second call with same sub links, doesn't duplicate.
    again = auth_service.upsert_oauth_user(db, sub="abc", email="jo@x.com", name="Jo")
    assert again.id == u.id
    assert len(auth_service.list_users(db)) == 1


# --- requests ---
def test_submit_request_with_part(db, part):
    r = service.create_request(db, requester_id=None,
                               data=RequestCreate(part_id=part.id, quantity=3))
    assert r.status == PENDING
    assert r.quantity == 3


def test_submit_requires_part_or_text(db):
    with pytest.raises(RequestError):
        service.create_request(db, None, RequestCreate())


def test_submit_free_text_ok(db):
    r = service.create_request(db, None, RequestCreate(part_text="a widget"))
    assert r.part_text == "a widget"


# --- how many parts may be asked for (#42) ---
def test_quantity_up_to_ten_thousand_accepted(db, part):
    r = service.create_request(
        db, None, RequestCreate(part_id=part.id,
                                quantity=service.MAX_REQUEST_QUANTITY))
    assert r.quantity == 10_000


@pytest.mark.parametrize("qty", [0, -1, 10_001])
def test_quantity_out_of_range_rejected(db, part, qty):
    with pytest.raises(RequestError, match="Quantity"):
        service.create_request(db, None,
                               RequestCreate(part_id=part.id, quantity=qty))


# --- part count -> whole plate runs (#42) ---
@pytest.mark.parametrize("qty,per,rounding,runs", [
    (10, 4, "up", 3),          # 12 made, two spare
    (10, 4, "down", 2),        # 8 made, two short
    (12, 4, "up", 3),          # divides evenly, both ways agree
    (12, 4, "down", 3),
    (10, 25, "down", 1),       # under one plate still queues one
    (7, 1, "up", 7),           # 1-up: runs are parts
])
def test_plate_runs(qty, per, rounding, runs):
    assert service.plate_runs(qty, per, rounding) == runs


def test_approve_converts_parts_to_plate_runs(db, part, pf):
    pf.quantity_per_print = 4
    db.commit()
    r = service.create_request(db, None, RequestCreate(part_id=part.id, quantity=10))
    service.approve(db, r, 1, ApproveRequest(file_id=pf.id))
    assert len(jobs_service.backlog(db)) == 3        # rounds up by default
    assert "12 of the 10 requested" in r.decision_note


def test_approve_can_round_down(db, part, pf):
    pf.quantity_per_print = 4
    db.commit()
    r = service.create_request(db, None, RequestCreate(part_id=part.id, quantity=10))
    service.approve(db, r, 1, ApproveRequest(file_id=pf.id, rounding="down"))
    assert len(jobs_service.backlog(db)) == 2
    assert "8 of the 10 requested" in r.decision_note


def test_approve_caps_plate_runs_and_says_so(db, part, pf):
    """A 10,000-part ask is legal; queueing 10,000 rows at once is not."""
    r = service.create_request(db, None, RequestCreate(part_id=part.id,
                                                       quantity=10_000))
    service.approve(db, r, 1, ApproveRequest(file_id=pf.id))
    assert len(jobs_service.backlog(db)) == jobs_service.MAX_COPIES
    assert "500 of the 10000 requested" in r.decision_note


def test_approve_explicit_copies_ignores_rounding(db, part, pf):
    pf.quantity_per_print = 4
    db.commit()
    r = service.create_request(db, None, RequestCreate(part_id=part.id, quantity=10))
    service.approve(db, r, 1, ApproveRequest(file_id=pf.id, copies=5,
                                             rounding="down"))
    assert len(jobs_service.backlog(db)) == 5


def test_approve_creates_backlog_jobs(db, part, pf):
    r = service.create_request(db, None, RequestCreate(part_id=part.id, quantity=2))
    service.approve(db, r, decider_id=1, data=ApproveRequest(file_id=pf.id))
    assert r.status == APPROVED
    backlog = jobs_service.backlog(db)
    assert len(backlog) == 2                 # 1-up file: 2 parts = 2 plate runs
    assert all(j.printer_id is None for j in backlog)


def test_approve_with_copies_override_and_printer(db, part, pf):
    printer = printers.models.Printer(name="P1", ip_address="1.2.3.4",
                                      access_code="x")
    db.add(printer)
    db.commit()
    r = service.create_request(db, None, RequestCreate(part_id=part.id, quantity=5))
    service.approve(db, r, 1, ApproveRequest(file_id=pf.id, printer_id=printer.id,
                                             copies=1))
    assert jobs_service.backlog(db) == []                       # went to a printer
    assert len(jobs_service.queue_for_printer(db, printer.id)) == 1


def test_cannot_approve_twice(db, part, pf):
    r = service.create_request(db, None, RequestCreate(part_id=part.id))
    service.approve(db, r, 1, ApproveRequest(file_id=pf.id))
    with pytest.raises(RequestError):
        service.approve(db, r, 1, ApproveRequest(file_id=pf.id))


def test_a_failed_queue_leaves_the_request_pending(db, part, pf):
    """The approval is claimed before the jobs are made, so it has to be given
    back when they can't be: an `approved` request with nothing in the queue is
    worse than a refused one."""
    r = service.create_request(db, None, RequestCreate(part_id=part.id))
    with pytest.raises(RequestError, match="Printer not found"):
        service.approve(db, r, 1, ApproveRequest(file_id=pf.id, printer_id=999))
    assert r.status == PENDING
    assert r.decided_at is None
    assert jobs_service.backlog(db) == []


# --- two decisions at once (#49) -------------------------------------------- #
# Reported as "the queue has duplicate items". A double-clicked Approve sends
# two POSTs, FastAPI runs sync routes in a threadpool, and each gets its own
# session — so both read `pending` before either wrote, both queued a full set
# of plate runs, and the second approval was indistinguishable from the first.
# `if req.status != PENDING` cannot see that; the compare-and-set UPDATE can.

def test_a_second_overlapping_approval_queues_nothing(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'race.db'}",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        p = Part(name="Tray clip")
        s.add(p)
        s.commit()
        f = PrintFile(original_filename="clip.gcode.3mf", stored_name="u1",
                      sha256="a" * 64, size_bytes=1, verified=True,
                      part_id=p.id, selected_plate=1, quantity_per_print=1)
        s.add(f)
        s.commit()
        r = service.create_request(s, None,
                                   RequestCreate(part_id=p.id, quantity=2))
        request_id, file_id = r.id, f.id

    # Both sessions load the request while it is still pending — the state the
    # two in-flight POSTs are in when neither has committed yet.
    with Session() as first, Session() as second:
        r1 = first.get(queue_requests.models.PartRequest, request_id)
        r2 = second.get(queue_requests.models.PartRequest, request_id)
        service.approve(first, r1, 1, ApproveRequest(file_id=file_id, copies=2))
        with pytest.raises(RequestError, match="already"):
            service.approve(second, r2, 1,
                            ApproveRequest(file_id=file_id, copies=2))

    with Session() as s:
        assert len(jobs_service.backlog(s)) == 2      # not 4


def test_approve_and_reject_cannot_both_land(tmp_path):
    """The other order of the same race: whoever moves it first wins, and the
    loser changes nothing — a rejected request must not also be in the queue."""
    engine = create_engine(f"sqlite:///{tmp_path / 'race2.db'}",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        p = Part(name="Tray clip")
        s.add(p)
        s.commit()
        f = PrintFile(original_filename="clip.gcode.3mf", stored_name="u1",
                      sha256="a" * 64, size_bytes=1, verified=True,
                      part_id=p.id, quantity_per_print=1)
        s.add(f)
        s.commit()
        r = service.create_request(s, None, RequestCreate(part_id=p.id))
        request_id, file_id = r.id, f.id

    with Session() as first, Session() as second:
        r1 = first.get(queue_requests.models.PartRequest, request_id)
        r2 = second.get(queue_requests.models.PartRequest, request_id)
        service.reject(first, r1, 1, "not now")
        with pytest.raises(RequestError, match="already"):
            service.approve(second, r2, 1, ApproveRequest(file_id=file_id))

    with Session() as s:
        assert s.get(queue_requests.models.PartRequest, request_id).status == REJECTED
        assert jobs_service.backlog(s) == []


def test_approve_unverified_file_rejected(db, part):
    bad = PrintFile(original_filename="bad.3mf", stored_name="u9",
                    sha256="c" * 64, size_bytes=1, verified=False)
    db.add(bad)
    db.commit()
    r = service.create_request(db, None, RequestCreate(part_id=part.id))
    with pytest.raises(RequestError, match="verification"):
        service.approve(db, r, 1, ApproveRequest(file_id=bad.id))


# --- which file actually got queued ---------------------------------------- #
# The approve dialog used to leave the browser's default selection — the first
# option — standing, and for an attachment request (no part) the sort put files
# with *no* part on top, above the one the operator had just sliced and uploaded.
# Approving without touching the dropdown queued something unrelated. The dialog
# now pre-selects nothing; these pin the two server-side halves of that.

def test_the_decision_note_names_the_file_that_was_queued(db, part, pf):
    """Otherwise a print queued against the wrong file reads exactly like a
    right one: the requester can't see the library, and "Queued 3×" is not
    checkable by anybody afterwards."""
    r = service.create_request(db, None, RequestCreate(part_id=part.id, quantity=3))
    service.approve(db, r, 1, ApproveRequest(file_id=pf.id))
    assert "clip.gcode.3mf" in r.decision_note


def test_a_request_may_be_filled_by_a_file_for_any_part(db, part, pf):
    """Deliberately unconstrained, and the reason the fix is in the dialog rather
    than here: an attachment request has no part at all, and the file sliced for
    it gets a part auto-named after the upload, which matches nothing."""
    other = Part(name="Something else")
    db.add(other)
    db.commit()
    r = service.create_request(db, None, RequestCreate(part_id=other.id))
    service.approve(db, r, 1, ApproveRequest(file_id=pf.id))
    assert r.status == APPROVED
    assert jobs_service.backlog(db)[0].file_id == pf.id


def test_reject_sets_status_and_note(db, part):
    r = service.create_request(db, None, RequestCreate(part_id=part.id))
    service.reject(db, r, decider_id=1, note="not now")
    assert r.status == REJECTED
    assert r.decision_note == "not now"
    assert jobs_service.backlog(db) == []
