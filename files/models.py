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

    def _for_plate(self, plate: int, field: str, total):
        """One plate's slice figure, or the file total when that IS the figure.

        `total_*` is the sum over every plate in the export, which is not what
        printing this file costs: a two-plate project prints one plate per job.
        Anything asking what a single run costs — an estimate on the queue, or
        the figure a finished print is credited with — comes through here.

        When the plate carries no figure of its own (an unverified file, a plate
        index typed in by hand, an export parsed before this detail was stored)
        the file total stands in *only* on a single-plate file, where it is the
        same number by definition. On a multi-plate file the total is the sum of
        the other plates too — which is exactly how one plate came to be
        credited with all of them — so the answer there is None, "unknown",
        rather than a figure wrong by a factor of the plate count.
        """
        target = plate_of(self._plates, plate)
        if target is not None and target.get(field):
            return target[field]
        return (total or None) if (self.plate_count or 0) <= 1 else None

    def time_for_plate(self, plate: int) -> int | None:
        """Slice estimate for one run of `plate` (#44/#48)."""
        return self._for_plate(plate, "prediction_s", self.total_time_s)

    def weight_for_plate(self, plate: int) -> float | None:
        """Filament one run of `plate` uses. See `time_for_plate`."""
        return self._for_plate(plate, "weight_g", self.total_weight_g)

    @property
    def plate_time_s(self) -> int | None:
        """What one run of the *selected* plate takes."""
        return self.time_for_plate(self.selected_plate)

    @property
    def plate_weight_g(self) -> float | None:
        """Filament one run of the selected plate uses."""
        return self.weight_for_plate(self.selected_plate)

    @property
    def plate_objects(self) -> int | None:
        """Objects on one run of the selected plate.

        `total_objects` sums every plate, so on a two-plate file it reads as
        though one queue action makes twice what it makes. This is the number
        `quantity_per_print` is seeded from — but that one is editable, so it
        answers "what do we credit", not "what is on the plate".
        """
        return self._for_plate(self.selected_plate, "object_count",
                               self.total_objects)

    def objects_for_plate(self, plate: int) -> int | None:
        """Objects on one run of `plate` (#59). See `time_for_plate`.

        The per-plate answer `quantity_per_print` only ever gave for the
        *selected* plate. Queueing plate 2 of a project credited plate 1's
        object count, because that is the only count the file row carries — so
        a job that made 2 was recorded as making 8, or the other way round, and
        the part total was wrong by the difference every time it ran.
        """
        return self._for_plate(plate, "object_count", self.total_objects)

    @property
    def objects_by_plate(self) -> dict[int, int]:
        """Object count per plate index, for a UI that lets the plate be typed.

        Only plates that actually declare a count appear, so a caller can tell
        "this plate makes 4" from "nothing was parsed for that plate" — which is
        the difference between resyncing a quantity field and leaving it alone.
        """
        return {p["index"]: int(p["object_count"]) for p in self._plates
                if p.get("index") is not None and p.get("object_count")}

    @property
    def plate_indexes(self) -> list[int]:
        """Plate numbers this file exports, or [] when nothing was parsed (#F16).

        Empty means "we don't know", NOT "no plates": an unverified file, or one
        stored before the plate detail was parsed out. Callers validating a plate
        number have to treat those two apart — refusing every plate on a file
        whose plates were never recorded would make it unqueueable.
        """
        return [p["index"] for p in self._plates if p.get("index") is not None]
