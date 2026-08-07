"""A refused upload says what's wrong with the printer's storage (#37).

Reported as `File transfer failed: 553 Could not create file.` when starting a
print. That message is a dead end for whoever is standing at the machine: vsftpd
returns 553 whenever open() fails, so it covers a missing card, a full card and a
read-only one without distinguishing them.

The real case, diagnosed against the H2S over a read-only FTPS probe: login,
TLS and the data channel were all fine, and the FTP root listed as a
link-count-2 directory containing only `.` and `..` — no `cache`, `model` or
`timelapse`, the folders the firmware keeps on a mounted card. Transfers to that
same printer had worked for weeks beforehand. The microSD card was gone, which no
amount of app-side retrying fixes; the app's job is to say so.
"""
from __future__ import annotations

import ftplib

import pytest

from printers import ftp_client
from printers.ftp_client import FtpStorageError


class FakeFTP:
    """Just enough of BambuFTP for `upload` — the refusal and the follow-up."""

    def __init__(self, refuse: str | None = None, listing=(), nlst_raises=False):
        self.refuse = refuse
        self.listing = list(listing)
        self.nlst_raises = nlst_raises
        self.stored: list[str] = []
        self.quit_called = False

    def storbinary(self, cmd, fh):
        if self.refuse:
            raise ftplib.error_perm(self.refuse)
        self.stored.append(cmd)

    def nlst(self):
        if self.nlst_raises:
            raise ftplib.error_temp("425 Cannot open data connection.")
        return self.listing

    def quit(self):
        self.quit_called = True


@pytest.fixture
def local_file(tmp_path):
    p = tmp_path / "Door Shim.gcode.3mf"
    p.write_bytes(b"sliced")
    return str(p)


@pytest.fixture
def connect(monkeypatch):
    """Swap the real FTPS connection for a stub and hand back the stub used."""
    def _install(ftp: FakeFTP) -> FakeFTP:
        monkeypatch.setattr(ftp_client, "_connect", lambda *a, **k: ftp)
        return ftp
    return _install


REFUSAL = "553 Could not create file."


def test_an_empty_root_is_reported_as_a_missing_card(connect, local_file):
    """The observed failure: nothing mounted, so not one firmware folder exists."""
    ftp = connect(FakeFTP(refuse=REFUSAL, listing=[".", ".."]))

    with pytest.raises(FtpStorageError) as exc:
        ftp_client.upload("10.0.0.9", "code", local_file, "Door Shim.gcode.3mf")

    message = str(exc.value)
    assert "553" in message                      # the printer's own words survive
    assert "microSD" in message
    assert "cache" in message                    # names what should have been there
    assert ftp.quit_called


def test_a_root_with_files_is_reported_as_full(connect, local_file):
    """Same 553, opposite cause — the card is there and has no room."""
    ftp = connect(FakeFTP(refuse=REFUSAL,
                          listing=["cache", "model", "old.gcode.3mf"]))

    with pytest.raises(FtpStorageError) as exc:
        ftp_client.upload("10.0.0.9", "code", local_file, "Door Shim.gcode.3mf")

    message = str(exc.value)
    assert "3 item(s)" in message
    assert "full" in message
    assert "microSD" not in message              # don't send them after the card


def test_a_failed_follow_up_still_reports_the_refusal(connect, local_file):
    """The diagnosis is best-effort: if the listing also fails, the 553 and a
    generic cause list still have to reach the user."""
    ftp = connect(FakeFTP(refuse=REFUSAL, nlst_raises=True))

    with pytest.raises(FtpStorageError) as exc:
        ftp_client.upload("10.0.0.9", "code", local_file, "Door Shim.gcode.3mf")

    assert "553" in str(exc.value)
    assert "write-protected" in str(exc.value)


def test_a_successful_upload_is_untouched(connect, local_file):
    ftp = connect(FakeFTP())
    ftp_client.upload("10.0.0.9", "code", local_file, "Door Shim.gcode.3mf")
    assert ftp.stored == ["STOR Door Shim.gcode.3mf"]
    assert ftp.quit_called


def test_a_dropped_connection_is_not_dressed_up_as_a_storage_problem(connect,
                                                                     local_file):
    """Only a 5xx *reply* means the printer refused. A broken link is a different
    failure and must not be reported as a card that needs reseating."""
    class Dropped(FakeFTP):
        def storbinary(self, cmd, fh):
            raise ftplib.error_temp("421 Timeout.")

    connect(Dropped())
    with pytest.raises(ftplib.error_temp):
        ftp_client.upload("10.0.0.9", "code", local_file, "Door Shim.gcode.3mf")


def test_the_name_guard_still_runs_first(connect, local_file):
    """An unsafe name must never reach STOR, diagnosis or not."""
    connect(FakeFTP())
    with pytest.raises(ValueError):
        ftp_client.upload("10.0.0.9", "code", local_file, "evil\r\nDELE x.3mf")
