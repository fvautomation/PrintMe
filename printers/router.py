from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from auth.permissions import require_admin, require_operator, require_viewer
from camera.manager import manager as camera_manager
from core.database import get_db
from core.templates import templates
from printers import service
from printers.manager import manager
from printers.schemas import (
    CommandRequest,
    PrinterCreate,
    PrinterRead,
    PrinterStatus,
    PrinterUpdate,
    PrinterWithStatus,
)

router = APIRouter()

_VALID_ACTIONS = {"pause", "resume", "stop", "pushall"}


# --- HTML page ---
@router.get("/printers", response_class=HTMLResponse, include_in_schema=False,
            dependencies=[Depends(require_viewer)])
def printers_page(request: Request):
    return templates.TemplateResponse(request, "printers.html", {})


# --- JSON API ---
@router.get("/api/printers", response_model=list[PrinterWithStatus],
            dependencies=[Depends(require_viewer)])
def api_list(db: Session = Depends(get_db)):
    out: list[PrinterWithStatus] = []
    for p in service.list_printers(db):
        item = PrinterWithStatus.model_validate(p)
        item.status = manager.status(p.id)
        out.append(item)
    return out


@router.post("/api/printers", response_model=PrinterRead, status_code=201,
             dependencies=[Depends(require_admin)])
def api_create(data: PrinterCreate, db: Session = Depends(get_db)):
    if service.get_by_name(db, data.name):
        raise HTTPException(409, "A printer with that name already exists")
    printer = service.create(db, data)
    manager.sync()
    camera_manager.sync()
    return printer


@router.get("/api/printers/{printer_id}", response_model=PrinterWithStatus,
            dependencies=[Depends(require_viewer)])
def api_get(printer_id: int, db: Session = Depends(get_db)):
    printer = service.get(db, printer_id)
    if not printer:
        raise HTTPException(404, "Printer not found")
    item = PrinterWithStatus.model_validate(printer)
    item.status = manager.status(printer_id)
    return item


@router.put("/api/printers/{printer_id}", response_model=PrinterRead,
            dependencies=[Depends(require_admin)])
def api_update(printer_id: int, data: PrinterUpdate, db: Session = Depends(get_db)):
    printer = service.get(db, printer_id)
    if not printer:
        raise HTTPException(404, "Printer not found")
    if data.name is not None and data.name != printer.name:
        existing = service.get_by_name(db, data.name)
        if existing and existing.id != printer_id:
            raise HTTPException(409, "A printer with that name already exists")
    printer = service.update(db, printer, data)
    manager.sync()
    camera_manager.sync()
    return printer


@router.delete("/api/printers/{printer_id}", status_code=204,
               dependencies=[Depends(require_admin)])
def api_delete(printer_id: int, db: Session = Depends(get_db)):
    printer = service.get(db, printer_id)
    if not printer:
        raise HTTPException(404, "Printer not found")
    try:
        service.delete(db, printer)
    except service.PrinterInUseError as exc:
        raise HTTPException(409, str(exc))
    manager.sync()
    camera_manager.sync()


@router.get("/api/printers/{printer_id}/status", response_model=PrinterStatus,
            dependencies=[Depends(require_viewer)])
def api_status(printer_id: int, db: Session = Depends(get_db)):
    if not service.get(db, printer_id):
        raise HTTPException(404, "Printer not found")
    return manager.status(printer_id)


@router.post("/api/printers/{printer_id}/command",
             dependencies=[Depends(require_operator)])
def api_command(printer_id: int, cmd: CommandRequest, db: Session = Depends(get_db)):
    if not service.get(db, printer_id):
        raise HTTPException(404, "Printer not found")
    if cmd.action not in _VALID_ACTIONS:
        raise HTTPException(400, f"Unknown action '{cmd.action}'")
    ok = manager.command(printer_id, cmd.action)
    if not ok:
        raise HTTPException(503, "Printer not connected or command failed")
    return {"ok": True, "action": cmd.action}
