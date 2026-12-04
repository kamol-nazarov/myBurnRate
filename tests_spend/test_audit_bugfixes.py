"""Regression tests covering all High, Medium, Low, and residual bugs from the codebase audit."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from spend_app import aggregate, capacity_forecast, connections, db, plans_value, sync
from spend_app.adapters import (
    opencode_granular,
    opencode_schema,
    traycer_local,
    unchanged,
)
from spend_app.api import create_app
from spend_app.connection_api import host_allowed
from spend_app.connection_paths import Inspector, adapter_files, approved
from spend_app.hub_origin import hub_origin
from spend_app.native_desktop import DemoClient
from spend_app.pricing import PricingEngine
from spend_app.providers import CONNECTION_SPECS, REGISTRY
from spend_app.quotas import QuotaSample, openrouter_quota_samples, poll_quotas
from spend_app.wealthfront_window import DesktopBridge
from tests_spend.test_api import make_settings

# ---------------------------------------------------------------------------
# Group A — Adapters, Connections & Storage (#1, #2, #7, #11, #12, #13, #14)
# ---------------------------------------------------------------------------


def test_01_traycer_inspector_accepts_str_path(tmp_path: Path) -> None:
    root = tmp_path / "traycer"
    assets = root / "app-assets"
    assets.mkdir(parents=True)
    db_file = assets / "app-assets.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "CREATE TABLE cli_agent_turns (id TEXT PRIMARY KEY, agent_type TEXT, "
            "model TEXT, created_at TEXT, input_tokens INTEGER, output_tokens INTEGER)"
        )
    result = Inspector().inspect("traycer_local", str(root), CONNECTION_SPECS["traycer_local"])
    assert result["state"] == "readable"


def test_02_adapter_files_resolves_symlinked_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from spend_app.connection_paths import _relative_pattern

    real_root = tmp_path / "very_long_canonical_target_directory" / "claude"
    proj = real_root / "projects" / "demo"
    proj.mkdir(parents=True)
    transcript = proj / "session.jsonl"
    transcript.write_text('{"ok": true}\n', encoding="utf-8")

    short_link = tmp_path / "c"
    linked = False
    try:
        short_link.symlink_to(real_root, target_is_directory=True)
        linked = True
    except (OSError, NotImplementedError):
        if os.name == "nt":
            done = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(short_link), str(real_root)],
                check=False,
                capture_output=True,
            )
            linked = done.returncode == 0

    if linked:
        pattern = str(short_link / "projects" / "**" / "*.jsonl")
        with approved(str(real_root.resolve()), 1, None):
            found = adapter_files(pattern)
        assert [Path(p).resolve() for p in found] == [transcript.resolve()]

    # Relative path must not be corrupted when CWD sits inside root
    monkeypatch.chdir(proj)
    assert _relative_pattern("projects/**/*.jsonl", real_root) == "projects/**/*.jsonl"
    assert _relative_pattern(r"projects\**\*.jsonl", real_root) == "projects/**/*.jsonl"
    assert _relative_pattern(".", real_root) == "*"
    assert _relative_pattern("../escape/*.jsonl", real_root) is None
    assert _relative_pattern(str(real_root / ".." / "escape" / "*.jsonl"), real_root) is None
    assert _relative_pattern(str(real_root / "projects" / ".." / "projects" / "*.jsonl"), real_root) == "projects/*.jsonl"
    assert _relative_pattern(r"C:\Users\me\.claude\projects\**\*.jsonl", "C:/Users/me/.claude") == "projects/**/*.jsonl"
    assert _relative_pattern("C:/other/sub/*.jsonl", "C:/B") is None
    glob_root = tmp_path / "a[1]" / "claude"
    assert _relative_pattern(str(glob_root / "projects" / "*.jsonl"), glob_root) == "projects/*.jsonl"


def test_07_opencode_session_cache_scoped_by_tool_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path / "spend.db")
    db.initialize(settings.database_path)
    pricing = PricingEngine.load(settings.pricing_path)
    ts_ms = int(datetime(2026, 11, 14, 12, 0, tzinfo=UTC).timestamp() * 1000)

    src_db = tmp_path / "opencode.db"
    with sqlite3.connect(src_db) as conn:
        conn.execute(
            "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)"
        )
        payload = json.dumps(
            {
                "role": "assistant",
                "providerID": "opencode-go",
                "modelID": "glm-5.3",
                "time": {"created": ts_ms},
                "tokens": {"input": 1000, "output": 200, "cache": {"read": 0, "write": 0}},
            }
        )
        conn.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
            ("msg-1", "sess-shared", ts_ms, ts_ms, payload),
        )

    # Exercise both _collect and _try_collect_watermarked paths, including A -> B -> A revert
    for min_rows in (2000, 1):
        monkeypatch.setattr(opencode_granular, "WATERMARK_MIN_ROWS", min_rows)
        first = opencode_granular.ingest(
            database_path=settings.database_path, pricing=pricing, source_database=src_db
        )
        assert first["eventsAccepted"] == 1
        with db.connect(settings.database_path) as conn:
            assert [r[0] for r in conn.execute("SELECT tool_key FROM usage_events")] == ["opencode-go"]

        tok = db.TOOL_KEY_OVERRIDES.set({"opencode-go": "opencode-go-work"})
        try:
            second = opencode_granular.ingest(
                database_path=settings.database_path, pricing=pricing, source_database=src_db
            )
        finally:
            db.TOOL_KEY_OVERRIDES.reset(tok)
        assert second["eventsAccepted"] == 1
        with db.connect(settings.database_path) as conn:
            assert [r[0] for r in conn.execute("SELECT tool_key FROM usage_events")] == ["opencode-go-work"]

        # Revert B -> A: must NOT hit a stale cache_key and leave 'opencode-go-work' behind
        third = opencode_granular.ingest(
            database_path=settings.database_path, pricing=pricing, source_database=src_db
        )
        assert third["eventsAccepted"] == 1
        with db.connect(settings.database_path) as conn:
            assert [r[0] for r in conn.execute("SELECT tool_key FROM usage_events")] == ["opencode-go"]


def test_11_opencode_finalize_preserves_transaction_atomicity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path / "spend.db")
    db.initialize(settings.database_path)
    pricing = PricingEngine.load(settings.pricing_path)
    ts_ms = int(datetime(2026, 11, 14, 12, 0, tzinfo=UTC).timestamp() * 1000)

    src_db = tmp_path / "opencode.db"
    with sqlite3.connect(src_db) as conn:
        conn.execute(
            "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT)"
        )
        payload = json.dumps(
            {
                "role": "assistant",
                "providerID": "zai-coding-plan",
                "modelID": "glm-5",
                "time": {"created": ts_ms},
                "tokens": {"input": 500, "output": 100, "cache": {"read": 0, "write": 0}},
            }
        )
        conn.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?)",
            ("msg-atomic", "sess-atomic", ts_ms, payload),
        )

    def boom(*args, **kwargs):
        raise RuntimeError("simulated reconcile failure")

    monkeypatch.setattr(traycer_local, "reconcile_opencode_mirrors", boom)
    with pytest.raises(RuntimeError, match="simulated reconcile failure"):
        opencode_granular.ingest(
            database_path=settings.database_path, pricing=pricing, source_database=src_db
        )

    # Without premature executescript COMMIT, usage_events must have rolled back completely.
    with db.connect(settings.database_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 0


def test_12_connections_execute_no_unbound_local_on_early_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path / "spend.db")
    pricing = PricingEngine.load(settings.pricing_path)

    def failing_service(_settings):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(connections, "Service", failing_service)
    with pytest.raises(RuntimeError, match="database is locked"):
        connections.execute(
            settings, pricing, REGISTRY.get("codex_local"), lambda **kw: {"status": "success"}
        )


def test_13_sqlite_connections_closed_in_inspect_and_traycer_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Verify opencode_schema.inspect_source closes the connection
    src_db = tmp_path / "opencode.db"
    with sqlite3.connect(src_db) as conn:
        conn.execute(
            "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT)"
        )
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def tracking_connect(*args, **kwargs):
        c = real_connect(*args, **kwargs)
        opened.append(c)
        return c

    monkeypatch.setattr(opencode_schema.sqlite3, "connect", tracking_connect)
    opencode_schema.inspect_source(src_db)
    assert opened
    for c in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            c.execute("SELECT 1")

    # Verify traycer_local.parse_database closes connection if stat() fails
    chat_db = tmp_path / "chat.db"
    with sqlite3.connect(chat_db) as conn:
        conn.execute("CREATE TABLE t (x INT)")
    closed = []

    class FakeConn:
        def close(self):
            closed.append(True)

    monkeypatch.setattr(traycer_local, "parse_facts", lambda *a, **kw: None)
    monkeypatch.setattr(traycer_local, "sqlite_read_only", lambda _p: FakeConn())

    class BadPath(type(chat_db)):
        def stat(self, *a, **kw):
            raise OSError("gone")

    with pytest.raises(OSError, match="gone"):
        traycer_local.parse_database(BadPath(chat_db))
    assert closed == [True]


def test_14_pricing_digest_distinguishes_changed_prices_same_length(tmp_path: Path) -> None:
    f = tmp_path / "sample.jsonl"
    f.write_text("{}\n", encoding="utf-8")

    class FakePricing:
        def __init__(self, prices):
            self.prices = prices

    p1 = FakePricing((("gpt-5", Decimal("1.00")),))
    p2 = FakePricing((("gpt-5", Decimal("2.00")),))
    assert unchanged.pricing_digest(p1) != unchanged.pricing_digest(p2)
    assert unchanged.signature([f], p1) != unchanged.signature([f], p2)


# ---------------------------------------------------------------------------
# Group B — Quotas, Aggregation, Forecasting & Plan Value (#4, #5, #6, #15-#21)
# ---------------------------------------------------------------------------


def test_04_codex_unavailable_poll_preserves_verification_metadata(tmp_path: Path) -> None:
    from spend_app import codex_quota

    settings = make_settings(tmp_path / "spend.db")
    db.initialize(settings.database_path)
    t0 = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=5)
    t0_iso = t0.isoformat().replace("+00:00", "Z")
    t1_iso = t1.isoformat().replace("+00:00", "Z")
    reset = (t0 + timedelta(days=3)).isoformat().replace("+00:00", "Z")

    valid = QuotaSample(
        provider_key="codex",
        limit_key="weekly",
        label="Weekly",
        unit="pct",
        source="codex_local_jsonl",
        used=42.0,
        allowance=100.0,
        pct=42.0,
        resets_at=reset,
        pool_id="codex",
        scope="default-scope",
        observed_at=t0_iso,
    )
    poll_quotas(
        settings.database_path,
        collectors={"codex": lambda: [valid]},
        now=lambda: t0_iso,
    )

    # Simulate a synced valid row preserved when an unavailable poll arrives
    with db.connect(settings.database_path) as conn:
        conn.execute("UPDATE quotas SET source='sync:laptop' WHERE provider_key='codex'")

    unavail = QuotaSample(
        provider_key="codex",
        limit_key="weekly",
        label="Weekly",
        unit="unavailable",
        source="codex_local_jsonl",
        reason="transient read error",
    )
    poll_quotas(
        settings.database_path,
        collectors={"codex": lambda: [unavail]},
        now=lambda: t1_iso,
    )

    with db.connect(settings.database_path) as conn:
        meta = json.loads(
            conn.execute(
                "SELECT value FROM app_meta WHERE key=?",
                (codex_quota.meta_key("codex"),),
            ).fetchone()[0]
        )
    assert meta["poolId"] == "codex"
    assert meta["pct"] == 42.0
    assert meta["resetsAt"] == reset


def test_05_capacity_forecast_handles_tiny_burn_and_nan() -> None:
    now = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    reset = (now + timedelta(days=5)).isoformat().replace("+00:00", "Z")
    far_reset = (now + timedelta(days=4000)).isoformat().replace("+00:00", "Z")
    samples = [
        {"resets_at": reset, "sampled_at": (now - timedelta(minutes=30)).isoformat().replace("+00:00", "Z"), "pct": 10.0},
        {"resets_at": reset, "sampled_at": now.isoformat().replace("+00:00", "Z"), "pct": 10.0 + 1e-15},
    ]
    paced = capacity_forecast.project_pace(samples, now=now, resets_at=reset, pct=10.0, stale_after=300)
    assert paced is not None and paced["state"] == "safe"

    far_samples = [
        {"resets_at": far_reset, "sampled_at": (now - timedelta(minutes=30)).isoformat().replace("+00:00", "Z"), "pct": 10.0},
        {"resets_at": far_reset, "sampled_at": now.isoformat().replace("+00:00", "Z"), "pct": 10.0 + 1e-12},
    ]
    far_paced = capacity_forecast.project_pace(far_samples, now=now, resets_at=far_reset, pct=10.0, stale_after=300)
    assert far_paced is not None and far_paced["state"] == "safe"

    nan_samples = [
        {"resets_at": reset, "sampled_at": (now - timedelta(minutes=30)).isoformat().replace("+00:00", "Z"), "pct": float("nan")},
        {"resets_at": reset, "sampled_at": now.isoformat().replace("+00:00", "Z"), "pct": float("nan")},
    ]
    assert capacity_forecast.project_pace(nan_samples, now=now, resets_at=reset, pct=10.0, stale_after=300) is None
    assert capacity_forecast.project_pace(samples, now=now, resets_at=reset, pct=float("nan"), stale_after=300) is None

    uf = capacity_forecast.usage_forecast(
        tokens=100,
        tokens_per_hour=1e-12,
        pct=10.0,
        allowance=10_000_000,
        unit="tokens",
        resets_at=reset,
        now=now,
    )
    assert uf is not None and uf["state"] == "safe"
    # Subnormal pct must not raise ZeroDivisionError
    assert capacity_forecast.usage_forecast(
        tokens=100, tokens_per_hour=10.0, pct=1e-323, allowance=None, unit="pct", resets_at=reset, now=now
    ) is None
    # NaN tokens / tokens_per_hour must return None
    assert capacity_forecast.usage_forecast(
        tokens=float("nan"), tokens_per_hour=10.0, pct=10.0, allowance=1000, unit="tokens", resets_at=reset, now=now
    ) is None
    assert capacity_forecast.usage_forecast(
        tokens=100, tokens_per_hour=float("nan"), pct=10.0, allowance=10_000_000, unit="tokens", resets_at=reset, now=now
    ) is None
    # Extreme allowance/rate must not emit non-finite burnPctPerHour
    uf_inf = capacity_forecast.usage_forecast(
        tokens=0, tokens_per_hour=1e10, pct=None, allowance=1e-300, unit="tokens", resets_at=reset, now=now
    )
    assert uf_inf is not None and uf_inf["burnPctPerHour"] is None

    # balance_runway must never emit NaN/Inf or bogus 0-day estimates
    pts = [(now - timedelta(days=2), 10.0), (now, 5.0)]
    assert capacity_forecast.balance_runway(pts, remaining=float("nan"))["state"] == "learning"
    assert capacity_forecast.balance_runway(pts, remaining=float("inf"))["state"] == "learning"
    bad_pts = [(now - timedelta(days=2), 10.0), (now - timedelta(days=1), float("nan")), (now, 5.0)]
    r = capacity_forecast.balance_runway(bad_pts, remaining=5.0)
    assert r["state"] == "estimate" and r["dailyUsd"] == 2.5


def test_06_plans_value_handles_nan_and_negative_cost_usd() -> None:
    assert plans_value._decimal("NaN") is None
    assert plans_value._decimal(Decimal("NaN")) is None
    assert plans_value._decimal("Infinity") is None
    assert plans_value._decimal(True) is None

    pricing = PricingEngine.load(Path(__file__).resolve().parents[1] / "pricing")
    group = {
        "group_id": "g1",
        "name": "Test Plan",
        "tool_keys": ("codex",),
        "plan_ids": (1,),
        "accrued_cost": Decimal(20),
    }
    events = [
        {
            "source": "openai_admin",
            "tool_key": "codex",
            "model_key": "gpt-5",
            "occurred_at": "2026-12-01T12:00:00Z",
            "input_tokens": 100,
            "output_tokens": 10,
            "cost_usd": -5.0,
            "computed_cost_usd": "NaN",
        },
        {
            "source": "codex_local",
            "tool_key": "codex",
            "model_key": "unknown-charge-only",
            "occurred_at": "2026-12-01T12:05:00Z",
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": -2.5,
            "telemetry_complete": False,
        },
    ]
    row = plans_value.assemble_group_valuation(
        group, events=events, unpriced_events=[], source_health=[], pricing=pricing
    )
    assert row["groupId"] == "g1"


def test_15_reported_charges_usd_when_filtered_by_tool(tmp_path: Path) -> None:
    settings = make_settings(tmp_path / "spend.db")
    db.initialize(settings.database_path)
    pricing = PricingEngine.load(settings.pricing_path)
    now = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    start = datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
    end = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)

    with db.connect(settings.database_path) as conn:
        db.upsert_cost_bucket(
            conn,
            db.ProviderCostBucket(
                source="openai_admin",
                starting_at=start.isoformat().replace("+00:00", "Z"),
                ending_at=end.isoformat().replace("+00:00", "Z"),
                project_id="proj-1",
                line_item="tokens",
                model_key="gpt-5",
                cost_usd=12.0,
                raw_id="openai-cost:1",
                ingested_at=now.isoformat().replace("+00:00", "Z"),
            ),
        )

    summary = aggregate.aggregate_summary(
        database_path=settings.database_path,
        pricing=pricing,
        window_key="1d",
        tool="codex",
        timezone="UTC",
        cache_threshold=0.75,
        now=now,
    )
    assert summary["totals"]["reportedChargesUsd"] is not None
    assert summary["totals"]["reportedChargesUsd"] > 0


def test_16_aggregate_health_marks_unavailable_payg_lane_unavailable(tmp_path: Path) -> None:
    settings = make_settings(tmp_path / "spend.db")
    db.initialize(settings.database_path)
    now = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    now_iso = now.isoformat().replace("+00:00", "Z")
    poll_quotas(
        settings.database_path,
        collectors={
            "openrouter": lambda: [
                QuotaSample(
                    provider_key="openrouter",
                    limit_key="balance",
                    label="OpenRouter funds remaining",
                    unit="unavailable",
                    source="openrouter_credits_api",
                    is_payg=True,
                    reason="HTTP 401 unauthorized",
                )
            ]
        },
        now=lambda: now_iso,
    )
    health = aggregate.aggregate_health(database_path=settings.database_path, now=now)
    or_row = next(q for q in health["quotas"] if q["providerKey"] == "openrouter")
    assert or_row["status"] == "unavailable"
    assert "401" in (or_row["reason"] or "")


def test_17_openrouter_applies_429_throttle() -> None:
    samples = openrouter_quota_samples(
        collector=lambda: {
            "status": "error",
            "httpStatus": 429,
            "retryAfterSeconds": 180,
            "detail": "Rate limited",
        }
    )
    assert len(samples) == 1
    assert samples[0].throttle_seconds == 180


def test_18_enriched_unpriced_updates_exact_and_derived_counts(tmp_path: Path) -> None:
    settings = make_settings(tmp_path / "spend.db")
    db.initialize(settings.database_path)
    pricing = PricingEngine.load(settings.pricing_path)
    now = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    ts = (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")

    with db.connect(settings.database_path) as conn:
        db.upsert_usage_event(
            conn,
            db.UsageEvent(
                source="openai_admin",
                tool_key="codex",
                model_key="gpt-5",
                occurred_at=ts,
                session_id="s1",
                project=None,
                input_tokens=1000,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=100,
                reasoning_tokens=None,
                cost_usd=None,
                computed_cost_usd=0.05,
                raw_id="exact-1",
                ingested_at=ts,
                is_exact=True,
            ),
        )
        db.upsert_unpriced_event(
            conn,
            db.UnpricedUsageEvent(
                source="openai_admin",
                tool_key="codex",
                model_key="unlisted-future-model",
                occurred_at=ts,
                session_id="s2",
                project=None,
                input_tokens=1000,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=100,
                reasoning_tokens=None,
                unclassified_tokens=0,
                cost_usd=0.10,
                telemetry_complete=True,
                raw_id="reported-unpriced-1",
                ingested_at=ts,
            ),
        )

    summary = aggregate.aggregate_summary(
        database_path=settings.database_path,
        pricing=pricing,
        window_key="1d",
        tool="all",
        timezone="UTC",
        cache_threshold=0.75,
        now=now,
    )
    codex_tool = next(t for t in summary["tools"] if t["key"] == "codex")
    assert codex_tool["isExact"] is False
    assert codex_tool["valueMarker"] == "≈"

    # Unvalued incomplete-telemetry row must NOT be marked isExact=True
    settings2 = make_settings(tmp_path / "spend2.db")
    db.initialize(settings2.database_path)
    with db.connect(settings2.database_path) as conn:
        db.upsert_unpriced_event(
            conn,
            db.UnpricedUsageEvent(
                source="codex_local",
                tool_key="codex",
                model_key="gpt-5",
                occurred_at=ts,
                session_id="s3",
                project=None,
                input_tokens=1000,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=100,
                reasoning_tokens=None,
                unclassified_tokens=0,
                cost_usd=None,
                telemetry_complete=False,
                raw_id="incomplete-1",
                ingested_at=ts,
            ),
        )
    summary2 = aggregate.aggregate_summary(
        database_path=settings2.database_path,
        pricing=pricing,
        window_key="1d",
        tool="all",
        timezone="UTC",
        cache_threshold=0.75,
        now=now,
    )
    codex2 = next(t for t in summary2["tools"] if t["key"] == "codex")
    assert codex2["value"] is None
    assert codex2["isExact"] is False


def test_19_zcode_incomplete_mtd_propagates_to_opencode_plan_underuse(tmp_path: Path) -> None:
    from spend_app.plan_service import create_plan

    settings = make_settings(tmp_path / "spend.db")
    db.initialize(settings.database_path)
    pricing = PricingEngine.load(settings.pricing_path)
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    now_iso = now.isoformat().replace("+00:00", "Z")
    ts = datetime(2026, 12, 5, 12, 0, tzinfo=UTC).isoformat().replace("+00:00", "Z")

    with db.connect(settings.database_path) as conn:
        create_plan(
            conn,
            {
                "name": "Z.AI Coding Plan",
                "tool_key": "opencode",
                "amount_usd": "60",
                "cadence": "monthly",
                "start_date": "2026-12-01",
                "end_date": None,
            },
        )
    # Seed a readable active opencode quota row so opencode is NOT in unread_keys
    poll_quotas(
        settings.database_path,
        collectors={
            "opencode": lambda: [
                QuotaSample(
                    provider_key="opencode",
                    limit_key="5h",
                    label="5h window",
                    unit="pct",
                    source="zai_quota_endpoint",
                    used=5.0,
                    allowance=100.0,
                    pct=5.0,
                    resets_at=(now + timedelta(hours=3)).isoformat().replace("+00:00", "Z"),
                )
            ]
        },
        now=lambda: now_iso,
    )
    # Before adding incomplete zcode usage, plan_underuse IS emitted
    before = aggregate.aggregate_summary(
        database_path=settings.database_path,
        pricing=pricing,
        window_key="1d",
        tool="all",
        timezone="UTC",
        cache_threshold=0.75,
        now=now,
    )
    assert any(item.get("key") == "plan_underuse" for item in before["waste"]["items"])

    # After adding an unpriced zcode event in MTD, opencode completeness becomes False
    with db.connect(settings.database_path) as conn:
        db.upsert_unpriced_event(
            conn,
            db.UnpricedUsageEvent(
                source="zcode_local",
                tool_key="zcode",
                model_key="unpriced-zcode-model",
                occurred_at=ts,
                session_id="z1",
                project=None,
                input_tokens=50000,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=5000,
                reasoning_tokens=None,
                unclassified_tokens=0,
                cost_usd=None,
                telemetry_complete=True,
                raw_id="zcode-unpriced-1",
                ingested_at=ts,
            ),
        )

    after = aggregate.aggregate_summary(
        database_path=settings.database_path,
        pricing=pricing,
        window_key="1d",
        tool="all",
        timezone="UTC",
        cache_threshold=0.75,
        now=now,
    )
    assert not any(item.get("key") == "plan_underuse" for item in after["waste"]["items"])


def test_20_stale_after_seconds_uses_profile_cadence() -> None:
    assert capacity_forecast.stale_after_seconds("claude-code-work", active=False) == 600
    assert capacity_forecast.stale_after_seconds("opencode-go-alt", active=False) == 600


def test_21_plans_value_report_local_to_not_before_local_from_at_midnight() -> None:
    midnight = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
    report = plans_value.assemble_plans_value_report(
        period_key="this_month",
        as_of=midnight,
        zone=ZoneInfo("UTC"),
        groups_data=[],
        unassigned_data={},
        sources_data=[],
        from_utc=midnight,
        to_utc=midnight,
    )
    assert report["localFrom"] == "2026-12-01"
    assert report["localTo"] == "2026-12-01"

    # Midnight DST fall-back (America/Havana 2026-11-01): 04:00Z (00:00-04) -> 05:00Z (00:00-05)
    havana = ZoneInfo("America/Havana")
    dst_start = datetime(2026, 11, 1, 4, 0, 0, tzinfo=UTC)
    dst_end = datetime(2026, 11, 1, 5, 0, 0, tzinfo=UTC)
    dst_report = plans_value.assemble_plans_value_report(
        period_key="this_month",
        as_of=dst_end,
        zone=havana,
        groups_data=[],
        unassigned_data={},
        sources_data=[],
        from_utc=dst_start,
        to_utc=dst_end,
    )
    assert dst_report["localFrom"] == "2026-11-01"
    assert dst_report["localTo"] == "2026-11-01"


# ---------------------------------------------------------------------------
# Group C — API, Auth, Sync & DB (#3, #8, #22, #23, #24, #25, #26)
# ---------------------------------------------------------------------------


def test_03_upsert_session_preserves_ended_at_when_updated_with_none(tmp_path: Path) -> None:
    db_path = tmp_path / "sess.db"
    db.initialize(db_path)
    with db.connect(db_path) as conn:
        db.upsert_session(
            conn,
            session_id="s-1",
            tool_key="codex",
            project="proj",
            started_at="2026-12-01T10:00:00Z",
            ended_at="2026-12-01T10:30:00Z",
            model_key="gpt-5",
        )
        db.upsert_session(
            conn,
            session_id="s-1",
            tool_key="codex",
            project=None,
            started_at="2026-12-01T10:05:00Z",
            ended_at=None,
            model_key="gpt-5",
        )
        row = conn.execute("SELECT started_at, ended_at FROM sessions WHERE session_id='s-1'").fetchone()
    assert row["started_at"] == "2026-12-01T10:00:00Z"
    assert row["ended_at"] == "2026-12-01T10:30:00Z"


def test_08_paired_spoke_machines_mutation_does_not_fall_through_on_hub_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app.local_access import read_local_key
    from spend_app.setup_wizard import write_setup_state

    settings = make_settings(tmp_path / "spoke.db")
    app = create_app(settings, enable_scheduler=False)
    with db.connect(settings.database_path) as conn:
        write_setup_state(
            conn,
            {
                "role": "spoke",
                "spokeConfig": {
                    "enabled": True,
                    "hubUrl": "https://hub.example",
                    "credentialOrigin": "https://hub.example",
                    "token": "br_m_spoke1_" + "a" * 43,
                },
            },
        )

    def fail_hub(*args, strict=False, **kwargs):
        assert strict is True
        raise sync.HubMutationError("Hub unavailable", 503, code="HUB-501")

    monkeypatch.setattr(sync, "post_to_configured_hub", fail_hub)
    bearer = "Bearer " + read_local_key(settings.database_path)

    async def exercise():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:17331",
            headers={"Authorization": bearer, "X-BURNRATE-Request": "1"},
        ) as client:
            return await client.post(
                "/api/machines",
                json={"action": "rename", "id": "local", "name": "RenamedLocally"},
            )

    res = asyncio.run(exercise())
    assert res.status_code == 503
    with db.connect(settings.database_path) as conn:
        state = sync._read_state(conn)
    assert state.get("hub_name") != "RenamedLocally"


def test_22_slow_hub_read_does_not_block_bounded_local_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app.local_access import read_local_key

    settings = make_settings(tmp_path / "spoke.db")
    hub_started = threading.Event()
    hub_release = threading.Event()

    def slow_hub(_settings, path, *args, **kwargs):
        if path == "/api/spend/usage":
            hub_started.set()
            assert hub_release.wait(5)
            return {"total": {"tokens": 0, "valueUsd": 0}, "providers": [], "machines": []}
        return None

    monkeypatch.setattr(sync, "fetch_from_configured_hub", slow_hub)
    app = create_app(settings, enable_scheduler=False)
    bearer = "Bearer " + read_local_key(settings.database_path)

    async def exercise():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": bearer},
        ) as client:
            usage_task = asyncio.create_task(client.get("/api/spend/usage"))
            try:
                assert await asyncio.to_thread(hub_started.wait, 2)
                hud_res = await asyncio.wait_for(client.get("/api/spend/hud"), 2)
                assert hud_res.status_code == 200
            finally:
                hub_release.set()
                assert (await usage_task).status_code == 200

    asyncio.run(exercise())


def test_23_export_sync_batch_skips_out_of_range_timestamps(tmp_path: Path) -> None:
    spoke_db = tmp_path / "spoke.db"
    hub_db = tmp_path / "hub.db"
    db.initialize(spoke_db)
    db.initialize(hub_db)
    pricing = PricingEngine.load(Path(__file__).resolve().parents[1] / "pricing")
    now = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)

    with db.connect(spoke_db) as conn:
        for raw_id, ts in (
            ("epoch-row", "1970-01-01T00:00:00Z"),
            ("future-row", "2099-01-01T00:00:00Z"),
            ("good-row", "2026-12-04T11:00:00Z"),
        ):
            db.upsert_usage_event(
                conn,
                db.UsageEvent(
                    source="codex_local",
                    tool_key="codex",
                    model_key="gpt-5",
                    occurred_at=ts,
                    session_id=None,
                    project=None,
                    input_tokens=100,
                    cached_input_tokens=0,
                    cache_write_tokens=0,
                    cache_write_1h_tokens=0,
                    output_tokens=10,
                    reasoning_tokens=None,
                    cost_usd=None,
                    computed_cost_usd=0.01,
                    raw_id=raw_id,
                    ingested_at="2026-12-04T11:00:00Z",
                    is_exact=False,
                ),
            )

    batch, _ = sync.export_sync_batch(spoke_db, pricing=pricing, now=now)
    kinds = {c["raw_id"]: c["kind"] for c in batch["usageChanges"]["changes"]}
    assert kinds == {"epoch-row": "skip", "future-row": "skip", "good-row": "usage"}
    assert [r["raw_id"] for r in batch["usageEvents"]] == ["good-row"]

    res = sync.apply_sync_push(hub_db, pricing, machine_id="spoke-1", body=batch, now=now)
    assert res["eventsWritten"] == 1
    assert res["usageChangesSkipped"] == 2


def test_24_machine_last_seen_mem_thread_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_db = tmp_path / "hub.db"
    db.initialize(hub_db)
    tokens = []
    for i in range(10):
        reg = sync.register_machine(hub_db, name=f"M{i}", device_id=f"dev-thread-{i:04d}")
        tokens.append(reg["token"])

    monkeypatch.setattr(sync, "_MACHINE_LAST_SEEN_MAX", 4)
    errors: list[Exception] = []

    def worker(tok: str) -> None:
        try:
            for _ in range(25):
                assert sync.authenticate_machine_token(hub_db, tok) is not None
                with db.connect(hub_db) as conn:
                    sync.list_machines(conn)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, tokens))
    assert errors == []


def test_25_origin_and_host_reject_empty_userinfo_and_invalid_ports() -> None:
    for bad in (
        "https://@hub.example",
        "https://:@hub.example",
        "http://@127.0.0.1:17331",
        "http://127.0.0.1:abc",
        "http://127.0.0.1:99999",
        "https://hub.example:",
        "http://127.0.0.1:0",
    ):
        with pytest.raises(ValueError):
            hub_origin(bad)

    for bad_host in (
        "@127.0.0.1",
        ":@127.0.0.1",
        "127.0.0.1:abc",
        "127.0.0.1:99999",
        "127.0.0.1:",
        "[::1]:",
        "127.0.0.1:0",
    ):
        assert host_allowed(bad_host) is False
    assert host_allowed("127.0.0.1:17331") is True
    assert host_allowed("[::1]:17331") is True


def test_26_hub_proxy_cache_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sync, "_HUB_PROXY_CACHE_MAX", 5)
    sync.clear_hub_proxy_cache()

    class FakeClient:
        def get(self, path, params=None, headers=None):
            return httpx.Response(200, json={"ok": True, "params": params})

    hub_url = "https://bounded-cache.example"
    sync.register_hub_test_client(hub_url, FakeClient())
    try:
        for i in range(12):
            key = (hub_url, "/api/spend/entity", (("key", f"m{i}"),), "tok-digest")
            data = sync._read_hub_copy(key, hub_url, "tok", "/api/spend/entity", {"key": f"m{i}"})
            assert data is not None
        assert len(sync._HUB_PROXY_CACHE) <= 5
    finally:
        sync._HUB_TEST_CLIENTS.pop(hub_url, None)
        sync.clear_hub_proxy_cache()


# ---------------------------------------------------------------------------
# Group D — Frontend UI & Native Desktop (#9, #10, #27, #28, #29, #30)
# ---------------------------------------------------------------------------


def test_09_10_27_28_29_30_frontend_and_desktop_bugfixes(tmp_path: Path) -> None:
    ui = (Path(__file__).resolve().parents[1] / "spend_app" / "wealthfront_ui.html").read_text(encoding="utf-8")
    tab = (Path(__file__).resolve().parents[1] / "spend_app" / "tab_ui.html").read_text(encoding="utf-8")

    # #9: No duplicate state.diagnostics key; H10 uses state.diagnosticsData
    assert "diagnosticsData: null," in ui
    assert "const payload = state.diagnosticsData;" in ui
    assert "state.diagnosticsData = { health: res.health || null, freshness: res.freshness || null };" in ui
    assert 'diagnostics: { busy: false, text: "", status: "", showBox: false, isError: false },' in ui

    # #10: Password reset inputs are ctx-prefixed and submit passes ctx
    assert 'id="${prefix}cloudResetEmailInput"' in ui
    assert 'id="${prefix}cloudResetCode"' in ui
    assert 'id="${prefix}cloudResetNewPass"' in ui
    assert 'id="${prefix}cloudResetDisconnect"' in ui
    assert 'data-cloud-ctx="${esc(ctx)}"' in ui
    assert "cloudSubmitPasswordReset(this.dataset.cloudCtx)" in ui
    assert 'document.getElementById(`${prefix}cloudResetEmailInput`)' in ui

    # #27: syncPillLimitFromHost checks 'general', not 'app'
    assert 'state.settingsTab === "app"' not in ui
    assert 'if (state.settingsOpen && state.settingsTab === "general") renderSettingsBody();' in ui

    # #28: submitPlanEdit preserves toolKey
    assert "toolKey: item.tool_key, name: item.name" in ui

    # #29: tab_ui.html guards fillCard, expand.then, rafMeasure with fillSeq + cardOpen, and set_pill_limit fallback
    assert "if (!cardOpen || !state || !canShowCard(state)) return;" in tab
    assert 'if (seq !== fillSeq || !cardOpen || $("cardWrap").hidden) return;' in tab
    assert "else if (cardOpen) fillCard(false);" in tab

    # #30a: burnrateHost.setUpdate patches in place
    assert 'if (state.settingsOpen && state.settingsTab === "general" && !patchGeneralSettingsInPlace()) {' in ui

    # #30b: DesktopBridge.call_page executes FIFO on a single worker thread and stops cleanly
    bridge = DesktopBridge(DemoClient(), demo=True)
    seen: list[str] = []
    done = threading.Event()

    class OrderedWindow:
        def evaluate_js(self, js: str) -> None:
            seen.append(js)
            if len(seen) == 25:
                done.set()

    bridge._window = OrderedWindow()
    for i in range(25):
        bridge.call_page("notify", f"msg-{i:02d}")
    assert done.wait(5)
    assert [s.split('notify("')[1].split('")')[0] for s in seen] == [f"msg-{i:02d}" for i in range(25)]
    worker = bridge._page_call_worker
    bridge._stop_page_worker()
    if worker is not None:
        worker.join(timeout=2.0)
        assert not worker.is_alive()

    # #30c: Updater._download_asset throttles chunk progress callbacks
    from spend_app import native_update as nu

    chunks = [b"x" * 1024 for _ in range(300)]
    total_size = sum(len(c) for c in chunks)
    sha = hashlib.sha256(b"".join(chunks)).hexdigest()
    asset = nu.Asset(
        url="https://github.com/kamol-nazarov/myBurnRate/releases/download/v9.9.9/myBurnRate_9.9.9_x64-setup.exe",
        size=total_size,
        sha256=sha,
        signature="sig",
    )

    class ChunkResponse:
        status = 200

        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def iter_chunks(self, _size: int):
            yield from chunks

        def close(self) -> None:
            return None

    updater = nu.Updater(
        current_version="0.6.14",
        data_dir=tmp_path,
        fetcher=lambda _url, _timeout: ChunkResponse(),
    )
    events = []
    dest = tmp_path / "dl.exe"
    updater._download_asset(asset, dest, progress=events.append)
    pcts = [e["percent"] for e in events if e["phase"] == "downloading"]
    assert pcts[0] == 0.0 and pcts[-1] == 100.0
    assert pcts == sorted(pcts)
    assert len(pcts) <= 105  # throttled vs 301 per-chunk callbacks


# ---------------------------------------------------------------------------
# Low & Residual Findings — Batch 1 (Adapters & Connections)
# ---------------------------------------------------------------------------


def test_low_connections_missing_location_passes_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app.connection_paths import LocationError

    settings = make_settings(tmp_path / "spend.db")
    db.initialize(settings.database_path)
    pricing = PricingEngine.load(settings.pricing_path)

    completions: list[dict] = []

    class FakeStore:
        def read(self) -> dict:
            return {
                "bindings": {
                    "claude_local": {
                        "enabled": True,
                        "revision": 7,
                        "location": str(tmp_path / "missing-dir"),
                        "patterns": None,
                    }
                },
                "profiles": {},
            }

    class FakeService:
        def __init__(self, _settings) -> None:
            self.store = FakeStore()

        def cleanup(self) -> None:
            pass

        def completion(self, key: str, revision: int, result: dict, profile: str = "default") -> None:
            completions.append({"key": key, "revision": revision, "result": result, "profile": profile})

    monkeypatch.setattr(connections, "Service", FakeService)

    def raise_missing(*_args, **_kwargs):
        raise connections.MissingLocation("missing")

    monkeypatch.setattr(connections, "managed_job", raise_missing)

    class FakeSpec:
        key = "claude_local"
        connection = None

    with pytest.raises(LocationError):
        connections.execute(settings, pricing, FakeSpec(), lambda **_kw: {})

    assert len(completions) == 1
    assert completions[0]["result"] == {"status": "failed", "reason": "location_missing"}


def test_low_grok_updates_blank_lines_and_invalid_utf8(tmp_path: Path) -> None:
    from spend_app.adapters import grok_local, grok_native

    root = tmp_path / ".grok"
    upd = root / "sessions" / "proj" / "s1" / "updates.jsonl"
    upd.parent.mkdir(parents=True)
    line1 = json.dumps(
        {
            "params": {
                "sessionId": "s1",
                "_meta": {"agentTimestampMs": 1_790_000_000_000, "eventId": "e1"},
                "update": {
                    "usage": {
                        "inputTokens": 100,
                        "outputTokens": 20,
                        "cachedReadTokens": 0,
                        "cachedWriteTokens": 0,
                    }
                },
            }
        }
    ).encode("utf-8")
    # Valid JSON structure containing a raw non-UTF-8 byte inside a string value
    line2 = (
        b'{"params":{"sessionId":"s1","_meta":{"agentTimestampMs":1790000010000,"eventId":"e2"},'
        b'"note":"bad-\xff-byte","update":{"usage":{"inputTokens":50,"outputTokens":10,'
        b'"cachedReadTokens":0,"cachedWriteTokens":0}}}}'
    )
    upd.write_bytes(b"\n   \n" + line1 + b"\n\t\n" + line2 + b"\n\n")

    grok_local.reset_state()
    rows, issues, found = grok_local._session_updates(root)
    assert found == 1
    assert len(rows) == 2
    assert issues == []

    native_issues: list[str] = []
    native_models: dict[str, set[str]] = {}
    native_rows = grok_native._read_file(upd, grok_local.parse_log, native_issues, native_models)
    assert len(native_rows) == 2
    assert native_issues == []
    grok_local.reset_state()


def test_low_grok_local_single_file_recovers_models_from_updates(tmp_path: Path) -> None:
    from spend_app.adapters import grok_local

    settings = make_settings(tmp_path / "spend.db")
    db.initialize(settings.database_path)
    pricing = PricingEngine.load(settings.pricing_path)

    root = tmp_path / ".grok"
    log_path = root / "logs" / "unified.jsonl"
    log_path.parent.mkdir(parents=True)
    sid = "sess-model-recover"
    # Unified log has a turn WITHOUT any "model changed" line
    turn = json.dumps(
        {
            "ts": "2026-09-02T01:25:05.000Z",
            "src": "shell",
            "pid": 1,
            "lvl": "info",
            "msg": "shell.turn.inference_done",
            "sid": sid,
            "ctx": {
                "loop_index": 1,
                "model_elapsed_ms": 100,
                "attempts": 1,
                "prompt_tokens": 1000,
                "cached_prompt_tokens": 0,
                "completion_tokens": 100,
            },
        }
    )
    log_path.write_text(turn + "\n", encoding="utf-8")

    upd = root / "sessions" / "proj" / sid / "updates.jsonl"
    upd.parent.mkdir(parents=True)
    upd.write_text(
        json.dumps({"params": {"sessionId": sid, "update": {"_meta": {"modelId": "grok-4.6"}}}}) + "\n",
        encoding="utf-8",
    )

    grok_local.reset_state()
    grok_local.ingest(database_path=settings.database_path, pricing=pricing, log_path=log_path)
    with db.connect(settings.database_path) as conn:
        row = conn.execute(
            "SELECT model_key FROM usage_events WHERE source='grok_local' AND session_id=?",
            (sid,),
        ).fetchone()
    assert row is not None
    assert row["model_key"] == "supergrok:grok-4.6"

    # Cached replay of _session_updates still populates models
    cached_models: dict[str, set[str]] = {}
    grok_local._session_updates(root, models=cached_models)
    assert cached_models.get(sid) == {"supergrok:grok-4.6"}
    grok_local.reset_state()


def test_low_claude_empty_session_quarantine_persists_on_cached_replay(tmp_path: Path) -> None:
    from spend_app.adapters import claude_local, file_cache

    settings = make_settings(tmp_path / "spend.db")
    db.initialize(settings.database_path)
    pricing = PricingEngine.load(settings.pricing_path)

    proj = tmp_path / "projects" / "demo"
    proj.mkdir(parents=True)
    bad = proj / "malformed.jsonl"
    bad.write_text("{not-json-1\n{not-json-2\n", encoding="utf-8")

    claude_local._FILE_SIGNATURES.clear()
    claude_local._FILE_COUNTS.clear()
    claude_local._FILE_QUARANTINED.clear()
    claude_local._TAIL_STATE.clear()
    file_cache._LOADED.clear()

    first = claude_local.ingest(
        database_path=settings.database_path,
        pricing=pricing,
        session_glob=str(proj / "*.jsonl"),
    )
    assert first["quarantined"] >= 2
    assert "claude_partial_source_metadata" in first["issues"]

    # In-memory cache hit preserves quarantine count and issue
    second = claude_local.ingest(
        database_path=settings.database_path,
        pricing=pricing,
        session_glob=str(proj / "*.jsonl"),
    )
    assert second["filesSkippedUnchanged"] == 1
    assert second["quarantined"] >= 2
    assert "claude_partial_source_metadata" in second["issues"]

    # Cold process restart (SQLite file_cache warm) also preserves quarantine count
    claude_local._FILE_SIGNATURES.clear()
    claude_local._FILE_COUNTS.clear()
    claude_local._FILE_QUARANTINED.clear()
    claude_local._TAIL_STATE.clear()
    file_cache._LOADED.clear()
    third = claude_local.ingest(
        database_path=settings.database_path,
        pricing=pricing,
        session_glob=str(proj / "*.jsonl"),
    )
    assert third["filesSkippedUnchanged"] == 1
    assert third["quarantined"] >= 2
    assert "claude_partial_source_metadata" in third["issues"]


def test_low_traycer_inspect_source_corrupt_db_raises_location_error(tmp_path: Path) -> None:
    from spend_app.connection_paths import LocationError

    assets = tmp_path / "app-assets"
    assets.mkdir(parents=True)
    db_file = assets / "app-assets.db"
    db_file.write_bytes(b"definitely-not-a-valid-sqlite-database")

    with pytest.raises(LocationError, match="unreadable or corrupted"):
        traycer_local.inspect_source(tmp_path)

    # Valid sqlite_master but corrupt/incompatible usage_analytics_facts query also raises LocationError
    db_file.unlink()
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE usage_analytics_facts (id INTEGER PRIMARY KEY)")
    with pytest.raises(LocationError, match="unreadable or corrupted"):
        traycer_local.inspect_source(tmp_path)


def test_low_pricing_audit_and_readonly_close_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import pricing_audit
    from spend_app.adapters import local_common

    db_path = tmp_path / "audit.db"
    db.initialize(db_path)
    pricing = PricingEngine.load(Path(__file__).resolve().parents[1] / "pricing")

    audit_closed = 0
    real_connect = sqlite3.connect

    class AuditTrackedConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        def close(self) -> None:
            nonlocal audit_closed
            audit_closed += 1
            self._inner.close()

    monkeypatch.setattr(pricing_audit.sqlite3, "connect", lambda *a, **k: AuditTrackedConn(real_connect(*a, **k)))
    pricing_audit.audit(db_path, pricing, now=datetime(2026, 11, 14, tzinfo=UTC))
    assert audit_closed == 1

    ro_closed = 0

    class FailingPragmaConn:
        def execute(self, _sql: str):
            raise sqlite3.OperationalError("simulated pragma failure")

        def close(self) -> None:
            nonlocal ro_closed
            ro_closed += 1

    monkeypatch.setattr(local_common.sqlite3, "connect", lambda *a, **k: FailingPragmaConn())
    with pytest.raises(sqlite3.OperationalError, match="simulated pragma failure"):
        local_common._read_only_connection(db_path)
    assert ro_closed == 1


# ---------------------------------------------------------------------------
# Low & Residual Findings — Batch 2 (Plans, Limits, Quotas, Aggregation)
# ---------------------------------------------------------------------------


def test_low_plan_payload_preserves_zero_amount_and_aware_tz_report() -> None:
    rows = plans_value._plan_payload(
        [
            {
                "plan_id": "free-tier",
                "name": "Free",
                "tool_key": "codex",
                "amount_usd": Decimal(0),
                "accrued_cost": Decimal(0),
                "cadence": "monthly",
            }
        ]
    )
    assert rows[0]["amountUsd"] == "0"
    assert rows[0]["accruedCostUsd"] == "0"

    ny = ZoneInfo("America/New_York")
    # Non-UTC aware datetimes across DST fall-back day (2026-11-01)
    same_midnight = datetime(2026, 11, 1, 0, 0, tzinfo=ny)
    rep_empty = plans_value.assemble_plans_value_report(
        period_key="mtd",
        as_of=same_midnight,
        zone=ny,
        groups_data=[],
        unassigned_data={},
        sources_data=[],
        from_utc=same_midnight,
        to_utc=same_midnight,
    )
    assert rep_empty["localFrom"] == "2026-11-01"
    assert rep_empty["localTo"] == "2026-11-01"
    assert rep_empty["fromUtc"].endswith("Z")

    next_midnight = datetime(2026, 11, 2, 0, 0, tzinfo=ny)
    rep_day = plans_value.assemble_plans_value_report(
        period_key="mtd",
        as_of=next_midnight,
        zone=ny,
        groups_data=[],
        unassigned_data={},
        sources_data=[],
        from_utc=same_midnight,
        to_utc=next_midnight,
    )
    assert rep_day["localFrom"] == "2026-11-01"
    assert rep_day["localTo"] == "2026-11-01"


def test_low_plan_math_forecast_scheduled_changes_and_withheld_reason() -> None:
    from datetime import date

    from spend_app.plan_math import PlanTerms, forecast

    zone = ZoneInfo("UTC")
    old_plan = PlanTerms(
        tool_key="codex",
        name="Plus",
        amount=Decimal(30),
        cadence="monthly",
        start_date=date(2026, 4, 1),
        end_date=None,
    )
    new_plan = PlanTerms(
        tool_key="codex",
        name="Pro",
        amount=Decimal(180),
        cadence="monthly",
        start_date=date(2026, 4, 16),
        end_date=None,
    )

    # Withheld (<10% of month observed) still includes scheduled change without double-counting old plan
    early = forecast(
        plans=[old_plan],
        month_local_date=date(2026, 4, 2),
        zone=zone,
        mtd_usage_value=Decimal(5),
        mtd_usage_complete=True,
        elapsed_seconds=86_400.0,
        scheduled_changes=[(date(2026, 4, 16), new_plan)],
    )
    assert early["available"] is False
    assert "only" in early["reason"]
    # 15 days at $1/day ($15) + 15 days at $6/day ($90) = $105 (not $30, not $120)
    assert early["planCost"] == pytest.approx(105.0, abs=0.01)

    # Mid-month (>=10% observed) with mtd_usage_value=None gets the distinct unavailable reason
    mid = forecast(
        plans=[old_plan],
        month_local_date=date(2026, 4, 15),
        zone=zone,
        mtd_usage_value=None,
        mtd_usage_complete=False,
        elapsed_seconds=14 * 86_400.0,
        scheduled_changes=[(date(2026, 4, 16), new_plan)],
    )
    assert mid["available"] is False
    assert mid["reason"] == "month-to-date usage value unavailable; forecast withheld"
    assert mid["planCost"] == pytest.approx(105.0, abs=0.01)


def test_low_limits_reject_bool_nan_inf_in_grok_and_claude_parsers(tmp_path: Path) -> None:
    from spend_app import limits

    now = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
    fresh_ms = int((now - timedelta(minutes=1)).timestamp() * 1000)
    reset_ms = int((now + timedelta(days=7)).timestamp() * 1000)

    for bad in (True, False, float("nan"), float("inf"), float("-inf")):
        grok_bad = limits._grok_from_traycer_result(
            {
                "usageUpdatedAt": fresh_ms,
                "rateLimits": {"available": True, "period": {"usedPercent": bad, "resetsAt": reset_ms}},
            },
            now=now,
        )
        assert grok_bad["windows"] == []

    grok_sanitized = limits._grok_from_traycer_result(
        {
            "usageUpdatedAt": fresh_ms,
            "rateLimits": {
                "available": True,
                "period": {"usedPercent": 25.0, "resetsAt": reset_ms},
                "onDemandCap": float("nan"),
                "onDemandUsed": True,
                "prepaidBalance": float("inf"),
            },
        },
        now=now,
    )
    assert len(grok_sanitized["windows"]) == 1
    assert grok_sanitized["onDemand"] == {"enabled": False, "usedUsd": 0.0, "limitUsd": None}
    assert grok_sanitized["prepaidBalanceUsd"] == 0.0

    claude_bad = limits._claude_from_traycer_result(
        {
            "rateLimits": {
                "available": True,
                "fiveHour": {"usedPercent": True},
                "sevenDay": {"usedPercent": float("nan")},
                "modelScoped": [{"usedPercent": float("inf"), "displayName": "Opus"}],
            }
        }
    )
    assert claude_bad["windows"] == []

    # Grok log parser must NOT treat boolean creditUsagePercent with historyLen==0 as 0% empty_new_period
    log = tmp_path / "unified.jsonl"
    log.write_text(
        json.dumps(
            {
                "ts": (now - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
                "msg": "billing: fetched credits config",
                "ctx": {
                    "config": {
                        "creditUsagePercent": True,
                        "historyLen": 0,
                        "currentPeriod": {
                            "type": "USAGE_PERIOD_TYPE_WEEKLY",
                            "start": "2026-11-10T00:00:00Z",
                            "end": "2026-11-17T00:00:00Z",
                        },
                    }
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    parsed = limits._grok_limits_from_log(log, now=now)
    assert parsed["windows"] == []


def test_low_codex_quota_backward_clock_step_preserves_polled_at_alignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import codex_quota

    monkeypatch.setattr(codex_quota, "current_scope", lambda: "approved")
    db_path = tmp_path / "spend.db"
    db.initialize(db_path)
    t2 = datetime(2026, 11, 14, 12, 5, tzinfo=UTC)
    t1 = datetime(2026, 11, 14, 12, 4, tzinfo=UTC)  # backward clock step
    sample = QuotaSample(
        provider_key="codex",
        limit_key="weekly",
        label="Codex weekly window",
        unit="pct",
        source="codex_local_telemetry",
        pct=42.0,
        resets_at=(t2 + timedelta(days=5)).isoformat().replace("+00:00", "Z"),
        observed_at=t1.isoformat().replace("+00:00", "Z"),
        pool_id="codex",
        scope="approved",
    )

    poll_quotas(db_path, collectors={"codex": lambda: [sample]}, now=lambda: t2.isoformat().replace("+00:00", "Z"))
    poll_quotas(db_path, collectors={"codex": lambda: [sample]}, now=lambda: t1.isoformat().replace("+00:00", "Z"))

    with db.connect(db_path) as conn:
        rows = codex_quota.read_rows(conn, now=t2 + timedelta(seconds=30))
    weekly = next(r for r in rows if r["provider_key"] == "codex" and r["limit_key"] == "weekly")
    assert weekly["pct"] == 42.0


def test_low_no_id_pricing_and_aggregate_entity_mtd_and_exactness(tmp_path: Path) -> None:
    # Verify zero remaining id(pricing) memo keys anywhere in spend_app/
    app_root = Path(__file__).resolve().parents[1] / "spend_app"
    offenders = [
        str(p.relative_to(app_root))
        for p in app_root.rglob("*.py")
        if "id(pricing)" in p.read_text(encoding="utf-8")
    ]
    assert offenders == []

    settings = make_settings(tmp_path / "spend.db")
    db.initialize(settings.database_path)
    pricing = PricingEngine.load(settings.pricing_path)
    now = datetime(2026, 11, 14, 15, 0, tzinfo=UTC)
    now_iso = now.isoformat().replace("+00:00", "Z")
    earlier = datetime(2026, 11, 3, 10, 0, tzinfo=UTC)

    with db.connect(settings.database_path) as conn:
        db.upsert_usage_event(
            conn,
            db.UsageEvent(
                source="gemini_api",
                tool_key="gemini",
                model_key="gpt-4o",
                occurred_at=earlier.isoformat().replace("+00:00", "Z"),
                session_id="s-early",
                project=None,
                input_tokens=100,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=50,
                reasoning_tokens=None,
                cost_usd=12.50,
                computed_cost_usd=12.50,
                raw_id="gem-early",
                ingested_at=now_iso,
                is_exact=True,
            ),
        )
        db.upsert_usage_event(
            conn,
            db.UsageEvent(
                source="gemini_api",
                tool_key="gemini",
                model_key="gpt-4o",
                occurred_at=(now - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                session_id="s-today",
                project=None,
                input_tokens=100,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=50,
                reasoning_tokens=None,
                cost_usd=2.50,
                computed_cost_usd=2.50,
                raw_id="gem-today",
                ingested_at=now_iso,
                is_exact=True,
            ),
        )
        db.upsert_quota(
            conn,
            provider_key="gemini",
            limit_key="payg",
            label="Gemini PAYG",
            used=None,
            allowance=None,
            unit="usd",
            pct=None,
            resets_at=None,
            source="gemini_api",
            polled_at=now_iso,
            is_payg=True,
        )

    entity = aggregate.aggregate_entity(
        database_path=settings.database_path,
        pricing=pricing,
        kind="tool",
        key="gemini",
        window_key="1d",
        timezone="UTC",
        cache_threshold=0.25,
        now=now,
    )
    # 1d window value is $2.50, but PAYG capacity card month-to-date must reflect full month ($15.00)
    assert entity["value"] == pytest.approx(2.50, abs=0.01)
    assert entity["providerLimits"]
    spend_limit = next(lim for lim in entity["providerLimits"] if lim["limitKey"] == "payg")
    assert spend_limit["used"] == pytest.approx(15.00, abs=0.01)

    # Adding a re-priced (derived) row in unpriced_usage_events makes isExact=False and valueMarker="≈"
    with db.connect(settings.database_path) as conn:
        db.upsert_unpriced_event(
            conn,
            db.UnpricedUsageEvent(
                source="gemini_api",
                tool_key="gemini",
                model_key="claude-sonnet-4-5",
                occurred_at=(now - timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
                session_id="s-today",
                project=None,
                input_tokens=100_000,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=50_000,
                reasoning_tokens=None,
                unclassified_tokens=0,
                telemetry_complete=True,
                cost_usd=None,
                raw_id="gem-repriced",
                ingested_at=now_iso,
            ),
        )
    entity2 = aggregate.aggregate_entity(
        database_path=settings.database_path,
        pricing=pricing,
        kind="tool",
        key="gemini",
        window_key="1d",
        timezone="UTC",
        cache_threshold=0.25,
        now=now,
    )
    assert entity2["value"] is not None and entity2["value"] > 2.50
    assert entity2["isExact"] is False
    assert entity2["valueMarker"] == "≈"

    # Adding a truly unpriceable model makes value=None and isExact=False
    with db.connect(settings.database_path) as conn:
        db.upsert_unpriced_event(
            conn,
            db.UnpricedUsageEvent(
                source="gemini_api",
                tool_key="gemini",
                model_key="definitely-unpriced-model-xyz",
                occurred_at=(now - timedelta(minutes=20)).isoformat().replace("+00:00", "Z"),
                session_id="s-today",
                project=None,
                input_tokens=100,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=50,
                reasoning_tokens=None,
                unclassified_tokens=0,
                telemetry_complete=True,
                cost_usd=None,
                raw_id="gem-unpriced",
                ingested_at=now_iso,
            ),
        )
    entity3 = aggregate.aggregate_entity(
        database_path=settings.database_path,
        pricing=pricing,
        kind="tool",
        key="gemini",
        window_key="1d",
        timezone="UTC",
        cache_threshold=0.25,
        now=now,
    )
    assert entity3["value"] is None
    assert entity3["isExact"] is False
    assert entity3["valueMarker"] is None


# ---------------------------------------------------------------------------
# Low & Residual Findings — Batch 3 (API, DB, Exposure, Sync)
# ---------------------------------------------------------------------------


def test_low_machine_scoped_reads_include_security_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("BURNRATE_CENTRAL_SERVER", "1")
    settings = make_settings(tmp_path / "hub.db")
    db.initialize(settings.database_path)
    reg = sync.register_machine(settings.database_path, name="Spoke", device_id="dev-sec-headers-01")
    app = create_app(settings)
    with TestClient(app, base_url="http://127.0.0.1:17331") as client:
        res = client.get(
            f"/api/spend/summary?machine={reg['machine']['id']}",
            headers={"Authorization": f"Bearer {reg['token']}"},
        )
    assert res.status_code == 200
    assert res.headers.get("x-content-type-options") == "nosniff"
    assert res.headers.get("referrer-policy") == "no-referrer"
    assert res.headers.get("x-frame-options") == "DENY"
    assert res.headers.get("content-security-policy")
    assert res.headers.get("cache-control") == "no-store"


def test_low_db_connect_closes_on_pragma_error_and_prune_handles_naive_iso(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = 0

    class FailingConn:
        row_factory = None

        def execute(self, _sql: str):
            raise sqlite3.OperationalError("wal pragma failed")

        def close(self) -> None:
            nonlocal closed
            closed += 1

    monkeypatch.setattr(db.sqlite3, "connect", lambda *a, **k: FailingConn())
    with pytest.raises(sqlite3.OperationalError, match="wal pragma failed"), db.connect(tmp_path / "fail.db"):
        pass
    assert closed == 1
    monkeypatch.undo()

    db_path = tmp_path / "retain.db"
    db.initialize(db_path)
    with db.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES (?, ?)",
            ("attention.v1.request.naive-old", json.dumps({"at": "2025-01-01T00:00:00"})),
        )
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES (?, ?)",
            ("attention.v1.request.naive-fresh", json.dumps({"at": "2026-11-12T00:00:00"})),
        )
        counts = db.prune_retention_tables(conn, now="2026-11-14T00:00:00")
        remaining = {
            r[0]
            for r in conn.execute("SELECT key FROM app_meta WHERE key LIKE 'attention.v1.request.%'").fetchall()
        }
    assert counts["attention_requests"] == 1
    assert remaining == {"attention.v1.request.naive-fresh"}


def test_low_trusted_proxy_headers_ignores_ws_proto_on_http() -> None:
    from spend_app.exposure import TrustedProxyHeadersMiddleware

    seen_schemes: list[str] = []

    async def inner(scope, _receive, _send):
        seen_schemes.append(scope["scheme"])

    mw = TrustedProxyHeadersMiddleware(inner, trusted=["127.0.0.1"])

    async def run(scope_type: str, proto: str) -> None:
        scope = {
            "type": scope_type,
            "scheme": "http" if scope_type == "http" else "ws",
            "client": ("127.0.0.1", 12345),
            "headers": [(b"x-forwarded-proto", proto.encode("ascii"))],
        }
        await mw(scope, None, None)

    asyncio.run(run("http", "ws"))
    asyncio.run(run("http", "wss"))
    asyncio.run(run("http", "https"))
    asyncio.run(run("websocket", "https"))
    asyncio.run(run("websocket", "wss"))
    assert seen_schemes == ["http", "http", "https", "wss", "wss"]


def test_low_export_sync_batch_filters_invalid_session_agent_and_quota_timestamps(tmp_path: Path) -> None:
    from spend_app import sync_validation

    spoke_db = tmp_path / "spoke.db"
    db.initialize(spoke_db)
    pricing = PricingEngine.load(Path(__file__).resolve().parents[1] / "pricing")
    now = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
    valid_iso = (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    future_reset = (now + timedelta(days=7)).isoformat().replace("+00:00", "Z")

    with db.connect(spoke_db) as conn:
        for sid, started in (("sess-good", valid_iso), ("sess-bad", "1970-01-01T00:00:00Z")):
            db.upsert_usage_event(
                conn,
                db.UsageEvent(
                    source="codex_local",
                    tool_key="codex",
                    model_key="gpt-4o",
                    occurred_at=valid_iso,
                    session_id=sid,
                    project=None,
                    input_tokens=10,
                    cached_input_tokens=0,
                    cache_write_tokens=0,
                    cache_write_1h_tokens=0,
                    output_tokens=5,
                    reasoning_tokens=None,
                    cost_usd=None,
                    computed_cost_usd=0.01,
                    raw_id=f"ev-{sid}",
                    ingested_at=valid_iso,
                ),
            )
            db.upsert_session(
                conn,
                session_id=sid,
                tool_key="codex",
                project=None,
                started_at=started,
                ended_at=valid_iso,
                model_key="gpt-4o",
            )
        db.upsert_agent_run(
            conn,
            id="run-good",
            name="run-good",
            model_key="gpt-4o",
            state="active",
            started_at=valid_iso,
            last_seen_at=valid_iso,
        )
        db.upsert_agent_run(
            conn,
            id="run-bad",
            name="run-bad",
            model_key="gpt-4o",
            state="active",
            started_at="2099-01-01T00:00:00Z",
            last_seen_at=valid_iso,
        )
        db.upsert_quota(
            conn,
            provider_key="codex",
            limit_key="weekly",
            label="Codex weekly",
            used=None,
            allowance=None,
            unit="pct",
            pct=20.0,
            resets_at=future_reset,
            source="codex_local",
            polled_at=valid_iso,
            is_payg=False,
        )
        db.upsert_quota(
            conn,
            provider_key="grok",
            limit_key="weekly",
            label="Grok bad epoch",
            used=None,
            allowance=None,
            unit="pct",
            pct=10.0,
            resets_at="1970-01-01T00:00:00Z",
            source="grok_local",
            polled_at=valid_iso,
            is_payg=False,
        )

    batch, _cursor = sync.export_sync_batch(spoke_db, pricing=pricing, now=now)
    assert [s["session_id"] for s in batch["sessions"]] == ["sess-good"]
    assert [r["id"] for r in batch["agentRuns"]] == ["run-good"]
    assert [(q["provider_key"], q["limit_key"]) for q in batch["quotas"]] == [("codex", "weekly")]
    # Entire exported batch must satisfy hub validation without raising
    sync_validation.validate_push(batch, now)


# ---------------------------------------------------------------------------
# Low & Residual Findings — Batch 4 (Frontend UI & Native Desktop)
# ---------------------------------------------------------------------------


def test_low_frontend_and_desktop_polish_races(tmp_path: Path) -> None:
    ui = (Path(__file__).resolve().parents[1] / "spend_app" / "wealthfront_ui.html").read_text(encoding="utf-8")
    tab = (Path(__file__).resolve().parents[1] / "spend_app" / "tab_ui.html").read_text(encoding="utf-8")

    # tab_ui.html: scheduleShow checks press/dragging/canShowCard BEFORE clearing closeTimer
    sched_idx = tab.index("function scheduleShow()")
    sched_block = tab[sched_idx : sched_idx + 350]
    assert sched_block.index("if (press || dragging || !canShowCard(state)) return;") < sched_block.index(
        "clearTimeout(closeTimer);"
    )

    # tab_ui.html: swallowClick resets on document capture mousedown and only swallows #tab clicks
    assert 'document.addEventListener("mousedown", function () { swallowClick = false; }, true);' in tab
    assert 'if (e.detail > 0 && e.target && e.target.closest && e.target.closest("#tab")) {' in tab

    # wealthfront_ui.html: dragState defers renderReport/renderLimits during pointer hold or active drag and replays on finishDrag
    assert "pendingRender: false," in ui
    assert "if (dragState.active || dragState.pointerId !== null) {" in ui
    assert "if (!dragState.item.isConnected) {" in ui
    assert "const hadPendingRender = dragState.pendingRender;" in ui
    assert "function flushPendingRender() {" in ui
    assert "if (!item.isConnected) {" in ui

    # DesktopBridge.set_pill_limit dispatches syncPillLimitFromHost asynchronously on worker thread
    bridge = DesktopBridge(DemoClient(), preferences=tmp_path / "prefs.json", demo=True)
    caller_tid = threading.get_ident()
    seen: list[tuple[int, str]] = []
    done = threading.Event()

    class AsyncCheckWindow:
        def evaluate_js(self, js: str) -> None:
            seen.append((threading.get_ident(), js))
            done.set()

    bridge._window = AsyncCheckWindow()
    res = bridge.set_pill_limit("claude-code::weekly")
    assert res == {"ok": True, "pillLimit": "claude-code::weekly"}
    assert done.wait(5)
    assert len(seen) == 1
    assert seen[0][0] != caller_tid
    assert 'syncPillLimitFromHost("claude-code::weekly")' in seen[0][1]
    worker = bridge._page_call_worker
    bridge._stop_page_worker()
    if worker is not None:
        worker.join(timeout=2.0)
        assert not worker.is_alive()

