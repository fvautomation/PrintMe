from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

from printers import speed as speed_profiles


class PrinterCreate(BaseModel):
    name: str
    model: str = "H2D"
    ip_address: str
    access_code: str
    serial: str | None = None
    enabled: bool = True


class PrinterUpdate(BaseModel):
    name: str | None = None
    model: str | None = None
    ip_address: str | None = None
    access_code: str | None = None
    enabled: bool | None = None


class PrinterRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    model: str
    ip_address: str
    serial: str | None
    enabled: bool
    # access_code is intentionally NOT exposed in read responses.


class AMSTray(BaseModel):
    unit: int
    slot: int
    type: str | None = None
    color: str | None = None
    empty: bool = True


class HMSError(BaseModel):
    """One decoded Health-Management-System alert (see printers/errors.py)."""
    code: str                # canonical "HMS_0300_0100_0002_0007"
    severity: str            # fatal | serious | common | info | unknown
    attr: int
    raw_code: int
    url: str                 # Bambu wiki page for the exact wording


class PrinterLink(BaseModel):
    """MQTT link health (#29) — a separate question from what the printer is doing.

    `online` above is deliberately forgiving of a reconnect in progress, so the
    honest detail lives here: how often the link has dropped, why it dropped last,
    and how stale the telemetry is. Without this a flapping link was invisible
    except as a strobing badge nobody could quantify.
    """
    connected: bool = False          # socket-level truth right now
    reconnects: int = 0              # since this client was created
    recent_disconnects: int = 0      # within the flap window
    flapping: bool = False           # recent_disconnects over the threshold
    last_error: str | None = None    # e.g. "connect refused: 5" (bad access code)
    last_disconnect_reason: str | None = None
    report_age_s: float | None = None


class PrinterStatus(BaseModel):
    """Normalized live status derived from the raw MQTT report."""
    printer_id: int
    online: bool = False
    gcode_state: str | None = None       # IDLE / RUNNING / PAUSE / FINISH / FAILED
    stage: int | None = None
    nozzle_temp: float | None = None
    nozzle_target: float | None = None
    bed_temp: float | None = None
    bed_target: float | None = None
    chamber_temp: float | None = None
    progress_pct: int | None = None
    remaining_min: int | None = None
    layer_num: int | None = None
    total_layers: int | None = None
    print_error: int | None = None
    error_code: str | int | None = None
    # Decoded active print-fault code (hex string) and HMS alert list (#14).
    print_error_text: str | None = None
    hms: list[HMSError] = Field(default_factory=list)
    subtask_name: str | None = None
    ams: list[AMSTray] = Field(default_factory=list)
    # Print-speed profile (#28): the printer's own `spd_lvl` / `spd_mag`, plus the
    # decoded label — same shape as print_error / print_error_text above.
    speed_level: int | None = None
    speed_name: str | None = None
    speed_mag: int | None = None
    link: PrinterLink | None = None

    @property
    def has_alerts(self) -> bool:
        return bool(self.hms or self.print_error_text)


class CommandRequest(BaseModel):
    action: str  # pause | resume | stop | pushall | clear_errors


class SpeedRequest(BaseModel):
    """Set the print-speed profile, absolutely or by a step (#28).

    Two shapes because they answer different questions. `level` is "put it on
    Sport" (the card's segmented state). `step` is "faster"/"slower", which needs
    the printer's *current* level to resolve — done server-side, against the live
    telemetry, so two quick clicks can't both compute from the same stale value
    the browser happened to be holding.
    """
    level: int | None = None
    step: int | None = None

    @model_validator(mode="after")
    def _exactly_one(self):
        if (self.level is None) == (self.step is None):
            raise ValueError("Provide exactly one of 'level' or 'step'")
        if self.level is not None and not speed_profiles.is_valid(self.level):
            raise ValueError(
                f"level must be {speed_profiles.MIN_LEVEL}–{speed_profiles.MAX_LEVEL}")
        if self.step is not None and self.step not in (-1, 1):
            raise ValueError("step must be -1 or 1")
        return self


class SpeedResponse(BaseModel):
    level: int
    name: str | None = None


class PrinterWithStatus(PrinterRead):
    status: PrinterStatus | None = None
