"""Claude Code workflow sub-agent usage is collected (audit finding T1a-2).

Claude Code writes these files under ``<config dir>/projects``::

    <project>/<session>.jsonl                                       main session
    <project>/<session>/subagents/agent-*.jsonl                     ordinary sub-agent
    <project>/<session>/subagents/workflows/<run>/agent-*.jsonl     workflow sub-agent
    <project>/<session>/subagents/workflows/<run>/agent-*.meta.json
    <project>/<session>/subagents/workflows/<run>/journal.jsonl     the run's own log
    <project>/<session>/workflows/scripts/*.js                      workflow scripts

0.6.20 skipped every folder named ``workflows`` at any depth, so the workflow
sub-agent transcripts were never read while each pass still reported success.
Everything here is a synthetic tree under ``tmp_path``.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

from spend_app import claude_session_lanes
from spend_app.adapters import claude_local, file_cache
from spend_app.connection_paths import adapter_files, approved, transcript_patterns
from spend_app.db import connect
from spend_app.pricing import PricingEngine

ROOT = Path(__file__).resolve().parents[1]
SID = "11111111-2222-4333-8444-555555555555"
RUN = "wf_demo-001"
# The list 0.6.20 shipped, for the test that replays its behaviour.
SKIP_DIRS_0_6_20 = frozenset(
    {
        "tool-results",
        "memory",
        "workflows",
        "session-env",
        "todos",
        "file-history",
        "debug",
        "shell-snapshots",
        "paste-cache",
        "cache",
    }
)
BOTH_SCANS = pytest.mark.parametrize(
    "confined", [False, True], ids=["glob", "approved-folder"]
)


def _usage_line(number: int) -> str:
    """One assistant record: 1,000 input and 500 output tokens."""
    usage = {
        "input_tokens": 1000,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "output_tokens": 500,
    }
    record = {
        "type": "assistant",
        "timestamp": f"2026-12-06T10:0{number}:00Z",
        "sessionId": SID,
        "requestId": f"req_{number:04d}",
        "uuid": f"00000000-0000-4000-8000-00000000000{number}",
        "cwd": "C:\\work\\northwind",
        "message": {
            "id": f"msg_{number:04d}",
            "model": "claude-haiku-5-5",
            "stop_reason": "end_turn",
            "usage": usage,
        },
    }
    return json.dumps(record) + "\n"


class Tree:
    """One main session, one ordinary sub-agent and two workflow sub-agents."""

    def __init__(self, home: Path, database: Path) -> None:
        self.database = database
        self.pricing = PricingEngine.load(ROOT / "pricing")
        self.config_dir = home / ".claude"
        self.projects = self.config_dir / "projects"
        self.project = self.projects / "C--work-northwind"
        self.session_dir = self.project / SID
        self.subagents = self.session_dir / "subagents"
        self.run_dir = self.subagents / "workflows" / RUN
        self.transcripts = {
            "main session": self.project / f"{SID}.jsonl",
            "ordinary sub-agent": self.subagents / "agent-a0000000000000001.jsonl",
            "workflow sub-agent 1": self.run_dir / "agent-b0000000000000001.jsonl",
            "workflow sub-agent 2": self.run_dir / "agent-b0000000000000002.jsonl",
        }
        for number, path in enumerate(self.transcripts.values(), 1):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(_usage_line(number), encoding="utf-8")

    @property
    def glob(self) -> str:
        return str(self.projects / "**" / "*.jsonl")

    def add_run_bookkeeping(self) -> None:
        """The files Claude Code keeps around workflow transcripts that are not transcripts."""
        # What a real journal holds is not part of the layout, so nothing may depend
        # on it. Read as a transcript, this one would add a fifth event and a
        # partial-source issue.
        journal = self.run_dir / "journal.jsonl"
        journal.write_text(_usage_line(9) + "{not json\n[1, 2]\n", encoding="utf-8")
        meta = self.run_dir / "agent-b0000000000000001.meta.json"
        meta.write_text(json.dumps({"agentType": "workflow"}), encoding="utf-8")
        script = self.session_dir / "workflows" / "scripts" / "demo.js"
        script.parent.mkdir(parents=True)
        script.write_text("export default async function run() {}\n", encoding="utf-8")

    @contextmanager
    def scan(self, confined: bool):
        """A plain glob, or the walk confined to a saved (approved) Claude folder."""
        if not confined:
            yield
            return
        patterns = transcript_patterns("claude_local", self.config_dir)
        with approved(str(self.config_dir), patterns=patterns):
            yield

    def below_projects(self, path: Path | str) -> str:
        return Path(path).relative_to(self.projects).as_posix()

    def listed(self, *, confined: bool) -> set[str]:
        """What the collector enumerates, as POSIX paths below the projects folder."""
        with self.scan(confined):
            found = adapter_files(self.glob, skip_dirs=claude_local._CLAUDE_SKIP_DIRS)
        return {self.below_projects(name) for name in found}

    def ingest(self, *, confined: bool = False) -> dict:
        with self.scan(confined):
            return claude_local.ingest(
                database_path=self.database,
                pricing=self.pricing,
                session_glob=self.glob,
            )

    def stored(self) -> tuple[int, int]:
        """(events, input + output tokens) stored for the Claude collector."""
        with connect(self.database) as connection:
            events, tokens = connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(input_tokens + output_tokens), 0) "
                "FROM usage_events WHERE source='claude_local'"
            ).fetchone()
            unpriced = connection.execute(
                "SELECT COUNT(*) FROM unpriced_usage_events WHERE source='claude_local'"
            ).fetchone()[0]
        assert unpriced == 0
        return events, tokens


def _health(result: dict) -> tuple[str, list, int]:
    return result["status"], result["issues"], result["quarantined"]


def _work(result: dict) -> tuple[int, int, int]:
    """(files read, files skipped as unchanged, events written) of one pass."""
    return result["files"], result["filesSkippedUnchanged"], result["eventsWritten"]


def _cold() -> None:
    claude_local.reset_file_cache()
    claude_session_lanes.reset_cache()


def _new_process() -> None:
    """Nothing in memory; the record of read files comes back from the database."""
    claude_local.clear_cache()
    file_cache.clear_cache()
    claude_session_lanes.reset_cache()


@pytest.fixture
def tree(tmp_path: Path, isolated_home: Path) -> Tree:
    _cold()
    yield Tree(isolated_home.resolve(), tmp_path.resolve() / "spend.db")
    _cold()


@BOTH_SCANS
def test_one_pass_stores_main_subagent_and_workflow_usage(
    tree: Tree, confined: bool
) -> None:
    result = tree.ingest(confined=confined)

    assert _health(result) == ("success", [], 0)
    assert _work(result) == (4, 0, 4)
    assert tree.stored() == (4, 6_000)


@BOTH_SCANS
def test_every_transcript_in_the_layout_is_enumerated(
    tree: Tree, confined: bool
) -> None:
    # The skip list is applied by bare folder name at any depth, so no name on it
    # may appear anywhere on the path of a transcript.
    decoys = [
        tree.session_dir / "tool-results" / "toolu_01.jsonl",
        tree.project / "memory" / "notes.jsonl",
    ]
    for decoy in decoys:
        decoy.parent.mkdir(parents=True)
        decoy.write_text(_usage_line(9), encoding="utf-8")

    listed = tree.listed(confined=confined)

    assert {tree.below_projects(path) for path in tree.transcripts.values()} <= listed
    # Folders that never hold transcripts are still not walked.
    assert not {tree.below_projects(decoy) for decoy in decoys} & listed


@BOTH_SCANS
def test_workflow_run_bookkeeping_files_add_no_events_and_no_issue(
    tree: Tree, confined: bool
) -> None:
    tree.add_run_bookkeeping()

    result = tree.ingest(confined=confined)

    assert _health(result) == ("success", [], 0)
    assert _work(result) == (4, 0, 4)
    assert tree.stored() == (4, 6_000)

    again = tree.ingest(confined=confined)
    assert _health(again) == ("success", [], 0)
    assert _work(again) == (0, 4, 0)
    assert tree.stored() == (4, 6_000)


def test_bookkeeping_files_that_appear_later_change_nothing(tree: Tree) -> None:
    assert _work(tree.ingest()) == (4, 0, 4)

    tree.add_run_bookkeeping()
    result = tree.ingest()

    assert _health(result) == ("success", [], 0)
    assert _work(result) == (0, 4, 0)
    assert tree.stored() == (4, 6_000)


def test_second_pass_stores_nothing_new(tree: Tree) -> None:
    assert _work(tree.ingest()) == (4, 0, 4)

    second = tree.ingest()
    assert _health(second) == ("success", [], 0)
    assert _work(second) == (0, 4, 0)
    assert tree.stored() == (4, 6_000)

    # Even with no record of the files at all, a full re-read lands on the same rows.
    claude_local.reset_file_cache()
    third = tree.ingest()
    assert _health(third) == ("success", [], 0)
    assert _work(third) == (4, 0, 0)
    assert tree.stored() == (4, 6_000)


def test_usage_skipped_by_0_6_20_is_stored_once_the_folder_is_read(
    tree: Tree, monkeypatch
) -> None:
    # The workflow ran, and its transcripts were last written, before either pass.
    written = datetime(2026, 12, 6, 10, 5, tzinfo=UTC).timestamp()
    for path in tree.transcripts.values():
        os.utime(path, (written, written))
    before = {path: path.stat().st_mtime_ns for path in tree.transcripts.values()}

    with monkeypatch.context() as shipped:
        shipped.setattr(claude_local, "_CLAUDE_SKIP_DIRS", SKIP_DIRS_0_6_20)
        missed = tree.ingest()
    # 0.6.20: half of the usage is missing and the pass still looks healthy.
    assert _health(missed) == ("success", [], 0)
    assert _work(missed) == (2, 0, 2)
    assert tree.stored() == (2, 3_000)

    _new_process()  # the upgrade restarts the app
    caught_up = tree.ingest()

    # Only the two workflow transcripts are new to the collector; the others stay cached.
    assert _health(caught_up) == ("success", [], 0)
    assert _work(caught_up) == (2, 2, 2)
    assert tree.stored() == (4, 6_000)
    # Nothing touched the transcripts in between: no "changed since the last pass"
    # rule keeps an old file out.
    after = {path: path.stat().st_mtime_ns for path in tree.transcripts.values()}
    assert after == before

    assert _work(tree.ingest()) == (0, 4, 0)
    assert tree.stored() == (4, 6_000)
