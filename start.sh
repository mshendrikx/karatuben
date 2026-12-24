#!/bin/sh
set -eu

echo "Starting bgutil PO token provider on 127.0.0.1:4416"
node /opt/bgutil-ytdlp-pot-provider/server/build/main.js --host 127.0.0.1 &
provider_pid=$!
trap 'kill "$provider_pid" 2>/dev/null || true' EXIT TERM INT

echo "Starting Karatuben worker"
python3 -u app.py &
worker_pid=$!
wait "$worker_pid"
