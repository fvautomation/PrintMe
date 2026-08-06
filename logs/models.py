from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from core.database import Base

# Where the record came from. Server records are Python logging records;
# client records are posted by the browser (window.onerror, a rejected promise,
# or a failed api() call in static/js/app.js) — the only way to see that a
# button "isn't working" because the page itself threw.
SOURCE_SERVER = "server"
SOURCE_CLIENT = "client"


class LogEntry(Base):
    """One distinct problem, with a count of how many times it just happened.

    Rows are collapsed by `fingerprint` within a short window rather than
    appended blindly: an MQTT reconnect storm or a render loop emits the same
    warning hundreds of times a minute, and a page showing 400 copies of one
    line hides the other three problems. See logs.capture._write.
    """

    __tablename__ = "log_entries"

    id: Mapped[int] = mapped_column(primary_key=True)

    # First and most recent occurrence of this fingerprint. Both are wall clock
    # (a log timestamp has to be comparable to the outside world), so both
    # inherit whatever the host clock is doing — see todos.md #32.
    created_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    last_seen: Mapped[datetime] = mapped_column(DateTime, index=True)
    count: Mapped[int] = mapped_column(Integer, default=1, server_default="1")

    level: Mapped[str] = mapped_column(String(10), index=True)
    # Kept alongside `level` so "ERROR and above" is an integer comparison
    # instead of a name-to-severity mapping repeated in every query.
    levelno: Mapped[int] = mapped_column(Integer, index=True)
    source: Mapped[str] = mapped_column(String(10), default=SOURCE_SERVER,
                                        server_default=SOURCE_SERVER, index=True)

    logger: Mapped[str] = mapped_column(String(120))
    location: Mapped[str | None] = mapped_column(String(200), nullable=True)
    message: Mapped[str] = mapped_column(Text)
    traceback: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Request context, when the record was emitted while serving one (attached
    # by logs.context.RequestContextMiddleware). NULL for records from the
    # background threads — printer MQTT, the job monitor, the camera manager.
    method: Mapped[str | None] = mapped_column(String(10), nullable=True)
    path: Mapped[str | None] = mapped_column(String(300), nullable=True)
    username: Mapped[str | None] = mapped_column(String(150), nullable=True)
    # Only worth storing for client records, where "which browser" is half the
    # diagnosis of a control that does nothing when clicked.
    user_agent: Mapped[str | None] = mapped_column(String(300), nullable=True)

    fingerprint: Mapped[str] = mapped_column(String(40), index=True)
