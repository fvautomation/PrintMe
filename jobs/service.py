"""Job queue + lifecycle logic. Framework-agnostic.

Prints are ALWAYS started by an explicit user command; the queue only records
what a printer should print next and can be freely reordered. Completion is
detected by the JobMonitor from the printer's gcode_state.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta
# `sleep` by name, not `import time`: this module imports `datetime.time` above,
# which shadows the module, so `time.sleep(...)` is an AttributeError rather than
# a pause — and the one caller is the FAILED-state recovery in start_job, which
# only runs when a printer is already unhappy.
from time import sleep
from typing import NamedTuple

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from core.database import is_lock_error
from files import service as files_service
from files.models import Part, PrintFile
from files.schemas import PartCreate
from files.service import stored_path
from files.threemf import materials_of
from jobs.models import (
    ACTIVE_STATES,
    CANCELLED,
    FAILED,
    NON_TERMINAL_STATES,
    PRINTING,
    QUEUED,
    SOURCE_EXTERNAL,
    SOURCE_MANUAL,
    STARTING,
    SUCCESS,
    TERMINAL_STATES,
    Job,
)
from jobs.schemas import JobCreate
from printers.ftp_client import upload as ftp_upload
from printers.manager import manager
from printers.models import Printer
from printers.schemas import AMSTray

logger = logging.getLogger(__name__)


class JobError(Exception):
    """Raised for expected job-operation failures (mapped to HTTP 4xx/409)."""


# Plate runs one bulk add / one approval may queue. A queue is a work list that
# people reorder by hand, so it is bounded well below what a request may ask for
# (#42): 10,000 clips is a reasonable ask, 10,000 rows in the backlog is not a
# usable queue. Big asks get queued in batches.
MAX_COPIES = 500


class AmsMappingError(JobError):
    """Raised when plate filaments can't be matched to loaded AMS trays.

    Recoverable: the caller may retry with force=True to start anyway using the
    slicer's default slot order. `missing` lists the unmatched filament labels.
    Recoverable is not unconditional — forcing still goes through
    `material_conflicts` (#61), so it can only reach a slot the AMS has nothing
    to say about, never one it says holds a different material.
    """

    def __init__(self, message: str, missing: list[str]):
        super().__init__(message)
        self.missing = missing


# --- moving a job between statuses (#55 / #56) ---
def _transition(db: Session, job: Job, to: str, expect: tuple[str, ...],
                **values) -> bool:
    """Move `job` to `to` only if it is still in one of `expect`. Did we do it?

    A compare-and-set, not a read-then-write, for the same reason
    `queue_requests.service._claim` is one: `if job.status == X` only holds when
    nothing else is writing the same row, and two things always are. A print is
    driven from a request thread (start, cancel) and concluded from the
    JobMonitor's sweep thread, each on its own Session, and neither has any idea
    the other exists.

    What that cost before this existed:

      * `cancel_job` and `mark_success`/`mark_failed` both plain-assigned
        `status` and committed. Cancel a print in the few seconds the sweep sees
        it finish and the second writer won blind — a finished print recorded
        CANCELLED (its part credit silently lost), or a cancelled one recorded
        SUCCESS (production counted that never happened). Nothing on the row
        said a write had been dropped.
      * `start_job` read the guard, then wrote STARTING three steps later, so
        one job double-clicked into two requests started twice.

    The UPDATE is the lock: SQLite takes the write lock when it runs, so the
    loser waits and then matches no rows. It commits — every caller here is a
    standalone operation, unlike `_claim`, which deliberately leaves the claim
    for its caller's transaction to land.

    Returns False rather than raising so each caller can say what losing means
    in its own terms: refusing a start is a 409, a dropped completion is a log
    line. `job` is refreshed either way, so the caller reads the value that won.
    """
    stmt = (update(Job)
            .where(Job.id == job.id, Job.status.in_(expect))
            .values(status=to, **values))
    try:
        matched = db.execute(stmt).rowcount
    except OperationalError as exc:
        # WAL: this session already holds a read snapshot that the other writer
        # committed inside, so the write is refused outright rather than waiting
        # (SQLITE_BUSY_SNAPSHOT). Same outcome as losing the race on the row.
        if not is_lock_error(exc):
            raise
        db.rollback()
        matched = 0
    if matched == 1:
        db.commit()
    else:
        db.rollback()
    db.refresh(job)
    return matched == 1


# --- queries ---
def list_jobs(db: Session, printer_id: int | None = None,
              status: str | None = None, limit: int | None = 200,
              open_only: bool = False, history_only: bool = False) -> list[Job]:
    """Jobs, newest first. `limit=None` means every match.

    `open_only` (queued + starting + printing) and `history_only` (terminal) are
    the two halves the Jobs page needs, and they need different treatment: a
    queue that is missing rows is wrong — it is the work list people order by
    hand, and "Start next" would run something the page never showed — whereas a
    log book is unbounded and has to be capped somewhere. Both used to come out
    of one 200-row call, so bulk-queueing 250 runs filled the response with
    queued rows, emptied the log book entirely, and silently dropped the 50
    *oldest* queue entries: the ones at the front (#F09).
    """
    stmt = select(Job)
    if printer_id is not None:
        stmt = stmt.where(Job.printer_id == printer_id)
    if status is not None:
        stmt = stmt.where(Job.status == status)
    if open_only:
        stmt = stmt.where(Job.status.not_in(TERMINAL_STATES))
    if history_only:
        stmt = stmt.where(Job.status.in_(TERMINAL_STATES))
    stmt = stmt.order_by(Job.created_at.desc())
    if limit is not None:
        stmt = stmt.limit(limit)
    return list(db.scalars(stmt))


def get(db: Session, job_id: int) -> Job | None:
    return db.get(Job, job_id)


def queue_for_printer(db: Session, printer_id: int) -> list[Job]:
    return list(db.scalars(
        select(Job).where(Job.printer_id == printer_id, Job.status == QUEUED)
        .order_by(Job.position, Job.created_at)
    ))


def backlog(db: Session) -> list[Job]:
    """The general queue: queued jobs not yet assigned to a printer (#13)."""
    return list(db.scalars(
        select(Job).where(Job.printer_id.is_(None), Job.status == QUEUED)
        .order_by(Job.position, Job.created_at)
    ))


def _next_position(db: Session, printer_id: int | None) -> int:
    """Next queue position within a printer's queue, or within the backlog."""
    where = (Job.printer_id.is_(None) if printer_id is None
             else Job.printer_id == printer_id)
    return (db.scalar(
        select(func.max(Job.position)).where(where, Job.status == QUEUED)
    ) or 0) + 1


def active_job_for_printer(db: Session, printer_id: int) -> Job | None:
    return db.scalar(
        select(Job).where(Job.printer_id == printer_id,
                          Job.status.in_(ACTIVE_STATES))
    )


# --- what a queued job will cost (#44) ---
class PlateEstimate(NamedTuple):
    """The slicer's figures for the plate a job will actually run.

    Read off *the job's* plate, not the file's selected plate and not the file's
    all-plate totals: plate 2 of a project is a different print time and often a
    different filament, and both numbers are what the queue gets ordered on.
    Every field may be None/empty — the file may be unverified, or already
    deleted, and an unknown duration is not a zero one.
    """
    time_s: int | None
    weight_g: float | None
    materials: list[str]


def plate_estimate(pf: PrintFile | None, plate: int) -> PlateEstimate:
    """Estimated time / weight / filament types for one run of `plate`."""
    if pf is None:
        return PlateEstimate(None, None, [])
    plates = json.loads(pf.plates_json) if pf.plates_json else []
    # Straight through the file's own per-plate accessors, which carry the
    # "no slice info for that index -> the file's totals" fallback. The estimate
    # shown on the queue and the figure the finished print is credited with
    # (jobs.models.effective_filament_g) then read the same number by
    # construction — them disagreeing is exactly the bug this shape prevents.
    return PlateEstimate(pf.time_for_plate(plate), pf.weight_for_plate(plate),
                         materials_of(plates, plate))


# --- create / queue management ---
def _default_quantity(pf: PrintFile, plate: int) -> int:
    """Objects to credit one run of `plate` with, when none was stated (#59).

    `quantity_per_print` is *the selected plate's* count, and editable — it is
    the deliberate answer to "what does this file produce", so it wins whenever
    the job is running the plate it describes. For any other plate it is simply
    the wrong number: queueing plate 2 of a project credited plate 1's objects,
    so a job that made 2 was recorded as making 8 and the part total came out
    wrong by the difference every single time it ran.

    Falls back to `quantity_per_print` when the named plate declares no count of
    its own (an unverified file, or one parsed before that detail was stored) —
    an unknown count is not a zero one, and refusing to queue over it would be
    worse than the guess the file already carries.
    """
    if plate == pf.selected_plate:
        return pf.quantity_per_print
    return pf.objects_for_plate(plate) or pf.quantity_per_print


def create_jobs(db: Session, data: JobCreate,
                request_id: int | None = None) -> list[Job]:
    """Queue one or more identical jobs (#16 bulk `copies`).

    `printer_id` may be None -> the job(s) land in the general backlog (#13).
    Returns the created jobs in queue order.

    `request_id` is a keyword rather than a field on `JobCreate` deliberately:
    it records that these prints were approved to fill a request (#F29), which
    is something only the approval path knows. Taking it off the request body
    would let anyone posting to /api/jobs attribute prints to any request they
    could name.
    """
    pf = db.get(PrintFile, data.file_id)
    if not pf:
        raise JobError("File not found")
    if not pf.verified:
        raise JobError("File failed verification; cannot queue")
    if data.printer_id is not None and not db.get(Printer, data.printer_id):
        raise JobError("Printer not found")

    copies = data.copies if data.copies is not None else 1
    if copies < 1 or copies > MAX_COPIES:
        raise JobError(f"Copies must be between 1 and {MAX_COPIES}")

    # The plate has to be one the file actually exports (#F16). The Plate box is
    # a free number input, and a plate that isn't there fails nowhere until the
    # printer refuses it: the estimate quietly falls back, AMS preflight finds no
    # filaments and maps nothing, and the queue row reads as a perfectly ordinary
    # job right up until someone is standing at the machine.
    plate = data.plate or pf.selected_plate
    problem = files_service.plate_error(pf, plate)
    if problem:
        raise JobError(problem)

    quantity = _default_quantity(pf, plate) if data.quantity is None \
        else data.quantity

    pos = _next_position(db, data.printer_id)
    jobs: list[Job] = []
    for i in range(copies):
        job = Job(
            printer_id=data.printer_id,
            file_id=pf.id,
            part_id=pf.part_id,
            request_id=request_id,
            plate=plate,
            quantity=quantity,
            use_ams=data.use_ams,
            remote_name=pf.original_filename,
            status=QUEUED,
            position=pos + i,
        )
        db.add(job)
        jobs.append(job)
    db.commit()
    for job in jobs:
        db.refresh(job)
    return jobs


def create_job(db: Session, data: JobCreate) -> Job:
    """Single-job convenience wrapper around create_jobs()."""
    return create_jobs(db, data)[0]


def move_to_queue(db: Session, job: Job, printer_id: int | None) -> Job:
    """Move a queued job into another queue (#13, #43).

    One operation covers every direction, because a queue is only ever
    `printer_id`: backlog -> printer (the original #13 assignment), printer ->
    backlog (a machine goes down and the work should go back on the pile), and
    printer -> another printer directly, without a round trip through the
    backlog. `printer_id=None` is the general queue.

    Appends to the end of the destination; use reorder() to reposition. A move
    to the queue the job is already in is a no-op rather than a shuffle to the
    back — nobody asking to "move it to P1" from P1 means "and put it last".
    """
    if job.status != QUEUED:
        raise JobError(f"Job is '{job.status}', not queued")
    if printer_id is not None and not db.get(Printer, printer_id):
        raise JobError("Printer not found")
    if printer_id == job.printer_id:
        return job
    # Compute the target position BEFORE reassigning, so the job being moved
    # isn't counted against the destination queue (matters under autoflush).
    new_pos = _next_position(db, printer_id)
    job.printer_id = printer_id
    job.position = new_pos
    db.commit()
    db.refresh(job)
    logger.info("job %s: moved to %s", job.id,
                f"printer {printer_id}" if printer_id else "the general queue")
    return job


def reorder(db: Session, printer_id: int | None, job_ids: list[int]) -> None:
    """Renumber one queue's positions to the order given.

    `printer_id=None` is the general queue, the same way it is everywhere else
    (#13, #43) — the backlog is ordered on `position` too, so with drag-and-drop
    (#53) there is finally a way to say what that order is. Ids that aren't in
    the named queue are ignored rather than refused: the page sends the order it
    was showing, and a job someone else started or moved in the meantime is not
    a reason to drop the rest of the change.
    """
    queue = (backlog(db) if printer_id is None
             else queue_for_printer(db, printer_id))
    jobs = {j.id: j for j in queue}
    for pos, jid in enumerate(job_ids):
        if jid in jobs:
            jobs[jid].position = pos
    db.commit()


def delete_job(db: Session, job: Job) -> None:
    if job.status in ACTIVE_STATES:
        raise JobError("Cannot delete an active job; cancel it first")
    db.delete(job)
    db.commit()


# --- start / cancel (explicit user commands) ---
def _plate_filaments(pf: PrintFile, plate: int) -> dict[int, dict]:
    """Map tool index (sliced filament `id` - 1) -> filament info dict.

    The gcode issues tool changes `T<id-1>`, so a filament's slot in the
    ams_mapping array is `id-1`, NOT its position in the filament list. A plate
    rarely uses every project filament, so the returned dict is sparse.
    """
    if not pf.plates_json:
        return {}
    plates = json.loads(pf.plates_json)
    target = next((p for p in plates if p.get("index") == plate),
                  plates[0] if plates else None)
    if not target:
        return {}
    out: dict[int, dict] = {}
    for f in target.get("filaments") or []:
        try:
            tool = int(f.get("fid")) - 1
        except (TypeError, ValueError):
            continue
        if tool >= 0:
            out[tool] = f
    return out


def _norm_color(c: str | None) -> str | None:
    """Normalize a hex color to 6-char RGB, dropping '#' and any alpha byte.
    Slicer colors are '#RRGGBB'; AMS telemetry reports 'RRGGBBAA'."""
    if not c:
        return None
    c = c.lstrip("#").upper()
    return c[:6] if len(c) >= 6 else None


def _norm_type(t: str | None) -> str | None:
    return t.strip().upper() if t and t.strip() else None


def _tray_score(fil: dict, tray: AMSTray) -> int:
    """Score how well an AMS tray satisfies a plate filament.

    Material type is a hard constraint (printing ASA gcode from a PLA tray
    ruins the print), so a type mismatch is disqualifying. Among type-compatible
    trays, a matching color wins. Returns -1 for "never use this tray".
    """
    if tray.empty or not tray.type:
        return -1
    ft, tt = _norm_type(fil.get("type")), _norm_type(tray.type)
    if ft and tt and ft != tt:
        return -1  # incompatible material
    score = 0
    if ft and tt and ft == tt:
        score += 2
    fc, tc = _norm_color(fil.get("color")), _norm_color(tray.color)
    if fc and tc and fc == tc:
        score += 1
    return score


def _global_tray(tray: AMSTray) -> int:
    """ams_mapping tray value for multi-AMS setups: unit 0 -> 0-3, unit 1 -> 4-7."""
    return tray.unit * 4 + tray.slot


def _fil_label(fil: dict) -> str:
    """Human label for a plate filament, e.g. 'ASA (#000000)'."""
    t = (fil.get("type") or "filament").strip()
    c = _norm_color(fil.get("color"))
    return f"{t} (#{c})" if c else t


class AmsResolution(NamedTuple):
    mapping: list[int]
    # Plate filaments (as info dicts) that could not be matched to a loaded
    # tray and were given an identity fallback. Empty when AMS state is
    # unavailable (nothing to match against) -- see _ams_mapping_for.
    unmatched: list[dict]


def _ams_mapping_for(pf: PrintFile, plate: int,
                     trays: list[AMSTray] | None = None,
                     slots: dict[int, int] | None = None) -> AmsResolution:
    """Resolve the ams_mapping array by matching plate filaments to loaded trays.

    The array is indexed by tool index (`fid-1`); unused slots are padded with
    -1. The value is the AMS tray to load for that filament, resolved by
    matching filament type + color against the printer's live AMS state so the
    mapping stays correct even when trays are reloaded in a different order.

    `slots` (#54) is the caller's explicit choice for a tool, taken as given and
    matched against nothing: type-and-colour matching is right whenever only one
    tray holds what the plate needs, and wrong in the one case it cannot decide —
    two trays of the same material where it matters which spool gets used down.
    An overridden tool is never reported unmatched, because there is nothing left
    to resolve. Validate the values with `resolve_slots` first.

    When a filament has no compatible tray, that slot falls back to an identity
    map (tray = tool index) -- the slicer's own assumption -- and the filament
    is reported in `unmatched` so the caller can warn/block. Unmatched is only
    populated when the AMS actually reports loaded trays; if no AMS state is
    available there is nothing to match against, so we degrade silently to the
    previous fixed mapping. Falls back to [0] when no filament info exists.
    """
    filaments = _plate_filaments(pf, plate)
    if not filaments:
        return AmsResolution([0], [])

    trays = trays or []
    slots = slots or {}
    have_ams = any(not t.empty and t.type for t in trays)
    mapping = [-1] * (max(filaments) + 1)
    unmatched: list[dict] = []
    used: set[int] = set()
    for tool in sorted(filaments):
        fil = filaments[tool]
        if tool in slots:
            mapping[tool] = slots[tool]
            used.add(slots[tool])
            continue
        best: AMSTray | None = None
        best_key: tuple | None = None
        for tray in trays:
            score = _tray_score(fil, tray)
            if score < 0:
                continue
            gt = _global_tray(tray)
            # Prefer: higher score, then an as-yet-unused tray, then lower index.
            key = (score, 0 if gt in used else 1, -gt)
            if best_key is None or key > best_key:
                best, best_key = tray, key
        if best is not None:
            gt = _global_tray(best)
            mapping[tool] = gt
            used.add(gt)
        else:
            mapping[tool] = tool  # identity fallback
            logger.warning(
                "no compatible AMS tray for filament tool=%s type=%s color=%s; "
                "falling back to tray %s", tool, fil.get("type"),
                fil.get("color"), tool)
            if have_ams:
                unmatched.append(fil)
    return AmsResolution(mapping, unmatched)


# --- choosing the slot by hand (#54) ---
# Auto-matching answers "is the filament this plate needs loaded somewhere?".
# It cannot answer "which of the two PLA spools should this print burn down?",
# because that is a decision about the shop, not about the file: the nearly-empty
# one so it gets finished off, or the full one so a 9-hour print doesn't run out.
# So the resolved mapping is offered as a default and every loaded tray beside it,
# and an explicit choice is taken as given.


def tray_label(tray: AMSTray) -> str:
    """The name printed on the machine: units are lettered, slots start at 1."""
    return f"{chr(ord('A') + tray.unit)}{tray.slot + 1}"


class TrayOption(NamedTuple):
    """One AMS tray, as something to pick from."""
    tray: int                    # the ams_mapping value: unit * 4 + slot
    unit: int
    slot: int
    label: str                   # "A1"
    type: str | None
    color: str | None
    empty: bool


class FilamentSlot(NamedTuple):
    """One filament the plate needs, and where it would come from."""
    tool: int                    # ams_mapping index (sliced filament id - 1)
    label: str                   # "ASA (#000000)"
    type: str | None
    color: str | None
    used_g: float | None
    # The tray auto-matching resolved, or None when nothing compatible is loaded
    # (in which case start_job would fall back to the identity map and warn).
    tray: int | None


class AmsPlan(NamedTuple):
    filaments: list[FilamentSlot]
    trays: list[TrayOption]


def ams_plan(pf: PrintFile | None, plate: int, status) -> AmsPlan:
    """What each of a plate's filaments would be taken from, and what else is in.

    Both halves come from the same functions start_job uses — `_plate_filaments`
    and `_ams_mapping_for` — so the dialog's "Auto" default is provably the tray
    the print would actually use if nothing were chosen.
    """
    trays_in = list(status.ams) if (status and status.online) else []
    options = [TrayOption(tray=_global_tray(t), unit=t.unit, slot=t.slot,
                          label=tray_label(t), type=t.type, color=t.color,
                          empty=t.empty)
               for t in sorted(trays_in, key=_global_tray)]
    if pf is None:
        return AmsPlan([], options)
    filaments = _plate_filaments(pf, plate)
    resolution = _ams_mapping_for(pf, plate, trays_in)
    loaded = {o.tray for o in options if not o.empty}
    out: list[FilamentSlot] = []
    for tool in sorted(filaments):
        fil = filaments[tool]
        # The resolved value is only a *tray* when it came from a real match; the
        # identity fallback is a tool index that happens to look like one.
        picked = (resolution.mapping[tool]
                  if tool < len(resolution.mapping) else None)
        out.append(FilamentSlot(
            tool=tool, label=_fil_label(fil), type=fil.get("type"),
            color=_norm_color(fil.get("color")), used_g=fil.get("used_g"),
            tray=picked if picked in loaded else None))
    return AmsPlan(out, options)


def resolve_slots(pf: PrintFile | None, plate: int,
                  slots: dict[int, int] | None,
                  trays: list[AMSTray] | None) -> dict[int, int]:
    """Check explicit tray choices against the plate and the printer (#54).

    Refused before any side effect, so a bad choice is a 4xx rather than a file
    already on the SD card. Everything here is about whether the *tray* can be
    named at all — it exists, it holds something, the plate uses that filament.
    Whether it holds the right material is a separate question, asked of the
    finished mapping by `material_conflicts` (#61), because a chosen tray and an
    auto-matched one can both be wrong and the answer must not depend on which.
    """
    if not slots:
        return {}
    filaments = _plate_filaments(pf, plate) if pf is not None else {}
    if not filaments:
        raise JobError("That plate has no filament information to map")
    by_tray = {_global_tray(t): t for t in (trays or [])}
    if not by_tray:
        raise JobError("The printer is not reporting any AMS trays right now")
    out: dict[int, int] = {}
    for tool, chosen in slots.items():
        if tool not in filaments:
            raise JobError(f"Plate {plate} does not use filament {tool + 1}")
        tray = by_tray.get(chosen)
        if tray is None:
            raise JobError(f"The printer has no AMS tray {chosen}")
        if tray.empty:
            raise JobError(f"AMS tray {tray_label(tray)} is empty")
        out[tool] = chosen
    return out


def material_conflicts(pf: PrintFile | None, plate: int, mapping: list[int],
                       trays: list[AMSTray] | None) -> list[str]:
    """Filaments the finished mapping would print out of the wrong material (#61).

    Asked of the resolved `ams_mapping`, not of how it was resolved, because
    every route to it can be wrong in the same way and only one of them was ever
    checked. Auto-matching disqualifies a mismatched tray (`_tray_score`), so it
    never lands here; the two that did are a tray named by hand, and — the one
    that actually ruined a print — the identity fallback taken when `force` waves
    past "not loaded in any AMS tray". Identity means tool 0 goes to tray A1
    whatever is in A1, so forcing an ABS-GF plate on a machine whose A1 held TPU
    printed it in TPU, and the only trace was a warning in the log.

    A conflict needs *both* sides to say something and to disagree. A tray that
    declares no material is not a conflict: a spool the AMS was never told about
    reports nothing, and printing from one is a thing people legitimately do
    (#61 asks for it explicitly). This refuses the case where the AMS positively
    says the slot holds something else.
    """
    if pf is None or not mapping:
        return []
    filaments = _plate_filaments(pf, plate)
    by_tray = {_global_tray(t): t for t in (trays or [])}
    out: list[str] = []
    for tool in sorted(filaments):
        if tool >= len(mapping):
            continue
        tray = by_tray.get(mapping[tool])
        if tray is None or tray.empty:
            continue
        want, got = _norm_type(filaments[tool].get("type")), _norm_type(tray.type)
        if want and got and want != got:
            out.append(f"filament {tool + 1} is {filaments[tool]['type']} but "
                       f"tray {tray_label(tray)} holds {tray.type}")
    return out


def ams_preflight(pf: PrintFile | None, plate: int,
                  status) -> list[str] | None:
    """Filament labels a queued job needs but that aren't loaded in any tray.

    Returns [] when everything matches, a list of labels when spools are
    missing, or None when the check doesn't apply (no file, printer offline, or
    no AMS state to match against). Drives the passive ⚠ badge on the queue and
    uses the same matcher as start_job, so the badge and the start-time block
    never disagree.
    """
    if pf is None or status is None or not status.online:
        return None
    res = _ams_mapping_for(pf, plate, status.ams)
    return [_fil_label(f) for f in res.unmatched]


def _requeue(db: Session, job: Job) -> bool:
    """Put a job that failed to start back in its queue, at the front (#F20).

    Not by restoring its old position: `_next_position` counts only QUEUED rows,
    so while this job sat in STARTING for the length of a blocking FTP upload,
    anything queued behind it was handed the very position it is about to
    reclaim. Two rows then shared one position, and since the page sorts on
    position alone it listed them in the opposite order to the one
    `queue_for_printer` resolves — so "Start next" started a different job from
    the one shown at the top.

    The front, rather than the back, because this job was next: a transfer that
    failed is a retry, not a loss of turn.

    Conditional on the row still being STARTING (#56): the upload it is undoing
    takes long enough for someone to cancel the print while it runs, and a plain
    write here would put a cancelled job back on the queue to be started again.
    False means the release was dropped because the row is already terminal —
    which is the outcome, not an error.
    """
    others = [j for j in queue_for_printer(db, job.printer_id) if j.id != job.id]
    if not _transition(db, job, QUEUED, expect=(STARTING,), position=0):
        logger.warning("job %s: not requeued — it is already %s", job.id,
                       job.status)
        return False
    for i, other in enumerate(others, start=1):
        other.position = i
    db.commit()
    return True


def start_job(db: Session, job: Job, force: bool = False,
              slots: dict[int, int] | None = None) -> Job:
    """Send a queued job to its printer.

    `slots` (#54) pins individual filaments to individual AMS trays for *this
    start*; everything left out is matched by type and colour as before. It is
    deliberately not stored on the job: which spool to run down is a judgement
    made in front of the machine at the moment of starting, and a queued "take
    this from A3" would still be pointing at A3 a week and three reloads later.

    Ordering (#55): everything that only *reads* runs first and is free to be
    stale, then the row is claimed QUEUED -> STARTING, and only then does
    anything happen that the outside world can see — the printer is touched, the
    file is pushed to its SD card, the start command goes out. The claim is the
    line between the two halves. Before it moved here the guards at the top of
    this function were separated from the write by the AMS resolution and a
    two-second recovery sleep, so a double-clicked Start ran both halves twice:
    two uploads, two `start_print`s, and two non-terminal rows on one printer
    for the monitor to disagree about.
    """
    if job.status != QUEUED:
        raise JobError(f"Job is '{job.status}', not queued")
    if job.printer_id is None:
        raise JobError("Job is in the general queue; assign it to a printer first")
    if active_job_for_printer(db, job.printer_id):
        raise JobError("Printer is busy with another job")

    printer = db.get(Printer, job.printer_id)
    pf = db.get(PrintFile, job.file_id)
    client = manager.get_client(job.printer_id)
    if client is None or not client.connected:
        raise JobError("Printer is not connected")

    status = manager.status(job.printer_id)

    # 0. Resolve the AMS mapping and block (before any side effects) if a
    #    filament isn't loaded in a tray -- unless the user forces it.
    if job.use_ams:
        trays = status.ams if status else None
        chosen = resolve_slots(pf, job.plate, slots, trays)
        resolution = _ams_mapping_for(pf, job.plate, trays, slots=chosen)
        if resolution.unmatched and not force:
            missing = [_fil_label(f) for f in resolution.unmatched]
            raise AmsMappingError(
                "Not loaded in any AMS tray: " + ", ".join(missing)
                + ". Load the filament (or matching material) and press Sync.",
                missing)
        ams_mapping = resolution.mapping
        # 0b. Whatever the mapping ended up being, it must not point a filament
        #     at a tray the AMS says holds something else (#61). Deliberately a
        #     plain JobError and deliberately *after* the force check: "not
        #     loaded anywhere" is a judgement call the operator gets to overrule,
        #     "that slot holds TPU and this is ABS-GF" is not one, and forcing
        #     past the first used to walk straight into the second.
        conflicts = material_conflicts(pf, job.plate, ams_mapping, trays)
        if conflicts:
            logger.warning("job %s: start refused, wrong material — %s", job.id,
                           "; ".join(conflicts))
            raise JobError(
                "Wrong material loaded: " + "; ".join(conflicts)
                + ". Load the filament the plate was sliced in, choose a tray "
                  "that holds it, or correct what the AMS thinks is in the slot.")
    else:
        # Nothing to choose from: this job prints off the external spool, and
        # `[255]` is the protocol's way of saying so (docs/bambu-lan-protocol.md).
        # Accepting slots here would be accepting an instruction we then drop.
        if slots:
            raise JobError("This job is set to print without the AMS, so there "
                           "is no tray to choose")
        ams_mapping = [255]

    # 1. Claim the job. Last thing before the first side effect, and the only
    #    guard that actually holds: the three checks at the top of this function
    #    (and `active_job_for_printer` in particular) are reads, and two starters
    #    can both pass a read. Whoever writes STARTING first owns the print;
    #    everyone else stops here having touched nothing.
    try:
        claimed = _transition(db, job, STARTING, expect=(QUEUED,))
    except IntegrityError:
        # uq_jobs_one_active_per_printer — a *different* job went active on this
        # printer between the busy check above and this write. Same answer the
        # busy check gives, arrived at by the constraint that cannot be stale.
        db.rollback()
        logger.warning("job %s: start refused, printer %s already has an active "
                       "job", job.id, job.printer_id)
        raise JobError("Printer is busy with another job")
    if not claimed:
        # Someone else started this same job. `job` has been refreshed, so the
        # message names what it actually is now.
        raise JobError(f"Job is '{job.status}', not queued")

    # 2. Clear a lingering FAILED/error state so the printer will accept the job.
    if status and (status.gcode_state or "").upper() == "FAILED":
        logger.info("job %s: printer in FAILED state, sending clean_print_error",
                    job.id)
        client.clean_print_error()
        sleep(2.0)

    # 3. Transfer the file to the SD card (blocking).
    try:
        ftp_upload(printer.ip_address, printer.access_code,
                   str(stored_path(pf)), job.remote_name)
    except Exception as exc:  # noqa: BLE001
        _requeue(db, job)     # revert so the user can retry
        raise JobError(f"File transfer failed: {exc}")

    # 4. Send the MQTT start command.
    #    Drop the previous print's progress from the cached snapshot first: it is
    #    delta-merged, so `mc_percent` still reads 100 from the print that just
    #    finished, and the JobMonitor treats 100 as completion (#F03). Before,
    #    not after, because the monitor sweeps every 3s and this job is about to
    #    become the printer's active one.
    client.forget_print_progress()
    logger.info("job %s: start_print file=%s plate=%s use_ams=%s ams_mapping=%s",
                job.id, job.remote_name, job.plate, job.use_ams, ams_mapping)
    ok = client.start_print(
        job.remote_name, plate=job.plate, use_ams=job.use_ams,
        ams_mapping=ams_mapping,
        subtask_name=(pf.original_filename or "job")[:60],
    )
    if not ok:
        _requeue(db, job)
        raise JobError("Printer rejected the start command")

    # 5. The row follows the machine. Still conditional on STARTING: the upload
    #    above is a blocking transfer of a whole 3mf, which is easily long enough
    #    for someone watching the machine to cancel — and writing PRINTING over
    #    that cancel would leave a row nobody can stop, tracking a print the
    #    operator believes they already stopped.
    if not _transition(db, job, PRINTING, expect=(STARTING,),
                       started_at=datetime.now(), seen_running=False):
        logger.warning("job %s: cancelled while it was starting — sending stop "
                       "to printer %s", job.id, job.printer_id)
        client.stop_print()
        raise JobError("The job was cancelled while it was being sent to the "
                       "printer; the printer has been told to stop")
    logger.info("job %s: started on printer %s (%s)", job.id, job.printer_id,
                job.remote_name)
    return job


def start_next(db: Session, printer_id: int, force: bool = False) -> Job:
    queue = queue_for_printer(db, printer_id)
    if not queue:
        raise JobError("Queue is empty")
    return start_job(db, queue[0], force=force)


def cancel_job(db: Session, job: Job) -> Job:
    """Stop a print and close its row out as CANCELLED.

    The two writers problem (#56) at its sharpest: this runs on a request
    thread, the JobMonitor concludes the same row from its sweep thread, and the
    interesting case is the operator hitting Cancel in the same few seconds the
    print finishes. The write below is therefore conditional — if the sweep got
    there first the print really did complete, and recording it CANCELLED would
    throw away the part credit for objects that are sitting on the plate.
    """
    # Imported here, not at module scope: jobs.monitor imports this module, so
    # the other direction can only be a late one.
    from jobs.monitor import monitor

    if job.status in TERMINAL_STATES:
        raise JobError("Job already finished")
    if job.status in ACTIVE_STATES:
        client = manager.get_client(job.printer_id)
        if client:
            if not client.stop_print():
                logger.warning("job %s: stop command was not accepted by printer "
                               "%s — cancelling the row anyway", job.id,
                               job.printer_id)
        # Tell the monitor this print is done with before the row stops being
        # active. A cancel happens on a request thread, so the sweep never
        # observes the transition — without this it finds a printer still
        # reporting RUNNING and no active job, and adopts the cancelled print
        # as a new "external" one that goes on to credit production (#F02).
        status = manager.status(job.printer_id)
        monitor.note_concluded(
            job.printer_id,
            (status.subtask_name if status else None) or job.remote_name)
    # Still before the row write, and still unconditional, even though the write
    # may now lose: telling the monitor a print concluded that concluded anyway
    # costs nothing, while doing it afterwards would reopen the #F02 window this
    # call exists to close.
    if not _transition(db, job, CANCELLED, expect=NON_TERMINAL_STATES,
                       ended_at=datetime.now()):
        logger.info("job %s: cancel arrived after it finished (%s) — the "
                    "outcome stands", job.id, job.status)
        raise JobError(f"That print already finished as '{job.status}'")
    return job


# --- externally-started prints (#22) ---
# Prints launched from Bambu Studio, Bambu Handy or the printer's touchscreen
# never pass through start_job, so nothing recorded them. The JobMonitor adopts
# them from telemetry and calls record_external_start, which writes the same
# kind of Job row a queue print produces — so the history table and every stats
# aggregate keep working off one table with no parallel bookkeeping.

# Extensions stripped when matching a printer-reported subtask_name against the
# file library. Bambu reports the task name, which may or may not carry them.
_PRINT_SUFFIXES = (".gcode.3mf", ".3mf", ".gcode")
# subtask_name is capped by the printer (and by start_job, which sends
# original_filename[:60]), so long filenames only ever match on their prefix.
_SUBTASK_MAX = 60


def _norm_print_name(name: str | None) -> str:
    """Normalize a print/file name for fuzzy matching: no extension, no case."""
    n = (name or "").strip().lower()
    for suffix in _PRINT_SUFFIXES:
        if n.endswith(suffix):
            n = n[: -len(suffix)]
            break
    return n.strip()


def match_file_by_name(db: Session, subtask_name: str | None) -> PrintFile | None:
    """Find the library file an externally-started print most likely came from.

    Matching is by normalized filename against verified files, newest upload
    first (a re-uploaded revision should win). Compared on the truncated form
    too, because the printer only reports the first ~60 characters. Returns None
    when nothing matches — the print is still logged, just without a part,
    filament figure or time estimate.
    """
    target = _norm_print_name(subtask_name)
    if not target:
        return None
    candidates = db.scalars(
        select(PrintFile).where(PrintFile.verified.is_(True))
        .order_by(PrintFile.uploaded_at.desc())
    )
    for pf in candidates:
        name = _norm_print_name(pf.original_filename)
        if name == target or name[:_SUBTASK_MAX] == target[:_SUBTASK_MAX]:
            return pf
    return None


def estimate_started_at(now: datetime, progress_pct: int | None,
                        remaining_min: int | None) -> datetime:
    """Back-date the start of a print we joined part-way through.

    We may adopt an external print at any point — it was already running when
    PrintMe (re)started, or it began between two 3s sweeps. Timing it from the
    moment we noticed would log a 5-hour print as 5 minutes, which makes the
    log book's print-time column worthless. Bambu reports percent complete and
    minutes remaining, so assume linear progress:

        elapsed = remaining * pct / (100 - pct)

    Falls back to `now` when there's nothing to extrapolate from (pct at 0 or
    100, no remaining estimate) or when the result is implausibly large.
    """
    if not progress_pct or progress_pct <= 0 or progress_pct >= 100:
        return now
    if remaining_min is None or remaining_min <= 0:
        return now
    elapsed_min = remaining_min * progress_pct / (100 - progress_pct)
    if elapsed_min <= 0 or elapsed_min > 60 * 24 * 7:   # >1 week: bad telemetry
        return now
    return now - timedelta(minutes=elapsed_min)


def record_external_start(db: Session, printer_id: int, status) -> Job | None:
    """Open a log entry for a print someone started outside PrintMe.

    Created already in PRINTING with seen_running=True (we only adopt a print
    the printer says is actually running), so the JobMonitor's normal
    success/failure detection closes it out exactly like a queue job.

    None means the printer already has an active job and this adoption would
    have been a duplicate — `_adopt_external` checks for that first, but its
    check is a read from the sweep's session and `start_job` claims its row from
    a request thread, so the two can cross. The partial unique index
    (#55, jobs.models) is what actually decides it; losing is normal and is not
    worth an exception out of a background sweep.
    """
    pf = match_file_by_name(db, status.subtask_name)
    started = estimate_started_at(datetime.now(), status.progress_pct,
                                  status.remaining_min)
    job = Job(
        printer_id=printer_id,
        file_id=pf.id if pf else None,
        part_id=pf.part_id if pf else None,
        plate=1,
        # An unmatched print is of an unknown thing, so it credits no parts —
        # it still counts toward the printer's time and filament totals.
        quantity=pf.quantity_per_print if pf else 0,
        use_ams=True,
        remote_name=(status.subtask_name or "Unknown print")[:255],
        source=SOURCE_EXTERNAL,
        status=PRINTING,
        position=0,
        seen_running=True,
        started_at=started,
    )
    db.add(job)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.info("printer %s: not adopting '%s' — it already has an active "
                    "job", printer_id, status.subtask_name)
        return None
    db.refresh(job)
    logger.info("printer %s: adopted external print '%s' as job %s (file %s)",
                printer_id, job.remote_name, job.id,
                pf.original_filename if pf else "unmatched")
    return job


def _reschedule(job: Job, printed_on: date | None,
                minutes: float | None) -> None:
    """Move a finished print to another day and/or give it another duration (#39).

    The row stores a started/ended pair, not a duration, so both edits land on
    the same two columns: the date moves `ended_at` to that day *keeping its
    time of day* (an observed print finished when it finished; only the day was
    wrong), and the duration backs `started_at` off from the end. A hand-logged
    print ends at midday by construction, so it simply stays there.
    """
    ended = job.ended_at
    if ended is None:
        # A terminal row with no end (an old adopted print, or one repaired by
        # hand) still has to land somewhere: midday of whatever day we know of.
        day = printed_on or (job.started_at or job.created_at).date()
        ended = datetime.combine(day, time(hour=MANUAL_END_HOUR))
    if printed_on is not None:
        ended = datetime.combine(printed_on, ended.time())
    if minutes is not None:
        job.started_at = ended - timedelta(minutes=minutes)
    elif job.started_at and job.ended_at:
        # Moving the day alone carries the duration with it. A row that never
        # had a start keeps not having one: "unknown" is not "zero minutes".
        job.started_at = ended - (job.ended_at - job.started_at)
    job.ended_at = ended


def update_log(db: Session, job: Job, filament_g: float | None = None,
               note: str | None = None, clear_filament: bool = False,
               material: str | None = None, part_id: int | None = None,
               part_name: str | None = None, clear_part: bool = False,
               quantity: int | None = None, printer_id: int | None = None,
               printed_on: date | None = None, minutes: float | None = None,
               status: str | None = None) -> Job:
    """Edit the log-book fields of a job (#22, #35, #39).

    Filament is the reason this exists: Bambu's LAN protocol never reports
    grams consumed, so an external print that matched no library file has no
    weight until someone types it in. `clear_filament` reverts to deriving the
    weight from the linked file. `material` is the same idea for the filament
    *type* on a hand-logged print (#31); "" clears it back to the part's files.

    Part and quantity (#35) are the same idea applied to *what was made*. An
    adopted external print that matched nothing is stored `part_id=NULL,
    quantity=0` on purpose — better no production than production of unknown
    objects — but the person who ran it does know what it was, and this is where
    they say so. They move together deliberately: a part with quantity 0 is
    classified and still counts nothing, which is the surprise this is meant to
    avoid, so filing a successful print bumps a zero quantity to 1 and un-filing
    one puts the quantity back to 0.

    Printer, date, duration and outcome (#39) complete the set: every column the
    log book shows is editable here, because a back-filled print is typed from
    memory and an adopted one can be logged against the wrong machine. What is
    *not* editable is what the print physically was — file, plate, AMS use, the
    name the printer reported, the source, the error code. Those are the record
    of what happened; editing them would make the row a different print.

    Only a finished print can be re-filed or rescheduled. A queued job takes its
    part from the file it will print, start_job would be the thing overwriting
    any edit made here, and a running print's clock belongs to the monitor.
    """
    if clear_filament:
        job.filament_g = None
    elif filament_g is not None:
        if filament_g < 0 or filament_g > 100_000:
            raise JobError("Filament must be between 0 and 100000 g")
        job.filament_g = filament_g
    if note is not None:
        job.note = note.strip() or None
    if material is not None:
        job.material = material.strip()[:40] or None

    refiling = clear_part or part_id is not None or (part_name or "").strip()
    rescheduling = printed_on is not None or minutes is not None
    if ((refiling or rescheduling or quantity is not None
         or printer_id is not None or status is not None)
            and job.status not in TERMINAL_STATES):
        raise JobError("Only a finished print can be edited like this")

    if printer_id is not None and printer_id != job.printer_id:
        if not db.get(Printer, printer_id):
            raise JobError("Printer not found")
        job.printer_id = printer_id
    if status is not None:
        if status not in TERMINAL_STATES:
            raise JobError("Outcome must be success, failed or cancelled")
        job.status = status
        # Demoting a success un-does what it produced: the objects came off a
        # plate that, as now recorded, never finished.
        if status != SUCCESS:
            job.quantity = 0
    if rescheduling:
        if printed_on is not None and printed_on > date.today():
            raise JobError("That date is in the future")
        if minutes is not None and (minutes < 0 or minutes > MAX_MANUAL_MINUTES):
            raise JobError("Print time must be between 0 and 30 days")
        _reschedule(job, printed_on, minutes)

    if quantity is not None:
        if quantity < 0 or quantity > MAX_MANUAL_QUANTITY:
            raise JobError(f"Quantity must be between 0 and {MAX_MANUAL_QUANTITY}")
        # A failed or cancelled print produced nothing, whatever was typed.
        job.quantity = quantity if job.status == SUCCESS else 0
    if refiling:
        if clear_part:
            job.part_id = None
            # Back to the pairing the adopter uses for a print it couldn't match
            # (#22): no part *and* no production, so the objects don't survive as
            # an anonymous number in the fleet total.
            job.quantity = 0
        else:
            filed_to = resolve_part(db, part_id, part_name).id
            # Only *newly* filing bumps the count, and only when no count was
            # given: the full editor (#39) re-sends the unchanged part on every
            # save, and a typed 0 has to survive that.
            newly_filed = filed_to != job.part_id
            job.part_id = filed_to
            if (newly_filed and quantity is None
                    and job.status == SUCCESS and not job.quantity):
                job.quantity = 1

    db.commit()
    db.refresh(job)
    return job


# --- hand-logged historical prints (#31) ---
# Prints that ran before PrintMe (or on a machine it wasn't watching) exist only
# in someone's memory or spreadsheet. They're entered as ordinary job rows with
# `source='manual'`, created already terminal, so the log book and every stats
# aggregate pick them up with no special-casing. Nothing observed these prints,
# so unlike a queue job their figures are whatever was entered — which is why
# they store filament/material on the row rather than leaning on a linked file.

# A back-fill entry stands for one plate run of `quantity` objects. Bounds are
# sanity guards on typed-in numbers, not real limits.
MAX_MANUAL_QUANTITY = 10_000
MAX_MANUAL_MINUTES = 60 * 24 * 30       # a month of wall clock
# Recorded mid-day so a print long enough to straddle midnight still lands in
# the bucket for the day it was entered against (reports bucket by ended_at).
MANUAL_END_HOUR = 12


class PartGuess(NamedTuple):
    """Figures suggested for a hand-logged print of a part, from its newest
    verified file. All fields are None when the part has no such file."""
    filament_g: float | None
    minutes: float | None
    material: str | None
    source_file: str | None


def newest_verified_file(db: Session, part_id: int) -> PrintFile | None:
    return db.scalar(
        select(PrintFile)
        .where(PrintFile.part_id == part_id, PrintFile.verified.is_(True))
        .order_by(PrintFile.uploaded_at.desc(), PrintFile.id.desc())
    )


def guess_for_part(db: Session, part_id: int, quantity: int = 1) -> PartGuess:
    """Suggest filament / print time / material for a past print of this part.

    The part's newest verified file knows what one plate run costs, so the guess
    is that figure scaled by how many objects are being logged against the
    plate's own object count: 40 clips off a 4-up plate is ten plate runs' worth
    of filament and time. It is only ever a *starting* number — the caller can
    override every field, and both the API and the form show it as editable.

    Both halves of that ratio have to be the *same* plate. `quantity_per_print`
    is the selected plate's object count, so the cost scaled by it is the
    selected plate's cost — not `total_weight_g`/`total_time_s`, which sum every
    plate in the export and were roughly doubling the prefill on a two-plate
    file. Left untouched, which is the whole point of a prefill, that number
    went into the stats.

    Lives here rather than in the page's JavaScript so the prefill the user sees
    and the fallback the API applies can never disagree.
    """
    pf = newest_verified_file(db, part_id)
    if pf is None:
        return PartGuess(None, None, None, None)
    per_run = max(1, pf.quantity_per_print or 1)
    runs = max(1, quantity) / per_run
    grams = round((pf.plate_weight_g or 0.0) * runs, 1) or None
    minutes = round((pf.plate_time_s or 0) / 60 * runs, 1) or None
    mats = pf.materials
    return PartGuess(grams, minutes, mats[0] if mats else None,
                     pf.original_filename)


def resolve_part(db: Session, part_id: int | None,
                 part_name: str | None) -> Part:
    """The part a hand-logged print credits, creating it if it's new (#31).

    A back-fill is exactly when the part may not be in the library yet — the
    3mf was never uploaded — so a name with no match creates the part. The
    lookup is the shared case-insensitive one, so "tray clip" can never become a
    second part next to "Tray clip" and split the produced total.
    """
    if part_id is not None:
        part = db.get(Part, part_id)
        if not part:
            raise JobError("Part not found")
        return part
    name = (part_name or "").strip()
    if not name:
        raise JobError("Pick a part or give a name for a new one")
    if len(name) > 120:
        raise JobError("Part name is too long (120 characters max)")
    existing = files_service.get_part_by_name(db, name)
    if existing:
        return existing
    try:
        return files_service.create_part(db, PartCreate(name=name))
    except files_service.PartError as exc:
        # create_part re-checks the name it is about to store. Reaching this
        # means the lookup above and that check disagreed — a race, or a legacy
        # row whose stored name predates normalisation. Either way it is a 4xx
        # for the caller, not a traceback.
        raise JobError(str(exc))


def record_manual_print(db: Session, printer_id: int, printed_on: date,
                        quantity: int, part_id: int | None = None,
                        part_name: str | None = None,
                        filament_g: float | None = None,
                        minutes: float | None = None,
                        material: str | None = None,
                        status: str = SUCCESS,
                        note: str | None = None) -> Job:
    """Write a log-book row for a print that already happened (#31).

    Anything left as None for filament / time / material falls back to
    `guess_for_part`, so a caller that only knows "40 of these on P1 in June"
    still gets usable figures. The date is stored as a real
    started_at/ended_at pair (end at midday, start backed off by the duration)
    because that is what stats and the windowed reports aggregate on.
    """
    printer = db.get(Printer, printer_id)
    if not printer:
        raise JobError("Printer not found")
    if status not in (SUCCESS, FAILED):
        raise JobError("A past print is logged as 'success' or 'failed'")
    if quantity < 0 or quantity > MAX_MANUAL_QUANTITY:
        raise JobError(f"Quantity must be between 0 and {MAX_MANUAL_QUANTITY}")
    if printed_on > date.today():
        raise JobError("That date is in the future")
    if filament_g is not None and (filament_g < 0 or filament_g > 100_000):
        raise JobError("Filament must be between 0 and 100000 g")
    if minutes is not None and (minutes < 0 or minutes > MAX_MANUAL_MINUTES):
        raise JobError("Print time must be between 0 and 30 days")

    part = resolve_part(db, part_id, part_name)
    guess = guess_for_part(db, part.id, quantity)
    if filament_g is None:
        filament_g = guess.filament_g
    if minutes is None:
        minutes = guess.minutes
    if material is None:
        material = guess.material

    ended = datetime.combine(printed_on, time(hour=MANUAL_END_HOUR))
    started = ended - timedelta(minutes=minutes or 0)
    job = Job(
        printer_id=printer_id,
        # No file link: the revision that actually ran may not be in the library
        # (and may never have been), so the figures live on the row itself.
        file_id=None,
        part_id=part.id,
        plate=1,
        # A failed print produced nothing, whatever was typed in the box.
        quantity=quantity if status == SUCCESS else 0,
        use_ams=False,
        remote_name=part.name[:255],
        source=SOURCE_MANUAL,
        status=status,
        position=0,
        seen_running=False,
        filament_g=filament_g,
        material=(material or "").strip()[:40] or None,
        note=(note or "").strip() or None,
        started_at=started,
        ended_at=ended,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    logger.info("logged past print as job %s: part=%s printer=%s qty=%s on %s",
                job.id, part.name, printer_id, job.quantity, printed_on)
    return job


# --- completion (called by JobMonitor) ---
# Both of these are conditional on the row not having finished already (#56).
# The sweep decides an outcome from telemetry it read up to three seconds ago,
# and in that window the print can have been cancelled from the Jobs page. An
# unconditional write there recorded production for a print somebody stopped —
# and left no trace that it had overwritten anything. Losing is logged, not
# raised: nothing in the monitor loop can act on it, and it is not an error.
def mark_success(db: Session, job: Job) -> bool:
    if not _transition(db, job, SUCCESS, expect=NON_TERMINAL_STATES,
                       ended_at=datetime.now()):
        logger.info("job %s: completion ignored, already %s", job.id, job.status)
        return False
    logger.info("job %s: SUCCESS (+%s to part %s)", job.id, job.quantity, job.part_id)
    return True


def mark_failed(db: Session, job: Job, error_code: str | None) -> bool:
    if not _transition(db, job, FAILED, expect=NON_TERMINAL_STATES,
                       error_code=error_code, ended_at=datetime.now()):
        logger.info("job %s: failure ignored, already %s", job.id, job.status)
        return False
    logger.info("job %s: FAILED (error %s)", job.id, error_code)
    return True
