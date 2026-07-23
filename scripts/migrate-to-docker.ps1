# One-time migration of PrintMe runtime data (SQLite DB + uploads) from the
# bare-Python layout into the Docker named volume `printme-data`.
#
# Run from the project root in PowerShell, AFTER stopping the bare-Python app
# (so SQLite is quiescent — a live WAL copy can be inconsistent):
#     .\scripts\migrate-to-docker.ps1
#
# go2rtc.yaml is NOT migrated on purpose — the camera manager regenerates it on boot.

$ErrorActionPreference = 'Stop'

$SrcStorage = 'C:/Users/joel.otten/AppData/Local/PrintMe/storage'
$Volume     = 'printme-data'

if (-not (Test-Path $SrcStorage)) {
    throw "Source storage not found at $SrcStorage — nothing to migrate."
}

Write-Host "1/3  Ensuring the app is stopped (SQLite must be quiescent)..."
docker compose stop 2>$null   # no-op if the container was never started

Write-Host "2/3  Creating the named volume (no-op if it already exists)..."
docker volume create $Volume | Out-Null

Write-Host "3/3  Copying $SrcStorage -> volume:$Volume/storage ..."
# Helper container mounts the volume + the host storage dir (read-only) and copies.
# cp -a preserves the app.db plus the uploads/ tree.
docker run --rm `
    -v "${Volume}:/data" `
    -v "${SrcStorage}:/src:ro" `
    busybox sh -c "mkdir -p /data/storage && cp -a /src/. /data/storage/ && ls -la /data/storage"

Write-Host ""
Write-Host "Done. Start the stack with:  docker compose up -d --build"
