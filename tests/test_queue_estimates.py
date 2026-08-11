"""What a queued print will cost (#44).

The queue used to show a name and nothing else, so ordering it meant opening the
Files page to look up how long each job takes and what it prints in. Both figures
now ride on the job row — and they are read off *the job's own plate*, not the
file's totals: a two-plate project's `total_time_s` is the sum of both plates and
would over-state either one of them.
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
from jobs.models import QUEUED, Job
from jobs.router import _enrich
from jobs.service import plate_estimate
from printers.manager import manager

TWO_PLATES = [
    {"index": 1, "prediction_s": 3600, "weight_g": 20.0, "object_count": 4,
     "filaments": [{"fid": "1", "type": "PLA", "color": "#000000", "used_g": 20.0}]},
    {"index": 2, "prediction_s": 7200, "weight_g": 55.5, "object_count": 2,
     "filaments": [{"fid": "1", "type": "ASA", "color": "#FFFFFF", "used_g": 50.0},
                   {"fid": "2", "type": "PETG", "color": "#00FF00", "used_g": 5.5}]},
]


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
    f = PrintFile(original_filename="clip.gcode.3mf", stored_name="u1",
                  sha256="a" * 64, size_bytes=1, verified=True,
                  plate_count=2, total_objects=6,
                  # File totals are both plates added together — deliberately
                  # different from either plate, so a test can tell them apart.
                  total_weight_g=75.5, total_time_s=10800,
                  plates_json=json.dumps(TWO_PLATES), selected_plate=1)
    db.add(f)
    db.commit()
    db.refresh(f)
    return f


def _job(db, **kw) -> Job:
    kw.setdefault("status", QUEUED)
    kw.setdefault("plate", 1)
    job = Job(quantity=1, remote_name="clip.gcode.3mf", **kw)
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def test_estimate_is_the_jobs_own_plate_not_the_file_total(pf):
    assert plate_estimate(pf, 1).time_s == 3600
    assert plate_estimate(pf, 2).time_s == 7200
    assert plate_estimate(pf, 1).weight_g == 20.0
    assert plate_estimate(pf, 2).weight_g == 55.5


def test_estimate_lists_every_filament_that_plate_needs(pf):
    """A queue row has to say what to load, and a plate may need two spools."""
    assert plate_estimate(pf, 1).materials == ["PLA"]
    assert plate_estimate(pf, 2).materials == ["ASA", "PETG"]


def test_unknown_plate_on_a_multi_plate_file_is_unknown_not_the_totals(pf):
    """A plate number with no slice info is not a zero-second print — but on a
    multi-plate file it is not the whole project either.

    This used to fall back to `total_*`, i.e. every plate added together. That
    is how a job that ran one plate of a two-plate export came to be credited
    with the filament and the hours of both (see effective_filament_g). Unknown
    is the honest answer; the UI renders it as "—", never as zero.
    """
    est = plate_estimate(pf, 9)
    assert est.time_s is None and est.weight_g is None


def test_single_plate_file_still_falls_back_to_its_totals(db):
    """Where the fallback is genuinely right, it stays.

    A one-plate export whose plate entry carries no figures of its own — an
    older parse, or a hand-built row — has totals that ARE that plate's, so
    using them adds nothing that a single print doesn't produce.
    """
    one = PrintFile(original_filename="solo.gcode.3mf", stored_name="u3",
                    sha256="c" * 64, size_bytes=1, verified=True,
                    plate_count=1, total_weight_g=12.5, total_time_s=1800,
                    plates_json=json.dumps([{"index": 1, "filaments": []}]),
                    selected_plate=1)
    db.add(one)
    db.commit()
    est = plate_estimate(one, 1)
    assert est.time_s == 1800 and est.weight_g == 12.5


def test_unverified_file_has_no_estimate(db):
    """Nothing was parsed out of it, so there is nothing to promise."""
    bad = PrintFile(original_filename="broken.gcode.3mf", stored_name="u2",
                    sha256="b" * 64, size_bytes=1, verified=False)
    db.add(bad)
    db.commit()
    est = plate_estimate(bad, 1)
    assert est == (None, None, [])


def test_deleted_file_has_no_estimate():
    """file_id is NULL once the source file is deleted (#17)."""
    assert plate_estimate(None, 1) == (None, None, [])


def test_enriched_job_carries_the_plate_figures(db, pf):
    job = _job(db, printer_id=None, file_id=pf.id, plate=2)
    out = _enrich(db, job, manager.status(job.printer_id))
    assert out.estimated_time_s == 7200
    assert out.estimated_filament_g == 55.5
    assert out.materials == ["ASA", "PETG"]
    # The single display label follows the same plate, so the log book and the
    # queue can't disagree about what a job prints in.
    assert out.material_label == "ASA"


# --- what a FINISHED print is credited with -------------------------------- #
# The estimate above was already per-plate; the credited figure was not. A job
# that ran one plate of a two-plate export was booked with the filament and the
# hours of both, so the same row showed "about 20 g" next to a usage of 75.5 g,
# and every total on Stats, Reports and the CSV was inflated.

def test_a_finished_print_is_credited_its_own_plate_not_the_whole_file(db, pf):
    from jobs.models import effective_filament_g

    p1 = _job(db, file_id=pf.id, plate=1, status="success")
    p2 = _job(db, file_id=pf.id, plate=2, status="success")
    assert effective_filament_g(p1, pf) == 20.0     # not 75.5
    assert effective_filament_g(p2, pf) == 55.5


def test_the_estimate_and_the_credited_figure_are_the_same_number(db, pf):
    """The invariant the split broke: what the queue promised a run would cost
    and what the log book books it at must agree."""
    from jobs.models import effective_filament_g

    for plate in (1, 2):
        job = _job(db, file_id=pf.id, plate=plate, status="success")
        assert effective_filament_g(job, pf) == plate_estimate(pf, plate).weight_g


def test_an_explicit_per_job_weight_still_wins(db, pf):
    """Hand-entered grams are the whole reason the override exists (#22)."""
    from jobs.models import effective_filament_g

    job = _job(db, file_id=pf.id, plate=1, status="success", filament_g=9.0)
    assert effective_filament_g(job, pf) == 9.0


def test_stats_credits_hours_per_plate_when_a_row_has_no_wall_clock(db, pf):
    from stats.service import _job_seconds

    job = _job(db, file_id=pf.id, plate=1, status="success")
    assert _job_seconds(job, pf) == 3600            # not 10800
