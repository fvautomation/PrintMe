"""PrinterManager — singleton owning one MQTT client per enabled printer.

Imported as a module global (not stored on the app), per architecture.md. The
DB is the source of truth; `sync()` reconciles live clients against it.
"""
from __future__ import annotations

import logging
import threading

from sqlalchemy import select

from core.config import settings
from core.database import SessionLocal
from printers import speed as speed_profiles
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
        # is_online, not client.connected: a reconnect in flight is not the printer
        # going away, and every consumer of this (the cards, the JobMonitor) was
        # treating it as if it were (#29).
        return parse_status(
            printer_id, client.snapshot(),
            online=client.is_online(settings.printer_offline_grace),
            link=client.link_info(),
        )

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
            "clear_errors": client.clean_print_error,
        }.get(action)
        if not (fn and fn()):
            return False
        if action == "clear_errors":
            # Follow with a full push: clearing is only half the job if the UI
            # keeps rendering the alert until the printer next volunteers its
            # error fields. The full snapshot also drops stale `hms` entries,
            # since it replaces the cache rather than merging (#30).
            client.request_pushall()
        return True

    def set_speed(self, printer_id: int, *, level: int | None = None,
                  step: int | None = None) -> int | None:
        """Apply a speed profile, absolutely (`level`) or relatively (`step`).

        Returns the level actually sent, or None if it couldn't be: no client, or
        a `step` on a printer that hasn't reported its current level yet. The
        relative case is resolved here rather than in the browser so it always
        steps from live telemetry — the card's displayed value can be a poll old,
        and two quick clicks would otherwise both step from the same stale number.
        """
        client = self._clients.get(printer_id)
        if client is None:
            return None
        if level is None:
            current = speed_profiles.level_of(client.snapshot())
            if current is None:
                return None
            level = speed_profiles.clamp(current + (step or 0))
        if not speed_profiles.is_valid(level):
            return None
        if not client.set_speed(level):
            return None
        # Same reasoning as clear_errors: ask for a full snapshot so the new
        # `spd_lvl` shows up on the next poll instead of whenever the printer next
        # volunteers it, which is what makes the button feel like it did something.
        client.request_pushall()
        return level


# Module-global singleton.
manager = PrinterManager()
