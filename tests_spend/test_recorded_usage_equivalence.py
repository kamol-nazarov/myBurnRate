"""Equivalence tests for spend_app.hud_data.recorded_usage."""

from __future__ import annotations

import hashlib
import math
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from spend_app import aggregate, hud_data
from spend_app.config import Settings
from spend_app.db import (
    UnpricedUsageEvent,
    UsageEvent,
    connect,
    connect_readonly,
    initialize,
    upsert_quota,
    upsert_unpriced_event,
    upsert_usage_event,
)
from spend_app.hud_data import (
    _ingest_staleness,
    _last_success_stamp,
    repo_breakdown,
    window_burn,
)
from spend_app.organization import organization_scope, scoped_raw_id
from spend_app.pricing import PricingEngine, snapshot_pricing
from spend_app.timeutil import epoch_micros, iso_utc

ROOT = Path(__file__).resolve().parents[1]


def _old_recorded_usage(settings, pricing, *, now: datetime, machine: str = "all") -> dict:
    # Baseline from git show 7c90b0d:spend_app/hud_data.py
    pricing = snapshot_pricing(pricing)
    zone = ZoneInfo(settings.timezone)
    local_now = now.astimezone(zone)
    today_start = datetime.combine(local_now.date(), time.min, zone).astimezone(UTC)
    with connect_readonly(settings.database_path) as connection:
        today = aggregate._tracked_value(connection, pricing, today_start, now, "all", settings.timezone,
                                         cap_date=local_now.date(), machine=machine)
        burn, average = aggregate._seven_day_pace(connection, pricing, now, settings.timezone, machine)
        mix = aggregate.TokenMix()
        # The local day can exceed 24 hours at a DST transition. Keep the
        # cache statistic's rolling day and the repository calendar day apart.
        recent_start = now - timedelta(days=1)
        recent = aggregate.usage_projection(connection, pricing, min(today_start, recent_start), now, machine=machine)
        for event in recent:
            if event["when"] < recent_start:
                continue
            mix.add_event(event)
        repos = repo_breakdown([event for event in recent if event["when"] >= today_start])
        last_import = _last_success_stamp(connection)
        capacity = aggregate._capacity_from_rows(
            aggregate._load_quota_rows(connection, now=now), now=now, month_to_date={}
        )
        window_tokens = window_burn(connection, capacity, now=now, today_start=today_start, machine=machine)
    last_import_age, is_stale = _ingest_staleness(last_import, now)
    return {"generatedAt": aggregate._iso(now), "historyUpdatedAt": last_import,
            "lastIngestAt": last_import, "lastIngestAgeSeconds": last_import_age,
            "stale": is_stale,
            "navigation": {"burnRatePerDay": float(burn) if burn is not None else None,
                           "todayUsd": float(today.usage_value) if today.records and today.usage_value is not None else None,
                           "todayTokens": int(today.tokens) if today.records else 0,
                           # Tokens counted above with no published price: the
                           # value is then a floor and the HUD says so.
                           "todayUnpricedTokens": int(today.unpriced_tokens) if today.records else 0,
                           "todayUnpricedModels": sorted(today.unpriced_models) if today.records else [],
                           "tokensAvgPerDay": average, "todayComplete": today.complete if today.records else False},
            "totals": {"cacheReusePct": aggregate._cache_reuse(mix)},
            "windowTokens": window_tokens,
            "repos": repos}


def _assert_exact_equal(old: object, new: object, path: str = "root") -> None:
    assert type(old) is type(new), f"type mismatch at {path}: {type(old)} != {type(new)} ({old!r} vs {new!r})"
    if isinstance(old, float):
        assert not math.isnan(old) and not math.isnan(new), f"NaN at {path}: {old!r} vs {new!r}"
        assert old == new, f"float mismatch at {path}: {old!r} != {new!r}"
        assert math.copysign(1.0, old) == math.copysign(1.0, new), f"signed zero mismatch at {path}"
    elif isinstance(old, dict):
        assert set(old.keys()) == set(new.keys()), f"keys mismatch at {path}: {set(old)} != {set(new)}"
        for key in old:
            _assert_exact_equal(old[key], new[key], f"{path}.{key}")
    elif isinstance(old, (list, tuple)):
        assert len(old) == len(new), f"length mismatch at {path}: {len(old)} != {len(new)}"
        for idx, (a, b) in enumerate(zip(old, new)):
            _assert_exact_equal(a, b, f"{path}[{idx}]")
    else:
        assert old == new, f"mismatch at {path}: {old!r} != {new!r}"


def _make_settings(db_path: Path, timezone: str) -> Settings:
    return Settings(
        database_path=db_path,
        pricing_path=ROOT / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone=timezone,
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40000,
    )


def _insert_corrupt_cost_priced(
    conn,
    *,
    raw_id: str,
    when: datetime,
    source: str = "codex_local",
    tool_key: str = "codex",
    model_key: str = "gpt-5.6-sol",
    project: str | None = "proj-corrupt",
    session_id: str | None = "sess-corrupt",
    cost_usd: object = "NaN",
) -> None:
    conn.execute(
        """
        INSERT INTO usage_events(
            source, tool_key, model_key, occurred_at, session_id, project,
            input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
            output_tokens, reasoning_tokens, cost_usd, computed_cost_usd, is_exact,
            occurred_epoch_us, raw_id, ingested_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source,
            tool_key,
            model_key,
            iso_utc(when),
            session_id,
            project,
            400,
            100,
            0,
            0,
            60,
            None,
            cost_usd,
            0.0,
            0,
            epoch_micros(when),
            raw_id,
            iso_utc(when),
        ),
    )


def _insert_corrupt_cost_unpriced(
    conn,
    *,
    raw_id: str,
    when: datetime,
    source: str = "codex_local",
    tool_key: str = "codex",
    model_key: str = "gpt-5.6-sol",
    project: str | None = "proj-corrupt-u",
    cost_usd: object = "not-a-number",
) -> None:
    conn.execute(
        """
        INSERT INTO unpriced_usage_events(
            source, tool_key, model_key, occurred_at, session_id, project,
            input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
            output_tokens, reasoning_tokens, unclassified_tokens, telemetry_complete,
            cost_usd, occurred_epoch_us, raw_id, ingested_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source,
            tool_key,
            model_key,
            iso_utc(when),
            "sess-corrupt-u",
            project,
            300,
            50,
            0,
            0,
            40,
            None,
            0,
            1,
            cost_usd,
            epoch_micros(when),
            raw_id,
            iso_utc(when),
        ),
    )


def _seed_standard_db(db_path: Path, *, timezone: str, now: datetime) -> None:
    initialize(db_path)
    zone = ZoneInfo(timezone)
    local_now = now.astimezone(zone)
    today_start = datetime.combine(local_now.date(), time.min, zone).astimezone(UTC)
    recent_start = now - timedelta(days=1)

    with connect(db_path) as conn:
        # Ingest run and subscription so lastIngestAt / subscriptions are populated.
        conn.execute(
            "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written) VALUES (?,?,?,?,?)",
            ("codex_local", iso_utc(now - timedelta(minutes=5)), iso_utc(now - timedelta(minutes=2)), "success", 12),
        )
        conn.execute(
            "INSERT INTO subscriptions(tool_key, name, amount_usd, cadence, start_date, end_date) VALUES (?,?,?,?,?,?)",
            ("claude-code", "Claude Max", 200.0, "monthly", "2026-01-01", None),
        )
        # Open quota lanes so window_burn is exercised across weekly and 5h windows.
        upsert_quota(
            conn,
            provider_key="codex",
            limit_key="5h",
            label="Codex 5h",
            unit="pct",
            pct=35.0,
            resets_at=iso_utc(now + timedelta(hours=3)),
            source="codex_local",
            polled_at=iso_utc(now - timedelta(minutes=1)),
        )
        upsert_quota(
            conn,
            provider_key="claude-code",
            limit_key="weekly",
            label="Claude weekly",
            unit="pct",
            pct=22.0,
            resets_at=iso_utc(now + timedelta(days=4)),
            source="claude_local",
            polled_at=iso_utc(now - timedelta(minutes=1)),
        )

        # Boundary events: today_start - 1us, today_start, today_start + 1us;
        # recent_start - 1us, recent_start, recent_start + 1us; now - 1us, now.
        boundary_specs = [
            ("b-mid-before", today_start - timedelta(microseconds=1), "codex_local", "codex", "gpt-5.6-sol", "proj-alpha", 1200, 400, 110),
            ("b-mid-exact", today_start, "codex_local", "codex", "gpt-5.6-sol", "proj-alpha", 1500, 500, 130),
            ("b-mid-after", today_start + timedelta(microseconds=1), "claude_local", "claude-code", "claude-opus-5-5", "proj-beta", 2100, 900, 220),
            ("b-24h-before", recent_start - timedelta(microseconds=1), "codex_local", "codex", "gpt-5.6-sol", "proj-gamma", 800, 200, 90),
            ("b-24h-exact", recent_start, "claude_local", "claude-code", "claude-sonnet-4-6", "proj-gamma", 1000, 300, 120),
            ("b-24h-after", recent_start + timedelta(microseconds=1), "opencode_local", "opencode", "opencode:glm-5.4", "proj-delta", 900, 100, 80),
            ("b-now-before", now - timedelta(microseconds=1), "claude_local", "claude-code", "claude-sonnet-4-6", "proj-epsilon", 700, 250, 75),
            ("b-now-exact", now, "codex_local", "codex", "gpt-5.6-sol", "proj-epsilon", 999, 100, 99),
        ]
        for idx, (rid, when, src, tool, model, proj, inp, cached, out) in enumerate(boundary_specs):
            raw_id = rid if idx % 2 == 0 else f"m:workstation-a:{rid}"
            upsert_usage_event(
                conn,
                UsageEvent(
                    source=src,
                    tool_key=tool,
                    model_key=model,
                    occurred_at=iso_utc(when),
                    session_id=f"sess-{rid}",
                    project=proj,
                    input_tokens=inp,
                    cached_input_tokens=cached,
                    cache_write_tokens=50 if tool == "claude-code" else 0,
                    cache_write_1h_tokens=0,
                    output_tokens=out,
                    reasoning_tokens=None,
                    cost_usd=0.02 if src == "opencode_local" else None,
                    computed_cost_usd=0.01,
                    raw_id=raw_id,
                    ingested_at=iso_utc(now),
                    is_exact=(tool in {"codex", "claude-code"}),
                ),
            )

        # Multi-day history over ~3 days, >5 projects, None project, and multiple machines.
        history_specs = [
            ("h-3d", now - timedelta(hours=70), "codex_local", "codex", "gpt-5.6-sol", "proj-zeta", 3000, 1200, 400, None),
            ("h-2d", now - timedelta(hours=48), "claude_local", "claude-code", "claude-opus-5-5", None, 2500, 500, 300, None),
            ("h-30h", now - timedelta(hours=30), "grok_local", "grok", "supergrok:grok-4.7", "proj-zeta", 1100, 0, 150, 0.14),
            ("m:workstation-a:h-2h", now - timedelta(hours=2), "codex_local", "codex", "gpt-5.6-sol", "proj-zeta", 1400, 600, 180, None),
            ("m:laptop-b:h-1h", now - timedelta(hours=1), "claude_local", "claude-code", "claude-sonnet-4-6", "proj-eta", 1600, 700, 210, None),
            ("h-30m-unpriced-in-priced", now - timedelta(minutes=30), "codex_local", "codex", "unpriced-legacy-model", None, 500, 0, 50, None),
        ]
        for rid, when, src, tool, model, proj, inp, cached, out, cost in history_specs:
            upsert_usage_event(
                conn,
                UsageEvent(
                    source=src,
                    tool_key=tool,
                    model_key=model,
                    occurred_at=iso_utc(when),
                    session_id=f"sess-{rid}",
                    project=proj,
                    input_tokens=inp,
                    cached_input_tokens=cached,
                    cache_write_tokens=0,
                    cache_write_1h_tokens=0,
                    output_tokens=out,
                    reasoning_tokens=None,
                    cost_usd=cost,
                    computed_cost_usd=0.01,
                    raw_id=rid,
                    ingested_at=iso_utc(now),
                    is_exact=False,
                ),
            )

        # Unpriced table rows: exact midnight boundary, incomplete telemetry, unclassified tokens, priced model in staged table.
        unpriced_specs = [
            ("u-mid-exact", today_start, "codex_local", "codex", "unpriced-custom-model", "proj-alpha", 600, 100, 80, 0, True, None),
            ("u-mid-before", today_start - timedelta(microseconds=1), "codex_local", "codex", "unpriced-custom-model", "proj-alpha", 600, 100, 80, 0, True, None),
            ("m:workstation-a:u-incomplete", now - timedelta(minutes=45), "claude_local", "claude-code", "claude-sonnet-4-6", "proj-beta", 700, 0, 90, 0, False, None),
            ("u-unclassified", now - timedelta(minutes=20), "codex_local", "codex", "gpt-5.6-sol", "proj-gamma", 400, 50, 40, 250, True, None),
            ("m:workstation-a:u-now-priced", now - timedelta(minutes=10), "claude_local", "claude-code", "claude-sonnet-4-6", "proj-delta", 1000, 400, 100, 0, True, None),
            ("u-24h-exact", recent_start, "codex_local", "codex", "unpriced-custom-model", None, 200, 0, 25, 0, True, 0.03),
        ]
        for rid, when, src, tool, model, proj, inp, cached, out, unclass, complete, cost in unpriced_specs:
            upsert_unpriced_event(
                conn,
                UnpricedUsageEvent(
                    source=src,
                    tool_key=tool,
                    model_key=model,
                    occurred_at=iso_utc(when),
                    session_id=f"sess-{rid}",
                    project=proj,
                    input_tokens=inp,
                    cached_input_tokens=cached,
                    cache_write_tokens=0,
                    cache_write_1h_tokens=0,
                    output_tokens=out,
                    reasoning_tokens=None,
                    unclassified_tokens=unclass,
                    telemetry_complete=complete,
                    cost_usd=cost,
                    raw_id=rid,
                    ingested_at=iso_utc(now),
                ),
            )

        # Corrupt-cost rows in both tables (local and paired machine).
        _insert_corrupt_cost_priced(conn, raw_id="corrupt-p-local", when=now - timedelta(minutes=15), cost_usd="NaN")
        _insert_corrupt_cost_priced(
            conn, raw_id="m:workstation-a:corrupt-p-ws", when=today_start + timedelta(minutes=1), cost_usd=float("inf")
        )
        _insert_corrupt_cost_unpriced(conn, raw_id="corrupt-u-local", when=now - timedelta(minutes=12), cost_usd="bad-usd")


def _compare_old_and_new(settings: Settings, pricing: PricingEngine, *, now: datetime, machine: str) -> None:
    aggregate.reset_memo()
    aggregate._enrich_one.cache_clear()
    old_payload = _old_recorded_usage(settings, pricing, now=now, machine=machine)

    aggregate.reset_memo()
    aggregate._enrich_one.cache_clear()
    new_payload = hud_data.recorded_usage(settings, pricing, now=now, machine=machine)

    _assert_exact_equal(old_payload, new_payload)


@pytest.mark.parametrize(
    ("timezone", "now"),
    [
        ("America/New_York", datetime(2026, 10, 20, 18, 0, 0, tzinfo=UTC)),
        # 2026-03-08: spring-forward 23h local day in America/New_York (23:30 EDT; today_start > now - 24h)
        ("America/New_York", datetime(2026, 3, 9, 3, 30, 0, tzinfo=UTC)),
        # 2026-11-01: fall-back 25h local day in America/New_York (23:30 EST; today_start < now - 24h)
        ("America/New_York", datetime(2026, 11, 2, 4, 30, 0, tzinfo=UTC)),
        # Exact UTC midnight: now == today_start
        ("UTC", datetime(2026, 6, 15, 0, 0, 0, tzinfo=UTC)),
        # Next local calendar day in Asia/Tokyo (00:30 JST)
        ("Asia/Tokyo", datetime(2026, 7, 10, 15, 30, 0, tzinfo=UTC)),
        # 2026-10-25: UK fall-back 25h local day in Europe/London (23:30 GMT)
        ("Europe/London", datetime(2026, 10, 25, 23, 30, 0, tzinfo=UTC)),
    ],
)
@pytest.mark.parametrize("machine", ["all", "local", "workstation-a", "missing-machine"])
def test_recorded_usage_equivalence_across_timezones_dst_and_machines(
    tmp_path: Path,
    pricing_engine: PricingEngine,
    timezone: str,
    now: datetime,
    machine: str,
) -> None:
    db_path = tmp_path / "hud.db"
    _seed_standard_db(db_path, timezone=timezone, now=now)
    settings = _make_settings(db_path, timezone)
    _compare_old_and_new(settings, pricing_engine, now=now, machine=machine)


@pytest.mark.parametrize("machine", ["all", "local", "workstation-a"])
def test_recorded_usage_equivalence_organization_scope_fallback(
    tmp_path: Path,
    pricing_engine: PricingEngine,
    machine: str,
) -> None:
    timezone = "America/New_York"
    # 25h DST fall-back day so today_start != recent_start even in fallback mode
    now = datetime(2026, 11, 2, 4, 30, 0, tzinfo=UTC)
    db_path = tmp_path / "hud-org.db"
    _seed_standard_db(db_path, timezone=timezone, now=now)

    scope = organization_scope("openai_admin", "org-EquivTest123")
    assert scope is not None
    bucket_digest = hashlib.sha256(b"org-bucket-1").hexdigest()
    bucket_raw = scoped_raw_id(f"openai-usage:{bucket_digest}", scope)
    bucket_digest_2 = hashlib.sha256(b"org-bucket-2").hexdigest()
    bucket_raw_2 = scoped_raw_id(f"openai-usage:{bucket_digest_2}", scope)

    with connect(db_path) as conn:
        # Twin organization copies across local and paired machine in today's window.
        for rid, ingested in (
            (bucket_raw, now - timedelta(minutes=30)),
            (f"m:workstation-a:{bucket_raw}", now - timedelta(minutes=10)),
        ):
            upsert_usage_event(
                conn,
                UsageEvent(
                    source="openai_admin",
                    tool_key="codex",
                    model_key="gpt-5.6-sol",
                    occurred_at=iso_utc(now - timedelta(hours=1)),
                    session_id="org-sess-1",
                    project="org-proj",
                    input_tokens=2000,
                    cached_input_tokens=500,
                    cache_write_tokens=0,
                    cache_write_1h_tokens=0,
                    output_tokens=250,
                    reasoning_tokens=None,
                    cost_usd=0.42,
                    computed_cost_usd=0.42,
                    raw_id=rid,
                    ingested_at=iso_utc(ingested),
                    is_exact=True,
                    admin_request_count=2,
                    organization_scope=scope,
                ),
            )
        # An unpriced organization copy in unpriced_usage_events inside [window_start, today_start).
        upsert_unpriced_event(
            conn,
            UnpricedUsageEvent(
                source="openai_admin",
                tool_key="codex",
                model_key="gpt-5.6-sol",
                occurred_at=iso_utc(now - timedelta(hours=24, minutes=10)),
                session_id="org-sess-2",
                project="org-proj-2",
                input_tokens=1000,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=100,
                reasoning_tokens=None,
                unclassified_tokens=0,
                telemetry_complete=True,
                cost_usd=None,
                raw_id=bucket_raw_2,
                ingested_at=iso_utc(now - timedelta(minutes=5)),
                admin_request_count=1,
                organization_scope=scope,
            ),
        )

    settings = _make_settings(db_path, timezone)
    _compare_old_and_new(settings, pricing_engine, now=now, machine=machine)


@pytest.mark.parametrize("machine", ["all", "local", "workstation-a"])
def test_recorded_usage_equivalence_cursor_source_fallback(
    tmp_path: Path,
    pricing_engine: PricingEngine,
    machine: str,
) -> None:
    timezone = "America/New_York"
    now = datetime(2026, 10, 20, 18, 0, 0, tzinfo=UTC)
    db_path = tmp_path / "hud-cursor.db"
    _seed_standard_db(db_path, timezone=timezone, now=now)

    with connect(db_path) as conn:
        # Dual-feed Cursor event reconciled across cursor_admin and cursor_csv.
        upsert_usage_event(
            conn,
            UsageEvent(
                source="cursor_admin",
                tool_key="cursor",
                model_key="cursor:grok-4.6",
                occurred_at=iso_utc(now - timedelta(hours=2)),
                session_id="cursor-sess-1",
                project="cursor-proj",
                input_tokens=1500,
                cached_input_tokens=300,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=200,
                reasoning_tokens=None,
                cost_usd=0.18,
                computed_cost_usd=0.18,
                raw_id="cursor-admin:evt-shared-1",
                ingested_at=iso_utc(now - timedelta(minutes=3)),
                is_exact=False,
            ),
        )
        upsert_usage_event(
            conn,
            UsageEvent(
                source="cursor_csv",
                tool_key="cursor",
                model_key="cursor:grok-4.6",
                occurred_at=iso_utc(now - timedelta(hours=2)),
                session_id="cursor-sess-1",
                project="cursor-proj",
                input_tokens=1500,
                cached_input_tokens=300,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=200,
                reasoning_tokens=None,
                cost_usd=None,
                computed_cost_usd=0.0,
                raw_id="cursor-csv:evt-shared-1",
                ingested_at=iso_utc(now - timedelta(minutes=2)),
                is_exact=False,
            ),
        )
        # Paired-machine Cursor row in unpriced_usage_events.
        upsert_unpriced_event(
            conn,
            UnpricedUsageEvent(
                source="cursor_csv",
                tool_key="cursor",
                model_key="cursor:unpriced-model",
                occurred_at=iso_utc(now - timedelta(minutes=40)),
                session_id="cursor-sess-2",
                project="cursor-proj",
                input_tokens=900,
                cached_input_tokens=100,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=90,
                reasoning_tokens=None,
                unclassified_tokens=0,
                telemetry_complete=True,
                cost_usd=0.09,
                raw_id="m:workstation-a:cursor-csv:evt-ws-2",
                ingested_at=iso_utc(now - timedelta(minutes=1)),
            ),
        )

    settings = _make_settings(db_path, timezone)
    _compare_old_and_new(settings, pricing_engine, now=now, machine=machine)


def test_recorded_usage_equivalence_empty_database(
    tmp_path: Path,
    pricing_engine: PricingEngine,
) -> None:
    db_path = tmp_path / "hud-empty.db"
    initialize(db_path)
    settings = _make_settings(db_path, "America/New_York")
    _compare_old_and_new(
        settings,
        pricing_engine,
        now=datetime(2026, 10, 20, 18, 0, 0, tzinfo=UTC),
        machine="all",
    )
