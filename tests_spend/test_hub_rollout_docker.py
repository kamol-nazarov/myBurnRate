"""Rehearse deploy/hub/rollout.sh against real Docker with the real hub images.

test_hub_rollout.py drives the script with stand-ins for docker; this file runs it as root (as the
release does over ssh) on a real Docker engine, with deploy/hub/compose.loopback.yaml, the published
0.6.20 and 0.6.21 hub images, and a version tag signed by a throwaway trusted key. It checks that a
rollout switches the running hub and keeps its database, that a repeat is a no-op, that restore puts
the earlier image back, that an image that never turns healthy is rolled back, and that an untrusted
tag changes nothing. Each step's time is printed.

It runs only where BURNRATE_DOCKER_E2E=1 on Linux with docker and passwordless sudo
(.github/workflows/hub-rollout.yml).
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLLOUT = ROOT / "deploy" / "hub" / "rollout.sh"
COMPOSE = ROOT / "deploy" / "hub" / "compose.loopback.yaml"
REPO = "ghcr.io/kamol-nazarov/myburnrate-hub"
# The command scripts/release_deploy.py runs on the hub (kept in step by test_the_runner_is_the_releases).
REMOTE_RUNNER = 'f=$(mktemp -t burnrate-rollout.XXXXXX) && cat >"$f" && exec bash "$f" "$@"'
OLD = ("0.6.20", "0.6.20-rc.55", "sha256:7c265becca43343df47aa95aa19140e14a2119af79fd21044742b3074d7e14fd")
NEW = ("0.6.21", "0.6.21-rc.57", "sha256:68010cc26393593df329ffd04e89b76e895691530e468a50c739c5a1898d042b")

ENABLED = (
    os.environ.get("BURNRATE_DOCKER_E2E") == "1"
    and sys.platform.startswith("linux")
    and shutil.which("docker") is not None
)
pytestmark = [
    pytest.mark.docker_e2e,
    pytest.mark.skipif(not ENABLED, reason="set BURNRATE_DOCKER_E2E=1 on Linux with docker and sudo"),
]


def _run(*args, cwd=None, check=True, **kwargs):
    return subprocess.run(list(args), cwd=cwd, check=check, capture_output=True, text=True, **kwargs)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Rehearsal:
    def __init__(self, tmp: Path, *, healthcheck=None):
        self.tmp = tmp
        tmp.mkdir()
        self.timings: dict[str, float] = {}
        self._release_origin()
        self.dir = tmp / "hub"
        self.dir.mkdir()
        compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
        if healthcheck:
            compose["services"]["hub"]["healthcheck"]["test"] = healthcheck
        (self.dir / "compose.yaml").write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")
        self.project = f"burnrate-rehearsal-{uuid.uuid4().hex[:8]}"
        self.port = _free_port()
        self._write(".env", f"COMPOSE_PROJECT_NAME={self.project}\nBURNRATE_HUB_PORT={self.port}\n"
                            f"BURNRATE_HUB_IMAGE={REPO}@{OLD[2]}\n")
        self._write("hub.env", "BURNRATE_ALLOWED_HOSTS=hub.rehearsal.test\n"
                               "BURNRATE_ALLOWED_ORIGINS=https://hub.rehearsal.test\n"
                               "BURNRATE_TRUSTED_PROXIES=172.31.231.1\nSPEND_TIMEZONE=UTC\n")
        # The hub creates its own database on first start (it refuses one it cannot identify); the
        # marker the new image has to find goes in once the old one is up.
        data = self.dir / "data"
        data.mkdir()
        data.chmod(0o777)
        self.backups = tmp / "backups"
        self.backups.mkdir()

    def _write(self, name, text):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)

    def _release_origin(self):
        keys = self.tmp / "keys"
        keys.mkdir()
        for key in ("trusted", "stranger"):
            _run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", key, "-f", str(keys / key))
        self.keys = keys
        kind, blob = (keys / "trusted.pub").read_text(encoding="utf-8").split()[:2]
        self.signers = self.tmp / "release-allowed-signers"
        self.signers.write_text(f'owner namespaces="git" {kind} {blob}\n', encoding="utf-8")
        origin = self.tmp / "origin.git"
        work = self.tmp / "work"
        _run("git", "init", "--quiet", "--bare", str(origin))
        _run("git", "init", "--quiet", "-b", "prod", str(work))
        for key, value in (("user.name", "Release"), ("user.email", "release@example.invalid"),
                           ("gpg.format", "ssh")):
            _run("git", "config", key, value, cwd=work)
        pin = work / "deploy" / "hub" / "compose.yaml"
        pin.parent.mkdir(parents=True)
        pin.write_text(f"services:\n  hub:\n    image: {REPO}:{NEW[1]}@{NEW[2]}\n", encoding="utf-8")
        _run("git", "add", "-A", cwd=work)
        _run("git", "commit", "--quiet", "-m", f"release {NEW[0]}", cwd=work)
        self.commit = _run("git", "rev-parse", "HEAD", cwd=work).stdout.strip()
        _run("git", "remote", "add", "origin", str(origin), cwd=work)
        _run("git", "push", "--quiet", "origin", "prod", cwd=work)
        self.work = work
        self.checkout = self.tmp / "checkout"
        _run("git", "clone", "--quiet", str(origin), str(self.checkout))

    def sign_tag(self, key="trusted"):
        _run("git", "config", "user.signingkey", str(self.keys / f"{key}.pub"), cwd=self.work)
        _run("git", "tag", "--sign", "--force", "-m", "release", f"v{NEW[0]}", self.commit, cwd=self.work)
        _run("git", "push", "--quiet", "--force", "origin", f"refs/tags/v{NEW[0]}", cwd=self.work)

    def rollout(self, *args, timeout=300):
        """Run the script as the release does: sent on stdin to sudo, saved to a file and run from it,
        so rollout and restore go through their own systemd unit on the runner."""
        env = {
            "BURNRATE_ROLLOUT_CONFIG": str(self.tmp / "no-host-config"),
            "HUB_IMAGE_REPO": REPO,
            "HUB_CHECKOUT": str(self.checkout),
            "HUB_ALLOWED_SIGNERS": str(self.signers),
            "HUB_COMPOSE_DIR": str(self.dir),
            "HUB_COMPOSE_FILE": str(self.dir / "compose.yaml"),
            "HUB_HEALTH_URL": f"http://127.0.0.1:{self.port}/healthz",
            "HUB_HEALTH_TIMEOUT": "25",
            "HUB_DB": str(self.dir / "data" / "spend.db"),
            "HUB_BACKUP_DIR": str(self.backups),
            "HUB_LOCK": str(self.tmp / "rollout.lock"),
            "HUB_STATE_DIR": str(self.tmp / "rollout-state"),
            "HUB_RETRY_DELAY": "1",
            # Root reads the runner's registry login and trusts the runner-owned test checkout.
            "DOCKER_CONFIG": str(Path.home() / ".docker"),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": "*",
        }
        started = time.monotonic()
        done = subprocess.run(
            ["sudo", "-n", "env", *(f"{k}={v}" for k, v in env.items()), "bash", "-c", REMOTE_RUNNER, "rollout.sh",
             *args],
            input=ROLLOUT.read_text(encoding="utf-8"), capture_output=True, text=True, timeout=timeout,
            check=False,
        )
        elapsed = time.monotonic() - started
        lines = done.stdout.strip().splitlines()
        result = json.loads(lines[-1]) if lines else {}
        result["exit"] = done.returncode
        result["wall"] = round(elapsed, 1)
        result["log"] = done.stderr
        print(f"rollout {' '.join(a[:16] for a in args)} -> exit {done.returncode} in {elapsed:.1f} s: "
              f"{result.get('status')} {result.get('detail')}")
        return result

    def compose(self, *args):
        return _run("docker", "compose", "--project-directory", str(self.dir),
                    "-f", str(self.dir / "compose.yaml"), *args)

    def container(self) -> str:
        return self.compose("ps", "-q", "hub").stdout.strip()

    def start_old(self):
        started = time.monotonic()
        self.compose("up", "-d", "hub")
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            state = self.rollout("status", timeout=60)
            if state.get("running") == OLD[2] and state.get("health") == "ok":
                self.timings["first start"] = round(time.monotonic() - started, 1)
                _run("docker", "exec", self.container(), "python", "-c",
                     "import sqlite3; c = sqlite3.connect('/data/spend.db'); c.execute(\"insert or replace into "
                     "app_meta(key, value) values ('rehearsal_marker', 'kept')\"); c.commit()")
                return
            time.sleep(2)
        raise AssertionError(f"the {OLD[0]} hub did not become healthy:\n{self.compose('logs', 'hub').stdout[-3000:]}")

    def version_inside(self) -> str:
        return _run("docker", "exec", self.container(), "python", "-c",
                    "import spend_app; print(spend_app.__version__)").stdout.strip()

    def marker_inside(self) -> str:
        return _run("docker", "exec", self.container(), "python", "-c",
                    "import sqlite3; print(sqlite3.connect('/data/spend.db')"
                    ".execute(\"select value from app_meta where key = 'rehearsal_marker'\").fetchone()[0])").stdout.strip()

    def close(self):
        self.compose("down", "--volumes", "--remove-orphans", "--timeout", "5")
        # Hand the hub's and the rollout's files back to the runner so pytest can clean up after itself.
        _run("sudo", "-n", "chown", "-R", f"{os.getuid()}:{os.getgid()}", str(self.tmp), check=False)

    def ran_as_a_unit(self) -> bool:
        """The rollout ran detached: its systemd unit left a result in the state folder."""
        return _run("sudo", "-n", "test", "-s", str(self.tmp / "rollout-state" / "result"), check=False).returncode == 0


@pytest.fixture
def rehearsal(tmp_path):
    for image in (OLD, NEW):
        _run("docker", "pull", "-q", f"{REPO}@{image[2]}")
    made = []

    def make(**kwargs):
        made.append(Rehearsal(tmp_path / f"r{len(made)}", **kwargs))
        return made[-1]

    yield make
    for item in made:
        item.close()


def _fresh(make, **kwargs):
    rehearsal = make(**kwargs)
    rehearsal.start_old()
    return rehearsal


def test_a_rollout_switches_the_running_hub_keeps_its_data_and_can_be_undone(rehearsal):
    hub = _fresh(rehearsal)
    hub.sign_tag()
    assert hub.version_inside() == OLD[0]

    done = hub.rollout("rollout", f"v{NEW[0]}", hub.commit, NEW[2], "0123abcd")

    assert done["exit"] == 0, done["log"]
    assert (done["status"], done["running"], done["previous"], done["health"]) == ("ok", NEW[2], OLD[2], "ok")
    assert hub.ran_as_a_unit()
    assert hub.version_inside() == NEW[0]
    assert hub.marker_inside() == "kept"
    assert list(hub.backups.glob(f"pre-rollout-v{NEW[0]}-*.db"))
    assert done["wall"] < 60, f"switching took {done['wall']} s"

    # The same request again (a retry after a dropped connection) gets the stored answer.
    retried = hub.rollout("rollout", f"v{NEW[0]}", hub.commit, NEW[2], "0123abcd")
    assert (retried["exit"], retried["status"], retried["seconds"]) == (0, "ok", done["seconds"])

    # A new request on a hub already there: nothing to do, and it still names what it replaced.
    again = hub.rollout("rollout", f"v{NEW[0]}", hub.commit, NEW[2], "4567cdef")
    assert (again["exit"], again["status"], again["running"], again["previous"]) == (0, "already", NEW[2], OLD[2])

    # What the release does when the desktop half fails after the hub moved.
    restored = hub.rollout("restore", OLD[2])
    assert (restored["exit"], restored["status"], restored["running"], restored["health"]) == (
        0, "restored", OLD[2], "ok"), restored["log"]
    assert hub.version_inside() == OLD[0]
    assert hub.marker_inside() == "kept"
    print(f"first start {hub.timings['first start']} s, rollout {done['wall']} s, "
          f"repeat {again['wall']} s, restore {restored['wall']} s")


def test_an_image_that_never_turns_healthy_is_rolled_back(rehearsal):
    # The new image answers /healthz, but its container health check fails for this version only.
    hub = _fresh(rehearsal, healthcheck=[
        "CMD", "python", "-c", f"import spend_app, sys; sys.exit(spend_app.__version__ == '{NEW[0]}')"])
    hub.sign_tag()

    done = hub.rollout("rollout", f"v{NEW[0]}", hub.commit, NEW[2])

    assert done["exit"] == 3, done["log"]
    assert (done["status"], done["running"], done["health"]) == ("rolled_back", OLD[2], "ok")
    assert hub.version_inside() == OLD[0]
    assert hub.marker_inside() == "kept"
    print(f"rolled back in {done['wall']} s (health timeout 25 s)")


def test_a_tag_signed_by_an_untrusted_key_changes_nothing(rehearsal):
    hub = _fresh(rehearsal)
    hub.sign_tag("stranger")
    before = hub.container()

    done = hub.rollout("rollout", f"v{NEW[0]}", hub.commit, NEW[2])

    assert done["exit"] == 2, done["log"]
    assert done["status"] == "refused"
    assert "not signed by a key" in done["log"]
    assert hub.container() == before
    assert done["running"] == OLD[2]
    assert not list(hub.backups.iterdir())
