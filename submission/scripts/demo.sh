#!/usr/bin/env bash
# End-to-end walkthrough of fleetctl against Floci.
#
# Prerequisites: make floci-up infra-up seed seed-updates
# Usage:         ./scripts/demo.sh            (runs straight through)
#                DEMO_INTERACTIVE=1 ./scripts/demo.sh   (pauses before each step)
set -euo pipefail

cd "$(dirname "$0")/.."
FLEETCTL="${FLEETCTL:-.venv/bin/fleetctl}"
export AWS_ACCESS_KEY_ID="${AWS_ACCESS_KEY_ID:-test}" AWS_SECRET_ACCESS_KEY="${AWS_SECRET_ACCESS_KEY:-test}"
export FLEETCTL_CLUSTER=cluster-a

bold=$'\033[1m'; cyan=$'\033[36m'; dim=$'\033[2m'; reset=$'\033[0m'
step() {
  printf '\n%s━━ %s%s\n' "$bold$cyan" "$1" "$reset"
  if [[ -n "${2:-}" ]]; then printf '%s%s%s\n' "$dim" "$2" "$reset"; fi
  if [[ "${DEMO_INTERACTIVE:-}" == "1" ]]; then read -r -p "  [enter] " _; fi
}
run() { printf '%s$ fleetctl %s%s\n' "$bold" "$*" "$reset"; "$FLEETCTL" "$@" || true; }

step "0. Reset cluster-a to the 1.0.0 baseline release" "Idempotent: devices already at 1.0.0 are left untouched."
run release deploy releases/cluster-a/1.0.0.yaml --yes >/dev/null 2>&1 || true
echo "baseline in place"

step "1. Which versions are deployed on each device? (R4)" "One DescribeInstances call; versions come from tags the devices reported."
run status

step "2. What has been published? (R3)"
run artifacts list --type arm

step "3. Which devices have newer artifacts available? (R3)" "Semver ordering; --exit-code returns 100 for cron/CI alerts."
run artifacts outdated

step "4. Deploy the newest arm image on its own" "arm:2.0.0 needs config schema 2 but the arms have schema-1 configs, so this is refused before touching anything."
run deploy image arm:2.0.0 --all --yes

step "5. Deploy arm:1.1.0 to one device (R5): plan first, then for real"
run deploy image arm:1.1.0 --to arm1 --dry-run
run deploy image arm:1.1.0 --to arm1 --yes

step "6. Roll out incubator configs 1.1.0" "incubator2's 1.1.0 config is deliberately broken (no hardware section). Its health check fails and the device rolls itself back; the others update."
run deploy config 1.1.0 --type incubator --yes

step "7. Validate a bad release (bonus)" "Coverage, content inspection and schema compatibility are all checked before deploy."
run release validate releases/examples/invalid-2.0.0.yaml

step "8. Validate and deploy release 2.0.0 as a unit (bonus)" "arm image 2.0.0 and arm configs 2.0.0 move together; the rest of the cluster is pinned too."
run release validate releases/cluster-a/2.0.0.yaml
run release deploy releases/cluster-a/2.0.0.yaml --yes

step "9. Ask the devices themselves (and check for drift)" "Reads /opt/module/state.json + service health over SSM."
run status --live

step "10. All-or-nothing: a device goes dark mid-release" "We freeze incubator4's server (docker pause), then try to deploy release 1.1.0. Everything that already updated is rolled back to 2.0.0."
victim=$("$FLEETCTL" -o json status | python3 -c 'import json,sys; print(next(d["instance_id"] for d in json.load(sys.stdin)["devices"] if d["name"]=="incubator4"))')
docker pause "floci-aws-ec2-$victim" >/dev/null
FLEETCTL_COMMAND_TIMEOUT=15 run release deploy releases/cluster-a/1.1.0.yaml --yes
docker unpause "floci-aws-ec2-$victim" >/dev/null
echo "incubator4 back online"
run status

step "11. Audit trail"
run history --limit 12

printf '\n%sDemo complete.%s Reset with: %smake bootstrap%s\n' "$bold" "$reset" "$cyan" "$reset"
