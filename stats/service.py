"""Statistics — all derived from the jobs table (the audit log), joined to files
and parts. No separate counters: totals are always a live aggregation, so they
stay correct if jobs are edited/deleted.

Counting rule (per the product decision): each SUCCESSFUL job credits its
`quantity` (objects on the plate) to its part; filament/time are counted once
per successful print (one plate run = one job).

Externally-started prints (#22) are ordinary job rows with `source='external'`,
so they fall into these aggregates automatically. One asymmetry is deliberate:
an external print that matched no library file is stored with `quantity=0` and
`part_id=NULL`, so it contributes machine time (and any hand-entered filament)
without inflating parts-produced with prints of unknown objects. That pairing is
also what the log book edits (#35): filing such a print against a part sets both,
and un-filing it clears both, so the objects never survive as an anonymous number
in the fleet total. Past prints
entered by hand (#31, `source='manual'`) are the same kind of row again — they
always carry a part, a printer and a duration, so they land in every aggregate
here with no special-casing.

Two things are optional-window aware (#31): pass `start`/`end` and every figure
is restricted to prints that *finished* in that range, the same timeline the
production reports bucket on. Omit both and it's all of time, which is what the
page loads by default.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from files.models import Part, PrintFile
from jobs.models import (
    CANCELLED,
    FAILED,
    SOURCE_EXTERNAL,
    SOURCE_MANUAL,
    SUCCESS,
    Job,
    effective_filament_g,
)
from printers.models import Printer

# Label for the matrix row holding prints with no part — an external print that
# matched nothing (#22). It carries machine time but never parts.
UNMATCHED_LABEL = "Unmatched prints"


def _duration_s(job: Job) -> int:
    if job.started_at and job.ended_at:
        return max(0, int((job.ended_at - job.started_at).total_seconds()))
    return 0


def _job_seconds(job: Job, pf: PrintFile | None) -> int:
    """Machine seconds to credit one successful print.

    The wall clock if we have it, otherwise the file's slice estimate — a print
    can lack a start/end pair (an early row, or a hand-logged print entered with
    no duration). Applied per job rather than per printer so the per-printer
    table, the tiles and the printer x part matrix all add up to the same hours.
    """
    actual = _duration_s(job)
    if actual:
        return actual
    return (pf.total_time_s or 0) if pf else 0


def window_bounds(start: date | None,
                  end: date | None) -> tuple[datetime | None, datetime | None]:
    """Half-open [lo, hi) datetimes for an inclusive pair of local dates.

    Either side may be None (open-ended). Both None means "all of time" and no
    filtering happens at all — that's the default the stats page loads with.
    """
    lo = datetime.combine(start, time.min) if start else None
    hi = datetime.combine(end + timedelta(days=1), time.min) if end else None
    return lo, hi


def _scoped(stmt, lo: datetime | None, hi: datetime | None):
    """Restrict a jobs query to prints that finished inside the window.

    A window implies finished work: queued and still-running jobs have no
    `ended_at`, so they drop out rather than being counted against a period they
    may not end in.
    """
    if lo is None and hi is None:
        return stmt
    stmt = stmt.where(Job.ended_at.is_not(None))
    if lo is not None:
        stmt = stmt.where(Job.ended_at >= lo)
    if hi is not None:
        stmt = stmt.where(Job.ended_at < hi)
    return stmt


def printer_stats(db: Session, start: date | None = None,
                  end: date | None = None) -> list[dict]:
    """Per-printer totals — jobs, parts produced, filament and machine hours.

    Every printer is listed even with nothing in the window, so the fleet view
    doesn't change shape as the range moves.
    """
    lo, hi = window_bounds(start, end)
    out = []
    printers = list(db.scalars(select(Printer).order_by(Printer.name)))
    for p in printers:
        jobs = list(db.scalars(
            _scoped(select(Job).where(Job.printer_id == p.id), lo, hi)))
        succ = [j for j in jobs if j.status == SUCCESS]
        failed = sum(1 for j in jobs if j.status == FAILED)
        cancelled = sum(1 for j in jobs if j.status == CANCELLED)
        finished = len(succ) + failed
        # filament/time from the linked files (one plate run per successful job)
        filament_g = 0.0
        print_s = 0
        for j in succ:
            # file_id is NULL once the source file is deleted (#17), when an
            # external print matched no library file (#22), or always for a
            # hand-logged past print (#31) — the job's own part/quantity/time
            # still count, only the file-derived estimate drops out. A
            # hand-entered filament_g still counts either way.
            pf = db.get(PrintFile, j.file_id) if j.file_id else None
            filament_g += effective_filament_g(j, pf)
            print_s += _job_seconds(j, pf)
        out.append({
            "printer_id": p.id,
            "name": p.name,
            "model": p.model,
            "total_jobs": len(jobs),
            "success": len(succ),
            "failed": failed,
            "cancelled": cancelled,
            # Prints started outside PrintMe that we adopted from telemetry.
            "external": sum(1 for j in jobs if j.source == SOURCE_EXTERNAL),
            # Past prints typed into the log book after the fact (#31).
            "manual": sum(1 for j in jobs if j.source == SOURCE_MANUAL),
            "success_rate": round(100 * len(succ) / finished, 1) if finished else None,
            "parts_produced": sum(j.quantity for j in succ),
            "filament_g": round(filament_g, 1),
            "print_hours": round(print_s / 3600, 1),
        })
    return out


def _iso(value) -> str | None:
    """ISO-format a timestamp that came back from an aggregate expression.

    `max(iif(...))` erases the column's DateTime type, so SQLAlchemy applies no
    result processor and SQLite hands back its raw stored form
    ("2026-07-24 14:30:05.000000"). Re-parse it so the API always emits real
    ISO-8601 like every other timestamp field.
    """
    if not value:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value          # unexpected format — pass through untouched
    return value.isoformat()


def part_stats(db: Session, start: date | None = None,
               end: date | None = None) -> list[dict]:
    """Total produced per unique part (the headline metric), plus prints/fails.

    All-time, every part in the library is listed — a part at zero is a real
    answer to "has this ever been printed?". Inside a window it isn't: 200 parts
    of flat zero would bury the ten that actually ran, so a window keeps only
    parts with activity in it.
    """
    lo, hi = window_bounds(start, end)
    rows = db.execute(_scoped(
        select(
            Job.part_id,
            func.sum(func.iif(Job.status == SUCCESS, Job.quantity, 0)),
            func.sum(func.iif(Job.status == SUCCESS, 1, 0)),
            func.sum(func.iif(Job.status == FAILED, 1, 0)),
            func.max(func.iif(Job.status == SUCCESS, Job.ended_at, None)),
        ).where(Job.part_id.is_not(None)), lo, hi).group_by(Job.part_id)
    ).all()

    stat_by_part = {r[0]: r for r in rows}
    materials = _materials_by_part(db)
    windowed = lo is not None or hi is not None
    out = []
    parts = db.scalars(
        select(Part).options(selectinload(Part.files)).order_by(Part.name))
    for part in parts:
        r = stat_by_part.get(part.id)
        produced = int(r[1]) if r and r[1] else 0
        prints = int(r[2]) if r and r[2] else 0
        failed = int(r[3]) if r and r[3] else 0
        if windowed and not (produced or prints or failed):
            continue
        out.append({
            "part_id": part.id,
            "name": part.name,
            "number": part.number,
            # Filament the part is printed in, from its files' slice data, or
            # hand-recorded on its prints when it has no sliced file (#31).
            "materials": part.materials or materials.get(part.id, []),
            "produced": produced,
            "successful_prints": prints,
            "failed_prints": failed,
            "last_printed": _iso(r[4]) if r else None,
        })
    out.sort(key=lambda d: d["produced"], reverse=True)
    return out


def _materials_by_part(db: Session) -> dict[int, list[str]]:
    """Filament types recorded by hand per part (#31).

    Only a fallback: a part with a sliced file reads its material out of the
    3mf. A part that only exists because someone back-filled its history has no
    file, and this is the only place its material is written down.
    """
    rows = db.execute(
        select(Job.part_id, Job.material)
        .where(Job.part_id.is_not(None), Job.material.is_not(None))
        .distinct()
    ).all()
    out: dict[int, list[str]] = {}
    for part_id, material in rows:
        mats = out.setdefault(part_id, [])
        if material and material not in mats:
            mats.append(material)
    return out


def _cell() -> dict:
    return {"parts": 0, "prints": 0, "hours": 0.0}


def _add(cell: dict, quantity: int, seconds: int) -> None:
    cell["parts"] += quantity
    cell["prints"] += 1
    cell["hours"] += seconds / 3600


def _rounded(cell: dict) -> dict:
    return {**cell, "hours": round(cell["hours"], 1)}


def printer_part_matrix(db: Session, start: date | None = None,
                        end: date | None = None) -> dict:
    """Which parts were produced on which printer (#31).

    Successful prints only, counted exactly the way `printer_stats` counts them,
    so a row of the matrix adds up to that printer's Parts and Print time. Parts
    with no production in scope are left out — the point of the grid is to show
    where work happened, and an all-zero row is noise. Prints with no part (an
    external print that matched nothing, #22) collapse into one `UNMATCHED_LABEL`
    row, present only when it has something in it, so the hours still reconcile
    with the per-printer table.
    """
    lo, hi = window_bounds(start, end)
    printers = list(db.scalars(select(Printer).order_by(Printer.name)))
    col = {p.id: i for i, p in enumerate(printers)}
    n = len(printers)

    jobs = list(db.scalars(
        _scoped(select(Job).where(Job.status == SUCCESS), lo, hi)))
    file_ids = {j.file_id for j in jobs if j.file_id}
    files = {f.id: f for f in db.scalars(
        select(PrintFile).where(PrintFile.id.in_(file_ids)))} if file_ids else {}

    cells: dict[int | None, list[dict]] = {}
    for j in jobs:
        i = col.get(j.printer_id)
        if i is None:            # printer deleted, or a job that never had one
            continue
        row = cells.setdefault(j.part_id, [_cell() for _ in range(n)])
        _add(row[i], j.quantity, _job_seconds(j, files.get(j.file_id)))

    parts_by_id = {p.id: p for p in db.scalars(
        select(Part).options(selectinload(Part.files))
        .where(Part.id.in_([k for k in cells if k is not None])))} if cells else {}
    materials = _materials_by_part(db)

    def _row(part_id: int | None) -> dict:
        row = cells[part_id]
        part = parts_by_id.get(part_id) if part_id is not None else None
        totals = _cell()
        for c in row:
            totals["parts"] += c["parts"]
            totals["prints"] += c["prints"]
            totals["hours"] += c["hours"]
        return {
            "part_id": part_id,
            "name": part.name if part else UNMATCHED_LABEL,
            "number": part.number if part else None,
            "materials": (part.materials or materials.get(part_id, [])
                          if part else []),
            "cells": [_rounded(c) for c in row],
            "totals": _rounded(totals),
        }

    rows = [_row(pid) for pid in cells if pid is not None]
    rows.sort(key=lambda r: (-r["totals"]["parts"], r["name"].lower()))
    if None in cells:
        rows.append(_row(None))     # always last: it isn't a part

    printer_totals = []
    for i in range(n):
        tot = _cell()
        for r in rows:
            c = r["cells"][i]
            tot["parts"] += c["parts"]
            tot["prints"] += c["prints"]
            tot["hours"] += c["hours"]
        printer_totals.append(_rounded(tot))
    grand = {m: sum(t[m] for t in printer_totals) for m in ("parts", "prints")}
    grand["hours"] = round(sum(t["hours"] for t in printer_totals), 1)

    return {
        "printers": [{"printer_id": p.id, "name": p.name, "model": p.model}
                     for p in printers],
        "rows": rows,
        "printer_totals": printer_totals,
        "totals": grand,
    }


def summary(db: Session, start: date | None = None,
            end: date | None = None) -> dict:
    """Fleet-wide totals, aggregated over the jobs table directly.

    Deliberately NOT a sum of `printer_stats` rows: a job whose printer was
    deleted keeps its history row with printer_id NULL (see
    printers.service.delete), and a backlog job never had a printer at all.
    Summing per-printer rows would silently drop both, which is exactly the
    kind of vanishing total this module's no-separate-counters rule exists to
    prevent.
    """
    lo, hi = window_bounds(start, end)
    windowed = lo is not None or hi is not None

    # Counts only — no need to build the full per-printer / per-part rows here.
    n_printers = db.scalar(select(func.count()).select_from(Printer)) or 0

    jobs = list(db.scalars(_scoped(select(Job), lo, hi)))
    succ = [j for j in jobs if j.status == SUCCESS]
    filament_g = 0.0
    print_time_s = 0
    for j in succ:
        pf = db.get(PrintFile, j.file_id) if j.file_id else None
        # Same rule as printer_stats: an explicit per-job override wins,
        # otherwise the linked file's parsed weight (#22).
        filament_g += effective_filament_g(j, pf)
        print_time_s += _job_seconds(j, pf)

    # All-time this is the size of the library — a part at zero is a real answer
    # to "has this ever been printed?". In a window it's how many distinct parts
    # saw activity, matching what part_stats lists (#31).
    if windowed:
        unique_parts = len({j.part_id for j in jobs if j.part_id is not None})
    else:
        unique_parts = db.scalar(select(func.count()).select_from(Part)) or 0

    return {
        "printers": n_printers,
        "printers_online": None,  # filled by router (needs live manager)
        "total_jobs": len(jobs),
        "total_success": len(succ),
        "total_failed": sum(1 for j in jobs if j.status == FAILED),
        "total_parts_produced": sum(j.quantity for j in succ),
        # Counted over jobs, not summed from printer rows: an external print
        # whose printer was later deleted keeps its history row (printer_id
        # NULL) and must still be counted.
        "total_external": sum(1 for j in jobs if j.source == SOURCE_EXTERNAL),
        # Past prints typed into the log book after the fact (#31).
        "total_manual": sum(1 for j in jobs if j.source == SOURCE_MANUAL),
        "total_filament_g": round(filament_g, 1),
        "total_print_hours": round(print_time_s / 3600, 1),
        "unique_parts": unique_parts,
    }
