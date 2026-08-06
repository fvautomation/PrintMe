# PrintMe — Bambu printer fleet manager.
#
# Linux image (runs under Docker Desktop / WSL2 on the Windows host). The bundled
# Windows binaries from the bare-Python setup are replaced with Linux builds baked
# in here: ffmpeg from apt, go2rtc downloaded at build time. core/config.py already
# lets us point at them via GO2RTC_BIN / FFMPEG_BIN, so no app code changes.

FROM python:3.14-slim

# --- go2rtc version (pin to a verified release tag; bump deliberately) ---
ARG GO2RTC_VERSION=v1.9.9
ARG TARGETARCH=amd64

# --- Build provenance: passed in by scripts/deploy.ps1 (or docker build --build-arg)
# so the running app can report exactly which commit it was built from. ---
ARG GIT_SHA=unknown
ARG BUILD_TIME=unknown

# ffmpeg = go2rtc's transcoder for the camera restream; ca-certificates for the
# TLS handshakes to printers (MQTT/FTPS) and outbound httpx. curl only to fetch
# go2rtc, then removed to keep the layer lean.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl \
    && curl -fsSL -o /usr/local/bin/go2rtc \
        "https://github.com/AlexxIT/go2rtc/releases/download/${GO2RTC_VERSION}/go2rtc_linux_${TARGETARCH}" \
    && chmod +x /usr/local/bin/go2rtc \
    && apt-get purge -y curl \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first for layer caching — only re-installs when requirements change.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Application code. .dockerignore keeps .venv/storage/caches/spikes out.
COPY . .

# Runtime layout inside the container. STORAGE_DIR holds the SQLite DB + uploads;
# its parent (runtime_dir in config) holds the generated go2rtc.yaml. Both are
# mounted as volumes at run time so data survives image rebuilds.
#   /data              -> runtime_dir  (go2rtc.yaml written here at runtime)
#   /data/storage      -> STORAGE_DIR  (app.db + uploads/)
    # GO2RTC_API stays on LOOPBACK. go2rtc.yaml embeds each printer's LAN access
    # code in its rtsps:// source URL and go2rtc's API has no auth, so publishing
    # this port would leak printer credentials to the whole network. The browser
    # reaches the camera through the app's authenticated proxy at
    # /api/printers/{id}/camera/stream instead — see camera/router.py.
ENV STORAGE_DIR=/data/storage \
    GO2RTC_BIN=/usr/local/bin/go2rtc \
    FFMPEG_BIN=/usr/bin/ffmpeg \
    GO2RTC_CONFIG=/data/go2rtc.yaml \
    APP_HOST=0.0.0.0 \
    APP_PORT=8887 \
    GO2RTC_API=127.0.0.1:1984 \
    GIT_SHA=${GIT_SHA} \
    BUILD_TIME=${BUILD_TIME}
RUN mkdir -p /data/storage

# Only the app port is published. go2rtc listens on loopback and is reached
# exclusively by this process (camera/router.py proxies it), so neither 1984 nor
# the WebRTC media port is exposed to the network.
EXPOSE 8887

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import httpx,os; httpx.get(f'http://127.0.0.1:{os.environ[\"APP_PORT\"]}/health', timeout=3).raise_for_status()"

CMD ["python", "main.py"]
