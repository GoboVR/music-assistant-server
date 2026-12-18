# Custom Music Assistant 2.11.0 image with the ytmusic_free provider,
# yt-dlp and (from the base image) Deno + ffmpeg.
#
# Build from the repository root:
#   docker build -f docker/ytmusic_free/Dockerfile -t ytmusic-free:2.11.0 .
#
# Build args:
#   MA_BASE_IMAGE  base Music Assistant image (default: ghcr.io/music-assistant/server:2.11.0)
#   YTDLP_VERSION  yt-dlp release tag to bundle (default: latest)
ARG MA_BASE_IMAGE=ghcr.io/music-assistant/server:2.11.0
FROM ${MA_BASE_IMAGE}

ARG YTDLP_VERSION=latest
USER root

# ffmpeg is already in the base image; tini is already in the base image.
# Install wget/curl only if missing so we can fetch yt-dlp during build.
RUN set -eu; \
    if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then \
        apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*; \
    fi

# Bundle yt-dlp (standalone Python build) and Deno (copy from the base image venv).
RUN set -eu; \
    mkdir -p /app/ytmusic_free/bin; \
    if [ "${YTDLP_VERSION}" = "latest" ]; then \
        YTDLP_URL="https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp"; \
    else \
        YTDLP_URL="https://github.com/yt-dlp/yt-dlp/releases/download/${YTDLP_VERSION}/yt-dlp"; \
    fi; \
    if command -v curl >/dev/null 2>&1; then \
        curl -fsSL --retry 3 -o /app/ytmusic_free/bin/yt-dlp "${YTDLP_URL}"; \
    else \
        wget -q -O /app/ytmusic_free/bin/yt-dlp "${YTDLP_URL}"; \
    fi; \
    chmod 755 /app/ytmusic_free/bin/yt-dlp; \
    if [ -x /app/venv/bin/deno ]; then \
        cp /app/venv/bin/deno /app/ytmusic_free/bin/deno; \
        chmod 755 /app/ytmusic_free/bin/deno; \
    fi; \
    /app/venv/bin/python3 /app/ytmusic_free/bin/yt-dlp --version; \
    (/app/ytmusic_free/bin/deno --version || true); \
    /app/venv/bin/python3 -c "import ytmusicapi; print('ytmusicapi', ytmusicapi.__version__)"

# Install the ytmusic_free provider into the installed Music Assistant package.
# Also overlay the small core changes that let pasted YouTube Music links resolve
# to the anonymous ytmusic_free provider (same 2.11.0 code base as the base image).
COPY music_assistant/providers/ytmusic_free /app/ytmusic_free/provider
COPY music_assistant/constants.py /app/ytmusic_free/core/constants.py
COPY music_assistant/helpers/uri.py /app/ytmusic_free/core/uri.py
COPY music_assistant/controllers/music/controller.py /app/ytmusic_free/core/controller.py

RUN set -eu; \
    MA_PKG="$(/app/venv/bin/python3 -c 'import music_assistant, os; print(os.path.dirname(music_assistant.__file__))')"; \
    rm -rf "$MA_PKG/providers/ytmusic_free"; \
    cp -r /app/ytmusic_free/provider "$MA_PKG/providers/ytmusic_free"; \
    cp /app/ytmusic_free/core/constants.py "$MA_PKG/constants.py"; \
    cp /app/ytmusic_free/core/uri.py "$MA_PKG/helpers/uri.py"; \
    cp /app/ytmusic_free/core/controller.py "$MA_PKG/controllers/music/controller.py"; \
    rm -rf /app/ytmusic_free/provider /app/ytmusic_free/core; \
    chmod -R a+rX /app/ytmusic_free "$MA_PKG/providers/ytmusic_free" "$MA_PKG/constants.py" "$MA_PKG/helpers/uri.py" "$MA_PKG/controllers/music/controller.py"; \
    /app/venv/bin/python3 -m py_compile "$MA_PKG/constants.py" "$MA_PKG/helpers/uri.py" "$MA_PKG/controllers/music/controller.py" "$MA_PKG/providers/ytmusic_free/__init__.py"; \
    /app/venv/bin/python3 -c "import music_assistant.providers.ytmusic_free as p; print('provider import ok', p.SUPPORTED_FEATURES)"

# Provider metadata markers
LABEL org.opencontainers.image.title="Music Assistant Server + YT Music Free" \
      org.opencontainers.image.description="Music Assistant 2.11.0 with the anonymous ytmusic_free provider (yt-dlp + Deno + lyrics)" \
      org.opencontainers.image.source="https://github.com/GoboVR/music-assistant-server" \
      org.opencontainers.image.licenses="Apache-2.0"

