"""forwarded_allow_ips (#3): defaults to uvicorn's own "127.0.0.1" (no
behaviour change unless configured), and main.py actually passes it through
to uvicorn.run rather than the setting existing but unused.
"""
from __future__ import annotations

import runpy

from core.config import Settings, settings


def test_forwarded_allow_ips_defaults_to_127_0_0_1():
    assert Settings.model_fields["forwarded_allow_ips"].default == "127.0.0.1"


def test_main_passes_forwarded_allow_ips_to_uvicorn_run(monkeypatch):
    captured = {}

    def fake_run(*args, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(settings, "forwarded_allow_ips", "10.10.0.0/16")
    monkeypatch.setattr("uvicorn.run", fake_run)

    runpy.run_path("main.py", run_name="__main__")

    assert captured.get("forwarded_allow_ips") == "10.10.0.0/16"
