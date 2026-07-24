from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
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


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    # NULL printer_id => job sits in the general backlog (unassigned) until it's
    # assigned to a specific printer's queue (#13).
    printer_id: Mapped[int | None] = mapped_column(
        ForeignKey("printers.id", ondelete="CASCADE"), nullable=True, index=True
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

    plate: Mapped[int] = mapped_column(Integer, default=1)
    quantity: Mapped[int] = mapped_column(Integer, default=1)  # credited on success
    use_ams: Mapped[bool] = mapped_column(Boolean, default=True)
    remote_name: Mapped[str] = mapped_column(String(255))

    status: Mapped[str] = mapped_column(String(20), default=QUEUED, index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)  # queue order
    seen_running: Mapped[bool] = mapped_column(Boolean, default=False)
    error_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
