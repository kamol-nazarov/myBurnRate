"""Regression tests for collector file-I/O, SQLite index, and HUD memory optimizations."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from spend_app import aggregate, hud_data
from spend_app.adapters import traycer_local
from spend_app.connection_paths import source_file_entries, source_files
from spend_app.db import (
    UsageEvent,
    connect,
    has_usage_cache_revisions,
    initialize,
    schema_is_current,
    upsert_usage_event,
)


def test_initialize_creates_traycer_and_quota_performance_indexes(tmp_path: Path) -> None:
    db = tmp_path / "spend.db"
    initialize(db)
    with connect(db) as conn:
        assert schema_is_current(conn) is True
        assert has_usage_cache_revisions(conn) is True
        indexes = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert "idx_usage_events_traycer_session" in indexes
        assert "idx_unpriced_usage_traycer_session" in indexes
        assert "idx_quotas_polled_at" in indexes
        assert "idx_quotas_lane_polled" in indexes
        assert "idx_ingest_runs_source_status_finished" in indexes

        # Verify SQLite uses the partial covering index for Traycer overlap checks.
        plan = [
            row[3]
            for row in conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT DISTINCT session_id, tool_key
                FROM usage_events
                WHERE source = 'traycer_local'
                  AND session_id IS NOT NULL
                  AND tool_key != 'opencode'
                """
            )
        ]
        assert any("idx_usage_events_traycer_session" in step for step in plan), plan


def test_traycer_overlap_token_cache_invalidates_on_native_insert(tmp_path: Path) -> None:
    traycer_local.reset_projection_cache()
    db = tmp_path / "spend.db"
    initialize(db)
    with connect(db) as conn:
        upsert_usage_event(
            conn,
            UsageEvent(
                source="traycer_local",
                tool_key="claude-code",
                model_key="claude-opus-5-5",
                occurred_at="2026-12-06T10:00:00Z",
                session_id="sess-overlap-1",
                project="proj",
                input_tokens=100,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=20,
                reasoning_tokens=None,
                cost_usd=None,
                computed_cost_usd=0.01,
                raw_id="traycer:overlap-1",
                ingested_at="2026-12-06T10:00:05Z",
            ),
        )
    first = traycer_local._traycer_native_overlap_token(db)
    assert first is not None and first[0] is False
    # Warm hit returns identical value.
    assert traycer_local._traycer_native_overlap_token(db) == first

    # Inserting a matching native row triggers usage_cache_revisions and invalidates cache.
    with connect(db) as conn:
        upsert_usage_event(
            conn,
            UsageEvent(
                source="claude_local",
                tool_key="claude-code",
                model_key="claude-opus-5-5",
                occurred_at="2026-12-06T10:00:00Z",
                session_id="sess-overlap-1",
                project="proj",
                input_tokens=100,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=20,
                reasoning_tokens=None,
                cost_usd=None,
                computed_cost_usd=0.01,
                raw_id="claude:overlap-1",
                ingested_at="2026-12-06T10:00:10Z",
            ),
        )
    second = traycer_local._traycer_native_overlap_token(db)
    assert second is not None and second[0] is True
    traycer_local.reset_projection_cache()


def test_compact_burn_rows_matches_uncompacted_window_burn(tmp_path: Path) -> None:
    aggregate.reset_memo()
    db = tmp_path / "spend.db"
    initialize(db)
    now = datetime(2026, 12, 6, 18, 30, tzinfo=UTC)
    today_start = datetime(2026, 12, 6, 5, 0, tzinfo=UTC)
    with connect(db) as conn:
        events = [
            # Inside weekly window, before today_start
            ("e1", "2026-12-05T12:00:00Z", "claude-opus-5-5", 1000, 400, 100, 200),
            # Inside weekly + today, before 5h start (15:00)
            ("e2", "2026-12-06T08:00:00Z", "claude-opus-5-5", 2000, 500, 150, 300),
            ("e3", "2026-12-06T09:00:00Z", "claude-fable-5-5", 500, 100, 50, 80),
            # Inside weekly + today + 5h settled (15:00..17:00)
            ("e4", "2026-12-06T15:30:00Z", "claude-opus-5-5", 3000, 1000, 200, 400),
            # Inside recent rolling window (>= 17:00)
            ("e5", "2026-12-06T18:10:00Z", "claude-opus-5-5", 600, 200, 50, 100),
        ]
        for raw_id, ts, model, inp, cached, write, out in events:
            upsert_usage_event(
                conn,
                UsageEvent(
                    source="claude_local",
                    tool_key="claude-code",
                    model_key=model,
                    occurred_at=ts,
                    session_id="s1",
                    project="p1",
                    input_tokens=inp,
                    cached_input_tokens=cached,
                    cache_write_tokens=write,
                    cache_write_1h_tokens=0,
                    output_tokens=out,
                    reasoning_tokens=None,
                    cost_usd=None,
                    computed_cost_usd=0.01,
                    raw_id=raw_id,
                    ingested_at=ts,
                ),
            )
        capacity = [
            {
                "providerKey": "claude-code",
                "isPayg": False,
                "rows": [
                    {"limitKey": "5h", "resetsAt": "2026-12-06T20:00:00Z"},
                    {"limitKey": "weekly", "resetsAt": "2026-12-10T00:00:00Z"},
                    {"limitKey": "weekly-fable", "resetsAt": "2026-12-10T00:00:00Z"},
                ],
            }
        ]
        burn = hud_data.window_burn(conn, capacity, now=now, today_start=today_start)
        pace = hud_data.lane_usage_pace(conn, capacity, now=now)

    # Verify exact totals across every cutpoint (weekly, today, 5h, fable, last-hour pace).
    c5h = burn["claude-code"]["5h"]
    # e4 (3000+200+400=3600) + e5 (600+50+100=750) = 4350
    assert c5h["tokens"] == 4350
    cwk = burn["claude-code"]["weekly"]
    # All 5 events: (1000+100+200)+(2000+150+300)+(500+50+80)+(3000+200+400)+(600+50+100) = 1300+2450+630+3600+750 = 8730
    assert cwk["tokens"] == 8730
    # Today (e2+e3+e4+e5): 2450+630+3600+750 = 7430
    assert cwk["today"]["tokens"] == 7430
    # Fable weekly (e3 only): 630
    assert burn["claude-code"]["weekly-fable"]["tokens"] == 630
    # Pace last-hour velocity (e5 only): 750 tokens/hour
    assert pace[("claude-code", "5h")]["tokens"] == 4350
    assert pace[("claude-code", "5h")]["tokensPerHour"] == 750.0


def test_source_file_entries_skips_configured_dirs_and_matches_source_files(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    (root / "proj-a").mkdir(parents=True)
    (root / "proj-a" / "session.jsonl").write_text("{}\n", encoding="utf-8")
    (root / "proj-a" / "tool-results").mkdir()
    (root / "proj-a" / "tool-results" / "ignored.jsonl").write_text("{}\n", encoding="utf-8")

    all_paths = sorted(p.name for p in source_files(root, "**/*.jsonl"))
    assert all_paths == ["ignored.jsonl", "session.jsonl"]

    filtered = [
        (p.name, st)
        for p, st in source_file_entries(root, "**/*.jsonl", skip_dirs=frozenset({"tool-results"}))
    ]
    assert [name for name, _st in filtered] == ["session.jsonl"]
    assert filtered[0][1] is not None and filtered[0][1].st_size > 0


def test_opencode_hmac_key_avoids_repeated_tree_rehardening(tmp_path: Path, monkeypatch) -> None:
    from spend_app import local_access, profile_detect

    db = tmp_path / "spend.db"
    expected = local_access.ensure_local_key(db).encode("ascii")
    monkeypatch.delenv("BURNRATE_OPENCODE_HMAC_KEY", raising=False)
    monkeypatch.setenv("SPEND_DATABASE_PATH", str(db))
    monkeypatch.setattr("spend_app.config.default_database_path", lambda: db)

    calls = 0

    def fail_if_called(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("protect_data_tree should not run when access.key already exists")

    monkeypatch.setattr(local_access, "protect_data_tree", fail_if_called)
    assert profile_detect._opencode_hmac_key() == expected
    assert calls == 0


def test_load_source_health_indexed_path_preserves_latest_and_last_success(tmp_path: Path) -> None:
    from spend_app.plans_value_store import load_source_health

    db = tmp_path / "spend.db"
    initialize(db)
    with connect(db) as conn:
        conn.executemany(
            "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written, error) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            [
                ("claude_local", "2026-12-06T10:00:00Z", "2026-12-06T10:00:02Z", "success", 5, None),
                ("claude_local", "2026-12-06T10:05:00Z", "2026-12-06T10:05:01Z", "partial", 1, None),
                ("claude_local", "2026-12-06T10:10:00Z", "2026-12-06T10:10:01Z", "failed", 0, "boom"),
            ],
        )
        rows = {
            row["source"]: row
            for row in load_source_health(conn, as_of=datetime(2026, 12, 6, 10, 11, tzinfo=UTC))
        }
    claude = rows["claude_local"]
    assert claude["status"] == "failed"
    assert claude["lastAttemptAt"] == "2026-12-06T10:10:01Z"
    assert claude["lastSuccessAt"] == "2026-12-06T10:05:01Z"


def test_native_usage_settled_cache_matches_uncached_across_periods(tmp_path: Path) -> None:
    from dataclasses import replace
    from datetime import timedelta
    from spend_app import native_usage
    from spend_app.config import load_settings
    from spend_app.pricing import PricingEngine

    db = tmp_path / "spend.db"
    initialize(db)
    settings = replace(
        load_settings(),
        database_path=db,
        pricing_path=Path("pricing"),
        timezone="America/New_York",
    )
    pricing = PricingEngine.load(settings.pricing_path)
    with connect(db) as conn:
        for raw_id, ts, inp, cached, out in [
            ("u1", "2026-12-01T14:15:00Z", 2000, 500, 400),
            ("u2", "2026-12-05T18:20:00Z", 3000, 1000, 600),
            ("u3", "2026-12-06T15:10:00Z", 4000, 1500, 800),
            ("u4", "2026-12-06T18:25:00Z", 1000, 200, 300),
        ]:
            upsert_usage_event(
                conn,
                UsageEvent(
                    source="claude_local",
                    tool_key="claude-code",
                    model_key="claude-sonnet-4-5",
                    occurred_at=ts,
                    session_id="sess-nu-1",
                    project="proj",
                    input_tokens=inp,
                    cached_input_tokens=cached,
                    cache_write_tokens=0,
                    cache_write_1h_tokens=0,
                    output_tokens=out,
                    reasoning_tokens=None,
                    cost_usd=None,
                    computed_cost_usd=0.05,
                    raw_id=raw_id,
                    ingested_at=ts,
                ),
            )
    now1 = datetime(2026, 12, 6, 18, 30, tzinfo=UTC)
    now2 = now1 + timedelta(seconds=15)
    for period in ("today", "week", "month", "all"):
        aggregate.reset_memo()
        warm1 = native_usage.usage_report(settings, pricing, period=period, now=now1)
        warm2 = native_usage.usage_report(settings, pricing, period=period, now=now2)
        aggregate.reset_memo()
        cold2 = native_usage.usage_report(settings, pricing, period=period, now=now2)
        assert warm2["total"] == cold2["total"]
        assert warm2["tools"] == cold2["tools"]
        assert len(warm2["series"]) == len(cold2["series"])
        assert warm1["total"]["tokens"] == warm2["total"]["tokens"]
