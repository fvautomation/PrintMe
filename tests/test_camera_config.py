"""camera.manager — the go2rtc config it writes must never bind beyond
loopback, even if an operator's .env still carries the previous release's
documented (and dangerous) `GO2RTC_API=0.0.0.0:1984`.
"""
from __future__ import annotations

import logging

from camera.manager import CameraManager
from core.config import settings


def test_write_config_normalizes_a_wildcard_bind_to_loopback(app_db, monkeypatch,
                                                              tmp_path):
    """I7: go2rtc's config embeds every printer's LAN access code and its API
    has no auth, so a routable `listen:` re-exposes both to the network."""
    monkeypatch.setattr(settings, "go2rtc_api", "0.0.0.0:1984")
    monkeypatch.setattr(settings, "go2rtc_config", tmp_path / "go2rtc.yaml")

    CameraManager()._write_config()

    text = (tmp_path / "go2rtc.yaml").read_text()
    assert 'listen: "127.0.0.1:1984"' in text
    assert "0.0.0.0" not in text


def test_write_config_warns_when_overriding_an_operator_value(app_db, monkeypatch,
                                                               tmp_path, caplog):
    monkeypatch.setattr(settings, "go2rtc_api", "0.0.0.0:1984")
    monkeypatch.setattr(settings, "go2rtc_config", tmp_path / "go2rtc.yaml")

    with caplog.at_level(logging.WARNING, logger="camera.manager"):
        CameraManager()._write_config()

    assert "0.0.0.0:1984" in caplog.text


def test_write_config_leaves_an_already_loopback_bind_alone(app_db, monkeypatch,
                                                             tmp_path):
    monkeypatch.setattr(settings, "go2rtc_api", "127.0.0.1:1984")
    monkeypatch.setattr(settings, "go2rtc_config", tmp_path / "go2rtc.yaml")

    CameraManager()._write_config()

    text = (tmp_path / "go2rtc.yaml").read_text()
    assert 'listen: "127.0.0.1:1984"' in text
