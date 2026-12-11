"""Synthetic regressions for OpenCode provider attribution and replay."""
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from spend_app.adapters import opencode_schema as schema, unchanged
from spend_app.adapters.common import stable_id
from spend_app.adapters.opencode_local import ingest, plan_rows, read_session_snapshots
from spend_app.db import connect, initialize
from spend_app.native_usage import usage_report
from spend_app.pricing import PricingEngine
from spend_app.wealthfront_window import merge_provider_entries

ROOT = Path(__file__).resolve().parents[1]


def message(provider, *, v2=False, message_id="same", model="unlisted-synthetic"):
    data = {"id": message_id, "sessionID": "session", "role": "assistant",
            "providerID": provider, "modelID": model,
            "tokens": {"input": 10, "output": 5, "reasoning": 2,
                       "cache": {"read": 3, "write": 1}},
            "time": {"created": 1760000000000, "completed": 1760000001000}}
    if v2:
        data["model"] = {"id": data.pop("modelID"), "providerID": data.pop("providerID")}
        data.pop("role")
    return data


@pytest.mark.parametrize("format", ["v1", "v2", "json"])
@pytest.mark.parametrize("provider,key", [
    ("isoquant", "opencode-provider:isoquant"),
    ("other/vendor name", "opencode-provider:other%2Fvendor%20name"),
    ("zai-coding-plan", "opencode"), ("opencode-go", "opencode-go"),
    (None, "opencode-provider:unknown"),
])
def test_message_provider_classification_and_pricing_namespace(format, provider, key):
    data = message(provider, v2=format == "v2")
    parsed = schema.parse_message(data, format=format, role="assistant")
    assert parsed.row.tool_key == key
    assert parsed.row.model_key == ("opencode-go:" if provider == "opencode-go" else "opencode:") + "unlisted-synthetic"
    assert parsed.row.raw_id == stable_id("opencode-message", provider or "unknown", "same")
    assert parsed.row.reasoning_tokens == 2
    assert parsed.row.output_tokens == (7 if provider == "opencode-go" else 5)


def test_equal_message_ids_from_different_providers_remain_distinct():
    a = schema.parse_message(message("isoquant"))
    b = schema.parse_message(message("another"))
    rows, conflicts = schema.merge_messages([a, b])
    assert conflicts == 0
    assert len(rows) == 2
    assert len({r.row.raw_id for r in rows}) == 2
    assert sum(r.row.input_tokens for r in rows) == 26


def write_messages(path):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE message(id TEXT, session_id TEXT, data TEXT)")
        for provider in ("isoquant", "another", "zai-coding-plan", "opencode-go", "traycer-openrouter"):
            db.execute("INSERT INTO message VALUES(?,?,?)", ("same", "session", json.dumps(message(provider))))


def test_ingest_report_merge_and_repeat(tmp_path):
    source, dest = tmp_path / "source.db", tmp_path / "usage.db"
    write_messages(source)
    initialize(dest)
    pricing = PricingEngine.load(ROOT / "pricing")
    first = ingest(database_path=dest, pricing=pricing, source_database=source)
    second = ingest(database_path=dest, pricing=pricing, source_database=source)
    assert first["status"] in {"success", "partial"}
    assert second.get("eventsWritten", 0) == 0
    assert second.get("unpricedEventsWritten", 0) == 0
    with connect(dest) as db:
        rows = [dict(r) for table in ("usage_events", "unpriced_usage_events")
                for r in db.execute(f"SELECT * FROM {table}")]
    assert len(rows) == 4
    assert {r["tool_key"] for r in rows} == {"opencode", "opencode-go", "opencode-provider:isoquant", "opencode-provider:another"}
    assert sum(r["input_tokens"] for r in rows) == 52
    assert all(r["model_key"].endswith(":unlisted-synthetic") for r in rows)
    settings = SimpleNamespace(database_path=dest, timezone="UTC")
    report = usage_report(settings, pricing, now=datetime(2026, 11, 1, tzinfo=UTC), period="all")
    tools = {r["key"]: r for r in report["tools"]}
    assert set(tools) == {r["tool_key"] for r in rows}
    assert tools["opencode-provider:isoquant"]["name"] == "OpenCode · Isoquant"
    assert all(r["tokens"] > 0 and r["valueUsd"] is None for r in tools.values())
    assert report["total"]["tokens"] == sum(r["tokens"] for r in tools.values())
    hud = {"capacity": [{"providerKey": "opencode", "title": "Z.AI", "rows": []},
                        {"providerKey": "opencode-go", "title": "OpenCode Go", "rows": []}]}
    merged = merge_provider_entries(report, hud, {}, report, report)
    by_key = {r["key"]: r for r in merged}
    assert set(tools) <= set(by_key)
    assert by_key["opencode"]["burn"]["dayTokens"] == tools["opencode"]["tokens"]
    assert by_key["opencode-provider:isoquant"]["burn"]["dayTokens"] == tools["opencode-provider:isoquant"]["tokens"]


def test_old_message_fingerprint_replays_existing_event_without_duplicate(tmp_path):
    source, dest = tmp_path / "source.db", tmp_path / "usage.db"
    write_messages(source)
    initialize(dest)
    pricing = PricingEngine.load(ROOT / "pricing")
    ingest(database_path=dest, pricing=pricing, source_database=source)
    event_id = stable_id("opencode-message", "isoquant", "same")
    with connect(dest) as db:
        db.execute("UPDATE unpriced_usage_events SET tool_key='opencode' WHERE raw_id=?", (event_id,))
        # Simulate a cache signature produced by the previous parser version.
        db.execute("UPDATE ingest_file_cache SET signature=? WHERE source LIKE 'opencode_local:sessions:%'", (json.dumps(["old-parser-fingerprint", []]),))
        db.execute("DELETE FROM ingest_file_cache WHERE source NOT LIKE 'opencode_local:sessions:%'")
    unchanged.reset_state()
    ingest(database_path=dest, pricing=pricing, source_database=source)
    with connect(dest) as db:
        rows = list(db.execute("SELECT raw_id,tool_key FROM unpriced_usage_events WHERE raw_id=?", (event_id,)))
    assert len(rows) == 1
    assert rows[0][1] == "opencode-provider:isoquant"


@pytest.mark.parametrize("ambiguous,expected", [(False, "opencode-provider:isoquant"), (True, "opencode-provider:unknown")])
def test_cumulative_provider_and_unchanged_progress_reassignment(tmp_path, ambiguous, expected):
    source, dest = tmp_path / "source.db", tmp_path / "usage.db"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE session(id TEXT,project_id TEXT,directory TEXT,path TEXT,model TEXT,cost REAL,tokens_input INTEGER,tokens_output INTEGER,tokens_reasoning INTEGER,tokens_cache_read INTEGER,tokens_cache_write INTEGER,time_updated INTEGER)")
        db.execute("INSERT INTO session VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", ("s", None, None, None, json.dumps({"id":"unlisted-synthetic", "providerID":"isoquant"}), None, 10, 5, 2, 3, 1, 1760000001000))
    assert plan_rows(read_session_snapshots(source), {})[0][0].tool_key == "opencode-provider:isoquant"
    initialize(dest)
    pricing = PricingEngine.load(ROOT / "pricing")
    ingest(database_path=dest, pricing=pricing, source_database=source)
    with connect(dest) as db:
        db.execute("UPDATE unpriced_usage_events SET tool_key='opencode'")
        db.execute("DELETE FROM app_meta WHERE key=?", ("opencode.providers.retag:v1",))
        if ambiguous:
            db.execute("INSERT INTO opencode_session_progress SELECT session_id, ?, input_tokens, cached_input_tokens, cache_write_tokens, output_tokens, reasoning_tokens, cost_usd, model_id, observed_at FROM opencode_session_progress WHERE session_id=?", ("other", "s"))
        old_event = dict(db.execute("SELECT * FROM unpriced_usage_events").fetchone())
        old_gap = dict(db.execute("SELECT * FROM coverage_gap_events").fetchone())
        unchanged.reset_state()
        before = [tuple(row) for row in db.execute("SELECT * FROM opencode_session_progress ORDER BY session_id,provider_id")]
    ingest(database_path=dest, pricing=pricing, source_database=source)
    with connect(dest) as db:
        rows = list(db.execute("SELECT tool_key,input_tokens,output_tokens FROM unpriced_usage_events"))
        after = [tuple(row) for row in db.execute("SELECT * FROM opencode_session_progress ORDER BY session_id,provider_id")]
        new_event = dict(db.execute("SELECT * FROM unpriced_usage_events").fetchone())
        new_gap = dict(db.execute("SELECT * FROM coverage_gap_events").fetchone())
    assert [tuple(row) for row in rows] == [(expected, 13, 5)]
    assert before == after
    assert old_event.pop("tool_key") == "opencode"
    assert new_event.pop("tool_key") == expected
    assert old_event == new_event
    assert old_gap.pop("tool_key") == "opencode-provider:isoquant"
    assert new_gap.pop("tool_key") == expected
    assert old_gap == new_gap





def test_merge_names_legacy_hub_provider_and_does_not_infer_billing():
    key = "opencode-provider:isoquant"
    report = {"tools": [{"key": key, "name": key, "tokens": 42, "models": []}]}
    row = next(r for r in merge_provider_entries(report) if r["key"] == key)
    assert row["name"] == "OpenCode · Isoquant"
    assert row["windows"] == []
    assert row["isPayg"] is False
    assert row["plan"] == "Recorded usage"


def test_known_model_reference_value_survives_separate_provider_rows(tmp_path):
    source, dest = tmp_path / "source.db", tmp_path / "usage.db"
    occurred = datetime(2026, 10, 10, tzinfo=UTC)
    timestamp = int(occurred.timestamp() * 1000)
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE message(id TEXT, session_id TEXT, data TEXT)")
        for provider in ("isoquant", "another"):
            data = message(provider, model="gpt-6-sol")
            data["time"] = {"created": timestamp, "completed": timestamp}
            db.execute("INSERT INTO message VALUES(?,?,?)", ("same", "session", json.dumps(data)))
    initialize(dest)
    pricing = PricingEngine.load(ROOT / "pricing")
    result = ingest(database_path=dest, pricing=pricing, source_database=source)
    assert result["eventsWritten"] == 2
    with connect(dest) as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM usage_events")]
    assert {r["tool_key"] for r in rows} == {"opencode-provider:isoquant", "opencode-provider:another"}
    assert {r["model_key"] for r in rows} == {"opencode:gpt-6-sol"}
    expected = float(pricing.compute(model_key="opencode:gpt-6-sol", occurred_at=occurred,
                                     input_tokens=13, cached_input_tokens=3,
                                     cache_write_tokens=1, cache_write_1h_tokens=0, output_tokens=5))
    assert expected > 0
    assert all(r["computed_cost_usd"] == pytest.approx(expected) for r in rows)
    report = usage_report(SimpleNamespace(database_path=dest, timezone="UTC"), pricing,
                          now=datetime(2026, 11, 1, tzinfo=UTC), period="all")
    tools = {r["key"]: r for r in report["tools"]}
    assert set(tools) == {"opencode-provider:isoquant", "opencode-provider:another"}
    assert all(r["valueUsd"] == pytest.approx(expected) for r in tools.values())
    assert report["total"]["valueUsd"] == pytest.approx(2 * expected)


def test_later_message_reattributes_coarse_delta_without_rewriting_it(tmp_path):
    from spend_app.adapters.opencode_granular import reconcile_messages
    from spend_app.adapters.opencode_local import DELTA_ISSUE
    from spend_app.db import UsageEvent, record_coverage_gap, upsert_usage_event, write_opencode_progress

    dest = tmp_path / "usage.db"
    initialize(dest)
    timestamp = "2025-10-01T00:00:00Z"
    event = UsageEvent(
        source="opencode_local", tool_key="opencode", model_key="opencode:gpt-6-sol",
        occurred_at=timestamp, session_id="session", project="synthetic",
        input_tokens=120, cached_input_tokens=20, cache_write_tokens=4,
        cache_write_1h_tokens=0, output_tokens=30, reasoning_tokens=3,
        cost_usd=0.123, computed_cost_usd=0.456, raw_id="historical-delta",
        ingested_at=timestamp, is_exact=False,
    )
    fine = schema.parse_message(message("isoquant"))
    assert fine.started_at > datetime(2025, 10, 1, tzinfo=UTC)
    with connect(dest) as db:
        upsert_usage_event(db, event)
        record_coverage_gap(db, raw_id=event.raw_id, source=event.source,
                            tool_key=event.tool_key, model_key=event.model_key,
                            occurred_at=timestamp, issue=DELTA_ISSUE)
        write_opencode_progress(db, session_id="session", provider_id="isoquant",
                                input_tokens=100, cached_input_tokens=20,
                                cache_write_tokens=4, output_tokens=30,
                                reasoning_tokens=3, cost_usd=0.123,
                                model_id="gpt-6-sol", observed_at=timestamp)
        before = dict(db.execute("SELECT * FROM usage_events WHERE raw_id=?", (event.raw_id,)).fetchone())
        before_gap = dict(db.execute("SELECT * FROM coverage_gap_events WHERE raw_id=?", (event.raw_id,)).fetchone())
        issues = []
        outputs = reconcile_messages(db, [fine], issues)
        after = dict(db.execute("SELECT * FROM usage_events WHERE raw_id=?", (event.raw_id,)).fetchone())
        after_gap = dict(db.execute("SELECT * FROM coverage_gap_events WHERE raw_id=?", (event.raw_id,)).fetchone())
        assert db.execute("SELECT COUNT(*) FROM usage_events WHERE raw_id=?", (event.raw_id,)).fetchone()[0] == 1
    assert not issues
    assert [row.raw_id for row in outputs] == [fine.row.raw_id]
    assert after.pop("tool_key") == "opencode-provider:isoquant"
    assert before.pop("tool_key") == "opencode"
    assert after == before
    assert after_gap.pop("tool_key") == "opencode-provider:isoquant"
    assert before_gap.pop("tool_key") == "opencode"
    assert after_gap == before_gap
    assert after_gap["issue"] == DELTA_ISSUE



@pytest.mark.parametrize("priced", [True, False])
@pytest.mark.parametrize("tool", ["opencode-provider:isoquant", "opencode-provider:xai", "opencode-go"])
def test_grok_route_for_provider_usage_including_unpriced(tmp_path, priced, tool):
    from spend_app.aggregate import aggregate_summary
    from spend_app.db import UsageEvent, UnpricedUsageEvent, upsert_usage_event, upsert_unpriced_event

    dest = tmp_path / "usage.db"
    initialize(dest)
    now = datetime(2026, 10, 10, 18, tzinfo=UTC)
    stamp = "2026-10-10T18:00:00Z"
    common = dict(source="opencode_local", tool_key=tool, model_key=("opencode-go:grok-4.6" if tool == "opencode-go" else "opencode:grok-4.6"),
                  occurred_at=stamp, session_id="s", project=None, input_tokens=10,
                  cached_input_tokens=0, cache_write_tokens=0, cache_write_1h_tokens=0,
                  output_tokens=1, reasoning_tokens=0, cost_usd=None,
                  raw_id="route", ingested_at=stamp)
    with connect(dest) as db:
        if priced:
            upsert_usage_event(db, UsageEvent(**common, computed_cost_usd=0.1, is_exact=False))
        else:
            upsert_unpriced_event(db, UnpricedUsageEvent(**common, unclassified_tokens=0, telemetry_complete=True))
    summary = aggregate_summary(database_path=dest, pricing=PricingEngine.load(ROOT / "pricing"),
                                window_key="1d", tool="all", timezone="UTC", cache_threshold=0.75,
                                now=now, quotas=[], activity=[])
    cards = [row for row in summary["capacity"] if row["providerKey"] == "grok"]
    if tool == "opencode-go":
        assert not cards
    else:
        assert len(cards) == 1
        assert cards[0]["activityObservedAt"] == stamp
        assert "OpenCode Grok activity" in cards[0]["activityNote"]
        assert cards[0]["rows"][0]["pct"] is None


def test_retag_marker_prevents_rescanning_history_on_later_pass(tmp_path):
    from spend_app.adapters.opencode_granular import reattribute_cumulative

    dest = tmp_path / "usage.db"
    initialize(dest)
    with connect(dest) as db:
        snapshot = SimpleNamespace(session_id="new-session", provider_id="isoquant")
        first_trace = []
        db.set_trace_callback(first_trace.append)
        reattribute_cumulative(db, [snapshot])
        db.set_trace_callback(None)
        selects = [sql.lower() for sql in first_trace if sql.lstrip().lower().startswith("select")]
        assert sum("from opencode_session_progress" in sql for sql in selects) == 1
        assert sum("from usage_events" in sql for sql in selects) == 1
        assert sum("from unpriced_usage_events" in sql for sql in selects) == 1
        assert db.execute("SELECT 1 FROM app_meta WHERE key=?", ("opencode.providers.retag:v1",)).fetchone()
    with connect(dest) as db:
        trace = []
        db.set_trace_callback(trace.append)
        reattribute_cumulative(db, [snapshot])
        db.set_trace_callback(None)
    queries = [sql.lower() for sql in trace if sql.lstrip().lower().startswith("select")]
    assert not any("usage_events" in sql or "opencode_session_progress" in sql for sql in queries), queries


def test_cumulative_provider_switch_preserves_prior_specific_history(tmp_path):
    source, dest = tmp_path / "source.db", tmp_path / "usage.db"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE session(id TEXT,project_id TEXT,directory TEXT,path TEXT,model TEXT,cost REAL,tokens_input INTEGER,tokens_output INTEGER,tokens_reasoning INTEGER,tokens_cache_read INTEGER,tokens_cache_write INTEGER,time_updated INTEGER)")
        db.execute("INSERT INTO session VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", ("s", None, None, None, json.dumps({"id":"unlisted-synthetic", "providerID":"isoquant"}), 1.25, 10, 5, 2, 3, 1, 1760000001000))
    initialize(dest)
    pricing = PricingEngine.load(ROOT / "pricing")
    ingest(database_path=dest, pricing=pricing, source_database=source)
    with connect(dest) as db:
        original = dict(db.execute("SELECT * FROM unpriced_usage_events").fetchone())
        assert original["tool_key"] == "opencode-provider:isoquant"
    with sqlite3.connect(source) as db:
        db.execute("UPDATE session SET model=?,time_updated=?,tokens_input=?,cost=? WHERE id='s'", (json.dumps({"id":"unlisted-synthetic", "providerID":"other"}), 1760000002000, 20, 2.5))
        db.execute("INSERT INTO session VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", ("new", None, None, None, json.dumps({"id":"unlisted-synthetic", "providerID":"third"}), 0.5, 5, 2, 1, 0, 0, 1760000003000))
    unchanged.reset_state()
    ingest(database_path=dest, pricing=pricing, source_database=source)
    with connect(dest) as db:
        rows = [dict(row) for row in db.execute("SELECT * FROM unpriced_usage_events")]
        current = next(row for row in rows if row["raw_id"] == original["raw_id"])
    assert current == original
    assert {row["tool_key"] for row in rows} == {"opencode-provider:isoquant", "opencode-provider:other", "opencode-provider:third"}
    assert len(rows) == 3


def test_provider_colors_are_distinct_stable_and_shared_by_surfaces():
    from spend_app.aggregate import tool_color as aggregate_color
    from spend_app.native_theme import tool_color as native_color

    keys = ["opencode-provider:isoquant", "opencode-provider:other", "opencode-provider:openai"]
    first = [aggregate_color(key) for key in keys]
    assert len(set(first)) == len(keys)
    assert first == [aggregate_color(key) for key in keys]
    assert first == [native_color(key) for key in keys]


def test_global_retag_rolls_back_then_retries_across_sources(tmp_path, monkeypatch):
    from spend_app.adapters import opencode_granular as granular
    from spend_app.adapters.opencode_local import DELTA_ISSUE
    from spend_app.db import (UsageEvent, UnpricedUsageEvent, upsert_usage_event,
                              upsert_unpriced_event, record_coverage_gap, write_opencode_progress)

    dest = tmp_path / "usage.db"
    initialize(dest)
    stamp = "2025-10-01T00:00:00Z"
    common = dict(source="opencode_local", tool_key="opencode", model_key="opencode:model",
                  occurred_at=stamp, project=None, input_tokens=100, cached_input_tokens=20,
                  cache_write_tokens=4, cache_write_1h_tokens=0, output_tokens=30,
                  reasoning_tokens=3, cost_usd=0.123, ingested_at=stamp)
    with connect(dest) as db:
        for session, provider in [("source-one", "isoquant"), ("source-two", "other")]:
            write_opencode_progress(db, session_id=session, provider_id=provider,
                                    input_tokens=80, cached_input_tokens=20, cache_write_tokens=4,
                                    output_tokens=30, reasoning_tokens=3, cost_usd=0.123,
                                    model_id="model", observed_at=stamp)
        for session, priced in [("source-one", True), ("source-two", False), ("m:remote:session", False)]:
            raw = "delta:" + session
            fields = dict(common, session_id=session, raw_id=raw)
            if priced:
                upsert_usage_event(db, UsageEvent(**fields, computed_cost_usd=0.456, is_exact=False))
            else:
                upsert_unpriced_event(db, UnpricedUsageEvent(**fields, unclassified_tokens=0, telemetry_complete=True))
            record_coverage_gap(db, raw_id=raw, source="opencode_local", tool_key="opencode",
                                model_key="opencode:model", occurred_at=stamp, issue=DELTA_ISSUE)

    def stored(db):
        return {r["raw_id"]: dict(r) for table in ("usage_events", "unpriced_usage_events")
                for r in db.execute(f"SELECT * FROM {table}")}

    with connect(dest) as db:
        original = stored(db)
        original_gaps = {r["raw_id"]: dict(r) for r in db.execute("SELECT * FROM coverage_gap_events")}
    snapshot = SimpleNamespace(session_id="source-one", provider_id="isoquant")
    real_write = granular.write_meta

    def fail_after_marker(db, key, value):
        real_write(db, key, value)
        if key == granular.CUMULATIVE_PROVIDER_RETAG:
            raise RuntimeError("injected transaction failure")

    with monkeypatch.context() as patch:
        patch.setattr(granular, "write_meta", fail_after_marker)
        with pytest.raises(RuntimeError, match="injected transaction failure"):
            with connect(dest) as db:
                granular.reattribute_cumulative(db, [snapshot])
    with connect(dest) as db:
        assert stored(db) == original
        assert {r["raw_id"]: dict(r) for r in db.execute("SELECT * FROM coverage_gap_events")} == original_gaps
        assert db.execute("SELECT 1 FROM app_meta WHERE key=?", (granular.CUMULATIVE_PROVIDER_RETAG,)).fetchone() is None
        granular.reattribute_cumulative(db, [snapshot])
    with connect(dest) as db:
        after = stored(db)
        gaps = {r["raw_id"]: dict(r) for r in db.execute("SELECT * FROM coverage_gap_events")}
        assert db.execute("SELECT 1 FROM app_meta WHERE key=?", (granular.CUMULATIVE_PROVIDER_RETAG,)).fetchone()
    expected = {"delta:source-one": "opencode-provider:isoquant", "delta:source-two": "opencode-provider:other", "delta:m:remote:session": "opencode"}
    for raw, tool in expected.items():
        assert after[raw].pop("tool_key") == tool
        assert original[raw].pop("tool_key") == "opencode"
        assert after[raw] == original[raw]
        assert gaps[raw].pop("tool_key") == tool
        assert original_gaps[raw].pop("tool_key") == "opencode"
        assert gaps[raw] == original_gaps[raw]


def _seed_coarse(db, raw_id, session, tool="opencode", provider=None):
    from spend_app.adapters.opencode_local import DELTA_ISSUE
    from spend_app.db import UsageEvent, record_coverage_gap, upsert_usage_event, write_opencode_progress
    stamp = "2025-10-01T00:00:00Z"
    event = UsageEvent(source="opencode_local", tool_key=tool, model_key="opencode:model",
                       occurred_at=stamp, session_id=session, project="fixture", input_tokens=120,
                       cached_input_tokens=20, cache_write_tokens=4, cache_write_1h_tokens=0,
                       output_tokens=30, reasoning_tokens=3, cost_usd=0.123,
                       computed_cost_usd=0.456, raw_id=raw_id, ingested_at=stamp, is_exact=False)
    upsert_usage_event(db, event)
    record_coverage_gap(db, raw_id=raw_id, source=event.source, tool_key=tool,
                        model_key=event.model_key, occurred_at=stamp, issue=DELTA_ISSUE)
    if provider is not None:
        write_opencode_progress(db, session_id=session, provider_id=provider,
                                input_tokens=100, cached_input_tokens=20, cache_write_tokens=4,
                                output_tokens=30, reasoning_tokens=3, cost_usd=0.123,
                                model_id="model", observed_at=stamp)


def _coarse_state(db, raw_id):
    return (dict(db.execute("SELECT * FROM usage_events WHERE raw_id=?", (raw_id,)).fetchone()),
            dict(db.execute("SELECT * FROM coverage_gap_events WHERE raw_id=?", (raw_id,)).fetchone()))


def _assert_only_tool_changed(before, after, expected):
    for old, new in zip(before, after):
        old, new = dict(old), dict(new)
        old.pop("tool_key")
        assert new.pop("tool_key") == expected
        assert old == new


@pytest.mark.parametrize("first", ["isoquant", "other"])
@pytest.mark.parametrize("exact_only", [False, True])
def test_legacy_proof_survives_provider_switch_and_snapshot_order(tmp_path, first, exact_only):
    from spend_app.adapters.opencode_granular import reattribute_cumulative
    dest = tmp_path / "usage.db"
    initialize(dest)
    session = "switched"
    raw = stable_id("opencode-local", session, "isoquant") if exact_only else "coarse-delta"
    with connect(dest) as db:
        _seed_coarse(db, raw, session, provider=None if exact_only else "isoquant")
        before = _coarse_state(db, raw)
        order = [first, "other" if first == "isoquant" else "isoquant"]
        snapshots = [SimpleNamespace(session_id=session, provider_id=provider) for provider in order]
        if exact_only:
            reattribute_cumulative(db, snapshots)
        else:
            for snapshot in snapshots:
                reattribute_cumulative(db, [snapshot])
        after = _coarse_state(db, raw)
    _assert_only_tool_changed(before, after, "opencode-provider:isoquant")


@pytest.mark.parametrize("first", ["go-one", "go-two"])
def test_legacy_go_profiles_migrate_to_usage_only_without_quota_inference(tmp_path, first):
    from spend_app.adapters.opencode_granular import reattribute_cumulative
    from spend_app.db import TOOL_KEY_OVERRIDES
    from spend_app.opencode_providers import UNSCOPED_GO_TOOL
    dest = tmp_path / "usage.db"
    initialize(dest)
    with connect(dest) as db:
        _seed_coarse(db, "legacy-one", "go-one", provider="opencode-go")
        _seed_coarse(db, "legacy-two", "go-two", provider="opencode-go")
        _seed_coarse(db, "already-primary", "old-primary", tool="opencode-go")
        _seed_coarse(db, "already-profile", "old-profile", tool="opencode-go-go2")
        before = {raw: _coarse_state(db, raw) for raw in ("legacy-one", "legacy-two", "already-primary", "already-profile")}
        token = TOOL_KEY_OVERRIDES.set({"opencode-go": "opencode-go-go2"})
        try:
            reattribute_cumulative(db, [SimpleNamespace(session_id=first, provider_id="opencode-go")])
        finally:
            TOOL_KEY_OVERRIDES.reset(token)
        after = {raw: _coarse_state(db, raw) for raw in before}
    for raw in ("legacy-one", "legacy-two"):
        _assert_only_tool_changed(before[raw], after[raw], UNSCOPED_GO_TOOL)
    assert after["already-primary"] == before["already-primary"]
    assert after["already-profile"] == before["already-profile"]
    assert UNSCOPED_GO_TOOL == "opencode-provider:opencode-go"
    report = {"tools": [{"key": UNSCOPED_GO_TOOL, "name": UNSCOPED_GO_TOOL, "tokens": 360, "models": []}]}
    hud = {"capacity": [{"providerKey": "opencode-go", "title": "Go primary", "rows": []},
                        {"providerKey": "opencode-go-go2", "title": "Go second", "rows": []}]}
    rows = {row["key"]: row for row in merge_provider_entries(report, hud, {}, report, report)}
    row = rows[UNSCOPED_GO_TOOL]
    assert row["name"] == "OpenCode · Go (profile unknown)"
    assert row["plan"] == "Recorded usage" and row["isPayg"] is False and row["windows"] == []
    assert row["tokens"] == 360
    assert rows["opencode-go"]["tokens"] == rows["opencode-go-go2"]["tokens"] == 0


def test_go_reconciliation_honors_active_profile_override(tmp_path):
    from spend_app.adapters.opencode_granular import reconcile_messages
    from spend_app.db import TOOL_KEY_OVERRIDES
    dest = tmp_path / "usage.db"
    initialize(dest)
    fine = schema.parse_message(message("opencode-go"))
    with connect(dest) as db:
        _seed_coarse(db, "go-delta", "session", provider="opencode-go")
        before = _coarse_state(db, "go-delta")
        token = TOOL_KEY_OVERRIDES.set({"opencode-go": "opencode-go-go2"})
        try:
            issues = []
            output = reconcile_messages(db, [fine], issues)
        finally:
            TOOL_KEY_OVERRIDES.reset(token)
        after = _coarse_state(db, "go-delta")
    assert not issues
    assert [row.raw_id for row in output] == [fine.row.raw_id]
    _assert_only_tool_changed(before, after, "opencode-go-go2")


def test_new_go_message_still_uses_active_profile_override(tmp_path):
    from spend_app.adapters.common import persist_rows
    from spend_app.db import TOOL_KEY_OVERRIDES
    dest = tmp_path / "usage.db"
    initialize(dest)
    fine = schema.parse_message(message("opencode-go"))
    token = TOOL_KEY_OVERRIDES.set({"opencode-go": "opencode-go-go2"})
    try:
        persist_rows(database_path=dest, pricing=PricingEngine.load(ROOT / "pricing"),
                     source="opencode_local", usage_rows=[fine.row])
    finally:
        TOOL_KEY_OVERRIDES.reset(token)
    with connect(dest) as db:
        row = db.execute("SELECT tool_key FROM unpriced_usage_events WHERE raw_id=?", (fine.row.raw_id,)).fetchone()
    assert row[0] == "opencode-go-go2"


@pytest.mark.parametrize("has_message", [False, True])
def test_ingest_refines_unscoped_go_only_with_profile_message(tmp_path, monkeypatch, has_message):
    from spend_app.adapters import opencode_granular as granular
    from spend_app.db import TOOL_KEY_OVERRIDES
    from spend_app.opencode_providers import UNSCOPED_GO_TOOL

    source, dest = tmp_path / "source.db", tmp_path / "usage.db"
    stamp = int(datetime(2025, 10, 1, tzinfo=UTC).timestamp() * 1000)
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE session(id TEXT,project_id TEXT,directory TEXT,path TEXT,model TEXT,cost REAL,tokens_input INTEGER,tokens_output INTEGER,tokens_reasoning INTEGER,tokens_cache_read INTEGER,tokens_cache_write INTEGER,time_updated INTEGER)")
        db.execute("INSERT INTO session VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", ("session", None, None, None, json.dumps({"id": "model", "providerID": "opencode-go"}), 0.123, 100, 30, 3, 20, 4, stamp))
        db.execute("CREATE TABLE message(id TEXT, session_id TEXT, data TEXT)")
        if has_message:
            db.execute("INSERT INTO message VALUES(?,?,?)", ("same", "session", json.dumps(message("opencode-go"))))
    initialize(dest)
    with connect(dest) as db:
        _seed_coarse(db, "legacy-go", "session", provider="opencode-go")
        before = _coarse_state(db, "legacy-go")
    calls = []
    original_reattribute = granular._reattribute_event

    def observe(db, raw_id, tool):
        calls.append((raw_id, tool))
        return original_reattribute(db, raw_id, tool)

    monkeypatch.setattr(granular, "_reattribute_event", observe)
    token = TOOL_KEY_OVERRIDES.set({"opencode-go": "opencode-go-go2"})
    try:
        pricing = PricingEngine.load(ROOT / "pricing")
        first = ingest(database_path=dest, pricing=pricing, source_database=source)
        second = ingest(database_path=dest, pricing=pricing, source_database=source)
    finally:
        TOOL_KEY_OVERRIDES.reset(token)
    assert first["status"] in {"success", "partial"}
    assert second.get("eventsWritten", 0) == second.get("unpricedEventsWritten", 0) == 0
    expected_tool = "opencode-go-go2" if has_message else UNSCOPED_GO_TOOL
    with connect(dest) as db:
        after = _coarse_state(db, "legacy-go")
        events = [dict(row) for table in ("usage_events", "unpriced_usage_events")
                  for row in db.execute(f"SELECT * FROM {table}")]
    _assert_only_tool_changed(before, after, expected_tool)
    assert calls == ([('legacy-go', UNSCOPED_GO_TOOL), ('legacy-go', 'opencode-go-go2')]
                     if has_message else [('legacy-go', UNSCOPED_GO_TOOL)])
    assert len(events) == (2 if has_message else 1)
    assert len({event["raw_id"] for event in events}) == len(events)
    assert sum(event["input_tokens"] + event["cache_write_tokens"] + event["output_tokens"] for event in events) == (175 if has_message else 154)
    if has_message:
        assert {event["tool_key"] for event in events} == {"opencode-go-go2"}
    else:
        report = {"tools": [{"key": UNSCOPED_GO_TOOL, "name": UNSCOPED_GO_TOOL, "tokens": 154, "models": []}]}
        row = next(row for row in merge_provider_entries(report) if row["key"] == UNSCOPED_GO_TOOL)
        assert row["plan"] == "Recorded usage" and row["isPayg"] is False and row["windows"] == []


def _turn(message_id, *, minute):
    data = message("isoquant", message_id=message_id, model="glm-5")
    stamp = int(datetime(2026, 12, 5, tzinfo=UTC).timestamp() * 1000) + minute * 60_000
    data["time"] = {"created": stamp, "completed": stamp + 1000}
    return data


def test_coarse_scope_ambiguity_is_reported_once_then_success(tmp_path):
    from spend_app import ingest_standing

    source, dest = tmp_path / "source.db", tmp_path / "usage.db"
    first_seen = int(datetime(2026, 12, 5, tzinfo=UTC).timestamp() * 1000) - 60_000
    with sqlite3.connect(source) as db:
        # Both halves of the real store: cumulative session totals (which the
        # coarse history comes from) and per-message records.
        db.execute(
            "CREATE TABLE session(id TEXT,project_id TEXT,directory TEXT,path TEXT,model TEXT,"
            "cost REAL,tokens_input INTEGER,tokens_output INTEGER,tokens_reasoning INTEGER,"
            "tokens_cache_read INTEGER,tokens_cache_write INTEGER,time_updated INTEGER)"
        )
        db.execute(
            "INSERT INTO session VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "session", None, None, None,
                json.dumps({"id": "glm-5", "providerID": "isoquant"}),
                None, 10, 5, 2, 3, 1, first_seen,
            ),
        )
        db.execute("CREATE TABLE message(id TEXT, session_id TEXT, data TEXT)")

    def append(*turns):
        with sqlite3.connect(source) as db:
            for data in turns:
                db.execute("INSERT INTO message VALUES(?,?,?)", (data["id"], "session", json.dumps(data)))

    append(_turn("m1", minute=0))
    initialize(dest)
    pricing = PricingEngine.load(ROOT / "pricing")
    first = ingest(database_path=dest, pricing=pricing, source_database=source)
    assert first["status"] == "success", (first["issues"], first["unpricedModels"])

    # The store now has a second provider for the same session (so its saved
    # coarse history cannot be attributed) and has dropped its cumulative
    # table, leaving the granular records alone.
    with connect(dest) as db:
        db.execute(
            "INSERT INTO opencode_session_progress(session_id,provider_id,input_tokens,"
            "cached_input_tokens,cache_write_tokens,output_tokens,reasoning_tokens,cost_usd,"
            "model_id,observed_at) VALUES('session','other',1,0,0,1,NULL,NULL,'glm-5','2026-12-05T00:00:00Z')"
        )
    with sqlite3.connect(source) as db:
        db.execute("DROP TABLE session")
    append(_turn("m2", minute=1))
    unchanged.reset_state()
    second = ingest(database_path=dest, pricing=pricing, source_database=source)
    assert "opencode_coarse_provider_scope_ambiguous" in second["issues"]
    assert second["status"] == "partial"

    append(_turn("m3", minute=2))
    unchanged.reset_state()
    third = ingest(database_path=dest, pricing=pricing, source_database=source)
    assert "opencode_coarse_provider_scope_ambiguous" not in third["issues"]
    assert third["status"] == "success", third["issues"]
    with connect(dest) as db:
        items = ingest_standing.read(db, "opencode_local")
    assert [(item["kind"], item["count"]) for item in items] == [("ambiguous_sessions", 1)]
