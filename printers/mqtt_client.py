"""Per-printer MQTT client wrapper.

One instance per printer, owned by PrinterManager. Paho runs its own network
thread (loop_start) — that IS the daemon thread from architecture.md's background
model. Maintains a merged live-state snapshot (reports are deltas) behind a lock,
auto-discovers the serial from the report topic, and sends control commands.

It also keeps a little **link history** (#29) — reconnect count, last disconnect
reason, when the last report landed. The socket being up is not the same question
as "is the printer there", and answering the first when asked the second is what
made a healthy-but-reconnecting printer strobe ONLINE/OFFLINE in the UI.
"""
from __future__ import annotations

import json
import logging
import secrets
import ssl
import threading
import time
from collections import deque

import paho.mqtt.client as mqtt

from core.config import settings

logger = logging.getLogger(__name__)

# One random token per *process*, mixed into every client id below.
#
# MQTT brokers evict an existing session when a new connection presents the same
# client id. With a fixed id, two PrintMe processes pointed at one printer — a
# container plus a dev run, an old container that has not exited, two hosts —
# knock each other off forever: connect, a few seconds, disconnect, reconnect,
# repeat, which is exactly the flicker reported in #29. Unique ids let them
# coexist (the printer's broker is happy to have several subscribers).
_INSTANCE_TOKEN = secrets.token_hex(3)

# A link that drops this many times inside the window is *flapping* — not a
# one-off blip but a standing fault worth naming in the log and on the card.
FLAP_WINDOW_S = 300.0
FLAP_THRESHOLD = 3


def is_full_push(report: dict) -> bool:
    """True for pushall's full-snapshot reply — `push_status` with `msg` 0.

    Bambu marks incremental reports `msg: 1` and the complete state `msg: 0`.
    The `command` check is not redundant: command acknowledgements
    (`{"print": {"command": "pause", "result": "success", ...}}`) also arrive
    under `print` and carry no `msg` at all, so a looser "isn't a delta" test
    would match an ACK and wipe the whole cache.
    """
    return report.get("command") == "push_status" and str(report.get("msg", "")) == "0"


def insecure_tls_context() -> ssl.SSLContext:
    """Printers present a self-signed cert — relax verification (see spike)."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.set_ciphers("DEFAULT@SECLEVEL=0")
    except ssl.SSLError:
        pass
    return ctx


class PrinterMQTTClient:
    def __init__(self, printer_id: int, ip: str, access_code: str,
                 serial: str | None = None,
                 on_serial=None, on_state=None) -> None:
        self.printer_id = printer_id
        self.ip = ip
        self.access_code = access_code
        self.serial = serial
        self._on_serial = on_serial          # callback(printer_id, serial)
        self._on_state = on_state            # callback(printer_id, merged_state)

        self._state: dict = {}
        self._lock = threading.Lock()
        self._seq = 0
        self.connected = False
        self.last_report_at: float | None = None
        self.last_error: str | None = None

        # --- link history (#29) ---
        self.ever_connected = False          # gates the offline grace window
        self.connected_at: float | None = None
        self.reconnects = 0                  # successful connects after the first
        self.last_disconnect_at: float | None = None
        self.last_disconnect_reason: str | None = None
        self._disconnects: deque[float] = deque(maxlen=64)

        self._client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"printme-{printer_id}-{_INSTANCE_TOKEN}",
        )
        self._client.username_pw_set("bblp", access_code)
        self._client.tls_set_context(insecure_tls_context())
        self._client.reconnect_delay_set(min_delay=1, max_delay=30)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message

    # --- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        try:
            self._client.connect_async(self.ip, settings.bambu_mqtt_port,
                                       keepalive=30)
            self._client.loop_start()
            logger.info("printer %s: MQTT loop started (%s)", self.printer_id, self.ip)
        except Exception as exc:  # noqa: BLE001
            self.last_error = repr(exc)
            logger.warning("printer %s: MQTT start failed: %r", self.printer_id, exc)

    def stop(self) -> None:
        # disconnect() BEFORE loop_stop(): the network thread is what actually
        # writes the DISCONNECT packet, so stopping it first leaves the printer
        # holding a session that only expires on keepalive timeout. A replacement
        # client (sync() after an IP/access-code edit) then races the zombie for
        # the same printer — another way to manufacture the #29 flicker.
        try:
            self._client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._client.loop_stop()
        except Exception:  # noqa: BLE001
            pass

    # --- paho callbacks ----------------------------------------------------
    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if reason_code != 0:
            self.last_error = f"connect refused: {reason_code}"
            logger.warning("printer %s: %s", self.printer_id, self.last_error)
            return
        self.connected = True
        self.connected_at = time.time()
        self.last_error = None
        reconnect = self.ever_connected
        if reconnect:
            self.reconnects += 1
        self.ever_connected = True
        # Subscribe by wildcard so we discover the serial even if unset.
        client.subscribe("device/+/report")
        if self.serial:
            self.request_pushall()
        if reconnect:
            logger.info("printer %s: MQTT reconnected (#%s)",
                        self.printer_id, self.reconnects)
        else:
            logger.info("printer %s: MQTT connected", self.printer_id)

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code,
                       properties=None):
        was_connected = self.connected
        self.connected = False
        # A CONNACK refusal (bad access code) also lands here, with no session to
        # have lost. Counting it as a drop would arm the offline grace window for a
        # printer we never reached, i.e. report a misconfigured printer as online.
        if not was_connected:
            return
        now = time.time()
        uptime = now - self.connected_at if self.connected_at else 0.0
        self.last_disconnect_at = now
        self.last_disconnect_reason = str(reason_code)
        self._disconnects.append(now)
        # WARNING, not INFO: an established link dropping is not routine, and this
        # line plus the count below is the whole diagnostic trail for #29.
        logger.warning("printer %s: MQTT disconnected after %.0fs (%s)",
                       self.printer_id, uptime, reason_code)
        recent = self.recent_disconnects(now=now)
        if recent >= FLAP_THRESHOLD:
            logger.warning(
                "printer %s: MQTT link flapping — %s drops in %.0f min, last "
                "session lasted %.0fs (%s). Usual causes: a second PrintMe "
                "instance on the same printer, or the printer's broker stalling "
                "under load (camera/FTP).",
                self.printer_id, recent, FLAP_WINDOW_S / 60, uptime, reason_code)

    def _on_message(self, client, userdata, msg):
        parts = msg.topic.split("/")
        if len(parts) >= 2 and parts[1] and parts[1] != "+":
            discovered = parts[1]
            if self.serial != discovered:
                self.serial = discovered
                if self._on_serial:
                    self._on_serial(self.printer_id, discovered)
                self.request_pushall()  # now that we know where to send
        try:
            payload = json.loads(msg.payload.decode())
        except (ValueError, UnicodeDecodeError):
            return
        if "print" in payload and isinstance(payload["print"], dict):
            report = payload["print"]
            with self._lock:
                # A full snapshot REPLACES the cache; deltas merge into it.
                # Merging a full push would be wrong in one direction that
                # matters: dict.update() adds and overwrites but can never
                # remove, so any key the printer has since dropped -- an `hms`
                # alert cleared on the touchscreen -- would live in our snapshot
                # forever and keep showing as an active alert (#30). Replacing on
                # pushall is what makes Sync a genuine re-read of printer state.
                if is_full_push(report):
                    self._state = dict(report)
                else:
                    self._state.update(report)
                snapshot = dict(self._state)
            self.last_report_at = time.time()
            if self._on_state:
                self._on_state(self.printer_id, snapshot)

    # --- commands ----------------------------------------------------------
    def _next_seq(self) -> str:
        self._seq += 1
        return str(self._seq)

    def _publish(self, payload: dict) -> bool:
        if not self.serial:
            logger.warning("printer %s: no serial yet; command dropped", self.printer_id)
            return False
        topic = f"device/{self.serial}/request"
        info = self._client.publish(topic, json.dumps(payload))
        return info.rc == mqtt.MQTT_ERR_SUCCESS

    def request_pushall(self) -> bool:
        return self._publish({"pushing": {"sequence_id": self._next_seq(),
                                          "command": "pushall"}})

    def pause(self) -> bool:
        return self._publish({"print": {"sequence_id": self._next_seq(),
                                        "command": "pause", "param": ""}})

    def resume(self) -> bool:
        return self._publish({"print": {"sequence_id": self._next_seq(),
                                        "command": "resume", "param": ""}})

    def stop_print(self) -> bool:
        return self._publish({"print": {"sequence_id": self._next_seq(),
                                        "command": "stop", "param": ""}})

    def set_speed(self, level: int) -> bool:
        """Switch the print-speed profile (#28).

        `param` is the level as a *string* (1–4, see printers/speed.py); the
        printer echoes it back as `spd_lvl` in the next report. Valid while a
        print is running — that's the point — and while idle, where it sets the
        profile the next print starts in.
        """
        return self._publish({"print": {"sequence_id": self._next_seq(),
                                        "command": "print_speed",
                                        "param": str(int(level))}})

    def clean_print_error(self) -> bool:
        """Clear a lingering FAILED/error state (same as the touchscreen 'Clear').
        A stale error otherwise blocks/instantly-fails the next job."""
        return self._publish({"print": {"sequence_id": self._next_seq(),
                                        "command": "clean_print_error",
                                        "subtask_id": "0"}})

    def start_print(self, filename: str, plate: int = 1, use_ams: bool = True,
                    ams_mapping: list[int] | None = None,
                    bed_type: str = "auto", bed_leveling: bool = True,
                    timelapse: bool = False, flow_cali: bool = False,
                    vibration_cali: bool = True, layer_inspect: bool = False,
                    subtask_name: str = "job") -> bool:
        """Start a .gcode.3mf already uploaded to the printer's FTP root.

        The file is referenced by `ftp:///<name>` (NOT file:///mnt/sdcard — the
        H2 series has no such mount). Required id/file/md5 fields and an
        ams_mapping are included, matching pybambu / bambulabs_api. See
        docs/bambu-lan-protocol.md.
        """
        if ams_mapping is None:
            ams_mapping = [0] if use_ams else [255]
        return self._publish({"print": {
            "sequence_id": self._next_seq(),
            "command": "project_file",
            "param": f"Metadata/plate_{plate}.gcode",
            "file": filename,
            "url": f"ftp:///{filename}",
            "md5": "",
            "project_id": "0",
            "profile_id": "0",
            "task_id": "0",
            "subtask_id": "0",
            "subtask_name": subtask_name,
            "bed_type": bed_type,
            "use_ams": use_ams,
            "ams_mapping": ams_mapping,
            "timelapse": timelapse,
            "bed_leveling": bed_leveling,
            "flow_cali": flow_cali,
            "vibration_cali": vibration_cali,
            "layer_inspect": layer_inspect,
        }})

    # --- state access ------------------------------------------------------
    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._state)

    # Fields that describe *the print currently on the bed* rather than the
    # machine. They belong to one job and mean nothing about the next one.
    _PER_PRINT_KEYS = ("mc_percent", "mc_remaining_time", "gcode_state",
                       "subtask_name", "layer_num", "total_layer_num")

    def forget_print_progress(self) -> None:
        """Drop the finished print's progress from the cache (#F03).

        The snapshot is delta-merged, so a key the printer doesn't re-send
        survives indefinitely — `mc_percent` holds 100 from the print that just
        finished until the printer next volunteers a value. The JobMonitor reads
        that number to decide a print is complete, so a job started in that
        window was concluded SUCCESS in a fraction of a second, crediting its
        objects, while the real print then ran untracked.

        Called when a print is started: at that moment the previous print's
        figures are known-stale, and absent ("we don't know yet") is the honest
        state to be in until the printer reports on the new one.
        """
        with self._lock:
            for key in self._PER_PRINT_KEYS:
                self._state.pop(key, None)

    # --- link health (#29) --------------------------------------------------
    def recent_disconnects(self, window: float = FLAP_WINDOW_S,
                           now: float | None = None) -> int:
        now = time.time() if now is None else now
        return sum(1 for t in self._disconnects if now - t <= window)

    def is_online(self, grace: float = 0.0, now: float | None = None) -> bool:
        """Is the printer *there* — tolerating a reconnect in progress.

        `self.connected` is paho's socket-level truth, and it is false for the
        second or two an automatic reconnect takes. Reporting that straight
        through is what produced the #29 symptom: on a 2 s status poll the card
        strobed between the printer's real state and OFFLINE, and the JobMonitor
        (which skips offline printers so it never invents failures) stopped
        watching the print on every blip — so completion detection got *worse*
        the more the link flapped. Inside the grace window we keep saying online
        and keep serving the cached snapshot, which is what someone looking at
        the card means by the question. A printer that is genuinely powered off
        still goes OFFLINE, one grace window later.
        """
        if self.connected:
            return True
        # Never connected ⇒ never online, whatever the grace: a wrong IP or access
        # code must not spend its first 15 s claiming to be up.
        if grace <= 0 or not self.ever_connected or self.last_disconnect_at is None:
            return False
        now = time.time() if now is None else now
        return (now - self.last_disconnect_at) < grace

    def link_info(self, now: float | None = None) -> dict:
        """Diagnostics for the card + API: how solid is this link, really."""
        now = time.time() if now is None else now
        return {
            "connected": self.connected,
            "reconnects": self.reconnects,
            "flapping": self.recent_disconnects(now=now) >= FLAP_THRESHOLD,
            "recent_disconnects": self.recent_disconnects(now=now),
            "last_error": self.last_error,
            "last_disconnect_reason": self.last_disconnect_reason,
            "report_age_s": (round(now - self.last_report_at, 1)
                             if self.last_report_at else None),
        }
