# ---------------------------------------------------------------------------------------------
# fleetctl device-side deploy script (POSIX sh / BusyBox ash).
#
# fleetctl prepends shell-quoted variable assignments (DEPLOYMENT_ID, MODULE_NAME, IMAGE_*,
# CONFIG_*, ...) and sends the result through SSM Run Command. Each step is atomic from the
# point of view of the running service:
#
#   1. stage   download the config zip (presigned URL), check its size and sha256, unzip it
#              into a fresh directory, reject symlinks
#   2. pull    fetch the image manifest *by digest* from the registry and verify its sha256
#              (production: `docker pull repo@digest`)
#   3. switch  stop the old service, start the new one
#              (production: `docker run`; simulated here, see docs/floci-notes.md)
#   4. verify  wait for the service to report healthy
#   5. commit  write state.json, or roll back to the previous image+config if unhealthy
#
# Exit codes: 0 success | 2 failed before switching (old service untouched)
#             3 unhealthy, rolled back | 4 unhealthy and rollback also unhealthy
# The last line of stdout is always `FLEETCTL_RESULT {json}` for fleetctl to parse.
# ---------------------------------------------------------------------------------------------
set -eu
umask 077

ROOT=/opt/module
STATE="$ROOT/state.json"
RUN="$ROOT/run"
mkdir -p "$ROOT/configs" "$ROOT/images" "$ROOT/bin" "$RUN"

log() { echo "[fleetctl $(date -u +%H:%M:%S)] $*" >&2; }

emit() { # emit <status> <reason>
  echo "FLEETCTL_STATE_BEGIN"
  if [ -f "$STATE" ]; then cat "$STATE"; else echo "{}"; fi
  echo "FLEETCTL_STATE_END"
  printf 'FLEETCTL_RESULT {"status": "%s", "reason": "%s", "device": "%s", "deployment_id": "%s"}\n' \
    "$1" "$2" "$MODULE_NAME" "$DEPLOYMENT_ID"
}

die() { log "FAILED: $1"; emit failed "$1"; exit 2; }

jget() { # jget <key> <file>: read a field from our own one-key-per-line state.json
  [ -f "$2" ] || return 0
  sed -n "s/^  \"$1\": \"\(.*\)\",\{0,1\}\$/\1/p" "$2" | head -n 1
}

fetch_file() { # fetch_file <url> <out>
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 30 -o "$2" "$1"
  else
    wget -q -T 30 -O "$2" "$1"
  fi
}

fetch_manifest() { # fetch_manifest <url> <out> <registry-host>
  accept="application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json"
  accept="$accept, application/vnd.docker.distribution.manifest.v2+json"
  accept="$accept, application/vnd.docker.distribution.manifest.list.v2+json"
  curl -fsS --max-time 30 -H "Host: $3" -H "Accept: $accept" -o "$2" "$1"
}

# ------------------------------------------------------------------ current + target state
CUR_IMAGE_REPO=$(jget image_repo "$STATE")
CUR_IMAGE_TAG=$(jget image_tag "$STATE")
CUR_IMAGE_DIGEST=$(jget image_digest "$STATE")
CUR_IMAGE_SCHEMA=$(jget image_schema "$STATE")
CUR_CONFIG_VERSION=$(jget config_version "$STATE")
CUR_CONFIG_SHA256=$(jget config_sha256 "$STATE")
CUR_CONFIG_SCHEMA=$(jget config_schema "$STATE")

if [ -n "$IMAGE_DIGEST" ]; then
  NEW_IMAGE_REPO=$IMAGE_REPO; NEW_IMAGE_TAG=$IMAGE_TAG
  NEW_IMAGE_DIGEST=$IMAGE_DIGEST; NEW_IMAGE_SCHEMA=$IMAGE_SCHEMA
else
  NEW_IMAGE_REPO=$CUR_IMAGE_REPO; NEW_IMAGE_TAG=$CUR_IMAGE_TAG
  NEW_IMAGE_DIGEST=$CUR_IMAGE_DIGEST; NEW_IMAGE_SCHEMA=$CUR_IMAGE_SCHEMA
fi
if [ -n "$CONFIG_VERSION" ]; then
  NEW_CONFIG_VERSION=$CONFIG_VERSION; NEW_CONFIG_SHA256=$CONFIG_SHA256
  NEW_CONFIG_SCHEMA=$CONFIG_SCHEMA
else
  NEW_CONFIG_VERSION=$CUR_CONFIG_VERSION; NEW_CONFIG_SHA256=$CUR_CONFIG_SHA256
  NEW_CONFIG_SCHEMA=$CUR_CONFIG_SCHEMA
fi
[ -n "$NEW_IMAGE_DIGEST" ] || die "no_image_deployed_yet"
[ -n "$NEW_CONFIG_VERSION" ] || die "no_config_deployed_yet"

log "deploy $DEPLOYMENT_ID on $MODULE_NAME: image ${CUR_IMAGE_TAG:-none} -> $NEW_IMAGE_TAG," \
    "config ${CUR_CONFIG_VERSION:-none} -> $NEW_CONFIG_VERSION"

# ------------------------------------------------------------------ 1. stage config
if [ -n "$CONFIG_VERSION" ]; then
  STAGE=$(mktemp -d "$ROOT/configs/.stage.XXXXXX")
  trap 'rm -rf "$STAGE"' EXIT
  fetch_file "$CONFIG_URL" "$STAGE/config.zip" || die "config_download_failed"
  size=$(wc -c < "$STAGE/config.zip")
  [ "$size" -le "$MAX_CONFIG_BYTES" ] || die "config_too_large"
  echo "$CONFIG_SHA256  $STAGE/config.zip" | sha256sum -c -s - || die "config_checksum_mismatch"
  total=$(unzip -lq "$STAGE/config.zip" | tail -n 1 | awk '{print $1}')
  [ "${total:-0}" -le "$MAX_CONFIG_BYTES" ] || die "config_uncompressed_too_large"
  mkdir "$STAGE/out"
  unzip -q -o "$STAGE/config.zip" -d "$STAGE/out" >/dev/null 2>&1 || die "config_unzip_failed"
  [ -z "$(find "$STAGE/out" -type l)" ] || die "config_contains_symlinks"
  [ -f "$STAGE/out/module.json" ] || die "config_missing_module_json"
  # Versions are immutable, so the running service never uses a *different* version's dir.
  DEST="$ROOT/configs/$CONFIG_VERSION"
  rm -rf "$DEST.old"
  if [ -d "$DEST" ]; then mv "$DEST" "$DEST.old"; fi
  mv "$STAGE/out" "$DEST"
  rm -rf "$DEST.old"
  log "config $CONFIG_VERSION staged and verified (sha256 ok)"
fi

# ------------------------------------------------------------------ 2. pull image by digest
if [ -n "$IMAGE_DIGEST" ]; then
  MANIFEST="$ROOT/images/${IMAGE_DIGEST#sha256:}.json"
  fetch_manifest "$REGISTRY_URL/v2/$IMAGE_REPO/manifests/$IMAGE_DIGEST" "$MANIFEST.tmp" \
    "$REGISTRY_HOST" || die "image_pull_failed"
  got="sha256:$(sha256sum "$MANIFEST.tmp" | cut -d ' ' -f 1)"
  if [ "$got" != "$IMAGE_DIGEST" ]; then rm -f "$MANIFEST.tmp"; die "image_digest_mismatch"; fi
  mv "$MANIFEST.tmp" "$MANIFEST"
  log "image $IMAGE_REPO:$IMAGE_TAG pulled and verified ($IMAGE_DIGEST)"
fi

# ------------------------------------------------------------------ 3. module service control
write_service() {
  # Stand-in for the dockerized module service's entrypoint. Like the real service it validates
  # its config on startup, then heartbeats. Health is "<ok|error:reason> <start token>".
  cat > "$ROOT/bin/module-service" <<'SERVICE'
#!/bin/sh
set -u
CONFIG="$CONFIG_DIR/module.json"
health() { printf '%s %s\n' "$1" "$START_TOKEN" > "$HEALTH_FILE.tmp" && mv "$HEALTH_FILE.tmp" "$HEALTH_FILE"; }
trap 'exit 0' TERM INT
[ -f "$CONFIG" ] || { health error:config_missing; exit 1; }
schema=$(sed -n 's/.*"schema_version"[^0-9]*\([0-9][0-9]*\).*/\1/p' "$CONFIG" | head -n 1)
[ "$schema" = "$REQUIRED_SCHEMA" ] || { health error:config_schema_mismatch; exit 1; }
grep -q "\"module_name\": *\"$MODULE_NAME\"" "$CONFIG" || { health error:config_for_wrong_device; exit 1; }
grep -q '"hardware"' "$CONFIG" || { health error:hardware_section_missing; exit 1; }
echo "$(date -u) module-service $MODULE_NAME image=$IMAGE_TAG@$IMAGE_DIGEST config=$CONFIG_DIR up"
while :; do health ok; sleep 2 & wait $!; done
SERVICE
  chmod 700 "$ROOT/bin/module-service"
}

stop_service() {
  if [ -f "$RUN/service.pid" ]; then
    pid=$(cat "$RUN/service.pid")
    kill "$pid" 2>/dev/null || true
    i=0
    while kill -0 "$pid" 2>/dev/null && [ "$i" -lt 25 ]; do sleep 0.2; i=$((i + 1)); done
    rm -f "$RUN/service.pid"
  fi
  rm -f "$RUN/health"
}

start_service() { # start_service <tag> <digest> <config-dir> <required-schema> <token>
  env MODULE_NAME="$MODULE_NAME" IMAGE_TAG="$1" IMAGE_DIGEST="$2" CONFIG_DIR="$3" \
      REQUIRED_SCHEMA="$4" START_TOKEN="$5" HEALTH_FILE="$RUN/health" \
      setsid sh "$ROOT/bin/module-service" >> "$RUN/service.log" 2>&1 < /dev/null &
  echo $! > "$RUN/service.pid"
}

wait_healthy() { # wait_healthy <token>; sets HEALTH_REASON on failure
  i=0
  limit=$((HEALTH_TIMEOUT * 5))
  while [ "$i" -lt "$limit" ]; do
    if [ -f "$RUN/health" ]; then
      line=$(cat "$RUN/health")
      case "$line" in
        "ok $1") return 0 ;;
        "error:"*" $1") HEALTH_REASON=${line%% *}; HEALTH_REASON=${HEALTH_REASON#error:}; return 1 ;;
      esac
    fi
    sleep 0.2
    i=$((i + 1))
  done
  HEALTH_REASON="health_timeout"
  return 1
}

write_state() { # write_state <file>
  cat > "$1" <<EOF
{
  "image_repo": "$NEW_IMAGE_REPO",
  "image_tag": "$NEW_IMAGE_TAG",
  "image_digest": "$NEW_IMAGE_DIGEST",
  "image_schema": "$NEW_IMAGE_SCHEMA",
  "config_version": "$NEW_CONFIG_VERSION",
  "config_sha256": "$NEW_CONFIG_SHA256",
  "config_schema": "$NEW_CONFIG_SCHEMA",
  "release": "$RELEASE",
  "deployed_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "deployment_id": "$DEPLOYMENT_ID"
}
EOF
}

# ------------------------------------------------------------------ 4. switch + verify
write_service
stop_service
start_service "$NEW_IMAGE_TAG" "$NEW_IMAGE_DIGEST" "$ROOT/configs/$NEW_CONFIG_VERSION" \
  "$NEW_IMAGE_SCHEMA" "$DEPLOYMENT_ID"

if wait_healthy "$DEPLOYMENT_ID"; then
  # ---------------------------------------------------------------- 5a. commit
  if [ -f "$STATE" ]; then cp "$STATE" "$STATE.prev"; fi
  write_state "$STATE.next"
  mv "$STATE.next" "$STATE"
  log "healthy; committed"
  emit success ok
  exit 0
fi

# ------------------------------------------------------------------ 5b. roll back
REASON=$HEALTH_REASON
log "UNHEALTHY ($REASON); rolling back"
stop_service
if [ -n "$CONFIG_VERSION" ] && [ "$CONFIG_VERSION" != "$CUR_CONFIG_VERSION" ]; then
  rm -rf "${ROOT:?}/configs/$CONFIG_VERSION"
fi
if [ -n "$CUR_IMAGE_DIGEST" ] && [ -n "$CUR_CONFIG_VERSION" ]; then
  start_service "$CUR_IMAGE_TAG" "$CUR_IMAGE_DIGEST" "$ROOT/configs/$CUR_CONFIG_VERSION" \
    "$CUR_IMAGE_SCHEMA" "$DEPLOYMENT_ID-rollback"
  if wait_healthy "$DEPLOYMENT_ID-rollback"; then
    log "rolled back to image $CUR_IMAGE_TAG, config $CUR_CONFIG_VERSION"
    emit rolled_back "$REASON"
    exit 3
  fi
  emit failed "${REASON}+rollback_unhealthy"
  exit 4
fi
emit failed "$REASON"
exit 2
