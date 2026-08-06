from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from core.database import Base

# Roles (authority order, least to most): a requester can only submit part/queue
# requests; a viewer can additionally see the fleet read-only but cannot start a
# print; an operator can run the fleet and approve requests; an admin can do
# everything including managing printers and users.
ADMIN = "admin"
OPERATOR = "operator"
VIEWER = "viewer"
REQUESTER = "requester"
ROLES = (ADMIN, OPERATOR, VIEWER, REQUESTER)
# Roles that may run the fleet + approve/reject requests ("staff").
STAFF_ROLES = (ADMIN, OPERATOR)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # OAuth users have no local password; password_hash is empty for them.
    password_hash: Mapped[str] = mapped_column(String(255), default="")
    role: Mapped[str] = mapped_column(String(20), default=REQUESTER, index=True)
    # A disabled account is treated as unauthenticated by AuthMiddleware.
    is_active: Mapped[bool] = mapped_column(Boolean, default=True,
                                            server_default=text("1"))
    # Email + external-identity subject, used to map a Microsoft login to a user.
    email: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    oauth_sub: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    @property
    def is_admin(self) -> bool:
        """Derived, not stored. A separate column duplicated `role` and the two
        could disagree; read-only means no code path can desynchronise them."""
        return self.role == ADMIN

    @property
    def is_staff(self) -> bool:
        return self.role in STAFF_ROLES
