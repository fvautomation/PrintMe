from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict


class JobCreate(BaseModel):
    # None => queue into the general backlog (unassigned), see #13.
    printer_id: int | None = None
    file_id: int
    plate: int | None = None          # defaults to the file's selected_plate
    quantity: int | None = None       # defaults to the file's quantity_per_print
    use_ams: bool = True
    copies: int = 1                   # bulk add: queue N identical jobs (#16)


class ManualPrintCreate(BaseModel):
    """A print that already happened, typed into the log book (#31).

    Filament / time / material may be omitted: the server fills them from the
    part's newest verified file (the same guess the form prefills), so the
    minimum entry is "this part, this many, this printer, this day".
    """
    printer_id: int
    printed_on: date
    quantity: int = 1
    # Exactly one of these identifies the part. A `part_name` with no match
    # creates the part — a back-filled print is often of something whose 3mf was
    # never uploaded.
    part_id: int | None = None
    part_name: str | None = None
    filament_g: float | None = None
    minutes: float | None = None       # wall-clock print time
    material: str | None = None        # "PLA", "ASA" — free text, no file to read
    status: str = "success"            # 'success' or 'failed'
    note: str | None = None


class PartGuessRead(BaseModel):
    """Suggested figures for a past print of a part, from its newest file."""
    filament_g: float | None = None
    minutes: float | None = None
    material: str | None = None
    # Which file the numbers came from, so the form can say where they're from.
    source_file: str | None = None


class JobRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    printer_id: int | None
    file_id: int | None          # NULL after the source file is deleted (#17)
    part_id: int | None
    # The request this print was approved to fill, if any (#F29).
    request_id: int | None = None
    plate: int
    quantity: int
    use_ams: bool
    remote_name: str
    status: str
    position: int
    # 'queue' (PrintMe started it), 'external' (adopted from telemetry, #22) or
    # 'manual' (a past print entered by hand, #31).
    source: str
    # Per-job filament override in grams; None => derived from the file.
    filament_g: float | None
    # Filament type recorded by hand (#31); None => derived from the part's files.
    material: str | None = None
    error_code: str | None
    note: str | None
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    # Enriched labels for the UI (filled by the router).
    printer_name: str | None = None
    file_name: str | None = None
    part_name: str | None = None
    # Grams actually credited to stats for this job (override, else the file's
    # parsed weight). None when nothing is known — the log row needs filling in.
    filament_used_g: float | None = None
    # Filament type to display: hand-entered, else the file's, else the part's.
    material_label: str | None = None
    # Every filament type the job's own plate uses (#44) — a queue row has to say
    # what needs loading, and a multi-material plate needs more than one name.
    materials: list[str] = []
    # The slicer's prediction for one run of this job's plate, in seconds (#44):
    # how long this print will take, which is what the queue is ordered on. None
    # when nothing was parsed (unverified file) or the file is gone.
    estimated_time_s: int | None = None
    # Grams the slicer expects that plate to use. Not the log-book figure —
    # `filament_used_g` is what a finished print is credited with.
    estimated_filament_g: float | None = None
    # Wall-clock seconds the print ran, once it has finished.
    duration_s: int | None = None
    # Filaments this queued job needs that aren't loaded in any AMS tray.
    # None = not checked (not queued, offline, or no AMS state); [] = all good.
    ams_missing: list[str] | None = None


class ReorderRequest(BaseModel):
    # Ordered list of job ids representing the new order of one queue — a
    # printer's, or the general one (#53). Ids not in that queue are ignored.
    job_ids: list[int]


class StartRequest(BaseModel):
    """Which AMS tray each filament comes from, for this start only (#54).

    Keyed by tool index — the sliced filament `id` minus 1, the same index
    `ams_mapping` is built on — with the global tray (unit x 4 + slot) as the
    value. Anything omitted is resolved by matching material and colour against
    the printer's live AMS state, exactly as before, so an empty body is the
    old behaviour.

    Not persisted on the job. "Take this one from A3" is a judgement about the
    spools in the machine right now, and a queued job carrying it would still be
    pointing at A3 after the next three reloads.
    """
    slots: dict[int, int] | None = None


class AssignRequest(BaseModel):
    # Which queue the job should sit in (#13, #43). A printer id pulls it onto
    # that printer — from the backlog or straight off another printer — and
    # `null` sends it back to the general queue. Required rather than defaulted:
    # "move this job" with no destination is a client bug, and defaulting it to
    # None would quietly answer that bug by emptying a printer's queue.
    printer_id: int | None


class JobLogUpdate(BaseModel):
    """Log-book edits to a recorded print (#22, #35, #39).

    Bambu's LAN protocol never reports grams consumed, so an external print
    that matched no library file has no weight until it's entered by hand.
    `clear_filament` drops the override and goes back to the file's figure.

    Every field is optional and only what is sent is touched, so the same model
    serves a one-cell tweak and the full row editor.
    """
    filament_g: float | None = None
    note: str | None = None
    clear_filament: bool = False
    # Filament type for a hand-logged print (#31); "" clears it.
    material: str | None = None
    # Which part this finished print made (#35). A print adopted from telemetry
    # that matched no library file arrives with no part at all, so it shows up
    # as machine time and nothing else; this is how it gets classified after the
    # fact. Exactly as on the back-fill form, a `part_name` with no match creates
    # the part, and `clear_part` un-files it again.
    part_id: int | None = None
    part_name: str | None = None
    clear_part: bool = False
    # Objects the print produced, credited to the part on success. Sent with the
    # part because filing a print that still says "0 objects" would classify it
    # without making it count for anything.
    quantity: int | None = None
    # The rest of the row (#39). A hand-logged print is typed from memory and an
    # adopted one can land on the wrong machine, so which printer, which day, how
    # long it ran and how it ended are all correctable after the fact.
    printer_id: int | None = None
    printed_on: date | None = None     # moves ended_at to this day, keeping the time
    minutes: float | None = None       # wall-clock print time; backs started_at off
    status: str | None = None          # 'success', 'failed' or 'cancelled'
