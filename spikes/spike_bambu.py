"""Phase 0 feasibility spike — throwaway, run manually.

Proves LAN connectivity to a real H2 printer in Developer Mode WITHOUT writing
anything to the printer:
  1. MQTT connect + auto-discover serial + pushall + parse telemetry
  2. FTPS (implicit TLS, 990) connect + login + LIST the SD card root (read-only)
  3. Camera reachability: TLS TCP connect to RTSP port 322

Usage:
  python spikes/spike_bambu.py <printer_ip> <access_code>
"""
from __future__ import annotations

import ftplib
import json
import socket
import ssl
import sys
import threading
import time

import paho.mqtt.client as mqtt


def _insecure_ctx() -> ssl.SSLContext:
    """Printers present a self-signed cert on every port — relax verification."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    # Bambu firmware negotiates older ciphers; broaden acceptance.
    try:
        ctx.set_ciphers("DEFAULT@SECLEVEL=0")
    except ssl.SSLError:
        pass
    return ctx


# --------------------------------------------------------------------------- #
# 1. MQTT telemetry
# --------------------------------------------------------------------------- #
def test_mqtt(ip: str, code: str, timeout: float = 25.0) -> None:
    print("\n=== [1/3] MQTT telemetry ===")
    state: dict = {}
    serial_holder: dict = {"serial": None}
    got_report = threading.Event()

    def on_connect(client, userdata, flags, reason_code, properties=None):
        if reason_code != 0:
            print(f"  ! connect refused: {reason_code}")
            return
        print("  connected. Subscribing to device/+/report ...")
        client.subscribe("device/+/report")

    def on_message(client, userdata, msg):
        # topic: device/<SERIAL>/report
        parts = msg.topic.split("/")
        if len(parts) >= 2 and serial_holder["serial"] is None:
            serial_holder["serial"] = parts[1]
            print(f"  discovered serial: {parts[1]}")
            # Ask for a full snapshot now that we know the serial.
            req = json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}})
            client.publish(f"device/{parts[1]}/request", req)
            print("  sent pushall")
        try:
            payload = json.loads(msg.payload.decode())
        except (ValueError, UnicodeDecodeError):
            return
        if "print" in payload:
            state.update(payload["print"])  # merge deltas
            got_report.set()

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="printme-spike")
    client.username_pw_set("bblp", code)
    client.tls_set_context(_insecure_ctx())
    client.on_connect = on_connect
    client.on_message = on_message

    try:
        client.connect(ip, 8883, keepalive=30)
    except Exception as exc:  # noqa: BLE001
        print(f"  FAIL: could not connect to {ip}:8883 — {exc!r}")
        return
    client.loop_start()

    deadline = time.time() + timeout
    while time.time() < deadline and (
        serial_holder["serial"] is None or not got_report.is_set()
    ):
        time.sleep(0.3)
    time.sleep(2.0)  # let a few deltas accumulate
    client.loop_stop()
    client.disconnect()

    if not state:
        print("  WARN: connected but no 'print' telemetry received "
              "(printer may be silent when fully idle — try again during a print).")
        return

    def g(k, d="—"):
        return state.get(k, d)

    print(f"  serial          : {serial_holder['serial']}")
    print(f"  gcode_state     : {g('gcode_state')}")
    print(f"  nozzle_temp     : {g('nozzle_temper')} / target {g('nozzle_target_temper')}")
    print(f"  bed_temp        : {g('bed_temper')} / target {g('bed_target_temper')}")
    print(f"  chamber_temp    : {g('chamber_temper')}")
    print(f"  progress        : {g('mc_percent')}%  remaining {g('mc_remaining_time')} min")
    print(f"  layer           : {g('layer_num')} / {g('total_layer_num')}")
    print(f"  print_error     : {g('print_error')}  code {g('mc_print_error_code')}")

    ams = state.get("ams", {})
    units = ams.get("ams", []) if isinstance(ams, dict) else []
    print(f"  AMS units       : {len(units)}")
    for u in units:
        for tray in u.get("tray", []):
            ttype = tray.get("tray_type") or "(empty)"
            color = tray.get("tray_color", "")
            print(f"      unit {u.get('id')} tray {tray.get('id')}: {ttype} #{color}")
    print("  MQTT: OK")


# --------------------------------------------------------------------------- #
# 2. FTPS (implicit TLS) — read-only LIST
# --------------------------------------------------------------------------- #
class ImplicitFTP_TLS(ftplib.FTP_TLS):
    """ftplib does explicit FTPS; Bambu uses implicit TLS on 990 — wrap on connect."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        # Bambu's FTPS server requires the data connection to REUSE the TLS
        # session negotiated on the control connection ("522 session reuse
        # required"). Stock ftplib starts a fresh session — wrap the data
        # socket with the control socket's session to satisfy it.
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(
                conn,
                server_hostname=self.host,
                session=self.sock.session,
            )
        return conn, size


def test_ftps(ip: str, code: str) -> None:
    print("\n=== [2/3] FTPS list (read-only) ===")
    ftp = ImplicitFTP_TLS(context=_insecure_ctx())
    ftp.timeout = 15
    try:
        ftp.connect(ip, 990)
        ftp.login("bblp", code)
        ftp.prot_p()
        print("  logged in. SD card root:")
        entries: list[str] = []
        ftp.retrlines("LIST", entries.append)
        for line in entries[:40]:
            print(f"    {line}")
        if not entries:
            print("    (empty)")
        print("  FTPS: OK")
    except Exception as exc:  # noqa: BLE001
        print(f"  FAIL: {exc!r}")
    finally:
        try:
            ftp.quit()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# 3. Camera reachability (RTSP port 322, TLS)
# --------------------------------------------------------------------------- #
def test_camera(ip: str) -> None:
    print("\n=== [3/3] Camera port (rtsps 322) ===")
    try:
        raw = socket.create_connection((ip, 322), timeout=8)
        ctx = _insecure_ctx()
        with ctx.wrap_socket(raw, server_hostname=ip) as tls:
            print(f"  TLS handshake OK — cipher {tls.cipher()[0]}")
        print("  Camera port reachable (full RTSP stream validated in Phase 5).")
    except Exception as exc:  # noqa: BLE001
        print(f"  FAIL/closed: {exc!r}  "
              "(enable 'LAN Mode Liveview' on the printer if this fails)")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("usage: python spikes/spike_bambu.py <printer_ip> <access_code>")
        raise SystemExit(2)
    ip_arg, code_arg = sys.argv[1], sys.argv[2]
    print(f"Spike against {ip_arg} (LAN Developer Mode)")
    test_mqtt(ip_arg, code_arg)
    test_ftps(ip_arg, code_arg)
    test_camera(ip_arg)
    print("\nDone.")
