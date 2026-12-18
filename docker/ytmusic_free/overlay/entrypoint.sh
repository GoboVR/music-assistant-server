#!/bin/sh
# Startup overlay for running ytmusic_free on the official Music Assistant image.
# Installs the provider and applies the small core patches, then starts Music Assistant.
set -u

PY=/app/venv/bin/python3
echo "ytmusic_free overlay: starting"

MA_PKG="$($PY -c 'import music_assistant, os; print(os.path.dirname(music_assistant.__file__))' 2>/dev/null || true)"
if [ -n "$MA_PKG" ] && [ -d "$MA_PKG/providers" ]; then
    rm -rf "$MA_PKG/providers/ytmusic_free"
    cp -r /opt/ytmusic-free/provider "$MA_PKG/providers/ytmusic_free"
    echo "ytmusic_free overlay: provider installed in $MA_PKG/providers/ytmusic_free"
    "$PY" /opt/ytmusic-free/patch_core.py "$MA_PKG" || \
        echo "ytmusic_free overlay: core patch failed (continuing)" >&2
else
    echo "ytmusic_free overlay: music_assistant package not found" >&2
fi

if [ -f /opt/ytmusic-free/ensure_ytdlp.sh ]; then
    sh /opt/ytmusic-free/ensure_ytdlp.sh || \
        echo "ytmusic_free overlay: yt-dlp setup failed (continuing)" >&2
fi

# Hand over to the official entrypoint, which sets up jemalloc and runs `mass`.
exec /usr/local/bin/entrypoint.sh "$@"
