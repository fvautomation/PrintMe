"""PrinterManager — singleton owning one MQTT client per enabled printer.

Imported as a module global (not stored on the app), per architecture.md. The
DB is the source of truth; `sync()` reconciles live clients against it.
"""
from __future__ import annotations

import logging
import threading

from sqlalchemy import select

from core.database import SessionLocal
from printers.models import Printer
from printers.mqtt_client import PrinterMQTTClient
from printers.schemas import PrinterStatus
from printers.status import parse_status

logger = logging.getLogger(__name__)


class PrinterManager:
    def __init__(self) -> None:
        self._clients: dict[int, PrinterMQTTClient] = {}
        self._lock = threading.Lock()

    # --- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        logger.info("PrinterManager starting")
        self.sync()

    def stop(self) -> None:
        logger.info("PrinterManager stopping")
        with self._lock:
            for client in self._clients.values():
                client.stop()
            self._clients.clear()

    def sync(self) -> None:
        """Reconcile live clients with the enabled printers in the DB."""
        with SessionLocal() as db:
            printers = {p.id: p for p in db.scalars(
                select(Printer).where(Printer.enabled.is_(True))
            )}

        with self._lock:
            # Stop clients for printers no longer enabled/present or reconfigured.
            for pid in list(self._clients):
                p = printers.get(pid)
                client = self._clients[pid]
                if p is None or client.ip != p.ip_address or \
                        client.access_code != p.access_code:
                    client.stop()
                    del self._clients[pid]

            # Start clients for newly enabled printers.
            for pid, p in printers.items():
                if pid not in self._clients:
                    client = PrinterMQTTClient(
                        printer_id=pid,
                        ip=p.ip_address,
                        access_code=p.access_code,
                        serial=p.serial,
                        on_serial=self._persist_serial,
                    )
                    self._clients[pid] = client
                    client.start()

    # --- callbacks ---------------------------------------------------------
    def _persist_serial(self, printer_id: int, serial: str) -> None:
        with SessionLocal() as db:
            p = db.get(Printer, printer_id)
            if p and p.serial != serial:
                p.serial = serial
                db.commit()
                logger.info("printer %s: persisted serial %s", printer_id, serial)

    # --- queries -----------------------------------------------------------
    def status(self, printer_id: int | None) -> PrinterStatus | None:
        # None = no printer (an unassigned backlog job, #13) -> no status at all,
        # which is distinct from a known printer that happens to be offline.
        if printer_id is None:
            return None
        client = self._clients.get(printer_id)
        if client is None:
            return PrinterStatus(printer_id=printer_id, online=False)
        return parse_status(printer_id, client.snapshot(), online=client.connected)

    def get_client(self, printer_id: int) -> PrinterMQTTClient | None:
        return self._clients.get(printer_id)

    def command(self, printer_id: int, action: str) -> bool:
        client = self._clients.get(printer_id)
        if client is None:
            return False
        fn = {
            "pause": client.pause,
            "resume": client.resume,
            "stop": client.stop_print,
            "pushall": client.request_pushall,
        }.get(action)
        return bool(fn and fn())


# Module-global singleton.
manager = PrinterManager()
