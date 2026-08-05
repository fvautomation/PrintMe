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
without inflating parts-produced with prints of unknown objects.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from files.models import Part, PrintFile
from jobs.models import (
    CANCELLED,
    FAILED,
    SOURCE_EXTERNAL,
    SUCCESS,
    Job,
    effective_filament_g,
)
from printers.models import Printer


def _duration_s(job: Job) -> int:
    if job.started_at and job.ended_at:
        return max(0, int((job.ended_at - job.started_at).total_seconds()))
    return 0


def printer_stats(db: Session) -> list[dict]:
    out = []
    printers = list(db.scalars(select(Printer).order_by(Printer.name)))
    for p in printers:
        jobs = list(db.scalars(select(Job).where(Job.printer_id == p.id)))
        succ = [j for j in jobs if j.status == SUCCESS]
        failed = sum(1 for j in jobs if j.status == FAILED)
        cancelled = sum(1 for j in jobs if j.status == CANCELLED)
        finished = len(succ) + failed
        # filament/time from the linked files (one plate run per successful job)
        filament_g = 0.0
        est_time_s = 0
        actual_time_s = 0
        for j in succ:
            # file_id is NULL once the source file is deleted (#17), or when an
            # external print matched no library file (#22) — the job's own
            # part/quantity/time still count, only the file-derived estimate
            # drops out. A hand-entered filament_g still counts either way.
            pf = db.get(PrintFile, j.file_id) if j.file_id else None
            filament_g += effective_filament_g(j, pf)
            if pf:
                est_time_s += pf.total_time_s or 0
            actual_time_s += _duration_s(j)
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
            "success_rate": round(100 * len(succ) / finished, 1) if finished else None,
            "parts_produced": sum(j.quantity for j in succ),
            "filament_g": round(filament_g, 1),
            "print_hours": round((actual_time_s or est_time_s) / 3600, 1),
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


def part_stats(db: Session) -> list[dict]:
    """Total produced per unique part (the headline metric), plus prints/fails."""
    rows = db.execute(
        select(
            Job.part_id,
            func.sum(func.iif(Job.status == SUCCESS, Job.quantity, 0)),
            func.sum(func.iif(Job.status == SUCCESS, 1, 0)),
            func.sum(func.iif(Job.status == FAILED, 1, 0)),
            func.max(func.iif(Job.status == SUCCESS, Job.ended_at, None)),
        ).where(Job.part_id.is_not(None)).group_by(Job.part_id)
    ).all()

    stat_by_part = {r[0]: r for r in rows}
    out = []
    for part in db.scalars(select(Part).order_by(Part.name)):
        r = stat_by_part.get(part.id)
        out.append({
            "part_id": part.id,
            "name": part.name,
            "number": part.number,
            "produced": int(r[1]) if r and r[1] else 0,
            "successful_prints": int(r[2]) if r and r[2] else 0,
            "failed_prints": int(r[3]) if r and r[3] else 0,
            "last_printed": _iso(r[4]) if r else None,
        })
    out.sort(key=lambda d: d["produced"], reverse=True)
    return out


def summary(db: Session) -> dict:
    """Fleet-wide totals, aggregated over the jobs table directly.

    Deliberately NOT a sum of `printer_stats` rows: a job whose printer was
    deleted keeps its history row with printer_id NULL (see
    printers.service.delete), and a backlog job never had a printer at all.
    Summing per-printer rows would silently drop both, which is exactly the
    kind of vanishing total this module's no-separate-counters rule exists to
    prevent.
    """
    # Counts only — no need to build the full per-printer / per-part rows here.
    n_printers = db.scalar(select(func.count()).select_from(Printer)) or 0
    n_parts = db.scalar(select(func.count()).select_from(Part)) or 0

    jobs = list(db.scalars(select(Job)))
    succ = [j for j in jobs if j.status == SUCCESS]
    filament_g = 0.0
    print_time_s = 0
    for j in succ:
        pf = db.get(PrintFile, j.file_id) if j.file_id else None
        # Same rule as printer_stats: an explicit per-job override wins,
        # otherwise the linked file's parsed weight (#22).
        filament_g += effective_filament_g(j, pf)
        est_s = pf.total_time_s if pf else 0
        print_time_s += _duration_s(j) or (est_s or 0)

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
        "total_filament_g": round(filament_g, 1),
        "total_print_hours": round(print_time_s / 3600, 1),
        "unique_parts": n_parts,
    }
