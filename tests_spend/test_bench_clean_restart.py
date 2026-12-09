"""``bench/run.py --clean-restart``: a real clean shutdown before each timed collection start.

The frozen protocol starts the timed process on a freshly copied database, which no run has
just closed, so a build that records clean shutdowns always takes its uncertain-start path.
The flag is opt-in and leaves the default protocol untouched.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from bench import run as bench_run
from bench.run import main, parse_args


def test_flag_defaults_off_and_reaches_run_single(monkeypatch, tmp_path):
    assert parse_args(["--repo", "."]).clean_restart is False
    assert parse_args(["--repo", ".", "--clean-restart"]).clean_restart is True

    captured: list[dict] = []

    def fake_run_single(repo, **kwargs):
        captured.append(kwargs)
        return {"label": "fake", "status": "ok"}

    monkeypatch.setattr(bench_run, "run_single", fake_run_single)
    assert main(["--repo", ".", "--output", str(tmp_path / "a.json")]) == 0
    assert captured[-1]["clean_restart"] is False
    assert main(["--repo", ".", "--clean-restart", "--output", str(tmp_path / "b.json")]) == 0
    assert captured[-1]["clean_restart"] is True


def test_flag_reaches_run_ab(monkeypatch, tmp_path):
    captured: list[dict] = []
    monkeypatch.setattr(bench_run, "run_ab", lambda a, b, **kw: captured.append(kw) or {"status": "ok"})
    assert main(["--ab", ".", ".", "--clean-restart", "--output", str(tmp_path / "ab.json")]) == 0
    assert captured[-1]["clean_restart"] is True


def _fixture_history(path: Path) -> None:
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE ingest_runs (id INTEGER PRIMARY KEY)")
        connection.commit()


@pytest.mark.parametrize("clean_restart", [False, True])
def test_warm_up_runs_before_the_timed_start_only_when_asked(monkeypatch, tmp_path, clean_restart):
    events: list[str] = []
    history = tmp_path / "history.db"
    _fixture_history(history)

    monkeypatch.setattr(bench_run, "prepare_data_dir_markers", lambda _d: None)
    monkeypatch.setattr(bench_run, "write_new_batch", lambda *_a, **_k: events.append("new-batch"))
    monkeypatch.setattr(bench_run, "_warm_up_clean_restart", lambda *_a, **_k: events.append("warm-up"))

    def fake_start(*_a, **_k):
        events.append("timed-start")
        raise RuntimeError("stop here")

    monkeypatch.setattr(bench_run, "_start_serve", fake_start)
    with pytest.raises(RuntimeError, match="stop here"):
        bench_run.run_collection_once(
            tmp_path,
            Path("python"),
            history,
            expected_total_after=1,
            tmp_dir=tmp_path,
            ag_stage_dir=tmp_path / "stage",
            clean_restart=clean_restart,
        )
    expected = ["warm-up", "new-batch", "timed-start"] if clean_restart else ["new-batch", "timed-start"]
    assert events == expected


def test_run_single_gives_clean_restart_to_collection_only(monkeypatch):
    calls: dict[str, dict] = {}
    monkeypatch.setattr(bench_run, "_repo_python", lambda _repo: Path("python"))
    monkeypatch.setattr(bench_run, "_git_info", lambda _repo: {"branch": "b", "shortSha": "abc"})
    monkeypatch.setattr(
        bench_run,
        "ensure_cached_histories",
        lambda *a, **k: {
            "anchorUtc": "2026-12-08T00:00:00Z",
            "daysSpan": 400,
            "timeBands": {},
            "history_100k": {"storedTotal": 100_000},
            "history_1m": {"storedTotal": 1_000_000},
            "batch": {"totalEvents": 5_000},
        },
    )
    monkeypatch.setattr(bench_run, "collect_machine_metadata", lambda _py: {})
    monkeypatch.setattr(bench_run, "_traycer_explain_notes", lambda _db: {})

    def fake_collection(*_a, **kwargs):
        calls.setdefault("collection", kwargs)
        return {
            "capped": False,
            "wallSeconds": 1.0,
            "ingestPassSeconds": 1.0,
            "slowest": [],
            "failed": [],
            "perCollector": {},
            "storedTotal": 105_000,
            "storedPriced": 105_000,
            "storedUnpriced": 0,
        }

    monkeypatch.setattr(bench_run, "run_collection_once", fake_collection)
    guard = bench_run.LoadGuard(enabled=False)
    for flag in (False, True):
        calls.clear()
        receipt = bench_run.run_single(
            Path("."),
            label="x",
            reps=1,
            skip_collection_10h=True,
            skip_dashboard=True,
            cache_dir=Path("cache"),
            load_guard=guard,
            clean_restart=flag,
        )
        assert ("clean_restart" in calls["collection"]) is flag
        assert receipt["collectionStartMode"] == ("clean-restart" if flag else "frozen-default")
        json.dumps(receipt)  # still serialisable
