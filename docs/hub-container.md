# Running the hub from the release image

A self-hosted hub can run from the published hub image instead of a source checkout. A release then
moves it by image digest with `deploy/hub/rollout.sh`, which:

- checks the signed version tag on the host;
- switches the container to the digest the tag pins;
- waits until the hub is healthy on that digest;
- puts the previous image back by itself when it is not.

On a real host the switch takes about 6 seconds and runs alongside the desktop build (see
[releasing](releasing.md)).

This page is for a hub behind a reverse proxy on the same machine, such as Tailscale Serve, that
listens on `127.0.0.1:17331`. A hub that terminates HTTPS itself uses `deploy/hub/compose.yaml` and
[self-hosting](self-hosting.md) instead.

## The container

`deploy/hub/compose.loopback.yaml` runs one `hub` service.

- **Network.** The hub binds a fixed address on a private bridge network (`172.31.231.10`), and only
  the host's `127.0.0.1:17331` reaches it.
- **Proxy address.** The proxy's requests arrive from the bridge gateway, `172.31.231.1`, so
  `BURNRATE_TRUSTED_PROXIES=172.31.231.1` keeps sign-in throttling on real client addresses. The
  access log then shows the tailnet addresses of your devices.
- **Health check.** It asks the bound address every second while the hub starts, so "healthy"
  follows within a second or two of the hub answering.
- **Settings.** The `.env` file beside `compose.yaml` holds the image (the rollout rewrites that
  line) and the variables below. `hub.env` holds the hub's own settings.

| `.env` | Default | |
| --- | --- | --- |
| `BURNRATE_HUB_IMAGE` | (required) | `ghcr.io/kamol-nazarov/myburnrate-hub@sha256:…`, written by the rollout |
| `BURNRATE_HUB_PORT` | `17331` | host loopback port |
| `BURNRATE_HUB_DATA` | `./data` | host folder with the hub's data |
| `BURNRATE_HUB_DATA_MOUNT` | `/data` | where the container sees it; also the hub's `HOME` |
| `BURNRATE_HUB_DATA_ROOT` | `/data` | `BURNRATE_DATA_ROOT`; empty means the `$HOME/.local/share/BURNRATE` layout of a systemd install |
| `BURNRATE_HUB_DATABASE` | `spend.db` | database file in the data folder |
| `BURNRATE_HUB_USER` | `10001` | user the hub runs as; see below |
| `BURNRATE_HUB_CPUS` | `0` (no cap) | CPU cap; needs the `cpu` cgroup controller delegated to a rootless Docker user |

### What the container keeps from a hardened systemd unit

| systemd | container |
| --- | --- |
| `User=` a dedicated account | rootless Docker run by that account; the hub runs as `BURNRATE_HUB_USER` inside its user namespace |
| `NoNewPrivileges=yes`, `CapabilityBoundingSet=` | `no-new-privileges`, `cap_drop: [ALL]` |
| `ProtectSystem=strict`, `StateDirectory=` | `read_only: true`; only the data folder (a bind mount) and a `/tmp` tmpfs are writable |
| `MemoryMax=12G`, `TasksMax=512`, `CPUQuota=400%` | `mem_limit: 12g`, `pids_limit: 512`, `BURNRATE_HUB_CPUS=4` |
| `Protect*`, `Restrict*`, `SystemCallArchitectures=` | Docker's default seccomp profile and the user namespace |
| the unit's other drop-ins (host guard, preflight, journal) | kept: the unit still starts and stops the container (step 6) |

## Moving a systemd hub

The hub's data stays where it is and keeps its owner. The unit keeps its name, its other drop-ins
and its port. Backups, health probes, firewall rules and status exports that point at the database
path, the unit or the port therefore keep working. Run everything as root. `<account>` is the
unit's `User=`, and `<uid>` is its number.

1. **Rootless Docker for the account.**
   - Give the account a free 65,536-id range in `/etc/subuid` and `/etc/subgid`.
   - Put `$HOME/.config/docker/daemon.json` with `data-root` outside the hub's data (for example
     `/var/lib/burnrate-runtime/docker`), `hosts: ["unix:///run/user/<uid>/docker.sock"]` and the
     systemd cgroup driver.
   - Add a user unit running `dockerd-rootless.sh`, then `loginctl enable-linger <account>` and
     `systemctl --user enable --now docker` as the account.
2. **Compose folder.** Create `/srv/burnrate-hub`, owned by the account with mode 700. Put
   `compose.loopback.yaml` in it as `compose.yaml`, with these two files beside it, both mode 600:
   - `.env` mounts the state folder at its own path, so paths the hub stored stay valid. On rootless
     Docker, user `0:0` *is* the account, so the files keep their owner. Never use `0:0` with
     rootful Docker.

     ```sh
     BURNRATE_HUB_DATA=/var/lib/burnrate
     BURNRATE_HUB_DATA_MOUNT=/var/lib/burnrate
     BURNRATE_HUB_DATA_ROOT=
     BURNRATE_HUB_DATABASE=<the database file name>
     BURNRATE_HUB_USER=0:0
     BURNRATE_HUB_CPUS=4
     BURNRATE_HUB_IMAGE=ghcr.io/kamol-nazarov/myburnrate-hub@sha256:<the current release's digest>
     ```

   - `hub.env` holds the unit's environment (`systemctl show <unit> -p Environment`), minus `HOME`,
     `XDG_CACHE_HOME`, `SPEND_DATABASE_PATH`, `PYTHONDONTWRITEBYTECODE` and
     `BURNRATE_CENTRAL_SERVER`, which the compose file sets. Add
     `BURNRATE_TRUSTED_PROXIES=172.31.231.1`.
3. **Rollout settings.** Write `/etc/burnrate/hub-rollout.env` (root, mode 600; every setting is
   in [the reference](#rollout-settings)):

   ```sh
   HUB_COMPOSE_DIR=/srv/burnrate-hub
   HUB_DOCKER_USER=<account>
   HUB_DOCKER_HOST=unix:///run/user/<uid>/docker.sock
   HUB_HEALTH_URL=http://127.0.0.1:17331/healthz
   HUB_DB=/var/lib/burnrate/<the database file name>
   HUB_BACKUP_DIR=/var/backups/burnrate-hub-rollout
   ```

   Add the release signing keys to `/etc/burnrate/release-allowed-signers`, the same list as
   `.github/release-allowed-signers`. The checkout stays (`HUB_CHECKOUT`, default
   `/opt/burnrate`): the rollout reads version tags and their signatures from it.
4. **Pull ahead.** `python scripts/release_deploy.py prepare …` does this as part of a release. By
   hand: `rollout.sh prepare sha256:<digest>`.
5. **Rehearse beside the live hub.** Use a second compose folder with its own
   `COMPOSE_PROJECT_NAME`, port and empty data folder, and a rollout settings file pointing at it
   (`BURNRATE_ROLLOUT_CONFIG=…`). Then switch, restore and check `status`. Remove the rehearsal
   (`docker compose down`) before step 6, because it uses the same network range.
6. **Cut over.** First back up the database with SQLite's backup API. Then add
   `/etc/systemd/system/<unit>.service.d/95-container.conf`, so the unit starts and stops the
   container instead of the checkout. Then run `systemctl daemon-reload` and
   `systemctl restart <unit>`. The hub was back in 6 seconds on the first host moved.

   ```ini
   [Unit]
   Wants=user@<uid>.service
   After=user@<uid>.service

   [Service]
   Type=oneshot
   RemainAfterExit=yes
   Restart=no
   WorkingDirectory=/
   Environment=XDG_RUNTIME_DIR=/run/user/<uid> DOCKER_HOST=unix:///run/user/<uid>/docker.sock
   # The daemon's socket lives under /run/user.
   ProtectHome=no
   ExecStartPre=/bin/sh -c 'for i in $(seq 1 90); do docker info >/dev/null 2>&1 && exit 0; sleep 1; done; exit 1'
   ExecStart=
   ExecStart=/usr/bin/docker compose --project-directory /srv/burnrate-hub up -d --wait --wait-timeout 150 hub
   ExecStop=/usr/bin/docker compose --project-directory /srv/burnrate-hub stop hub
   TimeoutStartSec=300
   TimeoutStopSec=60
   ```

   The container restarts by itself (`restart: unless-stopped`), and starts at boot with the
   account's Docker.
7. **Check.**
   - `python scripts/release_deploy.py status` exits 0 with the digest and health `ok`.
   - The dashboard and the HUD work over the tailnet.
   - `docker compose logs hub` shows your devices' tailnet addresses.

**Undoing it:** remove `95-container.conf`, run `systemctl daemon-reload`, run `docker compose down`
as the account, and run `systemctl restart <unit>`. The checkout serves the same data again.

Once moved, update the hub only through releases. An update of the checkout no longer changes what
runs.

## How a release moves the hub

`scripts/release_deploy.py` sends the script over ssh. The hub saves it to a file and runs it as root:
`ssh HOST "sudo bash -c 'f=$(mktemp …) && cat >\"$f\" && exec bash \"$f\" \"$@\"' rollout.sh ARGS" < deploy/hub/rollout.sh`.

| Command | What it does |
| --- | --- |
| `prepare DIGEST` | Pulls the image. Nothing that runs changes. |
| `rollout TAG COMMIT DIGEST [REQUEST]` | Refuses the tag if it moved, is not annotated, is not signed by a trusted key, points elsewhere, or its `deploy/hub/compose.yaml` does not pin exactly `DIGEST`. Otherwise it locks, backs up the database, records what it replaces, switches and waits until healthy on `DIGEST`. On failure it puts the previous image back. If the new image had raised the database's schema version, it first puts the backup back too. |
| `restore DIGEST [REQUEST]` | Puts an earlier image back; the release uses it when the desktop half fails after the hub moved. Refused, leaving the healthy hub alone, when the release being left raised the schema version, because the earlier app refuses a newer schema. |
| `status` | Reports the running digest and health. |

`rollout` and `restore` run as a transient systemd unit, `burnrate-hub-rollout`, so a dropped ssh
connection cannot stop a switch halfway. The command waits for the unit and prints its result.
Asked again with the same `REQUEST` id, which is how the release retries, it waits for that rollout
or returns its stored result instead of starting another. Read the journal with
`journalctl -u burnrate-hub-rollout`.

Progress goes to stderr. The last line on stdout is one JSON object:
`{"status", "tag", "digest", "running", "previous", "health", "seconds", "detail"}`.

| Exit | Meaning |
| --- | --- |
| 0 | done, or already done |
| 2 | refused or failed before anything changed |
| 3 | the new image was not healthy; the previous one is back and healthy |
| 4 | the hub is not healthy and needs a person |

Healthy means the container is running, its health check passes, and `HUB_HEALTH_URL` (when set)
answers `{"status": "ok"}`. The running image is read from its repository digests, not from a tag.

## Rollout settings

`/etc/burnrate/hub-rollout.env` is read by the shell. Set `BURNRATE_ROLLOUT_CONFIG` to use
another file.

| Setting | Default | |
| --- | --- | --- |
| `HUB_IMAGE_REPO` | `ghcr.io/kamol-nazarov/myburnrate-hub` | image repository |
| `HUB_CHECKOUT` | `/opt/burnrate` | git checkout the version tags are fetched into and verified in |
| `HUB_ALLOWED_SIGNERS` | `/etc/burnrate/release-allowed-signers` | trusted release keys |
| `HUB_COMPOSE_DIR` | `/srv/burnrate-hub` | compose project folder (holds `.env`, which the rollout rewrites) |
| `HUB_COMPOSE_FILE` | `$HUB_COMPOSE_DIR/compose.yaml` | |
| `HUB_SERVICE` | `hub` | compose service name |
| `HUB_DOCKER_USER` | empty | run docker as this account (rootless Docker) |
| `HUB_DOCKER_HOST` | empty | `DOCKER_HOST` for that account |
| `HUB_DOCKER_TIMEOUT` | `300` | seconds any one docker command may take |
| `HUB_HEALTH_URL` | empty | local health URL that must answer `{"status": "ok"}` |
| `HUB_HEALTH_TIMEOUT` | `90` | seconds to wait for a switched image to turn healthy |
| `HUB_DB` | empty | database to back up before each switch |
| `HUB_BACKUP_DIR` | empty | where those backups go (required with `HUB_DB`) |
| `HUB_BACKUP_KEEP` | `5` | pre-rollout copies kept; older ones are removed |
| `HUB_PULL_ATTEMPTS` | `3` | pull retries, with a growing pause of `HUB_RETRY_DELAY` seconds; an image already on the host is not pulled |
| `HUB_LOCK` | `/run/lock/burnrate-hub-rollout.lock` | one rollout at a time |
| `HUB_STATE_DIR` | `/var/lib/burnrate-hub-rollout` | the last switch's record and the detached unit's result |
| `HUB_DETACH` | `auto` | `auto` runs `rollout` and `restore` as a systemd unit when systemd is there; `never` runs them in the foreground |
| `HUB_RUNTIME_MAX` | `900` | seconds the unit may run before systemd stops it |

`tests_spend/test_hub_rollout.py` drives the script with stand-ins for Docker and systemd. That
covers every refusal, the retries, the rollback with and without a database migration, the detached
run and its retry. `tests_spend/test_hub_rollout_docker.py` runs it on a real Docker engine with
the published images on every pull request that changes it.
