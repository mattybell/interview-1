#!/bin/sh
# Demo module service. A real one would drive robotic hardware over TCP using the endpoints in
# /config/module.json; this one validates its config and heartbeats.
# Run locally:  docker run --rm -v "$PWD/cfg:/config:ro" <image>
set -eu
CONFIG="$CONFIG_DIR/module.json"
echo "module-$MODULE_TYPE $MODULE_VERSION starting (config schema $CONFIG_SCHEMA)"
[ -f "$CONFIG" ] || { echo "missing $CONFIG" >&2; exit 1; }
grep -q "\"schema_version\": *$CONFIG_SCHEMA" "$CONFIG" || { echo "config schema mismatch" >&2; exit 1; }
grep -q '"hardware"' "$CONFIG" || { echo "no hardware section" >&2; exit 1; }
while :; do
  touch /tmp/healthy
  sleep 5
done
