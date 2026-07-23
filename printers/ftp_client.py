"""FTPS (implicit TLS) transfer to a Bambu printer's SD card.

Bambu enforces TLS session reuse on the data channel ("522 session reuse
required") — stock ftplib fails, so ntransfercmd wraps the data socket with the
control connection's TLS session. Proven in the Phase 0 spike.
"""
from __future__ import annotations

import ftplib
import logging
import ssl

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
    ftp.connect(ip, 990)
    ftp.login("bblp", access_code)
    ftp.prot_p()
    return ftp


def upload(ip: str, access_code: str, local_path: str, remote_name: str) -> None:
    """Upload local_path to the SD card root as remote_name."""
    ftp = _connect(ip, access_code)
    try:
        with open(local_path, "rb") as fh:
            ftp.storbinary(f"STOR {remote_name}", fh)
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
    ftp = _connect(ip, access_code)
    try:
        ftp.delete(remote_name)
    finally:
        try:
            ftp.quit()
        except Exception:  # noqa: BLE001
            pass
