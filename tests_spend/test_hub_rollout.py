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
if name == "systemctl":
    save()
    print(state.get("unit_state", "inactive"))
    sys.exit(0)
if name == "systemd-run":
    # Runs the unit's command to the end before returning, with the variables the unit was given.
    import subprocess
    env = dict(os.environ)
    command = []
    for arg in args:
        if command or not arg.startswith("--"):
            command.append(arg)
        elif arg.startswith("--setenv="):
            key, _, value = arg[len("--setenv="):].partition("=")
            if key != "PATH":
                env[key] = value
    state.setdefault("units", []).append(command[1:])
    save()
    done = subprocess.run([os.environ["FAKE_BASH"], *command[1:]], env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True)
    sys.stderr.write(done.stderr)
    sys.exit(0)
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
        migrate = state.get("migrate") or {}
        if migrate.get("digest") == digest:
            # This image migrates the database on its first start, as a release with a new schema does.
            import sqlite3
            db = sqlite3.connect(migrate["db"])
            db.execute("update app_meta set value=? where key='schema_version'", (migrate.get("version", "14"),))
            db.execute("create table if not exists added_by_the_release (x)")
            db.commit()
            db.close()
        save()
        sys.exit(0)
    if rest[:1] == ["stop"]:
        state["running"] = None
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
    save()
    if "--format" in args:  # the running container's image: its repository digest
        print(f"{repo}@{state.get('running')}")
        sys.exit(0)
    wanted = args[2].split("@", 1)[1]  # is this image on the host?
    sys.exit(0 if wanted in state["images"] else 1)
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
        for name in ("docker", "flock", "curl", "systemctl", "systemd-run"):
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

    def release_commit(self, digest: str, version: str = VERSION) -> str:
        compose = self.work / "deploy" / "hub" / "compose.yaml"
        compose.parent.mkdir(parents=True, exist_ok=True)
        pin = f"ghcr.io/kamol-nazarov/myburnrate-hub:{version}-rc.7@{digest}"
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

    def run(self, *args: str, from_file: bool = False, **settings) -> tuple[int, dict, str]:
        """Run the script from standard input (everything in the foreground), or from a file as the
        release does, where rollout and restore run as their own (stand-in) systemd unit."""
        env = dict(os.environ)
        env["PATH"] = str(self.bin) + os.pathsep + env["PATH"]
        env.update({
            "FAKE_DOCKER_STATE": self.state.as_posix(),
            "FAKE_BASH": BASH,
            "BURNRATE_ROLLOUT_CONFIG": (self.tmp / "no-such-config").as_posix(),
            "HUB_CHECKOUT": self.checkout.as_posix(),
            "HUB_ALLOWED_SIGNERS": self.signers.as_posix(),
            "HUB_COMPOSE_DIR": self.compose.as_posix(),
            "HUB_LOCK": (self.tmp / "rollout.lock").as_posix(),
            "HUB_STATE_DIR": (self.tmp / "state").as_posix(),
            "HUB_HEALTH_TIMEOUT": "2",
            "HUB_RETRY_DELAY": "0",
            "MSYS_NO_PATHCONV": "1",
        })
        env.update({key: str(value) for key, value in settings.items()})
        if from_file:
            copy = self.tmp / "rollout-copy.sh"
            copy.write_bytes(SCRIPT.read_bytes())
            command, stdin = [BASH, copy.as_posix(), *args], b""
            env.setdefault("HUB_DETACH", "always")  # no systemd here: the stand-in systemd-run stands in
        else:
            # Bytes, exactly as the release sends them: text mode would turn every newline into CRLF here.
            command, stdin = [BASH, "-s", "--", *args], SCRIPT.read_bytes()
        done = subprocess.run(command, input=stdin, capture_output=True, env=env, timeout=120, check=False)
        stdout = done.stdout.decode("utf-8", "replace")
        lines = [line for line in stdout.splitlines() if line.strip()]
        result = json.loads(lines[-1]) if lines and lines[-1].startswith("{") else {}
        return done.returncode, result, done.stderr.decode("utf-8", "replace")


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


def test_only_the_newest_pre_rollout_copies_are_kept(hub, tmp_path):
    hub.tag()
    database = _app_database(tmp_path)
    backups = tmp_path / "backups"
    for day in range(1, 8):
        old = backups / f"pre-rollout-v0.9.0-aaaaaaaaaaaa-2026010{day}T000000Z.db"
        old.write_bytes(b"old")
        os.utime(old, (1_700_000_000 + day, 1_700_000_000 + day))
    (backups / "after-failed-v0.9.0-20260101T000000Z.db").write_bytes(b"kept")

    code, _, err = rollout(hub, HUB_DB=database.as_posix(), HUB_BACKUP_DIR=backups.as_posix(), HUB_BACKUP_KEEP="3")

    assert code == 0, err
    left = sorted(path.name for path in backups.glob("pre-rollout-*.db"))
    assert len(left) == 3 and any(name.startswith(f"pre-rollout-{TAG}-") for name in left)
    assert "pre-rollout-v0.9.0-aaaaaaaaaaaa-20260107T000000Z.db" in left
    assert (backups / "after-failed-v0.9.0-20260101T000000Z.db").exists()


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


def test_the_dots_in_the_version_are_literal(hub):
    # A pin for "0x9y1" must not pass for v0.9.1 (bash 5.2 drops a backslash escape in ${v//./\\.}).
    hub.commit = hub.release_commit(NEW, version="0x9y1")
    hub.git("push", "--quiet", "origin", "prod")
    hub.tag()

    code, result, err = rollout(hub)

    assert (code, result["status"]) == (2, "refused")
    assert "does not pin exactly" in err


def test_an_image_already_on_the_host_is_not_pulled_again(hub):
    hub.tag()
    hub.set_docker(images=[OLD, NEW])

    code, result, err = rollout(hub)

    assert (code, result["status"]) == (0, "ok"), err
    assert not any(call.startswith("docker pull") for call in hub.docker()["calls"])


def test_a_resumed_rollout_still_reports_the_image_it_replaced(hub):
    hub.tag()
    assert rollout(hub)[0] == 0

    code, result, _ = rollout(hub)

    # The release can still be undone after an interrupted deploy is run again.
    assert (code, result["status"], result["previous"]) == (0, "already", OLD)


def _app_database(tmp_path: Path) -> Path:
    database = tmp_path / "hub.db"
    connection = sqlite3.connect(database)
    connection.execute("create table app_meta (key text primary key, value text)")
    connection.execute("insert into app_meta values ('schema_version', '13')")
    connection.execute("create table usage (x)")
    connection.execute("insert into usage values ('kept')")
    connection.commit()
    connection.close()
    (tmp_path / "backups").mkdir()
    return database


def _schema_version(database: Path) -> str:
    connection = sqlite3.connect(database)
    try:
        return connection.execute("select value from app_meta where key='schema_version'").fetchone()[0]
    finally:
        connection.close()


def test_a_failed_release_that_migrated_the_database_gets_the_backup_back(hub, tmp_path):
    database = _app_database(tmp_path)
    hub.tag()
    hub.set_docker(health={NEW: "unhealthy"}, migrate={"digest": NEW, "db": database.as_posix()})

    code, result, err = rollout(hub, HUB_DB=database.as_posix(), HUB_BACKUP_DIR=(tmp_path / "backups").as_posix())

    # The previous image cannot open a schema-14 database, so the pre-rollout backup goes back first.
    assert (code, result["status"], result["running"]) == (3, "rolled_back", OLD), err
    assert "database put back" in result["detail"]
    assert _schema_version(database) == "13"
    kept = list((tmp_path / "backups").glob(f"after-failed-{TAG}-*.db"))
    assert len(kept) == 1 and _schema_version(kept[0]) == "14"


def test_a_failed_release_that_left_the_database_alone_keeps_it(hub, tmp_path):
    database = _app_database(tmp_path)
    hub.tag()
    hub.set_docker(health={NEW: "unhealthy"})

    code, result, _ = rollout(hub, HUB_DB=database.as_posix(), HUB_BACKUP_DIR=(tmp_path / "backups").as_posix())

    assert (code, result["status"]) == (3, "rolled_back")
    assert "database put back" not in result["detail"]
    assert not list((tmp_path / "backups").glob("after-failed-*"))


def test_restore_is_refused_once_the_release_migrated_the_database(hub, tmp_path):
    database = _app_database(tmp_path)
    hub.tag()
    hub.set_docker(migrate={"digest": NEW, "db": database.as_posix()})
    settings = {"HUB_DB": database.as_posix(), "HUB_BACKUP_DIR": (tmp_path / "backups").as_posix()}
    first = rollout(hub, **settings)
    assert first[0] == 0, first[2]

    code, result, err = hub.run("restore", OLD, **settings)

    # The healthy new image stays: the old one would refuse the migrated database.
    assert (code, result["status"], result["running"]) == (2, "refused", NEW), err + str(first)
    assert "migrated the database" in err


def test_an_additive_change_within_the_same_schema_version_can_still_be_restored(hub, tmp_path):
    # As 0.6.21 did to 0.6.20's database: a changed table, schema version still 13. The app's own rule
    # (refuse only a newer version) lets the earlier image open it.
    database = _app_database(tmp_path)
    hub.tag()
    hub.set_docker(migrate={"digest": NEW, "db": database.as_posix(), "version": "13"})
    settings = {"HUB_DB": database.as_posix(), "HUB_BACKUP_DIR": (tmp_path / "backups").as_posix()}
    assert rollout(hub, **settings)[0] == 0

    code, result, err = hub.run("restore", OLD, **settings)

    assert (code, result["status"], result["running"]) == (0, "restored", OLD), err


# Detached: the switch runs as its own unit and survives a dropped connection ---------------------


def test_a_rollout_from_a_file_runs_as_its_own_unit_and_prints_its_result(hub):
    hub.tag()

    code, result, err = hub.run("rollout", TAG, hub.commit, NEW, "a1b2c3d4", from_file=True)

    assert (code, result["status"], result["running"]) == (0, "ok", NEW), err
    assert len(hub.docker()["units"]) == 1
    # The unit's own progress reaches the command that waited on it.
    assert "running as burnrate-hub-rollout" in err and f"switching {OLD} -> {NEW}" in err
    assert (hub.tmp / "state" / "request").read_text(encoding="utf-8").split() == [
        "rollout", TAG, hub.commit, NEW, "a1b2c3d4"]


def test_the_same_request_after_a_dropped_connection_gets_the_stored_result(hub):
    hub.tag()
    hub.set_docker(health={NEW: "unhealthy"})
    first = hub.run("rollout", TAG, hub.commit, NEW, "a1b2c3d4", from_file=True)
    switches = sum(call.startswith("docker compose") and " up -d " in f" {call} " for call in hub.docker()["calls"])

    again = hub.run("rollout", TAG, hub.commit, NEW, "a1b2c3d4", from_file=True)

    assert first[:2] == again[:2]
    assert (again[0], again[1]["status"]) == (3, "rolled_back")
    assert "did not become healthy" in again[2]  # the stored run's reasons come back too
    # No second attempt: the retry only collected the first one's answer.
    assert len(hub.docker()["units"]) == 1
    assert sum(call.startswith("docker compose") and " up -d " in f" {call} " for call in hub.docker()["calls"]) == switches


def test_a_new_request_starts_a_new_rollout(hub):
    hub.tag()
    hub.run("rollout", TAG, hub.commit, NEW, "a1b2c3d4", from_file=True)

    code, result, _ = hub.run("rollout", TAG, hub.commit, NEW, "e5f6a7b8", from_file=True)

    assert (code, result["status"]) == (0, "already")
    assert len(hub.docker()["units"]) == 2


def test_another_rollout_while_one_is_running_is_refused(hub):
    hub.tag()
    hub.run("rollout", TAG, hub.commit, NEW, "a1b2c3d4", from_file=True)
    hub.set_docker(unit_state="active")

    code, result, err = hub.run("restore", OLD, "e5f6a7b8", from_file=True)

    assert (code, result["status"]) == (2, "refused")
    assert "another rollout is running" in err
    assert len(hub.docker()["units"]) == 1


@pytest.mark.parametrize("args", [["rollout", "latest", "c" * 40, NEW], ["rollout", TAG, "nope", NEW],
                                  ["prepare", "sha256:abc"], ["wipe"]])
def test_malformed_arguments_are_refused(hub, args):
    code, _, _ = hub.run(*args)

    assert code == 2
    assert hub.env_image() == f"{REPO}@{OLD}"
