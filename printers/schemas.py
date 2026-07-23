from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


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

    @property
    def has_alerts(self) -> bool:
        return bool(self.hms or self.print_error_text)


class CommandRequest(BaseModel):
    action: str  # pause | resume | stop | pushall


class PrinterWithStatus(PrinterRead):
    status: PrinterStatus | None = None
