"""Part/queue requests (#12).

A non-admin *requester* submits "I'd like N of <part>, here's why"; staff
(admin/operator) review an inbox and either approve — which queues the print
job(s) into the general backlog — or reject with a note.

Two ways to say what you want, and a request may use both:

  * **Pick a part we've printed before** — `part_id` points at a `Part`, so the
    file library already holds a sliced revision and approval is one click.
  * **Attach the design you already have** — a STEP/STL/Bambu project lands in
    `RequestAttachment`. Nothing in the app can slice it, so this is a handoff:
    staff download it, slice it, upload the `.gcode.3mf` to the library, then
    approve the request against that file. If what was attached is *already* a
    sliced `.gcode.3mf`, the approver skips the round trip — one click files it
    into the library (`service.promote_attachment`, #60) and it can be queued.

Package is named `queue_requests` (not `requests`) to avoid shadowing the PyPI
`requests` library on the import path.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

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
    # The requester picks an existing Part, free-types what they want, or
    # attaches a design file (see RequestAttachment) — often a part plus a note.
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

    # delete-orphan so removing a request takes its rows with it; the bytes on
    # disk are removed by service.delete_request, which the ORM can't do.
    attachments: Mapped[list["RequestAttachment"]] = relationship(
        back_populates="request", cascade="all, delete-orphan",
        order_by="RequestAttachment.id",
    )


class RequestAttachment(Base):
    """A source file a requester attached: STEP, STL, or a Bambu `.3mf`.

    Not a `PrintFile`, whatever it turns out to hold. It lives in its own table
    and its own directory (`settings.request_uploads_dir`) so it cannot be
    mistaken for a sliced revision: `files.service` only ever looks at
    `print_files`, and the queue refuses to run anything else. A STEP or STL is
    an input to a human step, because the app has no slicer; a sliced
    `.gcode.3mf` is printable, and the way it becomes printable *here* is by
    being copied into the library on an approver's say-so
    (`service.promote_attachment`), not by the queue reaching into this table.

    `stored_name` is a uuid plus the extension the allowlist matched, never the
    uploader's own name — `original_filename` keeps that, for display and for
    the download's Content-Disposition.
    """
    __tablename__ = "request_attachments"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(
        ForeignKey("part_requests.id", ondelete="CASCADE"), index=True
    )
    original_filename: Mapped[str] = mapped_column(String(255))
    stored_name: Mapped[str] = mapped_column(String(255), unique=True)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    size_bytes: Mapped[int] = mapped_column(Integer)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    request: Mapped["PartRequest"] = relationship(back_populates="attachments")

    @property
    def kind(self) -> str:
        """Short label for the UI: "step", "stl", "3mf project", "sliced 3mf".

        Name-based, so it's free — the inbox lists every attachment and reading
        each one off disk to classify it is not worth a chip label. A `.3mf` is
        called a project unless the double extension says otherwise, which is
        the pessimistic way round: a mislabelled project reads as "slice this",
        and `promote_attachment` re-checks the bytes before anything is queued.
        """
        lower = self.original_filename.lower()
        if lower.endswith(".gcode.3mf"):
            return "sliced 3mf"
        ext = lower.rsplit(".", 1)[-1]
        if ext in ("step", "stp"):
            return "step"
        if ext == "3mf":
            return "3mf project"
        return ext
