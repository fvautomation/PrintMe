from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class JobCreate(BaseModel):
    # None => queue into the general backlog (unassigned), see #13.
    printer_id: int | None = None
    file_id: int
    plate: int | None = None          # defaults to the file's selected_plate
    quantity: int | None = None       # defaults to the file's quantity_per_print
    use_ams: bool = True
    copies: int = 1                   # bulk add: queue N identical jobs (#16)


class JobRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    printer_id: int | None
    file_id: int | None          # NULL after the source file is deleted (#17)
    part_id: int | None
    plate: int
    quantity: int
    use_ams: bool
    remote_name: str
    status: str
    position: int
    error_code: str | None
    note: str | None
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    # Enriched labels for the UI (filled by the router).
    printer_name: str | None = None
    file_name: str | None = None
    part_name: str | None = None
    # Filaments this queued job needs that aren't loaded in any AMS tray.
    # None = not checked (not queued, offline, or no AMS state); [] = all good.
    ams_missing: list[str] | None = None


class ReorderRequest(BaseModel):
    # Ordered list of job ids representing the new queue order for one printer.
    job_ids: list[int]


class AssignRequest(BaseModel):
    # Pull a backlog job into this printer's queue (#13).
    printer_id: int
