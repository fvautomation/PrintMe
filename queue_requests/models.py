"""Part/queue requests (#12).

A non-admin *requester* submits "I'd like N of <part>, here's why"; staff
(admin/operator) review an inbox and either approve — which queues the print
job(s) into the general backlog — or reject with a note.

Package is named `queue_requests` (not `requests`) to avoid shadowing the PyPI
`requests` library on the import path.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from core.database import Base

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"


class PartRequest(Base):
    __tablename__ = "part_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    requester_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # The requester either picks an existing Part or free-types what they want.
    part_id: Mapped[int | None] = mapped_column(
        ForeignKey("parts.id", ondelete="SET NULL"), nullable=True
    )
    part_text: Mapped[str | None] = mapped_column(String(200), nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    status: Mapped[str] = mapped_column(String(20), default=PENDING, index=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
