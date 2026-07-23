from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from core.database import Base


class Part(Base):
    """A unique physical part. Files (revisions) and job stats aggregate here."""
    __tablename__ = "parts"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    number: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    files: Mapped[list["PrintFile"]] = relationship(back_populates="part")


class PrintFile(Base):
    """An uploaded, verified .gcode.3mf. Belongs to at most one Part."""
    __tablename__ = "print_files"

    id: Mapped[int] = mapped_column(primary_key=True)
    part_id: Mapped[int | None] = mapped_column(
        ForeignKey("parts.id", ondelete="SET NULL"), nullable=True, index=True
    )

    original_filename: Mapped[str] = mapped_column(String(255))
    stored_name: Mapped[str] = mapped_column(String(255), unique=True)  # uuid on disk
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    size_bytes: Mapped[int] = mapped_column(Integer)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    # Verification / parsed metadata
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    verify_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    plate_count: Mapped[int] = mapped_column(Integer, default=0)
    total_objects: Mapped[int] = mapped_column(Integer, default=0)
    total_weight_g: Mapped[float] = mapped_column(Float, default=0.0)
    total_time_s: Mapped[int] = mapped_column(Integer, default=0)
    printer_model_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # Full parsed plate/filament detail (list[dict]) for the detail view.
    plates_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Print defaults
    selected_plate: Mapped[int] = mapped_column(Integer, default=1)
    # Quantity added to the Part total per successful print. Defaults to the
    # selected plate's object count; editable.
    quantity_per_print: Mapped[int] = mapped_column(Integer, default=1)

    part: Mapped["Part | None"] = relationship(back_populates="files")
