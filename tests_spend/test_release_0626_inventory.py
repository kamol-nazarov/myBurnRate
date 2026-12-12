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


def test_pricing_never_replaces_a_priced_row_with_its_stale_twin_or_drops_tokens(
    tmp_path, pricing_engine
):
    from spend_app.adapters.common import promote_priced_unpriced_events

    path = tmp_path / "old-copies.db"
    db.initialize(path)
    when = CLOCK - timedelta(hours=2)
    common = {
        "tool_key": "codex",
        "model_key": "gpt-6.3-astra",
        "occurred_at": iso_utc(when),
        "occurred_epoch_us": epoch_micros(when),
    }
    with db.connect(path) as c:
        _insert_priced_row(c, raw_id="priced", output_tokens=9000, **common)
        _insert_unpriced_row(c, raw_id="priced", output_tokens=1, **common)
        _insert_unpriced_row(
            c, raw_id="unknown", telemetry_complete=1, unclassified_tokens=340, **common
        )
        _insert_unpriced_row(c, raw_id="new-rate", **common)
        assert promote_priced_unpriced_events(c, pricing_engine, only_pending=True) == 1
        assert promote_priced_unpriced_events(c, pricing_engine, only_pending=True) == 0
        assert dict(c.execute("SELECT raw_id,output_tokens FROM usage_events")) == {
            "priced": 9000,
            "new-rate": 90,
        }
        assert dict(
            c.execute("SELECT raw_id,unclassified_tokens FROM unpriced_usage_events")
        ) == {"priced": 0, "unknown": 340}
        # The older staged evidence becomes eligible again if the priced
        # copy is withdrawn. Only the newly exposed row may change tables.
        c.execute("DELETE FROM usage_events WHERE raw_id='priced'")
        assert promote_priced_unpriced_events(c, pricing_engine, only_pending=True) == 1
        assert (
            dict(c.execute("SELECT raw_id,output_tokens FROM usage_events"))["priced"]
            == 1
        )
        c.execute(
            "UPDATE unpriced_usage_events SET unclassified_tokens=0, "
            "output_tokens=output_tokens+340 WHERE raw_id='unknown'"
        )
        assert promote_priced_unpriced_events(c, pricing_engine, only_pending=True) == 1
        assert (
            dict(c.execute("SELECT raw_id,output_tokens FROM usage_events"))["unknown"]
            == 430
        )


@pytest.mark.parametrize("route", ["local", "usageEvents", "unpricedEvents"])
def test_unclassified_input_survives_ingest_sync_and_repricing_until_corrected(
    tmp_path, pricing_engine, route
):
    from spend_app.adapters.common import (
        UsageRow,
        persist_rows,
        promote_priced_unpriced_events,
    )
    from spend_app.native_usage import usage_report
    from spend_app.sync import apply_sync_push
    from tests_spend.test_harness_coverage_0623 import _settings

    path = tmp_path / "old-flags.db"
    db.initialize(path)
    when = CLOCK - timedelta(hours=1)

    def write(extra, output):
        item = {
            "raw_id": "trial",
            "tool_key": "codex",
            "source": "codex_local",
            "model_key": "gpt-6.3-astra",
            "occurred_at": when,
            "input_tokens": 200,
            "cached_input_tokens": 90,
            "cache_write_tokens": 12,
            "cache_write_1h_tokens": 0,
            "output_tokens": output,
            "reasoning_tokens": 5,
            "unclassified_tokens": extra,
            "cost_usd": None,
            "project": None,
            "session_id": None,
        }
        if route == "local":
            persist_rows(
                database_path=path,
                pricing=pricing_engine,
                source="codex_local",
                usage_rows=[UsageRow(**item)],
            )
        else:
            item["occurred_at"] = iso_utc(when)
            if route == "usageEvents":
                item["computed_cost_usd"] = 0.0001
            apply_sync_push(
                path,
                pricing_engine,
                machine_id="desktop",
                body={route: [item]},
                now=CLOCK,
            )
        with db.connect(path) as c:
            promote_priced_unpriced_events(c, pricing_engine)
        return usage_report(_settings(path), pricing_engine, now=CLOCK, period="all")[
            "total"
        ]

    for _ in range(2):
        partial = write(50, 20)
        assert partial["events"] == 1 and partial["tokens"] == 282
        assert partial["unclassified"] == 50 and partial["unpricedEvents"] == 1
        assert partial["valueUsd"] is None
    fixed = write(0, 70)
    assert fixed["tokens"] == 282 and fixed["events"] == 1
    assert fixed["unclassified"] == 0 and fixed["pricedEvents"] == 1


def test_cached_tokens_alone_are_still_measured_once_across_reports(
    tmp_path, pricing_engine
):
    from spend_app.native_usage import usage_report
    from spend_app.usage_coverage import local_coverage
    from tests_spend.test_harness_coverage_0623 import _settings

    path = tmp_path / "partial-input.db"
    db.initialize(path)
    when = CLOCK - timedelta(hours=3)
    with db.connect(path) as c:
        _insert_unpriced_row(
            c,
            raw_id="cached-only",
            tool_key="codex",
            model_key="gpt-6.3-astra",
            occurred_at=iso_utc(when),
            occurred_epoch_us=epoch_micros(when),
            input_tokens=0,
            cached_input_tokens=500,
            cache_write_tokens=6,
            output_tokens=30,
            unclassified_tokens=14,
            telemetry_complete=0,
        )
    with db.connect_readonly(path) as c:
        result = local_coverage(c, now=CLOCK)
    native = usage_report(_settings(path), pricing_engine, now=CLOCK, period="all")
    summary = aggregate.aggregate_summary(
        database_path=path,
        pricing=pricing_engine,
        window_key="1w",
        timezone="UTC",
        now=CLOCK,
        cache_threshold=0.75,
        tool="all",
    )
    assert (
        native["total"]["tokens"]
        == summary["totals"]["tokens"]
        == result["total"]["tokens"]
        == 550
    )
    assert native["total"]["input"] == 0 and native["total"]["cached"] == 500
    assert native["total"]["valueUsd"] is None
    assert sum(row["tokens"] for row in native["series"]) == 550


@pytest.mark.parametrize("machine", ["all", "local", "ws-a"])
def test_quota_windows_include_unknowns_without_inventing_a_token_class(
    tmp_path, pricing_engine, machine
):
    from spend_app import hud_data
    from tests_spend.test_harness_coverage_0623 import _settings

    path = tmp_path / "meters.db"
    db.initialize(path)
    settings = _settings(path)
    weekly_end = CLOCK + timedelta(days=4)
    today_start = CLOCK.replace(hour=0, minute=0, second=0, microsecond=0)
    capacity = [
        {
            "providerKey": "codex",
            "rows": [{"limitKey": "weekly", "resetsAt": iso_utc(weekly_end)}],
        }
    ]

    with db.connect(path) as c:
        for prefix, extra in (("", 10), ("m:ws-a:", 40)):
            for index, mins in enumerate((7, 180, 2100)):
                when = CLOCK - timedelta(minutes=mins)
                _insert_unpriced_row(
                    c,
                    raw_id=f"{prefix}pending-{index}",
                    tool_key="codex",
                    model_key="gpt-6.3-astra",
                    occurred_at=iso_utc(when),
                    occurred_epoch_us=epoch_micros(when),
                    input_tokens=300,
                    cached_input_tokens=100,
                    cache_write_tokens=4,
                    output_tokens=20,
                    unclassified_tokens=extra,
                    telemetry_complete=0,
                    project=f"project-{index}",
                )
        db.upsert_quota(
            c,
            provider_key="codex",
            limit_key="weekly",
            label="Codex weekly",
            unit="pct",
            pct=12,
            resets_at=iso_utc(weekly_end),
            source="sync:fixture",
            polled_at=iso_utc(CLOCK),
        )
    copies = 2 if machine == "all" else 1
    extra = {"all": 50, "local": 10, "ws-a": 40}[machine]
    sample = 324 * copies + extra
    for _ in range(2):
        with db.connect_readonly(path) as c:
            usage = hud_data.window_burn(
                c, capacity, now=CLOCK, today_start=today_start, machine=machine
            )["codex"]["weekly"]
            pace = hud_data.lane_usage_pace(c, capacity, now=CLOCK, machine=machine)[
                ("codex", "weekly")
            ]
            assert usage["tokens"] == pace["tokens"] == 3 * sample
            assert (
                usage["input"] == 3 * 204 * copies
                and usage["output"] == 3 * 20 * copies
            )
            assert (
                usage["cached"] == 3 * 100 * copies
                and usage["unclassified"] == 3 * extra
            )
            assert usage["today"]["tokens"] == 2 * sample
            assert pace["tokensPerHour"] == sample
        hud = hud_data.recorded_usage(
            settings, pricing_engine, now=CLOCK, machine=machine
        )
        assert hud["navigation"]["todayTokens"] == 2 * sample
        assert sum(x["tokens"] for x in hud["repos"]["rows"]) == 2 * sample
        assert hud["windowTokens"]["codex"]["weekly"]["tokens"] == 3 * sample
        assert (
            hud_data.week_card(settings, pricing_engine, now=CLOCK, machine=machine)[
                "tokens"
            ]
            == 3 * sample
        )
    with db.connect(path) as c:
        c.execute(
            "UPDATE unpriced_usage_events SET unclassified_tokens=unclassified_tokens+19 "
            "WHERE raw_id='pending-1'"
        )
        rolled = hud_data.window_burn(
            c, capacity, now=CLOCK, today_start=today_start, machine=machine
        )["codex"]["weekly"]
        assert rolled["tokens"] == 3 * sample + (19 if machine != "ws-a" else 0)
        c.rollback()
        # A subsequent commit can have the same revision as the rolled-back write.
        c.execute(
            "UPDATE unpriced_usage_events SET unclassified_tokens=unclassified_tokens+3 "
            "WHERE raw_id='pending-1'"
        )
    with db.connect_readonly(path) as c:
        corrected = hud_data.window_burn(
            c, capacity, now=CLOCK, today_start=today_start, machine=machine
        )["codex"]["weekly"]
    assert corrected["tokens"] == 3 * sample + (3 if machine != "ws-a" else 0)


@pytest.mark.parametrize(
    "hour",
    [datetime(2026, 11, 2, 4, 30, tzinfo=UTC), datetime(2026, 3, 9, 3, 30, tzinfo=UTC)],
)
def test_hud_daylight_transition_maintains_independent_calendar_and_rolling_reads(
    tmp_path, pricing_engine, monkeypatch, hour
):
    from spend_app import hud_data
    from tests_spend.test_harness_coverage_0623 import _settings

    path = tmp_path / "daylight.db"
    db.initialize(path)
    settings = replace(_settings(path), timezone="America/New_York")
    with db.connect(path) as c:
        for i in range(108):
            at = hour - timedelta(minutes=15 * i, microseconds=1)
            add = _insert_unpriced_row if i % 7 == 0 else _insert_priced_row
            add(
                c,
                raw_id=f"dst-{i}",
                tool_key="codex",
                model_key="gpt-5.6-sol",
                occurred_at=iso_utc(at),
                occurred_epoch_us=epoch_micros(at),
                input_tokens=400 + i,
                cached_input_tokens=i,
                output_tokens=10,
                session_id=f"session-{i % 3}",
                project=f"project-{i % 8}" if i % 4 else None,
            )

    def reports():
        return (
            hud_data.recorded_usage(settings, pricing_engine, now=hour),
            hud_data.week_card(settings, pricing_engine, now=hour),
        )

    aggregate.reset_memo()
    first = reports()
    assert reports() == first
    aggregate.reset_memo()
    monkeypatch.setattr(aggregate, "_cached_slices", lambda *a, **kw: None)
    assert first == reports()
