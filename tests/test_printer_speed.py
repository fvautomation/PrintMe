"""Print-speed controls (#28).

Bambu exposes speed as four discrete profiles (`spd_lvl` / `print_speed`), so the
tests cover three seams: the pure profile table, the telemetry parse, and the
relative "faster/slower" step — which is resolved server-side against live
telemetry precisely so it can't be computed from a stale browser value.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
import auth.models          # noqa: F401
import printers.models      # noqa: F401
import files.models         # noqa: F401
import jobs.models          # noqa: F401
from printers import router as printers_router
from printers import speed
from printers.manager import PrinterManager
from printers.mqtt_client import PrinterMQTTClient
from printers.models import Printer
from printers.schemas import SpeedRequest
from printers.status import parse_status

SERIAL = "SERIAL1"


# --- the profile table ------------------------------------------------------
def test_the_four_profiles_are_named():
    assert speed.name_for(1) == "Silent"
    assert speed.name_for(2) == "Standard"
    assert speed.name_for(3) == "Sport"
    assert speed.name_for(4) == "Ludicrous"


def test_an_unknown_level_has_no_name_rather_than_a_guessed_one():
    """Firmware may add a profile; inventing a label for it would be worse than
    admitting we don't know."""
    assert speed.name_for(0) is None
    assert speed.name_for(5) is None
    assert speed.name_for(None) is None
    assert speed.name_for("2") is None


def test_a_bool_is_not_a_level():
    """bool is an int subclass, so `True in PROFILES` is True — a JSON `true`
    would otherwise be accepted as Silent."""
    assert speed.is_valid(True) is False


def test_stepping_past_an_end_clamps():
    assert speed.clamp(0) == 1
    assert speed.clamp(5) == 4
    assert speed.clamp(3) == 3


def test_level_of_reads_the_report_and_tolerates_junk():
    assert speed.level_of({"spd_lvl": 3}) == 3
    assert speed.level_of({"spd_lvl": "3"}) == 3       # printers send both
    assert speed.level_of({}) is None
    assert speed.level_of({"spd_lvl": None}) is None
    assert speed.level_of({"spd_lvl": "fast"}) is None
    assert speed.level_of({"spd_lvl": 9}) is None      # out of range -> unknown


# --- telemetry --------------------------------------------------------------
def test_status_carries_level_name_and_magnitude():
    st = parse_status(1, {"spd_lvl": 3, "spd_mag": 124}, online=True)
    assert (st.speed_level, st.speed_name, st.speed_mag) == (3, "Sport", 124)


def test_status_reports_no_speed_when_the_printer_has_not_said():
    st = parse_status(1, {"gcode_state": "IDLE"}, online=True)
    assert st.speed_level is None
    assert st.speed_name is None
    assert st.speed_mag is None


# --- the MQTT command -------------------------------------------------------
def test_set_speed_publishes_print_speed_with_the_level_as_a_string():
    sent: list[tuple[str, str]] = []
    c = PrinterMQTTClient(printer_id=1, ip="10.0.3.90", access_code="abcd1234",
                          serial=SERIAL)
    c._client = SimpleNamespace(
        publish=lambda topic, payload: sent.append((topic, payload))
        or SimpleNamespace(rc=0))

    assert c.set_speed(3) is True
    topic, payload = sent[0]
    assert topic == f"device/{SERIAL}/request"
    body = json.loads(payload)["print"]
    assert body["command"] == "print_speed"
    assert body["param"] == "3"          # string, not int
    assert body["sequence_id"]


# --- manager: absolute + relative -------------------------------------------
class _FakeClient:
    def __init__(self, level: int | None = 2, ok: bool = True):
        self._level = level
        self.ok = ok
        self.speeds: list[int] = []
        self.calls: list[str] = []

    def snapshot(self):
        return {} if self._level is None else {"spd_lvl": self._level}

    def set_speed(self, level):
        self.speeds.append(level)
        self.calls.append("set_speed")
        return self.ok

    def request_pushall(self):
        self.calls.append("pushall")
        return True


def _manager_with(fake) -> PrinterManager:
    m = PrinterManager()
    m._clients[1] = fake
    return m


def test_absolute_level_is_sent_as_given():
    fake = _FakeClient(level=2)
    assert _manager_with(fake).set_speed(1, level=4) == 4
    assert fake.speeds == [4]


def test_a_step_resolves_against_the_printers_current_level():
    fake = _FakeClient(level=2)
    assert _manager_with(fake).set_speed(1, step=1) == 3
    assert fake.speeds == [3]


def test_stepping_down_from_the_bottom_clamps_instead_of_failing():
    """Pressing Slower on Silent should be a no-op, not an error dialog."""
    fake = _FakeClient(level=1)
    assert _manager_with(fake).set_speed(1, step=-1) == 1
    assert fake.speeds == [1]


def test_a_step_is_refused_when_the_printer_has_not_reported_a_level():
    """Guessing a starting point would silently jump the printer somewhere the
    user didn't ask for."""
    fake = _FakeClient(level=None)
    assert _manager_with(fake).set_speed(1, step=1) is None
    assert fake.speeds == []


def test_success_is_followed_by_a_pushall_so_the_card_updates():
    fake = _FakeClient(level=2)
    _manager_with(fake).set_speed(1, step=1)
    assert fake.calls == ["set_speed", "pushall"]


def test_a_failed_publish_reports_failure_and_does_not_resync():
    fake = _FakeClient(level=2, ok=False)
    assert _manager_with(fake).set_speed(1, step=1) is None
    assert fake.calls == ["set_speed"]


def test_an_out_of_range_absolute_level_never_reaches_the_printer():
    fake = _FakeClient()
    assert _manager_with(fake).set_speed(1, level=9) is None
    assert fake.speeds == []


def test_speed_on_an_unmanaged_printer_is_refused():
    assert PrinterManager().set_speed(99, level=2) is None


# --- request validation -----------------------------------------------------
def test_level_and_step_are_mutually_exclusive():
    with pytest.raises(ValidationError):
        SpeedRequest(level=2, step=1)
    with pytest.raises(ValidationError):
        SpeedRequest()


def test_bad_values_are_rejected_at_the_edge():
    with pytest.raises(ValidationError):
        SpeedRequest(level=0)
    with pytest.raises(ValidationError):
        SpeedRequest(level=5)
    with pytest.raises(ValidationError):
        SpeedRequest(step=2)        # only one profile at a time


def test_valid_requests_parse():
    assert SpeedRequest(level=4).level == 4
    assert SpeedRequest(step=-1).step == -1


# --- the endpoint -----------------------------------------------------------
@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)
    with Session() as s:
        s.add(Printer(name="P1", model="H2D", ip_address="10.0.3.90",
                      access_code="abcd1234", enabled=True))
        s.commit()
        yield s
    Base.metadata.drop_all(engine)


def _endpoint_client(level=2, connected=True, ok=True):
    fake = _FakeClient(level=level, ok=ok)
    fake.connected = connected
    printers_router.manager._clients[1] = fake
    return fake


@pytest.fixture(autouse=True)
def _clean_manager():
    yield
    printers_router.manager._clients.pop(1, None)


def test_endpoint_returns_the_applied_level_and_its_name(db):
    _endpoint_client(level=2)
    res = printers_router.api_set_speed(1, SpeedRequest(step=1), db)
    assert (res.level, res.name) == (3, "Sport")


def test_endpoint_404s_for_an_unknown_printer(db):
    with pytest.raises(HTTPException) as exc:
        printers_router.api_set_speed(99, SpeedRequest(level=2), db)
    assert exc.value.status_code == 404


def test_endpoint_503s_when_the_printer_is_not_connected(db):
    """Strict `connected` here, not the display grace window (#29): publishing
    needs a live socket, and pretending otherwise would swallow the click."""
    _endpoint_client(connected=False)
    with pytest.raises(HTTPException) as exc:
        printers_router.api_set_speed(1, SpeedRequest(level=2), db)
    assert exc.value.status_code == 503


def test_endpoint_409s_when_the_current_speed_is_unknown(db):
    """Connected but nothing reported yet — a different problem from being
    offline, and one the user can act on."""
    _endpoint_client(level=None)
    with pytest.raises(HTTPException) as exc:
        printers_router.api_set_speed(1, SpeedRequest(step=1), db)
    assert exc.value.status_code == 409
    assert "Sync" in exc.value.detail
