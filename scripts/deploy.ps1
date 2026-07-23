# Rebuild + restart PrintMe under Docker, stamping the running image with the
# exact git commit it was built from. Use this instead of a bare
# `docker compose up -d --build` so the version shown in the UI / /health is
# trustworthy — otherwise GIT_SHA falls back to "unknown".
#
# Run from the project root in PowerShell:
#     .\scripts\deploy.ps1
#
# Any extra args are forwarded to `docker compose up` (e.g. --no-cache is not a
# valid up flag — pass build flags to `docker compose build` if you need them).

$ErrorActionPreference = 'Stop'

# Short commit SHA; append "-dirty" when there are uncommitted changes so a
# built-from-a-messy-tree image is obvious at a glance.
$sha = (git rev-parse --short=12 HEAD).Trim()
if ((git status --porcelain)) { $sha = "$sha-dirty" }
$buildTime = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')

$env:GIT_SHA    = $sha
$env:BUILD_TIME = $buildTime

Write-Host "Building PrintMe @ $sha (built $buildTime)..."
docker compose up -d --build @args

Write-Host ""
Write-Host "Deployed. Verify the running image reports the same commit:"
Write-Host "    curl http://localhost:8888/health"
Write-Host "Expected git_sha: $sha"
