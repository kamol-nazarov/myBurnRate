"""Folder scans skip what cannot be read; the Codex weekly meter survives a large tree.

0.6.20 audit findings T1b-2 and T4a-2.

T1b-2: one sub-folder that could not be listed failed the whole pass of a source, so
nothing from the readable folders was collected either.

T4a-2: the Codex weekly meter listed the whole sessions tree against a cap of 5,000
entries and reported "unavailable" for good once the tree outgrew it.

Everything here is a synthetic tree under ``tmp_path``. A folder is made unreadable
by failing the scan's own directory-open call, which behaves the same on Windows,
macOS and Linux; one test uses real permission bits where the platform has them.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest

from spend_app import claude_session_lanes, codex_quota, limits
from spend_app import connection_paths as paths
from spend_app.adapters import claude_local, codex_local, muse_local
from spend_app.connection_paths import Inspector, LocationError, approved
from spend_app.db import connect
from spend_app.pricing import PricingEngine
from spend_app.providers import REGISTRY

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
FOLDERS = ("alpha", "beta", "gamma")
# What a scan of the three folders returns when ``beta`` is skipped.
WITHOUT_BETA = [
    "alpha/session-1.jsonl",
    "alpha/session-2.jsonl",
    "gamma/session-1.jsonl",
    "gamma/session-2.jsonl",
]


def _denied() -> PermissionError:
    return PermissionError(errno.EACCES, "Permission denied")


class _Listing:
    """A finished directory listing, usable where an ``os.scandir`` result is."""

    def __init__(self, entries: list) -> None:
        self._entries = entries

    def __enter__(self):
        return iter(self._entries)

    def __exit__(self, *_exc) -> None:
        return None


def _patch_listing(
    monkeypatch, *, failing: dict | None = None, highest_name_first: bool = False
) -> None:
    """Fail the scan's directory-open call for some folders, or fix its listing order.

    ``highest_name_first`` hands over every folder's entries in descending name
    order. The scan visits the folder it was handed last, so left to itself it
    would then walk dated folders oldest first on every filesystem.
    """
    real_open = paths._open_scandir
    errors = {
        os.path.normcase(str(folder)): error
        for folder, error in (failing or {}).items()
    }

    def open_scandir(directory):
        error = errors.get(os.path.normcase(str(directory)))
        if error is not None:
            raise error
        if not highest_name_first:
            return real_open(directory)
        with real_open(directory) as entries:
            listed = sorted(entries, key=lambda entry: entry.name, reverse=True)
        return _Listing(listed)

    monkeypatch.setattr(paths, "_open_scandir", open_scandir)


def _three_folders(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "sessions"
    for folder in FOLDERS:
        for number in (1, 2):
            path = root / folder / f"session-{number}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n", encoding="utf-8")
    return root


def _names(entries) -> list[str]:
    return sorted(f"{path.parent.name}/{path.name}" for path, _info in entries)


# ---------------------------------------------------------------------------
# The scan: spend_app.connection_paths.source_file_entries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "kinds"),
    [
        (PermissionError(errno.EACCES, "Permission denied"), ["permission_denied"]),
        (OSError(errno.EIO, "Input/output error"), ["unavailable"]),
        # Deleted after its parent was listed: nothing was left there to miss.
        (FileNotFoundError(errno.ENOENT, "No such file or directory"), []),
        (NotADirectoryError(errno.ENOTDIR, "Not a directory"), []),
    ],
    ids=["permission-denied", "io-error", "deleted", "replaced-by-a-file"],
)
def test_scan_skips_a_folder_it_cannot_list_and_names_the_kind(
    tmp_path: Path, monkeypatch, error: OSError, kinds: list[str]
) -> None:
    root = _three_folders(tmp_path)
    _patch_listing(monkeypatch, failing={root / "beta": error})
    noted: list[str] = []

    found = _names(paths.source_file_entries(root, "**/*.jsonl", unreadable=noted))

    assert found == WITHOUT_BETA
    assert noted == kinds


def test_scan_without_a_place_to_report_still_fails_on_an_unreadable_folder(
    tmp_path: Path, monkeypatch
) -> None:
    # A caller that cannot report a skipped folder must not lose one silently.
    root = _three_folders(tmp_path)
    _patch_listing(monkeypatch, failing={root / "beta": _denied()})

    with pytest.raises(PermissionError):
        list(paths.source_files(root, "**/*.jsonl"))


def test_scan_still_fails_when_the_root_itself_cannot_be_listed(
    tmp_path: Path, monkeypatch
) -> None:
    root = _three_folders(tmp_path)
    _patch_listing(monkeypatch, failing={root: _denied()})
    noted: list[str] = []

    with pytest.raises(PermissionError):
        list(paths.source_file_entries(root, "**/*.jsonl", unreadable=noted))
    assert noted == []


def test_folder_deleted_during_the_scan_is_skipped_on_every_platform(
    tmp_path: Path,
) -> None:
    # No patching: Windows reports the deleted folder as a path error, macOS and
    # Linux as "no such file". Before the fix the latter failed the whole pass.
    root = tmp_path.resolve() / "sessions"
    for folder in ("alpha", "beta"):
        (root / folder).mkdir(parents=True)
        (root / folder / "session.jsonl").write_text("{}\n", encoding="utf-8")

    scan = paths.source_files(root, "**/*.jsonl")
    first = next(scan)
    # Both folders were listed before the first file came back; one is still to visit.
    shutil.rmtree(root / ("beta" if first.parent.name == "alpha" else "alpha"))

    assert list(scan) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_scan_skips_a_folder_without_read_permission(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root can list any folder")
    root = _three_folders(tmp_path)
    noted: list[str] = []
    (root / "beta").chmod(0)
    try:
        entries = list(paths.source_file_entries(root, "**/*.jsonl", unreadable=noted))
    finally:
        (root / "beta").chmod(0o700)

    assert _names(entries) == WITHOUT_BETA
    assert noted == ["permission_denied"]


def test_reporting_newest_first_scan_still_never_enters_a_link(tmp_path: Path) -> None:
    from tests_spend.conftest import make_junction

    base = tmp_path.resolve()
    root = base / "sessions"
    inside = root / "2026" / "inside.jsonl"
    inside.parent.mkdir(parents=True)
    inside.write_text("{}\n", encoding="utf-8")
    outside = base / "outside"
    outside.mkdir()
    (outside / "elsewhere.jsonl").write_text("{}\n", encoding="utf-8")
    # A junction on Windows, a symlink elsewhere; its name sorts as the newest folder.
    make_junction(outside, root / "2027")
    noted: list[str] = []

    found = [
        path.name
        for path, _info in paths.source_file_entries(
            root, "**/*.jsonl", unreadable=noted, newest_first=True
        )
    ]

    assert found == ["inside.jsonl"]
    assert noted == []


def _dated_tree(tmp_path: Path, days: list[str]) -> Path:
    root = tmp_path.resolve() / "sessions"
    for day in days:
        path = root / day / "rollout.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("{}\n", encoding="utf-8")
    return root


def test_newest_first_scan_walks_dated_folders_from_the_newest(
    tmp_path: Path, monkeypatch
) -> None:
    days = ["2025/11/30", "2026/01/15", "2026/12/05", "2026/12/06"]
    root = _dated_tree(tmp_path, days)
    _patch_listing(monkeypatch, highest_name_first=True)

    walked = [
        path.parent.relative_to(root).as_posix()
        for path, _info in paths.source_file_entries(
            root, "**/*.jsonl", newest_first=True
        )
    ]

    assert walked == sorted(days, reverse=True)


def test_newest_first_scan_reaches_the_newest_folder_before_its_budget_runs_out(
    tmp_path: Path, monkeypatch
) -> None:
    root = _dated_tree(
        tmp_path, ["2025/11/30", "2026/01/15", "2026/12/05", "2026/12/06"]
    )
    _patch_listing(monkeypatch, highest_name_first=True)
    walked: list[str] = []

    # Two years, two months, two days and the newest file make seven entries.
    with pytest.raises(paths.SampleLimit):
        for path, _info in paths.source_file_entries(
            root, "**/*.jsonl", budget=7, newest_first=True
        ):
            walked.append(path.parent.relative_to(root).as_posix())

    assert walked == ["2026/12/06"]


# ---------------------------------------------------------------------------
# The collectors that report a skipped folder: Claude Code, Codex and Muse
# ---------------------------------------------------------------------------


def _claude_session(path: Path, number: int) -> None:
    """One assistant record: 1,000 input and 500 output tokens."""
    record = {
        "type": "assistant",
        "timestamp": f"2026-12-06T10:{number:02d}:00Z",
        "sessionId": path.stem,
        "requestId": f"req_{number:04d}",
        "uuid": f"00000000-0000-4000-8000-{number:012d}",
        "cwd": "C:\\work\\northwind",
        "message": {
            "id": f"msg_{number:04d}",
            "model": "claude-haiku-5-5",
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 1000,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "output_tokens": 500,
            },
        },
    }
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")


def _codex_session(path: Path, number: int) -> None:
    """A supported Codex session with one priced request."""
    stamp = f"2026-12-06T10:{number:02d}"
    rows = [
        {
            "timestamp": f"{stamp}:00Z",
            "type": "session_meta",
            "payload": {
                "id": f"session-{number}",
                "timestamp": f"{stamp}:00Z",
                "cwd": "C:\\work\\northwind",
                "originator": "Codex Desktop",
            },
        },
        {
            "timestamp": f"{stamp}:01Z",
            "type": "turn_context",
            "payload": {"model": "gpt-5.6-sol", "turn_id": f"turn-{number}"},
        },
        {
            "timestamp": f"{stamp}:02Z",
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {
                        "input_tokens": 1000,
                        "cached_input_tokens": 400,
                        "cache_write_input_tokens": 100,
                        "output_tokens": 200,
                        "reasoning_output_tokens": 50,
                        "total_tokens": 1300,
                    }
                },
            },
        },
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")


def _muse_session(path: Path, number: int) -> None:
    """One completed Muse Code turn."""
    record = {
        "recorded_at": 1794355200000000 + number * 1_000_000,
        "payload_type": "runtime.session",
        "stream": {"id": f"sess-{number}"},
        "payload": {
            "event": {
                "id": f"turn-{number}",
                "kind": "model_completed",
                "model": "muse-ember-1.0",
                "cwd": "C:/work/northwind",
                "usage": {
                    "input_tokens": 1500,
                    "cached_tokens": 1000,
                    "cache_read_tokens": 1000,
                    "cache_write_tokens": 0,
                    "output_tokens": 100,
                    "reasoning_tokens": 20,
                },
            }
        },
    }
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")


@dataclass(frozen=True)
class Collector:
    issue_prefix: str
    adapter: ModuleType
    home: str
    sessions: str
    patterns: tuple[str, ...]
    write: Callable[[Path, int], None]


COLLECTORS = [
    Collector(
        "claude",
        claude_local,
        ".claude",
        "projects",
        ("projects/**/*.jsonl", "transcripts/**/*.jsonl"),
        _claude_session,
    ),
    Collector(
        "codex",
        codex_local,
        ".codex",
        "sessions",
        ("sessions/**/*.jsonl", "archived_sessions/**/*.jsonl"),
        _codex_session,
    ),
    Collector(
        "muse", muse_local, ".muse", "sessions", ("sessions/**/*.jsonl",), _muse_session
    ),
]
EACH_COLLECTOR = pytest.mark.parametrize(
    "collector", COLLECTORS, ids=lambda item: item.issue_prefix
)


# ---------------------------------------------------------------------------
# The check that runs before every pass of a connected source
# ---------------------------------------------------------------------------


def _checked_folder(tmp_path: Path, home: str, sessions: str) -> tuple[Path, Path]:
    """A source folder with one readable sub-folder and one that cannot be listed."""
    root = tmp_path.resolve() / home
    (root / sessions / "alpha").mkdir(parents=True)
    blocked = root / sessions / "beta"
    blocked.mkdir()
    return root, blocked


def _check(source: str, root: Path) -> dict:
    return Inspector().inspect(source, str(root), REGISTRY.get(source).connection)


@EACH_COLLECTOR
def test_connection_check_passes_over_a_folder_it_cannot_list(
    tmp_path: Path, monkeypatch, collector: Collector
) -> None:
    root, blocked = _checked_folder(tmp_path, collector.home, collector.sessions)
    collector.write(blocked.parent / "alpha" / "session.jsonl", 1)
    _patch_listing(monkeypatch, failing={blocked: _denied()})

    # With fewer than three files to sample, the check always reaches ``beta``.
    result = _check(collector.adapter.SOURCE, root)

    assert result["state"] == "readable"
    assert result["usableSample"] is True


@EACH_COLLECTOR
def test_connection_check_still_fails_when_nothing_could_be_read(
    tmp_path: Path, monkeypatch, collector: Collector
) -> None:
    root, blocked = _checked_folder(tmp_path, collector.home, collector.sessions)
    _patch_listing(monkeypatch, failing={blocked: _denied()})

    with pytest.raises(LocationError, match="Permission denied"):
        _check(collector.adapter.SOURCE, root)


def test_connection_check_still_fails_for_a_collector_that_cannot_report_the_skip(
    tmp_path: Path, monkeypatch
) -> None:
    # ZCode's collector fails on an unreadable folder, so its check must keep saying so.
    root, blocked = _checked_folder(tmp_path, "zcode-store", "sessions")
    (blocked.parent / "alpha" / "session.jsonl").write_bytes(b"")
    _patch_listing(monkeypatch, failing={blocked: _denied()})

    with pytest.raises(LocationError, match="Permission denied"):
        _check("zcode_local", root)


# ---------------------------------------------------------------------------
# A collection pass
# ---------------------------------------------------------------------------


def _reset_collector_caches() -> None:
    for adapter in (claude_local, codex_local, muse_local):
        adapter.reset_file_cache()
    claude_session_lanes.reset_cache()


@pytest.fixture
def collector_caches(isolated_home: Path):
    _reset_collector_caches()
    yield
    _reset_collector_caches()


def _stored(database: Path, source: str) -> tuple[int, int, tuple[str, str | None]]:
    """(priced events, unpriced events, latest run's status and error) for one source."""
    with connect(database) as connection:
        priced = connection.execute(
            "SELECT COUNT(*) FROM usage_events WHERE source=?", (source,)
        ).fetchone()[0]
        unpriced = connection.execute(
            "SELECT COUNT(*) FROM unpriced_usage_events WHERE source=?", (source,)
        ).fetchone()[0]
        run = connection.execute(
            "SELECT status, error FROM ingest_runs WHERE source=? ORDER BY id DESC LIMIT 1",
            (source,),
        ).fetchone()
    return priced, unpriced, (run["status"], run["error"])


@EACH_COLLECTOR
def test_pass_with_an_unreadable_folder_is_partial_and_keeps_the_other_folders(
    tmp_path: Path, monkeypatch, collector_caches, collector: Collector
) -> None:
    home = tmp_path.resolve() / collector.home
    sessions = home / collector.sessions
    number = 0
    for folder in FOLDERS:
        (sessions / folder).mkdir(parents=True)
        for _ in range(2):
            number += 1
            name = f"{number:08d}-2222-4333-8444-555555555555.jsonl"
            collector.write(sessions / folder / name, number)
    database = tmp_path.resolve() / "spend.db"
    pricing = PricingEngine.load(ROOT / "pricing")
    source = collector.adapter.SOURCE
    issue = f"{collector.issue_prefix}_folder_permission_denied"

    def run_pass() -> dict:
        with approved(str(home), patterns=list(collector.patterns)):
            return collector.adapter.ingest(
                database_path=database,
                pricing=pricing,
                session_glob=str(sessions / "**" / "*.jsonl"),
            )

    with monkeypatch.context() as blocked:
        _patch_listing(blocked, failing={sessions / "beta": _denied()})
        first = run_pass()

    # The four sessions outside ``beta`` are stored, and the pass says what it skipped.
    assert first["status"] == "partial"
    assert first["issues"] == [issue]
    assert first["unpricedModels"] == []
    assert first["files"] == 4
    assert _stored(database, source) == (4, 0, ("partial", issue))

    # Once the folder can be read again, only its two sessions are new.
    second = run_pass()

    assert second["status"] == "success"
    assert second["issues"] == []
    assert (second["files"], second["filesSkippedUnchanged"]) == (2, 4)
    assert _stored(database, source) == (6, 0, ("success", None))


# ---------------------------------------------------------------------------
# The Codex weekly meter: spend_app.limits._codex_limits
# ---------------------------------------------------------------------------


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


@pytest.fixture
def codex_sessions(tmp_path: Path, monkeypatch) -> Path:
    """The sessions folder of a second Codex profile, read at a fixed time."""
    monkeypatch.setattr(limits, "datetime", _Clock)
    monkeypatch.setattr(codex_quota, "datetime", _Clock)
    sessions = tmp_path.resolve() / "codex-2" / "sessions"
    sessions.mkdir(parents=True)
    return sessions


def _reading(path: Path, used_percent: int) -> None:
    """A session file whose last record is a one-minute-old weekly reading."""
    record = {
        "timestamp": (NOW - timedelta(minutes=1)).isoformat(),
        "payload": {
            "rate_limits": {
                "limit_id": "codex",
                "plan_type": "pro",
                "primary": {
                    "window_minutes": 10080,
                    "used_percent": used_percent,
                    "resets_at": int((NOW + timedelta(days=3)).timestamp()),
                },
            }
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")


def _lower_scan_budget(monkeypatch, entries: int) -> None:
    """Run the meter's own scan with a small entry budget, so a small tree is too large."""
    real_scan = paths.source_file_entries

    def scan(root, suffix, budget=100000, **options):
        return real_scan(root, suffix, min(budget, entries), **options)

    monkeypatch.setattr(paths, "source_file_entries", scan)


def _weekly(result: dict) -> list[tuple[str, int]]:
    return [(window["key"], window["usedPct"]) for window in result["windows"]]


def test_codex_meter_reads_the_newest_file_of_a_tree_larger_than_its_scan_budget(
    codex_sessions: Path, monkeypatch
) -> None:
    # 29 entries: five old months of empty sessions, and the newest day's reading.
    for month in range(1, 6):
        for number in range(3):
            old = (
                codex_sessions
                / "2026"
                / f"{month:02d}"
                / "01"
                / f"rollout-{number}.jsonl"
            )
            old.parent.mkdir(parents=True, exist_ok=True)
            old.write_bytes(b"")
    _reading(codex_sessions / "2026" / "12" / "06" / "rollout-newest.jsonl", 42)
    _lower_scan_budget(monkeypatch, 12)
    _patch_listing(monkeypatch, highest_name_first=True)

    result = limits._codex_limits(codex_sessions, key="codex-2")

    assert result["status"] == "exact"
    assert _weekly(result) == [("weekly", 42)]


def test_codex_meter_looks_past_an_empty_and_an_unreadable_recent_folder(
    codex_sessions: Path, monkeypatch
) -> None:
    month = codex_sessions / "2026" / "12"
    (month / "08").mkdir(parents=True)
    _reading(month / "07" / "rollout.jsonl", 99)
    _reading(month / "06" / "rollout.jsonl", 42)
    _patch_listing(monkeypatch, failing={month / "07": _denied()})

    result = limits._codex_limits(codex_sessions, key="codex-2")

    assert result["status"] == "exact"
    assert _weekly(result) == [("weekly", 42)]


def test_codex_meter_is_unavailable_when_the_only_reading_is_in_an_unreadable_folder(
    codex_sessions: Path, monkeypatch
) -> None:
    day = codex_sessions / "2026" / "12" / "07"
    _reading(day / "rollout.jsonl", 99)
    _patch_listing(monkeypatch, failing={day: _denied()})

    result = limits._codex_limits(codex_sessions, key="codex-2")

    assert result["status"] == "unavailable"
    assert result["windows"] == []
    assert "Check the configured location" in result["detail"]
