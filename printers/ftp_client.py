"""FTPS (implicit TLS) transfer to a Bambu printer's SD card.

Bambu enforces TLS session reuse on the data channel ("522 session reuse
required") — stock ftplib fails, so ntransfercmd wraps the data socket with the
control connection's TLS session. Proven in the Phase 0 spike.
"""
from __future__ import annotations

import ftplib
import logging
import ssl

from core.config import settings
from printers.mqtt_client import insecure_tls_context

logger = logging.getLogger(__name__)


class BambuFTP(ftplib.FTP_TLS):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("context", insecure_tls_context())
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
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(
                conn, server_hostname=self.host, session=self.sock.session,
            )
        return conn, size


def _connect(ip: str, access_code: str, timeout: int = 30) -> BambuFTP:
    ftp = BambuFTP()
    ftp.timeout = timeout
    ftp.connect(ip, settings.bambu_ftp_port)
    ftp.login("bblp", access_code)
    ftp.prot_p()
    return ftp


def _check_remote_name(remote_name: str) -> None:
    """Reject a remote name that would break out of its FTP command.

    Names originate from user-supplied uploads. files.service sanitizes them on
    the way in; this is the chokepoint check so any other caller can't
    reintroduce CRLF command injection or a path escape.
    """
    if not remote_name or remote_name.strip() != remote_name:
        raise ValueError(f"unsafe FTP remote name: {remote_name!r}")
    if any(ch in remote_name for ch in ("\r", "\n", "/", "\\")):
        raise ValueError(f"unsafe FTP remote name: {remote_name!r}")
    if not all(ch.isprintable() for ch in remote_name):
        raise ValueError(f"unsafe FTP remote name: {remote_name!r}")


class FtpStorageError(Exception):
    """The printer refused to create the file, with the reason worked out (#37)."""


# Folders the firmware keeps on a mounted card. A root holding none of them and
# no files is the bare mount point — nothing is mounted on it.
_FIRMWARE_DIRS = ("cache", "model", "timelapse", "logger", "image")


def _storage_hint(ftp: BambuFTP) -> str:
    """Why a STOR was refused, worked out from the root listing (#37).

    `553 Could not create file` is vsftpd reporting that open() failed, and it
    says nothing about which of the handful of causes it was. Whoever is standing
    at the printer needs the cause, so this reads the root back — a listing is
    the one piece of evidence that separates "no card" from "card full".

    Observed on an H2S: root listed as a link-count-2 directory containing only
    `.` and `..`, no `cache`/`model`/`timelapse`, and every write 553ing. The card
    had been pulled; transfers to the same printer had worked for weeks before.
    """
    try:
        entries = [e.rsplit("/", 1)[-1] for e in ftp.nlst()]
    except Exception:  # noqa: BLE001 — a diagnosis must never mask the real error
        return ("Usual causes: no microSD card in the printer, a full card, or a "
                "write-protected one.")
    visible = [e for e in entries if e not in (".", "..")]
    if not visible:
        return ("The printer's storage reads as empty: none of the folders the "
                f"firmware keeps on a card ({', '.join(_FIRMWARE_DIRS[:3])}) are "
                "there, which is what a missing or unmounted microSD card looks "
                "like. Reseat the card, or insert one, and try again.")
    return (f"The printer's storage holds {len(visible)} item(s) but would not "
            "accept another — most likely full, or the card is write-protected.")


def upload(ip: str, access_code: str, local_path: str, remote_name: str) -> None:
    """Upload local_path to the SD card root as remote_name."""
    _check_remote_name(remote_name)
    ftp = _connect(ip, access_code)
    try:
        try:
            with open(local_path, "rb") as fh:
                ftp.storbinary(f"STOR {remote_name}", fh)
        except ftplib.error_perm as exc:
            # A 5xx here is the printer *answering*, not the link breaking, so the
            # control connection is still good enough to ask it what's wrong.
            logger.warning("upload of %r to %s refused: %s", remote_name, ip, exc)
            raise FtpStorageError(f"{exc} {_storage_hint(ftp)}") from exc
        logger.info("uploaded %s -> %s:%s", remote_name, ip, remote_name)
    finally:
        try:
            ftp.quit()
        except Exception:  # noqa: BLE001
            pass


def list_files(ip: str, access_code: str) -> list[str]:
    ftp = _connect(ip, access_code)
    try:
        return ftp.nlst()
    finally:
        try:
            ftp.quit()
        except Exception:  # noqa: BLE001
            pass


def delete(ip: str, access_code: str, remote_name: str) -> None:
    _check_remote_name(remote_name)
    ftp = _connect(ip, access_code)
    try:
        ftp.delete(remote_name)
    finally:
        try:
            ftp.quit()
        except Exception:  # noqa: BLE001
            pass
