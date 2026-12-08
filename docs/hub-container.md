# Running the hub from the release image

A self-hosted hub can run from the published hub image instead of a source checkout. A release then
moves it by image digest: `deploy/hub/rollout.sh` checks the signed version tag on the host,
switches the container to the digest the tag pins, waits until the hub is healthy on it, and puts
the previous image back by itself when it is not. The switch takes seconds and runs alongside the
desktop build (see [releasing](releasing.md)).

This page is for a hub that sits behind a reverse proxy on the same machine, such as Tailscale
Serve, and listens on `127.0.0.1:17331`. A hub that terminates HTTPS itself uses
`deploy/hub/compose.yaml` and [self-hosting](self-hosting.md) instead.

## Decisions before migrating

The container keeps what the systemd unit enforces where Docker has an equivalent. Three things
have no direct equivalent and need the owner's call:

| systemd today | In the container | Decision |
| --- | --- | --- |
| `CPUQuota=400%` | not set | Rootless Docker refuses a CPU cap unless the user's `cpu` cgroup controller is delegated. Delegate it and add `cpus: 4`, or go without. |
| `Requires=` on a host guard unit | nothing | Keep the guard as a dependency of the rootless Docker user service, or check it in a wrapper. |
| `ExecStartPre=` host security preflight | nothing | The preflight checks the old unit's layout. Adapt it to the container (compose dir, `.env` modes, image digest) or retire it for this service. |

Everything else maps directly:

| systemd | `deploy/hub/compose.loopback.yaml` |
| --- | --- |
| `User=` a dedicated account | image user (uid 10001) inside the rootless user namespace of a dedicated account |
| `NoNewPrivileges=yes` | `security_opt: no-new-privileges` |
| `CapabilityBoundingSet=` (empty) | `cap_drop: [ALL]` |
| `ProtectSystem=strict`, `StateDirectory=` | `read_only: true`; only `/data` (a bind mount) is writable |
| `PrivateTmp=yes` | `tmpfs: /tmp` |
| `MemoryMax=12G`, `TasksMax=512` | `mem_limit: 12g`, `pids_limit: 512` |
| `Protect*`, `Restrict*`, `SystemCallArchitectures=` | Docker's default seccomp and AppArmor profiles, plus the user namespace |
| `LogNamespace=` | the `local` log driver with rotation (`journald` works too) |

## One-time migration

Run as root on the hub host. The hub is down for about a minute during step 5. Nothing is deleted:
the old state directory stays where it is until you remove it yourself.

1. **Rootless Docker for the hub's account.** Give the account its own rootless Docker, set up the
   same way as other services on the host: a free 65,536-id range in `/etc/subuid` and
   `/etc/subgid`, `loginctl enable-linger <account>`, then `dockerd-rootless-setuptool.sh install`
   as that account. Check with
   `runuser -u <account> -- env XDG_RUNTIME_DIR=/run/user/<uid> DOCKER_HOST=unix:///run/user/<uid>/docker.sock docker info`.
2. **Compose directory.** Create `/srv/burnrate-hub` (owner `<account>`, mode 700). Copy
   `deploy/hub/compose.loopback.yaml` into it as `compose.yaml`. Create, both mode 600 and owned by
   `<account>`:
   - `.env` with `BURNRATE_HUB_IMAGE=ghcr.io/kamol-nazarov/myburnrate-hub@sha256:<the current release's digest>`
     (the digest pinned in `deploy/hub/compose.yaml` at the current version tag). If the database
     file is not called `spend.db`, add `BURNRATE_HUB_DATABASE=<its file name>`.
   - `hub.env` with the hub's settings, copied from `systemctl show <unit> -p Environment`. Leave
     out `SPEND_DATABASE_PATH`, `HOME`, `XDG_CACHE_HOME` and `PYTHONDONTWRITEBYTECODE`, which the
     compose file sets for the container, and add `BURNRATE_TRUSTED_PROXIES=172.31.231.1`.
3. **Rollout settings.** Write `/etc/burnrate/hub-rollout.env` (root, mode 600). See
   [the reference](#rollout-settings) below for every setting.

   ```sh
   HUB_COMPOSE_DIR=/srv/burnrate-hub
   HUB_DOCKER_USER=<account>
   HUB_DOCKER_HOST=unix:///run/user/<uid>/docker.sock
   HUB_HEALTH_URL=http://127.0.0.1:17331/healthz
   HUB_DB=/srv/burnrate-hub/data/spend.db
   HUB_BACKUP_DIR=/var/backups/burnrate-hub
   ```

   The checkout (`HUB_CHECKOUT`, default `/opt/burnrate`) and the trusted keys
   (`HUB_ALLOWED_SIGNERS`, default `/etc/burnrate/release-allowed-signers`) stay. The rollout reads
   version tags and their signatures from them, never from the image.
4. **Pull the image ahead of time.** `bash deploy/hub/rollout.sh prepare sha256:<digest>` changes
   nothing that runs.
5. **Cut over.**
   1. Back up the database with SQLite's backup API (not `cp`) to `/var/backups/burnrate-hub/`.
   2. `systemctl disable --now <unit>`.
   3. Copy the state directory: `cp -a /var/lib/burnrate/. /srv/burnrate-hub/data/`, then
      `chown -R <account>: /srv/burnrate-hub/data`.
   4. Hand the files to the image's user inside the user namespace:
      `runuser -u <account> -- docker run --rm --user 0 -v /srv/burnrate-hub/data:/data --entrypoint chown <image> -R burnrate: /data`.
      Run it with the same `XDG_RUNTIME_DIR` and `DOCKER_HOST` as in step 1.
   5. `runuser -u <account> -- docker compose --project-directory /srv/burnrate-hub up -d hub`,
      with the same environment as in step 1.
   6. `bash deploy/hub/rollout.sh status` must report the digest and `"health":"ok"`.
6. **Check through the proxy.** Open the dashboard and the HUD over the tailnet. The access log
   (`docker compose logs hub`) shows the address the proxy's requests arrive from. If it is not
   `172.31.231.1`, put the address it shows in `BURNRATE_TRUSTED_PROXIES` in `hub.env` and run
   `docker compose up -d hub`. This keeps sign-in throttling working on real client addresses.
7. **From this PC:** `python scripts/release_deploy.py status` must exit 0 with health `ok`.

**Undoing the migration:** `docker compose down`, then `systemctl enable --now <unit>`. The unit
still uses `/var/lib/burnrate`, as it was before step 5. Changes made while the container ran stay
in `/srv/burnrate-hub/data`; copy them back the same way if you need them.

## How a release moves the hub

`scripts/release_deploy.py` runs the script over ssh as root: `ssh HOST 'sudo bash -s -- ARGS' < deploy/hub/rollout.sh`.

| Command | What it does |
| --- | --- |
| `prepare DIGEST` | Pulls the image. Nothing that runs changes. |
| `rollout TAG COMMIT DIGEST` | Fetches the tag. Refuses a tag that moved, one that is not annotated or not signed by a trusted key, one that points elsewhere, or one whose `deploy/hub/compose.yaml` does not pin exactly `DIGEST`. Then: lock, back up the database, switch, wait until healthy on `DIGEST`. If that fails, it puts the previous image back and waits for that. |
| `restore DIGEST` | Puts an earlier image back. The release uses it when the desktop half fails after the hub moved. |
| `status` | Reports the running digest and health. |

Progress goes to stderr. The last line on stdout is one JSON object:
`{"status", "tag", "digest", "running", "previous", "health", "seconds", "detail"}`.

| Exit | Meaning |
| --- | --- |
| 0 | done, or already done |
| 2 | refused or failed before anything changed |
| 3 | the new image was not healthy; the previous one is back and healthy |
| 4 | the hub is not healthy and needs a person |

Healthy means three things: the container is running, its health check passes, and
`HUB_HEALTH_URL`, when set, answers `{"status": "ok"}`. The running image is read from the
container's image's repository digests, not from a tag.

## Rollout settings

`/etc/burnrate/hub-rollout.env` is read by the shell. Set `BURNRATE_ROLLOUT_CONFIG` to use
another file.

| Setting | Default | |
| --- | --- | --- |
| `HUB_IMAGE_REPO` | `ghcr.io/kamol-nazarov/myburnrate-hub` | image repository |
| `HUB_CHECKOUT` | `/opt/burnrate` | git checkout the version tags are fetched into and verified in |
| `HUB_ALLOWED_SIGNERS` | `/etc/burnrate/release-allowed-signers` | trusted release keys (the same list as `.github/release-allowed-signers` on prod) |
| `HUB_COMPOSE_DIR` | `/srv/burnrate-hub` | compose project directory (holds `.env`, which the rollout rewrites) |
| `HUB_COMPOSE_FILE` | `$HUB_COMPOSE_DIR/compose.yaml` | |
| `HUB_SERVICE` | `hub` | compose service name |
| `HUB_DOCKER_USER` | empty | run docker as this account (rootless Docker) |
| `HUB_DOCKER_HOST` | empty | `DOCKER_HOST` for that account |
| `HUB_HEALTH_URL` | empty | local health URL that must answer `{"status": "ok"}` |
| `HUB_HEALTH_TIMEOUT` | `90` | seconds to wait for a switched image to turn healthy |
| `HUB_DB` | empty | database to back up before each switch |
| `HUB_BACKUP_DIR` | empty | where those backups go (required with `HUB_DB`) |
| `HUB_PULL_ATTEMPTS` | `3` | pull retries, with a growing pause of `HUB_RETRY_DELAY` seconds |
| `HUB_LOCK` | `/run/lock/burnrate-hub-rollout.lock` | one rollout at a time |

The rehearsal in `tests_spend/test_hub_rollout_docker.py` runs this script on a real Docker engine
with the published images on every pull request that changes it. It covers a switch that keeps the
database, a repeat, a restore, an automatic rollback and a refused untrusted tag.
