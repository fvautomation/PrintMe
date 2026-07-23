from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from core.database import Base

# Roles (authority order): a requester can only submit part/queue requests; an
# operator can run the fleet and approve requests; an admin can do everything.
ADMIN = "admin"
OPERATOR = "operator"
REQUESTER = "requester"
ROLES = (ADMIN, OPERATOR, REQUESTER)
# Roles that may run the fleet + approve/reject requests ("staff").
STAFF_ROLES = (ADMIN, OPERATOR)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # OAuth users have no local password; password_hash is empty for them.
    password_hash: Mapped[str] = mapped_column(String(255), default="")
    is_admin: Mapped[bool] = mapped_column(default=False)
    role: Mapped[str] = mapped_column(String(20), default=REQUESTER, index=True)
    # Email + external-identity subject, used to map a Microsoft login to a user.
    email: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    oauth_sub: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    @property
    def is_staff(self) -> bool:
        return self.role in STAFF_ROLES
