"""Tests for Wave 1B: parallel quota polling, deadlines, hung-lane deduplication,
failure back-off, and thread-safe Z.AI / Traycer / lane-scheduler state.
"""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from spend_app import limits, quotas
from spend_app.db import connect, initialize
from spend_app.quotas import (
    FAILURE_BACKOFF_MAX_SECONDS,
    FAILURE_BACKOFF_MIN_SECONDS,
    QUOTA_COLLECTION_FAILED_REASON,
    QUOTA_LANE_TIMEOUT_REASON,
    QuotaLaneScheduler,
    QuotaSample,
    nudge_quota_lanes,
    poll_quotas,
    split_quota_label,
)

POLLED_1 = "2026-10-01T12:00:00Z"
POLLED_2 = "2026-10-01T12:00:15Z"
POLLED_3 = "2026-10-01T12:00:30Z"


class FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def _pct_sample(provider: str, limit: str = "weekly", pct: float = 25.0) -> QuotaSample:
    return QuotaSample(
        provider_key=provider,
        limit_key=limit,
        label=f"{provider} {limit}",
        unit="pct",
        source="fixture",
        pct=pct,
    )


def _quota_rows(database: Path) -> dict[tuple[str, str], dict]:
    with connect(database) as connection:
        rows = connection.execute(
            "SELECT provider_key, limit_key, label, unit, pct, source, polled_at "
            "FROM quotas ORDER BY id ASC"
        ).fetchall()
    return {(row["provider_key"], row["limit_key"]): dict(row) for row in rows}


def _wait_for_in_flight_clear(database: Path, provider_key: str, *, timeout: float = 2.0) -> None:
    flight_key = (str(database.resolve()), provider_key)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with quotas._IN_FLIGHT_LOCK:
            if flight_key not in quotas._IN_FLIGHT_POLLS:
                return
        time.sleep(0.01)
    with quotas._IN_FLIGHT_LOCK:
        assert flight_key not in quotas._IN_FLIGHT_POLLS, f"in-flight entry leaked for {flight_key}"


def test_parallel_collectors_run_concurrently_with_sorted_order(tmp_path: Path) -> None:
    database = tmp_path / "spend.db"
    initialize(database)

    # A 3-party barrier guarantees all 3 collectors are executing simultaneously
    # (sequential execution would time out and raise BrokenBarrierError).
    barrier = threading.Barrier(3)

    def concurrent_collector(provider: str, limit: str, pct: float):
        def collect() -> list[QuotaSample]:
            barrier.wait(timeout=1.5)
            return [_pct_sample(provider, limit, pct)]

        return collect

    # Pass providers in deliberately unsorted order to verify deterministic output ordering.
    collectors = {
        "opencode": concurrent_collector("opencode", "5h", 11.0),
        "codex": concurrent_collector("codex", "weekly", 22.0),
        "claude-code": concurrent_collector("claude-code", "5h", 33.0),
    }

    started = time.monotonic()
    result = poll_quotas(database, collectors=collectors, now=lambda: POLLED_1, lane_timeout=5.0)
    elapsed = time.monotonic() - started

    assert elapsed < 1.5, f"expected parallel execution (<1.5s), took {elapsed:.3f}s"
    assert result["polledProviders"] == ["claude-code", "codex", "opencode"]
    assert result["providers"] == ["claude-code", "codex", "opencode"]
    assert result["deferredProviders"] == []

    rows = _quota_rows(database)
    assert rows[("claude-code", "5h")]["pct"] == 33.0
    assert rows[("codex", "weekly")]["pct"] == 22.0
    assert rows[("opencode", "5h")]["pct"] == 11.0


def test_hanging_collector_times_out_without_blocking_fast_lanes(tmp_path: Path) -> None:
    database = tmp_path / "spend.db"
    initialize(database)

    release = threading.Event()
    started_grok = threading.Event()
    clock = FakeClock()
    lanes = QuotaLaneScheduler(clock=clock)

    def hung_grok() -> list[QuotaSample]:
        started_grok.set()
        release.wait(timeout=5.0)
        return [_pct_sample("grok", "weekly", 99.0)]

    collectors = {
        "grok": hung_grok,
        "codex": lambda: [_pct_sample("codex", "weekly", 41.0)],
        "opencode": lambda: [
            _pct_sample("opencode", "5h", 12.0),
            _pct_sample("opencode", "weekly", 24.0),
        ],
    }

    try:
        t0 = time.monotonic()
        result = poll_quotas(
            database,
            collectors=collectors,
            now=lambda: POLLED_1,
            lanes=lanes,
            activity=lambda _p: True,
            lane_timeout=0.15,
        )
        elapsed = time.monotonic() - t0

        assert started_grok.wait(timeout=1.0)
        assert elapsed < 1.5, f"hung lane should time out well before 5s wait, took {elapsed:.3f}s"
        assert result["polledProviders"] == ["codex", "grok", "opencode"]

        rows = _quota_rows(database)
        assert rows[("codex", "weekly")]["unit"] == "pct"
        assert rows[("codex", "weekly")]["pct"] == 41.0
        assert rows[("opencode", "5h")]["pct"] == 12.0
        assert rows[("opencode", "weekly")]["pct"] == 24.0

        grok_row = rows[("grok", "weekly")]
        assert grok_row["unit"] == "unavailable"
        assert grok_row["pct"] is None
        _, reason = split_quota_label(grok_row["label"])
        assert reason == QUOTA_LANE_TIMEOUT_REASON

        assert lanes.failure_backoff_seconds("grok") == FAILURE_BACKOFF_MIN_SECONDS
        assert lanes.backoff_seconds("grok") == 0.0
        assert lanes.failure_backoff_seconds("codex") is None
        assert lanes.failure_backoff_seconds("opencode") is None
    finally:
        release.set()
        _wait_for_in_flight_clear(database, "grok")


def test_single_hanging_collector_honours_env_lane_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "spend.db"
    initialize(database)
    monkeypatch.setenv("BURNRATE_QUOTA_LANE_TIMEOUT_SECONDS", "0.12")

    release = threading.Event()

    def hung_grok() -> list[QuotaSample]:
        release.wait(timeout=5.0)
        return [_pct_sample("grok", "weekly", 50.0)]

    try:
        t0 = time.monotonic()
        result = poll_quotas(database, collectors={"grok": hung_grok}, now=lambda: POLLED_1)
        elapsed = time.monotonic() - t0

        assert elapsed < 1.5
        assert result["polledProviders"] == ["grok"]
        grok_row = _quota_rows(database)[("grok", "weekly")]
        assert grok_row["unit"] == "unavailable"
        _, reason = split_quota_label(grok_row["label"])
        assert reason == QUOTA_LANE_TIMEOUT_REASON
    finally:
        release.set()
        _wait_for_in_flight_clear(database, "grok")


def test_hung_lane_deduplication_skips_duplicate_spawn_and_resumes_after_release(
    tmp_path: Path,
) -> None:
    database = tmp_path / "spend.db"
    initialize(database)

    release = threading.Event()
    entered = threading.Event()
    calls_lock = threading.Lock()
    calls = {"grok": 0, "codex": 0}
    clock = FakeClock()
    lanes = QuotaLaneScheduler(clock=clock)

    def grok_collector() -> list[QuotaSample]:
        with calls_lock:
            calls["grok"] += 1
            attempt = calls["grok"]
        entered.set()
        if attempt == 1:
            release.wait(timeout=5.0)
        return [_pct_sample("grok", "weekly", 77.0)]

    def codex_collector() -> list[QuotaSample]:
        with calls_lock:
            calls["codex"] += 1
            count = calls["codex"]
        return [_pct_sample("codex", "weekly", float(count * 10))]

    collectors = {"grok": grok_collector, "codex": codex_collector}

    try:
        # Tick 1: grok hangs and times out; codex succeeds.
        poll_quotas(
            database,
            collectors=collectors,
            now=lambda: POLLED_1,
            lanes=lanes,
            activity=lambda _p: True,
            lane_timeout=0.15,
        )
        assert entered.wait(timeout=1.0)
        assert calls["grok"] == 1
        assert calls["codex"] == 1
        assert lanes.failure_backoff_seconds("grok") == 30.0

        # Advance past initial 30s failure backoff while the first invocation is STILL hung.
        clock.now += 30.0
        assert lanes.due("grok")

        t0 = time.monotonic()
        poll_quotas(
            database,
            collectors=collectors,
            now=lambda: POLLED_2,
            lanes=lanes,
            activity=lambda _p: True,
            lane_timeout=2.5,
        )
        second_elapsed = time.monotonic() - t0

        # Deduplicated: grok was NOT invoked a second time, tick 2 did not wait 2.5s,
        # and failure backoff escalated from 30s -> 60s.
        assert calls["grok"] == 1
        assert calls["codex"] == 2
        assert second_elapsed < 1.5
        assert lanes.failure_backoff_seconds("grok") == 60.0
        assert _quota_rows(database)[("codex", "weekly")]["pct"] == 20.0

        # Even an unscheduled explicit-collectors poll deduplicates while still hung.
        poll_quotas(
            database,
            collectors=collectors,
            now=lambda: POLLED_2,
            lane_timeout=0.5,
        )
        assert calls["grok"] == 1

        # Now release the hung worker and confirm _IN_FLIGHT_POLLS cleans itself up.
        release.set()
        _wait_for_in_flight_clear(database, "grok")

        # Tick 3: advance past 60s failure backoff; grok now runs cleanly and clears backoff.
        clock.now += 60.0
        poll_quotas(
            database,
            collectors=collectors,
            now=lambda: POLLED_3,
            lanes=lanes,
            activity=lambda _p: True,
            lane_timeout=1.0,
        )
        assert calls["grok"] == 2
        assert lanes.failure_backoff_seconds("grok") is None
        grok_row = _quota_rows(database)[("grok", "weekly")]
        assert grok_row["unit"] == "pct"
        assert grok_row["pct"] == 77.0
    finally:
        release.set()
        _wait_for_in_flight_clear(database, "grok")


def test_unhandled_collector_error_preserves_copy_and_records_failure_backoff(tmp_path: Path) -> None:
    database = tmp_path / "spend.db"
    initialize(database)
    clock = FakeClock()
    lanes = QuotaLaneScheduler(clock=clock)

    def broken() -> list[QuotaSample]:
        raise RuntimeError("sensitive https://secret-token.example/path")

    poll_quotas(
        database,
        collectors={"grok": broken},
        now=lambda: POLLED_1,
        lanes=lanes,
        activity=lambda _p: True,
    )
    row = _quota_rows(database)[("grok", "weekly")]
    assert row["unit"] == "unavailable"
    _, reason = split_quota_label(row["label"])
    assert reason == QUOTA_COLLECTION_FAILED_REASON
    assert lanes.failure_backoff_seconds("grok") == FAILURE_BACKOFF_MIN_SECONDS
    assert lanes.backoff_seconds("grok") == 0.0


def test_quota_lane_scheduler_failure_backoff_progression_nudge_and_429_separation() -> None:
    clock = FakeClock()
    lanes = QuotaLaneScheduler(clock=clock)

    assert lanes.failure_backoff_seconds("opencode") is None
    assert lanes.backoff_seconds("opencode") == 0.0

    expected_steps = [30.0, 60.0, 120.0, 240.0, 480.0, 600.0, 600.0]
    for step in expected_steps:
        wait = lanes.record_failure("opencode", active=True)
        assert wait == step
        assert lanes.failure_backoff_seconds("opencode") == step
        assert lanes.backoff_seconds("opencode") == 0.0, "failure backoff must never touch 429 _backoff"
        # Even while active, the lane must stay deferred until failure backoff elapses.
        clock.now += step - 1.0
        assert not lanes.due("opencode", active=True)
        clock.now += 1.0
        assert lanes.due("opencode", active=True)

    assert lanes.failure_backoff_seconds("opencode") == FAILURE_BACKOFF_MAX_SECONDS

    # record(..., failed=True) also drives failure backoff cleanly.
    lanes.record("grok", [], active=False, failed=True)
    assert lanes.failure_backoff_seconds("grok") == 30.0
    lanes.record("grok", [], active=False, failed=True)
    assert lanes.failure_backoff_seconds("grok") == 60.0

    # A successful poll clears failure backoff and restores normal cadence.
    lanes.record("opencode", [_pct_sample("opencode")], active=True)
    assert lanes.failure_backoff_seconds("opencode") is None
    clock.now += 29.0
    assert not lanes.due("opencode", active=True)
    clock.now += 1.0
    assert lanes.due("opencode", active=True)

    # Set up one lane in failure backoff and another in HTTP 429 throttle backoff.
    lanes.record_failure("opencode", active=False)
    lanes.record_failure("opencode", active=False)
    assert lanes.failure_backoff_seconds("opencode") == 60.0
    assert not lanes.due("opencode", active=True)

    throttled = [
        QuotaSample("claude-code", "weekly", "w", "unavailable", "fixture", throttle_seconds=120.0)
    ]
    lanes.record("claude-code", throttled, active=True)
    assert lanes.backoff_seconds("claude-code") == 120.0
    assert lanes.failure_backoff_seconds("claude-code") is None
    assert not lanes.due("claude-code", active=True)

    # Automatic background nudge preserves exponential failure backoff AND HTTP 429 backoff.
    lanes.nudge()
    assert lanes.failure_backoff_seconds("opencode") == 60.0
    assert lanes.due("opencode", active=True) is False
    assert lanes.failure_backoff_seconds("grok") == 60.0
    assert lanes.due("grok", active=True) is False
    assert lanes.backoff_seconds("claude-code") == 120.0
    assert lanes.due("claude-code", active=True) is False

    # Explicit manual nudge bypasses failure backoff while still respecting HTTP 429 backoff.
    lanes.nudge(reset_failure_backoff=True)
    assert lanes.failure_backoff_seconds("opencode") is None
    assert lanes.due("opencode", active=False) is True
    assert lanes.failure_backoff_seconds("grok") is None
    assert lanes.due("grok", active=False) is True
    assert lanes.backoff_seconds("claude-code") == 120.0
    assert lanes.due("claude-code", active=True) is False


def test_concurrent_zai_accepted_key_stress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("Z_AI_API_KEY", raising=False)
    auth = tmp_path / ".local" / "share" / "opencode" / "auth.json"
    auth.parent.mkdir(parents=True)
    auth.write_text(json.dumps({"zai-coding-plan": {"key": "stale-key"}}), encoding="utf-8")
    agent = tmp_path / ".config" / "glm-acp-agent" / "credentials.json"
    agent.parent.mkdir(parents=True)
    agent.write_text(json.dumps({"z_ai_api_key": "good-key"}), encoding="utf-8")

    monkeypatch.setattr("spend_app.limits.Path.home", lambda: tmp_path)
    monkeypatch.setattr("spend_app.limits._opencode_credential", lambda _integration: None)
    monkeypatch.setattr("spend_app.limits.authorize", lambda _cap: (True, ""))
    with limits._ZAI_ACCEPTED_KEY_LOCK:
        previous = limits._ZAI_ACCEPTED_KEY["key"]
        limits._ZAI_ACCEPTED_KEY["key"] = None

    active_key_lock = threading.Lock()
    active_key = {"current": "good-key"}

    def fake_get(*_args, **kwargs):
        token = kwargs["headers"]["Authorization"]
        request = httpx.Request("GET", limits.ZAI_QUOTA_URL)
        with active_key_lock:
            expected = active_key["current"]
        if token != expected:
            return httpx.Response(
                200,
                request=request,
                json={"code": 1000, "msg": "Authentication Failed", "success": False},
            )
        return httpx.Response(
            200,
            request=request,
            json={
                "code": 200,
                "success": True,
                "data": {
                    "limits": [
                        {"number": 5, "usage": 28_000, "currentValue": 2_800, "percentage": 10},
                        {"number": 1, "usage": 140_000, "currentValue": 14_000, "percentage": 10},
                    ]
                },
            },
        )

    monkeypatch.setattr("spend_app.limits.httpx.get", fake_get)

    try:
        def worker(idx: int) -> dict:
            if idx == 12:
                with active_key_lock:
                    active_key["current"] = "stale-key"
            return limits._zai_limits_uncached()

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(worker, range(32)))

        assert all(res["status"] == "exact" for res in results)
        with limits._ZAI_ACCEPTED_KEY_LOCK:
            assert limits._ZAI_ACCEPTED_KEY["key"] in {"good-key", "stale-key"}
    finally:
        with limits._ZAI_ACCEPTED_KEY_LOCK:
            limits._ZAI_ACCEPTED_KEY["key"] = previous


def _setup_fake_traycer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    limits.reset_traycer_profile_breaker()
    executable = (
        tmp_path / ".traycer" / "cli" / "bin" / ("traycer.exe" if os.name == "nt" else "traycer")
    )
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.write_bytes(b"fixture")
    monkeypatch.setattr("spend_app.limits.Path.home", lambda: tmp_path)
    monkeypatch.setattr("spend_app.limits._traycer_sender", lambda: ("epic-1", "agent-1"))
    monkeypatch.setenv("BURNRATE_ENABLE_TRAYCER_CLI", "1")


def _track_traycer_waiters(monkeypatch: pytest.MonkeyPatch, expected_waiters: int) -> threading.Event:
    """Instrument _TraycerInFlight.event.wait so tests release deterministically once waiters join."""
    all_waiting = threading.Event()
    waiter_lock = threading.Lock()
    waiter_count = 0
    real_cls = limits._TraycerInFlight

    class _TrackedEvent:
        def __init__(self) -> None:
            self._inner = threading.Event()

        def set(self) -> None:
            self._inner.set()

        def wait(self, timeout: float | None = None) -> bool:
            nonlocal waiter_count
            with waiter_lock:
                waiter_count += 1
                if waiter_count >= expected_waiters:
                    all_waiting.set()
            return self._inner.wait(timeout=timeout)

    class _TrackedInFlight(real_cls):
        def __init__(self) -> None:
            super().__init__()
            self.event = _TrackedEvent()  # type: ignore[assignment]

    monkeypatch.setattr(limits, "_TraycerInFlight", _TrackedInFlight)
    return all_waiting


def test_traycer_profile_rate_limits_single_flight_same_harness_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_fake_traycer(tmp_path, monkeypatch)
    waiter_joined = _track_traycer_waiters(monkeypatch, expected_waiters=1)

    entered = threading.Event()
    release = threading.Event()
    calls_lock = threading.Lock()
    calls: list[str] = []

    def fake_run(command, **_kwargs):
        harness = command[-3]
        with calls_lock:
            calls.append(harness)
        entered.set()
        release.wait(timeout=5.0)
        payload = {"type": "result", "status": "ok", "data": {"rateLimits": {"available": True}, "harness": harness}}
        return SimpleNamespace(stdout=json.dumps(payload) + "\n")

    monkeypatch.setattr("spend_app.limits.subprocess.run", fake_run)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(limits._traycer_profile_rate_limits, "claude")
            assert entered.wait(timeout=2.0)
            f2 = pool.submit(limits._traycer_profile_rate_limits, "claude")
            assert waiter_joined.wait(timeout=2.0)
            release.set()
            r1 = f1.result(timeout=2.0)
            r2 = f2.result(timeout=2.0)

        assert calls == ["claude"], f"expected single subprocess invocation, got {calls}"
        assert r1 == r2
        assert r1 is not r2
        assert r1["harness"] == "claude"
        with limits._TRAYCER_PROFILE_LOCK:
            assert limits._TRAYCER_PROFILE_IN_FLIGHT == {}
    finally:
        release.set()
        limits.reset_traycer_profile_breaker()


def test_traycer_profile_rate_limits_single_flight_failure_unblocks_waiters_and_trips_breaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_fake_traycer(tmp_path, monkeypatch)
    waiters_joined = _track_traycer_waiters(monkeypatch, expected_waiters=2)

    entered = threading.Event()
    release = threading.Event()
    calls_lock = threading.Lock()
    calls: list[str] = []

    def failing_run(command, **_kwargs):
        with calls_lock:
            calls.append(command[-3])
        entered.set()
        release.wait(timeout=5.0)
        return SimpleNamespace(stdout='{"type":"result","status":"error"}\n')

    monkeypatch.setattr("spend_app.limits.subprocess.run", failing_run)

    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_claude_1 = pool.submit(limits._traycer_profile_rate_limits, "claude")
            assert entered.wait(timeout=2.0)
            # Both a duplicate same-harness waiter and a concurrent grok lane join while in flight.
            f_claude_2 = pool.submit(limits._traycer_profile_rate_limits, "claude")
            f_grok = pool.submit(limits._traycer_profile_rate_limits, "grok")
            assert waiters_joined.wait(timeout=2.0)
            release.set()

            for fut in (f_claude_1, f_claude_2, f_grok):
                with pytest.raises(RuntimeError):
                    fut.result(timeout=2.0)

        assert calls == ["claude"], (
            f"expected only one failing subprocess across concurrent claude+grok callers, got {calls}"
        )
        with limits._TRAYCER_PROFILE_LOCK:
            assert limits._TRAYCER_PROFILE_IN_FLIGHT == {}
    finally:
        release.set()
        limits.reset_traycer_profile_breaker()


def test_traycer_profile_rate_limits_serializes_distinct_harnesses_when_healthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_fake_traycer(tmp_path, monkeypatch)

    state_lock = threading.Lock()
    active_count = 0
    max_concurrent = 0
    barrier = threading.Barrier(2)

    def tracked_run(command, **_kwargs):
        nonlocal active_count, max_concurrent
        harness = command[-3]
        with state_lock:
            active_count += 1
            max_concurrent = max(max_concurrent, active_count)
        try:
            time.sleep(0.08)
            payload = {"type": "result", "status": "ok", "data": {"harness": harness}}
            return SimpleNamespace(stdout=json.dumps(payload) + "\n")
        finally:
            with state_lock:
                active_count -= 1

    monkeypatch.setattr("spend_app.limits.subprocess.run", tracked_run)

    def call(harness: str) -> dict:
        barrier.wait(timeout=2.0)
        return limits._traycer_profile_rate_limits(harness)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_claude = pool.submit(call, "claude")
            f_grok = pool.submit(call, "grok")
            assert f_claude.result(timeout=3.0) == {"harness": "claude"}
            assert f_grok.result(timeout=3.0) == {"harness": "grok"}
        assert max_concurrent == 1, "claude and grok must never spawn two traycer subprocesses concurrently"
    finally:
        limits.reset_traycer_profile_breaker()


def test_concurrent_database_lanes_access_is_thread_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_paths = [tmp_path / f"db_{idx}.db" for idx in range(4)]
    for path in db_paths:
        initialize(path)

    # Exercise poll_quotas(..., collectors=None) so it initializes/reads _DATABASE_LANES,
    # while stubbing default_quota_collectors and _sync_after_update for fast isolation.
    monkeypatch.setattr(
        quotas,
        "default_quota_collectors",
        lambda _path: {"codex": lambda: [_pct_sample("codex", "weekly", 15.0)]},
    )
    monkeypatch.setattr(quotas, "_sync_after_update", lambda *_args, **_kwargs: None)

    resolved_keys = [str(p.resolve()) for p in db_paths]
    try:
        with quotas._DATABASE_LANES_LOCK:
            for key in resolved_keys:
                quotas._DATABASE_LANES.pop(key, None)

        def worker(i: int) -> None:
            path = db_paths[i % len(db_paths)]
            nudge_quota_lanes(path)
            poll_quotas(path, now=lambda: POLLED_1, activity=lambda _p: False, lane_timeout=2.0)
            nudge_quota_lanes(path, "codex")

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(worker, i) for i in range(24)]
            for fut in futures:
                fut.result(timeout=10.0)

        with quotas._DATABASE_LANES_LOCK:
            for key in resolved_keys:
                assert isinstance(quotas._DATABASE_LANES.get(key), QuotaLaneScheduler)
    finally:
        with quotas._DATABASE_LANES_LOCK:
            for key in resolved_keys:
                quotas._DATABASE_LANES.pop(key, None)


# ---------------------------------------------------------------------------
# Round 1 regression tests: healthy overlap coalescing, >6 lanes without
# starvation, daemon threads, lock-free nudge_quota_lanes, and bounded Traycer
# ---------------------------------------------------------------------------


def test_overlapping_healthy_poll_quotas_coalesce_without_false_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "coalesce.db"
    initialize(database)

    entered = threading.Event()
    release = threading.Event()
    caller2_coalesced = threading.Event()
    calls_lock = threading.Lock()
    calls = {"codex": 0}
    clock = FakeClock()
    lanes = QuotaLaneScheduler(clock=clock)

    real_submit = quotas._submit_lane
    submit_count = 0

    def spy_submit(flight_key, collector, *, timeout=quotas.QUOTA_LANE_TIMEOUT_SECONDS):
        nonlocal submit_count
        fut = real_submit(flight_key, collector, timeout=timeout)
        with calls_lock:
            submit_count += 1
            if submit_count >= 2:
                caller2_coalesced.set()
        return fut

    monkeypatch.setattr(quotas, "_submit_lane", spy_submit)

    def codex_collector() -> list[QuotaSample]:
        with calls_lock:
            calls["codex"] += 1
        entered.set()
        release.wait(timeout=5.0)
        return [_pct_sample("codex", "weekly", 42.0)]

    collectors = {"codex": codex_collector}

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(
                poll_quotas,
                database,
                collectors=collectors,
                now=lambda: POLLED_1,
                lanes=lanes,
                activity=lambda _p: True,
                lane_timeout=5.0,
            )
            assert entered.wait(timeout=2.0)
            # Second concurrent caller (e.g. /api/spend/quotas/refresh) overlaps while healthy
            f2 = pool.submit(
                poll_quotas,
                database,
                collectors=collectors,
                now=lambda: POLLED_2,
                lanes=lanes,
                activity=lambda _p: True,
                lane_timeout=5.0,
            )
            assert caller2_coalesced.wait(timeout=2.0)
            release.set()
            res1 = f1.result(timeout=5.0)
            res2 = f2.result(timeout=5.0)

        assert calls["codex"] == 1, "overlapping healthy poll_quotas must coalesce onto one collector run"
        assert res1["polledProviders"] == ["codex"]
        assert res2["polledProviders"] == ["codex"]
        assert lanes.failure_backoff_seconds("codex") is None

        rows = _quota_rows(database)
        assert rows[("codex", "weekly")]["unit"] == "pct"
        assert rows[("codex", "weekly")]["pct"] == 42.0
    finally:
        release.set()
        _wait_for_in_flight_clear(database, "codex")


def test_six_hung_lanes_do_not_starve_seventh_healthy_lane(tmp_path: Path) -> None:
    database = tmp_path / "no_starvation.db"
    initialize(database)

    release = threading.Event()
    hung_barrier = threading.Barrier(6)
    daemon_flags: dict[str, bool] = {}
    flags_lock = threading.Lock()

    def make_hung(name: str):
        def collect() -> list[QuotaSample]:
            with flags_lock:
                daemon_flags[name] = threading.current_thread().daemon
            hung_barrier.wait(timeout=2.0)
            release.wait(timeout=5.0)
            return [_pct_sample(name, "weekly", 99.0)]

        return collect

    def make_healthy(name: str, pct: float):
        def collect() -> list[QuotaSample]:
            with flags_lock:
                daemon_flags[name] = threading.current_thread().daemon
            return [_pct_sample(name, "weekly", pct)]

        return collect

    collectors = {f"hung-{idx}": make_hung(f"hung-{idx}") for idx in range(1, 7)}
    collectors["codex"] = make_healthy("codex", 31.0)
    collectors["healthy-8"] = make_healthy("healthy-8", 64.0)

    try:
        t0 = time.monotonic()
        result = poll_quotas(
            database,
            collectors=collectors,
            now=lambda: POLLED_1,
            lane_timeout=0.3,
        )
        elapsed = time.monotonic() - t0

        assert elapsed < 1.5
        assert len(result["polledProviders"]) == 8
        rows = _quota_rows(database)
        assert rows[("codex", "weekly")]["unit"] == "pct"
        assert rows[("codex", "weekly")]["pct"] == 31.0
        assert rows[("healthy-8", "weekly")]["unit"] == "pct"
        assert rows[("healthy-8", "weekly")]["pct"] == 64.0
        assert daemon_flags.get("codex") is True
        assert daemon_flags.get("healthy-8") is True
        assert all(daemon_flags.get(f"hung-{i}") is True for i in range(1, 7))
    finally:
        release.set()
        for idx in range(1, 7):
            _wait_for_in_flight_clear(database, f"hung-{idx}")


def test_nudge_quota_lanes_does_not_hold_cache_lock_during_db_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import claude_accounts, opencode_profiles

    db_path = tmp_path / "nudge_lock.db"
    initialize(db_path)

    lock_was_free: list[str] = []

    def _assert_cache_lock_free(label: str) -> None:
        acquired = limits._CACHE_LOCK.acquire(blocking=False)
        assert acquired, f"_CACHE_LOCK was held while running DB lookup for {label}!"
        limits._CACHE_LOCK.release()
        lock_was_free.append(label)

    def spy_codex(provider_key, database_path=None):
        del database_path
        _assert_cache_lock_free(f"codex:{provider_key}")
        return provider_key == "custom-codex"

    def spy_claude(provider_key, database_path=None):
        del database_path
        _assert_cache_lock_free(f"claude:{provider_key}")
        return provider_key == "claude-work"

    def spy_opencode(provider_key, database_path=None):
        del database_path
        _assert_cache_lock_free(f"opencode:{provider_key}")
        return provider_key == "opencode-work"

    monkeypatch.setattr(quotas, "_is_codex_profile_key", spy_codex)
    monkeypatch.setattr(claude_accounts, "is_account_key", spy_claude)
    monkeypatch.setattr(opencode_profiles, "is_profile_key", spy_opencode)

    with limits._CACHE_LOCK:
        limits._CACHE["codex_quota_poll:custom-codex:scope"] = (time.monotonic(), {"k": 1})
        limits._CACHE["claude_account_poll:claude-work"] = (time.monotonic(), {"k": 2})
        limits._CACHE["opencode_go_profile_poll:opencode-work"] = (time.monotonic(), {"k": 3})

    nudge_quota_lanes(db_path, "custom-codex")
    nudge_quota_lanes(db_path, "claude-work")
    nudge_quota_lanes(db_path, "opencode-work")

    assert "codex:custom-codex" in lock_was_free
    assert "claude:claude-work" in lock_was_free
    assert "opencode:opencode-work" in lock_was_free
    with limits._CACHE_LOCK:
        assert "codex_quota_poll:custom-codex:scope" not in limits._CACHE
        assert "claude_account_poll:claude-work" not in limits._CACHE
        assert "opencode_go_profile_poll:opencode-work" not in limits._CACHE


def test_traycer_profile_rate_limits_wait_other_bounded_and_coalesced_copies_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_fake_traycer(tmp_path, monkeypatch)
    monkeypatch.setattr(limits, "TRAYCER_PROFILE_WAIT_OTHER_TIMEOUT_SECONDS", 0.12)
    waiter_joined = _track_traycer_waiters(monkeypatch, expected_waiters=2)

    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []
    calls_lock = threading.Lock()

    def slow_claude(command, **_kwargs):
        harness = command[-3]
        with calls_lock:
            calls.append(harness)
        entered.set()
        release.wait(timeout=5.0)
        payload = {
            "type": "result",
            "status": "ok",
            "data": {"harness": harness, "nested": {"count": 1}},
        }
        return SimpleNamespace(stdout=json.dumps(payload) + "\n")

    monkeypatch.setattr("spend_app.limits.subprocess.run", slow_claude)

    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_claude_1 = pool.submit(limits._traycer_profile_rate_limits, "claude")
            assert entered.wait(timeout=2.0)

            # Another harness ("grok") raises TimeoutError cleanly instead of returning {}
            t0 = time.monotonic()
            with pytest.raises(TimeoutError, match="timed out"):
                limits._traycer_profile_rate_limits("grok")
            grok_elapsed = time.monotonic() - t0
            assert grok_elapsed < 1.5
            # Must not trip the breaker for a slow-but-healthy other harness
            with limits._TRAYCER_PROFILE_LOCK:
                assert limits._TRAYCER_PROFILE_BREAKER["until"] == 0.0

            # Same-harness caller coalesces and receives an isolated deepcopy
            f_claude_2 = pool.submit(limits._traycer_profile_rate_limits, "claude")
            assert waiter_joined.wait(timeout=2.0)
            release.set()

            r1 = f_claude_1.result(timeout=2.0)
            r2 = f_claude_2.result(timeout=2.0)

        assert calls == ["claude"]
        assert r1 == r2
        r1["nested"]["count"] = 999
        assert r2["nested"]["count"] == 1
    finally:
        release.set()
        limits.reset_traycer_profile_breaker()


# ---------------------------------------------------------------------------
# Round 2 regression tests: background nudge backoff preservation, Traycer
# wait_same/wait_other TimeoutError -> poll_quotas failure backoff, and
# lock-free QuotaLaneScheduler due()/nudge() profile lookups
# ---------------------------------------------------------------------------


def test_background_nudge_quota_lanes_preserves_failure_backoff_while_manual_resets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import api, scheduler as sched_mod
    from spend_app.config import ROOT, Settings
    from tests_spend.local_client_fixture import local_client

    monkeypatch.delenv("BURNRATE_CLOUD_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)

    db_path = tmp_path / "nudge_backoff.db"
    initialize(db_path)
    clock = FakeClock()
    lanes = QuotaLaneScheduler(clock=clock)
    lanes.record_failure("grok", active=True)
    lanes.record_failure("grok", active=True)
    assert lanes.failure_backoff_seconds("grok") == 60.0
    assert not lanes.due("grok", active=True)

    db_key = str(db_path.resolve())
    with quotas._DATABASE_LANES_LOCK:
        previous = quotas._DATABASE_LANES.get(db_key)
        quotas._DATABASE_LANES[db_key] = lanes

    settings = Settings(
        database_path=db_path,
        pricing_path=ROOT / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40_000,
    )
    try:
        # Automatic background nudges (poll_activity / scheduler._after_source_written)
        # MUST NOT clear exponential failure backoff or advance _next_due.
        nudge_quota_lanes(db_path)
        nudge_quota_lanes(db_path, "grok")
        sched_mod._after_source_written("grok_local", settings)
        assert lanes.failure_backoff_seconds("grok") == 60.0
        assert not lanes.due("grok", active=True)

        # Explicit manual nudge resets failure backoff and schedules immediately.
        nudge_quota_lanes(db_path, "grok", reset_failure_backoff=True)
        assert lanes.failure_backoff_seconds("grok") is None
        assert lanes.due("grok", active=False) is True

        # Re-apply failure backoff and verify POST /api/spend/quotas/refresh passes reset_failure_backoff=True
        lanes.record_failure("grok", active=True)
        assert lanes.failure_backoff_seconds("grok") == 30.0
        nudge_kwargs: list[dict] = []
        real_nudge = quotas.nudge_quota_lanes

        def spy_nudge(*args, **kwargs):
            nudge_kwargs.append(dict(kwargs))
            return real_nudge(*args, **kwargs)

        monkeypatch.setattr(quotas, "nudge_quota_lanes", spy_nudge)
        monkeypatch.setattr(quotas, "poll_quotas", lambda **_k: {"polledProviders": []})
        monkeypatch.setattr("spend_app.setup_wizard.maybe_run_configured_spoke_sync", lambda *_a, **_k: None)

        app = api.create_app(settings, enable_scheduler=False)
        client = local_client(app, db_path)
        resp = client.post("/api/spend/quotas/refresh", headers={"X-BURNRATE-Request": "1"})
        assert resp.status_code == 200
        assert nudge_kwargs == [{"database_path": db_path, "reset_failure_backoff": True}]
        assert lanes.failure_backoff_seconds("grok") is None
        assert lanes.due("grok", active=False) is True
    finally:
        with quotas._DATABASE_LANES_LOCK:
            if previous is None:
                quotas._DATABASE_LANES.pop(db_key, None)
            else:
                quotas._DATABASE_LANES[db_key] = previous


def test_traycer_wait_timeouts_report_error_and_trigger_failure_backoff_in_poll_quotas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_fake_traycer(tmp_path, monkeypatch)
    monkeypatch.setattr(limits, "TRAYCER_PROFILE_WAIT_OTHER_TIMEOUT_SECONDS", 0.08)

    entered = threading.Event()
    release = threading.Event()

    def hung_traycer(command, **_kwargs):
        del command
        entered.set()
        release.wait(timeout=5.0)
        return SimpleNamespace(stdout='{"type":"result","status":"ok","data":{"rateLimits":{"available":true}}}\n')

    monkeypatch.setattr("spend_app.limits.subprocess.run", hung_traycer)
    monkeypatch.setattr(limits, "GROK_LOG_PATH", tmp_path / "absent_grok_unified.jsonl")
    monkeypatch.setattr(quotas, "_claude_desktop_limits_uncached", lambda: (_ for _ in ()).throw(RuntimeError("no desktop")))
    monkeypatch.setattr(quotas, "_claude_limits_uncached", lambda: {"status": "unavailable", "windows": [], "detail": "no cache"})
    monkeypatch.setattr(limits, "_claude_desktop_limits_uncached", lambda: (_ for _ in ()).throw(RuntimeError("no desktop")))
    monkeypatch.setattr(limits, "_claude_limits_uncached", lambda: {"status": "unavailable", "windows": [], "detail": "no cache"})

    db_path = tmp_path / "traycer_timeout.db"
    initialize(db_path)
    clock = FakeClock()
    lanes = QuotaLaneScheduler(clock=clock)

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            # Start an in-flight Traycer probe for "claude" that hangs past wait timeout
            f_inflight = pool.submit(limits._traycer_profile_rate_limits, "claude")
            assert entered.wait(timeout=2.0)

            # 1. Bounded wait_same raises TimeoutError instead of blocking forever
            t0 = time.monotonic()
            with pytest.raises(TimeoutError, match="timed out"):
                limits._traycer_profile_rate_limits("claude")
            assert time.monotonic() - t0 < 1.5

            # 2. _grok_limits_uncached catches wait_other TimeoutError and reports error/timeout (NOT "did not expose")
            grok_payload = limits._grok_limits_uncached(tmp_path / "absent_grok_unified.jsonl")
            assert grok_payload["status"] == "error"
            assert grok_payload.get("timedOut") is True
            assert "timed out" in grok_payload["detail"].lower()
            assert "did not expose" not in grok_payload["detail"].lower()

            # 3. _claude_limits_via_traycer also catches wait_same TimeoutError and reports error/timeout
            claude_payload = limits._claude_limits_via_traycer()
            assert claude_payload["status"] == "error"
            assert claude_payload.get("timedOut") is True
            assert "timed out" in claude_payload["detail"].lower()
            assert "did not expose" not in claude_payload["detail"].lower()

            # 4. poll_quotas with real _grok_quota_collector & _claude_quota_collector triggers failure backoff!
            with limits._CACHE_LOCK:
                limits._CACHE.pop("grok_quota_poll", None)
                limits._CACHE.pop("claude_quota_poll", None)

            poll_quotas(
                db_path,
                collectors={
                    "grok": quotas._grok_quota_collector,
                    "claude-code": quotas._claude_quota_collector,
                },
                now=lambda: POLLED_1,
                lanes=lanes,
                activity=lambda _p: True,
                lane_timeout=5.0,
            )

            assert lanes.failure_backoff_seconds("grok") == FAILURE_BACKOFF_MIN_SECONDS
            assert lanes.failure_backoff_seconds("claude-code") == FAILURE_BACKOFF_MIN_SECONDS
            assert not lanes.due("grok", active=True)
            assert not lanes.due("claude-code", active=True)

            rows = _quota_rows(db_path)
            _, grok_reason = split_quota_label(rows[("grok", "weekly")]["label"])
            assert grok_reason is not None and "timed out" in grok_reason.lower()
            assert "did not expose" not in grok_reason.lower()
            _, claude_reason = split_quota_label(rows[("claude-code", "5h")]["label"])
            assert claude_reason is not None and "timed out" in claude_reason.lower()

            release.set()
            f_inflight.result(timeout=2.0)
    finally:
        release.set()
        limits.reset_traycer_profile_breaker()
        with limits._CACHE_LOCK:
            limits._CACHE.pop("grok_quota_poll", None)
            limits._CACHE.pop("claude_quota_poll", None)


def test_quota_lane_scheduler_does_not_hold_lock_during_sqlite_profile_lookups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from spend_app import claude_accounts, opencode_profiles

    clock = FakeClock()
    lanes = QuotaLaneScheduler(clock=clock)
    lanes.record("custom-unknown-lane", [_pct_sample("custom-unknown-lane")], active=False)

    observed_free: list[str] = []

    def _assert_sched_lock_free(label: str) -> None:
        acquired = lanes._lock.acquire(blocking=False)
        assert acquired, f"QuotaLaneScheduler._lock was held during profile lookup: {label}"
        lanes._lock.release()
        observed_free.append(label)

    monkeypatch.setattr(
        quotas,
        "_is_codex_profile_key",
        lambda key, database_path=None: (_assert_sched_lock_free(f"codex:{key}"), False)[1],
    )
    monkeypatch.setattr(
        claude_accounts,
        "is_account_key",
        lambda key, database_path=None: (_assert_sched_lock_free(f"claude:{key}"), False)[1],
    )
    monkeypatch.setattr(
        opencode_profiles,
        "is_profile_key",
        lambda key, database_path=None: (_assert_sched_lock_free(f"opencode:{key}"), False)[1],
    )

    # due(..., active=True) resolves cadence outside self._lock
    lanes.due("custom-unknown-lane", active=True)
    assert "claude:custom-unknown-lane" in observed_free
    assert "opencode:custom-unknown-lane" in observed_free
    assert "codex:custom-unknown-lane" in observed_free

    # Targeted nudge and broadcast nudge also resolve outside self._lock
    observed_free.clear()
    lanes.nudge("custom-unknown-lane")
    assert "codex:custom-unknown-lane" in observed_free
    assert "claude:custom-unknown-lane" in observed_free

    observed_free.clear()
    lanes.nudge()
    assert "codex:custom-unknown-lane" in observed_free


# ---------------------------------------------------------------------------
# Round 3 regression tests: manual endpoints reset quota failure backoff,
# automatic poll_activity preserves it, and nudge_quota_lanes evicts
# claude_quota_poll from limits._CACHE
# ---------------------------------------------------------------------------


def test_manual_endpoints_reset_quota_failure_backoff_while_automatic_poll_activity_preserves_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import api, db as db_mod, scheduler as sched_mod, setup_wizard
    from spend_app.config import ROOT, Settings
    from tests_spend.local_client_fixture import local_client

    monkeypatch.delenv("BURNRATE_CLOUD_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)

    db_path = tmp_path / "manual_nudge_endpoints.db"
    initialize(db_path)
    clock = FakeClock()
    lanes = QuotaLaneScheduler(clock=clock)
    db_key = str(db_path.resolve())
    with quotas._DATABASE_LANES_LOCK:
        previous = quotas._DATABASE_LANES.get(db_key)
        quotas._DATABASE_LANES[db_key] = lanes

    settings = Settings(
        database_path=db_path,
        pricing_path=ROOT / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40_000,
    )

    nudge_calls: list[dict] = []
    real_nudge = quotas.nudge_quota_lanes

    def spy_nudge(*args, **kwargs):
        nudge_calls.append({"args": args, "kwargs": dict(kwargs)})
        return real_nudge(*args, **kwargs)

    monkeypatch.setattr(quotas, "nudge_quota_lanes", spy_nudge)
    monkeypatch.setattr(quotas, "poll_quotas", lambda **_k: {"polledProviders": []})
    monkeypatch.setattr(setup_wizard, "maybe_run_configured_spoke_sync", lambda *_a, **_k: None)
    monkeypatch.setattr(setup_wizard, "write_consent", lambda switches: ([{"key": "zai", "enabled": True}], None))
    monkeypatch.setattr(setup_wizard, "_build_harness_list", lambda _s: [])

    app = api.create_app(settings, enable_scheduler=False)
    client = local_client(app, db_path)

    def _seed_failure_backoff() -> None:
        lanes.record("grok", [_pct_sample("grok")], active=True)
        lanes.record_failure("grok", active=True)
        lanes.record_failure("grok", active=True)
        assert lanes.failure_backoff_seconds("grok") == 60.0
        assert lanes.due("grok", active=True) is False

    try:
        # 1. Automatic background callers MUST preserve failure backoff (reset_failure_backoff=False).
        _seed_failure_backoff()
        nudge_calls.clear()
        sched_mod._after_source_written("grok_local", settings)
        assert lanes.failure_backoff_seconds("grok") == 60.0
        assert lanes.due("grok", active=True) is False

        # Trigger quotas.poll_activity() automatic nudge (when clearing an unseen live run).
        with connect(db_path) as conn:
            db_mod.upsert_agent_run(
                conn,
                id="stale-run-1",
                name="Grok",
                model_key="grok:grok-4",
                state="running",
                started_at="2026-10-01T11:50:00Z",
                last_seen_at="2026-10-01T11:50:00Z",
            )
        monkeypatch.setattr(quotas, "default_activity_collector", lambda _p: {})
        monkeypatch.setattr(quotas, "_sync_after_update", lambda *_a, **_k: None)
        nudge_calls.clear()
        act_res = quotas.poll_activity(db_path, now=lambda: "2026-10-01T12:00:00Z")
        assert act_res["cleared"] >= 1
        assert len(nudge_calls) == 1
        assert nudge_calls[0]["kwargs"].get("reset_failure_backoff", False) is False
        assert lanes.failure_backoff_seconds("grok") == 60.0
        assert lanes.due("grok", active=True) is False

        # 2. POST /api/sync/trigger passes reset_failure_backoff=True and clears backoff.
        _seed_failure_backoff()
        nudge_calls.clear()
        resp_trigger = client.post("/api/sync/trigger", headers={"X-BURNRATE-Request": "1"})
        assert resp_trigger.status_code == 200, resp_trigger.text
        assert len(nudge_calls) == 1
        assert nudge_calls[0]["kwargs"].get("reset_failure_backoff") is True
        assert lanes.failure_backoff_seconds("grok") is None
        assert lanes.due("grok", active=False) is True

        # 3. POST /api/setup/consent passes reset_failure_backoff=True and clears backoff.
        _seed_failure_backoff()
        nudge_calls.clear()
        resp_consent = client.post(
            "/api/setup/consent",
            headers={"X-BURNRATE-Request": "1"},
            json={"switches": {"zai": True}},
        )
        assert resp_consent.status_code == 200, resp_consent.text
        assert len(nudge_calls) == 1
        assert nudge_calls[0]["kwargs"].get("reset_failure_backoff") is True
        assert lanes.failure_backoff_seconds("grok") is None
        assert lanes.due("grok", active=False) is True

        # 4. POST /api/setup/scan passes reset_failure_backoff=True and clears backoff.
        _seed_failure_backoff()
        nudge_calls.clear()
        resp_scan = client.post("/api/setup/scan", headers={"X-BURNRATE-Request": "1"})
        assert resp_scan.status_code == 200, resp_scan.text
        assert len(nudge_calls) == 1
        assert nudge_calls[0]["kwargs"].get("reset_failure_backoff") is True
        assert lanes.failure_backoff_seconds("grok") is None
        assert lanes.due("grok", active=False) is True
    finally:
        with quotas._DATABASE_LANES_LOCK:
            if previous is None:
                quotas._DATABASE_LANES.pop(db_key, None)
            else:
                quotas._DATABASE_LANES[db_key] = previous


def test_nudge_quota_lanes_evicts_claude_quota_poll_cache(tmp_path: Path) -> None:
    db_path = tmp_path / "claude_cache_evict.db"
    initialize(db_path)

    def _seed_cache() -> None:
        with limits._CACHE_LOCK:
            limits._CACHE["claude_quota_poll"] = (time.monotonic(), {"status": "exact"})
            limits._CACHE["grok_quota_poll"] = (time.monotonic(), {"status": "exact"})

    try:
        # Unrelated provider must NOT evict claude_quota_poll
        _seed_cache()
        nudge_quota_lanes(db_path, "grok")
        with limits._CACHE_LOCK:
            assert "claude_quota_poll" in limits._CACHE
            assert "grok_quota_poll" not in limits._CACHE

        # Global nudge (None) and all Claude provider keys MUST evict claude_quota_poll
        for target_provider in (None, "claude", "claude-code", "claude-code-work"):
            _seed_cache()
            nudge_quota_lanes(db_path, target_provider)
            with limits._CACHE_LOCK:
                assert "claude_quota_poll" not in limits._CACHE, (
                    f"claude_quota_poll was not evicted for provider_key={target_provider!r}"
                )
    finally:
        with limits._CACHE_LOCK:
            limits._CACHE.pop("claude_quota_poll", None)
            limits._CACHE.pop("grok_quota_poll", None)


def test_nudge_quota_lanes_evicts_zai_and_deepseek_caches(tmp_path: Path) -> None:
    db_path = tmp_path / "zai_deepseek_cache_evict.db"
    initialize(db_path)

    def _seed_cache() -> None:
        with limits._CACHE_LOCK:
            limits._CACHE["zai_quota_poll"] = (time.monotonic(), {"status": "exact"})
            limits._CACHE["deepseek_balance_poll"] = (time.monotonic(), {"status": "exact"})
            limits._CACHE["grok_quota_poll"] = (time.monotonic(), {"status": "exact"})

    try:
        # Unrelated provider must NOT evict zai_quota_poll or deepseek_balance_poll
        _seed_cache()
        nudge_quota_lanes(db_path, "grok")
        with limits._CACHE_LOCK:
            assert "zai_quota_poll" in limits._CACHE
            assert "deepseek_balance_poll" in limits._CACHE
            assert "grok_quota_poll" not in limits._CACHE

        # opencode and zai evict zai_quota_poll without evicting deepseek_balance_poll
        for zai_key in ("opencode", "zai"):
            _seed_cache()
            nudge_quota_lanes(db_path, zai_key)
            with limits._CACHE_LOCK:
                assert "zai_quota_poll" not in limits._CACHE, zai_key
                assert "deepseek_balance_poll" in limits._CACHE, zai_key

        # deepseek evicts deepseek_balance_poll without evicting zai_quota_poll
        _seed_cache()
        nudge_quota_lanes(db_path, "deepseek")
        with limits._CACHE_LOCK:
            assert "deepseek_balance_poll" not in limits._CACHE
            assert "zai_quota_poll" in limits._CACHE

        # Global nudge (None) evicts both
        _seed_cache()
        nudge_quota_lanes(db_path, None)
        with limits._CACHE_LOCK:
            assert "zai_quota_poll" not in limits._CACHE
            assert "deepseek_balance_poll" not in limits._CACHE
    finally:
        with limits._CACHE_LOCK:
            limits._CACHE.pop("zai_quota_poll", None)
            limits._CACHE.pop("deepseek_balance_poll", None)
            limits._CACHE.pop("grok_quota_poll", None)




