"""Two writers, one job row (#55 / #56).

Every print in this app is driven by two threads that never speak to each other:
a request thread (Start, Cancel) and the JobMonitor's sweep. Both used to
read-then-write `jobs.status`, which is only safe when nothing else is writing —
and something else always is.

The races are reproduced here rather than described. Two Sessions over one
SQLite file stand in for the two threads: a Session that loaded a row before the
other one changed it holds exactly the stale view a real thread holds between
its guard and its write, so calling the service function on it takes the losing
path deterministically, with no sleeps and no threads.

What has to hold:

  * only one starter gets a job, and the loser must not have uploaded anything;
  * only one job at a time can be active on a printer, even when the busy check
    that precedes the claim was stale;
  * whichever of cancel / complete lands first is the outcome, and the second
    one changes nothing.
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from files.models import PrintFile
from jobs import service
from jobs.models import CANCELLED, FAILED, PRINTING, QUEUED, SUCCESS, Job
from jobs.service import JobError
from printers.models import Printer


@pytest.fixture
def Session():
    """One connection shared by every Session, so two of them see one database.

    StaticPool rather than a temp file: an in-memory SQLite database belongs to
    its connection, and the whole point here is two Sessions over the same rows.
    """
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, future=True)
    Base.metadata.drop_all(engine)


@pytest.fixture
def db(Session):
    with Session() as s:
        yield s


@pytest.fixture
def printer(db):
    p = Printer(name="P1", model="H2D", ip_address="10.0.0.9", access_code="x")
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


@pytest.fixture
def pf(db):
    f = PrintFile(original_filename="clip.gcode.3mf", stored_name="u1",
                  sha256="a" * 64, size_bytes=1, verified=True,
                  selected_plate=1, quantity_per_print=2)
    db.add(f)
    db.commit()
    db.refresh(f)
    return f


@pytest.fixture
def transfers(monkeypatch):
    """A printer that answers everything, with the FTP transfer recorded.

    The list is the evidence for "the loser touched nothing": an upload is the
    first thing start_job does that the outside world can see.
    """
    sent: list[str] = []
    monkeypatch.setattr(service, "ftp_upload",
                        lambda *a, **k: sent.append(a[3] if len(a) > 3 else ""))
    monkeypatch.setattr(service.manager, "get_client",
                        lambda pid: SimpleNamespace(
                            connected=True, forget_print_progress=lambda: None,
                            clean_print_error=lambda: None,
                            stop_print=lambda: True,
                            start_print=lambda *a, **k: True))
    monkeypatch.setattr(service.manager, "status", lambda pid: None)
    return sent


def _queued(db, printer, pf, **kw) -> Job:
    job = Job(printer_id=printer.id, file_id=pf.id, plate=1, quantity=2,
              use_ams=False, remote_name="clip.gcode.3mf", status=QUEUED,
              position=kw.pop("position", 1), **kw)
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


@pytest.fixture
def busy_check_is_stale(monkeypatch):
    """`active_job_for_printer` answering "free", the way it answered both
    starters in the race.

    This is the premise of #55, not the thing under test: two starts issued at
    once both run that read before either writes, so both are told the truth and
    both are told the printer is free. Pinning it here is what lets the tests
    below reach the guards that are supposed to hold once it has been passed.
    """
    monkeypatch.setattr(service, "active_job_for_printer", lambda *a, **k: None)


# --- one job, started twice (#55) ------------------------------------------- #

def test_the_second_start_of_one_job_is_refused(Session, db, printer, pf,
                                                transfers, busy_check_is_stale):
    """The double-clicked Start button, exactly as it happens.

    `other` loads the job while it is still queued — the read every starter does
    at the top of start_job — and only then does the first start run. Its guard
    therefore passes on a stale 'queued' just as the real second request does,
    and the claim is the only thing left to stop it.
    """
    job = _queued(db, printer, pf)

    with Session() as other:
        stale = other.get(Job, job.id)
        assert stale.status == QUEUED           # the read that goes stale

        service.start_job(db, job)              # the first click wins
        assert job.status == PRINTING

        with pytest.raises(JobError, match="not queued"):
            service.start_job(other, stale)

    assert len(transfers) == 1, "the losing start uploaded the file anyway"


def test_the_losing_start_reports_what_the_job_actually_is(Session, db, printer,
                                                           pf, transfers,
                                                           busy_check_is_stale):
    job = _queued(db, printer, pf)
    with Session() as other:
        stale = other.get(Job, job.id)
        service.start_job(db, job)
        with pytest.raises(JobError, match="'printing'"):
            service.start_job(other, stale)


def test_a_start_that_loses_the_claim_leaves_the_row_alone(Session, db, printer,
                                                            pf, transfers,
                                                            busy_check_is_stale):
    """The loser must not requeue, restart or otherwise disturb the winner."""
    job = _queued(db, printer, pf)
    with Session() as other:
        stale = other.get(Job, job.id)
        service.start_job(db, job)
        started_at = job.started_at
        with pytest.raises(JobError):
            service.start_job(other, stale)

    db.refresh(job)
    assert job.status == PRINTING
    assert job.started_at == started_at


def test_the_busy_check_still_refuses_a_start_it_can_see(db, printer, pf,
                                                         transfers):
    """Unpinned, the cheap read is still the first line of defence — it is what
    answers the ordinary "that printer is already going" without a write."""
    first = _queued(db, printer, pf, position=1)
    service.start_job(db, first)
    second = _queued(db, printer, pf, position=2)
    with pytest.raises(JobError, match="busy"):
        service.start_job(db, second)
    assert len(transfers) == 1


# --- two jobs, one printer (#55) -------------------------------------------- #

def test_two_jobs_cannot_both_go_active_on_one_printer(db, printer, pf,
                                                       transfers,
                                                       busy_check_is_stale):
    """The half a per-row compare-and-set cannot fix.

    Two *different* jobs, so each claims its own row successfully and the row
    guard has nothing to say; the only thing that can refuse the second is a
    constraint over the printer.
    """
    first = _queued(db, printer, pf, position=1)
    second = _queued(db, printer, pf, position=2)

    service.start_job(db, first)
    assert first.status == PRINTING

    with pytest.raises(JobError, match="busy"):
        service.start_job(db, second)

    db.refresh(second)
    assert second.status == QUEUED, "a refused start must leave the job queued"
    assert len(transfers) == 1


def test_the_index_still_lets_a_printer_start_its_next_job(db, printer, pf,
                                                           transfers):
    """The constraint is over *active* rows only — history must not block work."""
    first = _queued(db, printer, pf, position=1)
    service.start_job(db, first)
    service.mark_success(db, first)

    second = _queued(db, printer, pf, position=2)
    service.start_job(db, second)
    assert second.status == PRINTING


def test_a_terminal_row_never_blocks_the_backlog(db, printer, pf, transfers):
    """Several finished prints on one printer coexist — they are outside the
    partial index, which is the whole reason it is partial."""
    for _ in range(3):
        job = _queued(db, printer, pf)
        service.start_job(db, job)
        service.mark_failed(db, job, "stopped")
    assert db.query(Job).filter(Job.status == FAILED).count() == 3


# --- cancel vs. completion (#56) -------------------------------------------- #

def _printing(db, printer, pf) -> Job:
    job = Job(printer_id=printer.id, file_id=pf.id, plate=1, quantity=2,
              use_ams=False, remote_name="clip.gcode.3mf", status=PRINTING,
              seen_running=True, started_at=datetime.now())
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


@pytest.fixture
def quiet_monitor(monkeypatch):
    """cancel_job talks to the printer and to the monitor singleton; neither is
    what these tests are about."""
    import jobs.monitor as monitor_mod

    monkeypatch.setattr(service, "manager",
                        SimpleNamespace(status=lambda pid: None,
                                        get_client=lambda pid: SimpleNamespace(
                                            stop_print=lambda: True)))
    monkeypatch.setattr(monitor_mod.monitor, "note_concluded",
                        lambda *a, **k: None)


def test_a_completion_that_arrives_after_a_cancel_is_dropped(Session, db, printer,
                                                             pf, quiet_monitor):
    """The sweep decided from telemetry it read up to three seconds ago; the
    operator cancelled in between. Recording SUCCESS here counts production for
    a print somebody stopped."""
    job = _printing(db, printer, pf)

    with Session() as sweep:
        watched = sweep.get(Job, job.id)        # the sweep's stale view

        service.cancel_job(db, job)
        assert job.status == CANCELLED

        assert service.mark_success(sweep, watched) is False

    db.refresh(job)
    assert job.status == CANCELLED


def test_a_cancel_that_arrives_after_a_completion_is_refused(Session, db, printer,
                                                             pf, quiet_monitor):
    """The other way round, and the more expensive one: the objects are on the
    plate, so overwriting SUCCESS with CANCELLED loses their part credit."""
    job = _printing(db, printer, pf)

    with Session() as sweep:
        watched = sweep.get(Job, job.id)
        service.mark_success(sweep, watched)

    with pytest.raises(JobError, match="already finished as 'success'"):
        service.cancel_job(db, db.get(Job, job.id))

    db.refresh(job)
    assert job.status == SUCCESS
    assert job.quantity == 2, "the parts this print produced were dropped"


def test_a_failure_that_arrives_after_a_cancel_is_dropped(Session, db, printer,
                                                          pf, quiet_monitor):
    job = _printing(db, printer, pf)
    with Session() as sweep:
        watched = sweep.get(Job, job.id)
        service.cancel_job(db, job)
        assert service.mark_failed(sweep, watched, "stopped") is False
    db.refresh(job)
    assert job.status == CANCELLED
    assert job.error_code is None


def test_the_winning_write_still_reports_success(db, printer, pf):
    """The uncontended path — by far the common one — is unchanged."""
    job = _printing(db, printer, pf)
    assert service.mark_success(db, job) is True
    assert job.status == SUCCESS and job.ended_at is not None


def test_a_cancel_is_not_double_counted(db, printer, pf, quiet_monitor):
    job = _printing(db, printer, pf)
    service.cancel_job(db, job)
    with pytest.raises(JobError, match="already finished"):
        service.cancel_job(db, job)


# --- cancel during the upload (#56, on the start path) ---------------------- #

def test_a_cancel_during_the_transfer_is_not_overwritten(db, printer, pf,
                                                         monkeypatch,
                                                         quiet_monitor):
    """The FTP upload is a blocking transfer of a whole 3mf — plenty of time to
    hit Cancel. Writing PRINTING over that would leave a row nobody can stop,
    tracking a print the operator believes they stopped."""
    job = _queued(db, printer, pf)

    def cancel_mid_upload(*a, **k):
        service.cancel_job(db, job)

    monkeypatch.setattr(service, "ftp_upload", cancel_mid_upload)
    stopped: list[bool] = []
    monkeypatch.setattr(service.manager, "get_client",
                        lambda pid: SimpleNamespace(
                            connected=True, forget_print_progress=lambda: None,
                            clean_print_error=lambda: None,
                            start_print=lambda *a, **k: True,
                            stop_print=lambda: stopped.append(True) or True))

    with pytest.raises(JobError, match="cancelled while it was being sent"):
        service.start_job(db, job)

    db.refresh(job)
    assert job.status == CANCELLED
    assert stopped, "the printer was left running a job the row says is cancelled"


def test_a_failed_transfer_does_not_resurrect_a_cancelled_job(db, printer, pf,
                                                              monkeypatch,
                                                              quiet_monitor):
    """_requeue is the other write on this path, and it used to be just as
    unconditional: a cancel during the upload came back as a queued job."""
    job = _queued(db, printer, pf)

    def cancel_then_fail(*a, **k):
        service.cancel_job(db, job)
        raise OSError("connection reset")

    monkeypatch.setattr(service, "ftp_upload", cancel_then_fail)
    monkeypatch.setattr(service.manager, "get_client",
                        lambda pid: SimpleNamespace(
                            connected=True, forget_print_progress=lambda: None,
                            clean_print_error=lambda: None,
                            stop_print=lambda: True,
                            start_print=lambda *a, **k: True))

    with pytest.raises(JobError, match="File transfer failed"):
        service.start_job(db, job)

    db.refresh(job)
    assert job.status == CANCELLED


def test_a_failed_transfer_still_requeues_a_live_job(db, printer, pf,
                                                     monkeypatch, transfers):
    """The ordinary #F20 path still works: a transfer that fails is a retry."""
    job = _queued(db, printer, pf)
    monkeypatch.setattr(service, "ftp_upload",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("nope")))

    with pytest.raises(JobError, match="File transfer failed"):
        service.start_job(db, job)

    db.refresh(job)
    assert job.status == QUEUED
    assert job.position == 0            # at the front, it did not lose its turn


# --- adoption of an external print cannot duplicate an active row (#55) ----- #

def test_an_external_print_is_not_adopted_onto_a_busy_printer(db, printer, pf,
                                                              transfers):
    """_adopt_external checks for an active job first, but that check is a read
    from the sweep's session while start_job claims from a request thread. The
    index is what actually decides it, and losing must not raise out of a
    background sweep."""
    job = _queued(db, printer, pf)
    service.start_job(db, job)

    status = SimpleNamespace(subtask_name="clip.gcode.3mf", progress_pct=10,
                             remaining_min=30)
    assert service.record_external_start(db, printer.id, status) is None
    assert db.query(Job).count() == 1


# --- the constraint has to be installable on the live database (#55) -------- #
# Migrations run in-process at boot, so one that fails on the rows already there
# means the app does not start. This DB has the duplicates the bug produced.

def _at_revision(tmp_path, monkeypatch, revision):
    from alembic import command
    from alembic.config import Config

    from core.config import settings

    monkeypatch.setattr(settings, "storage_dir", tmp_path)
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", settings.db_url)
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, revision)
    return settings.db_path


def test_the_migration_clears_the_duplicates_it_finds(tmp_path, monkeypatch):
    import sqlite3

    from core.database import run_migrations

    db_path = _at_revision(tmp_path, monkeypatch, "c3f8a1d5b062")
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO printers (id, name, model, ip_address, "
                 "access_code, enabled) VALUES (1, 'P1', 'H2D', '10.0.0.9', "
                 "'x', 1)")
    conn.executemany(
        "INSERT INTO jobs (id, printer_id, plate, quantity, use_ams, "
        "remote_name, status, position, seen_running, created_at, started_at) "
        "VALUES (?, 1, 1, 4, 1, 'a.3mf', ?, 0, 1, '2026-08-06 14:53:00', ?)",
        [(1, "printing", "2026-08-06 14:53:00"),   # the stranded one
         (2, "starting", None),                    # the newest — survives
         (3, "success", "2026-08-05 10:00:00")])   # history — untouched
    conn.commit()
    conn.close()

    run_migrations()          # must reach head, not blow up on the duplicates

    conn = sqlite3.connect(db_path)
    rows = dict(conn.execute("SELECT id, status FROM jobs").fetchall())
    assert rows == {1: "failed", 2: "starting", 3: "success"}
    stranded = conn.execute("SELECT error_code, quantity, ended_at FROM jobs "
                            "WHERE id = 1").fetchone()
    assert stranded[0] == "superseded"
    assert stranded[1] == 0, "a race nobody observed must not credit parts"
    assert stranded[2] == "2026-08-06 14:53:00", (
        "a stranded row should close at its own start, not record days of "
        "print time it never spent")

    # And the constraint is now live on that database.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE jobs SET status = 'printing' WHERE id = 3")
        conn.commit()
    conn.close()


def test_the_migration_leaves_a_healthy_database_alone(tmp_path, monkeypatch):
    """One active job per printer is the normal state, and nothing about it
    should be rewritten on the way past."""
    import sqlite3

    from core.database import run_migrations

    db_path = _at_revision(tmp_path, monkeypatch, "c3f8a1d5b062")
    conn = sqlite3.connect(db_path)
    conn.executemany(
        "INSERT INTO printers (id, name, model, ip_address, access_code, "
        "enabled) VALUES (?, ?, 'H2D', ?, 'x', 1)",
        [(1, "P1", "10.0.0.9"), (2, "P2", "10.0.0.10")])
    conn.executemany(
        "INSERT INTO jobs (id, printer_id, plate, quantity, use_ams, "
        "remote_name, status, position, seen_running) "
        "VALUES (?, ?, 1, 4, 1, 'a.3mf', ?, 0, 1)",
        [(1, 1, "printing"), (2, 2, "printing"), (3, None, "queued")])
    conn.commit()
    conn.close()

    run_migrations()

    conn = sqlite3.connect(db_path)
    assert dict(conn.execute("SELECT id, status FROM jobs").fetchall()) == {
        1: "printing", 2: "printing", 3: "queued"}
    conn.close()
