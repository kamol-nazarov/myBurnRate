"""Version tags must be signed by a trusted key before anything is built or promoted from them.

.github/scripts/verify_release_tag.sh runs first in release.yml and in hub-image.yml's tag path. These
tests run it for real against a throwaway origin with throwaway SSH keys, including the case it exists
for: a tagged commit that adds its own key to the list it is checked against.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "verify_release_tag.sh"
WORKFLOWS = ROOT / ".github" / "workflows"


def _bash() -> str | None:
    if os.name == "nt":
        git = shutil.which("git")
        if git:
            for root in (Path(git).parents[1], Path(git).parents[2]):
                candidate = root / "usr" / "bin" / "bash.exe"
                if candidate.is_file():
                    return str(candidate)
        return None
    return shutil.which("bash")


BASH = _bash()


class Origin:
    """A release origin with a trusted key on prod, and a CI checkout of it."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.keys = tmp / "keys"
        self.keys.mkdir()
        for key in ("trusted", "stranger"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", key, "-f", str(self.keys / key)],
                           check=True, capture_output=True)
        self.origin = tmp / "origin.git"
        self.git("init", "--quiet", "--bare", str(self.origin), cwd=tmp)
        self.work = tmp / "work"
        self.git("init", "--quiet", "-b", "prod", str(self.work), cwd=tmp)
        for key, value in (("user.name", "Release"), ("user.email", "release@example.invalid"),
                           ("gpg.format", "ssh"), ("core.autocrlf", "false")):
            self.git("config", key, value)
        self.write_signers("trusted")
        self.commit("prod before the release")
        self.release = self.commit("release 9.9.9")
        self.git("remote", "add", "origin", self.origin.as_posix())
        self.git("push", "--quiet", "origin", "prod")
        self.ci = tmp / "ci"
        self.git("clone", "--quiet", self.origin.as_posix(), str(self.ci), cwd=tmp)

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.work, check=True, capture_output=True,
                              text=True).stdout.strip()

    def write_signers(self, *keys):
        lines = []
        for key in keys:
            kind, blob = (self.keys / f"{key}.pub").read_text(encoding="utf-8").split()[:2]
            lines.append(f'{key} namespaces="git" {kind} {blob}')
        path = self.work / ".github" / "release-allowed-signers"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# trusted\n" + "\n".join(lines) + "\n", encoding="utf-8")

    def commit(self, message):
        (self.work / "notes.txt").write_text(message, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", message)
        return self.git("rev-parse", "HEAD")

    def tag(self, commit, *, key="trusted", name="v9.9.9"):
        if key:
            self.git("config", "user.signingkey", (self.keys / f"{key}.pub").as_posix())
            self.git("tag", "--sign", "-m", "release", name, commit)
        else:
            self.git("tag", "--annotate", "-m", "release", name, commit)
        self.git("push", "--quiet", "origin", f"refs/tags/{name}")

    def verify(self, tag, expected):
        done = subprocess.run([BASH, SCRIPT.as_posix(), tag, expected], cwd=self.ci, capture_output=True,
                              text=True, timeout=60, env={**os.environ, "MSYS_NO_PATHCONV": "1"}, check=False)
        return done.returncode, done.stdout + done.stderr


@pytest.fixture
def origin(tmp_path):
    if BASH is None:
        pytest.skip("needs bash")
    return Origin(tmp_path)


def test_a_tag_signed_by_a_trusted_key_on_prod_passes(origin):
    origin.tag(origin.release)

    code, output = origin.verify("v9.9.9", origin.release)

    assert code == 0, output
    assert "signed by a trusted key" in output


@pytest.mark.parametrize("key", [None, "stranger"], ids=["unsigned", "untrusted-key"])
def test_a_tag_without_a_trusted_signature_is_refused(origin, key):
    origin.tag(origin.release, key=key)

    code, output = origin.verify("v9.9.9", origin.release)

    assert code != 0
    assert "not signed by a key" in output


def test_a_lightweight_tag_is_refused(origin):
    origin.git("tag", "v9.9.9", origin.release)
    origin.git("push", "--quiet", "origin", "refs/tags/v9.9.9")

    code, output = origin.verify("v9.9.9", origin.release)

    assert code != 0 and "not an annotated tag" in output


def test_a_tag_on_another_commit_than_the_workflow_runs_is_refused(origin):
    origin.tag(origin.release)

    code, output = origin.verify("v9.9.9", "0" * 40)

    assert code != 0 and "points at" in output


def test_a_tagged_commit_that_adds_its_own_key_is_refused(origin):
    # Off prod: a commit that trusts the stranger's key, tagged and signed by the stranger.
    origin.git("checkout", "--quiet", "-b", "side")
    origin.write_signers("trusted", "stranger")
    side = origin.commit("trust me")
    origin.git("push", "--quiet", "origin", "side")
    origin.tag(side, key="stranger")

    code, output = origin.verify("v9.9.9", side)

    assert code != 0
    assert "not on prod" in output


def test_a_release_merged_to_prod_cannot_add_the_key_its_own_tag_is_signed_with(origin):
    # The reviewed release itself trusts the stranger's key and reaches prod; the stranger signs its tag.
    origin.write_signers("trusted", "stranger")
    release = origin.commit("release 9.9.10 (also trusts a new key)")
    origin.git("push", "--quiet", "origin", "prod")
    origin.tag(release, key="stranger", name="v9.9.10")

    code, output = origin.verify("v9.9.10", release)

    assert code != 0
    assert "not signed by a key" in output


def test_a_key_added_by_an_earlier_release_is_trusted_from_the_next_one(origin):
    origin.write_signers("trusted", "stranger")
    origin.commit("trust a second release key")
    release = origin.commit("release 9.9.10")
    origin.git("push", "--quiet", "origin", "prod")
    origin.tag(release, key="stranger", name="v9.9.10")

    code, output = origin.verify("v9.9.10", release)

    assert code == 0, output


def test_a_shallow_workflow_checkout_reads_the_keys_from_the_parent(origin):
    # actions/checkout fetches one commit; the script brings in the parent it reads the keys from.
    origin.tag(origin.release)
    shallow = origin.tmp / "shallow"
    origin.git("clone", "--quiet", "--depth", "1", "--branch", "prod", f"file://{origin.origin.as_posix()}",
               str(shallow), cwd=origin.tmp)
    origin.ci = shallow

    code, output = origin.verify("v9.9.9", origin.release)

    assert code == 0, output


def test_a_trusted_tag_on_a_commit_off_prod_is_refused(origin):
    origin.git("checkout", "--quiet", "-b", "side")
    side = origin.commit("unreviewed")
    origin.git("push", "--quiet", "origin", "side")
    origin.tag(side)

    code, output = origin.verify("v9.9.9", side)

    assert code != 0 and "not on prod" in output


# The workflows run it before anything else -------------------------------------------------------


def _steps(workflow, job):
    data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    return data["jobs"][job]["steps"]


def _index(steps, predicate):
    return next(i for i, step in enumerate(steps) if predicate(step))


def test_the_release_workflow_checks_the_tag_before_building_anything():
    steps = _steps("release.yml", "check")
    verify = _index(steps, lambda s: s.get("name") == "Signed by a trusted release key")

    assert 'verify_release_tag.sh "$TAG" "$GITHUB_SHA"' in steps[verify]["run"]
    # Only checkout and Python come first; every build job needs this one.
    assert all("uses" in step for step in steps[:verify])
    data = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    for job in ("native-windows", "wheel", "publish"):
        needs = data["jobs"][job]["needs"]
        assert "check" in (needs if isinstance(needs, list) else [needs])


def test_the_hub_image_workflow_checks_the_tag_before_promoting_it():
    steps = _steps("hub-image.yml", "image")
    verify = _index(steps, lambda s: s.get("name") == "Signed by a trusted release key")
    retag = _index(steps, lambda s: s.get("id") == "retag")

    assert steps[verify]["if"] == "github.event_name == 'push'"
    assert verify < retag
    assert all("uses" in step for step in steps[:verify])


def test_the_trusted_key_list_holds_public_keys_only():
    lines = [line for line in (ROOT / ".github" / "release-allowed-signers").read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.startswith("#")]
    assert lines
    for line in lines:
        _principal, options, kind, _blob = line.split()[:4]
        assert options == 'namespaces="git"'
        assert kind.startswith(("ssh-ed25519", "sk-ssh-ed25519", "ecdsa-sha2-", "sk-ecdsa-"))
        assert "PRIVATE" not in line
