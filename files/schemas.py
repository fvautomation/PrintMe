from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class FolderCreate(BaseModel):
    name: str
    parent_id: int | None = None


class FolderUpdate(BaseModel):
    name: str | None = None
    parent_id: int | None = None


class FolderRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    parent_id: int | None


class PartCreate(BaseModel):
    name: str
    number: str | None = None
    description: str | None = None
    folder_id: int | None = None


class PartUpdate(BaseModel):
    name: str | None = None
    number: str | None = None
    description: str | None = None
    folder_id: int | None = None


class PartRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    number: str | None
    description: str | None
    # NULL = unfiled. Folders are organisation only; nothing derives from them.
    folder_id: int | None = None
    # Derived from the part's files' slice data, not stored. Empty until a
    # verified file is assigned to the part.
    materials: list[str] = []
    # True when a verified revision exists, so this part can be queued as-is.
    # The request form leads with these (templates/requests.html).
    printable: bool = False


class FileRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    part_id: int | None
    original_filename: str
    sha256: str
    size_bytes: int
    uploaded_at: datetime
    verified: bool
    verify_error: str | None
    plate_count: int
    total_objects: int
    total_weight_g: float
    total_time_s: int
    printer_model_id: str | None
    selected_plate: int
    quantity_per_print: int
    # Filament types on the selected plate, read back from the 3mf.
    materials: list[str] = []
    # What ONE run of the selected plate costs (#44/#48) — `total_*` above are
    # sums over every plate in the export, which no single print ever is.
    plate_time_s: int | None = None
    plate_weight_g: float | None = None
    plate_objects: int | None = None
    # Objects per plate index (#59), for the add-to-queue dialog: Plate is a
    # free number input, so the quantity beside it has to follow what is typed
    # there rather than staying on the selected plate's count. Absent plates
    # mean "not parsed", not "zero objects".
    objects_by_plate: dict[int, int] = {}


class FileUpdate(BaseModel):
    part_id: int | None = None
    original_filename: str | None = None
    selected_plate: int | None = None
    quantity_per_print: int | None = None


class TransferRequest(BaseModel):
    printer_id: int
