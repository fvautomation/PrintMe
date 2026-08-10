from __future__ import annotations

import json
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
from files.threemf import materials_of, plate_of


class PartFolder(Base):
    """A folder in the parts tree. Organisation only — nothing derives from it.

    Folders group *parts*, not files: a part lives in at most one folder and its
    file revisions are shown under it, so there is one tree rather than two that
    could disagree about where a revision belongs. `parent_id` is a self-FK, so
    the tree nests to any depth; `files.service` refuses a move that would make a
    folder its own ancestor.
    """
    __tablename__ = "part_folders"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    # SET NULL rather than CASCADE: deleting a folder must never delete parts.
    # `service.delete_folder` re-parents children explicitly before the delete,
    # so this is only a backstop.
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("part_folders.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    parent: Mapped["PartFolder | None"] = relationship(
        back_populates="children", remote_side="PartFolder.id")
    children: Mapped[list["PartFolder"]] = relationship(back_populates="parent")
    parts: Mapped[list["Part"]] = relationship(back_populates="folder")


class Part(Base):
    """A unique physical part. Files (revisions) and job stats aggregate here."""
    __tablename__ = "parts"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    number: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # NULL = unfiled (shown at the root of the tree). Clearing a folder must not
    # take its parts with it, hence SET NULL.
    folder_id: Mapped[int | None] = mapped_column(
        ForeignKey("part_folders.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    files: Mapped[list["PrintFile"]] = relationship(back_populates="part")
    folder: Mapped["PartFolder | None"] = relationship(back_populates="parts")

    @property
    def printable(self) -> bool:
        """True when a verified revision exists, i.e. this part can be queued now.

        The request form sorts on it (templates/requests.html): "we've printed
        this before, pick it and staff click approve" is a different offer from
        "this part exists but nobody has sliced it yet", and a requester can't
        see the file library to tell them apart. Lazy-loads `files` — see
        `materials`.
        """
        return any(pf.verified for pf in self.files)

    @property
    def materials(self) -> list[str]:
        """What this part is printed in, derived from its files' slice data.

        Not a stored column: the material is already in every .gcode.3mf, and a
        hand-typed one would silently go stale the day a revision is re-sliced in
        something else. Newest revision first, so the current material leads if
        older revisions used a different filament. Lazy-loads `files` — callers
        that read this for many parts should eager-load (see
        `files.service.list_parts`)."""
        out: list[str] = []
        for pf in sorted(self.files, key=lambda f: f.id or 0, reverse=True):
            for mat in pf.materials:
                if mat not in out:
                    out.append(mat)
        return out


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

    @property
    def _plates(self) -> list[dict]:
        if not self.plates_json:
            return []
        try:
            return json.loads(self.plates_json)
        except ValueError:
            return []

    @property
    def materials(self) -> list[str]:
        """Filament types the selected plate prints in. Empty for an unverified
        file (nothing was parsed out of it)."""
        return materials_of(self._plates, self.selected_plate)

    @property
    def plate_time_s(self) -> int | None:
        """Slice estimate for one run of the *selected* plate (#44/#48).

        `total_time_s` is the sum over every plate in the export, which is not
        what queueing this file costs: a two-plate project prints one plate per
        job. Anything deciding how much machine time a queue or an approval will
        take reads this, not the total. None when nothing was parsed.
        """
        plate = plate_of(self._plates, self.selected_plate)
        return (plate.get("prediction_s") or None) if plate else None

    @property
    def plate_weight_g(self) -> float | None:
        """Filament one run of the selected plate uses. See `plate_time_s`."""
        plate = plate_of(self._plates, self.selected_plate)
        return (plate.get("weight_g") or None) if plate else None
