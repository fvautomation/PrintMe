"""Normalize a raw Bambu MQTT `print` report into a PrinterStatus.

Isolated + framework-agnostic so it can be unit-tested against captured payloads
(important for H2D, where field coverage across libraries is thin)."""
from __future__ import annotations

from printers.errors import format_print_error, parse_hms
from printers.schemas import AMSTray, HMSError, PrinterStatus


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _i(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def parse_status(printer_id: int, raw: dict, online: bool) -> PrinterStatus:
    trays: list[AMSTray] = []
    ams = raw.get("ams")
    if isinstance(ams, dict):
        for unit in ams.get("ams", []) or []:
            unit_id = _i(unit.get("id")) or 0
            for tray in unit.get("tray", []) or []:
                ttype = tray.get("tray_type") or None
                trays.append(AMSTray(
                    unit=unit_id,
                    slot=_i(tray.get("id")) or 0,
                    type=ttype,
                    color=(tray.get("tray_color") or None),
                    empty=not bool(ttype),
                ))

    hms = [HMSError(**a) for a in parse_hms(raw.get("hms"))]
    print_error_text = format_print_error(
        raw.get("print_error"), raw.get("mc_print_error_code"))

    return PrinterStatus(
        printer_id=printer_id,
        online=online,
        gcode_state=raw.get("gcode_state"),
        stage=_i(raw.get("mc_print_stage")),
        nozzle_temp=_f(raw.get("nozzle_temper")),
        nozzle_target=_f(raw.get("nozzle_target_temper")),
        bed_temp=_f(raw.get("bed_temper")),
        bed_target=_f(raw.get("bed_target_temper")),
        chamber_temp=_f(raw.get("chamber_temper")),
        progress_pct=_i(raw.get("mc_percent")),
        remaining_min=_i(raw.get("mc_remaining_time")),
        layer_num=_i(raw.get("layer_num")),
        total_layers=_i(raw.get("total_layer_num")),
        print_error=_i(raw.get("print_error")),
        error_code=raw.get("mc_print_error_code"),
        print_error_text=print_error_text,
        hms=hms,
        subtask_name=raw.get("subtask_name"),
        ams=trays,
    )
