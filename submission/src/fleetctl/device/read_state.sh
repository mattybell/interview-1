# fleetctl device-side state probe (read-only). Prints what the device itself believes it runs.
set -u
ROOT=/opt/module
echo "FLEETCTL_STATE_BEGIN"
if [ -f "$ROOT/state.json" ]; then cat "$ROOT/state.json"; else echo "{}"; fi
echo "FLEETCTL_STATE_END"
service=stopped
if [ -f "$ROOT/run/service.pid" ] && kill -0 "$(cat "$ROOT/run/service.pid")" 2>/dev/null; then
  service=running
fi
echo "FLEETCTL_SERVICE $service"
health=none
if [ -f "$ROOT/run/health" ]; then health=$(cut -d ' ' -f 1 "$ROOT/run/health"); fi
echo "FLEETCTL_HEALTH $health"
