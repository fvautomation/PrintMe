"""Download one .gcode.3mf from the printer SD card and dump its structure,
so the parser is built against a real Bambu Studio H2D export.

usage: python spikes/inspect_3mf.py <ip> <code> "<remote filename>"
"""
from __future__ import annotations

import io
import sys
import zipfile

from spike_bambu import ImplicitFTP_TLS, _insecure_ctx  # reuse spike helpers


def main(ip: str, code: str, remote: str) -> None:
    ftp = ImplicitFTP_TLS(context=_insecure_ctx())
    ftp.timeout = 30
    ftp.connect(ip, 990)
    ftp.login("bblp", code)
    ftp.prot_p()
    buf = io.BytesIO()
    ftp.retrbinary(f"RETR {remote}", buf.write)
    ftp.quit()
    data = buf.getvalue()
    print(f"downloaded {len(data)} bytes")

    zf = zipfile.ZipFile(io.BytesIO(data))
    print("\n=== archive entries ===")
    for n in zf.namelist():
        print(f"  {zf.getinfo(n).file_size:>10}  {n}")

    for cfg in ("Metadata/slice_info.config", "Metadata/model_settings.config"):
        if cfg in zf.namelist():
            print(f"\n=== {cfg} ===")
            print(zf.read(cfg).decode("utf-8", "replace")[:4000])


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3])
