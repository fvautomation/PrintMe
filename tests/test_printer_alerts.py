"""Clearing alerts on a printer (#30).

Two separate things were missing. `clean_print_error` was implemented on the MQTT
client but only ever fired automatically when a job started on a FAILED printer —
it was absent from the manager's dispatch table and the router's action set, so
nothing a user could press reached it. And the live-state cache merged *every*
report, so an `hms` alert that the printer had since dropped could never leave the
snapshot: `dict.update()` adds and overwrites but never removes.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from printers import router as printers_router
from printers.manager import PrinterManager
from printers.mqtt_client import PrinterMQTTClient, is_full_push
from printers.status import parse_status

SERIAL = "SERIAL1"

_ALERT = {"attr": 0x03000100, "code": 0x00030007}


def _client() -> PrinterMQTTClient:
    # Constructing a client builds a paho object but connects nothing, so the
    # report path can be driven directly. Passing the serial keeps the discovery
    # branch (which would publish) out of the way.
    return PrinterMQTTClient(printer_id=1, ip="10.0.3.90",
                             access_code="abcd1234", serial=SERIAL)


def _report(c: PrinterMQTTClient, print_payload: dict) -> None:
    c._on_message(None, None, SimpleNamespace(
        topic=f"device/{SERIAL}/report",
        payload=json.dumps({"print": print_payload}).encode()))


def _full(**fields) -> dict:
    return {"command": "push_status", "msg": 0, **fields}


def _delta(**fields) -> dict:
    return {"command": "push_status", "msg": 1, **fields}


# --- classifying reports ----------------------------------------------------
def test_full_push_is_recognised_for_int_and_string_msg():
    assert is_full_push({"command": "push_status", "msg": 0}) is True
    assert is_full_push({"command": "push_status", "msg": "0"}) is True
    assert is_full_push({"command": "push_status", "msg": 1}) is False


def test_a_command_ack_is_not_a_full_push():
    """An ACK carries no `msg`, so a bare "not a delta" test would match it and
    replacing the cache would throw away every telemetry field we hold."""
    assert is_full_push(
        {"sequence_id": "4", "command": "pause", "result": "success"}) is False


# --- cache semantics --------------------------------------------------------
def test_delta_merges_into_the_cache():
    c = _client()
    _report(c, _full(gcode_state="RUNNING", bed_temper=60.0))
    _report(c, _delta(mc_percent=42))
    snap = c.snapshot()
    assert snap["gcode_state"] == "RUNNING"   # survived the delta
    assert snap["bed_temper"] == 60.0
    assert snap["mc_percent"] == 42


def test_full_push_replaces_the_cache_so_a_cleared_alert_disappears():
    """The #30 core: an alert acknowledged on the touchscreen has to be able to
    leave our snapshot. It can only do that if pushall replaces rather than
    merges."""
    c = _client()
    _report(c, _full(gcode_state="RUNNING", hms=[_ALERT]))
    assert parse_status(1, c.snapshot(), online=True).has_alerts is True

    _report(c, _full(gcode_state="IDLE"))            # printer no longer reports hms
    st = parse_status(1, c.snapshot(), online=True)
    assert st.hms == []
    assert st.has_alerts is False


def test_full_push_also_drops_a_stale_print_fault():
    c = _client()
    _report(c, _full(print_error=83935249))
    assert parse_status(1, c.snapshot(), online=True).print_error_text == "0x0500C011"
    _report(c, _full(gcode_state="IDLE"))
    assert parse_status(1, c.snapshot(), online=True).print_error_text is None


def test_a_delta_cannot_clear_an_alert():
    """Documents *why* clearing has to trigger a pushall: a delta that simply
    omits `hms` leaves the alert standing, which is exactly how an alert used to
    get stuck on a card indefinitely."""
    c = _client()
    _report(c, _full(hms=[_ALERT]))
    _report(c, _delta(mc_percent=10))
    assert parse_status(1, c.snapshot(), online=True).has_alerts is True


def test_command_ack_does_not_wipe_the_cache():
    c = _client()
    _report(c, _full(gcode_state="RUNNING", bed_temper=60.0, hms=[_ALERT]))
    _report(c, {"sequence_id": "4", "command": "pause", "result": "success"})
    snap = c.snapshot()
    assert snap["gcode_state"] == "RUNNING"
    assert snap["bed_temper"] == 60.0


# --- command plumbing -------------------------------------------------------
class _FakeClient:
    def __init__(self, ok=True):
        self.ok = ok
        self.calls: list[str] = []

    def _record(self, name):
        self.calls.append(name)
        return self.ok

    def pause(self):
        return self._record("pause")

    def resume(self):
        return self._record("resume")

    def stop_print(self):
        return self._record("stop")

    def request_pushall(self):
        return self._record("pushall")

    def clean_print_error(self):
        return self._record("clean_print_error")


def _manager_with(fake) -> PrinterManager:
    m = PrinterManager()
    m._clients[1] = fake
    return m


def test_clear_errors_sends_clean_print_error_then_resyncs():
    fake = _FakeClient()
    assert _manager_with(fake).command(1, "clear_errors") is True
    assert fake.calls == ["clean_print_error", "pushall"]


def test_clear_errors_does_not_resync_when_the_command_failed():
    """No serial yet / publish refused — reporting success and re-reading an
    unchanged state would tell the user the alert was cleared when it wasn't."""
    fake = _FakeClient(ok=False)
    assert _manager_with(fake).command(1, "clear_errors") is False
    assert fake.calls == ["clean_print_error"]


def test_plain_commands_do_not_resync():
    fake = _FakeClient()
    _manager_with(fake).command(1, "pause")
    assert fake.calls == ["pause"]


def test_unknown_action_is_refused():
    fake = _FakeClient()
    assert _manager_with(fake).command(1, "reboot") is False
    assert fake.calls == []


def test_command_on_an_unmanaged_printer_is_refused():
    assert PrinterManager().command(99, "clear_errors") is False


def test_clear_errors_is_an_accepted_action_on_the_endpoint():
    """The action set is the router's own gate — a command the manager knows but
    the router rejects is unreachable, which is what #30 actually was."""
    assert "clear_errors" in printers_router._VALID_ACTIONS
