"""Fast determinism and helper tests for the external benchmark harness (bench/)."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest

from bench import run as bench_run
from bench.fixtures import (
    ANCHOR_UTC,
    BATCH_EVENTS,
    BATCH_PROVIDER_COUNTS,
    DAYS_SPAN,
    LARGE_HISTORY_EVENTS,
    LOCAL_PROVIDER_WEIGHTS,
    PROVIDER_MODELS,
    SEED,
    _allocate_counts,
    build_history_db,
    build_isolated_env,
    default_cache_dir,
    write_empty_sources,
    write_local_sources,
    write_new_batch,
)
from bench.run import (
    DASHBOARD_ENDPOINTS,
    DASHBOARD_MIX_SEQUENCE,
    MIX_COUNT,
    STANDING_BACKGROUND_PROCESS_NAMES,
    BudgetExceededError,
    LoadContendedError,
    LoadGuard,
    _aggregate_collection_reps,
    _aggregate_dashboard_reps,
    _descendants_of,
    _git_info,
    _is_live_burnrate_cmdline,
    _project_10h_from_h,
    _read_collection_verification,
    _sanitize_cmdline,
    build_mix_sequence,
    main,
    DEFAULT_AUTH_KEY_WAIT_SECONDS,
    _stop_serve,
    _wait_for_token,
    parse_args,
    percentile,
    run_collection_once,
    run_dashboard_once,
    run_single,
    summarize_latencies,
    summarize_samples,
)


def _tree_digest(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix()
        if path.suffix in {".db", ".sqlite"}:
            with closing(sqlite3.connect(path)) as conn:
                dump = "\n".join(conn.iterdump()).encode("utf-8")
            out[rel] = hashlib.sha256(dump).hexdigest()
        else:
            out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def test_write_new_batch_is_deterministic_and_complete(tmp_path):
    h1, a1 = tmp_path / "r1" / "home", tmp_path / "r1" / "ag"
    h2, a2 = tmp_path / "r2" / "home", tmp_path / "r2" / "ag"

    meta1 = write_new_batch(h1, a1)
    meta2 = write_new_batch(h2, a2)

    assert meta1 == meta2
    assert meta1["totalEvents"] == BATCH_EVENTS == sum(BATCH_PROVIDER_COUNTS.values())
    assert set(meta1["providers"].keys()) == set(PROVIDER_MODELS.keys())
    for prov, expected in BATCH_PROVIDER_COUNTS.items():
        assert meta1["providers"][prov]["events"] == expected
    assert meta1["unpricedExpected"] > 0
    assert meta1["pricedExpected"] > 0

    assert _tree_digest(h1) == _tree_digest(h2)
    assert _tree_digest(a1) == _tree_digest(a2)


def test_write_local_sources_covers_all_models_and_400_day_span(tmp_path):
    counts = _allocate_counts(4_000, LOCAL_PROVIDER_WEIGHTS)
    assert sum(counts.values()) == 4_000
    assert sum(_allocate_counts(LARGE_HISTORY_EVENTS, LOCAL_PROVIDER_WEIGHTS).values()) == LARGE_HISTORY_EVENTS

    meta = write_local_sources(
        tmp_path / "home",
        tmp_path / "ag",
        counts,
        seed=SEED,
        start_utc=ANCHOR_UTC - timedelta(days=DAYS_SPAN),
        end_utc=ANCHOR_UTC,
        tag="small",
        weighted_recent=True,
    )
    assert meta["totalEvents"] == 4_000
    assert meta["distinctModels"] >= 40
    assert meta["pricedExpected"] > 0
    assert meta["unpricedExpected"] > 0


def test_build_history_db_smoke_uses_app_ingest_and_sync_without_cache(tmp_path):
    target_db = tmp_path / "mini_history.db"
    meta = build_history_db(target_db, 400, ag_stage_dir=tmp_path / "ag_stage")

    assert target_db.is_file()
    assert meta["storedTotal"] == 400
    assert meta["storedPriced"] + meta["storedUnpriced"] == 400
    assert meta["storedPriced"] > 0
    assert meta["storedUnpriced"] > 0
    assert meta["computers"] == 3
    assert meta["distinctModels"] >= 40


def test_build_isolated_env_and_empty_sources(tmp_path):
    home = tmp_path / "h"
    data = tmp_path / "d"
    ag = tmp_path / "ag"
    env = build_isolated_env(home, data)
    assert env["HOME"] == str(home)
    assert env["USERPROFILE"] == str(home)
    assert env["LOCALAPPDATA"] == str(home / "AppData" / "Local")
    assert env["BURNRATE_DATA_ROOT"] == str(data)
    assert env["SPEND_DATABASE_PATH"] == str(data / "spend.db")
    assert "BURNRATE_HUB_URL" not in env
    assert "GROK_HOME" not in env

    write_empty_sources(home, ag)
    assert (home / ".claude" / "projects").is_dir()
    assert (home / ".codex" / "sessions").is_dir()
    assert (home / ".local" / "share" / "opencode" / "opencode.db").is_file()
    assert (ag / "sessions" / "keepalive.jsonl").is_file()


def test_dashboard_mix_weights_and_determinism():
    assert sum(int(spec["weight"]) for spec in DASHBOARD_ENDPOINTS.values()) == MIX_COUNT
    seq1 = build_mix_sequence()
    seq2 = build_mix_sequence()
    assert seq1 == seq2 == list(DASHBOARD_MIX_SEQUENCE)
    assert len(seq1) == 200
    for name, spec in DASHBOARD_ENDPOINTS.items():
        assert seq1.count(name) == spec["weight"]
    windows = {
        spec["params"].get("window")
        for spec in DASHBOARD_ENDPOINTS.values()
        if spec["path"] == "/api/spend/summary"
    }
    assert windows == {"1d", "7d", "30d", "all"}


def test_stats_projection_and_cli_parsing():
    assert percentile([10.0, 20.0, 30.0, 40.0], 50.0) == 25.0
    assert percentile([10.0, 20.0, 30.0, 40.0], 95.0) == 38.5
    s = summarize_samples([10.0, 10.5, 11.0, 10.2, 10.4, 10.6, 10.8])
    assert s["count"] == 7
    assert s["median"] == 10.5
    assert s["spreadPct"] is not None and s["spreadPct"] < 10.0

    lat = summarize_latencies([1.0, 2.0, 3.0, 4.0])
    assert lat == {"count": 4, "p50": 2.5, "p95": 3.85, "min": 1.0, "max": 4.0}

    h_agg = _aggregate_collection_reps(
        [
            {
                "capped": False,
                "wallSeconds": 20.0,
                "ingestPassSeconds": 17.0,
                "slowest": [["traycer_local", 9.0], ["claude_local", 2.0]],
                "perCollector": {
                    "traycer_local": {"seconds": 0.4, "eventsWritten": 450, "status": "success"},
                    "claude_local": {"seconds": 2.0, "eventsWritten": 1000, "status": "success"},
                },
            }
        ],
        105_000,
    )
    assert h_agg["slowestCollectorSeconds"]["traycer_local"]["median"] == 9.0
    proj = _project_10h_from_h(h_agg)
    assert proj is not None
    assert proj["components"] == {"traycer_local_s": 90.0, "other_s": 12.0}
    assert proj["projectedSeconds"] == 102.0

    dash_rep = {
        "capped": True,
        "capSeconds": 360.0,
        "capReason": "dashboard_cap",
        "truncatedAt": "mix",
        "plannedRequests": 200,
        "completedRequests": 2,
        "elapsedSeconds": 360.1,
        "mix": summarize_latencies([10.0, 20.0]),
        "mixMemoHit": summarize_latencies([10.0]),
        "mixMemoMiss": summarize_latencies([20.0]),
        "mixUnmemoized": summarize_latencies([5.0]),
        "allSamplesMs": [10.0, 20.0],
        "hitSamplesMs": [10.0],
        "missSamplesMs": [20.0],
        "unmemoizedSamplesMs": [5.0],
        "endpoints": {
            name: {
                **summarize_latencies([10.0]),
                "memoHit": summarize_latencies([10.0]),
                "memoMiss": summarize_latencies([]),
            }
            for name in DASHBOARD_ENDPOINTS
        },
        "endpointRawMs": {name: [10.0] for name in DASHBOARD_ENDPOINTS},
        "endpointHitRawMs": {name: [10.0] for name in DASHBOARD_ENDPOINTS},
        "endpointMissRawMs": {name: [] for name in DASHBOARD_ENDPOINTS},
    }
    dash_agg = _aggregate_dashboard_reps([dash_rep])
    assert dash_agg["mix"]["acrossRepsP95"]["median"] == 19.5
    assert dash_agg["cappedCount"] == 1
    assert dash_agg["completedRequests"] == 2
    assert dash_agg["plannedRequests"] == 200
    assert dash_agg["repCaps"][0]["capReason"] == "dashboard_cap"

    args_default = parse_args(["--repo", "."])
    assert args_default.reps == 7
    assert args_default.dashboard_reps == 1
    assert args_default.dashboard_cap_seconds == 360.0
    assert args_default.collection_10h is False
    assert args_default.collection_10h_reps is None
    assert args_default.collection_10h_cap_seconds == 600.0
    assert args_default.time_budget_minutes == 15.0
    assert args_default.tmp_dir is None

    args_single = parse_args(
        ["--repo", ".", "--label", "base", "--collection-10h", "--dashboard-reps", "3", "--time-budget-minutes", "20", "--load-threshold-pct", "12"]
    )
    assert args_single.repo == Path(".")
    assert args_single.collection_10h is True
    assert args_single.dashboard_reps == 3
    assert args_single.time_budget_minutes == 20.0
    assert args_single.load_threshold_pct == 12.0

    args_ab = parse_args(["--ab", "a", "b", "--reps", "7"])
    assert args_ab.ab == [Path("a"), Path("b")]
    assert args_ab.reps == 7
    assert args_ab.dashboard_reps == 1


def test_main_defaults_skip_10h_and_opt_in_enables_10h(monkeypatch, tmp_path):
    captured: list[dict] = []

    def fake_run_single(repo, **kwargs):
        captured.append(kwargs)
        return {"label": "fake", "status": "ok"}

    monkeypatch.setattr(bench_run, "run_single", fake_run_single)

    out1 = tmp_path / "r1.json"
    rc1 = main(["--repo", ".", "--output", str(out1)])
    assert rc1 == 0
    assert captured[-1]["skip_collection_10h"] is True
    assert captured[-1]["collection_10h_reps"] == 0
    assert captured[-1]["dashboard_reps"] == 1
    assert captured[-1]["dashboard_cap_seconds"] == 360.0
    assert captured[-1]["cap_10h_seconds"] == 600.0
    assert captured[-1]["time_budget_minutes"] == 15.0

    custom_tmp = tmp_path / "custom_tmp"
    out2 = tmp_path / "r2.json"
    rc2 = main(["--repo", ".", "--collection-10h", "--tmp-dir", str(custom_tmp), "--output", str(out2)])
    assert rc2 == 0
    assert captured[-1]["skip_collection_10h"] is False
    assert captured[-1]["collection_10h_reps"] == 1
    assert captured[-1]["tmp_dir"] == custom_tmp
    assert json.loads(out2.read_text(encoding="utf-8"))["status"] == "ok"


def test_read_collection_verification_ignores_history_runs_and_sums_chunks(tmp_path):
    db = tmp_path / "verify.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE usage_events (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE unpriced_usage_events (id INTEGER PRIMARY KEY)")
        conn.execute(
            "CREATE TABLE ingest_runs ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, status TEXT, "
            "started_at TEXT, finished_at TEXT, events_written INTEGER)"
        )
        conn.execute("INSERT INTO usage_events VALUES (1), (2)")
        conn.execute("INSERT INTO unpriced_usage_events VALUES (1)")
        conn.execute(
            "INSERT INTO ingest_runs (source, status, started_at, finished_at, events_written) "
            "VALUES ('claude_local', 'success', '2026-12-08T10:00:00Z', '2026-12-08T10:00:05Z', 999)"
        )
        conn.execute(
            "INSERT INTO ingest_runs (source, status, started_at, finished_at, events_written) "
            "VALUES ('sync:m1', 'success', '2026-12-08T10:00:00Z', '2026-12-08T10:00:01Z', 500)"
        )
        conn.execute(
            "INSERT INTO ingest_runs (source, status, started_at, finished_at, events_written) "
            "VALUES ('claude_local', 'partial', '2026-12-08T12:00:00Z', '2026-12-08T12:00:01Z', 600)"
        )
        conn.execute(
            "INSERT INTO ingest_runs (source, status, started_at, finished_at, events_written) "
            "VALUES ('claude_local', 'success', '2026-12-08T12:00:01Z', '2026-12-08T12:00:02.5Z', 400)"
        )
        conn.commit()

    out = _read_collection_verification(db, min_ingest_id=2)
    assert out["total"] == 3
    assert set(out["perCollector"].keys()) == {"claude_local"}
    assert out["perCollector"]["claude_local"]["eventsWritten"] == 1000
    assert out["perCollector"]["claude_local"]["seconds"] == 2.5
    assert out["perCollector"]["claude_local"]["status"] == "success"
    assert out["perCollector"]["claude_local"]["chunks"] == 2


def _fake_manifest_dict() -> dict:
    return {
        "anchorUtc": "2026-12-08T00:00:00Z",
        "daysSpan": 400,
        "timeBands": {},
        "history_100k": {"storedTotal": 100_000},
        "history_1m": {"storedTotal": 1_000_000},
        "batch": {"totalEvents": 5_000},
    }


def _patch_no_venv_and_no_cache(monkeypatch) -> None:
    monkeypatch.setattr(bench_run, "_repo_python", lambda _repo: Path(sys.executable))
    monkeypatch.setattr(bench_run, "ensure_cached_histories", lambda *a, **kw: _fake_manifest_dict())
    monkeypatch.setattr(bench_run, "_traycer_explain_notes", lambda _db: {})


def test_load_guard_exclusions_and_retry_behavior(monkeypatch):
    _patch_no_venv_and_no_cache(monkeypatch)
    assert _is_live_burnrate_cmdline(
        r'"C:\Users\testuser\AppData\Local\BURNRATE\native-python\Scripts\pythonw.exe" -I -m spend_app desktop'
    )
    assert _is_live_burnrate_cmdline(
        r'C:\Users\testuser\AppData\Local\BURNRATE\native-python\Scripts\pythonw.exe -m spend_app.service --port 17331'
    )
    assert not _is_live_burnrate_cmdline("python -m pytest tests_spend -n 6")
    assert not _is_live_burnrate_cmdline(r"python bench\run.py --repo .")

    tree = {10: (1, "python.exe"), 20: (10, "python.exe"), 30: (20, "python.exe"), 40: (99, "node.exe")}
    assert _descendants_of({10}, tree) == {10, 20, 30}

    clock = [0.0]
    samples_seq = iter(
        [
            {"systemCpuPct": 42.0, "ownTreeCpuPct": 0.1, "liveBurnrateCpuPct": 1.0, "otherCpuPct": 40.9, "busyProcesses": [{"pid": 999, "name": "python.exe", "cpuPct": 35.0, "commandLine": "pytest"}]},
            {"systemCpuPct": 8.0, "ownTreeCpuPct": 0.1, "liveBurnrateCpuPct": 2.0, "otherCpuPct": 5.9, "busyProcesses": []},
        ]
    )
    guard = LoadGuard(
        threshold_pct=15.0,
        retry_seconds=10.0,
        max_wait_seconds=30.0,
        sampler=lambda: next(samples_seq),
        sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic_fn=lambda: clock[0],
    )
    guard.check("H_collection_1")
    rep = guard.report()
    assert rep["retries"] == 1
    assert rep["contended"] is False
    assert rep["totalChecks"] == 2
    assert rep["samples"][0]["passed"] is False
    assert rep["samples"][1]["passed"] is True

    # Timeout path records contended state & run_single emits null numbers
    clock2 = [0.0]
    busy_sample = {
        "systemCpuPct": 60.0,
        "ownTreeCpuPct": 0.0,
        "liveBurnrateCpuPct": 0.0,
        "otherCpuPct": 60.0,
        "busyProcesses": [{"pid": 123, "name": "python.exe", "cpuPct": 55.0, "commandLine": "pytest"}],
    }
    contended_guard = LoadGuard(
        threshold_pct=15.0,
        retry_seconds=5.0,
        max_wait_seconds=10.0,
        sampler=lambda: busy_sample,
        sleep_fn=lambda s: clock2.__setitem__(0, clock2[0] + s),
        monotonic_fn=lambda: clock2[0],
    )
    with pytest.raises(LoadContendedError):
        contended_guard.check("startup")
    assert contended_guard.contended is True

    # run_single immediately aborts as status='contended' with zero benchmark numbers
    clock3 = [0.0]
    single_guard = LoadGuard(
        threshold_pct=15.0,
        retry_seconds=5.0,
        max_wait_seconds=0.0,
        sampler=lambda: busy_sample,
        sleep_fn=lambda s: clock3.__setitem__(0, clock3[0] + s),
        monotonic_fn=lambda: clock3[0],
    )
    receipt = run_single(
        Path("."),
        label="contended-test",
        reps=1,
        collection_10h_reps=1,
        cap_10h_seconds=60.0,
        skip_collection_10h=False,
        skip_dashboard=False,
        load_guard=single_guard,
    )
    assert receipt["status"] == "contended"
    assert receipt["contended"] is True
    assert receipt["collection"] is None
    assert receipt["dashboard_10H"] is None
    assert receipt["loadGuard"]["contended"] is True
    assert receipt["loadGuard"]["samples"][0]["busyProcesses"][0]["pid"] == 123


def test_load_guard_stops_as_contended_when_wait_exceeds_time_budget(monkeypatch):
    _patch_no_venv_and_no_cache(monkeypatch)
    clock = [0.0]
    busy_sample = {
        "systemCpuPct": 55.0,
        "ownTreeCpuPct": 0.0,
        "liveBurnrateCpuPct": 0.0,
        "standingBackgroundCpuPct": 8.0,
        "otherCpuPct": 47.0,
        "busyProcesses": [{"pid": 456, "name": "node.exe", "cpuPct": 40.0, "commandLine": "build"}],
    }
    sleeps: list[float] = []
    guard = LoadGuard(
        threshold_pct=15.0,
        retry_seconds=10.0,
        max_wait_seconds=300.0,
        sampler=lambda: busy_sample,
        sleep_fn=lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)),
        monotonic_fn=lambda: clock[0],
    )
    # 5 seconds budget (< retry_seconds=10s): must not sleep 10s; stop immediately as contended
    receipt = run_single(
        Path("."),
        label="budget-contended-test",
        reps=1,
        skip_collection_10h=True,
        skip_dashboard=True,
        time_budget_minutes=5.0 / 60.0,
        load_guard=guard,
    )
    assert sleeps == []
    assert receipt["status"] == "contended"
    assert receipt["contended"] is True
    assert receipt["truncated"] is False
    assert receipt["loadGuard"]["budgetExhausted"] is True
    assert receipt["loadGuard"]["contendedStage"] == "H_collection_1"


def test_run_single_time_budget_truncates_and_preserves_partial_results(monkeypatch):
    monkeypatch.setattr(bench_run, "_repo_python", lambda _repo: Path(sys.executable))
    clock = [0.0]
    quiet = {"systemCpuPct": 8.0, "ownTreeCpuPct": 0.1, "liveBurnrateCpuPct": 0.5, "otherCpuPct": 7.4, "busyProcesses": []}

    def fake_ensure_histories():
        return {
            "anchorUtc": "2026-12-08T00:00:00Z",
            "daysSpan": 400,
            "timeBands": {},
            "history_100k": {"storedTotal": 100_000},
            "history_1m": {"storedTotal": 1_000_000},
            "batch": {"totalEvents": 5_000},
        }

    col_calls = 0

    def fake_collection_once(repo, py_exe, cached_db, *, expected_total_after, cap_seconds=None, stage="collection", budget_deadline=None, monotonic_fn=None, tmp_dir=None):
        nonlocal col_calls
        col_calls += 1
        clock[0] += 10.0
        return {
            "capped": False,
            "wallSeconds": 10.0,
            "ingestPassSeconds": 8.0,
            "slowest": [["claude_local", 2.0]],
            "failed": [],
            "perCollector": {"claude_local": {"seconds": 2.0, "eventsWritten": 1000, "status": "success"}},
            "storedTotal": expected_total_after,
            "storedPriced": expected_total_after - 100,
            "storedUnpriced": 100,
        }

    def fake_dashboard_once(repo, py_exe, cached_db, *, cap_seconds=360.0, stage="dashboard_10H", budget_deadline=None, monotonic_fn=None, tmp_dir=None):
        partial_rep = {
            "capped": True,
            "capSeconds": cap_seconds,
            "capReason": "time_budget",
            "truncatedAt": "mix",
            "plannedRequests": 200,
            "completedRequests": 2,
            "elapsedSeconds": 5.0,
            "mix": summarize_latencies([15.0, 25.0]),
            "mixMemoHit": summarize_latencies([15.0]),
            "mixMemoMiss": summarize_latencies([25.0]),
            "mixUnmemoized": summarize_latencies([]),
            "endpoints": {
                name: {**summarize_latencies([15.0]), "memoHit": summarize_latencies([15.0]), "memoMiss": summarize_latencies([])}
                for name in DASHBOARD_ENDPOINTS
            },
            "allSamplesMs": [15.0, 25.0],
            "hitSamplesMs": [15.0],
            "missSamplesMs": [25.0],
            "unmemoizedSamplesMs": [],
            "endpointRawMs": {name: [15.0] for name in DASHBOARD_ENDPOINTS},
            "endpointHitRawMs": {name: [15.0] for name in DASHBOARD_ENDPOINTS},
            "endpointMissRawMs": {name: [] for name in DASHBOARD_ENDPOINTS},
        }
        raise BudgetExceededError(stage, partial_rep=partial_rep)

    monkeypatch.setattr(bench_run, "ensure_cached_histories", fake_ensure_histories)
    monkeypatch.setattr(bench_run, "collect_machine_metadata", lambda _py: {"cpu": "test", "logicalCores": 8})
    monkeypatch.setattr(bench_run, "_traycer_explain_notes", lambda _db: {})
    monkeypatch.setattr(bench_run, "run_collection_once", fake_collection_once)
    monkeypatch.setattr(bench_run, "run_dashboard_once", fake_dashboard_once)

    guard = LoadGuard(
        enabled=True,
        sampler=lambda: quiet,
        rep_sampler=lambda _s: [quiet],
        sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic_fn=lambda: clock[0],
    )
    receipt = run_single(
        Path("."),
        label="truncate-test",
        reps=2,
        dashboard_reps=1,
        skip_collection_10h=True,
        skip_dashboard=False,
        time_budget_minutes=15.0,
        load_guard=guard,
    )
    assert col_calls == 2
    assert receipt["status"] == "truncated"
    assert receipt["truncated"] is True
    assert receipt["truncatedPhase"] == "dashboard_10H_1"
    assert receipt["contended"] is False
    assert receipt["collection"]["H_100k"]["reps"] == 2
    assert receipt["collection"]["H_100k"]["wallSeconds"]["median"] == 10.0
    assert receipt["dashboard_10H"]["completedRequests"] == 2
    assert receipt["dashboard_10H"]["mix"]["pooled"]["p50"] == 20.0


def test_load_guard_in_rep_contention_marks_discards_and_reruns():
    clock = [0.0]
    quiet = {"systemCpuPct": 6.0, "ownTreeCpuPct": 1.0, "liveBurnrateCpuPct": 0.5, "otherCpuPct": 4.5, "busyProcesses": []}
    straddle_ok = {
        "systemCpuPct": 28.0,
        "ownTreeCpuPct": 0.0,
        "liveBurnrateCpuPct": 0.5,
        "otherCpuPct": 27.5,
        "ownChildExited": True,
        "busyProcesses": [{"pid": 11, "name": "node.exe", "cpuPct": 0.5, "commandLine": "idle"}],
    }
    in_rep_spike = {
        "systemCpuPct": 55.0,
        "ownTreeCpuPct": 2.0,
        "liveBurnrateCpuPct": 0.5,
        "otherCpuPct": 52.5,
        "ownChildExited": False,
        "busyProcesses": [{"pid": 777, "name": "python.exe", "cpuPct": 45.0, "commandLine": "pytest -n 6"}],
    }

    rep_calls = 0
    rep_samples_plan = [
        [quiet, in_rep_spike],  # attempt 1: contended during rep -> discard & rerun
        [quiet, straddle_ok],   # attempt 2: clean (straddle_ok ignored since ownChildExited & busy<=15%)
    ]

    def fake_rep():
        nonlocal rep_calls
        rep_calls += 1
        return {"wallSeconds": 99.0 if rep_calls == 1 else 12.0}

    guard = LoadGuard(
        threshold_pct=15.0,
        retry_seconds=5.0,
        max_wait_seconds=120.0,
        sampler=lambda: quiet,
        rep_sampler=lambda _stage: rep_samples_plan[rep_calls - 1],
        sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic_fn=lambda: clock[0],
    )
    res = guard.run_rep("H_collection_1", fake_rep)
    assert rep_calls == 2
    assert res["wallSeconds"] == 12.0
    assert res["loadContended"] is False
    assert res["loadSummary"]["inRepSamples"] == 2
    assert res["loadSummary"]["maxOtherCpuPct"] == 4.5

    report = guard.report()
    assert report["contendedRepCount"] == 1
    assert report["contendedReps"][0]["loadContended"] is True
    assert report["contendedReps"][0]["wallSeconds"] == 99.0
    assert report["contendedReps"][0]["maxOtherCpuPct"] == 52.5
    assert report["retries"] == 1
    assert report["inRepSamples"] == 4

    # Persistent in-rep contention aborts with LoadContendedError
    clock_abort = [0.0]
    abort_guard = LoadGuard(
        threshold_pct=15.0,
        retry_seconds=5.0,
        max_wait_seconds=0.0,
        sampler=lambda: quiet,
        rep_sampler=lambda _stage: [in_rep_spike],
        sleep_fn=lambda s: clock_abort.__setitem__(0, clock_abort[0] + s),
        monotonic_fn=lambda: clock_abort[0],
    )
    with pytest.raises(LoadContendedError):
        abort_guard.run_rep("H_collection_1", lambda: {"wallSeconds": 50.0})
    assert abort_guard.contended is True
    assert abort_guard.contended_stage == "H_collection_1_in_rep"


def test_load_guard_reports_standing_background_separately(tmp_path):
    assert STANDING_BACKGROUND_PROCESS_NAMES == (
        "traycer-host.exe",
        "Traycer.exe",
        "Antigravity.exe",
        "msedgewebview2.exe",
        "claude.exe",
    )
    sample_ok = {
        "systemCpuPct": 18.0,
        "ownTreeCpuPct": 0.2,
        "liveBurnrateCpuPct": 0.8,
        "standingBackgroundCpuPct": 14.5,
        "standingBackgroundByProcess": {
            "traycer-host.exe": 11.8,
            "Traycer.exe": 1.0,
            "Antigravity.exe": 0.9,
            "msedgewebview2.exe": 0.6,
            "claude.exe": 0.2,
        },
        "otherCpuPct": 2.5,
        "busyProcesses": [],
    }
    sample_spike = {
        "systemCpuPct": 72.0,
        "ownTreeCpuPct": 0.2,
        "liveBurnrateCpuPct": 0.8,
        "standingBackgroundCpuPct": 14.0,
        "standingBackgroundByProcess": {
            "traycer-host.exe": 11.5,
            "Traycer.exe": 1.0,
            "Antigravity.exe": 0.8,
            "msedgewebview2.exe": 0.5,
            "claude.exe": 0.2,
        },
        "otherCpuPct": 57.0,
        "busyProcesses": [{"pid": 888, "name": "python.exe", "cpuPct": 52.0, "commandLine": "pytest"}],
    }
    seq = iter([sample_spike, sample_ok])
    clock = [0.0]
    guard = LoadGuard(
        threshold_pct=15.0,
        retry_seconds=10.0,
        max_wait_seconds=30.0,
        sampler=lambda: next(seq),
        sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic_fn=lambda: clock[0],
    )
    guard.check("startup")
    rep = guard.report()
    assert rep["retries"] == 1
    assert rep["contended"] is False
    assert "standing_background" in rep["exclusions"]
    assert rep["standingBackgroundExes"] == list(STANDING_BACKGROUND_PROCESS_NAMES)
    assert rep["standingBackgroundCpuPct"] == 14.25
    assert rep["standingBackgroundMaxCpuPct"] == 14.5
    assert rep["standingBackgroundByProcess"]["traycer-host.exe"] == 11.65
    assert rep["medianOtherCpuPct"] == 29.75


def test_load_guard_ignores_isolated_unwatched_blip_but_catches_sustained_or_busy():
    quiet = {"systemCpuPct": 16.0, "ownTreeCpuPct": 1.0, "liveBurnrateCpuPct": 0.5, "standingBackgroundCpuPct": 10.0, "otherCpuPct": 4.5, "busyProcesses": []}
    blip = {"systemCpuPct": 35.0, "ownTreeCpuPct": 1.0, "liveBurnrateCpuPct": 0.5, "standingBackgroundCpuPct": 10.0, "otherCpuPct": 23.5, "busyProcesses": []}
    clock = [0.0]

    # 1 isolated unwatched blip out of 8 samples (12.5%, streak=1, median=4.5%) is accepted
    guard_ok = LoadGuard(
        threshold_pct=15.0,
        retry_seconds=5.0,
        max_wait_seconds=60.0,
        sampler=lambda: quiet,
        rep_sampler=lambda _stage: [quiet, quiet, blip, quiet, quiet, quiet, quiet, quiet],
        sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic_fn=lambda: clock[0],
    )
    out = guard_ok.run_rep("10H_collection_1", lambda: {"wallSeconds": 580.0})
    assert out["loadContended"] is False
    assert out["loadSummary"]["contendedSampleCount"] == 1
    assert out["loadSummary"]["maxContendedStreak"] == 1
    assert guard_ok.report()["contendedRepCount"] == 0

    # Sustained 5-sample streak without busyProcesses still discards & reruns
    attempts = 0
    def rep_fn():
        nonlocal attempts
        attempts += 1
        return {"wallSeconds": 720.0 if attempts == 1 else 580.0}

    guard_streak = LoadGuard(
        threshold_pct=15.0,
        retry_seconds=5.0,
        max_wait_seconds=120.0,
        sampler=lambda: quiet,
        rep_sampler=lambda _stage: ([blip] * 5 + [quiet] * 15) if attempts == 1 else ([quiet] * 10),
        sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic_fn=lambda: clock[0],
    )
    out2 = guard_streak.run_rep("10H_collection_1", rep_fn)
    assert attempts == 2
    assert out2["wallSeconds"] == 580.0
    assert guard_streak.report()["contendedRepCount"] == 1


def test_wait_for_token_default_180s_and_budget_enforcement(tmp_path):
    assert DEFAULT_AUTH_KEY_WAIT_SECONDS == 180.0
    assert inspect.signature(_wait_for_token).parameters["timeout_s"].default == 180.0

    class _AliveProc:
        def poll(self):
            return None

    key_file = tmp_path / "access.key"
    proc = _AliveProc()

    # Budget shorter than 180s stops at budget_deadline
    clock_budget = [0.0]

    def mono_budget():
        val = clock_budget[0]
        clock_budget[0] += 5.0
        return val

    with pytest.raises(BudgetExceededError):
        _wait_for_token(key_file, proc, budget_deadline=12.0, monotonic_fn=mono_budget)

    # Without budget exhaustion, waiting > 30s (e.g., 100s) succeeds once key appears,
    # and reaches TimeoutError only after 180s.
    clock_slow = [0.0]
    calls = 0

    def mono_slow():
        nonlocal calls
        calls += 1
        val = clock_slow[0]
        clock_slow[0] += 40.0
        if calls == 3:
            key_file.write_text("a" * 64, encoding="utf-8")
        return val

    tok = _wait_for_token(key_file, proc, monotonic_fn=mono_slow)
    assert tok == "a" * 64

    missing_key = tmp_path / "missing.key"
    clock_to = [0.0]

    def mono_to():
        val = clock_to[0]
        clock_to[0] += 60.0
        return val

    with pytest.raises(TimeoutError):
        _wait_for_token(missing_key, proc, monotonic_fn=mono_to)


@pytest.mark.parametrize("runner_kind", ["collection", "dashboard"])
def test_startup_wait_for_token_failure_kills_serve_tree_and_removes_tmp_dir(monkeypatch, tmp_path, runner_kind):
    dummy_db = tmp_path / "cached.db"
    with closing(sqlite3.connect(dummy_db)) as conn:
        conn.execute("CREATE TABLE ingest_runs (id INTEGER PRIMARY KEY)")
        conn.commit()

    tmp_root = tmp_path / "bench_tmp"
    child_pid_file = tmp_path / "grandchild.pid"
    spawned: dict = {}

    def fake_start_serve(repo, py_exe, home_dir, data_dir, log_path):
        # Spawn a parent process that launches a detached-like child process so we test whole-tree kill.
        script = (
            "import pathlib, subprocess, sys, time; "
            f"c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            # Write to a temp name, then rename: the test never sees a half-written pid file.
            f"tmp = pathlib.Path({str(child_pid_file) + '.tmp'!r}); "
            "tmp.write_text(str(c.pid), encoding='utf-8'); "
            f"tmp.replace({str(child_pid_file)!r}); "
            "time.sleep(60)"
        )
        kwargs = {"stdout": log_path.open("wb"), "stderr": subprocess.STDOUT}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        start_ft = bench_run._win32_now_filetime() if os.name == "nt" else None
        proc = subprocess.Popen([sys.executable, "-c", script], **kwargs)
        proc._bench_log_handle = kwargs["stdout"]  # type: ignore[attr-defined]
        proc._bench_start_ft = start_ft  # type: ignore[attr-defined]
        spawned["proc"] = proc
        # Wait briefly so grandchild PID file is written before _wait_for_token fails
        deadline = time.monotonic() + 5.0
        while not child_pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        return proc, 0, []

    def fake_wait_for_token(*args, **kwargs):
        raise TimeoutError("forced startup timeout")

    monkeypatch.setattr(bench_run, "write_new_batch", lambda *a, **kw: {})
    monkeypatch.setattr(bench_run, "write_empty_sources", lambda *a, **kw: None)
    monkeypatch.setattr(bench_run, "clear_dir", lambda *a, **kw: None)
    monkeypatch.setattr(bench_run, "_start_serve", fake_start_serve)
    monkeypatch.setattr(bench_run, "_wait_for_token", fake_wait_for_token)

    try:
        if runner_kind == "collection":
            with pytest.raises(TimeoutError, match="forced startup timeout"):
                run_collection_once(
                    tmp_path,
                    Path(sys.executable),
                    dummy_db,
                    expected_total_after=10,
                    tmp_dir=tmp_root,
                )
        else:
            with pytest.raises(TimeoutError, match="forced startup timeout"):
                run_dashboard_once(
                    tmp_path,
                    Path(sys.executable),
                    dummy_db,
                    tmp_dir=tmp_root,
                )

        proc = spawned["proc"]
        assert proc.poll() is not None, "Serve parent process was orphaned after _wait_for_token failure!"

        pid_text = child_pid_file.read_text(encoding="utf-8").strip() if child_pid_file.is_file() else ""
        if pid_text:
            child_pid = int(pid_text)
            if os.name == "nt":
                snap = bench_run._win32_process_snapshot()
                assert child_pid not in snap, f"Serve child PID {child_pid} survived cleanup!"
            else:
                assert _posix_pid_gone(child_pid), f"Serve child PID {child_pid} survived cleanup!"

        assert list(tmp_root.glob("mbr_bench_*")) == [], "Per-rep temp folder leaked after startup failure!"
    finally:
        proc = spawned.get("proc")
        if proc is not None and proc.poll() is None:
            _stop_serve(proc, force=True)


def test_run_collection_once_cleans_tmp_dir_on_setup_failure(monkeypatch, tmp_path):
    missing_db = tmp_path / "does_not_exist.db"
    tmp_root = tmp_path / "custom_tmp"
    with pytest.raises(FileNotFoundError):
        run_collection_once(
            tmp_path,
            Path(sys.executable),
            missing_db,
            expected_total_after=10,
            tmp_dir=tmp_root,
        )
    assert list(tmp_root.glob("mbr_bench_*")) == []


def test_default_cache_dir_and_cli_cache_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("BURNRATE_BENCH_CACHE", raising=False)
    default_dir = default_cache_dir()
    assert default_dir.name == "burnrate-bench"
    assert not any(part.lower() == "myburnrate-simplify" for part in default_dir.parts)

    custom_cache = tmp_path / "env-cache"
    monkeypatch.setenv("BURNRATE_BENCH_CACHE", str(custom_cache))
    assert default_cache_dir() == custom_cache

    cli_cache = tmp_path / "cli-cache"
    captured: list[dict] = []

    def fake_run_single(repo, **kwargs):
        captured.append(kwargs)
        return {"label": "cache-test", "status": "ok"}

    monkeypatch.setattr(bench_run, "run_single", fake_run_single)
    out = tmp_path / "out.json"
    rc = main(["--repo", ".", "--cache-dir", str(cli_cache), "--output", str(out)])
    assert rc == 0
    assert captured[-1]["cache_dir"] == cli_cache


def test_build_history_db_handles_noncanonical_temp_and_reports_failing_sources(monkeypatch, tmp_path):
    import tempfile as _tempfile
    from spend_app import collector as _collector

    # Non-canonical temp root (directory junction on Windows / symlink on POSIX, or nested alias)
    real_root = (tmp_path / "real_temp_root").resolve()
    real_root.mkdir(parents=True, exist_ok=True)
    alias_root = tmp_path / "alias_temp_link"
    noncanonical_root = real_root
    try:
        os.symlink(real_root, alias_root, target_is_directory=True)
        noncanonical_root = alias_root
    except OSError:
        pass

    orig_mkdtemp = _tempfile.mkdtemp
    monkeypatch.setattr(
        _tempfile,
        "mkdtemp",
        lambda *a, **kw: orig_mkdtemp(*a, **{**kw, "dir": str(noncanonical_root)}),
    )

    target_db = tmp_path / "out" / "mini.db"
    meta = build_history_db(target_db, 400, ag_stage_dir=noncanonical_root / "ag_stage")
    assert target_db.is_file()
    assert meta["storedTotal"] == 400

    # When run_local_pass fails, RuntimeError surfaces the failing collector names & errors
    def fake_failing_pass(settings, pricing):
        from spend_app.db import connect

        with connect(settings.database_path) as conn:
            conn.execute(
                "INSERT INTO ingest_runs (source, status, started_at, finished_at, events_written, error) "
                "VALUES ('opencode_local', 'failed', '2026-12-08T00:00:00Z', '2026-12-08T00:00:01Z', 0, "
                "'OpenCode source failed confined check')"
            )
            conn.commit()
        return {"errors": ["2 ingest job(s) failed"], "results": {"zcode_local": {"status": "failed", "error": "zcode failed"}}}

    monkeypatch.setattr(_collector, "run_local_pass", fake_failing_pass)
    with pytest.raises(RuntimeError) as exc_info:
        build_history_db(tmp_path / "out" / "fail.db", 400, ag_stage_dir=tmp_path / "ag_fail")
    msg = str(exc_info.value)
    assert "opencode_local" in msg
    assert "OpenCode source failed confined check" in msg
    assert "zcode_local" in msg
    assert "zcode failed" in msg


def _posix_pid_gone(pid: int, timeout: float = 5.0) -> bool:
    """True once ``pid`` no longer exists or is a zombie waiting to be reaped.

    A killed child whose parent is also gone is reparented and reaped shortly after; until then
    ``os.kill(pid, 0)`` still succeeds on Linux, so the state is read from /proc when it exists.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return True
        stat = Path(f"/proc/{pid}/stat")
        try:
            if stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True
        except (OSError, IndexError):
            pass
        time.sleep(0.05)
    return False


def test_sanitize_cmdline_and_git_info_strip_local_paths(tmp_path, monkeypatch):
    # The scrubber also removes the current OS user name wherever it appears; pin it so the
    # fixture text does not depend on the machine (on CI runners the user is "runner").
    monkeypatch.setattr(bench_run.getpass, "getuser", lambda: "dave")
    cmd = (
        r'"C:\Users\alice\AppData\Local\node.exe" '
        r'--import file:///C:/work/repo/preload.mjs '
        r'/Users/bob/vault/wiki_mcp_server.py '
        r'/home/carol/project/runner.py --flag'
    )
    sanitized = _sanitize_cmdline(cmd)
    assert "Users" not in sanitized
    assert "alice" not in sanitized
    assert "bob" not in sanitized
    assert "carol" not in sanitized
    assert "C:" not in sanitized
    assert "node.exe" in sanitized
    assert "preload.mjs" in sanitized
    assert "wiki_mcp_server.py" in sanitized
    assert "runner.py --flag" in sanitized

    info = _git_info(tmp_path)
    assert info["repo"] == tmp_path.name
