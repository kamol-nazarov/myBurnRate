"""The Claude folder scan: unchanged passes stay cheap without missing files.

The scanner reuses a folder listing only while the folder's own marker (mtime,
file id, creation time, size) is unchanged, always fresh-stats every known
transcript, and fully relists every folder at least every five minutes. These
tests replay the ways a transcript tree changes between passes.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from spend_app import claude_session_lanes
from spend_app.adapters import claude_local, file_cache
from spend_app.db import connect
from spend_app.pricing import PricingEngine

ROOT = Path(__file__).resolve().parents[1]
SID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
OTHER = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"


def _record(message: str, second: int, *, tokens: int = 1_000) -> dict:
    return {
        "type": "assistant",
        "timestamp": f"2026-12-06T10:00:{second:02d}Z",
        "sessionId": SID,
        "requestId": f"req-{message}",
        "uuid": f"uuid-{message}",
        "cwd": "C:\\work\\demo",
        "message": {
            "id": message,
            "model": "claude-haiku-5-5",
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": tokens,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "output_tokens": 25,
            },
        },
    }


def _write(path: Path, *records: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for record in records:
            stream.write(json.dumps(record) + "\n")
    return path


class Workspace:
    def __init__(self, tmp_path: Path, home: Path) -> None:
        self.projects = home / ".claude" / "projects"
        self.projects.mkdir(parents=True, exist_ok=True)
        self.database = tmp_path / "spend.db"
        self.pricing = PricingEngine.load(ROOT / "pricing")

    @property
    def glob(self) -> str:
        return str(self.projects / "**" / "*.jsonl")

    def run(self, *, glob: str | None = None) -> dict:
        return claude_local.ingest(
            database_path=self.database,
            pricing=self.pricing,
            session_glob=glob or self.glob,
        )

    def file(self, relative: str, *records: dict) -> Path:
        return _write(self.projects / relative, *records)

    def rows(self, table: str = "usage_events") -> list[dict]:
        with connect(self.database) as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT raw_id, tool_key, session_id, project, model_key, input_tokens, output_tokens "
                    f"FROM {table} WHERE source='claude_local' ORDER BY raw_id"
                )
            ]


def _reset() -> None:
    claude_local.reset_file_cache()
    claude_session_lanes.reset_cache()


@pytest.fixture
def workspace(tmp_path: Path, isolated_home: Path):
    _reset()
    yield Workspace(tmp_path, isolated_home.resolve())
    _reset()


def _count_lists(monkeypatch, directory: Path) -> list[str]:
    calls: list[str] = []
    real_open = claude_local._open_scandir
    target = os.path.normcase(str(directory))

    def counting(path):
        calls.append(os.path.normcase(str(path)))
        return real_open(path)

    monkeypatch.setattr(claude_local, "_open_scandir", counting)
    return calls, target


def test_first_pass_and_a_restart_after_it_read_every_file_once(
    workspace: Workspace,
) -> None:
    workspace.file("a/one.jsonl", _record("one", 1))
    workspace.file("b/two.jsonl", _record("two", 2))

    first = workspace.run()
    assert (first["files"], first["filesSkippedUnchanged"], first["eventsWritten"]) == (
        2,
        0,
        2,
    )

    # A new process: memory is gone, the record of read files comes back from the database.
    claude_local.clear_cache(workspace.database)
    file_cache.clear_cache(workspace.database)
    claude_session_lanes.reset_cache()
    second = workspace.run()
    assert (
        second["files"],
        second["filesSkippedUnchanged"],
        second["eventsWritten"],
    ) == (0, 2, 0)
    assert len(workspace.rows()) == 2


def test_append_to_an_open_file_is_picked_up_when_the_listing_size_is_stale(
    workspace: Workspace,
) -> None:
    path = workspace.file(f"proj/{SID}.jsonl", _record("one", 1))
    first = workspace.run()
    assert first["eventsWritten"] == 1

    # The file is held open by another writer, like Claude Code's own process.
    handle = open(path, "ab", buffering=0)  # noqa: SIM115 -- closed in finally below
    try:
        handle.write((json.dumps(_record("two", 2)) + "\n").encode("utf-8"))
        handle.flush()
        if os.name == "nt":
            # The trap: the directory listing's cached size still names the old length.
            with os.scandir(path.parent) as listing:
                entry = next(item for item in listing if item.name == path.name)
            assert entry.stat(follow_symlinks=False).st_size < os.stat(path).st_size
        second = workspace.run()
    finally:
        handle.close()

    assert second["files"] == 1
    assert second["eventsWritten"] == 1
    assert len(workspace.rows()) == 2


def test_new_file_in_an_existing_folder_is_found(
    workspace: Workspace, monkeypatch
) -> None:
    # The folder mtime, not the two-second settle guard, must be what finds it.
    monkeypatch.setattr(claude_local, "_SCAN_HOT_NS", 0)
    workspace.file(f"proj/{SID}.jsonl", _record("one", 1))
    assert workspace.run()["eventsWritten"] == 1

    workspace.file(f"proj/{OTHER}.jsonl", _record("two", 2))
    second = workspace.run()

    assert (
        second["files"],
        second["filesSkippedUnchanged"],
        second["eventsWritten"],
    ) == (1, 1, 1)
    assert len(workspace.rows()) == 2


def test_new_project_folder_is_found(workspace: Workspace, monkeypatch) -> None:
    monkeypatch.setattr(claude_local, "_SCAN_HOT_NS", 0)
    workspace.file(f"one/{SID}.jsonl", _record("one", 1))
    assert workspace.run()["eventsWritten"] == 1

    workspace.file(f"two/{SID}.jsonl", _record("two", 2))
    second = workspace.run()

    assert (
        second["files"],
        second["filesSkippedUnchanged"],
        second["eventsWritten"],
    ) == (1, 1, 1)


def test_new_workflow_subagent_file_is_found_and_the_journal_is_ignored(
    workspace: Workspace, monkeypatch
) -> None:
    monkeypatch.setattr(claude_local, "_SCAN_HOT_NS", 0)
    run = f"proj/{SID}/subagents/workflows/run-1"
    workspace.file(f"proj/{SID}.jsonl", _record("main", 1))
    workspace.file(f"{run}/agent-a.jsonl", _record("agent-a", 2))
    first = workspace.run()
    assert first["eventsWritten"] == 2

    workspace.file(f"{run}/agent-b.jsonl", _record("agent-b", 3))
    workspace.file(
        f"{run}/journal.jsonl", _record("journal", 4), _record("journal-two", 5)
    )
    second = workspace.run()

    assert (
        second["files"],
        second["filesSkippedUnchanged"],
        second["eventsWritten"],
    ) == (1, 2, 1)
    assert len(workspace.rows()) == 3


def test_deleted_file_leaves_the_scan_and_keeps_its_rows(
    workspace: Workspace, monkeypatch
) -> None:
    monkeypatch.setattr(claude_local, "_SCAN_HOT_NS", 0)
    deleted = workspace.file(f"proj/{SID}.jsonl", _record("one", 1))
    workspace.file(f"proj/{OTHER}.jsonl", _record("two", 2))
    assert workspace.run()["eventsWritten"] == 2

    deleted.unlink()
    second = workspace.run()

    assert (
        second["files"],
        second["filesSkippedUnchanged"],
        second["eventsWritten"],
    ) == (0, 1, 0)
    assert (
        len(workspace.rows()) == 2
    )  # stored usage is never removed by a transcript delete


def test_truncated_and_rewritten_file_is_reparsed(workspace: Workspace) -> None:
    path = workspace.file(f"proj/{SID}.jsonl", _record("one", 1), _record("two", 2))
    assert workspace.run()["eventsWritten"] == 2

    path.write_text(json.dumps(_record("three", 3)) + "\n", encoding="utf-8")
    rewritten = workspace.run()
    assert (rewritten["files"], rewritten["eventsWritten"]) == (1, 1)
    assert len(workspace.rows()) == 3

    # Truncating to fewer bytes with an already-known record reparses but writes nothing new.
    path.write_text(json.dumps(_record("one", 1)) + "\n", encoding="utf-8")
    truncated = workspace.run()
    assert (truncated["files"], truncated["eventsWritten"]) == (1, 0)
    assert len(workspace.rows()) == 3


def test_five_minute_relist_bounds_a_stale_directory_mtime(
    workspace: Workspace, monkeypatch
) -> None:
    monkeypatch.setattr(claude_local, "_SCAN_HOT_NS", 0)
    project = workspace.projects / "proj"
    workspace.file("proj/a.jsonl", _record("one", 1))
    assert workspace.run()["eventsWritten"] == 1

    # Simulate a volume or sync client that did not move the folder's mtime.
    real_marker = claude_local._directory_marker
    target = os.path.normcase(str(project))
    stale_marker = real_marker(str(project), root=False)

    def frozen_marker(directory, *, root):
        if os.path.normcase(str(directory)) == target:
            return stale_marker
        return real_marker(directory, root=root)

    monkeypatch.setattr(claude_local, "_directory_marker", frozen_marker)
    calls, _ = _count_lists(monkeypatch, project)
    workspace.file("proj/b.jsonl", _record("two", 2))

    # Inside the relist window the hidden new file stays unseen (the shortcut).
    monkeypatch.setattr(claude_local, "_SCAN_FULL_RELIST_SECONDS", 3600.0)
    inside = workspace.run()
    assert target not in calls
    assert inside["eventsWritten"] == 0

    # At the five-minute bound the folder is relisted and the file appears.
    monkeypatch.setattr(claude_local, "_SCAN_FULL_RELIST_SECONDS", 0.0)
    after = workspace.run()
    assert target in calls
    assert after["eventsWritten"] == 1


def test_two_second_guard_rechecks_a_just_changed_folder(
    workspace: Workspace, monkeypatch
) -> None:
    now = time.time_ns()
    assert claude_local._scan_hot(now - 1_900_000_000, now)
    assert not claude_local._scan_hot(now - 2_100_000_000, now)
    assert claude_local._scan_hot(now + 1_900_000_000, now)

    project = workspace.projects / "proj"
    workspace.file("proj/a.jsonl", _record("one", 1))
    calls, target = _count_lists(monkeypatch, project)
    workspace.run()
    assert calls.count(target) == 1  # the first pass lists the new folder
    workspace.run()
    assert calls.count(target) == 2  # within the settle window it is listed again


def test_clear_cache_keeps_restart_behaviour_and_reset_reparses(
    workspace: Workspace,
) -> None:
    workspace.file("proj/a.jsonl", _record("one", 1))
    assert workspace.run()["eventsWritten"] == 1

    # Clearing memory alone re-reads the file (the persisted record is not re-warmed yet).
    claude_local.clear_cache(workspace.database)
    memoryless = workspace.run()
    assert (
        memoryless["files"],
        memoryless["filesSkippedUnchanged"],
        memoryless["eventsWritten"],
    ) == (1, 0, 0)

    # A process restart reloads the persisted signature: nothing is re-read.
    file_cache.clear_cache(workspace.database)
    restarted = workspace.run()
    assert (
        restarted["files"],
        restarted["filesSkippedUnchanged"],
        restarted["eventsWritten"],
    ) == (0, 1, 0)

    # A cache reset deletes the record too: every file is parsed again, idempotently.
    claude_local.reset_file_cache()
    rebuilt = workspace.run()
    assert (
        rebuilt["files"],
        rebuilt["filesSkippedUnchanged"],
        rebuilt["eventsWritten"],
    ) == (1, 0, 0)
    assert len(workspace.rows()) == 1


def test_lane_change_rebuilds_the_file_key_map(
    workspace: Workspace, monkeypatch
) -> None:
    workspace.file(f"proj/{SID}.jsonl", _record("one", 1))
    assert workspace.run()["eventsWritten"] == 1
    assert {row["tool_key"] for row in workspace.rows()} == {"claude-code"}

    monkeypatch.setattr(
        claude_session_lanes, "session_lanes", lambda database: {SID: "claude-work"}
    )
    moved = workspace.run()
    assert moved["files"] == 1
    assert {row["tool_key"] for row in workspace.rows()} == {"claude-work"}

    settled = workspace.run()
    assert (settled["files"], settled["eventsWritten"]) == (0, 0)


def test_changed_session_glob_has_its_own_scan(
    workspace: Workspace, tmp_path: Path
) -> None:
    other = tmp_path / "other-projects"
    _write(other / "x.jsonl", _record("one", 1))
    workspace.file("proj/y.jsonl", _record("two", 2))
    assert workspace.run()["eventsWritten"] == 1

    second = workspace.run(glob=str(other / "**" / "*.jsonl"))

    assert second["eventsWritten"] == 1
    assert len(workspace.rows()) == 2


def test_junction_inside_the_tree_is_not_entered(
    workspace: Workspace, tmp_path: Path
) -> None:
    from tests_spend.conftest import make_junction

    outside = tmp_path / "outside"
    outside.mkdir()
    _write(outside / "hidden.jsonl", _record("one", 1))
    workspace.file("real/visible.jsonl", _record("two", 2))
    make_junction(outside, workspace.projects / "linked")

    result = workspace.run()

    assert result["eventsWritten"] == 1
    assert len(workspace.rows()) == 1
