"""Shared Jinja2 templates instance used by all routers."""
from __future__ import annotations

from fastapi.templating import Jinja2Templates

from core.version import version_info

templates = Jinja2Templates(directory="templates")
# Available in every template as `app_version` (see base.html footer).
templates.env.globals["app_version"] = version_info()
