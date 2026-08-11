from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from auth.models import ROLES


class UserRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    username: str
    email: str | None
    role: str
    is_active: bool
    created_at: datetime
    # Derived for the UI: a local account can reset a password, an Entra one
    # cannot. password_hash itself is never exposed.
    auth_type: str = "local"


class UserCreate(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1)
    role: str = "requester"

    # A field_validator (not model_post_init): pydantic wraps validator errors
    # into a ValidationError, which FastAPI turns into a 422. A ValueError
    # raised from model_post_init propagates uncaught and 500s instead.
    @field_validator("role")
    @classmethod
    def _known_role(cls, v: str) -> str:
        if v not in ROLES:
            raise ValueError(f"Unknown role {v!r}; expected one of {ROLES}")
        return v


class UserUpdate(BaseModel):
    role: str | None = None
    is_active: bool | None = None

    @field_validator("role")
    @classmethod
    def _known_role(cls, v: str | None) -> str | None:
        if v is not None and v not in ROLES:
            raise ValueError(f"Unknown role {v!r}; expected one of {ROLES}")
        return v


class PasswordReset(BaseModel):
    """A new password for a local account (#F28). Admin-only — see the router."""
    password: str = Field(min_length=1)


class LinkOAuthRequest(BaseModel):
    # The auto-provisioned Entra account whose identity moves onto the target.
    source_id: int
