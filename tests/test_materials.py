"""Part material.

Material is *derived*, never stored: it's read back out of the slice data already
in each `.gcode.3mf`, so it can't drift from the file that gets printed. These
tests pin the derivation rules (selected plate wins, unextruded filaments don't
count, newest revision leads) and that the three places a part is listed —
/api/parts, the stats table and a production report — all carry it.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from files import service as file_service
from files.models import Part, PrintFile
from files.schemas import PartRead
from files.threemf import materials_of
from jobs.models import SUCCESS, Job
from printers.models import Printer
from reports import service as report_service
from stats import service as stats_service


def _plate(index: int, *filaments: tuple[str | None, float | None]) -> dict:
    return {
        "index": index,
        "object_count": 1,
        "filaments": [{"fid": str(i + 1), "type": t, "color": "#FFFFFF",
                       "used_g": g, "used_m": None}
                      for i, (t, g) in enumerate(filaments)],
    }


def _file(name: str, plates: list[dict], selected: int = 1, **kw) -> PrintFile:
    return PrintFile(original_filename=name, stored_name=name, sha256=name * 8,
                     size_bytes=1, verified=True, selected_plate=selected,
                     plates_json=json.dumps(plates), **kw)


# --------------------------------------------------------------------------- #
# Derivation
# --------------------------------------------------------------------------- #

def test_selected_plate_decides_the_material():
    plates = [_plate(1, ("PLA", 12.0)), _plate(2, ("ASA", 30.0))]
    assert materials_of(plates, 1) == ["PLA"]
    assert materials_of(plates, 2) == ["ASA"]


def test_unknown_plate_index_falls_back_to_every_plate():
    # Better to report both materials than to claim the part has none.
    plates = [_plate(1, ("PLA", 12.0)), _plate(2, ("ASA", 30.0))]
    assert materials_of(plates, 7) == ["PLA", "ASA"]


def test_multi_filament_plate_lists_each_type_once():
    plates = [_plate(1, ("PETG", 5.0), ("PETG", 3.0), ("PLA", 1.0))]
    assert materials_of(plates, 1) == ["PETG", "PLA"]


def test_mapped_but_unextruded_filament_is_not_a_material():
    plates = [_plate(1, ("ASA", 22.0), ("PLA", 0.0))]
    assert materials_of(plates, 1) == ["ASA"]


def test_types_are_normalized_and_blanks_dropped():
    plates = [_plate(1, (" pla-cf ", 4.0), (None, 2.0), ("", 1.0))]
    assert materials_of(plates, 1) == ["PLA-CF"]


def test_no_plates_means_no_material():
    assert materials_of([], 1) == []


def test_unverified_file_reports_no_material():
    pf = PrintFile(original_filename="bad.3mf", stored_name="bad", sha256="b" * 64,
                   size_bytes=1, verified=False, verify_error="not a 3mf")
    assert pf.materials == []


def test_corrupt_plates_json_does_not_raise():
    pf = PrintFile(original_filename="x.3mf", stored_name="x", sha256="c" * 64,
                   size_bytes=1, verified=True, plates_json="{not json")
    assert pf.materials == []


# --------------------------------------------------------------------------- #
# Part-level rollup
# --------------------------------------------------------------------------- #

@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        yield s
    Base.metadata.drop_all(engine)


def test_part_material_comes_from_its_file(db):
    part = Part(name="Bracket", number="B-1")
    part.files.append(_file("bracket", [_plate(1, ("ASA", 40.0))]))
    db.add(part)
    db.commit()
    assert db.get(Part, part.id).materials == ["ASA"]


def test_part_with_no_file_has_no_material(db):
    part = Part(name="Spacer")
    db.add(part)
    db.commit()
    assert part.materials == []


def test_newest_revision_leads_when_revisions_differ(db):
    """A re-slice in a different filament should read first, not be buried
    behind the material of a superseded revision."""
    part = Part(name="Clip")
    part.files.append(_file("clip-v1", [_plate(1, ("PLA", 8.0))]))
    db.add(part)
    db.commit()
    part.files.append(_file("clip-v2", [_plate(1, ("PETG", 9.0))]))
    db.commit()
    assert db.get(Part, part.id).materials == ["PETG", "PLA"]


def test_list_parts_exposes_material_through_the_api_schema(db):
    part = Part(name="Bracket")
    part.files.append(_file("bracket", [_plate(1, ("ASA", 40.0))]))
    db.add(part)
    db.commit()
    out = [PartRead.model_validate(p) for p in file_service.list_parts(db)]
    assert [p.materials for p in out] == [["ASA"]]


# --------------------------------------------------------------------------- #
# Reporting surfaces
# --------------------------------------------------------------------------- #

@pytest.fixture
def produced(db):
    """One part, one file, one successful print — the minimum a report needs."""
    printer = Printer(name="P1", model="H2D", ip_address="10.0.0.9", access_code="x")
    part = Part(name="Bracket", number="B-1")
    pf = _file("bracket", [_plate(1, ("ASA", 40.0))], total_weight_g=40.0,
               total_time_s=3600)
    part.files.append(pf)
    db.add_all([printer, part])
    db.commit()
    ended = datetime(2026, 7, 15, 12, 0)
    db.add(Job(printer_id=printer.id, file_id=pf.id, part_id=part.id, plate=1,
               quantity=2, remote_name="bracket", status=SUCCESS,
               started_at=ended - timedelta(hours=1), ended_at=ended))
    db.commit()
    return part, ended.date()


def test_stats_parts_table_carries_material(db, produced):
    rows = stats_service.part_stats(db)
    assert [(r["name"], r["materials"]) for r in rows] == [("Bracket", ["ASA"])]


def test_report_series_and_csv_carry_material(db, produced):
    _, day = produced
    report = report_service.production_report(db, day, day)
    assert [s["materials"] for s in report["series"]] == [["ASA"]]

    csv_text = report_service.report_csv(report)
    header, *body = csv_text.splitlines()
    assert "material" in header.split(",")
    assert "ASA" in body[0].split(",")


def test_unmatched_series_has_no_material(db, produced):
    _, day = produced
    report = report_service.production_report(db, day, day, include_unmatched=True)
    unmatched = next(s for s in report["series"] if s["part_id"] is None)
    assert unmatched["materials"] == []
