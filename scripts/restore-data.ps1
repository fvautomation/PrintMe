# PrintMe -- restore a scripts/backup-data.ps1 archive into this host's Docker
# volume. The Windows mirror of scripts/restore-data.sh; use whichever matches
# the target host. Run after `git clone` and after copying .env across.
#
#     .\scripts\restore-data.ps1 .\backups\printme-data-20260806T143000Z.tar.gz
#     .\scripts\restore-data.ps1 snapshot.tar.gz -Force     # volume already has data
#
# Only needs docker + the busybox image (no printme image), so it works before
# the first build. Existing data is never deleted: an existing storage/ dir is
# renamed to storage.pre-restore-<utc> and left in the volume, so a bad restore
# is one `mv` away from being undone.
#
# .env is NOT in the archive -- copy it by hand and re-check SECRET_KEY,
# ADMIN_PASSWORD and SESSION_HTTPS_ONLY for this host.

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string] $Archive,
    # Required when the target volume already holds a database.
    [switch] $Force,
    # Leave empty to auto-detect. Compose prefixes the project name, so the real
    # volume is e.g. printme_printme-data, not the printme-data key in the YAML.
    [string] $Volume    = '',
    [string] $Container = 'printme'
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path -PathType Leaf $Archive)) { throw "cannot read archive: $Archive" }

# --- Which volume? ---------------------------------------------------------
$allVolumes = docker volume ls --format '{{.Name}}'
if ($LASTEXITCODE -ne 0) { throw "docker is not reachable -- is Docker Desktop running?" }

# Resolved even when -Volume was given explicitly: it decides whether the target
# is the volume the app currently has open, i.e. whether it must be stopped.
$containerVolume = ''
$containers = docker ps -a --format '{{.Names}}'
if (@($containers) -contains $Container) {
    # Quote-free Go template on purpose: PS 5.1 strips embedded double quotes
    # when calling a native exe, which would break `{{if eq .Destination "/data"}}`.
    $mounts = docker inspect -f '{{range .Mounts}}{{.Name}}={{.Destination}}{{println}}{{end}}' $Container
    $containerVolume = @($mounts) | Where-Object { $_ -like '*=/data' } |
        ForEach-Object { ($_ -split '=', 2)[0] } | Select-Object -First 1
}
if (-not $Volume) { $Volume = $containerVolume }
if (-not $Volume) {
    $candidates = @($allVolumes) | Where-Object { $_ -like '*printme-data' }
    if (@($candidates).Count -eq 1) { $Volume = @($candidates)[0] }
    elseif (@($candidates).Count -gt 1) {
        throw "Several candidate volumes ($($candidates -join ', ')). Pick one with -Volume."
    }
}
if (-not $Volume) {
    # Fresh host: the name compose will create, derived from the project (repo dir).
    $project = (Split-Path -Leaf (Resolve-Path (Join-Path $PSScriptRoot '..'))).ToLower() -replace '[^a-z0-9_-]', ''
    $Volume  = "${project}_printme-data"
    Write-Host "No existing volume found; will create '$Volume' (compose's name for project '$project')."
    Write-Host "If your compose project name differs, re-run with -Volume <name>."
}
Write-Host "Volume: $Volume"
Write-Host ""

# Bind-mount the archive's directory (forward slashes for Docker on Windows).
$item  = Get-Item $Archive
$dir   = $item.DirectoryName.Replace('\', '/')
$base  = $item.Name
$stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ')

# The container-side commands below cannot quote this (see the note on $probe).
if ($base -match '\s') {
    throw "archive filename contains whitespace: '$base'. Rename it without spaces."
}

# --- Validate the archive --------------------------------------------------
$listing = docker run --rm -v "${dir}:/in:ro" busybox tar tzf "/in/$base"
if ($LASTEXITCODE -ne 0) { throw "could not read $base -- is Docker running?" }
if (@($listing) -notcontains 'storage/app.db') {
    throw "$base does not contain storage/app.db -- is it a backup-data.ps1 archive?"
}

Write-Host "Archive $base contains:"
docker run --rm -v "${dir}:/in:ro" busybox sh -c "tar xzOf '/in/$base' manifest.json 2>/dev/null || echo '  (no manifest - older archive)'"
Write-Host ""

# --- Guard the target ------------------------------------------------------
docker volume create $Volume | Out-Null

# These sh snippets use ONLY single quotes, and leave command substitutions
# unquoted (their output is numeric): PS 5.1 strips double quotes out of native
# arguments, so a "..." here would reach busybox unquoted anyway.
$probe = @'
if [ -f /data/storage/app.db ]; then
    printf 'app.db %s bytes, %s upload files' \
        $(wc -c < /data/storage/app.db) \
        $(find /data/storage/uploads -type f 2>/dev/null | wc -l)
fi
'@ -replace "`r", ""

$existing = docker run --rm -v "${Volume}:/data" busybox sh -c $probe

if ($existing -and -not $Force) {
    Write-Host "Volume '$Volume' already holds data: $existing"
    throw "refusing to overwrite. Re-run with -Force (the existing storage/ is kept as storage.pre-restore-$stamp)."
}

# The app must not hold the DB open while the directory is swapped underneath --
# but only stop it when it is really using the volume being restored into.
$running = docker ps --format '{{.Names}}'
$stopped = $false
if ((@($running) -contains $Container) -and ($containerVolume -eq $Volume)) {
    Write-Host "Stopping the running '$Container' container first..."
    docker stop $Container | Out-Null
    $stopped = $true
}

# --- Restore ---------------------------------------------------------------
# Extract in full to a staging dir INSIDE the volume first, then swap: the old
# storage/ is only moved aside once the new one is complete on disk (and the move
# stays on one filesystem). Extracting the whole archive rather than naming the
# `storage` member is deliberate -- busybox tar will not match a directory prefix
# that has no explicit entry of its own.
$restore = @"
set -e
rm -rf /data/.restore-tmp
mkdir -p /data/.restore-tmp
tar xzf /in/$base -C /data/.restore-tmp
test -f /data/.restore-tmp/storage/app.db
if [ -e /data/storage ]; then
    mv /data/storage /data/storage.pre-restore-$stamp
    echo '  previous storage/ kept as storage.pre-restore-$stamp'
fi
mv /data/.restore-tmp/storage /data/storage
# Both file trees, in case the archive predates one of them.
mkdir -p /data/storage/uploads /data/storage/request_uploads
mv /data/.restore-tmp/manifest.json /data/last-restore.json 2>/dev/null || true
rm -rf /data/.restore-tmp
printf '  restored app.db (%s bytes) and %s upload files\n' \
    `$(wc -c < /data/storage/app.db) \
    `$(find /data/storage/uploads -type f | wc -l)
"@ -replace "`r", ""

Write-Host "Restoring into volume '$Volume'..."
docker run --rm -v "${Volume}:/data" -v "${dir}:/in:ro" busybox sh -c $restore
if ($LASTEXITCODE -ne 0) { throw "restore failed (see the docker output above)." }

Write-Host ""
Write-Host "Done. Next:"
Write-Host "  1. Confirm .env is present here (it is NOT in the archive or in git)."
if ($stopped) {
    Write-Host "  2. .\scripts\deploy.ps1        # '$Container' was stopped for the restore"
} else {
    Write-Host "  2. .\scripts\deploy.ps1        # or: docker compose up -d --build"
}
Write-Host "  3. Check http://localhost:8888/health, then the Files and Stats pages."
Write-Host ""
Write-Host "To undo: docker run --rm -v ${Volume}:/data busybox sh -c 'rm -rf /data/storage && mv /data/storage.pre-restore-$stamp /data/storage'"
