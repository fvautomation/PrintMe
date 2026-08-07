#!/usr/bin/env bash
# PrintMe — restore a scripts/backup-data.ps1 archive into this host's Docker
# volume. Run this on the NEW server after `git clone` and after copying .env
# across; then bring the stack up.
#
#     ./scripts/restore-data.sh printme-data-20260806T143000Z.tar.gz
#     ./scripts/restore-data.sh --force snapshot.tar.gz     # volume already has data
#     ./scripts/restore-data.sh --volume other_printme-data snapshot.tar.gz
#
# Only needs docker + the busybox image (no printme image), so this works before
# the first build. Existing data is never deleted: if the volume already holds a
# storage/ dir it is renamed to storage.pre-restore-<utc> and left in the volume,
# so a bad restore is one `mv` away from being undone.
#
# .env is NOT part of the archive — copy it by hand and re-check SECRET_KEY,
# ADMIN_PASSWORD and SESSION_HTTPS_ONLY before starting the app.

set -euo pipefail

CONTAINER="${PRINTME_CONTAINER:-printme}"
VOLUME="${PRINTME_VOLUME:-}"
FORCE=0
ARCHIVE=""
REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)

die() { printf 'ERROR: %s\n' "$1" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        -f|--force)  FORCE=1 ;;
        --volume)    shift; VOLUME="${1:-}" ;;
        -h|--help)   sed -n '2,17p' "$0"; exit 0 ;;
        -*)          die "unknown option: $1" ;;
        *)           ARCHIVE="$1" ;;
    esac
    shift
done

[ -n "$ARCHIVE" ] || die "usage: $0 [--force] [--volume NAME] <archive.tar.gz>"
[ -r "$ARCHIVE" ] || die "cannot read archive: $ARCHIVE"

# Bind-mount the archive's directory read-only rather than the file itself, which
# keeps the mount working regardless of how the path was given.
DIR=$(cd "$(dirname "$ARCHIVE")" && pwd)
BASE=$(basename "$ARCHIVE")
STAMP=$(date -u +%Y%m%dT%H%M%SZ)

# --- Which volume? ---------------------------------------------------------
# Compose prefixes the project name, so the real volume is <project>_printme-data,
# not the bare `printme-data` key in docker-compose.yml. Command output is
# captured before matching: piping into `grep -q` can SIGPIPE the producer and
# trip `set -o pipefail`.
# CONTAINER_VOLUME is resolved even when --volume was given explicitly: it decides
# whether the target is the volume the app has open, i.e. whether to stop it.
CONTAINER_VOLUME=""
all_containers=$(docker ps -a --format '{{.Names}}') \
    || die "docker is not reachable — is the daemon running?"
case $'\n'"$all_containers"$'\n' in
    *$'\n'"$CONTAINER"$'\n'*)
        # An existing install: its /data mount is authoritative. The template
        # avoids quoted literals so the same one works from PowerShell too.
        mounts=$(docker inspect -f \
            '{{range .Mounts}}{{.Name}}={{.Destination}}{{println}}{{end}}' \
            "$CONTAINER")
        CONTAINER_VOLUME=$(printf '%s\n' "$mounts" | sed -n 's#^\(.*\)=/data$#\1#p' | head -n1 || true) ;;
esac
[ -n "$VOLUME" ] || VOLUME="$CONTAINER_VOLUME"
if [ -z "$VOLUME" ]; then
    existing_vols=$(docker volume ls --format '{{.Name}}')
    match=$(printf '%s\n' "$existing_vols" | sed -n '/printme-data$/p')
    count=$(printf '%s' "$match" | grep -c . || true)
    if [ "$count" = "1" ]; then
        VOLUME="$match"
    elif [ "$count" -gt 1 ]; then
        die "several candidate volumes:$(printf ' %s' $match) — pick one with --volume"
    fi
fi
if [ -z "$VOLUME" ]; then
    # Fresh host: the name compose will create, derived from the project (repo dir).
    project=$(basename "$REPO_ROOT" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')
    VOLUME="${project}_printme-data"
    echo "No existing volume found; will create '$VOLUME' (compose's name for project '$project')."
    echo "If your compose project name differs, re-run with --volume <name>."
fi
echo "Volume: $VOLUME"
echo

# --- Validate the archive --------------------------------------------------
listing=$(docker run --rm -v "$DIR:/in:ro" busybox tar tzf "/in/$BASE")
case "$listing" in
    *storage/app.db*) ;;
    *) die "$BASE does not contain storage/app.db — is it a backup-data.ps1 archive?" ;;
esac

echo "Archive $BASE contains:"
docker run --rm -v "$DIR:/in:ro" busybox sh -c \
    "tar xzOf '/in/$BASE' manifest.json 2>/dev/null || echo '  (no manifest — older archive)'"
echo

# --- Guard the target ------------------------------------------------------
docker volume create "$VOLUME" >/dev/null

existing=$(docker run --rm -v "$VOLUME:/data" busybox sh -c '
    if [ -f /data/storage/app.db ]; then
        printf "app.db %s bytes, %s upload files" \
            "$(wc -c < /data/storage/app.db)" \
            "$(find /data/storage/uploads -type f 2>/dev/null | wc -l)"
    fi')

if [ -n "$existing" ] && [ "$FORCE" -ne 1 ]; then
    echo "Volume '$VOLUME' already holds data: $existing" >&2
    die "refusing to overwrite. Re-run with --force (the existing storage/ is kept as storage.pre-restore-$STAMP)."
fi

# The app must not be holding the DB open while we swap the directory underneath --
# but only stop it when it is really using the volume being restored into.
STOPPED=0
running=$(docker ps --format '{{.Names}}')
case $'\n'"$running"$'\n' in
    *$'\n'"$CONTAINER"$'\n'*)
        if [ "$CONTAINER_VOLUME" = "$VOLUME" ]; then
            echo "Stopping the running '$CONTAINER' container first..."
            docker stop "$CONTAINER" >/dev/null
            STOPPED=1
        fi ;;
esac

# --- Restore ---------------------------------------------------------------
# Extract in full to a staging dir INSIDE the volume first, then swap: the old
# storage/ is only moved aside once the new one is complete on disk (and the move
# stays on one filesystem). Extracting the whole archive rather than naming the
# `storage` member is deliberate -- busybox tar will not match a directory prefix
# that has no explicit entry of its own.
echo "Restoring into volume '$VOLUME'..."
docker run --rm -v "$VOLUME:/data" -v "$DIR:/in:ro" busybox sh -c "
    set -e
    rm -rf /data/.restore-tmp
    mkdir -p /data/.restore-tmp
    tar xzf '/in/$BASE' -C /data/.restore-tmp
    test -f /data/.restore-tmp/storage/app.db
    if [ -e /data/storage ]; then
        mv /data/storage '/data/storage.pre-restore-$STAMP'
        echo '  previous storage/ kept as storage.pre-restore-$STAMP'
    fi
    mv /data/.restore-tmp/storage /data/storage
    # Both file trees, in case the archive predates one of them.
    mkdir -p /data/storage/uploads /data/storage/request_uploads
    mv /data/.restore-tmp/manifest.json /data/last-restore.json 2>/dev/null || true
    rm -rf /data/.restore-tmp
    printf '  restored app.db (%s bytes) and %s upload files\n' \
        \"\$(wc -c < /data/storage/app.db)\" \
        \"\$(find /data/storage/uploads -type f | wc -l)\"
"

echo
echo "Done. Next:"
echo "  1. Confirm .env is present in $REPO_ROOT (it is NOT in the archive or in git)."
if [ "$STOPPED" -eq 1 ]; then
    echo "  2. docker compose up -d --build     # '$CONTAINER' was stopped for the restore"
else
    echo "  2. docker compose up -d --build"
fi
echo "  3. Check http://<host>:8888/health, then spot-check the Files and Stats pages."
echo
echo "To undo: docker run --rm -v $VOLUME:/data busybox sh -c \\"
echo "  'rm -rf /data/storage && mv /data/storage.pre-restore-$STAMP /data/storage'"
