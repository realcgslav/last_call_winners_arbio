#!/bin/sh
# A freshly mounted volume belongs to root. Make the state directory the app user's, then drop root for good.
# The app runs from the state directory, so a relative ARBIO_DB_PATH (as in .env.example) also lands on the volume.
set -eu
STATE_DIR=/var/lib/arbio
if [ "$(id -u)" = "0" ]; then
    mkdir -p "$STATE_DIR/data"
    chown -R arbio:arbio "$STATE_DIR"
    cd "$STATE_DIR"
    exec setpriv --reuid=arbio --regid=arbio --init-groups "$@"
fi
cd "$STATE_DIR"
exec "$@"
