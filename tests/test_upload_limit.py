"""files/router.py::api_upload (#5): a configurable cap rejects oversized
uploads with 413 instead of buffering the whole thing into memory.
"""
from __future__ import annotations

import io

from auth.models import OPERATOR
from core.config import Settings, settings


def test_max_upload_mb_default_is_200():
    assert Settings.model_fields["max_upload_mb"].default == 200


def test_upload_within_the_cap_is_accepted(client_as, monkeypatch):
    monkeypatch.setattr(settings, "max_upload_mb", 1)
    c = client_as(OPERATOR)
    data = b"x" * 1000  # well under the 1 MB cap
    r = c.post("/api/files/upload",
              files={"file": ("small.gcode.3mf", io.BytesIO(data),
                              "application/octet-stream")})
    assert r.status_code == 201


def test_upload_over_the_cap_is_rejected_with_413(client_as, monkeypatch):
    monkeypatch.setattr(settings, "max_upload_mb", 1)
    c = client_as(OPERATOR)
    data = b"x" * (2 * 1024 * 1024)  # 2 MiB, over the 1 MiB cap
    r = c.post("/api/files/upload",
              files={"file": ("big.gcode.3mf", io.BytesIO(data),
                              "application/octet-stream")})
    assert r.status_code == 413
    assert "1 MB" in r.text


def test_upload_at_exactly_the_cap_is_accepted(client_as, monkeypatch):
    monkeypatch.setattr(settings, "max_upload_mb", 1)
    c = client_as(OPERATOR)
    data = b"x" * (1024 * 1024)  # exactly 1 MiB
    r = c.post("/api/files/upload",
              files={"file": ("exact.gcode.3mf", io.BytesIO(data),
                              "application/octet-stream")})
    assert r.status_code == 201
