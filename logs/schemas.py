from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class LogEntryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    created_at: datetime
    last_seen: datetime
    count: int
    level: str
    levelno: int
    source: str
    logger: str
    location: str | None
    message: str
    traceback: str | None
    method: str | None
    path: str | None
    username: str | None
    user_agent: str | None


class ClientErrorCreate(BaseModel):
    """A browser-side error, posted by static/js/app.js.

    Everything here is attacker-controllable by the lowest role in the app, so
    every field is length-capped on the way in and HTML-escaped on the way out
    (the /logs table renders through esc(), same rule as every other page).
    """

    message: str = Field(min_length=1, max_length=2000)
    level: str = "ERROR"
    # Where in the app it happened. Recorded as the entry's path so a client
    # error and a server error on the same page line up in the table.
    page: str | None = Field(default=None, max_length=300)
    stack: str | None = Field(default=None, max_length=8000)

    @field_validator("level")
    @classmethod
    def _reportable_level(cls, v: str) -> str:
        # Deliberately only these two: the browser cannot file a CRITICAL and
        # make the page's error count look like the server is on fire.
        allowed = ("ERROR", "WARNING")
        upper = (v or "").upper()
        if upper not in allowed:
            raise ValueError(f"level must be one of {allowed}")
        return upper
