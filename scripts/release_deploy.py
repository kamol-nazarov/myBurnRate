"""Prepare a BURNRATE release ahead of time, then ship it with one deploy instruction.

    python scripts/release_deploy.py prepare --version 0.6.22    (before the owner decides)
    python scripts/release_deploy.py deploy  --version 0.6.22    (the owner's one instruction)
    python scripts/release_deploy.py status

``scripts/deploy-prod.ps1 -Version 0.6.22 -PrepareCandidate`` and ``-Deploy`` call these.

prepare does everything that can be checked before the owner says go: it builds and pins the hub
image candidate, opens the release pull request, waits until every required check has passed,
verifies the image's build attestation and pulls the image onto the hub host, changing nothing
that runs there.

deploy then has one job per step, timed from the moment it starts:

1. Refuse, before anything changes, unless the pull request is open, up to date and green, the
   pinned image is attested by this repository's hub image workflow, the hub answers, and this
   computer can sign a tag with a key listed in .github/release-allowed-signers on prod.
2. Merge the pull request, then sign the version tag on the merge commit, check the signature
   against the trusted keys and push it.
3. In parallel: the desktop release build (approving its protected environment, which is what
   the owner's instruction means), the promotion of the hub image, and the hub rollout, which
   checks the signed tag on the host, switches to the pinned digest and rolls back by itself
   when the new image is not healthy.
4. Only when all three succeeded, publish the release as Latest, so the desktop update appears.
   If the desktop half failed after the hub moved, put the hub's previous image back.

The result is one JSON object: the public update link, the digest the hub is running, its health,
the elapsed seconds and whether they fit the budget. Running deploy again resumes: a merged pull
request, a pushed tag, a finished run and a hub already on the digest are all taken as done.

Standard library only. Every call to git, gh and ssh goes through ``Platform``, so the tests
replace the outside world with a fake one and drive every failure path with a fake clock.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = "kamol-nazarov/myBurnRate"
IMAGE = "ghcr.io/kamol-nazarov/myburnrate-hub"
DEFAULT_BRANCH = "prod"
RELEASE_ENVIRONMENT = "release"
SIGNERS_PATH = ".github/release-allowed-signers"
ROLLOUT_SCRIPT = ROOT / "deploy" / "hub" / "rollout.sh"
BUDGET_SECONDS = 300
VERSION_PATTERN = re.compile(r"^\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?$")
# A release pull request may not change these: the release machinery reaches prod through its own
# reviewed pull request first, so a release cannot rewrite the checks that gate it.
PROTECTED_PATHS = (".github/", "deploy/hub/rollout.sh", "scripts/release_deploy.py", "scripts/deploy-prod.ps1")
# What may change between the commit the hub image was built from and the release: the pin, the
# changelog's date and documentation. Anything else means the image no longer matches the release.
AFTER_IMAGE_PATHS = ("deploy/hub/compose.yaml", "CHANGELOG.md", "docs/")
# The hub runs the rollout script from a file, which lets the script run itself as a systemd unit.
REMOTE_RUNNER = 'f=$(mktemp -t burnrate-rollout.XXXXXX) && cat >"$f" && exec bash "$f" "$@"'
# Rollout exit codes, see deploy/hub/rollout.sh.
HUB_DONE, HUB_REFUSED, HUB_ROLLED_BACK, HUB_NEEDS_A_PERSON = 0, 2, 3, 4
SSH_TRANSPORT_FAILURE = 255


class DeployError(Exception):
    """The deploy stopped after it had changed something."""


class Refused(DeployError):
    """The deploy stopped before it changed anything."""


class CommandFailed(DeployError):
    def __init__(self, args: list[str], code: int, stdout: str, stderr: str):
        self.args_list, self.code, self.stdout, self.stderr = args, code, stdout, stderr
        tail = (stderr or stdout).strip().splitlines()[-1:] or [""]
        super().__init__(f"{' '.join(args[:3])} exited {code}: {tail[0][:200]}")


class Clock:
    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def lane_started(self) -> None:
        """Called by each parallel lane as it starts. Real time needs nothing; a test clock does."""


def prep_branch(version: str) -> str:
    """The unprotected branch the release pull request comes from (release/* takes no pushes)."""
    return f"release-prep/{version}"


def compose_pin(text: str, version: str) -> tuple[str, str]:
    """(candidate tag, digest) of the one hub image pin for ``version`` in a compose file."""
    found = set(re.findall(rf"myburnrate-hub:({re.escape(version)}-rc\.\d+)@(sha256:[0-9a-f]{{64}})", text))
    if len(found) != 1:
        raise Refused(f"deploy/hub/compose.yaml must pin exactly one {version}-rc.N@sha256 image, found {len(found)}")
    return found.pop()


def parse_rollout(output: str, code: int) -> dict:
    """The JSON object deploy/hub/rollout.sh prints last, with its exit code."""
    for line in reversed(output.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                result = json.loads(line)
            except ValueError:
                break
            result["exit"] = code
            return result
    return {"status": "no_result", "exit": code, "detail": "the hub sent no result"}


@dataclass
class PullRequest:
    number: int
    state: str
    draft: bool
    merge_state: str
    head_sha: str
    merge_commit: str | None
    pending: list[str] = field(default_factory=list)
    failing: list[str] = field(default_factory=list)


@dataclass
class Run:
    id: int
    head_sha: str
    event: str
    status: str
    conclusion: str | None
    attempt: int = 1


RUN_FIELDS = "databaseId,headSha,event,status,conclusion,attempt"


def run_from(row: dict) -> Run:
    return Run(int(row["databaseId"]), row["headSha"], row["event"], row["status"], row.get("conclusion"),
               int(row.get("attempt") or 1))


def pull_request_from(data: dict) -> PullRequest:
    pending, failing = [], []
    for check in data.get("statusCheckRollup") or []:
        name = check.get("name") or check.get("context") or "?"
        if (check.get("status") or "COMPLETED") != "COMPLETED":
            pending.append(name)
        elif (check.get("conclusion") or check.get("state") or "").upper() not in ("SUCCESS", "SKIPPED", "NEUTRAL"):
            failing.append(name)
    return PullRequest(
        number=int(data["number"]),
        state=data["state"],
        draft=bool(data.get("isDraft")),
        merge_state=data.get("mergeStateStatus") or "",
        head_sha=data.get("headRefOid") or "",
        merge_commit=(data.get("mergeCommit") or {}).get("oid"),
        pending=pending,
        failing=failing,
    )


def _under(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == prefix or (prefix.endswith("/") and path.startswith(prefix)) for prefix in prefixes)


def run_command(args: list[str], *, stdin: str | bytes | None = None, timeout: float = 180, cwd: Path = ROOT) -> str:
    # Bytes in both directions: in text mode Windows would turn every newline sent to the hub into
    # CRLF, which bash on Linux refuses.
    data = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
    try:
        done = subprocess.run(args, input=data, capture_output=True, timeout=timeout, cwd=cwd, check=False)
    except subprocess.TimeoutExpired as exc:
        raise CommandFailed(args, -1, "", f"timed out after {timeout}s") from exc
    except OSError as exc:
        raise CommandFailed(args, -1, "", str(exc)) from exc
    stdout = done.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
    if done.returncode != 0:
        raise CommandFailed(args, done.returncode, stdout, done.stderr.decode("utf-8", "replace"))
    return stdout


def retry(fn, *, clock: Clock, attempts: int = 3, delay: float = 2.0, what: str = "call"):
    """Call ``fn`` again after a failed command, waiting a little longer each time."""
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except CommandFailed as exc:
            if attempt == attempts:
                raise DeployError(f"{what} failed {attempts} times: {exc}") from exc
            clock.sleep(delay * attempt)
    raise AssertionError("unreachable")


class Platform:
    """git, gh and ssh as the deploy uses them. The tests replace this whole class."""

    def __init__(self, *, repo: str = REPO, hub_host: str = "tk-server", runner=run_command):
        self.repo = repo
        self.hub_host = hub_host
        self.run = runner

    def gh_json(self, *args: str):
        return json.loads(self.run(["gh", *args]) or "null")

    # Pull request -----------------------------------------------------------------------------
    def release_pr(self, version: str) -> PullRequest | None:
        rows = self.gh_json(
            "pr", "list", "--repo", self.repo, "--base", DEFAULT_BRANCH, "--head", prep_branch(version),
            "--state", "all", "--limit", "5",
            "--json", "number,state,isDraft,mergeStateStatus,headRefOid,mergeCommit,statusCheckRollup",
        ) or []
        open_rows = [row for row in rows if row["state"] == "OPEN"]
        merged = [row for row in rows if row["state"] == "MERGED"]
        chosen = (open_rows or merged or [None])[0]
        return pull_request_from(chosen) if chosen else None

    def merge(self, number: int, head_sha: str) -> None:
        # Only the exact commit whose checks passed: a push after the preflight makes this fail.
        self.run(["gh", "pr", "merge", str(number), "--repo", self.repo, "--merge", "--match-head-commit", head_sha])

    # Git ---------------------------------------------------------------------------------------
    def fetch(self, *refspecs: str) -> None:
        self.run(["git", "fetch", "--quiet", "--no-tags", "origin", *refspecs])

    def tree(self, rev: str) -> str:
        return self.run(["git", "rev-parse", f"{rev}^{{tree}}"]).strip()

    def file_at(self, rev: str, path: str) -> str:
        return self.run(["git", "show", f"{rev}:{path}"])

    def changed_files(self, base: str, head: str, *, since_fork: bool = False) -> list[str]:
        """Files that differ between two commits, or (since_fork) that ``head`` changed since it left ``base``."""
        spec = [f"{base}...{head}"] if since_fork else [base, head]
        return [line for line in self.run(["git", "diff", "--name-only", *spec]).splitlines() if line.strip()]

    def is_ancestor(self, older: str, newer: str) -> bool:
        try:
            self.run(["git", "merge-base", "--is-ancestor", older, newer])
            return True
        except CommandFailed:
            return False

    def remote_tag_commit(self, tag: str) -> str | None:
        out = self.run(["git", "ls-remote", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"])
        peeled = [line.split()[0] for line in out.splitlines() if line.endswith("^{}")]
        return peeled[0] if peeled else (out.split()[0] if out.strip() else None)

    def sign_tag(self, tag: str, commit: str, message: str) -> None:
        self.run(["git", "tag", "--sign", "--message", message, tag, commit])

    def delete_local_tag(self, tag: str) -> None:
        try:
            self.run(["git", "tag", "--delete", tag])
        except CommandFailed:
            pass

    def fetch_tag(self, tag: str) -> None:
        self.run(["git", "fetch", "--quiet", "--no-tags", "--force", "origin", f"refs/tags/{tag}:refs/tags/{tag}"])

    def tag_trusted(self, tag: str, commit: str, signers_rev: str) -> bool:
        """True when ``tag`` is a tag object on ``commit`` signed by a key listed at ``signers_rev``."""
        with tempfile.TemporaryDirectory() as folder:
            signers = Path(folder) / "allowed"
            signers.write_text(self.file_at(signers_rev, SIGNERS_PATH), encoding="utf-8")
            try:
                if self.run(["git", "cat-file", "-t", f"refs/tags/{tag}"]).strip() != "tag":
                    return False
                self.run(["git", "-c", f"gpg.ssh.allowedSignersFile={signers}", "-c", "gpg.minTrustLevel=fully",
                          "verify-tag", f"refs/tags/{tag}"])
                return self.run(["git", "rev-parse", f"refs/tags/{tag}^{{commit}}"]).strip() == commit
            except CommandFailed:
                return False

    def push_tag(self, tag: str) -> None:
        self.run(["git", "push", "--quiet", "origin", f"refs/tags/{tag}"])

    # Workflow runs -----------------------------------------------------------------------------
    def find_run(self, workflow: str, tag: str, commit: str) -> Run | None:
        rows = self.gh_json(
            "run", "list", "--repo", self.repo, "--workflow", workflow, "--branch", tag, "--event", "push",
            "--limit", "5", "--json", RUN_FIELDS,
        ) or []
        for row in rows:
            if row["headSha"] == commit:
                return run_from(row)
        return None

    def run_state(self, run_id: int) -> Run:
        return run_from(self.gh_json("run", "view", str(run_id), "--repo", self.repo, "--json", RUN_FIELDS))

    def pending_approvals(self, run_id: int) -> list[int]:
        rows = self.gh_json("api", f"repos/{self.repo}/actions/runs/{run_id}/pending_deployments") or []
        return [int(row["environment"]["id"]) for row in rows
                if row["environment"]["name"] == RELEASE_ENVIRONMENT and row.get("current_user_can_approve")]

    def approve(self, run_id: int, environment_ids: list[int]) -> None:
        args = ["gh", "api", "--method", "POST", f"repos/{self.repo}/actions/runs/{run_id}/pending_deployments"]
        for env_id in environment_ids:
            args += ["-F", f"environment_ids[]={env_id}"]
        args += ["-f", "state=approved", "-f", "comment=Approved by the owner's deploy instruction."]
        self.run(args)

    def rerun_failed(self, run_id: int) -> None:
        self.run(["gh", "run", "rerun", str(run_id), "--repo", self.repo, "--failed"])

    def dispatch_candidate(self, branch: str, version: str) -> None:
        self.run(["gh", "workflow", "run", "hub-image.yml", "--repo", self.repo, "--ref", branch, "-f", f"version={version}"])

    def candidate_runs(self, branch: str) -> list[Run]:
        rows = self.gh_json("run", "list", "--repo", self.repo, "--workflow", "hub-image.yml", "--branch", branch,
                            "--event", "workflow_dispatch", "--limit", "5", "--json", RUN_FIELDS) or []
        return [run_from(row) for row in rows]

    def run_log(self, run_id: int) -> str:
        return self.run(["gh", "run", "view", str(run_id), "--repo", self.repo, "--log"], timeout=300)

    # Release -----------------------------------------------------------------------------------
    def draft_feed_version(self, tag: str) -> tuple[bool, str | None, set[str]]:
        info = self.gh_json("release", "view", tag, "--repo", self.repo, "--json", "isDraft,assets")
        assets = {asset["name"] for asset in info.get("assets") or []}
        with tempfile.TemporaryDirectory() as folder:
            self.run(["gh", "release", "download", tag, "--repo", self.repo, "--pattern", "native-latest.json",
                      "--dir", folder])
            feed = json.loads((Path(folder) / "native-latest.json").read_text(encoding="utf-8"))
        return bool(info.get("isDraft")), feed.get("version"), assets

    def publish(self, tag: str) -> None:
        self.run(["gh", "release", "edit", tag, "--repo", self.repo, "--draft=false", "--latest"])

    def public_feed_version(self) -> str | None:
        url = f"https://github.com/{self.repo}/releases/latest/download/native-latest.json"
        try:
            with urllib.request.urlopen(url, timeout=15) as response:
                return json.loads(response.read().decode("utf-8")).get("version")
        except (OSError, ValueError):
            return None

    # Hub ---------------------------------------------------------------------------------------
    def verify_image(self, digest: str) -> set[str]:
        """The commits the image was built from, by this repository's hub image workflow (verified)."""
        out = self.run(["gh", "attestation", "verify", f"oci://{IMAGE}@{digest}", "--repo", self.repo,
                        "--signer-workflow", f"{self.repo}/.github/workflows/hub-image.yml", "--format", "json"],
                       timeout=120)
        sources = set()
        for row in json.loads(out or "[]"):
            source = (((row.get("verificationResult") or {}).get("signature") or {}).get("certificate") or {}).get(
                "sourceRepositoryDigest")
            if isinstance(source, str) and re.fullmatch(r"[0-9a-f]{40}", source):
                sources.add(source)
        return sources

    def hub(self, *args: str, timeout: float = 240) -> dict:
        remote = "sudo bash -c " + shlex.quote(REMOTE_RUNNER) + " rollout.sh " + " ".join(shlex.quote(a) for a in args)
        command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
                   "-o", "ServerAliveCountMax=4", self.hub_host, remote]
        script = ROLLOUT_SCRIPT.read_bytes().replace(b"\r\n", b"\n")
        try:
            return parse_rollout(self.run(command, stdin=script, timeout=timeout), 0)
        except CommandFailed as exc:
            return parse_rollout(exc.stdout, exc.code)

    # Local working tree (prepare) --------------------------------------------------------------
    def current_branch(self) -> str:
        return self.run(["git", "branch", "--show-current"]).strip()

    def head(self) -> str:
        return self.run(["git", "rev-parse", "HEAD"]).strip()

    def clean(self) -> bool:
        return not self.run(["git", "status", "--porcelain", "--untracked-files=no"]).strip()

    def remote_branch_commit(self, branch: str) -> str | None:
        out = self.run(["git", "ls-remote", "origin", f"refs/heads/{branch}"]).split()
        return out[0] if out else None

    def push(self, source: str, branch: str) -> None:
        self.run(["git", "push", "--quiet", "origin", f"{source}:refs/heads/{branch}"])

    def commit_files(self, paths: list[str], message: str) -> None:
        self.run(["git", "add", "--", *paths])
        self.run(["git", "commit", "--quiet", "--message", message])

    def open_pr(self, version: str, body: str) -> None:
        self.run(["gh", "pr", "create", "--repo", self.repo, "--base", DEFAULT_BRANCH, "--head", prep_branch(version),
                  "--title", f"chore(release): BURNRATE {version}", "--body", body])


# --------------------------------------------------------------------------------------------
# deploy
# --------------------------------------------------------------------------------------------


@dataclass
class Settings:
    version: str
    budget: float = BUDGET_SECONDS
    poll: float = 3.0
    run_appear_timeout: float = 120.0
    lane_timeout: float = 1200.0
    feed_timeout: float = 90.0
    # Longer than the slowest rollout the hub can run (it stops itself after 900 s).
    hub_timeout: float = 960.0

    @property
    def tag(self) -> str:
        return f"v{self.version}"


class Timeline:
    def __init__(self, clock: Clock):
        self.clock = clock
        self.start = clock.now()
        self.phases: dict[str, list[float]] = {}

    def elapsed(self) -> float:
        return round(self.clock.now() - self.start, 1)

    def begin(self, name: str) -> None:
        self.phases[name] = [self.elapsed(), self.elapsed()]

    def end(self, name: str) -> None:
        self.phases.setdefault(name, [self.elapsed(), self.elapsed()])[1] = self.elapsed()


def _wait_run(platform: Platform, settings: Settings, clock: Clock, workflow: str, commit: str, log) -> dict:
    """Wait for one tag workflow: approve its release environment, re-run failed jobs once."""
    tag = settings.tag
    deadline = clock.now() + settings.run_appear_timeout
    run = None
    while run is None:
        run = retry(lambda: platform.find_run(workflow, tag, commit), clock=clock, what=f"finding the {workflow} run")
        if run is None:
            if clock.now() >= deadline:
                return {"status": "failed", "detail": f"no {workflow} run started for {tag}"}
            clock.sleep(settings.poll)
    if run.head_sha != commit or run.event != "push":
        return {"status": "failed", "detail": f"{workflow} run {run.id} is not the push of {tag} at {commit}"}
    reran_attempt = 0  # the attempt that failed and was re-run; 0 while nothing was re-run
    deadline = clock.now() + settings.lane_timeout
    while True:
        pending = retry(lambda: platform.pending_approvals(run.id), clock=clock, what="reading pending approvals")
        if pending:
            try:
                retry(lambda approvals=pending: platform.approve(run.id, approvals), clock=clock,
                      what=f"approving {workflow}")
                log(f"{workflow}: approved the {RELEASE_ENVIRONMENT} environment for run {run.id}")
            except DeployError:
                # GitHub refuses an approval it no longer waits for (approved meanwhile): only a run
                # that still waits is a failure.
                if retry(lambda: platform.pending_approvals(run.id), clock=clock, what="reading pending approvals"):
                    raise
        state = retry(lambda: platform.run_state(run.id), clock=clock, what=f"reading {workflow} run {run.id}")
        # Right after a re-run GitHub can still report the failed attempt; wait for the new one.
        if state.status == "completed" and not (reran_attempt and state.attempt <= reran_attempt):
            if state.conclusion == "success":
                return {"status": "ok", "run": run.id, "reran": bool(reran_attempt)}
            if not reran_attempt:
                log(f"{workflow}: run {run.id} ended {state.conclusion}; re-running its failed jobs once")
                retry(lambda: platform.rerun_failed(run.id), clock=clock, what=f"re-running {workflow}")
                reran_attempt = state.attempt
            else:
                return {"status": "failed", "run": run.id, "detail": f"{workflow} ended {state.conclusion} twice"}
        if clock.now() >= deadline:
            return {"status": "failed", "run": run.id, "detail": f"{workflow} did not finish in time"}
        clock.sleep(settings.poll)


def _desktop_lane(platform, settings, clock, commit, log) -> dict:
    result = _wait_run(platform, settings, clock, "release.yml", commit, log)
    if result["status"] != "ok":
        return result
    is_draft, feed_version, assets = retry(lambda: platform.draft_feed_version(settings.tag), clock=clock,
                                           what="reading the draft release")
    needed = {f"burnrate-{settings.version}-py3-none-any.whl", f"myBurnRate_{settings.version}_x64-setup.exe",
              "native-latest.json", "SHA256SUMS"}
    if feed_version != settings.version or not needed <= assets:
        return {**result, "status": "failed",
                "detail": f"the draft release is incomplete (feed {feed_version}, missing {sorted(needed - assets)})"}
    return {**result, "draft": is_draft}


def _hub_lane(platform, settings, clock, commit, digest, request, log) -> dict:
    for attempt in (1, 2, 3):
        result = platform.hub("rollout", settings.tag, commit, digest, request, timeout=settings.hub_timeout)
        if result["exit"] != SSH_TRANSPORT_FAILURE and result.get("status") != "no_result":
            log(f"hub: {result.get('status')} ({result.get('detail', '')})")
            return result
        # The connection dropped. The rollout runs as its own unit on the hub and carries on; asking
        # again with the same request id waits for it, or returns its stored result.
        log(f"hub: the connection failed (attempt {attempt}); asking for the same rollout's result")
        clock.sleep(settings.poll)
    return result


def _image_problem(platform: Platform, digest: str, head: str) -> str | None:
    """None when hub-image.yml built the image from an ancestor of ``head`` and nothing that goes into
    the image changed since; otherwise what is wrong. Raises CommandFailed when it is not attested."""
    sources = platform.verify_image(digest)
    problem = f"none of the commits it was built from ({', '.join(s[:12] for s in sorted(sources)) or 'none'}) " \
              f"is an ancestor of {head[:12]}"
    for source in sorted(sources):
        if not platform.is_ancestor(source, head):
            continue
        later = [path for path in platform.changed_files(source, head) if not _under(path, AFTER_IMAGE_PATHS)]
        if not later:
            return None
        problem = f"{', '.join(later[:5])} changed after it was built from {source[:12]}"
    return problem


def deploy(platform: Platform, settings: Settings, *, clock: Clock | None = None, log=print) -> dict:
    clock = clock or Clock()
    timeline = Timeline(clock)
    tag, version = settings.tag, settings.version
    report: dict = {
        "status": "failed", "version": version, "tag": tag,
        "update_link": f"https://github.com/{platform.repo}/releases/tag/{tag}",
        "update_feed": f"https://github.com/{platform.repo}/releases/latest/download/native-latest.json",
        "hub": {}, "budget_seconds": settings.budget,
    }
    changed = False
    try:
        # 1. Preflight: nothing changes until every one of these holds.
        timeline.begin("preflight")
        pr = retry(lambda: platform.release_pr(version), clock=clock, what="reading the release pull request")
        if pr is None:
            raise Refused(f"no release pull request from {prep_branch(version)}; run prepare first")
        if pr.state == "OPEN":
            problems = []
            if pr.draft:
                problems.append("it is a draft")
            if pr.pending:
                problems.append(f"checks still running: {', '.join(sorted(pr.pending))}")
            if pr.failing:
                problems.append(f"checks failed: {', '.join(sorted(pr.failing))}")
            if pr.merge_state != "CLEAN":
                problems.append(f"GitHub says it is {pr.merge_state or 'unknown'}, not ready to merge")
            if problems:
                raise Refused(f"pull request #{pr.number} is not ready ({'; '.join(problems)}); run prepare again")
        elif pr.state != "MERGED":
            raise Refused(f"pull request #{pr.number} is {pr.state}")
        report["pull_request"] = pr.number
        retry(lambda: platform.fetch(pr.head_sha, f"refs/heads/{DEFAULT_BRANCH}:refs/remotes/origin/{DEFAULT_BRANCH}"),
              clock=clock, what="fetching the release commit")
        init = platform.file_at(pr.head_sha, "spend_app/__init__.py")
        if f'__version__ = "{version}"' not in init:
            raise Refused(f"the pull request does not set version {version}")
        if pr.state == "OPEN":
            touched = platform.changed_files(f"origin/{DEFAULT_BRANCH}", pr.head_sha, since_fork=True)
            machinery = [path for path in touched if _under(path, PROTECTED_PATHS)]
            if machinery:
                raise Refused(f"pull request #{pr.number} changes the release machinery ({', '.join(machinery[:5])}); "
                              "land that in its own reviewed pull request first")
        _candidate, digest = compose_pin(platform.file_at(pr.head_sha, "deploy/hub/compose.yaml"), version)
        report["hub"]["expected"] = digest
        try:
            stale = _image_problem(platform, digest, pr.head_sha)
        except CommandFailed as exc:
            raise Refused(f"{IMAGE}@{digest} has no build attestation from hub-image.yml in {platform.repo}: {exc}") from exc
        if stale:
            raise Refused(f"the pinned hub image does not match the release: {stale}; run prepare again")
        hub_now = platform.hub("status", timeout=60)
        if hub_now.get("exit") != HUB_DONE:
            raise Refused(f"the hub did not answer its status check: {hub_now.get('detail')}")
        report["hub"]["before"] = hub_now.get("running")
        remote_tag = retry(lambda: platform.remote_tag_commit(tag), clock=clock, what="looking up the tag")
        if remote_tag is None:
            # Prove the signing key before merging: a probe tag, signed, checked against the
            # trusted keys on prod, then deleted. It never leaves this computer.
            probe = f"burnrate-deploy-probe-{secrets.token_hex(4)}"
            try:
                platform.sign_tag(probe, pr.head_sha, "signing check")
                trusted = platform.tag_trusted(probe, pr.head_sha, f"origin/{DEFAULT_BRANCH}")
            except CommandFailed as exc:
                raise Refused(f"this computer cannot sign a tag: {exc}") from exc
            finally:
                platform.delete_local_tag(probe)
            if not trusted:
                raise Refused(f"the signing key here is not listed in {SIGNERS_PATH} on {DEFAULT_BRANCH}")
        timeline.end("preflight")

        # 2. Merge, then sign and push the tag on the merge commit.
        timeline.begin("merge")
        if pr.state == "OPEN":
            changed = True
            try:
                platform.merge(pr.number, pr.head_sha)
            except CommandFailed:
                pass  # it may have merged anyway; the state below decides
            pr = retry(lambda: platform.release_pr(version), clock=clock, what="reading the merged pull request")
            if pr is None or pr.state != "MERGED" or not pr.merge_commit:
                raise DeployError("the release pull request did not merge")
        commit = pr.merge_commit
        report["commit"] = commit
        retry(lambda: platform.fetch(commit), clock=clock, what="fetching the merge commit")
        if platform.tree(commit) != platform.tree(pr.head_sha):
            raise DeployError("the merge commit's files differ from the pull request that passed its checks")
        timeline.end("merge")

        timeline.begin("tag")
        # The trusted keys are the ones prod had before this release merged (the merge commit's first
        # parent), so the release cannot add the key its own tag is signed with.
        signers_rev = f"{commit}^1"
        if remote_tag is not None:
            if remote_tag != commit:
                raise DeployError(f"{tag} already exists on {remote_tag}, not on the merge commit {commit}")
            retry(lambda: platform.fetch_tag(tag), clock=clock, what="fetching the tag")
            if not platform.tag_trusted(tag, commit, signers_rev):
                raise DeployError(f"the existing {tag} is not signed by a trusted key")
        else:
            changed = True
            platform.delete_local_tag(tag)  # left by an earlier run that stopped before the push
            platform.sign_tag(tag, commit, f"Release BURNRATE {tag}")
            if not platform.tag_trusted(tag, commit, signers_rev):
                platform.delete_local_tag(tag)
                raise DeployError(f"{tag} did not verify against {SIGNERS_PATH}; it was not pushed")
            retry(lambda: platform.push_tag(tag), clock=clock, what="pushing the tag")
        timeline.end("tag")

        # 3. Desktop build, hub image promotion and hub rollout side by side.
        def lane(name, fn):
            # A lane never raises: whatever goes wrong in one is a failed part of the result, so the
            # other two still finish and the decision below sees all three.
            clock.lane_started()
            timeline.begin(name)
            try:
                return fn()
            except Exception as exc:  # noqa: BLE001 - reported, never swallowed
                return {"status": "failed", "detail": f"{type(exc).__name__}: {exc}"}
            finally:
                timeline.end(name)

        changed = True
        request = secrets.token_hex(8)  # names this deploy's rollout on the hub, so a retry finds it
        with ThreadPoolExecutor(max_workers=3) as pool:
            desktop_f = pool.submit(lane, "desktop", lambda: _desktop_lane(platform, settings, clock, commit, log))
            promote_f = pool.submit(lane, "hub_image", lambda: _wait_run(platform, settings, clock, "hub-image.yml", commit, log))
            hub_f = pool.submit(lane, "hub", lambda: _hub_lane(platform, settings, clock, commit, digest, request, log))
            desktop, promotion, hub = desktop_f.result(), promote_f.result(), hub_f.result()
        report["desktop"], report["hub_image"] = desktop, promotion
        report["hub"].update({key: hub.get(key) for key in ("status", "running", "previous", "health", "detail")})
        report["hub"]["digest"] = hub.get("running")
        hub_ok = hub.get("status") in ("ok", "already") and hub.get("running") == digest and hub.get("health") == "ok"

        # 4. Publish only when every part is in place; otherwise leave the hub where it was.
        if desktop["status"] == "ok" and promotion["status"] == "ok" and hub_ok:
            timeline.begin("publish")
            retry(lambda: platform.publish(tag), clock=clock, what="publishing the release")
            deadline = clock.now() + settings.feed_timeout
            seen = platform.public_feed_version()
            while seen != version and clock.now() < deadline:
                clock.sleep(settings.poll)
                seen = platform.public_feed_version()
            report["public_feed_version"] = seen
            timeline.end("publish")
            if seen != version:
                raise DeployError(f"the release is published but the public update feed still says {seen}")
            report["status"] = "ok"
            report["detail"] = f"{tag} is the latest release and the hub runs its image"
        else:
            reasons = [f"{name}: {part.get('detail') or part.get('status')}"
                       for name, part in (("desktop", desktop), ("hub image", promotion), ("hub", hub))
                       if (part is not hub and part["status"] != "ok") or (part is hub and not hub_ok)]
            # "already" counts too: after a resume the hub reports the image this release replaced.
            if hub.get("status") in ("ok", "already") and hub.get("previous") and hub.get("previous") != digest:
                restore = platform.hub("restore", hub["previous"], secrets.token_hex(8), timeout=settings.hub_timeout)
                report["hub"]["restored"] = restore.get("status")
                report["hub"]["digest"] = restore.get("running")
                report["hub"]["health"] = restore.get("health")
                reasons.append(f"hub put back on its previous image ({restore.get('status')})")
            report["detail"] = "not published: " + "; ".join(reasons)
    except Refused as exc:
        report["status"] = "refused" if not changed else "failed"
        report["detail"] = str(exc)
    except DeployError as exc:
        report["detail"] = str(exc)
    finally:
        report["elapsed_seconds"] = timeline.elapsed()
        report["within_budget"] = report["elapsed_seconds"] <= settings.budget
        report["phases"] = timeline.phases
    return report


# --------------------------------------------------------------------------------------------
# prepare
# --------------------------------------------------------------------------------------------


def _pin_files(root: Path, version: str, pin_ref: str, today: str) -> list[str]:
    compose = root / "deploy" / "hub" / "compose.yaml"
    text = compose.read_text(encoding="utf-8")
    text = re.sub(r"ghcr\.io/kamol-nazarov/myburnrate-hub:[^\s}]+", f"ghcr.io/kamol-nazarov/{pin_ref}", text)
    text = re.sub(r"# The v[^\r\n]+ tag promotes this candidate digest to the [^\r\n]+ image\.",
                  f"# The v{version} tag promotes this candidate digest to the {version} image.", text)
    compose.write_text(text, encoding="utf-8", newline="\n")
    changelog = root / "CHANGELOG.md"
    log_text = changelog.read_text(encoding="utf-8")
    changelog.write_text(log_text.replace(f"## [{version}] - Unreleased", f"## [{version}] - {today}"),
                         encoding="utf-8", newline="\n")
    return ["deploy/hub/compose.yaml", "CHANGELOG.md"]


def _release_pr_body(version: str, candidate: str, digest: str) -> str:
    return (
        "## Summary\n\n"
        f"Release BURNRATE {version}, prepared by `scripts/release_deploy.py prepare`.\n\n"
        f"- Hub image candidate `{candidate}@{digest}`, pinned in `deploy/hub/compose.yaml`.\n"
        f"- Release notes: `docs/releases/RELEASE-{version}.md`.\n\n"
        "Merging is part of the deploy: `scripts/deploy-prod.ps1 -Version "
        f"{version} -Deploy` merges this, signs the tag and ships both halves.\n\n"
        "## Privacy checklist\n\n"
        "- [x] No `.env` contents, provider keys, OAuth tokens, or live credentials.\n"
        "- [x] No prompts, completions, telemetry dumps, session JSONL, or SQLite copies.\n"
        "- [x] No personal paths, account emails, or Tailscale hostnames.\n\n"
        "## Test plan\n\n- [ ] CI on this pull request.\n\n"
        "🤖 Generated with [Claude Code](https://claude.com/claude-code)\n"
    )


def prepare(platform: Platform, settings: Settings, *, clock: Clock | None = None, log=print,
            root: Path = ROOT, today: str | None = None, checks_timeout: float = 2400.0) -> dict:
    """Everything that can be done before the owner says go. Leaves the release ready to deploy."""
    clock = clock or Clock()
    version = settings.version
    branch = prep_branch(version)
    report: dict = {"status": "failed", "version": version, "branch": branch}
    try:
        if platform.current_branch() != branch:
            raise Refused(f"check out {branch} (the version bump and release notes) before preparing")
        if not platform.clean():
            raise Refused("commit or stash the working tree first")
        init = (root / "spend_app" / "__init__.py").read_text(encoding="utf-8")
        if f'__version__ = "{version}"' not in init:
            raise Refused(f"spend_app/__init__.py does not set {version}")
        if not (root / "docs" / "releases" / f"RELEASE-{version}.md").is_file():
            raise Refused(f"docs/releases/RELEASE-{version}.md is missing")
        compose_text = (root / "deploy" / "hub" / "compose.yaml").read_text(encoding="utf-8")
        pinned = re.search(rf"myburnrate-hub:({re.escape(version)}-rc\.\d+)@(sha256:[0-9a-f]{{64}})", compose_text)
        if pinned:
            try:
                stale = _image_problem(platform, pinned.group(2), platform.head())
            except CommandFailed as exc:
                stale = f"it has no build attestation ({exc})"
            if stale:
                log(f"prepare: the pinned image {pinned.group(1)} is out of date ({stale}); building a new one")
                pinned = None

        if not pinned:
            # Build the candidate from a release/* branch (the image workflow only builds those).
            candidate_branch, n = f"release/{version}", 2
            while platform.remote_branch_commit(candidate_branch) not in (None, platform.head()):
                candidate_branch, n = f"release/{version}-rc{n}", n + 1
            platform.push("HEAD", branch)
            platform.push("HEAD", candidate_branch)
            before = {run.id for run in platform.candidate_runs(candidate_branch)}
            platform.dispatch_candidate(candidate_branch, version)
            run = None
            for _ in range(60):
                fresh = [r for r in platform.candidate_runs(candidate_branch) if r.id not in before]
                if fresh:
                    run = fresh[0]
                    break
                clock.sleep(2)
            if run is None:
                raise DeployError("the hub image candidate run did not start")
            log(f"prepare: building the hub image candidate (run {run.id})")
            build_deadline = clock.now() + 1800
            while (state := platform.run_state(run.id)).status != "completed":
                if clock.now() >= build_deadline:
                    raise DeployError(f"the hub image candidate run {run.id} did not finish in 30 minutes")
                clock.sleep(10)
            if state.conclusion != "success":
                raise DeployError(f"the hub image candidate run {run.id} ended {state.conclusion}")
            match = re.search(rf"myburnrate-hub:({re.escape(version)}-rc\.\d+)@(sha256:[0-9a-f]{{64}})",
                              platform.run_log(run.id))
            if not match:
                raise DeployError(f"run {run.id} printed no candidate digest")
            paths = _pin_files(root, version, match.group(0), today or date.today().isoformat())
            platform.commit_files(paths, f"chore(release): pin {match.group(1)} container candidate and date changelog")
            candidate, digest = match.group(1), match.group(2)
        else:
            candidate, digest = pinned.group(1), pinned.group(2)
        report.update({"candidate": candidate, "digest": digest})
        platform.push("HEAD", branch)

        pr = platform.release_pr(version)
        if pr is None or pr.state != "OPEN":
            platform.open_pr(version, _release_pr_body(version, candidate, digest))
        deadline = clock.now() + checks_timeout
        while True:
            pr = platform.release_pr(version)
            if pr and pr.state == "OPEN" and not pr.pending and pr.failing:
                raise DeployError(f"checks failed on #{pr.number}: {', '.join(sorted(pr.failing))}")
            if pr and pr.state == "OPEN" and not pr.pending and pr.merge_state == "CLEAN" and not pr.draft:
                break
            if clock.now() >= deadline:
                raise DeployError("the release pull request's checks did not finish in time")
            clock.sleep(15)
        report["pull_request"] = pr.number
        if pr.head_sha != platform.head():
            raise DeployError(f"#{pr.number} is at {pr.head_sha[:12]}, not this commit; push it and prepare again")
        stale = _image_problem(platform, digest, pr.head_sha)
        if stale:
            raise DeployError(f"the pinned image does not match the release: {stale}")
        pulled = platform.hub("prepare", digest)
        if pulled.get("exit") != HUB_DONE:
            raise DeployError(f"the hub could not pull the image ahead of time: {pulled.get('detail')}")
        report["status"] = "ready"
        report["detail"] = f"#{pr.number} is green and the hub has {candidate} on disk; deploy when ready"
    except DeployError as exc:
        report["detail"] = str(exc)
    return report


# --------------------------------------------------------------------------------------------


def _summary(report: dict) -> str:
    hub = report.get("hub") or {}
    lines = [
        f"status:  {report.get('status')}  ({report.get('detail', '')})",
        f"update:  {report.get('update_link', '-')}",
        f"hub:     {hub.get('digest') or '-'}  health {hub.get('health') or '-'}",
    ]
    if "elapsed_seconds" in report:
        verdict = "within" if report.get("within_budget") else "OVER"
        lines.append(f"elapsed: {report['elapsed_seconds']} s ({verdict} the {report['budget_seconds']} s budget)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["prepare", "deploy", "status"])
    parser.add_argument("--version", default="")
    parser.add_argument("--hub-host", default="tk-server")
    parser.add_argument("--repo", default=REPO)
    parser.add_argument("--budget", type=float, default=BUDGET_SECONDS)
    parser.add_argument("--json", action="store_true", help="print only the JSON result")
    args = parser.parse_args(argv)
    platform = Platform(repo=args.repo, hub_host=args.hub_host)
    log = (lambda _message: None) if args.json else (lambda message: print(message, file=sys.stderr, flush=True))
    if args.command == "status":
        report = platform.hub("status", timeout=60)
    else:
        if not VERSION_PATTERN.fullmatch(args.version):
            parser.error("--version must look like 0.6.22")
        settings = Settings(version=args.version, budget=args.budget)
        report = prepare(platform, settings, log=log) if args.command == "prepare" else deploy(platform, settings, log=log)
    if not args.json:
        print(_summary(report) if args.command == "deploy" else report.get("detail", ""), file=sys.stderr)
    print(json.dumps(report, sort_keys=True))
    status = report.get("status")
    return 0 if status in ("ok", "ready", "already", "status", "pulled") else (2 if status == "refused" else 1)


if __name__ == "__main__":
    raise SystemExit(main())
