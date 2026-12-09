#!/usr/bin/env bash
# Move the self-hosted BURNRATE hub container to a release image, verified, with automatic rollback.
#
# Runs as root on the hub host. scripts/release_deploy.py sends it over ssh and runs it from a file:
#   ssh HOST "sudo bash -c 'f=\$(mktemp -t burnrate-rollout.XXXXXX) && cat >\"\$f\" && exec bash \"\$f\" \"\$@\"' rollout.sh ARGS" < deploy/hub/rollout.sh
# ARGS is one of:
#   prepare sha256:DIGEST
#       Pull the release image ahead of time. Nothing that runs changes.
#   rollout vX.Y.Z COMMIT sha256:DIGEST [REQUEST]
#       Check that vX.Y.Z is signed by a trusted key, points at COMMIT, and pins DIGEST; back up the
#       database; switch the hub to DIGEST; wait until it is healthy on DIGEST. On any failure put the
#       image that was running back (and the database backup too, if the new image had migrated the
#       database) and wait until that is healthy again.
#   restore sha256:DIGEST [REQUEST]
#       Put an earlier image back (used when the desktop half of a release fails). Refused when the
#       release being left had migrated the database, because the earlier image cannot open it.
#   status
#
# rollout and restore run as a transient systemd unit (burnrate-hub-rollout), so a dropped ssh
# connection cannot stop a switch halfway. The command waits for the unit and prints its result. Run
# again with the same REQUEST id, it waits for that rollout or returns its stored result instead of
# starting another. Run from standard input (bash -s), everything runs in the foreground.
#
# The last line on stdout is one JSON object; progress goes to stderr.
# Exit codes: 0 done (or already done), 2 refused or failed before anything changed,
#             3 the new image failed and the previous one is back and healthy,
#             4 the hub is not healthy and needs a person (rollback failed or nothing to roll back to).
#
# Host settings come from /etc/burnrate/hub-rollout.env (see docs/hub-container.md). Every command
# that could read standard input gets /dev/null.
set -uo pipefail
umask 022
# The file this script runs from; empty when it arrives on standard input (bash -s).
SELF="${BASH_SOURCE[0]:-}"
case "$SELF" in ""|/*|[A-Za-z]:/*) ;; *) SELF="$PWD/$SELF" ;; esac
# Every path below is absolute. Docker run as the hub's account cannot read the caller's folder.
cd / || exit 2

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
: "${HUB_DOCKER_TIMEOUT:=300}"
: "${HUB_HEALTH_URL:=}"
: "${HUB_HEALTH_TIMEOUT:=90}"
: "${HUB_DB:=}"
: "${HUB_BACKUP_DIR:=}"
: "${HUB_BACKUP_KEEP:=5}"
: "${HUB_PULL_ATTEMPTS:=3}"
: "${HUB_RETRY_DELAY:=2}"
: "${HUB_LOCK:=/run/lock/burnrate-hub-rollout.lock}"
: "${HUB_STATE_DIR:=/var/lib/burnrate-hub-rollout}"
: "${HUB_DETACH:=auto}"
: "${HUB_RUNTIME_MAX:=900}"
UNIT=burnrate-hub-rollout

START=$(date +%s)
MODE="${1:-}"
TAG=""
COMMIT=""
DIGEST=""
PREVIOUS=""
REQUEST=""
NOTE=""

case "$SELF" in */burnrate-rollout.*) trap 'rm -f "$SELF"' EXIT ;; esac

# Progress goes to stderr. A detached rollout also keeps it in the state folder, so the command
# waiting on it can show why it ended the way it did.
log() {
    printf '%s\n' "rollout: $*" >&2
    if [ "${HUB_DETACHED:-0}" = 1 ]; then printf '%s\n' "rollout: $*" >> "$HUB_STATE_DIR/log"; fi
}

# One JSON line. Every value but the detail is checked against a fixed pattern or is a fixed word; the
# detail can hold a path, so the two characters JSON cares about are replaced. A detached rollout also
# leaves the line and its exit code in the state directory for the command that waits on it.
result() {
    local status=$1 code=$2 detail=$3 running health line
    detail="$detail${NOTE:+; $NOTE}"
    detail=${detail//\\//}
    detail=${detail//\"/\'}
    running=$(running_digest)
    if healthy_now; then health=ok; else health=unhealthy; fi
    line=$(printf '{"status":"%s","tag":"%s","digest":"%s","running":"%s","previous":"%s","health":"%s","seconds":%s,"detail":"%s"}' \
        "$status" "$TAG" "$DIGEST" "$running" "$PREVIOUS" "$health" "$(( $(date +%s) - START ))" "$detail")
    if [ "${HUB_DETACHED:-0}" = 1 ]; then
        { printf '%s\n' "$code"; printf '%s\n' "$line"; } > "$HUB_STATE_DIR/result.tmp" \
            && mv -f "$HUB_STATE_DIR/result.tmp" "$HUB_STATE_DIR/result"
    fi
    printf '%s\n' "$line"
    exit "$code"
}

refuse() { log "$1"; result refused 2 "$1"; }

# A time limit on each docker call, where the host has timeout(1) (every Linux host does).
limited() {
    if command -v timeout >/dev/null 2>&1; then timeout "$HUB_DOCKER_TIMEOUT" "$@"; else "$@"; fi
}

dk() {
    if [ -n "$HUB_DOCKER_USER" ]; then
        local uid home
        uid=$(id -u "$HUB_DOCKER_USER") || return 1
        home=$(getent passwd "$HUB_DOCKER_USER" | cut -d: -f6)
        limited runuser -u "$HUB_DOCKER_USER" -- env HOME="$home" XDG_RUNTIME_DIR="/run/user/$uid" \
            ${HUB_DOCKER_HOST:+DOCKER_HOST="$HUB_DOCKER_HOST"} docker "$@" </dev/null
    else
        limited docker "$@" </dev/null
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
# (if one is set).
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
# other line and the file's owner and mode. The new file replaces the old one only once it is complete.
set_image() {
    local ref=$1 env="$HUB_COMPOSE_DIR/.env" tmp kept=0
    tmp=$(mktemp "$HUB_COMPOSE_DIR/.env.XXXXXX") || return 1
    if [ -f "$env" ]; then
        kept=$(grep -vc '^BURNRATE_HUB_IMAGE=' "$env")
        grep -v '^BURNRATE_HUB_IMAGE=' "$env" > "$tmp"
    fi
    printf 'BURNRATE_HUB_IMAGE=%s\n' "$ref" >> "$tmp"
    if [ "$(tail -n 1 "$tmp")" != "BURNRATE_HUB_IMAGE=$ref" ] \
        || [ "$(grep -vc '^BURNRATE_HUB_IMAGE=' "$tmp")" != "$kept" ]; then
        rm -f "$tmp"
        return 1
    fi
    if [ -f "$env" ]; then
        chmod --reference="$env" "$tmp" 2>/dev/null || chmod 600 "$tmp"
        chown --reference="$env" "$tmp" 2>/dev/null || true
    else
        chmod 600 "$tmp"
    fi
    mv -f "$tmp" "$env"
}

switch_to() { set_image "$HUB_IMAGE_REPO@$1" && compose up -d "$HUB_SERVICE" >&2; }

# An image already on the host needs no registry, so a restore still works while the registry is down.
pull() {
    local attempt=1
    if dk image inspect "$HUB_IMAGE_REPO@$1" >/dev/null 2>&1; then
        return 0
    fi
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

# The schema version the app recorded in the database. The app refuses a database whose version is
# newer than its own and accepts additive changes within a version, so this is what decides whether
# an earlier image can still open it.
schema_of() {
    python3 -I -c '
import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
version = "none"
if db.execute("select 1 from sqlite_master where type=? and name=?", ("table", "app_meta")).fetchone():
    row = db.execute("select value from app_meta where key=?", ("schema_version",)).fetchone()
    version = row[0] if row else "none"
print(f"schema-{version}")
' "$1" </dev/null | tr -d '\r'
}

backup_db() {
    BACKUP=""
    [ -n "$HUB_DB" ] || return 0
    [ -n "$HUB_BACKUP_DIR" ] || { log "HUB_DB is set but HUB_BACKUP_DIR is not"; return 1; }
    BACKUP="$HUB_BACKUP_DIR/pre-rollout-${TAG}-${DIGEST:7:12}-$(date -u +%Y%m%dT%H%M%SZ).db"
    ( umask 077; python3 -I -c '
import sqlite3, sys
source = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
target = sqlite3.connect(sys.argv[2])
source.backup(target)
target.close()
source.close()
check = sqlite3.connect(f"file:{sys.argv[2]}?mode=ro", uri=True)
if check.execute("pragma quick_check").fetchone()[0] != "ok":
    raise SystemExit("the backup failed its check")
' "$HUB_DB" "$BACKUP" </dev/null ) || return 1
    log "database backed up to $BACKUP"
    # Keep the newest few pre-rollout copies; each is a whole database.
    ls -1t "$HUB_BACKUP_DIR"/pre-rollout-*.db 2>/dev/null | tail -n +$(( HUB_BACKUP_KEEP + 1 )) \
        | while IFS= read -r old; do rm -f -- "$old"; done
}

# Put the pre-rollout backup in place of a database the failed image migrated. The container is
# stopped first, and the migrated database is kept beside the backups in case anything in it matters.
restore_db() {
    compose stop "$HUB_SERVICE" >&2 || return 1
    ( umask 077; python3 -I -c '
import os, sqlite3, sys
live, backup, keep = sys.argv[1:4]
source = sqlite3.connect(f"file:{live}?mode=ro", uri=True)
target = sqlite3.connect(keep)
source.backup(target)
target.close()
source.close()
st = os.stat(live)
tmp = live + ".rollback"
with open(backup, "rb") as src, open(tmp, "wb") as dst:
    while chunk := src.read(1 << 20):
        dst.write(chunk)
    dst.flush()
    os.fsync(dst.fileno())
if hasattr(os, "chown"):
    os.chown(tmp, st.st_uid, st.st_gid)
os.chmod(tmp, st.st_mode & 0o7777)
for suffix in ("-wal", "-shm"):
    try:
        os.remove(live + suffix)
    except FileNotFoundError:
        pass
os.replace(tmp, live)
' "$HUB_DB" "$BACKUP" "$HUB_BACKUP_DIR/after-failed-${TAG}-$(date -u +%Y%m%dT%H%M%SZ).db" </dev/null ) || return 1
    log "database put back from $BACKUP"
}

# What the last switch replaced, kept so a resumed release still knows the image to go back to.
state_save() {
    mkdir -p "$HUB_STATE_DIR" && chmod 700 "$HUB_STATE_DIR" || return 1
    printf 'tag=%s\ndigest=%s\nprevious=%s\nbackup=%s\nschema=%s\n' "$TAG" "$DIGEST" "$PREVIOUS" "$BACKUP" "$1" \
        > "$HUB_STATE_DIR/state.tmp" && mv -f "$HUB_STATE_DIR/state.tmp" "$HUB_STATE_DIR/state"
}
state_get() { sed -n "s/^$1=//p" "$HUB_STATE_DIR/state" 2>/dev/null | head -n 1; }

verify_tag() {
    local version pattern pins
    version=${TAG#v}
    pattern="myburnrate-hub:$(printf '%s' "$version" | sed 's/[.]/[.]/g')-rc[.][0-9]+@sha256:[0-9a-f]{64}"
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
        | grep -oE "$pattern" | sort -u)
    [ -n "$pins" ] && [ "$(printf '%s\n' "$pins" | wc -l | tr -d ' ')" -eq 1 ] && [ "${pins##*@}" = "$DIGEST" ] \
        || { log "deploy/hub/compose.yaml at $TAG does not pin exactly $DIGEST"; return 1; }
}

check_digest() { [[ "$1" =~ ^sha256:[0-9a-f]{64}$ ]] || { DIGEST=""; refuse "not an image digest"; }; }
check_request() { [ -z "$1" ] || [[ "$1" =~ ^[0-9a-f]{8,32}$ ]] || refuse "not a request id"; }

check_config() {
    [ -f "$HUB_COMPOSE_FILE" ] || refuse "no compose file at $HUB_COMPOSE_FILE"
    if [ -z "$HUB_HEALTH_URL" ] && ! grep -Eq '^[[:space:]]*healthcheck:' "$HUB_COMPOSE_FILE"; then
        log "no HUB_HEALTH_URL: relying on the image's own health check"
    fi
}

take_lock() {
    exec 9>"$HUB_LOCK" || refuse "cannot open the rollout lock $HUB_LOCK"
    flock -n 9 || refuse "another rollout holds $HUB_LOCK"
}

# Run this same command as a transient systemd unit and wait for it, so that losing the ssh
# connection cannot stop it halfway. Only a command run from a file can do this.
can_detach() {
    [ "${HUB_DETACHED:-0}" != 1 ] && [ -n "$SELF" ] && [ -f "$SELF" ] || return 1
    case "$HUB_DETACH" in
        always) return 0 ;;
        never) return 1 ;;
        *) [ -d /run/systemd/system ] && command -v systemd-run >/dev/null 2>&1 ;;
    esac
}

unit_running() {
    case "$(systemctl show -p ActiveState --value "$UNIT" 2>/dev/null)" in
        active|activating|deactivating|reloading) return 0 ;;
        *) return 1 ;;
    esac
}

detach() {
    local request="$*" name
    local -a settings
    mkdir -p "$HUB_STATE_DIR" && chmod 700 "$HUB_STATE_DIR" || refuse "cannot create $HUB_STATE_DIR"
    if unit_running; then
        [ "$(cat "$HUB_STATE_DIR/request" 2>/dev/null)" = "$request" ] && [ -n "$REQUEST" ] \
            || refuse "another rollout is running ($(cat "$HUB_STATE_DIR/request" 2>/dev/null))"
        log "this rollout is already running; waiting for it"
    elif [ -n "$REQUEST" ] && [ "$(cat "$HUB_STATE_DIR/request" 2>/dev/null)" = "$request" ] \
        && [ -s "$HUB_STATE_DIR/result" ]; then
        log "this rollout already finished; its result follows"
    else
        install -m 0700 "$SELF" "$HUB_STATE_DIR/rollout.sh" || refuse "cannot stage the rollout"
        rm -f "$HUB_STATE_DIR/result" "$HUB_STATE_DIR/log"
        printf '%s\n' "$request" > "$HUB_STATE_DIR/request"
        while IFS= read -r name; do
            settings+=("--setenv=$name=${!name}")
        done < <(compgen -e | grep -E '^(HUB_|BURNRATE_ROLLOUT_CONFIG$|DOCKER_CONFIG$|GIT_CONFIG_|PATH$)' | grep -vx 'HUB_DETACHED')
        systemd-run --unit="$UNIT" --collect --quiet --property=RuntimeMaxSec="$HUB_RUNTIME_MAX" \
            ${settings[@]+"${settings[@]}"} --setenv=HUB_DETACHED=1 "$BASH" "$HUB_STATE_DIR/rollout.sh" "$@" </dev/null >&2 \
            || refuse "could not start the $UNIT unit"
        log "running as $UNIT; it carries on if this connection drops"
    fi
    while unit_running; do
        sleep 1
    done
    if [ -f "$HUB_STATE_DIR/log" ]; then cat "$HUB_STATE_DIR/log" >&2; fi
    if [ -s "$HUB_STATE_DIR/result" ]; then
        local code
        code=$(head -n 1 "$HUB_STATE_DIR/result")
        tail -n 1 "$HUB_STATE_DIR/result"
        exit "$code"
    fi
    result lost 4 "the rollout ended without a result; see journalctl -u $UNIT"
}

case "$MODE" in
    rollout|restore)
        if can_detach; then
            case "$MODE" in rollout) REQUEST=${5:-} ;; restore) REQUEST=${3:-} ;; esac
            check_request "$REQUEST"
            detach "$@"
        fi
        ;;
esac

case "$MODE" in
    status)
        check_config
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
        check_request "${3:-}"
        check_config
        take_lock
        PREVIOUS=$(running_digest)
        if [ "$PREVIOUS" = "$DIGEST" ] && healthy_now; then result already 0 "already running and healthy"; fi
        # An image cannot go back past a database migration: the earlier app refuses a newer schema.
        if [ -n "$HUB_DB" ] && [ "$(state_get digest)" = "$PREVIOUS" ] && [ -n "$(state_get schema)" ] \
            && [ "$(schema_of "$HUB_DB")" != "$(state_get schema)" ]; then
            refuse "$PREVIOUS migrated the database, so $DIGEST cannot open it; the hub stays where it is"
        fi
        pull "$DIGEST" || refuse "pull failed after $HUB_PULL_ATTEMPTS attempts"
        set_image "$HUB_IMAGE_REPO@$DIGEST" || refuse "could not update $HUB_COMPOSE_DIR/.env; nothing changed"
        if compose up -d "$HUB_SERVICE" >&2 && wait_healthy_on "$DIGEST"; then result restored 0 "restored and healthy"; fi
        log "$DIGEST did not become healthy; putting $PREVIOUS back"
        if [ -n "$PREVIOUS" ] && switch_to "$PREVIOUS" && wait_healthy_on "$PREVIOUS"; then
            result restore_failed 3 "the restored image was not healthy; $PREVIOUS is back and healthy"
        fi
        result restore_failed 4 "neither the restored nor the previous image became healthy"
        ;;
    rollout)
        TAG=${2:-}
        COMMIT=${3:-}
        [[ "$TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+((a|b|rc)[0-9]+)?$ ]] || { TAG=""; refuse "not a release tag"; }
        [[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]] || { COMMIT=""; refuse "not a commit id"; }
        check_digest "${4:-}"
        DIGEST=$4
        check_request "${5:-}"
        check_config
        take_lock
        verify_tag || refuse "the release tag did not verify; nothing changed"
        PREVIOUS=$(running_digest)
        if [ "$PREVIOUS" = "$DIGEST" ] && healthy_now; then
            # A resumed release: report the image this release replaced, if this host switched it.
            PREVIOUS=""
            if [ "$(state_get tag)" = "$TAG" ] && [ "$(state_get digest)" = "$DIGEST" ]; then
                PREVIOUS=$(state_get previous)
            fi
            result already 0 "already running and healthy"
        fi
        pull "$DIGEST" || refuse "pull failed after $HUB_PULL_ATTEMPTS attempts; nothing changed"
        backup_db || refuse "database backup failed; nothing changed"
        SCHEMA=""
        if [ -n "$BACKUP" ]; then SCHEMA=$(schema_of "$BACKUP") || refuse "could not read the backup's schema"; fi
        state_save "$SCHEMA" || refuse "could not record the switch in $HUB_STATE_DIR; nothing changed"
        set_image "$HUB_IMAGE_REPO@$DIGEST" || refuse "could not update $HUB_COMPOSE_DIR/.env; nothing changed"
        log "switching ${PREVIOUS:-nothing} -> $DIGEST"
        if compose up -d "$HUB_SERVICE" >&2 && wait_healthy_on "$DIGEST"; then
            result ok 0 "running and healthy"
        fi
        log "$DIGEST did not become healthy within ${HUB_HEALTH_TIMEOUT}s"
        if [ -z "$PREVIOUS" ]; then
            result failed 4 "the new image is not healthy and there was no earlier image to put back"
        fi
        if [ -n "$SCHEMA" ] && [ "$(schema_of "$HUB_DB")" != "$SCHEMA" ]; then
            log "the new image migrated the database; putting the backup back first"
            restore_db || result rollback_failed 4 "the database could not be put back; the hub is stopped"
            NOTE="database put back from the pre-rollout backup"
        fi
        log "putting $PREVIOUS back"
        if switch_to "$PREVIOUS" && wait_healthy_on "$PREVIOUS"; then
            result rolled_back 3 "the new image was not healthy; the previous one is back and healthy"
        fi
        result rollback_failed 4 "neither the new nor the previous image became healthy"
        ;;
    *)
        log "usage: rollout.sh prepare DIGEST | rollout TAG COMMIT DIGEST [REQUEST] | restore DIGEST [REQUEST] | status"
        exit 2
        ;;
esac
