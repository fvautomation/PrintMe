"""Per-printer MQTT client wrapper.

One instance per printer, owned by PrinterManager. Paho runs its own network
thread (loop_start) — that IS the daemon thread from architecture.md's background
model. Maintains a merged live-state snapshot (reports are deltas) behind a lock,
auto-discovers the serial from the report topic, and sends control commands.
"""
from __future__ import annotations

import json
import logging
import ssl
import threading
import time

import paho.mqtt.client as mqtt

from core.config import settings

logger = logging.getLogger(__name__)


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

        self._client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"printme-{printer_id}",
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
        try:
            self._client.loop_stop()
            self._client.disconnect()
        except Exception:  # noqa: BLE001
            pass

    # --- paho callbacks ----------------------------------------------------
    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if reason_code != 0:
            self.last_error = f"connect refused: {reason_code}"
            logger.warning("printer %s: %s", self.printer_id, self.last_error)
            return
        self.connected = True
        self.last_error = None
        # Subscribe by wildcard so we discover the serial even if unset.
        client.subscribe("device/+/report")
        if self.serial:
            self.request_pushall()
        logger.info("printer %s: MQTT connected", self.printer_id)

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code,
                       properties=None):
        self.connected = False
        logger.info("printer %s: MQTT disconnected (%s)", self.printer_id, reason_code)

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
            with self._lock:
                self._state.update(payload["print"])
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
