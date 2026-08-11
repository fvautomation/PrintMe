"""Production reports — a *windowed*, *bucketed* view of the same jobs table the
stats page aggregates over the whole of time (#23).

Design notes:

* **No new tables.** A report is a pure query over `jobs`, so it can never drift
  from the log book or from `stats/service.py`. Filament in particular is read
  through `jobs.models.effective_filament_g` — the one rule shared with stats.
* **`ended_at` is the timeline.** A print is counted in the bucket it *finished*
  in, not the one it started in; that's what "produced in July" means to a human
  and it keeps a job in exactly one bucket.
* **Only terminal jobs count.** SUCCESS credits parts/filament/time; FAILED is
  carried alongside so a report can show the failure trend for the same window.
  Queued/printing jobs are not history yet; cancelled ones never ran to
  completion, so they're left out of both.
* **Empty buckets are emitted.** A time chart with the quiet weeks missing is a
  lie about the shape of production, so the bucket axis is generated from the
  range, not from the data.
"""
from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from files.models import Part, PrintFile
from jobs.models import FAILED, SUCCESS, Job, effective_filament_g
# The one machine-time rule, shared rather than reimplemented (#F24).
from stats.service import _job_seconds

DAY, WEEK, MONTH = "day", "week", "month"
BUCKETS = (DAY, WEEK, MONTH)
AUTO = "auto"

# A chart (and a browser) stops being useful long before this; it's a guard
# against `?bucket=day&start=1990-01-01` walking a decade of empty buckets.
MAX_BUCKETS = 400

# Metrics a series carries. Keys are what the API emits and the UI switches on.
METRICS = ("parts", "prints", "failed", "filament_g", "hours")


class ReportError(ValueError):
    """Bad reporting window — surfaced as HTTP 400 by the router."""


# --------------------------------------------------------------------------- #
# Buckets
# --------------------------------------------------------------------------- #

def _floor(d: date, bucket: str) -> date:
    if bucket == WEEK:
        return d - timedelta(days=d.weekday())      # ISO weeks, Monday start
    if bucket == MONTH:
        return d.replace(day=1)
    return d


def _advance(d: date, bucket: str) -> date:
    if bucket == WEEK:
        return d + timedelta(days=7)
    if bucket == MONTH:
        return date(d.year + (d.month == 12), (d.month % 12) + 1, 1)
    return d + timedelta(days=1)


def resolve_bucket(start: date, end: date, bucket: str = AUTO) -> str:
    """Pick a granularity that keeps the x-axis readable for the window length.

    Thresholds are the points where bars stop being distinguishable: ~6 weeks of
    days, ~6 months of weeks.
    """
    if bucket in BUCKETS:
        return bucket
    if bucket not in (AUTO, "", None):
        raise ReportError(f"Unknown bucket '{bucket}' (day, week, month or auto).")
    span = (end - start).days + 1
    if span <= 45:
        return DAY
    if span <= 200:
        return WEEK
    return MONTH


def bucket_starts(start: date, end: date, bucket: str) -> list[date]:
    """Every bucket start covering [start, end], including buckets with no jobs."""
    out, cur = [], _floor(start, bucket)
    last = _floor(end, bucket)
    while cur <= last:
        out.append(cur)
        cur = _advance(cur, bucket)
        if len(out) > MAX_BUCKETS:
            raise ReportError(
                f"That range needs more than {MAX_BUCKETS} {bucket} buckets — "
                "use a coarser grouping or a shorter range."
            )
    return out


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #

def _blank(n: int) -> dict[str, list]:
    return {m: [0] * n for m in METRICS}


def production_report(
    db: Session,
    start: date,
    end: date,
    part_ids: list[int] | None = None,
    bucket: str = AUTO,
    include_unmatched: bool = False,
) -> dict:
    """Per-part production over [start, end] (both days inclusive, local time).

    `part_ids` empty/None means "every part that produced something in the
    window" — reporting on all 200 library parts, 190 of them flat zero, is
    noise. `include_unmatched` adds a pseudo-series for jobs with no part: an
    externally-started print we couldn't match to a library file (#22). Those
    carry machine time and hand-entered filament but `quantity=0`, so they never
    move the parts count.
    """
    if end < start:
        raise ReportError("End date is before start date.")
    bucket = resolve_bucket(start, end, bucket)
    starts = bucket_starts(start, end, bucket)
    index = {d: i for i, d in enumerate(starts)}
    n = len(starts)

    lo = datetime.combine(start, datetime.min.time())
    hi = datetime.combine(end + timedelta(days=1), datetime.min.time())
    jobs = list(db.scalars(
        select(Job).where(
            Job.status.in_((SUCCESS, FAILED)),
            Job.ended_at.is_not(None),
            Job.ended_at >= lo,
            Job.ended_at < hi,
        )
    ))

    wanted = set(part_ids or [])
    if wanted:
        jobs = [j for j in jobs
                if j.part_id in wanted or (include_unmatched and j.part_id is None)]
    elif not include_unmatched:
        jobs = [j for j in jobs if j.part_id is not None]

    # One lookup for the file-derived weights/estimates instead of per-job gets.
    file_ids = {j.file_id for j in jobs if j.file_id}
    files = {f.id: f for f in db.scalars(
        select(PrintFile).where(PrintFile.id.in_(file_ids)))} if file_ids else {}

    data: dict[int | None, dict[str, list]] = {}
    for j in jobs:
        # ended_at can come back as a naive datetime; the timeline is local time
        # throughout the app (every writer uses datetime.now()).
        slot = index.get(_floor(j.ended_at.date(), bucket))
        if slot is None:                       # bucket floor fell outside the axis
            continue
        row = data.setdefault(j.part_id, _blank(n))
        if j.status == FAILED:
            row["failed"][slot] += 1
            continue
        row["prints"][slot] += 1
        row["parts"][slot] += j.quantity
        row["filament_g"][slot] += effective_filament_g(j, files.get(j.file_id))
        # Through stats' own rule, not a local wall-clock calculation (#F24).
        # This counted hours only when both timestamps were present, while stats
        # fell back to the file's slice estimate — so a row with an ended_at but
        # no start (an adopted print, or one repaired by hand) showed 2.0 h on
        # Stats and 1.0 h on Reports for the same window. This module opens by
        # promising it can never drift from stats/service.py.
        row["hours"][slot] += _job_seconds(j, files.get(j.file_id)) / 3600

    # Files come along for Part.materials (one query, not one per part).
    parts_by_id = {p.id: p for p in
                   db.scalars(select(Part).options(selectinload(Part.files)))}
    if wanted:
        keys: list[int | None] = [pid for pid in wanted if pid in parts_by_id]
        keys.sort(key=lambda pid: parts_by_id[pid].name.lower())
    else:
        keys = sorted((k for k in data if k is not None),
                      key=lambda pid: parts_by_id[pid].name.lower()
                      if pid in parts_by_id else "")
    if include_unmatched:
        keys.append(None)          # asked for explicitly — show it even at zero

    series = []
    for pid in keys:
        row = data.get(pid) or _blank(n)
        part = parts_by_id.get(pid) if pid is not None else None
        series.append({
            "part_id": pid,
            "name": part.name if part else ("Unmatched prints" if pid is None
                                            else f"Part {pid}"),
            "number": part.number if part else None,
            "materials": part.materials if part else [],
            **{m: [round(v, 2) if isinstance(v, float) else v for v in row[m]]
               for m in METRICS},
            "totals": {m: round(sum(row[m]), 2) if m in ("filament_g", "hours")
                       else sum(row[m]) for m in METRICS},
        })

    totals = {m: round(sum(s["totals"][m] for s in series), 2)
              if m in ("filament_g", "hours") else sum(s["totals"][m] for s in series)
              for m in METRICS}
    finished = totals["prints"] + totals["failed"]
    totals["success_rate"] = round(100 * totals["prints"] / finished, 1) if finished else None

    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "bucket": bucket,
        "buckets": [d.isoformat() for d in starts],
        "series": series,
        "totals": totals,
    }


def report_csv(report: dict) -> str:
    """Flatten a report to one row per (bucket, part) — the shape a spreadsheet
    wants. Series with nothing in a bucket are skipped so the file stays small."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["bucket_start", "part", "part_number", "material",
                "parts_produced", "successful_prints", "failed_prints",
                "filament_g", "print_hours"])
    for i, b in enumerate(report["buckets"]):
        for s in report["series"]:
            if not any(s[m][i] for m in METRICS):
                continue
            w.writerow([b, s["name"], s["number"] or "",
                        " / ".join(s.get("materials") or []), s["parts"][i],
                        s["prints"][i], s["failed"][i], s["filament_g"][i],
                        s["hours"][i]])
    t = report["totals"]
    w.writerow(["TOTAL", "", "", "", t["parts"], t["prints"], t["failed"],
                t["filament_g"], t["hours"]])
    return buf.getvalue()
