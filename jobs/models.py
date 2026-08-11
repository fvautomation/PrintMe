from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from core.database import Base

# Status lifecycle:
#   queued -> starting -> printing -> success | failed | cancelled
QUEUED = "queued"
STARTING = "starting"
PRINTING = "printing"
SUCCESS = "success"
FAILED = "failed"
CANCELLED = "cancelled"

ACTIVE_STATES = (STARTING, PRINTING)
TERMINAL_STATES = (SUCCESS, FAILED, CANCELLED)
# Everything a job can still be moved *out of*. The `expect` set for every
# terminal transition (jobs.service._transition), so a write that arrives after
# the row already finished is a no-op instead of an overwrite (#56).
NON_TERMINAL_STATES = (QUEUED, STARTING, PRINTING)

# Rendered into the partial index's WHERE clause below. Derived from
# ACTIVE_STATES rather than typed out again so the index can never drift from
# the constant the Python guards test against.
_ACTIVE_SQL = ", ".join(f"'{s}'" for s in ACTIVE_STATES)

# How the print got started (#22).
#   queue    — PrintMe uploaded + started it from a queue (start_job).
#   external — someone started it on the printer itself / Bambu Studio / Handy,
#              and the JobMonitor adopted it from telemetry so the log book and
#              stats still see it. Never has a queue position and is created
#              already in PRINTING.
#   manual   — a print from before PrintMe (or from a machine it wasn't watching)
#              typed into the log book after the fact (#31). Created already
#              terminal: nothing observed it, so its figures are what the user
#              entered, not telemetry.
SOURCE_QUEUE = "queue"
SOURCE_EXTERNAL = "external"
SOURCE_MANUAL = "manual"


class Job(Base):
    __tablename__ = "jobs"

    # One printer prints one thing at a time, so at most one of its jobs may be
    # non-terminal-and-started (#55). The compare-and-set in
    # jobs.service._transition stops *one job* being started twice; only a
    # constraint over the printer stops *two different jobs* being started on
    # one machine, because both starters read the busy check before either
    # wrote and both were legitimately told the printer was free.
    #
    # Partial (SQLite supports it): terminal rows are history and a printer
    # accumulates thousands of them. printer_id NULL is exempt by construction —
    # SQLite treats NULLs as distinct in a unique index — which is right, since
    # a NULL here means the general backlog (never active) or a history row
    # whose printer was deleted.
    __table_args__ = (
        Index("uq_jobs_one_active_per_printer", "printer_id", unique=True,
              sqlite_where=text(f"status IN ({_ACTIVE_SQL})")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # NULL printer_id => either a job in the general backlog (unassigned, #13)
    # or a history row whose printer was later deleted.
    # RESTRICT, not CASCADE: cascading here silently deleted a retired printer's
    # whole print history (and its parts-produced totals). delete_printer clears
    # these references first, same contract as delete_file.
    printer_id: Mapped[int | None] = mapped_column(
        ForeignKey("printers.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    # Nullable so a file can be deleted while its terminal jobs stay as the
    # audit log (their file_id is cleared, part_id/quantity keep stats intact).
    # RESTRICT stays as a safety net — delete_file clears references first (#17).
    file_id: Mapped[int | None] = mapped_column(
        ForeignKey("print_files.id", ondelete="RESTRICT"), nullable=True
    )
    # Denormalized at creation so stats stay stable even if the file/part changes.
    part_id: Mapped[int | None] = mapped_column(
        ForeignKey("parts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # The request this print was approved for, when it came from one (#F29).
    # Approving used to record the decision only as prose on the request row, so
    # nothing tied the queue items back to it: you could not tell which prints
    # filled which request, and deleting the request dropped the note while its
    # jobs stayed queued. SET NULL, not CASCADE — the print still happened and
    # its production still counts once the paperwork is gone.
    request_id: Mapped[int | None] = mapped_column(
        ForeignKey("part_requests.id", ondelete="SET NULL"), nullable=True,
        index=True
    )

    plate: Mapped[int] = mapped_column(Integer, default=1)
    quantity: Mapped[int] = mapped_column(Integer, default=1)  # credited on success
    use_ams: Mapped[bool] = mapped_column(Boolean, default=True)
    # For a queue job: the filename uploaded to the printer. For an adopted
    # external print: the printer's reported subtask_name (#22).
    remote_name: Mapped[str] = mapped_column(String(255))
    source: Mapped[str] = mapped_column(String(16), default=SOURCE_QUEUE,
                                        server_default=SOURCE_QUEUE, index=True)
    # Filament override in grams. NULL => derive from the linked file's parsed
    # 3mf metadata (the normal case). Set by hand for external prints we could
    # not match to a library file — Bambu's LAN MQTT never reports grams used.
    filament_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Filament type recorded by hand ("PLA", "ASA") for a print with no linked
    # file to read it out of — a back-filled historical print of a part whose
    # 3mf was never uploaded (#31). NULL => derive from the part's files.
    material: Mapped[str | None] = mapped_column(String(40), nullable=True)

    status: Mapped[str] = mapped_column(String(20), default=QUEUED, index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)  # queue order
    seen_running: Mapped[bool] = mapped_column(Boolean, default=False)
    error_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


def effective_filament_g(job: Job, print_file) -> float:
    """Grams of filament to credit this job.

    One rule, used by both stats and the API so they can never disagree: an
    explicit per-job override wins, otherwise fall back to the parsed weight of
    *the plate this job ran*, otherwise nothing is known (0.0). `print_file` may
    be None — the file was deleted (#17), or an external print matched nothing.

    The plate, not the file's totals: `total_weight_g` is the sum over every
    plate in the export, so a job that ran one plate of a two-plate project was
    being credited with the filament of both. That made the same row show an
    estimate of 20 g beside a usage of 75.5 g, and inflated every filament
    figure on Stats, Reports and the CSV.
    """
    if job.filament_g is not None:
        return job.filament_g
    if print_file is not None:
        return print_file.weight_for_plate(job.plate) or 0.0
    return 0.0
