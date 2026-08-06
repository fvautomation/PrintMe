"""MQTT link health and the offline grace window (#29).

The printer was reported "connected, then disconnected 5 seconds later, over and
over". Two distinct problems sat behind that: paho's automatic reconnect gap was
being published as OFFLINE (so a recovering link looked like a dying printer, and
the JobMonitor — which skips offline printers — stopped watching the print on
every blip), and there was no record of the drops to diagnose from. These tests
pin the grace window's edges and the flap bookkeeping.
"""
from __future__ import annotations

import time

from printers.mqtt_client import (
    FLAP_THRESHOLD,
    FLAP_WINDOW_S,
    PrinterMQTTClient,
    _INSTANCE_TOKEN,
)

GRACE = 15.0


def _client(printer_id: int = 1) -> PrinterMQTTClient:
    return PrinterMQTTClient(printer_id=printer_id, ip="10.0.3.90",
                             access_code="abcd1234", serial="SERIAL1")


def _dropped(c: PrinterMQTTClient, ago: float = 0.0, reason: str = "7") -> None:
    """Put the client in the state it has just after a live connection dropped."""
    c.ever_connected = True
    c.connected = False
    c.last_disconnect_at = time.time() - ago
    c.last_disconnect_reason = reason


# --- the grace window -------------------------------------------------------
def test_a_connected_printer_is_online():
    c = _client()
    c.connected = True
    assert c.is_online(GRACE) is True


def test_a_reconnect_in_flight_still_counts_as_online():
    """The whole point: paho takes about a second to come back, and that second
    must not read as the printer having gone away."""
    c = _client()
    _dropped(c, ago=2.0)
    assert c.is_online(GRACE) is True


def test_a_printer_that_stays_down_goes_offline_after_the_window():
    c = _client()
    _dropped(c, ago=GRACE + 1)
    assert c.is_online(GRACE) is False


def test_a_printer_we_never_reached_is_never_online():
    """A wrong IP or access code must not spend its first 15 seconds claiming to
    be up — nothing was ever connected, so there is no blip to ride out."""
    c = _client()
    c.connected = False
    c.last_disconnect_at = time.time()      # CONNACK refusal, no session lost
    assert c.ever_connected is False
    assert c.is_online(GRACE) is False


def test_zero_grace_reports_the_raw_socket_state():
    c = _client()
    _dropped(c, ago=0.0)
    assert c.is_online(0.0) is False


def test_a_client_that_has_never_connected_at_all_is_offline():
    assert _client().is_online(GRACE) is False


# --- a refused connection is not a drop -------------------------------------
def test_a_connack_refusal_is_not_counted_as_a_disconnect():
    """paho calls on_disconnect after a refused CONNACK too. Counting it would
    both inflate the flap counter and arm the grace window for a printer that was
    never up."""
    c = _client()
    c._on_disconnect(None, None, None, 5)   # 5 = not authorized
    assert c.recent_disconnects() == 0
    assert c.last_disconnect_at is None
    assert c.is_online(GRACE) is False


# --- flap bookkeeping -------------------------------------------------------
def _cycle(c: PrinterMQTTClient, times: int) -> None:
    for _ in range(times):
        c._on_connect(_SubscribeOnly(), None, None, 0)
        c._on_disconnect(None, None, None, 7)


class _SubscribeOnly:
    """_on_connect subscribes and (with a serial) requests a pushall; neither
    should reach a socket in a unit test."""
    def subscribe(self, _topic):
        return (0, 1)


def test_the_first_connect_is_not_a_reconnect():
    c = _client()
    c._on_connect(_SubscribeOnly(), None, None, 0)
    assert c.reconnects == 0
    assert c.ever_connected is True


def test_reconnects_are_counted():
    c = _client()
    c.serial = None                 # keep the pushall publish out of the way
    _cycle(c, 3)
    assert c.reconnects == 2        # 3 connects, the first of which is not one
    assert c.recent_disconnects() == 3


def test_a_link_is_flapping_once_it_passes_the_threshold():
    c = _client()
    c.serial = None
    _cycle(c, FLAP_THRESHOLD)
    assert c.link_info()["flapping"] is True


def test_one_drop_is_not_flapping():
    c = _client()
    c.serial = None
    _cycle(c, 1)
    info = c.link_info()
    assert info["flapping"] is False
    assert info["recent_disconnects"] == 1


def test_old_drops_age_out_of_the_window():
    """A printer that dropped a few times last week is not flapping now."""
    c = _client()
    c.serial = None
    _cycle(c, FLAP_THRESHOLD)
    later = time.time() + FLAP_WINDOW_S + 1
    assert c.recent_disconnects(now=later) == 0
    assert c.link_info(now=later)["flapping"] is False


# --- what the API exposes ---------------------------------------------------
def test_link_info_surfaces_the_reason_and_telemetry_age():
    c = _client()
    _dropped(c, ago=1.0, reason="7")
    c.last_report_at = time.time() - 4
    info = c.link_info()
    assert info["connected"] is False
    assert info["last_disconnect_reason"] == "7"
    assert info["report_age_s"] >= 4
    assert info["report_age_s"] < 6


def test_report_age_is_none_before_the_first_report():
    assert _client().link_info()["report_age_s"] is None


def test_a_refused_connection_is_reported_as_the_last_error():
    """"OFFLINE" alone gave no clue that the access code was wrong."""
    c = _client()
    c._on_connect(_SubscribeOnly(), None, None, 5)
    assert c.link_info()["last_error"] == "connect refused: 5"
    assert c.connected is False


# --- client id --------------------------------------------------------------
def test_client_ids_are_unique_per_process():
    """A broker evicts the older session when a new connection reuses a client id,
    so a fixed one turned two PrintMe processes on one printer into an endless
    mutual-eviction loop — the reported flicker."""
    assert _INSTANCE_TOKEN
    assert _client(1)._client._client_id.decode() == f"printme-1-{_INSTANCE_TOKEN}"
    assert _client(2)._client._client_id.decode() == f"printme-2-{_INSTANCE_TOKEN}"
