#!/bin/sh
# A freshly mounted volume belongs to root. Make the state directory the app user's, then drop root for good.
set -eu
STATE_DIR=/var/lib/arbio
if [ "$(id -u)" = "0" ]; then
    mkdir -p "$STATE_DIR/data"
    chown -R arbio:arbio "$STATE_DIR"
    exec setpriv --reuid=arbio --regid=arbio --init-groups "$@"
fi
exec "$@"
