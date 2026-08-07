# Bambu LAN Protocol Notes (target: H2 series, 2026)

Implementation reference for the `printers/` package and the Phase 0 spike.
All of this assumes **LAN Mode → Developer Mode** on the printer (see below).

## Required printer mode

Local control (MQTT write, FTP, camera) works **only** in **LAN Mode → Developer
Mode**, the opt-in mode Bambu shipped after the Jan-2025 authorization backlash.
It disables the "Authorization Control System"/Bambu Connect and accepts commands
authenticated solely by the LAN **access code** — fully offline, no account.

Enable on printer: Settings → WLAN/Network → toggle **LAN-only Mode** on →
power-cycle → enable the **Developer Mode** toggle that appears.

Developer Mode minimum firmware:
- X1/X1C/X1E: 01.08.03.00+ · P1P/P1S: 01.08.02.00+ · A1/A1 mini: 01.05.00.00+
- **H2D: 01.01.00.01+** (latest documented 01.03.00.00) · P2: built in

> **Cloud mode blocks third-party writes** and throttles reads — do not use it.
> The real ongoing risk is firmware **auto-OTA** silently changing behavior;
> keep printers in LAN-only Developer Mode and watch release notes.

## MQTT (control + telemetry)

- Host = printer IP · Port `8883` · **TLS, self-signed** → `ssl.CERT_NONE`.
- Username `bblp` · Password = LAN access code.
- Subscribe telemetry: `device/<SERIAL>/report`
- Publish commands:  `device/<SERIAL>/request`
- `sequence_id` increments per command; the matching `report` echoes it.

**On connect, request a full snapshot** (reports are otherwise deltas — cache & merge):
```json
{"pushing":{"sequence_id":"0","command":"pushall"}}
```
Reports tag themselves: `push_status` with **`msg: 0`** is the complete state,
**`msg: 1`** an incremental delta. A full push must **replace** the cache, not merge
into it — merging can only add and overwrite keys, so a field the printer has since
dropped (a cleared `hms` alert) would otherwise stick in the cache forever. Note that
**command acknowledgements also arrive under `print`** (`{"command":"pause",
"result":"success"}`) with no `msg` at all, so gate the replace on
`command == "push_status"`, never on "isn't a delta".

**Start print from a `.gcode.3mf` already uploaded (FTPS) to the printer.**
⚠️ **H2D-verified format** — `file:///mnt/sdcard/...` is REJECTED on the H2 series
with `print_error 0x05008002` ("unsupported print file path or name"); the H2 has
no `/mnt/sdcard` mount. Use `ftp:///<name>` + a `file` field + the id fields:
```json
{"print":{"sequence_id":"N","command":"project_file",
  "param":"Metadata/plate_1.gcode",
  "file":"<filename>.gcode.3mf",
  "url":"ftp:///<filename>.gcode.3mf",
  "md5":"",
  "project_id":"0","profile_id":"0","task_id":"0","subtask_id":"0",
  "subtask_name":"job","bed_type":"auto",
  "use_ams":true,"ams_mapping":[0],
  "timelapse":false,"bed_leveling":true,
  "flow_cali":false,"vibration_cali":true,"layer_inspect":false}}
```
- `param` = plate gcode path *inside* the 3mf (`Metadata/plate_N.gcode`).
- `url` = `ftp:///<name>` (FTP root). Raw gcode uses `command:"gcode_file"`.
- `ams_mapping`: array indexed by the print's filament order, value = AMS tray
  (Bambu sliced filament `id` is 1-based → tray = id−1). No AMS: `use_ams:false`,
  `ams_mapping:[255]`. `use_ams:true` with NO mapping is rejected.

**Clear a FAILED/error state** (blocks the next job otherwise; = touchscreen "Clear"):
```json
{"print":{"sequence_id":"N","command":"clean_print_error","subtask_id":"0"}}
```
This drops the printer's **latched** error state. It is not an alert mute: an HMS
entry describing a live condition (door open, runout) is re-reported until the
condition itself is resolved. Follow the clear with a `pushall` — otherwise the
cleared fields don't reach the cache until the printer next volunteers them.

**print_error format:** 32-bit `MMMM_CCCC` — high half = module, low half = code.
Module `0500` = print/file/storage (never hardware). `0x05008002` = bad file path.

**Pause / Resume / Stop:**
```json
{"print":{"sequence_id":"N","command":"pause","param":""}}
{"print":{"sequence_id":"N","command":"resume","param":""}}
{"print":{"sequence_id":"N","command":"stop","param":""}}
```

**Print speed** — four discrete profiles, *not* a free percentage:
```json
{"print":{"sequence_id":"N","command":"print_speed","param":"2"}}
```
| `param` / `spd_lvl` | Profile | nominal `spd_mag` |
|---|---|---|
| `1` | Silent | 50 |
| `2` | Standard | 100 |
| `3` | Sport | 124 |
| `4` | Ludicrous | 166 |

- `param` is the level **as a string**. Accepted while printing (it takes effect
  immediately) and while idle (sets the profile the next print starts in).
- The printer reports the active profile back as `spd_lvl` and the live feed-rate
  multiplier as `spd_mag`. Both are in `push_status`, so follow a change with a
  `pushall` if you want the new value without waiting for the next report.
- `spd_lvl` may arrive as a JSON number or string — parse loosely.
- Ludicrous is model/firmware dependent; a printer that doesn't offer it echoes
  back the level it actually took, which is why the UI reads `spd_lvl` rather than
  assuming the command stuck.

**Telemetry fields** (under `print` in `report`):
- Temps: `nozzle_temper`, `nozzle_target_temper`, `bed_temper`, `bed_target_temper`, `chamber_temper`
- Progress: `mc_percent`, `mc_remaining_time` (min), `layer_num`, `total_layer_num`
- State: `gcode_state` (IDLE/RUNNING/PAUSE/FINISH/FAILED), `mc_print_stage`
- Speed: `spd_lvl` (1–4 profile), `spd_mag` (feed-rate %)
- Errors: `print_error`, `mc_print_error_code`
- AMS: `ams.ams[<unit>].tray[<slot>]` → `tray_type`, `tray_color` (hex RGBA),
  `nozzle_temp_min/max`, active tray id. **H2D: dual nozzle + multi-AMS — iterate
  arrays, never assume one tray/nozzle.** (Least-documented area — validate on real H2D.)

## File upload (FTPS)

- Implicit TLS, port `990`, user `bblp`, pass = access code, self-signed (no verify).
- Server is **vsFTPd 3.0.5** (`SYST` → `UNIX Type: L8`). `FEAT`: EPRT, EPSV, MDTM,
  PASV, PBSZ, PROT, REST STREAM, SIZE, TVFS, UTF8 — no MLSD, so listings are `LIST`.
- FTP root = the SD card, and the **root is the right place** to upload sliced files
  (H2S-verified 2026-08-07 — there is no `model/` on this firmware). The firmware
  keeps `cache/`, `model/`, `timelapse/`, `logger/`, `image/` on a mounted card.
- **`553 Could not create file` on STOR means storage, not protocol** (#37). vsftpd
  answers 553 whenever `open()` fails, so it covers a missing card, a full card and
  a read-only one alike. Tell them apart by listing the root: `LIST -a` returning
  only `.` and `..`, with none of the firmware folders present, is the bare mount
  point — no card is mounted. That was the real cause on the H2S; the same printer
  had accepted transfers for weeks beforehand. `printers.ftp_client._storage_hint`
  does exactly this probe and turns it into the message the user gets.
- Format: **`.gcode.3mf`** — Bambu Studio "Export plate sliced file". Gcode embedded
  per plate at `Metadata/plate_N.gcode`; also carries AMS mapping + plate settings.

## Camera

- **H2D / X1 / P2:** RTSP over TLS — `rtsps://<ip>:322/streaming/live/1`,
  user `bblp`, pass = access code. Enable **LAN Mode Liveview** on printer.
  Re-stream via **go2rtc** (source type `rtsp`) → WebRTC/HLS/MSE to browser.
  Known quirk: some H.264 shows garbled in go2rtc unless transcoded via ffmpeg.
- **P1 / A1:** no RTSP — proprietary JPEG over TCP `6000` (~1–5 FPS). Needs a
  bridge (e.g. `synman/bambu-go2rtc`, source type `chamber_image`). *(Not our target.)*

## Libraries

- **Primary: `bambulabs_api`** (MIT, actively released — v2.6.6 2026-01-31). Standalone:
  local MQTT control + FTP upload + telemetry + start/pause/stop.
  Caveat: **H2D marked untested** — expect to patch AMS/dual-nozzle parsing.
- **Reference: `pybambu`** (inside `greghesp/ha-bambulab`, very active). Most complete/
  correct field parsing and model coverage incl. H2D. Mine it for quirks; the standalone
  PyPI package lags, so vendor logic rather than depend on it.

## Gotchas

- Starting a print does **not** require cloud in Developer Mode.
- Self-signed TLS on all three ports (8883/990/322) — relax verification everywhere.
- Telemetry is delta-based — `pushall` on connect + occasional heartbeat, then merge.
- Don't spam MQTT — the broker is lightweight and stalls under frequent polling.
- Access code can reset to all-zeros after firmware changes — toggle LAN-only to regen;
  handle auth failures by re-prompting for the code.
- **Give every connection a unique MQTT client id.** The broker evicts an existing
  session when a new connection presents the same id, so two clients sharing one
  (two app instances, or a restart whose old session hasn't timed out) knock each
  other off in a loop that looks exactly like a flaky network — connect, a few
  seconds, disconnect, repeat (#29).
- A CONNACK refusal (`reason_code 5`, "not authorized" = wrong access code) also
  fires paho's `on_disconnect`. Don't count it as a lost session.

_Sources: OpenBambuAPI (Doridian), ha-bambulab/pybambu, bambulabs_api, SimplyPrint
Developer-Mode guide, Bambu wiki H2D firmware history, synman/bambu-go2rtc. Compiled 2026-07-22._
