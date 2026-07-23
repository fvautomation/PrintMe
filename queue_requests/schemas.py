from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class RequestCreate(BaseModel):
    part_id: int | None = None
    part_text: str | None = None       # free-text used when no part is picked
    quantity: int = 1
    note: str | None = None


class ApproveRequest(BaseModel):
    file_id: int                       # the verified file to actually print
    printer_id: int | None = None      # None => general backlog
    copies: int | None = None          # defaults to the request's quantity
    note: str | None = None


class RejectRequest(BaseModel):
    note: str | None = None


class RequestRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    requester_id: int | None
    part_id: int | None
    part_text: str | None
    quantity: int
    note: str | None
    status: str
    decision_note: str | None
    created_at: datetime
    decided_at: datetime | None
    # Enriched labels (filled by the router).
    requester_name: str | None = None
    part_name: str | None = None
    decided_by_name: str | None = None
    # A readable "what was requested" string for the UI.
    label: str | None = None
