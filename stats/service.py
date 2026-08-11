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

A print with no part keeps its own identity in both part-level tables (#46): it
is grouped by the *file* it printed (or the printer's own name for it) and listed
under that name, rather than being summed into one unnamed row. See
`_unfiled_key`. Its figures are counted exactly as a part's are, so the totals
are unchanged — what changes is that the work is attributable.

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

# A print with no part is still a print (#46). It used to collapse into a single
# anonymous "Unmatched prints" row, which answered "how much machine time went
# somewhere unclassified?" and nothing else — you could not tell one unfiled
# print from thirty of them, or see which file the time went into. Each such
# print now appears under the name of the file it came from, so it can be
# recognised and, later, filed against a part from the log book (#35/#39) — at
# which point it moves out of these rows and into the part's own.
#
# Last resort when even the file is unknown: an external print PrintMe adopted
# from telemetry that matched nothing reports only a task name, and a very old
# row may not even have that.
UNFILED_UNKNOWN = "Unnamed print"


def _unfiled_key(job: Job) -> tuple[str, object]:
    """Grouping key for a job with no part (#46).

    By file where there is one — two prints of the same file are prints of the
    same thing, whatever the printer chose to call the task — and by the
    printer-reported name otherwise, lowercased so "Clip" and "clip" don't split
    one unfiled print into two rows.
    """
    if job.file_id:
        return ("file", job.file_id)
    return ("name", (job.remote_name or "").strip().lower())


def _unfiled_label(job: Job, pf: PrintFile | None) -> str:
    """What to call an unfiled print: its file's name, else the printer's."""
    if pf is not None:
        return pf.original_filename
    return (job.remote_name or "").strip() or UNFILED_UNKNOWN


def _duration_s(job: Job) -> int:
    if job.started_at and job.ended_at:
        return max(0, int((job.ended_at - job.started_at).total_seconds()))
    return 0


def _job_seconds(job: Job, pf: PrintFile | None) -> int:
    """Machine seconds to credit one successful print.

    The wall clock if we have it, otherwise the slice estimate for *the plate
    this job ran* — a print can lack a start/end pair (an early row, or a
    hand-logged print entered with no duration). Applied per job rather than per
    printer so the per-printer table, the tiles and the printer x part matrix all
    add up to the same hours.

    Per plate, not `total_time_s`: that is the sum over every plate in the
    export, so one plate of a two-plate project was falling back to the whole
    project's duration. Same rule as `effective_filament_g`.
    """
    actual = _duration_s(job)
    if actual:
        return actual
    return (pf.time_for_plate(job.plate) or 0) if pf else 0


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


def _part_row(name: str, **fields) -> dict:
    """One row of the parts table. `unfiled` rows (#46) are prints with no part,
    so they have no part id and no part number, but the same figures."""
    return {"part_id": None, "name": name, "number": None, "materials": [],
            "produced": 0, "successful_prints": 0, "failed_prints": 0,
            "last_printed": None, "unfiled": False, **fields}


def unfiled_stats(db: Session, start: date | None = None,
                  end: date | None = None) -> list[dict]:
    """Prints with no part, one row per file printed (#46).

    Shaped exactly like a `part_stats` row so the two can be listed in one table.
    A group with nothing finished in it is left out — a merely *queued* job of an
    unfiled file is intent, not production, and an all-zero row would read as a
    print that made nothing.
    """
    lo, hi = window_bounds(start, end)
    jobs = list(db.scalars(
        _scoped(select(Job).where(Job.part_id.is_(None)), lo, hi)))
    if not jobs:
        return []
    file_ids = {j.file_id for j in jobs if j.file_id}
    files = {f.id: f for f in db.scalars(
        select(PrintFile).where(PrintFile.id.in_(file_ids)))} if file_ids else {}

    rows: dict[tuple, dict] = {}
    for job in jobs:
        pf = files.get(job.file_id) if job.file_id else None
        key = _unfiled_key(job)
        row = rows.get(key)
        if row is None:
            row = rows[key] = _part_row(
                _unfiled_label(job, pf), unfiled=True, file_id=job.file_id,
                materials=(pf.materials if pf else []))
        if job.status == SUCCESS:
            row["produced"] += job.quantity
            row["successful_prints"] += 1
            ended = job.ended_at.isoformat() if job.ended_at else None
            if ended and (row["last_printed"] is None
                          or ended > row["last_printed"]):
                row["last_printed"] = ended
        elif job.status == FAILED:
            row["failed_prints"] += 1
        # A hand-recorded filament type is the only material an unfiled print
        # with no library file can have (#31).
        if job.material and job.material not in row["materials"]:
            row["materials"].append(job.material)

    out = [r for r in rows.values()
           if r["successful_prints"] or r["failed_prints"]]
    out.sort(key=lambda r: (-r["produced"], r["name"].lower()))
    return out


def part_stats(db: Session, start: date | None = None,
               end: date | None = None) -> list[dict]:
    """Total produced per unique part (the headline metric), plus prints/fails.

    All-time, every part in the library is listed — a part at zero is a real
    answer to "has this ever been printed?". Inside a window it isn't: 200 parts
    of flat zero would bury the ten that actually ran, so a window keeps only
    parts with activity in it.

    Prints that aren't filed against a part follow, one row per file, flagged
    `unfiled` (#46) — they are production the fleet really did, and burying them
    is how a print quietly stops being counted as anything.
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
        out.append(_part_row(
            part.name,
            part_id=part.id,
            number=part.number,
            # Filament the part is printed in, from its files' slice data, or
            # hand-recorded on its prints when it has no sliced file (#31).
            materials=part.materials or materials.get(part.id, []),
            produced=produced,
            successful_prints=prints,
            failed_prints=failed,
            last_printed=_iso(r[4]) if r else None,
        ))
    out.sort(key=lambda d: d["produced"], reverse=True)
    # Unfiled prints last, as their own block: they are production, but they are
    # not answers to "how many of part X have we made" — that is the question
    # this table's order is sorted for.
    return out + unfiled_stats(db, start, end)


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


def _accumulate(into: dict, cell: dict) -> None:
    """Add one cell into another. Always the raw cell, never a `_rounded` one —
    rounding then summing compounds the error once per row (#F11)."""
    into["parts"] += cell["parts"]
    into["prints"] += cell["prints"]
    into["hours"] += cell["hours"]


def _rounded(cell: dict) -> dict:
    return {**cell, "hours": round(cell["hours"], 1)}


def printer_part_matrix(db: Session, start: date | None = None,
                        end: date | None = None) -> dict:
    """Which parts were produced on which printer (#31).

    Successful prints only, counted exactly the way `printer_stats` counts them,
    so a row of the matrix adds up to that printer's Parts and Print time. Parts
    with no production in scope are left out — the point of the grid is to show
    where work happened, and an all-zero row is noise.

    Prints with no part get a row each, keyed on the file they printed and named
    after it (#46), appended after the parts. They were one lumped "unmatched"
    row, which reconciled the hours but hid *what* the machine spent them on —
    the one thing that would let someone recognise the print and file it.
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

    # Deleting a printer keeps its history with printer_id NULL (see
    # printers.service.delete), and those jobs used to be dropped here — so the
    # grid disagreed with the tiles and the parts table directly around it, and
    # a part only ever printed on the retired machine lost its row entirely
    # (#F12). They get a column instead, on the right, so the totals reconcile
    # and the work is still attributed to something.
    retired = any(j.printer_id not in col for j in jobs)
    retired_col = n if retired else None
    if retired:
        n += 1

    # Keyed ("part", id) or the unfiled key, so a part and a part-less print of
    # the same file can never land in the same row.
    cells: dict[tuple, list[dict]] = {}
    labels: dict[tuple, str] = {}
    for j in jobs:
        i = col.get(j.printer_id, retired_col)
        if j.part_id is not None:
            key = ("part", j.part_id)
        else:
            key = _unfiled_key(j)
            labels.setdefault(
                key, _unfiled_label(j, files.get(j.file_id) if j.file_id else None))
        row = cells.setdefault(key, [_cell() for _ in range(n)])
        _add(row[i], j.quantity, _job_seconds(j, files.get(j.file_id)))

    part_ids = [k[1] for k in cells if k[0] == "part"]
    parts_by_id = {p.id: p for p in db.scalars(
        select(Part).options(selectinload(Part.files))
        .where(Part.id.in_(part_ids)))} if part_ids else {}
    materials = _materials_by_part(db)

    def _row(key: tuple) -> dict:
        row = cells[key]
        part = parts_by_id.get(key[1]) if key[0] == "part" else None
        totals = _cell()
        for c in row:
            _accumulate(totals, c)
        return {
            "part_id": part.id if part else None,
            "name": part.name if part else labels.get(key, UNFILED_UNKNOWN),
            "number": part.number if part else None,
            "materials": (part.materials or materials.get(part.id, [])
                          if part else []),
            "unfiled": part is None,
            "cells": [_rounded(c) for c in row],
            "totals": _rounded(totals),
        }

    def _sorted(keys) -> list[dict]:
        out = [_row(k) for k in keys]
        out.sort(key=lambda r: (-r["totals"]["parts"], r["name"].lower()))
        return out

    # Unfiled prints after the parts: they are not answers to "how many of this
    # part came off which machine", which is what the grid is ordered for.
    rows = _sorted([k for k in cells if k[0] == "part"])
    rows += _sorted([k for k in cells if k[0] != "part"])

    # Column and grand totals add the RAW cells, not the rounded ones the row
    # renders (#F11). Summing display values compounds the 1-dp error once per
    # row: a column of twenty 20-minute prints came out ~10% under the same
    # printer's figure in the table above, while row totals — which already
    # summed raw cells — were right. The page states the two reconcile.
    printer_totals = []
    for i in range(n):
        tot = _cell()
        for raw in cells.values():
            _accumulate(tot, raw[i])
        printer_totals.append(_rounded(tot))
    grand_raw = _cell()
    for raw in cells.values():
        for c in raw:
            _accumulate(grand_raw, c)

    columns = [{"printer_id": p.id, "name": p.name, "model": p.model}
               for p in printers]
    if retired:
        # printer_id None marks it as not a machine you can click through to.
        columns.append({"printer_id": None, "name": "Retired", "model": None,
                        "retired": True})

    return {
        "printers": columns,
        "rows": rows,
        "printer_totals": printer_totals,
        "totals": _rounded(grand_raw),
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
    #
    # Over `succ`, not `jobs`: cancelling sets ended_at, so a cancelled print is
    # inside the window, and counting its part made the tile read "1 part with
    # production" above a table saying "Nothing produced in this period" (#F23).
    if windowed:
        unique_parts = len({j.part_id for j in succ if j.part_id is not None})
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
        # Finished prints not filed against any part (#46). Their time and
        # filament are already in the totals above; this is the count of prints
        # whose *production* is unattributed, i.e. how much of the log book is
        # still waiting to be classified.
        "total_unfiled": sum(1 for j in jobs if j.part_id is None
                             and j.status in (SUCCESS, FAILED)),
        "total_filament_g": round(filament_g, 1),
        "total_print_hours": round(print_time_s / 3600, 1),
        "unique_parts": unique_parts,
    }
