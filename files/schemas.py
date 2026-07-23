from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class PartCreate(BaseModel):
    name: str
    number: str | None = None
    description: str | None = None


class PartUpdate(BaseModel):
    name: str | None = None
    number: str | None = None
    description: str | None = None


class PartRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    number: str | None
    description: str | None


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


class FileUpdate(BaseModel):
    part_id: int | None = None
    original_filename: str | None = None
    selected_plate: int | None = None
    quantity_per_print: int | None = None


class TransferRequest(BaseModel):
    printer_id: int
