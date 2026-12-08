"""deploy/hub/rollout.sh: the hub switches only to a trusted release, and puts itself back on failure.

The script runs exactly as in production: under bash, read from standard input. Git and ssh-keygen
are real, so the signed-tag check is the real one (throwaway keys, a throwaway origin). Docker is a
stand-in that keeps its state in a JSON file and reads its standard input to the end, which would
eat the rest of the script if any command in it forgot its </dev/null.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "hub" / "rollout.sh"
REPO = "ghcr.io/kamol-nazarov/myburnrate-hub"
VERSION = "0.9.1"
TAG = f"v{VERSION}"
NEW = "sha256:" + "1" * 64
OLD = "sha256:" + "0" * 64


def _bash() -> str | None:
    if os.name == "nt":
        # Git for Windows' plain MSYS bash (usr/bin). Its bin/bash.exe is a launcher that puts Git's
        # own tools ahead of PATH, so the stand-ins below would lose to the real curl and flock.
        git = shutil.which("git")
        if git:
            for root in (Path(git).parents[1], Path(git).parents[2]):
                candidate = root / "usr" / "bin" / "bash.exe"
                if candidate.is_file():
                    return str(candidate)
        return None
    return shutil.which("bash")


BASH = _bash()
pytestmark = pytest.mark.skipif(
    BASH is None or shutil.which("ssh-keygen") is None and os.name != "nt", reason="needs bash, git and ssh-keygen"
)

STAND_IN = r'''
import json, os, sys
from pathlib import Path

state_path = Path(os.environ["FAKE_DOCKER_STATE"])
state = json.loads(state_path.read_text())
name, args = sys.argv[1], sys.argv[2:]
state.setdefault("calls", []).append(" ".join([name] + args))
sys.stdin.read()  # like a real tool that reads its input: the script must not hand it the rest of itself
repo = state["repo"]

def save():
    state_path.write_text(json.dumps(state))

def health_of(digest):
    return state.get("health", {}).get(digest, "healthy")

if name == "flock":
    save()
    sys.exit(1 if state.get("locked") else 0)
if name == "curl":
    save()
    running = state.get("running")
    if running and state.get("url_health", {}).get(running, "ok") == "ok":
        print('{"status":"ok"}')
        sys.exit(0)
    sys.exit(22)
# docker
if args[:1] == ["pull"]:
    digest = args[-1].split("@", 1)[1]
    fails = state.setdefault("pull_fail", {})
    if fails.get(digest, 0) > 0:
        fails[digest] -= 1
        save()
        print("pull failed: network", file=sys.stderr)
        sys.exit(1)
    if digest not in state["images"]:
        state["images"].append(digest)
    save()
    print(digest)
    sys.exit(0)
if args[:1] == ["compose"]:
    directory = Path(args[args.index("--project-directory") + 1])
    rest = args[args.index("-f") + 2:]
    if rest[:2] == ["ps", "-q"]:
        save()
        if state.get("running"):
            print("cid-hub")
        sys.exit(0)
    if rest[:2] == ["up", "-d"]:
        image = ""
        for line in (directory / ".env").read_text().splitlines():
            if line.startswith("BURNRATE_HUB_IMAGE="):
                image = line.split("=", 1)[1]
        digest = image.split("@", 1)[1] if "@" in image else ""
        if digest not in state["images"]:
            save()
            print("image not present", file=sys.stderr)
            sys.exit(1)
        state["running"] = digest
        save()
        sys.exit(0)
if args[:1] == ["inspect"]:
    fmt = args[args.index("--format") + 1]
    running = state.get("running")
    save()
    if not running:
        sys.exit(1)
    if fmt == "{{.Image}}":
        print("img-" + running[7:19])
    else:
        health = health_of(running)
        print("running " + health)
    sys.exit(0)
if args[:2] == ["image", "inspect"]:
    running = state.get("running")
    save()
    print(f"{repo}@{running}")
    sys.exit(0)
save()
print("stand-in: unexpected " + " ".join(args), file=sys.stderr)
sys.exit(3)
'''


class Hub:
    """A hub host in a temporary folder: a release origin, the trusted checkout, a compose project."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        python = Path(sys.executable).as_posix()
        (self.bin / "standin.py").write_text(STAND_IN, encoding="utf-8")
        for name in ("docker", "flock", "curl"):
            script = self.bin / name
            script.write_text(f'#!/bin/sh\nexec "{python}" "{(self.bin / "standin.py").as_posix()}" {name} "$@"\n',
                              encoding="utf-8", newline="\n")
            script.chmod(0o755)
        python3 = self.bin / "python3"
        python3.write_text(f'#!/bin/sh\nexec "{python}" "$@"\n', encoding="utf-8", newline="\n")
        python3.chmod(0o755)
        self.state = tmp / "docker.json"
        self.state.write_text(json.dumps({"repo": REPO, "images": [OLD], "running": OLD}), encoding="utf-8")
        self.compose = tmp / "compose"
        self.compose.mkdir()
        (self.compose / "compose.yaml").write_text("services:\n  hub:\n    image: ${BURNRATE_HUB_IMAGE}\n", encoding="utf-8")
        (self.compose / ".env").write_text(f"BURNRATE_ACCESS_TOKEN=keep-this-line\nBURNRATE_HUB_IMAGE={REPO}@{OLD}\n",
                                           encoding="utf-8", newline="\n")
        self.keys = tmp / "keys"
        self.keys.mkdir()
        for key in ("trusted", "stranger"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", key, "-f", str(self.keys / key)],
                           check=True, capture_output=True)
        public = (self.keys / "trusted.pub").read_text(encoding="utf-8").split()
        self.signers = tmp / "allowed-signers"
        self.signers.write_text(f'releaser namespaces="git" {public[0]} {public[1]}\n', encoding="utf-8")
        self.origin = tmp / "origin.git"
        self.git("init", "--quiet", "--bare", str(self.origin), cwd=tmp)
        self.work = tmp / "work"
        self.git("init", "--quiet", "-b", "prod", str(self.work), cwd=tmp)
        for key, value in (("user.name", "Release"), ("user.email", "release@example.invalid"), ("gpg.format", "ssh"),
                           ("core.autocrlf", "false")):
            self.git("config", key, value)
        self.commit = self.release_commit(NEW)
        self.git("remote", "add", "origin", self.origin.as_posix())
        self.git("push", "--quiet", "origin", "prod")
        self.checkout = tmp / "checkout"
        self.git("clone", "--quiet", self.origin.as_posix(), str(self.checkout), cwd=tmp)

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.work, check=True, capture_output=True, text=True).stdout

    def release_commit(self, digest: str) -> str:
        compose = self.work / "deploy" / "hub" / "compose.yaml"
        compose.parent.mkdir(parents=True, exist_ok=True)
        pin = f"ghcr.io/kamol-nazarov/myburnrate-hub:{VERSION}-rc.7@{digest}"
        compose.write_text(f"publish-check:\n  image: ${{X:-{pin}}}\nhub:\n  image: ${{X:-{pin}}}\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", f"release {VERSION}")
        return self.git("rev-parse", "HEAD").strip()

    def tag(self, *, key: str | None = "trusted", commit: str | None = None):
        args = ["tag", "--force"]
        if key:
            self.git("config", "user.signingkey", (self.keys / f"{key}.pub").as_posix())
            args += ["--sign"]
        else:
            args += ["--annotate"]
        self.git(*args, "-m", f"Release {TAG}", TAG, commit or self.commit)
        self.git("push", "--quiet", "--force", "origin", f"refs/tags/{TAG}")

    def docker(self) -> dict:
        return json.loads(self.state.read_text(encoding="utf-8"))

    def set_docker(self, **changes):
        state = self.docker()
        state.update(changes)
        self.state.write_text(json.dumps(state), encoding="utf-8")

    def env_image(self) -> str:
        for line in (self.compose / ".env").read_text(encoding="utf-8").splitlines():
            if line.startswith("BURNRATE_HUB_IMAGE="):
                return line.split("=", 1)[1]
        return ""

    def run(self, *args: str, **settings) -> tuple[int, dict, str]:
        env = dict(os.environ)
        env["PATH"] = str(self.bin) + os.pathsep + env["PATH"]
        env.update({
            "FAKE_DOCKER_STATE": self.state.as_posix(),
            "BURNRATE_ROLLOUT_CONFIG": (self.tmp / "no-such-config").as_posix(),
            "HUB_CHECKOUT": self.checkout.as_posix(),
            "HUB_ALLOWED_SIGNERS": self.signers.as_posix(),
            "HUB_COMPOSE_DIR": self.compose.as_posix(),
            "HUB_LOCK": (self.tmp / "rollout.lock").as_posix(),
            "HUB_HEALTH_TIMEOUT": "2",
            "HUB_RETRY_DELAY": "0",
            "MSYS_NO_PATHCONV": "1",
        })
        env.update({key: str(value) for key, value in settings.items()})
        done = subprocess.run(
            [BASH, "-s", "--", *args], input=SCRIPT.read_text(encoding="utf-8"), capture_output=True, text=True,
            env=env, timeout=120, check=False,
        )
        lines = [line for line in done.stdout.splitlines() if line.strip()]
        result = json.loads(lines[-1]) if lines and lines[-1].startswith("{") else {}
        return done.returncode, result, done.stderr


@pytest.fixture
def hub(tmp_path):
    return Hub(tmp_path)


def rollout(hub: Hub, **settings):
    return hub.run("rollout", TAG, hub.commit, NEW, **settings)


# A trusted release goes out ----------------------------------------------------------------------


def test_a_signed_release_is_rolled_out_and_reported(hub):
    hub.tag()

    code, result, err = rollout(hub)

    assert code == 0, err
    assert result["status"] == "ok"
    assert (result["running"], result["previous"], result["health"]) == (NEW, OLD, "ok")
    assert hub.env_image() == f"{REPO}@{NEW}"
    # The access token and every other setting in .env survive the switch.
    assert "BURNRATE_ACCESS_TOKEN=keep-this-line" in (hub.compose / ".env").read_text(encoding="utf-8")


def test_a_release_already_running_and_healthy_is_left_alone(hub):
    hub.tag()
    hub.set_docker(images=[OLD, NEW], running=NEW)

    code, result, _ = rollout(hub)

    assert (code, result["status"]) == (0, "already")
    assert not any(call.startswith("docker pull") for call in hub.docker()["calls"])


def test_the_database_is_backed_up_before_the_switch(hub, tmp_path):
    hub.tag()
    database = tmp_path / "hub.db"
    with sqlite3.connect(database) as connection:
        connection.execute("create table t(x)")
        connection.execute("insert into t values (42)")
    backups = tmp_path / "backups"
    backups.mkdir()

    code, _result, err = rollout(hub, HUB_DB=database.as_posix(), HUB_BACKUP_DIR=backups.as_posix())

    assert code == 0, err
    copies = list(backups.glob(f"pre-rollout-{TAG}-*.db"))
    assert len(copies) == 1
    with sqlite3.connect(copies[0]) as connection:
        assert connection.execute("select x from t").fetchone() == (42,)


def test_the_health_url_is_part_of_healthy(hub):
    hub.tag()
    hub.set_docker(health={NEW: "none", OLD: "none"}, url_health={NEW: "down"})

    # Port 9 (discard): if the stand-in curl were ever bypassed, the real one fails instead of
    # reaching anything that happens to run on this computer.
    code, result, _ = rollout(hub, HUB_HEALTH_URL="http://127.0.0.1:9/healthz")

    # No container health check and the URL fails: not healthy, so the previous image is put back.
    assert (code, result["status"]) == (3, "rolled_back")
    assert hub.env_image() == f"{REPO}@{OLD}"


# Anything not trusted changes nothing --------------------------------------------------------------


@pytest.mark.parametrize("key", [None, "stranger"], ids=["unsigned", "untrusted-key"])
def test_a_tag_without_a_trusted_signature_changes_nothing(hub, key):
    hub.tag(key=key)

    code, result, err = rollout(hub)

    assert (code, result["status"]) == (2, "refused")
    assert "not signed" in err
    assert hub.env_image() == f"{REPO}@{OLD}"
    assert not any(call.startswith("docker pull") for call in hub.docker()["calls"])


def test_a_tag_on_another_commit_changes_nothing(hub):
    hub.tag()

    code, result, err = hub.run("rollout", TAG, "c" * 40, NEW)

    assert (code, result["status"]) == (2, "refused")
    assert "does not point at" in err
    assert hub.env_image() == f"{REPO}@{OLD}"


def test_a_digest_the_tag_does_not_pin_changes_nothing(hub):
    hub.tag()
    other = "sha256:" + "2" * 64

    code, result, err = hub.run("rollout", TAG, hub.commit, other)

    assert (code, result["status"]) == (2, "refused")
    assert "does not pin exactly" in err


def test_a_second_rollout_at_the_same_time_is_refused(hub):
    hub.tag()
    hub.set_docker(locked=True)

    code, result, err = rollout(hub)

    assert (code, result["status"]) == (2, "refused")
    assert "another rollout" in err


# Retries and rollback -----------------------------------------------------------------------------


def test_a_pull_that_fails_twice_is_retried(hub):
    hub.tag()
    hub.set_docker(pull_fail={NEW: 2})

    code, result, err = rollout(hub)

    assert (code, result["status"]) == (0, "ok"), err
    assert sum(call.startswith("docker pull") for call in hub.docker()["calls"]) == 3


def test_a_pull_that_keeps_failing_changes_nothing(hub):
    hub.tag()
    hub.set_docker(pull_fail={NEW: 9})

    code, result, _ = rollout(hub)

    assert (code, result["status"]) == (2, "refused")
    assert hub.env_image() == f"{REPO}@{OLD}"
    assert hub.docker()["running"] == OLD


def test_an_unhealthy_release_is_rolled_back_to_the_previous_image(hub):
    hub.tag()
    hub.set_docker(health={NEW: "unhealthy"})

    code, result, _ = rollout(hub)

    assert (code, result["status"]) == (3, "rolled_back")
    assert (result["running"], result["health"]) == (OLD, "ok")
    assert hub.env_image() == f"{REPO}@{OLD}"


def test_when_the_previous_image_fails_too_a_person_is_needed(hub):
    hub.tag()
    hub.set_docker(health={NEW: "unhealthy", OLD: "unhealthy"})
    # The previous image was healthy before, so the first check passes; make it fail after the switch.
    code, result, _ = rollout(hub)

    assert (code, result["status"]) == (4, "rollback_failed")


def test_an_unhealthy_first_install_has_nothing_to_roll_back_to(hub):
    hub.tag()
    hub.set_docker(running=None, health={NEW: "unhealthy"})

    code, result, _ = rollout(hub)

    assert (code, result["status"]) == (4, "failed")


# The other modes ----------------------------------------------------------------------------------


def test_prepare_pulls_ahead_without_touching_what_runs(hub):
    code, result, _ = hub.run("prepare", NEW)

    assert (code, result["status"]) == (0, "pulled")
    assert NEW in hub.docker()["images"]
    assert (hub.docker()["running"], hub.env_image()) == (OLD, f"{REPO}@{OLD}")


def test_restore_puts_an_earlier_image_back(hub):
    hub.set_docker(images=[OLD, NEW], running=NEW)
    (hub.compose / ".env").write_text(f"BURNRATE_HUB_IMAGE={REPO}@{NEW}\n", encoding="utf-8", newline="\n")

    code, result, _ = hub.run("restore", OLD)

    assert (code, result["status"], result["running"]) == (0, "restored", OLD)


def test_status_reports_the_running_digest_and_health(hub):
    code, result, _ = hub.run("status")

    assert (code, result["digest"], result["health"]) == (0, OLD, "ok")


@pytest.mark.parametrize("args", [["rollout", "latest", "c" * 40, NEW], ["rollout", TAG, "nope", NEW],
                                  ["prepare", "sha256:abc"], ["wipe"]])
def test_malformed_arguments_are_refused(hub, args):
    code, _, _ = hub.run(*args)

    assert code == 2
    assert hub.env_image() == f"{REPO}@{OLD}"
