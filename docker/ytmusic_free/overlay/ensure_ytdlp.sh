#!/bin/sh
# Make sure a working yt-dlp exists in the persistent data directory.
# The provider then keeps it updated weekly in the background.
set -eu

DEST_DIR=/data/ytmusic_free/bin
DEST="$DEST_DIR/yt-dlp"
PY=/app/venv/bin/python3
mkdir -p "$DEST_DIR"

if "$PY" "$DEST" --version >/dev/null 2>&1; then
    exit 0
fi

if [ -x /opt/ytmusic-free/bin/yt-dlp ] && "$PY" /opt/ytmusic-free/bin/yt-dlp --version >/dev/null 2>&1; then
    cp /opt/ytmusic-free/bin/yt-dlp "$DEST.tmp"
    chmod 755 "$DEST.tmp"
    mv "$DEST.tmp" "$DEST"
    echo "ytmusic_free overlay: seeded yt-dlp into $DEST"
    exit 0
fi

"$PY" - <<'PYEOF' || true
import os
import sys
import urllib.request

dest = "/data/ytmusic_free/bin/yt-dlp.tmp"
url = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp"
try:
    with urllib.request.urlopen(url, timeout=60) as response, open(dest, "wb") as target:
        target.write(response.read())
    os.chmod(dest, 0o755)
    os.replace(dest, "/data/ytmusic_free/bin/yt-dlp")
    print("ytmusic_free overlay: downloaded yt-dlp")
except Exception as err:  # noqa: BLE001 - startup must continue without yt-dlp
    print(f"ytmusic_free overlay: could not download yt-dlp: {err}", file=sys.stderr)
PYEOF
