"""Build a PrintMe data snapshot from inside a container.

Not run directly on the host -- scripts/backup-data.ps1 invokes it as:

    docker run --rm -v <volume>:/data -v <outdir>:/backup \
        -v <repo>/scripts:/hostscripts:ro \
        -e ARCHIVE=printme-data-<utc>.tar.gz -e STAMP=<utc> \
        printme:latest python /hostscripts/snapshot-data.py

Pure Python on purpose: driving this through `sh -c '...'` from Windows
PowerShell 5.1 loses the embedded double quotes (native-argument mangling), and
piping the script to `sh` over stdin gets a UTF-8 BOM prepended, which silently
swallows the first line. A bind-mounted .py file has neither problem and runs the
same way from bash on a Linux host.

The DB is copied with SQLite's online-backup API, so the snapshot is consistent
even while the app is mid-print with an open WAL -- nothing has to be stopped.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tarfile
import tempfile
from pathlib import Path

DATA = Path("/data/storage")
DB = DATA / "app.db"
# Both file trees, because both are referenced by rows that travel in app.db:
# print_files -> uploads/, request_attachments -> request_uploads/. Backing up
# only one would restore a database full of downloads that 404.
UPLOADS = DATA / "uploads"
REQUEST_UPLOADS = DATA / "request_uploads"
OUT = Path("/backup")

# Row counts recorded in the manifest so a restore can be verified against the
# source. A missing table (older schema) is reported as null, not an error.
TABLES = ("parts", "print_files", "jobs", "printers", "users", "part_requests",
          "request_attachments")


def snapshot_db(dest: Path) -> dict[str, int | None]:
    """Consistent copy of app.db into dest; returns row counts of the copy."""
    src = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    dst = sqlite3.connect(dest)
    try:
        with dst:
            src.backup(dst)
        counts: dict[str, int | None] = {}
        cur = dst.cursor()
        for table in TABLES:
            try:
                counts[table] = cur.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.Error:
                counts[table] = None
        return counts
    finally:
        dst.close()
        src.close()


def upload_stats(*trees: Path) -> tuple[int, int]:
    files = total = 0
    for tree in trees:
        for root, _dirs, names in os.walk(tree):
            for name in names:
                files += 1
                total += os.path.getsize(os.path.join(root, name))
    return files, total


def main() -> None:
    archive = os.environ.get("ARCHIVE")
    if not archive:
        raise SystemExit("FATAL: ARCHIVE env var not set.")
    if not DB.exists():
        raise SystemExit(f"FATAL: no app.db at {DATA} -- nothing to back up.")
    # Created if absent so `tar.add` below always has something to add: a
    # snapshot taken before anyone attached a file must still restore cleanly.
    UPLOADS.mkdir(parents=True, exist_ok=True)
    REQUEST_UPLOADS.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        staged_db = Path(tmp) / "app.db"
        counts = snapshot_db(staged_db)
        files, total_bytes = upload_stats(UPLOADS, REQUEST_UPLOADS)

        summary = {"db_rows": counts, "upload_files": files, "upload_bytes": total_bytes}
        manifest = dict(
            summary,
            created_utc=os.environ.get("STAMP"),
            archive=archive,
            source_git_sha=os.environ.get("GIT_SHA"),
            source_build_time=os.environ.get("BUILD_TIME"),
        )
        manifest_path = Path(tmp) / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2))

        # compresslevel=1: uploads are .gcode.3mf (already-zipped), so heavier
        # settings burn CPU for almost nothing. The DB still shrinks well.
        # Member names are storage/... so restore is `tar xzf ... -C /data storage`.
        with tarfile.open(OUT / archive, "w:gz", compresslevel=1) as tar:
            tar.add(manifest_path, arcname="manifest.json")
            tar.add(staged_db, arcname="storage/app.db")
            tar.add(UPLOADS, arcname="storage/uploads")
            tar.add(REQUEST_UPLOADS, arcname="storage/request_uploads")

    print(json.dumps(summary))


if __name__ == "__main__":
    main()
