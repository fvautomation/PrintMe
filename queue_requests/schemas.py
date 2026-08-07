from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


class RequestCreate(BaseModel):
    part_id: int | None = None
    part_text: str | None = None       # free-text used when no part is picked
    quantity: int = 1                  # parts wanted, not prints (#42)
    note: str | None = None


class ApproveRequest(BaseModel):
    file_id: int                       # the verified file to actually print
    printer_id: int | None = None      # None => general backlog
    # Plate runs to queue. None => derived from the request's part count and the
    # file's parts-per-plate, rounded per `rounding` (#42).
    copies: int | None = None
    # Which way to round when the part count doesn't fill whole plates: "up"
    # leaves spares, "down" comes up short. Ignored when `copies` is given.
    rounding: Literal["up", "down"] = "up"
    note: str | None = None


class RejectRequest(BaseModel):
    note: str | None = None


class AttachmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    original_filename: str
    size_bytes: int
    uploaded_at: datetime
    # "step" / "stl" / "3mf project" — derived from the name, see the model.
    kind: str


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
    # Design files the requester attached. Empty for a pick-a-part request.
    attachments: list[AttachmentRead] = []
    # Enriched labels (filled by the router).
    requester_name: str | None = None
    part_name: str | None = None
    decided_by_name: str | None = None
    # A readable "what was requested" string for the UI.
    label: str | None = None
