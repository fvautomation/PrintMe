from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from core.database import Base


class Printer(Base):
    __tablename__ = "printers"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    model: Mapped[str] = mapped_column(String(40), default="H2D")
    ip_address: Mapped[str] = mapped_column(String(64))
    # Serial is auto-discovered from the MQTT topic on first connect; may be blank
    # until then. Needed to address the device/<serial>/request command topic.
    serial: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # LAN access code. Stored plaintext for this self-hosted LAN app (same posture
    # as Home Assistant's integration); can be encrypted-at-rest later.
    access_code: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
