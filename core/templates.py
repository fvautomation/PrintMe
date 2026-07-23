"""Shared Jinja2 templates instance used by all routers."""
from __future__ import annotations

from fastapi.templating import Jinja2Templates

templates = Jinja2Templates(directory="templates")
