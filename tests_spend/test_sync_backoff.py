"""Tests for spoke sync exponential backoff, circuit breaker, pending summary, and freshness metadata."""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from spend_app import freshness, setup_wizard, sync, sync_backoff
from spend_app.api import create_app
from spend_app.config import Settings
from spend_app.db import (
    UnpricedUsageEvent,
    UsageEvent,
    connect,
    initialize,
    upsert_unpriced_event,
    upsert_usage_event,
)
from spend_app.local_access import ensure_local_key
from spend_app.pricing import PricingEngine

ROOT = Path(__file__).resolve().parents[1]
HUB_URL = "https://hub.example"
HUB_URL_B = "https://hub-b.example"
TOKEN_A = "br_m_laptop_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
TOKEN_B = "br_m_laptop_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
BASE_NOW = datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _clean_state():
    sync_backoff.reset_spoke_sync_backoff()
    freshness.reset_state()
    freshness.pass_finished({}, [], 1.0, BASE_NOW)
    freshness.pass_finished({}, [], 1.0, BASE_NOW)
    yield
    sync_backoff.reset_spoke_sync_backoff()
    freshness.reset_state()


def _settings(tmp_path: Path, name: str = "spoke.db") -> Settings:
    return Settings(
        database_path=tmp_path / name,
        pricing_path=ROOT / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40000,
    )


def _seed_spoke(
    db_path: Path,
    *,
    hub_url: str = HUB_URL,
    token: str = TOKEN_A,
    last_sync_at: str | None = None,
    last_sync_error: str | None = None,
) -> None:
    initialize(db_path)
    with connect(db_path) as conn:
        state = setup_wizard.read_setup_state(conn)
        state["role"] = "spoke"
        state["computerName"] = "TestSpoke"
        state["spokeConfig"] = {
            **state["spokeConfig"],
            "hubUrl": hub_url,
            "token": token,
            "enabled": True,
            "lastSyncAt": last_sync_at,
            "lastSyncError": last_sync_error,
        }
        setup_wizard.write_setup_state(conn, state)


def _usage_event(raw_id: str, occurred_at: str = "2026-11-01T11:55:00Z") -> UsageEvent:
    return UsageEvent(
        source="codex_local",
        tool_key="codex",
        model_key="openai:gpt-5",
        occurred_at=occurred_at,
        session_id="sess-1",
        project="Proj",
        input_tokens=100,
        cached_input_tokens=0,
        cache_write_tokens=0,
        cache_write_1h_tokens=0,
        output_tokens=20,
        reasoning_tokens=0,
        cost_usd=0.01,
        computed_cost_usd=0.01,
        raw_id=raw_id,
        ingested_at=occurred_at,
    )


def _unpriced_event(raw_id: str, occurred_at: str = "2026-11-01T11:56:00Z") -> UnpricedUsageEvent:
    return UnpricedUsageEvent(
        source="codex_local",
        tool_key="codex",
        model_key="openai:unpriced-model",
        occurred_at=occurred_at,
        session_id="sess-1",
        project="Proj",
        input_tokens=50,
        cached_input_tokens=0,
        cache_write_tokens=0,
        cache_write_1h_tokens=0,
        output_tokens=10,
        reasoning_tokens=0,
        unclassified_tokens=0,
        telemetry_complete=True,
        cost_usd=None,
        raw_id=raw_id,
        ingested_at=occurred_at,
    )


# ---------------------------------------------------------------------------
# 1. Exponential backoff progression, jitter bounds, and max cap
# ---------------------------------------------------------------------------


def test_exponential_backoff_steps_and_900s_cap(tmp_path: Path) -> None:
    db = tmp_path / "backoff.db"
    fp = sync_backoff.token_fingerprint(TOKEN_A)
    expected_steps = [30, 60, 120, 300, 900, 900, 900]
    now = BASE_NOW

    for idx, expected_delay in enumerate(expected_steps, start=1):
        status = sync_backoff.record_spoke_sync_failure(
            db, HUB_URL, fp, "hub_unreachable", now=now, jitter=lambda: 1.0
        )
        assert status["consecutiveFailures"] == idx
        assert status["circuitOpen"] is False
        assert status["lastError"] == "hub_unreachable"
        assert status["nextRetrySeconds"] == expected_delay
        assert status["nextRetryAt"] == (
            (now + timedelta(seconds=expected_delay)).isoformat().replace("+00:00", "Z")
        )
        assert sync_backoff.should_skip_spoke_sync(
            db, HUB_URL, fp, now=now + timedelta(seconds=expected_delay - 1)
        )
        assert not sync_backoff.should_skip_spoke_sync(
            db, HUB_URL, fp, now=now + timedelta(seconds=expected_delay)
        )
        now += timedelta(seconds=expected_delay)

    # Confirm raw token is never stored in memory
    for entry in sync_backoff._STATE.values():
        assert TOKEN_A not in entry.token_fingerprint
        assert entry.token_fingerprint == fp


def test_backoff_jitter_bounds_and_cap_enforcement(tmp_path: Path) -> None:
    db_low = tmp_path / "low.db"
    db_high = tmp_path / "high.db"
    fp = sync_backoff.token_fingerprint(TOKEN_A)

    # Low jitter (0.85) on step 1 (30s) -> 25.5s -> ceil = 26s
    low = sync_backoff.record_spoke_sync_failure(
        db_low, HUB_URL, fp, "sync_failed", now=BASE_NOW, jitter=lambda: 0.85
    )
    assert 25 <= low["nextRetrySeconds"] <= 26

    # High jitter (1.15) on step 1 (30s) -> 34.5s -> ceil = 35s
    high = sync_backoff.record_spoke_sync_failure(
        db_high, HUB_URL, fp, "sync_failed", now=BASE_NOW, jitter=lambda: 1.15
    )
    assert 34 <= high["nextRetrySeconds"] <= 35

    # Advance high jitter DB to 5th failure (base 900s); 900 * 1.15 must stay capped at 900s
    for _ in range(4):
        high = sync_backoff.record_spoke_sync_failure(
            db_high, HUB_URL, fp, "sync_failed", now=BASE_NOW, jitter=lambda: 1.15
        )
    assert high["consecutiveFailures"] == 5
    assert high["nextRetrySeconds"] == 900

    # Default random jitter stays strictly within [0.85, 1.15] bounds across samples
    for i in range(25):
        sample_db = tmp_path / f"sample_{i}.db"
        st = sync_backoff.record_spoke_sync_failure(
            sample_db, HUB_URL, fp, "hub_unreachable", now=BASE_NOW
        )
        assert 25 <= st["nextRetrySeconds"] <= 35


# ---------------------------------------------------------------------------
# 2. HTTP 429 Retry-After honoring (direct + SyncPushError + spoke sync)
# ---------------------------------------------------------------------------


def test_429_retry_after_clamping_and_sync_once_raises_sync_push_error(
    tmp_path: Path, monkeypatch
) -> None:
    db = tmp_path / "rate_limit.db"
    fp = sync_backoff.token_fingerprint(TOKEN_A)

    # Clamping bounds [5, 3600]
    too_small = sync_backoff.record_spoke_sync_failure(
        db, HUB_URL, fp, "sync_failed", retry_after=1, now=BASE_NOW
    )
    assert too_small["nextRetrySeconds"] == 5

    normal = sync_backoff.record_spoke_sync_failure(
        db, HUB_URL, fp, "sync_failed", retry_after=120, now=BASE_NOW
    )
    assert normal["nextRetrySeconds"] == 120

    too_large = sync_backoff.record_spoke_sync_failure(
        db, HUB_URL, fp, "sync_failed", retry_after=99999, now=BASE_NOW
    )
    assert too_large["nextRetrySeconds"] == 3600

    # End-to-end sync_once parsing Retry-After on HTTP 429
    settings = _settings(tmp_path, "push429.db")
    _seed_spoke(settings.database_path)
    pricing = PricingEngine.load(ROOT / "pricing")

    class _RateLimitedClient:
        def post(self, _url, *, json, headers):
            del json, headers
            return httpx.Response(
                429,
                text="Sync rate limit exceeded.",
                headers={"Retry-After": "75"},
            )

    with pytest.raises(sync.SyncPushError) as exc_info:
        sync.sync_once(
            settings,
            pricing,
            hub_url=HUB_URL,
            token=TOKEN_A,
            collect_local=False,
            client=_RateLimitedClient(),
        )
    assert isinstance(exc_info.value, RuntimeError)
    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after == 75
    assert str(exc_info.value).startswith("Sync push failed (429):")

    # End-to-end maybe_run_configured_spoke_sync honors 429 Retry-After and skips subsequent calls
    calls = []

    def _boom_429(*args, **kwargs):
        calls.append(1)
        raise sync.SyncPushError(
            "Sync push failed (429): rate limited", status_code=429, retry_after=90
        )

    monkeypatch.setattr(setup_wizard, "sync_once", _boom_429)
    res1 = setup_wizard.maybe_run_configured_spoke_sync(settings, pricing)
    assert res1 == {"ok": False, "error": "sync_failed"}
    assert len(calls) == 1

    status = sync_backoff.spoke_sync_backoff_status(
        settings.database_path, HUB_URL, sync_backoff.token_fingerprint(TOKEN_A)
    )
    assert status["circuitOpen"] is False
    assert status["consecutiveFailures"] == 1
    assert 85 <= status["nextRetrySeconds"] <= 90

    # Immediate follow-up background call must be skipped with no HTTP attempt
    res2 = setup_wizard.maybe_run_configured_spoke_sync(settings, pricing)
    assert res2 is None
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# 3. hub_rejected (401/403) immediate circuit breaker pause
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [401, 403])
def test_hub_rejected_opens_circuit_immediately(
    status_code: int, tmp_path: Path, monkeypatch
) -> None:
    settings = _settings(tmp_path, f"reject_{status_code}.db")
    _seed_spoke(settings.database_path)
    pricing = PricingEngine.load(ROOT / "pricing")
    calls = []

    def _reject(*args, **kwargs):
        calls.append(1)
        raise sync.SyncPushError(
            f"Sync push failed ({status_code}): invalid machine bearer {TOKEN_A}",
            status_code=status_code,
        )

    monkeypatch.setattr(setup_wizard, "sync_once", _reject)
    res1 = setup_wizard.maybe_run_configured_spoke_sync(settings, pricing)
    assert res1 == {"ok": False, "error": "hub_rejected"}
    assert len(calls) == 1

    fp = sync_backoff.token_fingerprint(TOKEN_A)
    status = sync_backoff.spoke_sync_backoff_status(settings.database_path, HUB_URL, fp)
    assert status["circuitOpen"] is True
    assert status["consecutiveFailures"] == 1
    assert status["nextRetryAt"] is None
    assert status["nextRetrySeconds"] is None
    assert status["lastError"] == "hub_rejected"

    # Even far in the future, open circuit still pauses background sync
    assert sync_backoff.should_skip_spoke_sync(
        settings.database_path, HUB_URL, fp, now=BASE_NOW + timedelta(days=30)
    )
    assert setup_wizard.maybe_run_configured_spoke_sync(settings, pricing) is None
    assert len(calls) == 1

    # Public setup state exposes circuit metadata without leaking hub URL or token
    with connect(settings.database_path) as conn:
        pub = setup_wizard.public_setup_state(
            setup_wizard.read_setup_state(conn), database_path=settings.database_path
        )
    spoke_pub = pub["spokeConfig"]
    assert spoke_pub["lastSyncError"] == "hub_rejected"
    assert spoke_pub["circuitOpen"] is True
    assert spoke_pub["consecutiveFailures"] == 1
    assert spoke_pub["nextRetryAt"] is None
    assert spoke_pub["nextRetrySeconds"] is None
    assert "hubUrl" not in spoke_pub
    assert "token" not in spoke_pub
    assert HUB_URL not in str(pub)
    assert TOKEN_A not in str(pub)


# ---------------------------------------------------------------------------
# 4. Automatic reset on token change, hub URL change, reset(), and /api/sync/trigger
# ---------------------------------------------------------------------------


def test_backoff_and_circuit_reset_on_token_change_hub_change_and_manual_reset(
    tmp_path: Path, monkeypatch
) -> None:
    db_a = tmp_path / "a.db"
    db_b = tmp_path / "b.db"
    fp_a = sync_backoff.token_fingerprint(TOKEN_A)
    fp_b = sync_backoff.token_fingerprint(TOKEN_B)

    sync_backoff.record_spoke_sync_failure(db_a, HUB_URL, fp_a, "hub_rejected", now=BASE_NOW)
    sync_backoff.record_spoke_sync_failure(db_b, HUB_URL, fp_a, "hub_unreachable", now=BASE_NOW)
    assert sync_backoff.should_skip_spoke_sync(db_a, HUB_URL, fp_a, now=BASE_NOW)
    assert sync_backoff.should_skip_spoke_sync(db_b, HUB_URL, fp_a, now=BASE_NOW)

    # Changing hub URL automatically bypasses old hub's circuit
    assert not sync_backoff.should_skip_spoke_sync(db_a, HUB_URL_B, fp_a, now=BASE_NOW)
    assert sync_backoff.spoke_sync_backoff_status(db_a, HUB_URL_B, fp_a)["circuitOpen"] is False

    # Changing token automatically resets circuit for same DB & hub
    assert not sync_backoff.should_skip_spoke_sync(db_a, HUB_URL, fp_b, now=BASE_NOW)
    assert sync_backoff.spoke_sync_backoff_status(db_a, HUB_URL, fp_b)["circuitOpen"] is False

    # Resetting one DB path does not reset another DB path
    sync_backoff.record_spoke_sync_failure(db_a, HUB_URL, fp_b, "hub_rejected", now=BASE_NOW)
    sync_backoff.reset_spoke_sync_backoff(db_a)
    assert not sync_backoff.should_skip_spoke_sync(db_a, HUB_URL, fp_b, now=BASE_NOW)
    assert sync_backoff.should_skip_spoke_sync(db_b, HUB_URL, fp_a, now=BASE_NOW)

    # Resetting all clears remaining DBs
    sync_backoff.reset_spoke_sync_backoff(None)
    assert not sync_backoff.should_skip_spoke_sync(db_b, HUB_URL, fp_a, now=BASE_NOW)

    # End-to-end POST /api/sync/trigger resets open circuit and probes immediately
    settings = _settings(tmp_path, "trigger.db")
    _seed_spoke(settings.database_path)
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.setattr("spend_app.quotas.nudge_quota_lanes", lambda **_k: None)
    monkeypatch.setattr("spend_app.quotas.poll_quotas", lambda **_k: {})

    attempts = []

    def _flaky_sync(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise sync.SyncPushError("Sync push failed (401): expired", status_code=401)
        return {"ok": True, "eventsWritten": 2}

    monkeypatch.setattr(setup_wizard, "sync_once", _flaky_sync)
    pricing = PricingEngine.load(ROOT / "pricing")
    assert setup_wizard.maybe_run_configured_spoke_sync(settings, pricing) == {
        "ok": False,
        "error": "hub_rejected",
    }
    # Background sync is now paused by circuit breaker
    assert setup_wizard.maybe_run_configured_spoke_sync(settings, pricing) is None
    assert len(attempts) == 1

    # Manual /api/sync/trigger must reset backoff/circuit and probe immediately
    local_key = ensure_local_key(settings.database_path)
    with TestClient(create_app(settings, enable_scheduler=False)) as client:
        resp = client.post(
            "/api/sync/trigger",
            headers={
                "Authorization": f"Bearer {local_key}",
                "X-BURNRATE-Request": "1",
            },
        )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["ok"] is True
    assert payload["syncResult"] == {"ok": True, "eventsWritten": 2}
    assert payload["setup"]["spokeConfig"]["circuitOpen"] is False
    assert payload["setup"]["spokeConfig"]["consecutiveFailures"] == 0
    assert payload["setup"]["spokeConfig"]["lastSyncError"] is None
    assert len(attempts) == 2


# ---------------------------------------------------------------------------
# 5. Stale fenced failure does NOT trip breaker for replacement connection
# ---------------------------------------------------------------------------


def test_fenced_stale_failure_does_not_trip_breaker_for_replacement_connection(
    tmp_path: Path, monkeypatch
) -> None:
    settings = _settings(tmp_path, "fence.db")
    _seed_spoke(settings.database_path, hub_url=HUB_URL, token=TOKEN_A)
    pricing = PricingEngine.load(ROOT / "pricing")

    entered = threading.Event()
    resume = threading.Event()

    def _slow_failing_sync(*args, **kwargs):
        entered.set()
        assert resume.wait(5), "Timed out waiting for replacement credentials"
        raise sync.SyncPushError("Sync push failed (401): old token revoked", status_code=401)

    monkeypatch.setattr(setup_wizard, "sync_once", _slow_failing_sync)

    with ThreadPoolExecutor(max_workers=1) as pool:
        stale_job = pool.submit(setup_wizard.maybe_run_configured_spoke_sync, settings, pricing)
        assert entered.wait(5), "Stale sync never entered sync_once"
        # Rebind spoke to replacement token while old sync is in flight
        with connect(settings.database_path) as conn:
            st = setup_wizard.read_setup_state(conn)
            st["spokeConfig"]["token"] = TOKEN_B
            st["spokeConfig"]["lastSyncError"] = None
            setup_wizard.write_setup_state(conn, st)
        sync_backoff.reset_spoke_sync_backoff(settings.database_path)
        resume.set()
        stale_res = stale_job.result(timeout=5)

    assert stale_res["ok"] is False
    assert "Hub connection changed" in stale_res["error"]

    # Replacement connection must have clean DB error state and closed circuit
    fp_b = sync_backoff.token_fingerprint(TOKEN_B)
    status = sync_backoff.spoke_sync_backoff_status(settings.database_path, HUB_URL, fp_b)
    assert status["circuitOpen"] is False
    assert status["consecutiveFailures"] == 0
    assert not sync_backoff.should_skip_spoke_sync(settings.database_path, HUB_URL, fp_b)
    # Even without specifying token_fingerprint, no entry was recorded for the stale failure
    any_status = sync_backoff.spoke_sync_backoff_status(settings.database_path, HUB_URL)
    assert any_status["circuitOpen"] is False
    assert any_status["consecutiveFailures"] == 0

    with connect(settings.database_path) as conn:
        saved = setup_wizard.read_setup_state(conn)
    assert saved["spokeConfig"]["lastSyncError"] is None


# ---------------------------------------------------------------------------
# 6. Concurrent multi-thread safety
# ---------------------------------------------------------------------------


def test_concurrent_scheduler_trigger_and_backoff_thread_safety(
    tmp_path: Path, monkeypatch
) -> None:
    settings = _settings(tmp_path, "concurrent.db")
    _seed_spoke(settings.database_path)
    pricing = PricingEngine.load(ROOT / "pricing")
    fp = sync_backoff.token_fingerprint(TOKEN_A)

    counter = {"n": 0}
    counter_lock = threading.Lock()

    def _alternating_sync(*args, **kwargs):
        with counter_lock:
            counter["n"] += 1
            n = counter["n"]
        if n % 3 == 0:
            return {"ok": True, "eventsWritten": 1}
        if n % 3 == 1:
            raise httpx.ConnectError("transient network drop")
        raise sync.SyncPushError("Sync push failed (503): outage", status_code=503)

    monkeypatch.setattr(setup_wizard, "sync_once", _alternating_sync)

    def _worker(worker_id: int) -> None:
        for step in range(25):
            mode = (worker_id + step) % 4
            if mode == 0:
                setup_wizard.maybe_run_configured_spoke_sync(settings, pricing)
            elif mode == 1:
                sync_backoff.reset_spoke_sync_backoff(settings.database_path)
            elif mode == 2:
                st = sync_backoff.spoke_sync_backoff_status(
                    settings.database_path, HUB_URL, fp
                )
                assert set(st.keys()) == {
                    "consecutiveFailures",
                    "circuitOpen",
                    "nextRetryAt",
                    "nextRetrySeconds",
                    "lastError",
                }
            else:
                sync_backoff.record_spoke_sync_failure(
                    settings.database_path, HUB_URL, fp, "hub_unreachable"
                )

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_worker, i) for i in range(8)]
        for fut in futures:
            fut.result(timeout=15)


# ---------------------------------------------------------------------------
# 7. pending_sync_summary counts unsynced rows and drops to 0 after cursor advances
# ---------------------------------------------------------------------------


def test_pending_sync_summary_handles_missing_tables_and_tracks_cursor(tmp_path: Path) -> None:
    # Missing tables -> graceful zeros
    bare_db = tmp_path / "bare.db"
    bare_conn = sqlite3.connect(bare_db)
    try:
        assert sync.pending_sync_summary(bare_conn) == {
            "pendingEvents": 0,
            "usageChangesPending": False,
        }
    finally:
        bare_conn.close()

    # Initialized DB with local usage, unpriced usage, and remote rows
    db_path = tmp_path / "pending.db"
    _seed_spoke(db_path)
    with connect(db_path) as conn:
        assert sync.pending_sync_summary(conn) == {
            "pendingEvents": 0,
            "usageChangesPending": False,
        }
        upsert_usage_event(conn, _usage_event("local-ev-1"))
        upsert_usage_event(conn, _usage_event("local-ev-2"))
        upsert_unpriced_event(conn, _unpriced_event("local-unpriced-1"))
        # Remote synced events (m:...) must not be counted as local pending events
        upsert_usage_event(conn, _usage_event("m:other-pc:remote-ev-1"))

        summary = sync.pending_sync_summary(conn)
        assert summary == {"pendingEvents": 3, "usageChangesPending": True}

        max_usage_id = conn.execute("SELECT MAX(id) FROM usage_events").fetchone()[0]
        max_unpriced_id = conn.execute("SELECT MAX(id) FROM unpriced_usage_events").fetchone()[0]
        max_seq = conn.execute("SELECT MAX(seq) FROM usage_changes").fetchone()[0]

    # Advance cursor -> pending drops to 0
    sync.write_sync_cursor(
        db_path,
        HUB_URL,
        {"usage_id": max_usage_id, "unpriced_id": max_unpriced_id, "change_seq": max_seq},
    )
    with connect(db_path) as conn:
        assert sync.pending_sync_summary(conn) == {
            "pendingEvents": 0,
            "usageChangesPending": False,
        }

        # Deleting a previously synced local event queues a journal change
        conn.execute("DELETE FROM usage_events WHERE raw_id=?", ("local-ev-1",))
        assert sync.pending_sync_summary(conn) == {
            "pendingEvents": 1,
            "usageChangesPending": True,
        }
        new_max_seq = conn.execute("SELECT MAX(seq) FROM usage_changes").fetchone()[0]

    sync.write_sync_cursor(
        db_path,
        HUB_URL,
        {"usage_id": max_usage_id, "unpriced_id": max_unpriced_id, "change_seq": new_max_seq},
    )
    with connect(db_path) as conn:
        assert sync.pending_sync_summary(conn) == {
            "pendingEvents": 0,
            "usageChangesPending": False,
        }


# ---------------------------------------------------------------------------
# 8. freshness report exposes lastError, pendingEvents, nextRetryAt, nextRetrySeconds, circuitOpen
# ---------------------------------------------------------------------------


def test_freshness_exposes_pending_backoff_and_hub_rejected_messaging(
    tmp_path: Path, monkeypatch
) -> None:
    settings = _settings(tmp_path, "fresh.db")
    last_sync_at = (BASE_NOW - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
    _seed_spoke(settings.database_path, last_sync_at=last_sync_at)
    monkeypatch.setattr(
        "spend_app.sync.fetch_from_configured_hub",
        lambda *args, **kwargs: {"version": "0.6.13"},
    )

    # Queue 2 local events before any failure
    with connect(settings.database_path) as conn:
        upsert_usage_event(conn, _usage_event("fresh-ev-1"))
        upsert_usage_event(conn, _usage_event("fresh-ev-2"))

    healthy_report = freshness.report(settings, BASE_NOW, background=False)
    assert healthy_report["sync"]["failing"] is False
    assert healthy_report["sync"]["pendingEvents"] == 2

    # Record transient hub_unreachable failure with deterministic backoff
    fp = sync_backoff.token_fingerprint(TOKEN_A)
    sync_backoff.record_spoke_sync_failure(
        settings.database_path,
        HUB_URL,
        fp,
        "hub_unreachable",
        now=BASE_NOW,
        jitter=lambda: 1.0,
    )
    with connect(settings.database_path) as conn:
        st = setup_wizard.read_setup_state(conn)
        st["spokeConfig"]["lastSyncError"] = "hub_unreachable"
        setup_wizard.write_setup_state(conn, st)

    unreachable_report = freshness.report(
        settings, BASE_NOW + timedelta(seconds=10), background=False
    )
    sync_view = unreachable_report["sync"]
    assert sync_view["failing"] is True
    assert sync_view["lastError"] == "hub_unreachable"
    assert sync_view["pendingEvents"] == 2
    assert sync_view["circuitOpen"] is False
    assert sync_view["nextRetryAt"] == (
        (BASE_NOW + timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
    )
    assert sync_view["nextRetrySeconds"] == 20
    hub_issues = [
        item
        for item in unreachable_report["issues"]
        if item["kind"] == "sync" and item["key"] == "hub"
    ]
    assert len(hub_issues) == 1
    assert hub_issues[0]["state"] == "failed"
    assert "could not reach its hub" in hub_issues[0]["detail"]

    # Record hub_rejected -> circuit opens and messaging instructs user to sign in again
    sync_backoff.record_spoke_sync_failure(
        settings.database_path,
        HUB_URL,
        fp,
        "hub_rejected",
        now=BASE_NOW + timedelta(seconds=15),
    )
    with connect(settings.database_path) as conn:
        st = setup_wizard.read_setup_state(conn)
        st["spokeConfig"]["lastSyncError"] = "hub_rejected"
        setup_wizard.write_setup_state(conn, st)

    rejected_report = freshness.report(
        settings, BASE_NOW + timedelta(seconds=20), background=False
    )
    rej_sync = rejected_report["sync"]
    assert rej_sync["failing"] is True
    assert rej_sync["lastError"] == "hub_rejected"
    assert rej_sync["pendingEvents"] == 2
    assert rej_sync["circuitOpen"] is True
    assert rej_sync["nextRetryAt"] is None
    assert rej_sync["nextRetrySeconds"] is None
    rej_issues = [
        item
        for item in rejected_report["issues"]
        if item["kind"] == "sync" and item["key"] == "hub"
    ]
    assert len(rej_issues) == 1
    assert rej_issues[0]["state"] == "failed"
    assert rej_issues[0]["severity"] == "alarm"
    assert (
        rej_issues[0]["detail"]
        == "This computer's sync session was rejected by its hub. Sign in again to reconnect."
    )


def test_plain_runtime_error_401_403_opens_circuit_and_setup_endpoints_expose_and_reset(
    tmp_path: Path, monkeypatch
) -> None:
    settings = _settings(tmp_path, "setup_meta.db")
    _seed_spoke(settings.database_path)
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    pricing = PricingEngine.load(ROOT / "pricing")

    with connect(settings.database_path) as conn:
        upsert_usage_event(conn, _usage_event("setup-ev-1"))

    # Plain RuntimeError mock (legacy test pattern) still trips hub_rejected circuit breaker
    monkeypatch.setattr(
        setup_wizard,
        "sync_once",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError(f"Sync push failed (403): forbidden {TOKEN_A}")
        ),
    )
    res = setup_wizard.maybe_run_configured_spoke_sync(settings, pricing)
    assert res == {"ok": False, "error": "hub_rejected"}

    local_key = ensure_local_key(settings.database_path)
    with TestClient(create_app(settings, enable_scheduler=False)) as client:
        state_resp = client.get(
            "/api/setup/state",
            headers={"Authorization": f"Bearer {local_key}"},
        )
        assert state_resp.status_code == 200, state_resp.text
        spoke_cfg = state_resp.json()["setup"]["spokeConfig"]
        assert spoke_cfg["lastSyncError"] == "hub_rejected"
        assert spoke_cfg["pendingEvents"] == 1
        assert spoke_cfg["circuitOpen"] is True
        assert spoke_cfg["consecutiveFailures"] == 1
        assert spoke_cfg["nextRetryAt"] is None
        assert spoke_cfg["nextRetrySeconds"] is None
        assert HUB_URL not in state_resp.text
        assert TOKEN_A not in state_resp.text

        # POST /api/setup/complete resets the open circuit so the follow-up sync runs immediately
        synced = []

        def _succeed(*args, **kwargs):
            synced.append(1)
            return {"ok": True, "eventsWritten": 1}

        monkeypatch.setattr(setup_wizard, "sync_once", _succeed)
        complete_resp = client.post(
            "/api/setup/complete",
            headers={
                "Authorization": f"Bearer {local_key}",
                "X-BURNRATE-Request": "1",
            },
            json={"computerName": "TestSpoke", "role": "spoke"},
        )
    assert complete_resp.status_code == 200, complete_resp.text
    assert len(synced) == 1
    after_spoke = complete_resp.json()["setup"]["spokeConfig"]
    assert after_spoke["circuitOpen"] is False
    assert after_spoke["consecutiveFailures"] == 0


# ---------------------------------------------------------------------------
# 9. Round 1 regression tests: credential lifecycle resets, credentialOrigin fence,
#    optimistic concurrency cursor abort, negative Retry-After, 503 Retry-After,
#    connect_readonly in public_setup_state, freshness guard, and /api/sync/backoff/reset
# ---------------------------------------------------------------------------


class _MemoryVault:
    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    def put(self, secret: str, ref: str | None = None) -> str:
        key = ref or "burnrate-mem"
        self._store[key] = secret
        return key

    def get(self, ref: str) -> str:
        if ref not in self._store:
            raise KeyError(ref)
        return self._store[ref]

    def delete(self, ref: str) -> None:
        self._store.pop(ref, None)


def test_publish_and_clear_spoke_credentials_reset_backoff_and_public_state_empty_after_signout(
    tmp_path: Path, monkeypatch
) -> None:
    from spend_app import connection_secrets

    db_path = tmp_path / "vault_spoke.db"
    initialize(db_path)
    vault = _MemoryVault()
    prev_factory = connection_secrets.set_vault_factory(lambda _db: vault)
    monkeypatch.delenv("BURNRATE_HUB_URL", raising=False)
    try:
        connection_secrets.publish_spoke_credentials(
            db_path,
            machine_token=TOKEN_A,
            authenticated_origin=HUB_URL,
            vault=vault,
            apply_state=lambda _conn, st: st.update(
                role="spoke",
                spokeConfig={**st["spokeConfig"], "enabled": True, "hubUrl": HUB_URL},
            ),
        )
        fp_a = sync_backoff.token_fingerprint(TOKEN_A)
        sync_backoff.record_spoke_sync_failure(db_path, HUB_URL, fp_a, "hub_rejected", now=BASE_NOW)
        assert sync_backoff.spoke_sync_backoff_status(db_path, HUB_URL, fp_a)["circuitOpen"] is True

        # Publishing replacement credentials resets stale backoff immediately
        connection_secrets.publish_spoke_credentials(
            db_path,
            machine_token=TOKEN_B,
            authenticated_origin=HUB_URL,
            vault=vault,
            apply_state=lambda _conn, st: st.update(
                role="spoke",
                spokeConfig={**st["spokeConfig"], "enabled": True, "hubUrl": HUB_URL},
            ),
        )
        assert sync_backoff.spoke_sync_backoff_status(db_path, HUB_URL)["circuitOpen"] is False
        assert sync_backoff.spoke_sync_backoff_status(db_path, HUB_URL)["consecutiveFailures"] == 0

        # Trip backoff again, then clear credentials -> backoff must be cleared
        fp_b = sync_backoff.token_fingerprint(TOKEN_B)
        sync_backoff.record_spoke_sync_failure(db_path, HUB_URL, fp_b, "hub_rejected", now=BASE_NOW)
        assert sync_backoff.spoke_sync_backoff_status(db_path, HUB_URL, fp_b)["circuitOpen"] is True
        connection_secrets.clear_spoke_credentials(
            db_path,
            clear_machine_token=True,
            clear_owner_session=True,
            mark_signed_out=True,
            vault=vault,
            apply_state=lambda _conn, st: st["spokeConfig"].update(enabled=False),
        )
        assert sync_backoff.spoke_sync_backoff_status(db_path, HUB_URL)["circuitOpen"] is False
        assert sync_backoff.spoke_sync_backoff_status(db_path, HUB_URL)["consecutiveFailures"] == 0

        # Even if a stale entry exists in memory, public_setup_state returns empty backoff
        # when signed out / no token / disabled and NEVER opens a write connection.
        sync_backoff.record_spoke_sync_failure(db_path, HUB_URL, fp_b, "hub_rejected", now=BASE_NOW)
        with connect(db_path) as conn:
            signed_out_state = setup_wizard.read_setup_state(conn)
        monkeypatch.setattr(
            setup_wizard,
            "connect",
            lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("write connect called in public_setup_state!")),
        )
        pub = setup_wizard.public_setup_state(signed_out_state, database_path=db_path)
        assert pub["spokeConfig"]["circuitOpen"] is False
        assert pub["spokeConfig"]["consecutiveFailures"] == 0
        assert pub["spokeConfig"]["nextRetryAt"] is None
        assert pub["spokeConfig"]["nextRetrySeconds"] is None

        # freshness._sync_state also refuses wildcard token_fingerprint=None when requiresHubSignIn=True
        monkeypatch.undo()
        with connect(db_path) as conn:
            st = setup_wizard.read_setup_state(conn)
            st["role"] = "spoke"
            st["spokeConfig"]["enabled"] = True
            st["spokeConfig"]["requiresHubSignIn"] = True
            setup_wizard.write_setup_state(conn, st)
            sync_view, _ = freshness._sync_state(
                st,
                BASE_NOW,
                {"uptimeSeconds": 1000},
                connection=conn,
                database_path=db_path,
            )
        assert sync_view is not None
        assert sync_view.get("circuitOpen", False) is False
        assert sync_view["failing"] is False
    finally:
        connection_secrets.set_vault_factory(prev_factory)


def test_credential_origin_only_spoke_config_passes_fence_and_honors_503_retry_after(
    tmp_path: Path, monkeypatch
) -> None:
    from spend_app import connection_secrets

    settings = _settings(tmp_path, "origin_only.db")
    initialize(settings.database_path)
    pricing = PricingEngine.load(ROOT / "pricing")
    vault = _MemoryVault()
    prev_factory = connection_secrets.set_vault_factory(lambda _db: vault)
    monkeypatch.delenv("BURNRATE_HUB_URL", raising=False)
    try:
        # Desktop-style config: hubUrl is empty, only credentialOrigin + vault token are set.
        connection_secrets.publish_spoke_credentials(
            settings.database_path,
            machine_token=TOKEN_A,
            authenticated_origin=HUB_URL,
            vault=vault,
            apply_state=lambda _conn, st: st.update(
                role="spoke",
                spokeConfig={
                    **st["spokeConfig"],
                    "enabled": True,
                    "hubUrl": "",
                    "credentialOrigin": HUB_URL,
                },
            ),
        )

        # 1. Failure fence passes for credentialOrigin-only config and honors HTTP 503 Retry-After
        monkeypatch.setattr(
            setup_wizard,
            "sync_once",
            lambda *_a, **_k: (_ for _ in ()).throw(
                sync.SyncPushError("Sync push failed (503): overloaded", status_code=503, retry_after=120)
            ),
        )
        fail_res = setup_wizard.maybe_run_configured_spoke_sync(settings, pricing)
        assert fail_res == {"ok": False, "error": "sync_failed"}
        fp = sync_backoff.token_fingerprint(TOKEN_A)
        st_after_fail = sync_backoff.spoke_sync_backoff_status(settings.database_path, HUB_URL, fp)
        assert st_after_fail["consecutiveFailures"] == 1
        assert 115 <= st_after_fail["nextRetrySeconds"] <= 120
        with connect(settings.database_path) as conn:
            assert setup_wizard.read_setup_state(conn)["spokeConfig"]["lastSyncError"] == "sync_failed"

        # 2. Success fence also passes for credentialOrigin-only config
        sync_backoff.reset_spoke_sync_backoff(settings.database_path)
        monkeypatch.setattr(
            setup_wizard,
            "sync_once",
            lambda *_a, **_k: {"ok": True, "eventsWritten": 3},
        )
        ok_res = setup_wizard.maybe_run_configured_spoke_sync(settings, pricing)
        assert ok_res == {"ok": True, "eventsWritten": 3}
        with connect(settings.database_path) as conn:
            saved = setup_wizard.read_setup_state(conn)["spokeConfig"]
        assert saved["lastSyncError"] is None
        assert saved["lastSyncAt"] is not None
        assert saved["eventsPushed"] == 3

        # 3. Disabling spoke mid-sync aborts fence cleanly without writing error or tripping backoff
        entered = threading.Event()
        resume = threading.Event()

        def _fail_while_disabled(*_a, **_k):
            entered.set()
            assert resume.wait(5)
            raise sync.SyncPushError("Sync push failed (401): revoked", status_code=401)

        monkeypatch.setattr(setup_wizard, "sync_once", _fail_while_disabled)
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(setup_wizard.maybe_run_configured_spoke_sync, settings, pricing)
            assert entered.wait(5)
            with connect(settings.database_path) as conn:
                cur = setup_wizard.read_setup_state(conn)
                cur["spokeConfig"]["enabled"] = False
                setup_wizard.write_setup_state(conn, cur)
            resume.set()
            res_disabled = fut.result(timeout=5)
        assert res_disabled["ok"] is False
        assert "Hub connection changed" in res_disabled["error"]
        assert sync_backoff.spoke_sync_backoff_status(settings.database_path, HUB_URL, fp)["circuitOpen"] is False
    finally:
        connection_secrets.set_vault_factory(prev_factory)


def test_usage_cursor_changed_does_not_trip_backoff_or_write_error(
    tmp_path: Path, monkeypatch
) -> None:
    settings = _settings(tmp_path, "cursor_race.db")
    _seed_spoke(settings.database_path)
    pricing = PricingEngine.load(ROOT / "pricing")
    fp = sync_backoff.token_fingerprint(TOKEN_A)

    for local_msg in (
        "Usage cursor changed; retry sync from the current checkpoint.",
        "Hub connection changed; retry sync with the current configuration.",
    ):
        monkeypatch.setattr(
            setup_wizard,
            "sync_once",
            lambda *_a, m=local_msg, **_k: (_ for _ in ()).throw(RuntimeError(m)),
        )
        res = setup_wizard.maybe_run_configured_spoke_sync(settings, pricing)
        assert res == {"ok": False, "error": local_msg}
        st = sync_backoff.spoke_sync_backoff_status(settings.database_path, HUB_URL, fp)
        assert st["consecutiveFailures"] == 0
        assert st["circuitOpen"] is False
        with connect(settings.database_path) as conn:
            assert setup_wizard.read_setup_state(conn)["spokeConfig"]["lastSyncError"] is None


def test_negative_retry_after_falls_back_to_exponential_backoff(
    tmp_path: Path, monkeypatch
) -> None:
    assert sync._parse_retry_after({"Retry-After": "-60"}) is None
    assert sync._parse_retry_after({"Retry-After": "-1"}) is None
    assert sync._parse_retry_after({"Retry-After": "0"}) == 0

    settings = _settings(tmp_path, "neg_retry_after.db")
    _seed_spoke(settings.database_path)
    pricing = PricingEngine.load(ROOT / "pricing")
    fp = sync_backoff.token_fingerprint(TOKEN_A)

    # Push backoff to 4 failures so the 5th failure's exponential base is 900s
    for _ in range(4):
        sync_backoff.record_spoke_sync_failure(
            settings.database_path,
            HUB_URL,
            fp,
            "sync_failed",
            now=BASE_NOW - timedelta(hours=1),
            jitter=lambda: 1.0,
        )

    class _NegRetryAfterClient:
        def post(self, _url, *, json, headers):
            del json, headers
            return httpx.Response(429, text="rate limited", headers={"Retry-After": "-60"})

    # Verify sync_once produces retry_after=None for negative Retry-After
    with pytest.raises(sync.SyncPushError) as exc_info:
        sync.sync_once(
            settings,
            pricing,
            hub_url=HUB_URL,
            token=TOKEN_A,
            collect_local=False,
            client=_NegRetryAfterClient(),
        )
    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after is None

    # End-to-end: maybe_run_configured_spoke_sync must NOT shrink 900s backoff down to 5s
    monkeypatch.setattr(sync_backoff, "_jitter_factor", lambda: 1.0)
    res = setup_wizard.maybe_run_configured_spoke_sync(
        settings, pricing, client=_NegRetryAfterClient()
    )
    assert res == {"ok": False, "error": "sync_failed"}
    st = sync_backoff.spoke_sync_backoff_status(settings.database_path, HUB_URL, fp)
    assert st["consecutiveFailures"] == 5
    assert st["nextRetrySeconds"] >= 890


def test_post_sync_backoff_reset_endpoint_auth_and_reset(
    tmp_path: Path, monkeypatch
) -> None:
    settings = _settings(tmp_path, "backoff_reset_api.db")
    _seed_spoke(settings.database_path)
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    fp = sync_backoff.token_fingerprint(TOKEN_A)

    sync_backoff.record_spoke_sync_failure(
        settings.database_path, HUB_URL, fp, "hub_rejected", now=BASE_NOW
    )
    assert sync_backoff.spoke_sync_backoff_status(settings.database_path, HUB_URL, fp)["circuitOpen"] is True

    local_key = ensure_local_key(settings.database_path)
    with TestClient(create_app(settings, enable_scheduler=False)) as client:
        # 1. Unauthenticated request is denied
        unauth = client.post("/api/sync/backoff/reset", headers={"X-BURNRATE-Request": "1"})
        assert unauth.status_code == 401
        assert sync_backoff.spoke_sync_backoff_status(settings.database_path, HUB_URL, fp)["circuitOpen"] is True

        # 2. Authenticated request missing X-BURNRATE-Request: 1 is denied
        no_hdr = client.post(
            "/api/sync/backoff/reset",
            headers={"Authorization": f"Bearer {local_key}"},
        )
        assert no_hdr.status_code == 403
        assert sync_backoff.spoke_sync_backoff_status(settings.database_path, HUB_URL, fp)["circuitOpen"] is True

        # 3. Authenticated request with X-BURNRATE-Request: 1 resets backoff cleanly
        ok_resp = client.post(
            "/api/sync/backoff/reset",
            headers={
                "Authorization": f"Bearer {local_key}",
                "X-BURNRATE-Request": "1",
            },
        )
    assert ok_resp.status_code == 200, ok_resp.text
    assert ok_resp.json() == {"ok": True}
    after = sync_backoff.spoke_sync_backoff_status(settings.database_path, HUB_URL, fp)
    assert after["circuitOpen"] is False
    assert after["consecutiveFailures"] == 0
    assert after["nextRetryAt"] is None


def test_maybe_run_configured_spoke_sync_serializes_concurrent_callers(
    tmp_path: Path, monkeypatch
) -> None:
    settings = _settings(tmp_path, "serialize_sync.db")
    _seed_spoke(settings.database_path)
    pricing = PricingEngine.load(ROOT / "pricing")

    lock = threading.Lock()
    active = 0
    max_active = 0
    first_entered = threading.Event()
    release_first = threading.Event()
    calls = 0

    def _serialized_sync(*_a, **_k):
        nonlocal active, max_active, calls
        with lock:
            active += 1
            max_active = max(max_active, active)
            calls += 1
            my_call = calls
        try:
            if my_call == 1:
                first_entered.set()
                release_first.wait(timeout=5.0)
            return {"ok": True, "eventsWritten": 1}
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(setup_wizard, "sync_once", _serialized_sync)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(setup_wizard.maybe_run_configured_spoke_sync, settings, pricing)
        assert first_entered.wait(timeout=2.0)
        f2 = pool.submit(setup_wizard.maybe_run_configured_spoke_sync, settings, pricing)
        # Allow f2 to contend on the per-DB lock before releasing f1
        release_first.set()
        r1 = f1.result(timeout=5.0)
        r2 = f2.result(timeout=5.0)

    assert r1 == {"ok": True, "eventsWritten": 1}
    assert r2 == {"ok": True, "eventsWritten": 1}
    assert max_active == 1


def test_self_hosted_sign_in_clears_last_sync_error_resets_backoff_and_sync_meta_checks_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import auth_throttle, connection_secrets
    from spend_app.error_codes import HUB_PROTOCOL_VERSION
    from spend_app.wealthfront_window import DesktopBridge

    auth_throttle.reset()
    sync.clear_hub_proxy_cache()
    sync._HUB_REJECTED_CREDENTIALS.clear()
    sync._HUB_CREDENTIAL_GENERATIONS.clear()

    # Build a real in-process self-hosted hub and a spoke DB with a stale hub_rejected error.
    real_hub_url = "https://hub.test"
    setup_tok = "-".join(["test", "setup", "tok", "r2", "3"])
    owner_pass = "-".join(["test", "owner", "pass", "123!"])
    monkeypatch.setenv("BURNRATE_CENTRAL_SERVER", "1")
    monkeypatch.setenv("BURNRATE_SETUP_TOKEN", setup_tok)
    hub_settings = _settings(tmp_path, "hub_r2.db")
    hub_client = TestClient(
        create_app(hub_settings, enable_scheduler=False), base_url=real_hub_url
    )
    reg = hub_client.post(
        "/api/account/register",
        headers={
            "Origin": real_hub_url,
            "X-BURNRATE-Request": "1",
            "X-BURNRATE-Protocol": str(HUB_PROTOCOL_VERSION),
        },
        json={
            "username": "owner@example.com",
            "password": owner_pass,
            "setupToken": setup_tok,
            "sessionOnly": True,
        },
    )
    assert reg.status_code == 200, reg.text
    hub_client.cookies.clear()
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_SETUP_TOKEN", raising=False)

    spoke_settings = _settings(tmp_path, "spoke_r2.db")
    initialize(spoke_settings.database_path)
    vault = _MemoryVault()
    prev_factory = connection_secrets.set_vault_factory(lambda _db: vault)
    monkeypatch.setenv("BURNRATE_HUB_URL", real_hub_url)
    monkeypatch.setitem(sync._HUB_TEST_CLIENTS, real_hub_url, hub_client)

    recorded_local_requests: list[tuple[str, dict | None]] = []

    class _LocalRecordingClient:
        settings = spoke_settings
        port = 17331

        def ensure_service(self):
            return None

        def snapshot(self, period="today", machine="all"):
            return {
                "period": period,
                "machine": machine,
                "scope": "local",
                "localMachineId": "local",
                "total": {"costUsd": 0.0, "tokens": 0},
                "tools": [],
                "machines": [{"id": "local", "name": "This PC"}],
            }

        def request(self, path, body=None):
            recorded_local_requests.append((path, body))
            if path == "/api/sync/backoff/reset":
                return {"ok": True}
            if path == "/api/connections":
                return {"connections": []}
            if path.startswith("/api/spend/hud"):
                return {"capacity": [], "activity": []}
            if path == "/api/spend/freshness":
                return {"sync": None, "issues": []}
            return {"ok": True}

    try:
        # Part A: _local_spoke_sync_meta() must pass token_fingerprint so a replacement token
        # ignores a prior token's in-memory hub_rejected backoff entry.
        connection_secrets.publish_spoke_credentials(
            spoke_settings.database_path,
            machine_token=TOKEN_A,
            authenticated_origin=real_hub_url,
            vault=vault,
            apply_state=lambda _conn, st: st.update(
                role="spoke",
                spokeConfig={
                    **st["spokeConfig"],
                    "enabled": True,
                    "hubUrl": real_hub_url,
                    "lastSyncError": "hub_rejected",
                },
            ),
        )
        fp_a = sync_backoff.token_fingerprint(TOKEN_A)
        sync_backoff.record_spoke_sync_failure(
            spoke_settings.database_path, real_hub_url, fp_a, "hub_rejected", now=BASE_NOW
        )

        bridge = DesktopBridge(
            _LocalRecordingClient(),
            preferences=tmp_path / "prefs.json",
            demo=False,
            vault=vault,
        )
        degraded = bridge._local_spoke_sync_meta({"scope": "local"})
        assert degraded is not None
        assert degraded["failing"] is True
        assert degraded["circuitOpen"] is True
        assert degraded["lastError"] == "hub_rejected"

        # Swap vault token to TOKEN_B and clear persisted lastSyncError WITHOUT resetting
        # TOKEN_A's in-memory backoff entry -> _local_spoke_sync_meta must ignore TOKEN_A's entry.
        vault.put(TOKEN_B, connection_secrets.MACHINE_TOKEN_VAULT_REF)
        with connect(spoke_settings.database_path) as conn:
            st = setup_wizard.read_setup_state(conn)
            st["spokeConfig"]["lastSyncError"] = None
            setup_wizard.write_setup_state(conn, st)
        recovered_meta = bridge._local_spoke_sync_meta({"scope": "local"})
        assert recovered_meta is not None
        assert recovered_meta["circuitOpen"] is False
        assert recovered_meta["lastError"] is None
        assert recovered_meta["failing"] is False

        # Part B: Re-seed stale lastSyncError="hub_rejected" + open circuit, then call
        # self-hosted sign_in() with a blocked first-sync so we verify sign_in() itself
        # clears lastSyncError immediately AND posts /api/sync/backoff/reset to the local service.
        with connect(spoke_settings.database_path) as conn:
            st = setup_wizard.read_setup_state(conn)
            st["spokeConfig"]["lastSyncError"] = "hub_rejected"
            setup_wizard.write_setup_state(conn, st)
        sync_backoff.record_spoke_sync_failure(
            spoke_settings.database_path,
            real_hub_url,
            sync_backoff.token_fingerprint(TOKEN_B),
            "hub_rejected",
            now=BASE_NOW,
        )

        first_sync_gate = threading.Event()
        first_sync_done = threading.Event()

        def _gated_sync_once(*_args, **_kwargs):
            assert first_sync_gate.wait(timeout=5.0)
            return {"ok": True, "eventsWritten": 1}

        monkeypatch.setattr(sync, "sync_once", _gated_sync_once)
        recorded_local_requests.clear()

        with hub_client:
            signed_in = bridge.sign_in("owner@example.com", owner_pass, "Workstation R2")
            assert signed_in["ok"] is True

            # Even BEFORE background first sync runs, lastSyncError is cleared & backoff reset!
            with connect(spoke_settings.database_path) as conn:
                after_signin = setup_wizard.read_setup_state(conn)["spokeConfig"]
            assert after_signin.get("lastSyncError") is None
            assert ("/api/sync/backoff/reset", {}) in recorded_local_requests
            assert (
                sync_backoff.spoke_sync_backoff_status(
                    spoke_settings.database_path, real_hub_url
                )["circuitOpen"]
                is False
            )

            # Re-inject a stale lastSyncError while first sync is still gated, then release
            # first sync and confirm _run_background_first_sync() clears it on clean success.
            with connect(spoke_settings.database_path) as conn:
                st = setup_wizard.read_setup_state(conn)
                st["spokeConfig"]["lastSyncError"] = "hub_unreachable"
                setup_wizard.write_setup_state(conn, st)

            first_sync_gate.set()
            deadline = datetime.now(UTC) + timedelta(seconds=5)
            while datetime.now(UTC) < deadline:
                with bridge._owner_session_lock:
                    if bridge._sync_status == "ok":
                        first_sync_done.set()
                        break
                threading.Event().wait(0.02)
            assert first_sync_done.is_set(), "Background first sync did not complete cleanly"

            with connect(spoke_settings.database_path) as conn:
                after_first_sync = setup_wizard.read_setup_state(conn)["spokeConfig"]
            assert after_first_sync.get("lastSyncError") is None
            assert after_first_sync.get("lastSyncAt") is not None

            # Part C: After sign_out(), _local_spoke_sync_meta() and fetch_usage() report an
            # explicit healthy standalone sync object so stale diagnosticsData.freshness.sync
            # cannot be resurrected in the UI.
            recorded_local_requests.clear()
            out_res = bridge.sign_out()
            assert out_res["ok"] is True
            assert ("/api/sync/backoff/reset", {}) in recorded_local_requests

        standalone_meta = bridge._local_spoke_sync_meta({"scope": "local"})
        assert standalone_meta == {
            "role": "local",
            "lastSyncAt": None,
            "lastError": None,
            "pendingEvents": 0,
            "nextRetrySeconds": None,
            "circuitOpen": False,
            "failing": False,
        }
        usage_after_signout = bridge.fetch_usage("today", "all")
        assert usage_after_signout["ok"] is True
        assert usage_after_signout["report"]["sync"] == standalone_meta
    finally:
        connection_secrets.set_vault_factory(prev_factory)
        auth_throttle.reset()
        sync.clear_hub_proxy_cache()
        sync._HUB_REJECTED_CREDENTIALS.clear()
        sync._HUB_CREDENTIAL_GENERATIONS.clear()


def test_manual_spoke_sync_reset_backoff_inside_lock_beats_just_failed_background_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, "manual_lock_race.db")
    _seed_spoke(settings.database_path)
    pricing = PricingEngine.load(ROOT / "pricing")
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.setattr("spend_app.quotas.nudge_quota_lanes", lambda **_k: None)
    monkeypatch.setattr("spend_app.quotas.poll_quotas", lambda **_k: {"polledProviders": []})

    # Part 1: Direct maybe_run_configured_spoke_sync(..., reset_backoff=True) vs reset_backoff=False
    bg_entered = threading.Event()
    bg_release = threading.Event()
    calls_lock = threading.Lock()
    call_count = 0

    def _fail_first_then_succeed(*_a, **_k):
        nonlocal call_count
        with calls_lock:
            call_count += 1
            n = call_count
        if n == 1:
            bg_entered.set()
            assert bg_release.wait(timeout=5.0)
            raise sync.SyncPushError("Sync push failed (401): expired", status_code=401)
        return {"ok": True, "eventsWritten": n}

    monkeypatch.setattr(setup_wizard, "sync_once", _fail_first_then_succeed)

    with ThreadPoolExecutor(max_workers=2) as pool:
        bg_fut = pool.submit(setup_wizard.maybe_run_configured_spoke_sync, settings, pricing)
        assert bg_entered.wait(timeout=5.0)

        # Queue a manual caller while the background sync holds _spoke_sync_lock.
        manual_fut = pool.submit(
            setup_wizard.maybe_run_configured_spoke_sync,
            settings,
            pricing,
            reset_backoff=True,
        )
        # Let manual_fut block on _spoke_sync_lock, then release bg_fut to fail with 401
        # (which trips the circuit breaker immediately before releasing _spoke_sync_lock).
        threading.Event().wait(0.05)
        bg_release.set()

        bg_res = bg_fut.result(timeout=5.0)
        manual_res = manual_fut.result(timeout=5.0)

    assert bg_res == {"ok": False, "error": "hub_rejected"}
    assert manual_res == {"ok": True, "eventsWritten": 2}
    assert call_count == 2

    # Negative check: a queued background caller (reset_backoff=False) DOES get skipped (returns None).
    bg_entered.clear()
    bg_release.clear()
    call_count = 0
    with ThreadPoolExecutor(max_workers=2) as pool:
        bg_fut = pool.submit(setup_wizard.maybe_run_configured_spoke_sync, settings, pricing)
        assert bg_entered.wait(timeout=5.0)
        queued_bg_fut = pool.submit(setup_wizard.maybe_run_configured_spoke_sync, settings, pricing)
        threading.Event().wait(0.05)
        bg_release.set()

        assert bg_fut.result(timeout=5.0) == {"ok": False, "error": "hub_rejected"}
        assert queued_bg_fut.result(timeout=5.0) is None
    assert call_count == 1

    # Part 2: End-to-end POST /api/sync/trigger and POST /api/spend/quotas/refresh queued
    # behind a failing background sync still execute sync_once instead of returning None!
    local_key = ensure_local_key(settings.database_path)
    app = create_app(settings, enable_scheduler=False)
    headers = {
        "Authorization": f"Bearer {local_key}",
        "X-BURNRATE-Request": "1",
    }

    for endpoint in ("/api/sync/trigger", "/api/spend/quotas/refresh"):
        sync_backoff.reset_spoke_sync_backoff(settings.database_path)
        bg_entered.clear()
        bg_release.clear()
        call_count = 0
        outer_reset_done = threading.Event()
        real_reset = sync_backoff.reset_spoke_sync_backoff

        def _spy_reset(db_p=None):
            real_reset(db_p)
            outer_reset_done.set()

        monkeypatch.setattr(sync_backoff, "reset_spoke_sync_backoff", _spy_reset)
        try:
            with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
                bg_fut = pool.submit(setup_wizard.maybe_run_configured_spoke_sync, settings, pricing)
                assert bg_entered.wait(timeout=5.0)

                api_fut = pool.submit(client.post, endpoint, headers=headers)
                # Wait until the endpoint's pre-lock reset has ALREADY executed,
                # so ONLY the inside-_spoke_sync_lock reset can save the queued manual trigger!
                assert outer_reset_done.wait(timeout=5.0)
                threading.Event().wait(0.05)
                bg_release.set()

                bg_res = bg_fut.result(timeout=5.0)
                resp = api_fut.result(timeout=10.0)
        finally:
            monkeypatch.setattr(sync_backoff, "reset_spoke_sync_backoff", real_reset)

        assert bg_res == {"ok": False, "error": "hub_rejected"}
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["syncResult"] == {"ok": True, "eventsWritten": 2}, (
            f"{endpoint} returned syncResult={body.get('syncResult')!r} after queued failing bg sync"
        )
        assert call_count == 2




