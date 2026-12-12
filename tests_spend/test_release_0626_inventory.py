"""Coverage inventory must follow exact price and event boundaries without rescanning history."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from spend_app import aggregate, db, diagnostics, pricing_audit, usage_inventory
from spend_app.pricing import PricingEngine
from spend_app.timeutil import epoch_micros, iso_utc
from tests_spend.test_enriched_usage_equivalence import (
    _insert_priced_row,
    _insert_unpriced_row,
)

CLOCK = datetime(2026, 12, 11, 18, 21, 55, 100, UTC)


def _seed(path):
    db.initialize(path)
    with db.connect(path) as conn:
        for i, when in enumerate(
            (
                CLOCK - timedelta(days=11),
                CLOCK - timedelta(days=1, microseconds=1),
                CLOCK - timedelta(days=1),
                CLOCK - timedelta(microseconds=1),
                CLOCK,
                CLOCK + timedelta(seconds=10),
            )
        ):
            (_insert_priced_row if i % 2 else _insert_unpriced_row)(
                conn,
                raw_id=f"inventory-{i}",
                tool_key="codex",
                model_key="gpt-6.3-astra",
                occurred_at=iso_utc(when),
                occurred_epoch_us=epoch_micros(when),
            )
        conn.execute(
            "INSERT INTO ingest_runs(source,started_at,finished_at,status,events_written) VALUES(?,?,?,'success',6)",
            ("codex_local", iso_utc(CLOCK), iso_utc(CLOCK)),
        )


def test_inventory_cuts_at_subsecond_rate_and_clock_boundaries(
    tmp_path, pricing_engine, monkeypatch
):
    path = tmp_path / "inventory.db"
    _seed(path)
    template = pricing_engine.resolve("gpt-6.3-astra", CLOCK)
    pricing = PricingEngine(
        [
            replace(
                template,
                effective_from=CLOCK,
                effective_to=CLOCK + timedelta(seconds=1),
            )
        ]
    )
    with db.connect_readonly(path) as c:
        first = pricing_audit.coverage_by_source(c, pricing, now=CLOCK)
        assert first["codex_local"]["pricedRecords"] == 1
        assert first["codex_local"]["models"][0]["currentRate"] is True
        after = pricing_audit.coverage_by_source(
            c, pricing, now=CLOCK + timedelta(seconds=1)
        )
        assert after["codex_local"]["models"][0]["currentRate"] is False
        assert after["codex_local"]["pricedRecords"] == 1
        with monkeypatch.context() as m:
            m.setattr(usage_inventory, "observations", lambda *a, **k: None)
            assert first == pricing_audit.coverage_by_source(c, pricing, now=CLOCK)
        assert c.total_changes == 0
    first = aggregate.aggregate_health_cached(
        database_path=path, pricing=pricing, now=CLOCK
    )
    assert first["ingest"][0]["eventsLast24h"] == 2
    with db.connect(path) as c:
        c.execute(
            "UPDATE usage_events SET model_key='uncatalogued' WHERE raw_id='inventory-3'"
        )
        c.execute("DELETE FROM unpriced_usage_events WHERE raw_id='inventory-2'")
    with db.connect_readonly(path) as c:
        updated = pricing_audit.coverage_by_source(c, pricing, now=CLOCK)["codex_local"]
        assert updated["records"] == 5
        assert {r["model"] for r in updated["models"]} == {
            "gpt-6.3-astra",
            "uncatalogued",
        }
    second = aggregate.aggregate_health_cached(
        database_path=path, pricing=pricing, now=CLOCK
    )
    assert second["ingest"][0]["eventsLast24h"] == 1


def test_quiet_sources_do_not_trigger_history_scans_but_local_changes_do(
    tmp_path, pricing_engine, monkeypatch
):
    path = tmp_path / "inventory.db"
    _seed(path)
    reads = []
    read = usage_inventory._read

    def counted(conn, lo, hi):
        reads.append((lo, hi))
        return read(conn, lo, hi)

    monkeypatch.setattr(usage_inventory, "_read", counted)
    with db.connect_readonly(path) as c:

        def report():
            rows = diagnostics.source_reports(c, CLOCK, pricing=pricing_engine)
            return next(row for row in rows if row["source"] == "codex_local")

        first = report()
        assert reads
        reads.clear()
        assert first == report()
        assert not reads
        with db.connect(path) as writer:
            writer.execute(
                "UPDATE unpriced_usage_events SET input_tokens=input_tokens+1 WHERE raw_id='inventory-0'"
            )
        after = report()
        assert len(reads) == 1
        assert (
            after["pricingCoverage"]["missingRateTokens"]
            == first["pricingCoverage"]["missingRateTokens"] + 1
        )


@pytest.mark.parametrize("pending", [True, False])
def test_snapshot_falls_back_for_pending_writes_and_legacy_timestamps(
    tmp_path, pricing_engine, pending
):
    path = tmp_path / "direct.db"
    _seed(path)
    with db.connect(path) as c:
        c.execute(
            "UPDATE usage_events SET occurred_epoch_us=NULL WHERE raw_id='inventory-1'"
        )
        if not pending:
            c.commit()
        assert usage_inventory.observations(c) is None
        result = pricing_audit.coverage_by_source(c, pricing_engine, now=CLOCK)
        assert result["codex_local"]["invalidTimestampRecords"] == 0
        assert result["codex_local"]["records"] == 6


def test_two_different_summary_ranges_do_not_wait_for_one_another(
    tmp_path, pricing_engine, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    path = tmp_path / "ranges.db"
    _seed(path)
    started = Event()
    release = Event()

    def fake(**kwargs):
        if kwargs["window_key"] == "all":
            started.set()
            assert release.wait(10)
        return {"window": kwargs["window_key"]}

    monkeypatch.setattr(aggregate, "aggregate_summary", fake)

    def call(window):
        return aggregate.aggregate_summary_cached(
            database_path=path,
            pricing=pricing_engine,
            window_key=window,
            tool="all",
            timezone="UTC",
            cache_threshold=0.75,
            now=CLOCK,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(call, "all")
        try:
            assert started.wait(5)
            assert pool.submit(call, "1d").result(3)["window"] == "1d"
        finally:
            release.set()
        assert old.result(5)["window"] == "all"


def test_local_coverage_excludes_legacy_twins_and_incomplete_pricing(
    tmp_path, pricing_engine
):
    from spend_app.usage_coverage import local_coverage, pricing_preview

    path = tmp_path / "twins.db"
    db.initialize(path)
    when = CLOCK - timedelta(minutes=1)
    common = {
        "tool_key": "codex",
        "model_key": "gpt-6.3-astra",
        "occurred_at": iso_utc(when),
        "occurred_epoch_us": epoch_micros(when),
    }
    with db.connect(path) as c:
        _insert_priced_row(c, raw_id="same", **common)
        _insert_unpriced_row(c, raw_id="same", **common)
        _insert_unpriced_row(
            c, raw_id="unknown", telemetry_complete=1, unclassified_tokens=5, **common
        )
    with db.connect_readonly(path) as c:
        coverage = local_coverage(c, now=CLOCK)
        preview = pricing_preview(c, pricing_engine, start=when, end=CLOCK)
        audit = pricing_audit.coverage_by_source(c, pricing_engine, now=CLOCK)
        assert audit["codex_local"]["records"] == 2
        assert audit["codex_local"]["incompleteRecords"] == 1
        c.execute("BEGIN")
        assert pricing_audit.coverage_by_source(c, pricing_engine, now=CLOCK) == audit
        assert c.total_changes == 0
    assert coverage["total"]["events"] == 2
    assert coverage["total"]["incompleteEvents"] == 1
    assert coverage["total"]["pendingRateEvents"] == 0
    assert preview["events"] == 0 and preview["apiEquivalentUsd"] is None


def test_cross_hour_twins_invalidate_warm_reports_on_insert_rename_delete(
    tmp_path, pricing_engine
):
    from spend_app import native_usage
    from tests_spend.test_harness_coverage_0623 import _settings

    path = tmp_path / "old.db"
    db.initialize(path)
    args = {
        "database_path": path,
        "pricing": pricing_engine,
        "now": CLOCK,
        "timezone": "UTC",
        "tool": "all",
        "window_key": "1w",
        "cache_threshold": 0.75,
    }

    def add(c, raw_id, *, hours, count, priced):
        when = CLOCK - timedelta(hours=hours)
        (_insert_priced_row if priced else _insert_unpriced_row)(
            c,
            raw_id=raw_id,
            tool_key="codex",
            model_key="gpt-6.3-astra",
            occurred_at=iso_utc(when),
            occurred_epoch_us=epoch_micros(when),
            input_tokens=count,
            output_tokens=100,
        )

    def check(count, tokens):
        assert aggregate.aggregate_summary_cached(**args)["totals"]["tokens"] == tokens
        native = native_usage.usage_report(
            _settings(path), pricing_engine, period="all", now=CLOCK
        )
        assert (native["total"]["events"], native["total"]["tokens"]) == (count, tokens)
        with db.connect_readonly(path) as c:
            audit = pricing_audit.coverage_by_source(c, pricing_engine, now=CLOCK)
            assert audit["codex_local"]["records"] == count
            assert (
                c.execute("SELECT COUNT(*) FROM unpriced_usage_events").fetchone()[0]
                == 2
            )
            assert c.total_changes == 0

    aggregate.reset_memo()
    with db.connect(path) as c:
        add(c, "first", hours=3, count=800, priced=False)
        add(c, "second", hours=27, count=1700, priced=False)
    check(2, 2700)
    with db.connect(path) as c:
        add(c, "first", hours=1, count=2150, priced=True)
    check(2, 4050)
    with db.connect(path) as c:
        c.execute("UPDATE usage_events SET raw_id='second' WHERE raw_id='first'")
    check(2, 3150)
    with db.connect(path) as c:
        c.execute("DELETE FROM usage_events WHERE raw_id='second'")
    check(2, 2700)
    aggregate.reset_memo()


@pytest.mark.parametrize("budget", [9, 75000])
def test_sequential_inventory_matches_indexed_counts_and_reuses_warm_slices(
    tmp_path, monkeypatch, budget
):
    path = tmp_path / "scattered.db"
    _seed(path)
    cuts = [CLOCK - timedelta(days=4, microseconds=7), CLOCK]
    with db.connect(path) as c:
        for i in range(240):
            when = CLOCK - timedelta(hours=(i * 73) % 1090, microseconds=i % 7)
            add = _insert_priced_row if i % 3 else _insert_unpriced_row
            add(
                c,
                raw_id=f"tx-{i}",
                tool_key="codex",
                model_key=f"model-{i % 4}",
                occurred_at=iso_utc(when),
                occurred_epoch_us=epoch_micros(when),
                input_tokens=1000 + i,
                cached_input_tokens=300,
                cost_usd=0.01 if i % 2 else None,
            )
        # The stale copy belongs to a different day and has a different count.
        _insert_unpriced_row(
            c,
            raw_id="tx-1",
            tool_key="codex",
            model_key="staged",
            occurred_at=iso_utc(CLOCK),
            occurred_epoch_us=epoch_micros(CLOCK),
            input_tokens=1000000,
        )
        c.execute(
            "UPDATE unpriced_usage_events SET unclassified_tokens=17, "
            "telemetry_complete=0 WHERE raw_id='tx-0'"
        )
    aggregate.reset_memo()
    with db.connect_readonly(path) as c:
        with monkeypatch.context() as m:
            m.setattr(usage_inventory, "_read_history", lambda *args: None)
            expected = usage_inventory.observations(c, cuts=cuts)
        assert sum(r.events for r in expected) == 246
        assert not any(r.model == "staged" for r in expected)
        aggregate.reset_memo()
        monkeypatch.setitem(aggregate._MEMO_BUDGETS, "inventory_slice", budget)
        trace = []
        c.set_trace_callback(trace.append)
        actual = usage_inventory.observations(c, cuts=cuts)
        assert actual == expected and c.total_changes == 0
        assert aggregate._MEMO_TOTAL.get("inventory_slice", 0) <= budget
        assert any("NOT INDEXED" in sql for sql in trace)
        if budget == 9:
            assert any("GROUP BY 1,2,3,4" in sql for sql in trace)
            return
        assert sum("NOT INDEXED" in sql for sql in trace) == 2
        assert not any("GROUP BY 1,2,3,4" in sql for sql in trace)
        trace.clear()
        assert usage_inventory.observations(c, cuts=cuts) == expected
        assert not any(
            "NOT INDEXED" in sql or "GROUP BY 1,2,3,4" in sql for sql in trace
        )
        with db.connect(path) as writer:
            writer.execute(
                "UPDATE usage_events SET output_tokens=output_tokens+11 WHERE raw_id='tx-1'"
            )
        changed = usage_inventory.observations(c, cuts=cuts)
        assert sum(r.tokens for r in changed) == sum(r.tokens for r in actual) + 11
        assert not any("NOT INDEXED" in sql for sql in trace)
        assert sum("GROUP BY 1,2,3,4" in sql for sql in trace) == 2
