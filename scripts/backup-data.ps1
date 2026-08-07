# PrintMe -- snapshot the runtime data (SQLite DB + uploaded .gcode.3mf files) out
# of the Docker volume into one portable .tar.gz, ready to carry to another host
# and restore with scripts/restore-data.sh (Linux server) or restore-data.ps1.
#
# The DB is copied through SQLite's online-backup API from inside the printme
# image, so the snapshot is internally consistent WITHOUT stopping the app -- no
# interrupted print monitoring, no torn WAL. Uploads stream straight out of the
# volume. Safe to run while prints are going.
#
# What travels: app.db -- parts, print_files, jobs (the whole print log book,
# including externally-started prints), printers, users, part_requests,
# request_attachments -- plus BOTH file trees: uploads/ (the sliced .gcode.3mf
# library) and request_uploads/ (STEP/STL/3mf design files attached to a
# request). Each is pointed at by rows that travel in app.db, so leaving one out
# would restore a database full of downloads that 404. Nothing in the DB holds
# an absolute path (a file row stores only a uuid `stored_name`; the directory
# comes from STORAGE_DIR at runtime), so a snapshot taken on the Windows host
# restores cleanly onto a Linux server.
#
# What does NOT travel, on purpose:
#   go2rtc.yaml -- the camera manager regenerates it on boot.
#   app logs     -- they live in Docker's log driver, not in the volume. The print
#                  history that matters is rows in app.db, and those do travel.
#   .env         -- copy it by hand; re-check SECRET_KEY, ADMIN_PASSWORD and
#                  SESSION_HTTPS_ONLY for the new host.
#
# Run from the project root in PowerShell:
#     .\scripts\backup-data.ps1                      # -> .\backups\printme-data-<utc>.tar.gz
#     .\scripts\backup-data.ps1 -OutDir D:\to-server

[CmdletBinding()]
param(
    # Where to drop the archive. Empty means .\backups next to the repo root
    # (gitignored). Resolved in the body: $PSScriptRoot is not populated yet
    # while param defaults are evaluated under Windows PowerShell 5.1.
    [string] $OutDir = '',
    # Leave empty to auto-detect. Compose prefixes the project name, so the real
    # volume is e.g. printme_printme-data, not the printme-data key in the YAML.
    [string] $Volume = '',
    [string] $Container = 'printme',
    # Any image with Python 3 works; printme:latest is already on the host.
    [string] $Image  = 'printme:latest'
)

$ErrorActionPreference = 'Stop'

# --- Preflight -------------------------------------------------------------
# `docker ... ls --format` is used instead of `inspect` so a missing object is an
# empty result rather than stderr noise (which PS 5.1 turns into a terminating
# NativeCommandError).
$volumes = docker volume ls --format '{{.Name}}'
if ($LASTEXITCODE -ne 0) { throw "docker volume ls failed -- is Docker Desktop running?" }

if (-not $Volume) {
    # The container's own /data mount is authoritative -- it survives project
    # renames and COMPOSE_PROJECT_NAME overrides.
    $containers = docker ps -a --format '{{.Names}}'
    if (@($containers) -contains $Container) {
        # Quote-free Go template on purpose: PS 5.1 strips embedded double quotes
        # when calling a native exe, which would break `{{if eq .Destination "/data"}}`.
        $mounts = docker inspect -f '{{range .Mounts}}{{.Name}}={{.Destination}}{{println}}{{end}}' $Container
        $Volume = @($mounts) | Where-Object { $_ -like '*=/data' } |
            ForEach-Object { ($_ -split '=', 2)[0] } | Select-Object -First 1
    }
}
if (-not $Volume) {
    $candidates = @($volumes) | Where-Object { $_ -like '*printme-data' }
    if (@($candidates).Count -eq 1) { $Volume = @($candidates)[0] }
    elseif (@($candidates).Count -gt 1) {
        throw "Several candidate volumes ($($candidates -join ', ')). Pick one with -Volume."
    }
}
if (-not $Volume) { throw "No printme data volume found. Nothing to back up (has the stack ever run?)." }
if (@($volumes) -notcontains $Volume) { throw "Volume '$Volume' not found." }
Write-Host "Volume: $Volume"

$images = docker image ls --format '{{.Repository}}:{{.Tag}}'
if (@($images) -notcontains $Image) {
    throw "Image '$Image' not found. Build it first: .\scripts\deploy.ps1  (or docker compose build)"
}

if (-not $OutDir) { $OutDir = Join-Path $PSScriptRoot '..\backups' }
if (-not (Test-Path $OutDir)) { New-Item -ItemType Directory -Path $OutDir | Out-Null }
# Docker wants forward slashes for the bind mount source on Windows.
$outFull  = (Resolve-Path $OutDir).Path
$outMount = $outFull.Replace('\', '/')

$stamp   = (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ')
$archive = "printme-data-$stamp.tar.gz"

# --- Snapshot --------------------------------------------------------------
# The work happens in scripts/snapshot-data.py, bind-mounted into the container
# rather than passed as a `sh -c` string: PS 5.1 mangles double quotes in native
# arguments, and piping a script to sh over stdin gets a BOM prepended.
$scriptsMount = $PSScriptRoot.Replace('\', '/')

Write-Host "Snapshotting $Volume -> $outFull\$archive ..."
$out = docker run --rm `
    -v "${Volume}:/data" `
    -v "${outMount}:/backup" `
    -v "${scriptsMount}:/hostscripts:ro" `
    -e "ARCHIVE=$archive" `
    -e "STAMP=$stamp" `
    $Image python /hostscripts/snapshot-data.py

if ($LASTEXITCODE -ne 0) { throw "Snapshot failed (see the docker output above)." }

# --- Report ----------------------------------------------------------------
$archivePath = Join-Path $outFull $archive
$sizeMB = [math]::Round((Get-Item $archivePath).Length / 1MB, 2)

Write-Host ""
Write-Host "Wrote $archivePath ($sizeMB MB)"

$summary = @($out | Where-Object { $_ -match '^\{' }) | Select-Object -Last 1
if ($summary) {
    $s = $summary | ConvertFrom-Json
    Write-Host "Captured:"
    foreach ($p in $s.db_rows.PSObject.Properties) {
        Write-Host ("  {0,-14} {1} rows" -f $p.Name, $p.Value)
    }
    # Both file trees (uploads/ + request_uploads/) counted together.
    Write-Host ("  {0,-14} {1} files, {2} MB" -f 'files', $s.upload_files, [math]::Round($s.upload_bytes / 1MB, 2))
}

Write-Host ""
Write-Host "To move it to the server:"
Write-Host "  1. git clone the repo there, then copy .env across by hand"
Write-Host "     (fix STORAGE_DIR/SESSION_HTTPS_ONLY for the new host)"
Write-Host "  2. scp $archive to the server"
Write-Host "  3. ./scripts/restore-data.sh $archive        # or restore-data.ps1 on Windows"
Write-Host "  4. docker compose up -d --build"
