"""Printer CRUD — framework-agnostic DB logic."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from printers.models import Printer
from printers.schemas import PrinterCreate, PrinterUpdate


def list_printers(db: Session) -> list[Printer]:
    return list(db.scalars(select(Printer).order_by(Printer.name)))


def get(db: Session, printer_id: int) -> Printer | None:
    return db.get(Printer, printer_id)


def get_by_name(db: Session, name: str) -> Printer | None:
    return db.scalar(select(Printer).where(Printer.name == name))


def create(db: Session, data: PrinterCreate) -> Printer:
    printer = Printer(
        name=data.name,
        model=data.model,
        ip_address=data.ip_address,
        access_code=data.access_code,
        serial=data.serial,
        enabled=data.enabled,
    )
    db.add(printer)
    db.commit()
    db.refresh(printer)
    return printer


def update(db: Session, printer: Printer, data: PrinterUpdate) -> Printer:
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(printer, field, value)
    db.commit()
    db.refresh(printer)
    return printer


def delete(db: Session, printer: Printer) -> None:
    db.delete(printer)
    db.commit()
