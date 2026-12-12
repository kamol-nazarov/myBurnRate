"""Long-range aggregations must agree with whole-range reads, including late changes."""

import itertools
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from spend_app import aggregate as agg
from spend_app import db, native_usage
from spend_app.timeutil import epoch_micros, iso_utc
from spend_app.usage_rollup import CacheReadings
from tests_spend.test_enriched_usage_equivalence import (
    BASE_TIME,
    _insert_priced_row,
    _insert_unpriced_row,
    _seed_three_day_db,
)


@pytest.fixture(autouse=True)
def clean_caches():
    agg.reset_memo()
    yield
    agg.reset_memo()


def _reports(path, pricing, *, now, zone="UTC", machine="all", tool="all", window="1w"):
    args = {
        "database_path": path,
        "pricing": pricing,
        "timezone": zone,
        "cache_threshold": 0.75,
        "machine": machine,
        "window_key": window,
        "now": now,
    }
    return (
        agg.aggregate_summary(tool=tool, **args),
        agg.aggregate_entity(kind="tool", key="codex", **args),
        agg.aggregate_entity(
            kind="model", key="antigravity:gemini-3.8-flash-high", tool=tool, **args
        ),
    )


def _reference(monkeypatch, *args, **kwargs):
    with monkeypatch.context() as m:
        agg.reset_memo()
        m.setattr(agg, "_usage_slices", lambda *a, **kw: None)
        expected = _reports(*args, **kwargs)
    agg.reset_memo()
    return expected


@pytest.mark.parametrize("zone", ["UTC", "America/New_York", "Asia/Kathmandu"])
@pytest.mark.parametrize("window", ["1d", "1w", "30d", "all"])
@pytest.mark.parametrize("tool,machine", [("all", "all"), ("antigravity", "ws-a")])
def test_every_report_field_including_machine_aliases_and_session_counts(
    tmp_path, pricing_engine, monkeypatch, zone, window, tool, machine
):
    path = tmp_path / "scope.db"
    _seed_three_day_db(path)
    kwargs = {
        "now": BASE_TIME + timedelta(days=3, minutes=9),
        "zone": zone,
        "machine": machine,
        "tool": tool,
        "window": window,
    }
    expected = _reference(monkeypatch, path, pricing_engine, **kwargs)
    assert _reports(path, pricing_engine, **kwargs) == expected
    assert _reports(path, pricing_engine, **kwargs) == expected


def test_only_affected_hours_reload_and_rollbacks_never_escape(
    tmp_path, pricing_engine, monkeypatch
):
    path = tmp_path / "hours.db"
    _seed_three_day_db(path)
    reads = []
    original = agg._load_enriched

    def counted(conn, pricing, start, end, tool, machine):
        if end - start == timedelta(hours=1):
            reads.append(start)
        return original(conn, pricing, start, end, tool, machine)

    monkeypatch.setattr(agg, "_load_enriched", counted)
    start = BASE_TIME - timedelta(minutes=7)
    end = start + timedelta(days=1)
    with db.connect(path) as c:

        def load():
            reads.clear()
            return agg._enriched_usage(c, pricing_engine, start, end)

        before = load()
        assert len(reads) == 23
        assert load() == before and not reads
        c.execute(
            "UPDATE usage_events SET output_tokens=output_tokens+7 WHERE raw_id='hb-0-exact'"
        )
        assert load() != before and not reads
        c.rollback()
        assert load() == before and not reads
        moved = BASE_TIME + timedelta(hours=7)
        c.execute(
            "UPDATE usage_events SET occurred_at=?, occurred_epoch_us=? WHERE raw_id='hb-0-exact'",
            (iso_utc(moved), epoch_micros(moved)),
        )
        c.commit()
        assert load() != before and reads == [BASE_TIME, moved]
        c.execute("DELETE FROM unpriced_usage_events WHERE raw_id='uhb-0'")
        c.commit()
        load()
        assert reads == [BASE_TIME]


def test_changes_inside_and_outside_window_with_same_clock(
    tmp_path, pricing_engine, monkeypatch
):
    path = tmp_path / "updates.db"
    _seed_three_day_db(path)
    now = BASE_TIME + timedelta(days=3)

    def payload():
        return agg.aggregate_summary_cached(
            database_path=path,
            pricing=pricing_engine,
            window_key="1d",
            tool="all",
            timezone="UTC",
            cache_threshold=0.75,
            now=now,
        )

    a = payload()
    _reports(path, pricing_engine, now=now)
    with db.connect(path) as c:
        c.execute(
            "UPDATE usage_events SET input_tokens=input_tokens+12345 WHERE raw_id='hb-0-exact'"
        )
        c.execute(
            "UPDATE unpriced_usage_events SET output_tokens=output_tokens+8 WHERE raw_id='uhb-0'"
        )
    b = payload()
    assert a["totals"] == b["totals"]
    assert a["heatmap"] != b["heatmap"]
    actual = _reports(path, pricing_engine, now=now)
    assert actual == _reference(monkeypatch, path, pricing_engine, now=now)


def test_long_detail_is_one_scope_pass_and_keeps_account_denominator(
    tmp_path, pricing_engine, monkeypatch
):
    path = tmp_path / "one.db"
    _seed_three_day_db(path)
    now = BASE_TIME + timedelta(days=3)
    events = []
    original = agg._iter_usage_table
    with db.connect_readonly(path) as c:
        expected = sorted(
            (
                int(staged),
                event["occurred_epoch_us"],
                event["session_id"],
                event["model_key"],
            )
            for staged in (False, True)
            for event in original(
                c, now - timedelta(days=30), now, "all", "all", staged=staged
            )
        )

    def counted(*args, **kwargs):
        for row in original(*args, **kwargs):
            events.append(
                (
                    int(kwargs.get("staged", False)),
                    row["occurred_epoch_us"],
                    row["session_id"],
                    row["model_key"],
                )
            )
            yield row

    monkeypatch.setattr(agg, "_iter_usage_table", counted)
    args = {
        "database_path": path,
        "pricing": pricing_engine,
        "kind": "model",
        "key": "gpt-5.6-sol",
        "window_key": "30d",
        "timezone": "UTC",
        "cache_threshold": 0.75,
        "now": now,
    }
    value = agg.aggregate_entity(**args)
    assert events and sorted(events) == expected
    assert 0 < value["shareOfTokens"] < 100
    events.clear()
    assert agg.aggregate_entity(**args) == value
    assert not events
    assert (
        agg.aggregate_entity(**args, tool="codex")["shareOfTokens"]
        == value["shareOfTokens"]
    )


def test_ordered_cache_target_keeps_integer_allocation_across_rate_changes(
    pricing_engine,
):
    prices = pricing_engine
    now = datetime(2026, 12, 11, 14, tzinfo=UTC)
    rows = []
    for i, n in enumerate((550000, 77011, 13, 191234, 497203, 233)):
        rows.append(
            {
                "occurred_at": iso_utc(now),
                "model_key": "gpt-6.3-astra",
                "input_tokens": n,
                "cached_input_tokens": i,
                "cache_write_tokens": 32,
                "cache_write_1h_tokens": 0,
                "output_tokens": 10,
                "cost_usd": None,
                "computed_cost_usd": None,
            }
        )
    events = agg._enrich(rows, prices)
    math = CacheReadings()
    for event in events:
        math.add(event, agg._fresh(event))
    assert math.saved == Decimal(str(agg._cache_savings(events=events, pricing=prices)))
    for threshold in (0.01, 0.5, 0.72, 0.99):
        assert math.target(threshold) == agg._cache_target_savings(
            events, prices, threshold
        )


def test_cross_source_reconciliation_still_sees_copies_in_different_slices(
    tmp_path, pricing_engine, monkeypatch
):
    path = tmp_path / "cross.db"
    db.initialize(path)
    with db.connect(path) as c:
        for k, dt in zip(("admin", "csv"), (BASE_TIME, BASE_TIME + timedelta(days=3))):
            _insert_priced_row(
                c,
                raw_id=f"cursor-{k}:provider-id",
                tool_key="cursor",
                model_key="cursor:gemini-3.8-flash",
                source=f"cursor_{k}",
                occurred_at=iso_utc(dt),
                occurred_epoch_us=epoch_micros(dt),
                cost_usd=2 if k == "admin" else None,
            )
    now = BASE_TIME + timedelta(days=4)
    actual = _reports(path, pricing_engine, now=now)
    assert actual[0]["totals"]["records"] == 1
    assert actual == _reference(monkeypatch, path, pricing_engine, now=now)


def test_memory_budget_evicts_dense_slices_without_retaining_rows(monkeypatch):
    monkeypatch.setitem(agg._MEMO_BUDGETS, "usage_slice", 7)
    for n in range(5):
        assert agg._memo("usage_slice", ("db", n), lambda: "data", weight=len) == "data"
    assert list(agg._MEMO["usage_slice"]) == [("db", 4)]
    assert agg.evict_database_memo("db") == 1
    assert not agg._MEMO_TOTAL["usage_slice"]
    assert not agg._MEMO_WEIGHTS["usage_slice"]
    assert (
        agg._memo("usage_slice", ("db", 9), lambda: "oversized", weight=len)
        == "oversized"
    )
    assert not agg._MEMO["usage_slice"]


@pytest.mark.parametrize("selection", ["all", "antigravity"])
def test_model_after_summary_loads_only_its_rows_and_invalidates_moved_data(
    tmp_path, pricing_engine, monkeypatch, selection
):
    path = tmp_path / "detail.db"
    _seed_three_day_db(path)
    now = BASE_TIME + timedelta(days=3, minutes=1)
    args = {
        "database_path": path,
        "pricing": pricing_engine,
        "window_key": "30d",
        "timezone": "UTC",
        "cache_threshold": 0.75,
        "now": now,
    }
    key = "antigravity:gemini-3.8-flash"

    def detail():
        return agg.aggregate_entity(kind="model", key=key, tool=selection, **args)

    expected = detail()
    agg.reset_memo()
    agg.aggregate_summary(tool="all", **args)
    seen = []
    original = agg._iter_usage_table

    def counted(*args, **kwargs):
        for row in original(*args, **kwargs):
            seen.append(row["model_key"])
            yield row

    monkeypatch.setattr(agg, "_iter_usage_table", counted)
    assert detail() == expected
    assert seen and set(seen) <= agg.reporting_model_keys(key)
    seen.clear()
    with db.connect(path) as c:
        c.execute(
            "UPDATE usage_events SET input_tokens=input_tokens+8000 WHERE tool_key='antigravity'"
        )
    actual = detail()
    assert actual["tokens"] > expected["tokens"]
    agg.reset_memo()
    assert detail() == actual


@pytest.mark.parametrize("count", [1, 3, 256, 257, 513])
def test_sparse_detail_and_dense_fallback_keep_time_ties_and_table_scope(
    tmp_path, pricing_engine, monkeypatch, count
):
    path = tmp_path / "seek.db"
    db.initialize(path)
    when = BASE_TIME + timedelta(minutes=17)
    model = "antigravity:gemini-3.8-flash"
    with db.connect(path) as c:
        for n in range(count):
            # Equal times and crossed tool groups make the first project and
            # stable session ordering observable in the final payload.
            _insert_priced_row(
                c,
                raw_id=f"p{n}",
                tool_key="antigravity" if n % 3 else "work",
                model_key=model + ("-high" if n % 2 else ""),
                occurred_at=iso_utc(when),
                occurred_epoch_us=epoch_micros(when),
                session_id=f"session-{n % 11}",
                project=f"project-{n}",
                cost_usd=0.031,
            )
        _insert_unpriced_row(
            c,
            raw_id="u1",
            tool_key="antigravity",
            model_key=model,
            occurred_at=iso_utc(when),
            occurred_epoch_us=epoch_micros(when),
            session_id="staged",
        )
        for raw_id, key in (("m:remote:1", model), ("irrelevant", "other-model")):
            _insert_priced_row(
                c,
                raw_id=raw_id,
                tool_key="antigravity",
                model_key=key,
                occurred_at=iso_utc(when),
                occurred_epoch_us=epoch_micros(when),
                cost_usd=2,
            )

    args = {
        "database_path": path,
        "pricing": pricing_engine,
        "window_key": "1w",
        "timezone": "UTC",
        "cache_threshold": 0.75,
        "machine": "local",
        "now": BASE_TIME + timedelta(days=3, minutes=1),
    }

    def report():
        return agg.aggregate_entity(kind="model", key=model, **args)

    with monkeypatch.context() as m:
        m.setattr(agg, "_usage_slices", lambda *args, **kwargs: None)
        reference = report()
    agg.reset_memo()
    agg.aggregate_summary(tool="all", **args)
    captured = []
    original = agg._iter_usage_table

    def traced(*args, **kwargs):
        if kwargs.get("projection") == "detail":
            captured.append((kwargs["staged"], kwargs.get("row_ids")))
        return original(*args, **kwargs)

    monkeypatch.setattr(agg, "_iter_usage_table", traced)
    assert report() == reference
    assert (True, [1]) in captured
    if count > 256:
        assert (False, None) in captured
    else:
        assert any(
            not staged and ids and sorted(ids) == list(range(1, count + 1))
            for staged, ids in captured
        )

    # A cached row id cannot select a replacement outside the requested range.
    with db.connect(path) as c:
        moved = BASE_TIME - timedelta(days=30)
        c.execute(
            "UPDATE usage_events SET occurred_at=?, occurred_epoch_us=? WHERE raw_id='p0'",
            (iso_utc(moved), epoch_micros(moved)),
        )
    after = report()
    assert after["tokens"] < reference["tokens"]
    agg.reset_memo()
    assert report() == after


def test_rolling_cutoffs_advance_even_without_any_writes(tmp_path, pricing_engine):
    from zoneinfo import ZoneInfo

    path = tmp_path / "cutoffs.db"
    db.initialize(path)
    at = BASE_TIME + timedelta(minutes=30)
    zone = ZoneInfo("UTC")
    with db.connect(path) as c:
        _insert_priced_row(
            c,
            raw_id="edge",
            tool_key="codex",
            model_key="gpt-5.6-sol",
            occurred_at=iso_utc(at),
            occurred_epoch_us=epoch_micros(at),
            cost_usd=3.0,
        )
    with db.connect_readonly(path) as c:
        for stop, count in ((at, 0), (at + timedelta(microseconds=1), 1)):
            parts, _, _ = agg._month_usage(c, pricing_engine, BASE_TIME, stop, "all")
            heat = agg._heatmap_cells(c, pricing_engine, BASE_TIME, stop, "all", zone)
            assert parts.records == count
            assert sum(heat.values()) == count * 3


@pytest.mark.parametrize("staged", [True, False])
def test_shared_identity_at_live_edge_not_valued_twice(
    tmp_path, pricing_engine, staged
):
    from zoneinfo import ZoneInfo

    from tests_spend.test_harness_coverage_0623 import _settings

    path = tmp_path / "overlap.db"
    db.initialize(path)
    now = BASE_TIME + timedelta(days=3, minutes=7)
    with db.connect(path) as c:
        for k, dt in (("admin", BASE_TIME), ("csv", now - timedelta(seconds=1))):
            put = _insert_unpriced_row if staged and k == "csv" else _insert_priced_row
            put(
                c,
                raw_id=f"cursor-{k}:verified",
                tool_key="cursor",
                model_key="cursor:gemini-3.8-flash",
                source=f"cursor_{k}",
                occurred_at=iso_utc(dt),
                occurred_epoch_us=epoch_micros(dt),
                cost_usd=2.0 if k == "admin" else None,
            )
    with db.connect_readonly(path) as c:
        parts, _, _ = agg._month_usage(c, pricing_engine, BASE_TIME, now, "all")
        heat = agg._heatmap_cells(
            c, pricing_engine, BASE_TIME, now, "all", ZoneInfo("UTC")
        )
        assert parts.records == 1 and parts.usage_value == 2
        assert sum(heat.values()) == 2
    result = native_usage.usage_report(
        _settings(path), pricing_engine, now=now, period="week"
    )
    assert result["total"]["events"] == 1


def test_native_report_keeps_a_single_snapshot_when_event_moves_to_live_hour(
    tmp_path, pricing_engine, monkeypatch
):
    from tests_spend.test_harness_coverage_0623 import _settings

    path = tmp_path / "moved.db"
    db.initialize(path)
    now = BASE_TIME + timedelta(hours=9, minutes=15)
    with db.connect(path) as c:
        _insert_priced_row(
            c,
            raw_id="move",
            tool_key="codex",
            model_key="gpt-5.6-sol",
            occurred_at=iso_utc(BASE_TIME),
            occurred_epoch_us=epoch_micros(BASE_TIME),
        )
    original = native_usage._native_slice
    moved = []

    def move(*args):
        result = original(*args)
        if not moved:
            target = now - timedelta(seconds=10)
            with db.connect(path) as writer:
                writer.execute(
                    "UPDATE usage_events SET occurred_at=?,occurred_epoch_us=?,output_tokens=9000",
                    (iso_utc(target), epoch_micros(target)),
                )
            moved.append(True)
        return result

    monkeypatch.setattr(native_usage, "_native_slice", move)
    settings = _settings(path)
    first = native_usage.usage_report(settings, pricing_engine, now=now, period="week")
    assert moved and first["total"]["events"] == 1 and first["total"]["tokens"] == 1350
    second = native_usage.usage_report(settings, pricing_engine, now=now, period="week")
    assert second["total"]["events"] == 1 and second["total"]["tokens"] == 10200


def test_usage_reads_both_pre_credit_tables_without_migrating(tmp_path, pricing_engine):
    from tests_spend.test_harness_coverage_0623 import _settings

    path = tmp_path / "schema14.db"
    db.initialize(path)
    now = BASE_TIME + timedelta(hours=10, minutes=5)
    with db.connect(path) as c:
        for table in ("usage_events", "unpriced_usage_events"):
            c.execute(f"ALTER TABLE {table} DROP COLUMN credit_usage")
        c.execute("UPDATE app_meta SET value='14' WHERE key='schema_version'")
        for i, add in enumerate((_insert_priced_row, _insert_unpriced_row)):
            when = now - timedelta(hours=2 * i, seconds=55)
            add(
                c,
                raw_id=f"qoder-before-upgrade-{i}",
                source="qoder_local",
                tool_key="qoder",
                model_key="qoder-credit",
                occurred_at=iso_utc(when),
                occurred_epoch_us=epoch_micros(when),
                input_tokens=0,
                cached_input_tokens=0,
                output_tokens=0,
                cost_usd=0.02,
            )
    report = native_usage.usage_report(
        _settings(path), pricing_engine, now=now, period="week"
    )
    assert report["total"]["events"] == 2
    assert report["total"]["credits"] == 3
    assert report["total"]["billedCredits"] is None
    assert report["total"]["unknownBilledCreditEvents"] == 2
    with db.connect_readonly(path) as c:
        assert (
            c.execute(
                "SELECT value FROM app_meta WHERE key='schema_version'"
            ).fetchone()[0]
            == "14"
        )
        for table in ("usage_events", "unpriced_usage_events"):
            assert all(
                r[1] != "credit_usage" for r in c.execute(f"PRAGMA table_info({table})")
            )


@pytest.mark.parametrize("period", ["today", "week", "month", "all"])
def test_sorted_chart_chunks_keep_every_last_bit_of_price_and_token_totals(period):
    from array import array

    start = datetime(2026, 11, 1, 4, tzinfo=UTC)
    now = start + timedelta(hours=25)
    chunks = []
    for marks in ((), (0,), (0, 1, 2, 3, 4), (1, 2, 13, 14), (14, 14, 15), (89999,)):
        stamps = array("d", (start.timestamp() + x for x in marks))
        amounts = array("d", (1e10 if i == 0 else 1e-7 for i in range(len(marks))))
        tokens = array("q", (10**9 + i for i in range(len(marks))))
        chunks.append((stamps, amounts, tokens))
    args = {
        "period": period,
        "now": now,
        "start": start,
        "timezone": "America/New_York",
        "earliest_ts": start.timestamp(),
    }
    chunks.append(
        (
            array("d", (start.timestamp() + t for t in (-1, 0, 3600, 40400, 90001))),
            array("d", (1, 2, 3, 4, 5)),
            array("q", (1, 2, 3, 4, 5)),
        )
    )
    build = native_usage._build_series_from_arrays
    assert build(chunks, sorted_chunks=True, **args) == build(chunks, **args)


@pytest.mark.parametrize("tier_days", [1, 5, 38, 143, 407])
@pytest.mark.parametrize("offset", [0, 1, 6])
def test_analytics_cuts_cover_each_hour_once_and_only_rebuild_the_moving_hour(
    tier_days, offset
):
    from spend_app.usage_rollup import HOUR_US, segments

    end = BASE_TIME + timedelta(days=offset, minutes=17)
    start = end - timedelta(days=460, seconds=1)
    cut = end - timedelta(days=tier_days, minutes=7)
    lo = epoch_micros(start) // HOUR_US
    hi = (epoch_micros(end) - 1) // HOUR_US
    revisions = [(j, (j * 7) % 59 + 1) for j in range(lo, hi + 1)]
    by_hour = dict(revisions)

    def plan(mark):
        out = list(segments(start, end, revisions, [mark], analytics=True))
        assert out[0][0] == start and out[-1][1] == end
        assert all(a[1] == b[0] for a, b in itertools.pairwise(out))
        assert any(a == mark for a, _, _ in out)
        for a, b, stamps in out:
            first = epoch_micros(a) // HOUR_US
            last = (epoch_micros(b) - 1) // HOUR_US
            assert stamps == tuple((j, by_hour[j]) for j in range(first, last + 1))
        return set(out)

    changes = plan(cut + timedelta(seconds=15)) - plan(cut)
    assert len(changes) == 2
    assert sum((b - a for a, b, _ in changes), timedelta()) == timedelta(hours=1)


@pytest.mark.parametrize("name", ["usage_slice", "native_slice", "detail_slice"])
def test_sequential_scan_reuses_hits_even_when_first_miss_evicts_them(
    tmp_path, monkeypatch, name
):
    path = tmp_path / "bounded.db"
    _seed_three_day_db(path)
    monkeypatch.setitem(agg._MEMO_ENTRY_LIMITS, name, 4)
    reads = []

    def compute(a, b, key):
        reads.append(a)
        return ({a: key[-1]}, {})

    with db.connect_readonly(path) as c:

        def run():
            reads.clear()
            return agg._cached_slices(
                c,
                BASE_TIME,
                BASE_TIME + timedelta(days=3),
                name=name,
                weight=lambda _: 1,
                compute=compute,
                scope=("fixture",),
                detail=("all", "model") if name == "detail_slice" else None,
            )

        cold = run()
        assert len(reads) == len(cold) > 4
        for _ in range(3):
            assert run() == cold
            assert reads == [a for a, _ in cold[:-4]]
            assert len(agg._MEMO[name]) == agg._MEMO_TOTAL[name] == 4


@pytest.mark.parametrize("zone", ["UTC", "America/New_York", "Asia/Kathmandu"])
def test_year_of_history_with_clock_changes_and_a_late_move_matches_reference(
    tmp_path, monkeypatch, pricing_engine, zone
):
    path = tmp_path / "year.db"
    _seed_three_day_db(path)
    now = BASE_TIME + timedelta(days=3, minutes=27)
    with db.connect(path) as c:
        for i in range(430):
            when = now - timedelta(days=i + 1, hours=i % 17, seconds=i % 31)
            add = _insert_priced_row if i % 5 else _insert_unpriced_row
            add(
                c,
                raw_id=f"old-{i}",
                tool_key="codex",
                model_key="gpt-5.6-sol",
                session_id=f"shared-{i % 11}",
                occurred_at=iso_utc(when),
                occurred_epoch_us=epoch_micros(when),
                output_tokens=90 + i,
            )

    def run(at):
        return _reports(path, pricing_engine, now=at, zone=zone, window="all")

    def reference(at):
        with monkeypatch.context() as m:
            m.setattr(agg, "_usage_slices", lambda *a, **kw: None)
            return run(at)

    assert run(now) == reference(now)
    later = now + timedelta(seconds=15)
    before = run(later)
    assert before == reference(later)
    target = later - timedelta(hours=4)
    with db.connect(path) as c:
        c.execute(
            "UPDATE usage_events SET occurred_at=?, occurred_epoch_us=?, "
            "output_tokens=88000 WHERE raw_id='old-251'",
            (iso_utc(target), epoch_micros(target)),
        )
    upgraded = run(later)
    assert upgraded != before
    agg.reset_memo()
    assert upgraded == reference(later)


def test_one_day_tool_and_model_clicks_reuse_busy_hours_even_above_row_budget(
    tmp_path, pricing_engine, monkeypatch
):
    path = tmp_path / "busy.db"
    _seed_three_day_db(path)
    now = BASE_TIME + timedelta(days=3, minutes=12)
    monkeypatch.setitem(agg._MEMO_BUDGETS, "enriched_hour", 1)
    before = _reference(monkeypatch, path, pricing_engine, now=now, window="1d")
    queries = []
    original = agg._iter_usage_table

    def track(connection, start, end, tool, machine, **kwargs):
        if end <= now.replace(minute=0) and start >= now - timedelta(days=1):
            queries.append((start, end, kwargs.get("projection")))
        yield from original(connection, start, end, tool, machine, **kwargs)

    monkeypatch.setattr(agg, "_iter_usage_table", track)
    assert _reports(path, pricing_engine, now=now, window="1d") == before
    assert any(kind == "detail" for _, _, kind in queries)
    queries.clear()
    assert _reports(path, pricing_engine, now=now, window="1d") == before
    assert not queries


def test_tool_live_edge_uses_time_index_without_scanning_old_history(
    tmp_path, pricing_engine
):
    path = tmp_path / "tool.db"
    _seed_three_day_db(path)
    with db.connect_readonly(path) as c:
        sql = []
        c.set_trace_callback(sql.append)
        agg._load_enriched(
            c,
            pricing_engine,
            BASE_TIME,
            BASE_TIME + timedelta(seconds=10),
            "codex",
            "all",
        )
        query = next(q for q in sql if "FROM usage_events AS event" in q)
        plans = " ".join(row[-1] for row in c.execute("EXPLAIN QUERY PLAN " + query))
    assert "idx_usage_events_epoch" in plans
    assert "idx_usage_events_tool_model" not in plans
    assert "TEMP B-TREE" not in plans


@pytest.mark.parametrize("staged_first", [True, False])
def test_all_time_and_day_coverage_use_utc_microseconds_and_ignore_shadow_rows(
    tmp_path, pricing_engine, staged_first
):
    path = tmp_path / "true-start.db"
    db.initialize(path)
    midnight = BASE_TIME

    def insert(add, key, when):
        add(
            c,
            raw_id=key,
            tool_key="codex",
            model_key="gpt-5.6-sol",
            occurred_at=iso_utc(when),
            occurred_epoch_us=epoch_micros(when),
        )

    with db.connect(path) as c:
        insert(
            _insert_unpriced_row if staged_first else _insert_priced_row,
            "exact",
            midnight,
        )
        insert(
            _insert_priced_row if staged_first else _insert_unpriced_row,
            "fraction",
            midnight + timedelta(microseconds=1),
        )
        insert(
            _insert_priced_row, "current", midnight + timedelta(days=1, microseconds=2)
        )
        insert(_insert_unpriced_row, "current", midnight - timedelta(days=90))

    now = midnight + timedelta(days=3)

    def run():
        return agg.aggregate_summary_cached(
            database_path=path,
            pricing=pricing_engine,
            now=now,
            tool="all",
            window_key="all",
            timezone="UTC",
            cache_threshold=0.75,
        )

    for _ in range(2):
        with db.connect_readonly(path) as c:
            assert agg._earliest_usage_at(c) == iso_utc(midnight)
            assert agg._day_coverage(c, "UTC", now) == [
                {"date": "2026-11-10", "status": "partial"},
                {"date": "2026-11-11", "status": "priced"},
                {"date": "2026-11-12", "status": "unavailable"},
            ]
        assert run()["totals"]["records"] == 3
    with db.connect(path) as c:
        c.execute("DELETE FROM usage_events WHERE raw_id='current'")
    with db.connect_readonly(path) as c:
        assert agg._earliest_usage_at(c) == iso_utc(midnight - timedelta(days=90))
        assert len(agg._day_coverage(c, "UTC", now)) == 93
    assert run()["totals"]["records"] == 3


@pytest.mark.parametrize("zone", ["America/New_York", "Asia/Kathmandu", "UTC"])
@pytest.mark.parametrize("machine", ["local", "all", "ws-a"])
def test_lightweight_pace_still_counts_every_token_after_an_unknown_amount(
    tmp_path, pricing_engine, monkeypatch, zone, machine
):
    from zoneinfo import ZoneInfo

    path = tmp_path / "pace.db"
    db.initialize(path)
    now = datetime(2026, 11, 5, 16, 20, tzinfo=UTC)
    midnight = datetime(2026, 11, 5, tzinfo=ZoneInfo(zone))

    def compare():
        with db.connect_readonly(path) as c:
            actual = agg._seven_day_pace(c, pricing_engine, now, zone, machine)
            with monkeypatch.context() as m:
                m.setattr(agg, "_cached_slices", lambda *a, **kw: None)
                ref = agg._seven_day_pace_uncached(
                    c, pricing_engine, midnight, zone, machine
                )
            assert actual == ref
            return actual

    with db.connect(path) as c:
        for n in range(600):
            when = (midnight - timedelta(days=1, minutes=n % 51)).astimezone(UTC)
            _insert_priced_row(
                c,
                raw_id=("m:ws-a:" if n % 2 else "") + f"event-{n}",
                tool_key="codex",
                model_key="gpt-5.6-sol",
                occurred_at=iso_utc(when),
                occurred_epoch_us=epoch_micros(when),
                input_tokens=1200 + n,
            )
    full = compare()
    assert full[0] is not None
    with db.connect(path) as c:
        when = (midnight - timedelta(days=5)).astimezone(UTC)
        _insert_unpriced_row(
            c,
            raw_id="unknown",
            tool_key="codex",
            model_key="unknown-rate",
            occurred_at=iso_utc(when),
            occurred_epoch_us=epoch_micros(when),
            telemetry_complete=0,
            unclassified_tokens=15,
        )
    partial = compare()
    if machine == "ws-a":
        assert partial == full
    else:
        assert partial[0] is None and partial[1] > 0 and partial[1] != full[1]
