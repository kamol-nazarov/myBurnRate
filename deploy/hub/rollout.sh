#!/usr/bin/env bash
# Move the self-hosted BURNRATE hub container to a release image, verified, with automatic rollback.
#
# Runs as root on the hub host, normally through scripts/release_deploy.py:
#   ssh HOST 'sudo bash -s -- prepare sha256:DIGEST' < deploy/hub/rollout.sh
#       Pull the release image ahead of time. Nothing that runs changes.
#   ssh HOST 'sudo bash -s -- rollout vX.Y.Z COMMIT sha256:DIGEST' < deploy/hub/rollout.sh
#       Check that vX.Y.Z is signed by a trusted key, points at COMMIT, and pins DIGEST; back up the
#       database; switch the hub to DIGEST; wait until it is healthy on DIGEST; on any failure put the
#       image that was running back and wait until that is healthy again.
#   ssh HOST 'sudo bash -s -- restore sha256:DIGEST' < deploy/hub/rollout.sh
#       Put an earlier image back (used when the desktop half of a release fails).
#   ssh HOST 'sudo bash -s -- status' < deploy/hub/rollout.sh
#
# The last line on stdout is one JSON object; progress goes to stderr.
# Exit codes: 0 done (or already done), 2 refused or failed before anything changed,
#             3 the new image failed and the previous one is back and healthy,
#             4 the hub is not healthy and needs a person (rollback failed or nothing to roll back to).
#
# Host settings come from /etc/burnrate/hub-rollout.env (see docs/hub-container.md). Every command
# that could read standard input gets /dev/null, because this script itself arrives on standard input.
set -uo pipefail
umask 022

CONFIG="${BURNRATE_ROLLOUT_CONFIG:-/etc/burnrate/hub-rollout.env}"
if [ -r "$CONFIG" ]; then
    # shellcheck disable=SC1090
    . "$CONFIG"
fi
: "${HUB_IMAGE_REPO:=ghcr.io/kamol-nazarov/myburnrate-hub}"
: "${HUB_CHECKOUT:=/opt/burnrate}"
: "${HUB_ALLOWED_SIGNERS:=/etc/burnrate/release-allowed-signers}"
: "${HUB_COMPOSE_DIR:=/srv/burnrate-hub}"
: "${HUB_COMPOSE_FILE:=$HUB_COMPOSE_DIR/compose.yaml}"
: "${HUB_SERVICE:=hub}"
: "${HUB_DOCKER_USER:=}"
: "${HUB_DOCKER_HOST:=}"
: "${HUB_HEALTH_URL:=}"
: "${HUB_HEALTH_TIMEOUT:=90}"
: "${HUB_DB:=}"
: "${HUB_BACKUP_DIR:=}"
: "${HUB_PULL_ATTEMPTS:=3}"
: "${HUB_RETRY_DELAY:=2}"
: "${HUB_LOCK:=/run/lock/burnrate-hub-rollout.lock}"

START=$(date +%s)
MODE="${1:-}"
TAG=""
COMMIT=""
DIGEST=""
PREVIOUS=""

log() { printf '%s\n' "rollout: $*" >&2; }

# One JSON line. Every value but the detail is checked against a fixed pattern or is a fixed word; the
# detail can hold a path, so the two characters JSON cares about are replaced.
result() {
    local status=$1 code=$2 detail=$3 running health
    detail=${detail//\\//}
    detail=${detail//\"/\'}
    running=$(running_digest)
    if healthy_now; then health=ok; else health=unhealthy; fi
    printf '{"status":"%s","tag":"%s","digest":"%s","running":"%s","previous":"%s","health":"%s","seconds":%s,"detail":"%s"}\n' \
        "$status" "$TAG" "$DIGEST" "$running" "$PREVIOUS" "$health" "$(( $(date +%s) - START ))" "$detail"
    exit "$code"
}

refuse() { log "$1"; result refused 2 "$1"; }

dk() {
    if [ -n "$HUB_DOCKER_USER" ]; then
        local uid
        uid=$(id -u "$HUB_DOCKER_USER") || return 1
        runuser -u "$HUB_DOCKER_USER" -- env XDG_RUNTIME_DIR="/run/user/$uid" \
            ${HUB_DOCKER_HOST:+DOCKER_HOST="$HUB_DOCKER_HOST"} docker "$@" </dev/null
    else
        docker "$@" </dev/null
    fi
}

compose() { dk compose --project-directory "$HUB_COMPOSE_DIR" -f "$HUB_COMPOSE_FILE" "$@"; }

# The digest of the image the hub container is running, from the image's repository digests.
running_digest() {
    local cid image
    cid=$(compose ps -q "$HUB_SERVICE" 2>/dev/null | head -n 1)
    [ -n "$cid" ] || return 0
    image=$(dk inspect --format '{{.Image}}' "$cid" 2>/dev/null) || return 0
    dk image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$image" 2>/dev/null \
        | sed -n "s#^${HUB_IMAGE_REPO}@\(sha256:[0-9a-f]\{64\}\)\$#\1#p" | head -n 1
}

# Healthy: the container runs, its own health check (if it has one) passes, and so does the health URL
# (if one is set). check_config insists that at least one of the two exists.
healthy_now() {
    local cid state
    cid=$(compose ps -q "$HUB_SERVICE" 2>/dev/null | head -n 1)
    [ -n "$cid" ] || return 1
    state=$(dk inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid" 2>/dev/null) || return 1
    case "$state" in
        "running healthy") ;;
        "running none") [ -n "$HUB_HEALTH_URL" ] || return 1 ;;
        *) return 1 ;;
    esac
    if [ -n "$HUB_HEALTH_URL" ]; then
        curl -fsS --max-time 3 "$HUB_HEALTH_URL" </dev/null 2>/dev/null | grep -Eq '"status" *: *"ok"' || return 1
    fi
    return 0
}

wait_healthy_on() {
    local want=$1 deadline=$(( $(date +%s) + HUB_HEALTH_TIMEOUT ))
    while :; do
        if [ "$(running_digest)" = "$want" ] && healthy_now; then
            return 0
        fi
        [ "$(date +%s)" -lt "$deadline" ] || return 1
        sleep 1
    done
}

# Point the compose project at an image by writing BURNRATE_HUB_IMAGE into its .env file, keeping every
# other line (the access token lives there) and the file's owner and mode.
set_image() {
    local ref=$1 env="$HUB_COMPOSE_DIR/.env" tmp
    tmp=$(mktemp "$HUB_COMPOSE_DIR/.env.XXXXXX") || return 1
    {
        if [ -f "$env" ]; then grep -v '^BURNRATE_HUB_IMAGE=' "$env"; fi
        printf 'BURNRATE_HUB_IMAGE=%s\n' "$ref"
    } > "$tmp"
    if [ -f "$env" ]; then
        chmod --reference="$env" "$tmp" 2>/dev/null || chmod 600 "$tmp"
        chown --reference="$env" "$tmp" 2>/dev/null || true
    else
        chmod 600 "$tmp"
    fi
    mv -f "$tmp" "$env"
}

switch_to() {
    set_image "$HUB_IMAGE_REPO@$1" && compose up -d "$HUB_SERVICE" >&2
}

pull() {
    local attempt=1
    while :; do
        if dk pull -q "$HUB_IMAGE_REPO@$1" >/dev/null; then
            return 0
        fi
        [ "$attempt" -lt "$HUB_PULL_ATTEMPTS" ] || return 1
        log "pull attempt $attempt failed; retrying"
        sleep $(( HUB_RETRY_DELAY * attempt ))
        attempt=$(( attempt + 1 ))
    done
}

backup_db() {
    [ -n "$HUB_DB" ] || return 0
    [ -n "$HUB_BACKUP_DIR" ] || { log "HUB_DB is set but HUB_BACKUP_DIR is not"; return 1; }
    local target
    target="$HUB_BACKUP_DIR/pre-rollout-${TAG}-${DIGEST:7:12}-$(date -u +%Y%m%dT%H%M%SZ).db"
    python3 -I -c '
import sqlite3, sys
source = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
target = sqlite3.connect(sys.argv[2])
source.backup(target)
target.close()
source.close()
check = sqlite3.connect(f"file:{sys.argv[2]}?mode=ro", uri=True)
if check.execute("pragma quick_check").fetchone()[0] != "ok":
    raise SystemExit("the backup failed its check")
' "$HUB_DB" "$target" </dev/null || return 1
    chmod 600 "$target"
    log "database backed up to $target"
}

verify_tag() {
    local version pins
    version=${TAG#v}
    git -C "$HUB_CHECKOUT" fetch -q --no-tags origin "refs/tags/$TAG:refs/tags/$TAG" </dev/null \
        || { log "could not fetch $TAG (a tag that moved is refused too)"; return 1; }
    [ "$(git -C "$HUB_CHECKOUT" cat-file -t "refs/tags/$TAG" </dev/null)" = tag ] \
        || { log "$TAG is not an annotated tag"; return 1; }
    git -C "$HUB_CHECKOUT" -c gpg.ssh.allowedSignersFile="$HUB_ALLOWED_SIGNERS" -c gpg.minTrustLevel=fully \
        verify-tag "refs/tags/$TAG" </dev/null >/dev/null 2>&1 \
        || { log "$TAG is not signed by a key in $HUB_ALLOWED_SIGNERS"; return 1; }
    [ "$(git -C "$HUB_CHECKOUT" rev-parse --verify "refs/tags/$TAG^{commit}" </dev/null)" = "$COMMIT" ] \
        || { log "$TAG does not point at $COMMIT"; return 1; }
    pins=$(git -C "$HUB_CHECKOUT" show "refs/tags/$TAG:deploy/hub/compose.yaml" </dev/null \
        | grep -oE "myburnrate-hub:${version//./\\.}-rc\.[0-9]+@sha256:[0-9a-f]{64}" | sort -u)
    [ -n "$pins" ] && [ "$(printf '%s\n' "$pins" | wc -l)" -eq 1 ] && [ "${pins##*@}" = "$DIGEST" ] \
        || { log "deploy/hub/compose.yaml at $TAG does not pin exactly $DIGEST"; return 1; }
}

check_digest() { [[ "$1" =~ ^sha256:[0-9a-f]{64}$ ]] || { DIGEST=""; refuse "not an image digest"; }; }

check_config() {
    [ -f "$HUB_COMPOSE_FILE" ] || refuse "no compose file at $HUB_COMPOSE_FILE"
    if [ -z "$HUB_HEALTH_URL" ] && ! grep -Eq '^[[:space:]]*healthcheck:' "$HUB_COMPOSE_FILE"; then
        # The image has its own HEALTHCHECK, but one that only runs every 30 s; say what to wait on.
        log "no HUB_HEALTH_URL: relying on the image's own health check"
    fi
}

take_lock() {
    exec 9>"$HUB_LOCK" || refuse "cannot open the rollout lock $HUB_LOCK"
    flock -n 9 || refuse "another rollout holds $HUB_LOCK"
}

case "$MODE" in
    status)
        check_config
        PREVIOUS=""
        DIGEST=$(running_digest)
        result status 0 "running image and health"
        ;;
    prepare)
        check_digest "${2:-}"
        DIGEST=$2
        check_config
        if pull "$DIGEST"; then result pulled 0 "image is on the host; nothing that runs changed"; fi
        refuse "pull failed after $HUB_PULL_ATTEMPTS attempts"
        ;;
    restore)
        check_digest "${2:-}"
        DIGEST=$2
        check_config
        take_lock
        PREVIOUS=$(running_digest)
        if [ "$PREVIOUS" = "$DIGEST" ] && healthy_now; then result already 0 "already running and healthy"; fi
        pull "$DIGEST" || refuse "pull failed after $HUB_PULL_ATTEMPTS attempts"
        if switch_to "$DIGEST" && wait_healthy_on "$DIGEST"; then result restored 0 "restored and healthy"; fi
        result restore_failed 4 "the restored image did not become healthy"
        ;;
    rollout)
        TAG=${2:-}
        COMMIT=${3:-}
        [[ "$TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+((a|b|rc)[0-9]+)?$ ]] || { TAG=""; refuse "not a release tag"; }
        [[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]] || { COMMIT=""; refuse "not a commit id"; }
        check_digest "${4:-}"
        DIGEST=$4
        check_config
        take_lock
        verify_tag || refuse "the release tag did not verify; nothing changed"
        PREVIOUS=$(running_digest)
        if [ "$PREVIOUS" = "$DIGEST" ] && healthy_now; then result already 0 "already running and healthy"; fi
        pull "$DIGEST" || refuse "pull failed after $HUB_PULL_ATTEMPTS attempts; nothing changed"
        backup_db || refuse "database backup failed; nothing changed"
        log "switching ${PREVIOUS:-nothing} -> $DIGEST"
        if switch_to "$DIGEST" && wait_healthy_on "$DIGEST"; then
            result ok 0 "running and healthy"
        fi
        log "$DIGEST did not become healthy within ${HUB_HEALTH_TIMEOUT}s"
        if [ -z "$PREVIOUS" ]; then
            result failed 4 "the new image is not healthy and there was no earlier image to put back"
        fi
        log "putting $PREVIOUS back"
        if switch_to "$PREVIOUS" && wait_healthy_on "$PREVIOUS"; then
            result rolled_back 3 "the new image was not healthy; the previous one is back and healthy"
        fi
        result rollback_failed 4 "neither the new nor the previous image became healthy"
        ;;
    *)
        log "usage: rollout.sh prepare DIGEST | rollout TAG COMMIT DIGEST | restore DIGEST | status"
        exit 2
        ;;
esac
