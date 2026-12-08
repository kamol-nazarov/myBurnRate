"""The one-instruction release deploy (scripts/release_deploy.py): order, refusals, retries, resume.

Everything outside the process is a fake: a GitHub that merges pull requests, starts the two tag
workflows, waits for its protected environment and builds a draft release; a hub that rolls out,
rolls back and restores; a signing key that is or is not trusted. Time is a fake clock. Each of the
three parallel lanes keeps its own time from the moment it starts, and the deploy's own clock reads
the latest of them, so ``elapsed_seconds`` counts every wait the way a person watching would.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("release_deploy", ROOT / "scripts" / "release_deploy.py")
    module = importlib.util.module_from_spec(spec)
    # Dataclasses look their module up while they are being built.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rd = _load()

VERSION = "0.9.1"
TAG = f"v{VERSION}"
HEAD = "a" * 40
MERGE = "b" * 40
DIGEST = "sha256:" + "1" * 64
PREVIOUS = "sha256:" + "0" * 64
PIN = f"ghcr.io/kamol-nazarov/myburnrate-hub:{VERSION}-rc.7@{DIGEST}"


class FakeClock(rd.Clock):
    """Virtual time per thread. A lane starts at the deploy's time; the deploy then reads the latest
    time any lane reached. Lanes finish instantly in real time, so one worker thread may run all
    three one after another: the high-water mark keeps each lane's end."""

    def __init__(self):
        self.main = threading.get_ident()
        self.times = {self.main: 0.0}
        self.high = 0.0
        self.lock = threading.Lock()

    def _tid(self):
        tid = threading.get_ident()
        with self.lock:
            if tid not in self.times:
                self.times[tid] = self.times[self.main]
            if tid == self.main:
                self.times[tid] = max(self.times[tid], self.high)
        return tid

    def now(self):
        return self.times[self._tid()]

    def sleep(self, seconds):
        tid = self._tid()
        with self.lock:
            self.times[tid] += seconds
            self.high = max(self.high, self.times[tid])

    def lane_started(self):
        with self.lock:
            self.times[threading.get_ident()] = self.times[self.main]


@dataclass
class FakeRun:
    workflow: str
    commit: str
    run_id: int
    approve_at: float | None = None
    duration: float = 0.0
    conclusions: list = field(default_factory=lambda: ["success"])
    attempt: int = 0
    started_attempt_at: float | None = None


class FakePlatform(rd.Platform):
    """GitHub, git and the hub as the deploy sees them, with knobs for every failure."""

    def __init__(self, clock: FakeClock, **knobs):
        super().__init__(repo="owner/repo", hub_host="hub")
        self.clock = clock
        self.events: list[tuple[float, str]] = []
        self.lock = threading.Lock()
        self.pr_state = knobs.get("pr_state", "OPEN")
        self.merge_state = knobs.get("merge_state", "CLEAN")
        self.pending_checks = knobs.get("pending_checks", [])
        self.failing_checks = knobs.get("failing_checks", [])
        self.draft = knobs.get("draft", False)
        self.key_trusted = knobs.get("key_trusted", True)
        self.attested = knobs.get("attested", True)
        self.hub_answers = knobs.get("hub_answers", True)
        self.hub_running = knobs.get("hub_running", PREVIOUS)
        self.hub_outcome = knobs.get("hub_outcome", "ok")
        self.hub_seconds = knobs.get("hub_seconds", 25.0)
        self.hub_drops = knobs.get("hub_drops", 0)
        self.remote_tags = dict(knobs.get("remote_tags", {}))
        self.local_tags: dict[str, tuple[str, bool]] = {}
        self.merge_raises = knobs.get("merge_raises", False)
        self.run_appear_after = knobs.get("run_appear_after", 15.0)
        self.release_seconds = knobs.get("release_seconds", 150.0)
        self.release_conclusions = knobs.get("release_conclusions", ["success"])
        self.image_seconds = knobs.get("image_seconds", 50.0)
        self.run_commit = knobs.get("run_commit", None)
        self.find_failures = knobs.get("find_failures", 0)
        self.runs_done = knobs.get("runs_done", False)
        self.pr_files = knobs.get("pr_files", ["spend_app/__init__.py", "pyproject.toml", "CHANGELOG.md",
                                               "docs/releases/RELEASE-0.9.1.md", "deploy/hub/compose.yaml"])
        self.image_changes = knobs.get("image_changes", ["deploy/hub/compose.yaml", "CHANGELOG.md"])
        self.recorded_previous = knobs.get("recorded_previous", "")
        self.stale_after_rerun = knobs.get("stale_after_rerun", False)
        self.approve_conflict = knobs.get("approve_conflict", False)
        if knobs.get("stale_local_tag"):
            self.local_tags[TAG] = ("e" * 40, False)
        self.signers_revs: list[str] = []
        self.hub_requests: list[str] = []
        self.merged_head: str | None = None
        self.published = False
        self.tag_pushed_at: float | None = 0.0 if self.remote_tags else None
        self.runs: dict[str, FakeRun] = {}
        self.calls: list[str] = []

    def event(self, name):
        with self.lock:
            self.events.append((self.clock.now(), name))
            self.calls.append(name)

    def at(self, name):
        return next(time for time, event in self.events if event == name)

    # pull request
    def release_pr(self, version):
        self.clock.sleep(0.5)
        return rd.PullRequest(
            number=42, state=self.pr_state, draft=self.draft, merge_state=self.merge_state,
            head_sha=HEAD, merge_commit=MERGE if self.pr_state == "MERGED" else None,
            pending=list(self.pending_checks), failing=list(self.failing_checks),
        )

    def merge(self, number, head_sha):
        self.clock.sleep(2)
        self.event("merge")
        self.merged_head = head_sha
        self.pr_state = "MERGED"
        if self.merge_raises:
            raise rd.CommandFailed(["gh", "pr", "merge"], 1, "", "502 from the API, but it merged")

    # git
    def fetch(self, *refspecs):
        self.clock.sleep(0.5)

    def tree(self, rev):
        return "tree-of-the-release"

    def file_at(self, rev, path):
        if path == "spend_app/__init__.py":
            return f'__version__ = "{VERSION}"\n'
        if path == "deploy/hub/compose.yaml":
            return f"image: ${{BURNRATE_HUB_IMAGE:-{PIN}}}\nimage: ${{BURNRATE_HUB_IMAGE:-{PIN}}}\n"
        raise AssertionError(path)

    def changed_files(self, base, head, *, since_fork=False):
        return list(self.pr_files if since_fork else self.image_changes)

    def is_ancestor(self, older, newer):
        return True

    def remote_tag_commit(self, tag):
        return self.remote_tags.get(tag)

    def sign_tag(self, tag, commit, message):
        self.clock.sleep(0.5)
        if tag in self.local_tags:
            raise rd.CommandFailed(["git", "tag"], 128, "", f"fatal: tag '{tag}' already exists")
        self.event(f"sign {tag}")
        self.local_tags[tag] = (commit, self.key_trusted)

    def delete_local_tag(self, tag):
        self.local_tags.pop(tag, None)

    def fetch_tag(self, tag):
        self.local_tags[tag] = (self.remote_tags[tag], True)

    def tag_trusted(self, tag, commit, signers_rev):
        self.signers_revs.append(signers_rev)
        target, trusted = self.local_tags.get(tag, (None, False))
        return trusted and target == commit

    def push_tag(self, tag):
        self.clock.sleep(0.5)
        self.event("push tag")
        self.remote_tags[tag] = self.local_tags[tag][0]
        self.tag_pushed_at = self.clock.now()

    # runs
    def _run(self, workflow):
        if workflow not in self.runs:
            conclusions = self.release_conclusions if workflow == "release.yml" else ["success"]
            duration = self.release_seconds if workflow == "release.yml" else self.image_seconds
            commit = self.run_commit or self.remote_tags.get(TAG)
            self.runs[workflow] = FakeRun(workflow, commit, 1000 + len(self.runs), duration=duration,
                                          conclusions=list(conclusions))
            if self.runs_done:
                self.runs[workflow].approve_at = -1e9
        return self.runs[workflow]

    def find_run(self, workflow, tag, commit):
        if self.find_failures:
            self.find_failures -= 1
            raise rd.CommandFailed(["gh", "run", "list"], 1, "", "HTTP 502")
        if self.tag_pushed_at is None or self.clock.now() < self.tag_pushed_at + self.run_appear_after:
            return None
        run = self._run(workflow)
        return rd.Run(run.run_id, run.commit, "push", "queued", None)

    def pending_approvals(self, run_id):
        run = next(r for r in self.runs.values() if r.run_id == run_id)
        return [7] if run.approve_at is None else []

    def approve(self, run_id, environment_ids):
        run = next(r for r in self.runs.values() if r.run_id == run_id)
        run.approve_at = self.clock.now()
        run.started_attempt_at = self.clock.now()
        if self.approve_conflict:
            # Approved meanwhile (by the owner in the browser): GitHub answers 422 to a late approval.
            self.event(f"approval conflict {run.workflow}")
            raise rd.CommandFailed(["gh", "api"], 1, "", "HTTP 422: no pending deployment")
        self.event(f"approve {run.workflow}")

    def run_state(self, run_id):
        run = next(r for r in self.runs.values() if r.run_id == run_id)
        if run.approve_at is None:
            return rd.Run(run_id, run.commit, "push", "waiting", None, run.attempt + 1)
        if getattr(run, "stale_reads", 0):
            # GitHub still shows the attempt that failed, just after the re-run was asked for.
            run.stale_reads -= 1
            return rd.Run(run_id, run.commit, "push", "completed", run.conclusions[run.attempt - 1], run.attempt)
        started = run.started_attempt_at if run.started_attempt_at is not None else run.approve_at
        if self.runs_done or self.clock.now() >= started + run.duration:
            conclusion = run.conclusions[min(run.attempt, len(run.conclusions) - 1)]
            if not run.workflow.startswith("_done"):
                self.event(f"{run.workflow} {conclusion} (attempt {run.attempt + 1})")
            return rd.Run(run_id, run.commit, "push", "completed", conclusion, run.attempt + 1)
        return rd.Run(run_id, run.commit, "push", "in_progress", None, run.attempt + 1)

    def rerun_failed(self, run_id):
        run = next(r for r in self.runs.values() if r.run_id == run_id)
        self.event(f"rerun {run.workflow}")
        run.attempt += 1
        run.started_attempt_at = self.clock.now()
        if self.stale_after_rerun:
            run.stale_reads = 2

    def draft_feed_version(self, tag):
        assets = {f"burnrate-{VERSION}-py3-none-any.whl", f"myBurnRate_{VERSION}_x64-setup.exe",
                  "native-latest.json", "SHA256SUMS"}
        return True, VERSION, assets

    def publish(self, tag):
        self.clock.sleep(2)
        self.event("publish")
        self.published = True

    def public_feed_version(self):
        return VERSION if self.published else "0.9.0"

    # hub
    def verify_image(self, digest):
        self.clock.sleep(3)
        if not self.attested:
            raise rd.CommandFailed(["gh", "attestation", "verify"], 1, "", "no matching attestation")
        return {"c" * 40}

    def hub(self, *args, timeout=240):
        mode = args[0]
        self.clock.sleep(1)
        if mode == "status":
            if not self.hub_answers:
                return {"status": "refused", "exit": 2, "detail": "no compose file"}
            return {"status": "status", "exit": 0, "running": self.hub_running, "health": "ok"}
        if mode == "rollout":
            self.hub_requests.append(args[4])
            if self.hub_drops:
                self.hub_drops -= 1
                self.event("hub connection dropped")
                return {"status": "no_result", "exit": 255}
            self.clock.sleep(self.hub_seconds)
            previous = self.hub_running
            if previous == DIGEST:
                self.event("hub already")
                return {"status": "already", "exit": 0, "running": DIGEST, "previous": self.recorded_previous,
                        "health": "ok"}
            if self.hub_outcome == "ok":
                self.hub_running = DIGEST
                self.event("hub ok")
                return {"status": "ok", "exit": 0, "running": DIGEST, "previous": previous, "health": "ok",
                        "detail": "running and healthy"}
            self.event("hub rolled back")
            return {"status": "rolled_back", "exit": 3, "running": previous, "previous": previous,
                    "health": "ok", "detail": "the new image was not healthy"}
        if mode == "restore":
            self.clock.sleep(15)
            self.hub_running = args[1]
            self.event(f"hub restore {args[1][:13]}")
            return {"status": "restored", "exit": 0, "running": args[1], "health": "ok"}
        raise AssertionError(args)


def run_deploy(**knobs):
    clock = FakeClock()
    platform = FakePlatform(clock, **knobs)
    report = rd.deploy(platform, rd.Settings(version=VERSION, budget=300), clock=clock, log=lambda _m: None)
    return report, platform


# The whole deploy -------------------------------------------------------------------------------


def test_one_instruction_ships_both_halves_and_reports_everything():
    report, platform = run_deploy()

    assert report["status"] == "ok", report["detail"]
    assert report["update_link"] == f"https://github.com/owner/repo/releases/tag/{TAG}"
    assert report["hub"]["digest"] == DIGEST and report["hub"]["health"] == "ok"
    assert report["hub"]["before"] == PREVIOUS
    assert report["public_feed_version"] == VERSION
    assert report["within_budget"] is True
    # The order that matters: merge, then the signed tag, then the parallel part, then publish last.
    assert platform.at("merge") < platform.at(f"sign {TAG}") < platform.at("push tag")
    assert platform.at("publish") > platform.at("hub ok")
    assert platform.at("publish") > platform.at("release.yml success (attempt 1)")
    # The hub rollout ran alongside the desktop build, not after it.
    assert platform.at("hub ok") < platform.at("release.yml success (attempt 1)")
    # Both protected runs were approved, because the owner's instruction is the approval.
    assert {"approve release.yml", "approve hub-image.yml"} <= set(platform.calls)


def test_elapsed_time_counts_every_wait_and_the_parallel_part_once():
    report, _ = run_deploy(release_seconds=150, hub_seconds=25, image_seconds=50, run_appear_after=15)

    phases = report["phases"]
    desktop = phases["desktop"][1] - phases["desktop"][0]
    assert desktop >= 150 + 15
    # Parallel, so the total is about the longest lane plus the steps around it, not the sum.
    serial_part = phases["tag"][1]
    assert report["elapsed_seconds"] < serial_part + desktop + phases["publish"][1] - phases["publish"][0] + 5
    assert report["elapsed_seconds"] < 300


def test_a_slow_release_is_reported_over_budget_but_still_finished():
    report, _ = run_deploy(release_seconds=320)

    assert report["status"] == "ok"
    assert report["within_budget"] is False
    assert report["elapsed_seconds"] > 300


# Refusals: nothing changes ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "knobs, words",
    [
        ({"merge_state": "BEHIND"}, "BEHIND"),
        ({"pending_checks": ["frontend"]}, "still running: frontend"),
        ({"failing_checks": ["secret-scan"]}, "failed: secret-scan"),
        ({"draft": True}, "draft"),
        ({"key_trusted": False}, "not listed"),
        ({"attested": False}, "no build attestation"),
        ({"hub_answers": False}, "did not answer"),
        ({"pr_files": ["CHANGELOG.md", ".github/workflows/release.yml"]}, "release machinery"),
        ({"pr_files": ["deploy/hub/rollout.sh"]}, "release machinery"),
        ({"image_changes": ["deploy/hub/compose.yaml", "spend_app/api.py"]}, "spend_app/api.py changed after"),
    ],
    ids=["behind-prod", "checks-running", "checks-failed", "draft", "untrusted-key", "unattested-image",
         "hub-silent", "release-changes-workflows", "release-changes-rollout", "stale-image"],
)
def test_a_deploy_that_cannot_finish_refuses_before_changing_anything(knobs, words):
    report, platform = run_deploy(**knobs)

    assert report["status"] == "refused"
    assert words in report["detail"]
    assert "merge" not in platform.calls
    assert "push tag" not in platform.calls
    assert not platform.published
    assert platform.hub_running == PREVIOUS


def test_a_tag_that_already_exists_on_another_commit_stops_the_deploy():
    report, platform = run_deploy(remote_tags={TAG: "c" * 40})

    assert report["status"] == "failed"
    assert "already exists" in report["detail"]
    assert not platform.published and "hub ok" not in platform.calls


# Retries ---------------------------------------------------------------------------------------


def test_a_failing_api_call_is_retried():
    report, _ = run_deploy(find_failures=2)

    assert report["status"] == "ok", report["detail"]


def test_a_merge_that_reports_an_error_but_merged_carries_on():
    report, _ = run_deploy(merge_raises=True)

    assert report["status"] == "ok", report["detail"]


def test_a_failed_release_job_is_rerun_once():
    report, platform = run_deploy(release_conclusions=["failure", "success"])

    assert report["status"] == "ok", report["detail"]
    assert report["desktop"]["reran"] is True
    assert platform.calls.count("rerun release.yml") == 1


def test_a_dropped_hub_connection_asks_for_the_same_rollout_again():
    report, platform = run_deploy(hub_drops=2)

    assert report["status"] == "ok", report["detail"]
    assert platform.calls.count("hub connection dropped") == 2
    # The same request id each time: the hub hands back that rollout instead of starting another.
    assert len(platform.hub_requests) == 3 and len(set(platform.hub_requests)) == 1


def test_github_still_showing_the_failed_attempt_after_a_rerun_is_not_a_second_failure():
    report, platform = run_deploy(release_conclusions=["failure", "success"], stale_after_rerun=True)

    assert report["status"] == "ok", report["detail"]
    assert platform.calls.count("rerun release.yml") == 1


def test_an_approval_github_no_longer_waits_for_is_not_a_failure():
    report, _ = run_deploy(approve_conflict=True)

    assert report["status"] == "ok", report["detail"]


def test_a_tag_left_by_a_run_that_stopped_before_the_push_does_not_block_the_next():
    report, platform = run_deploy(stale_local_tag=True)

    assert report["status"] == "ok", report["detail"]
    assert platform.remote_tags[TAG] == MERGE


def test_the_merge_is_of_the_commit_whose_checks_passed_and_keys_come_from_before_it():
    report, platform = run_deploy()

    assert report["status"] == "ok", report["detail"]
    assert platform.merged_head == HEAD
    # The release's own commit cannot add the key its tag is signed with.
    assert f"{MERGE}^1" in platform.signers_revs
    assert MERGE not in platform.signers_revs


# Failures after something changed --------------------------------------------------------------


def test_a_release_that_fails_twice_puts_the_hub_back_and_publishes_nothing():
    report, platform = run_deploy(release_conclusions=["failure", "failure"])

    assert report["status"] == "failed"
    assert not platform.published
    assert platform.calls.count("rerun release.yml") == 1
    assert f"hub restore {PREVIOUS[:13]}" in platform.calls
    assert platform.hub_running == PREVIOUS
    assert report["hub"]["digest"] == PREVIOUS and report["hub"]["restored"] == "restored"
    assert "desktop" in report["detail"]


def test_a_hub_that_rolled_itself_back_means_nothing_is_published():
    report, platform = run_deploy(hub_outcome="unhealthy")

    assert report["status"] == "failed"
    assert not platform.published
    assert platform.hub_running == PREVIOUS
    # The rollout script already put the previous image back; the deploy does not do it twice.
    assert not any(call.startswith("hub restore") for call in platform.calls)
    assert "hub" in report["detail"]


def test_only_the_push_of_the_release_commit_is_approved():
    report, platform = run_deploy(run_commit="d" * 40)

    assert report["status"] == "failed"
    assert not any(call.startswith("approve") for call in platform.calls)
    assert not platform.published


# Resume ----------------------------------------------------------------------------------------


def test_running_deploy_again_finishes_what_is_left():
    report, platform = run_deploy(pr_state="MERGED", remote_tags={TAG: MERGE}, hub_running=DIGEST, runs_done=True)

    assert report["status"] == "ok", report["detail"]
    assert platform.published
    assert "merge" not in platform.calls
    assert not any(call.startswith("sign") for call in platform.calls)
    assert "hub already" in platform.calls


def test_a_resumed_deploy_can_still_put_the_hub_back():
    # The first run moved the hub and stopped; the hub remembers what it replaced.
    report, platform = run_deploy(pr_state="MERGED", remote_tags={TAG: MERGE}, hub_running=DIGEST,
                                  recorded_previous=PREVIOUS, release_conclusions=["failure", "failure"])

    assert report["status"] == "failed"
    assert not platform.published
    assert f"hub restore {PREVIOUS[:13]}" in platform.calls
    assert platform.hub_running == PREVIOUS


# Pieces ----------------------------------------------------------------------------------------


def test_the_hubs_answer_is_read_from_its_last_json_line():
    out = 'rollout: switching\n' + json.dumps({"status": "ok", "running": DIGEST, "health": "ok"}) + "\n"
    assert rd.parse_rollout(out, 0) == {"status": "ok", "running": DIGEST, "health": "ok", "exit": 0}
    assert rd.parse_rollout("ssh: connect timed out\n", 255)["status"] == "no_result"


def test_the_compose_file_must_pin_exactly_one_candidate():
    text = f"a: {PIN}\nb: {PIN}\n"
    assert rd.compose_pin(text, VERSION) == (f"{VERSION}-rc.7", DIGEST)
    other = PIN.replace("rc.7", "rc.8")
    with pytest.raises(rd.Refused):
        rd.compose_pin(f"a: {PIN}\nb: {other}\n", VERSION)
    with pytest.raises(rd.Refused):
        rd.compose_pin("image: ghcr.io/kamol-nazarov/myburnrate-hub:0.9.1\n", VERSION)


def test_check_states_from_github_are_sorted_into_pending_and_failing():
    pr = rd.pull_request_from({
        "number": 5, "state": "OPEN", "isDraft": False, "mergeStateStatus": "BLOCKED", "headRefOid": HEAD,
        "mergeCommit": None,
        "statusCheckRollup": [
            {"name": "a", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "b", "status": "IN_PROGRESS", "conclusion": ""},
            {"name": "c", "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "d", "status": "COMPLETED", "conclusion": "SKIPPED"},
        ],
    })
    assert (pr.pending, pr.failing) == (["b"], ["c"])


def test_the_hub_gets_the_script_byte_for_byte_and_runs_it_from_a_file():
    seen = {}

    def runner(args, *, stdin=None, timeout=180, cwd=None):
        seen.update(args=args, stdin=stdin, timeout=timeout)
        return json.dumps({"status": "ok", "running": DIGEST, "health": "ok"}) + "\n"

    platform = rd.Platform(repo="owner/repo", hub_host="hub", runner=runner)
    result = platform.hub("rollout", TAG, MERGE, DIGEST, "0123abcd", timeout=960)

    assert result["status"] == "ok"
    # Bytes with LF only: Windows text mode would send CRLF, which bash on the hub refuses.
    assert isinstance(seen["stdin"], bytes) and b"\r" not in seen["stdin"]
    assert seen["stdin"] == rd.ROLLOUT_SCRIPT.read_bytes().replace(b"\r\n", b"\n")
    assert "ServerAliveInterval=15" in seen["args"] and seen["timeout"] == 960
    remote = seen["args"][-1]
    assert remote.startswith("sudo bash -c ") and "mktemp" in remote
    assert remote.endswith(f" rollout.sh rollout {TAG} {MERGE} {DIGEST} 0123abcd")


def test_the_docker_rehearsal_runs_the_script_the_way_the_release_does():
    rehearsal = (ROOT / "tests_spend" / "test_hub_rollout_docker.py").read_text(encoding="utf-8")

    assert f"REMOTE_RUNNER = {rd.REMOTE_RUNNER!r}" in rehearsal


def test_commands_get_their_input_byte_for_byte():
    echo = [sys.executable, "-c", "import sys; sys.stdout.write(repr(sys.stdin.buffer.read()))"]

    assert rd.run_command(echo, stdin=b"set -u\nexit 0\n") == repr(b"set -u\nexit 0\n")


def test_the_merge_names_the_head_commit_and_image_sources_are_read_from_attestations():
    calls = []
    attestations = [{"verificationResult": {"signature": {"certificate": {"sourceRepositoryDigest": "c" * 40}}}},
                    {"verificationResult": {"signature": {"certificate": {"sourceRepositoryDigest": "d" * 40}}}}]

    def runner(args, **_kwargs):
        calls.append(args)
        return json.dumps(attestations) if args[:2] == ["gh", "attestation"] else ""

    platform = rd.Platform(repo="owner/repo", hub_host="hub", runner=runner)
    platform.merge(42, HEAD)
    assert platform.verify_image(DIGEST) == {"c" * 40, "d" * 40}

    assert calls[0][-2:] == ["--match-head-commit", HEAD]
    assert calls[1][-2:] == ["--format", "json"]


def test_the_command_line_exit_code_follows_the_result(monkeypatch, capsys):
    monkeypatch.setattr(rd, "deploy", lambda *_a, **_k: {"status": "refused", "detail": "x"})
    assert rd.main(["deploy", "--version", VERSION, "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "refused"
    monkeypatch.setattr(rd, "deploy", lambda *_a, **_k: {"status": "ok", "detail": "y"})
    assert rd.main(["deploy", "--version", VERSION, "--json"]) == 0
    with pytest.raises(SystemExit):
        rd.main(["deploy", "--version", "next", "--json"])
