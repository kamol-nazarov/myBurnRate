"""Equivalence tests for promote_priced_unpriced_events vs baseline (7c90b0d).

Proves that the early-skip and occurred_epoch_us read-narrowing optimization in
spend_app/adapters/common.py produces the exact same return value and final
database state across usage_events, unpriced_usage_events, coverage_gap_events,
and pricing_gap_events as the baseline version.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from spend_app.adapters.common import (
    INCOMPLETE_TELEMETRY_ISSUE,
    UNKNOWN_REQUEST_TIER_ISSUE,
    UsageEvent,
    _parse_occurred,
    admin_event_metadata,
    admin_row_pricing_args,
    event_is_exact,
    promote_priced_unpriced_events,
    upsert_usage_event,
    utc_now,
)
from spend_app.db import backup_database, connect, initialize
from spend_app.pricing import Price, PricingEngine, UnpricedModelError
from spend_app.timeutil import epoch_micros, parse_utc


def _baseline_promote(connection, pricing: PricingEngine) -> int:
    """Exact baseline from git show 7c90b0d:spend_app/adapters/common.py."""
    promoted = 0
    indexed_models = getattr(pricing, "_index", None)
    if isinstance(indexed_models, dict) and indexed_models:
        distinct_models = [
            row[0]
            for row in connection.execute(
                "SELECT DISTINCT model_key FROM unpriced_usage_events WHERE telemetry_complete != 0"
            ).fetchall()
        ]
        promotable_models = [m for m in distinct_models if m in indexed_models]
        if not promotable_models:
            return 0
        placeholders = ",".join("?" for _ in promotable_models)
        rows = connection.execute(
            f"SELECT * FROM unpriced_usage_events WHERE telemetry_complete != 0 AND model_key IN ({placeholders})",
            promotable_models,
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT * FROM unpriced_usage_events WHERE telemetry_complete != 0"
        ).fetchall()
    for row in rows:
        if not row["telemetry_complete"]:
            continue
        occurred = _parse_occurred(row["occurred_at"])
        try:
            computed = pricing.compute(
                model_key=row["model_key"],
                occurred_at=occurred,
                input_tokens=row["input_tokens"],
                cached_input_tokens=row["cached_input_tokens"],
                cache_write_tokens=row["cache_write_tokens"],
                cache_write_1h_tokens=row["cache_write_1h_tokens"],
                output_tokens=row["output_tokens"],
                **admin_row_pricing_args(dict(row)),
            )
        except (UnpricedModelError, ValueError):
            continue
        price = pricing.resolve(row["model_key"], occurred)
        written = upsert_usage_event(
            connection,
            UsageEvent(
                source=row["source"],
                tool_key=row["tool_key"],
                model_key=row["model_key"],
                occurred_at=row["occurred_at"],
                session_id=row["session_id"],
                project=row["project"],
                input_tokens=row["input_tokens"],
                cached_input_tokens=row["cached_input_tokens"],
                cache_write_tokens=row["cache_write_tokens"],
                cache_write_1h_tokens=row["cache_write_1h_tokens"],
                output_tokens=row["output_tokens"],
                reasoning_tokens=row["reasoning_tokens"],
                cost_usd=row["cost_usd"],
                computed_cost_usd=float(computed),
                raw_id=row["raw_id"],
                ingested_at=utc_now(),
                is_exact=event_is_exact(row["source"], price),
                grok_turn_elapsed_ms=row["grok_turn_elapsed_ms"],
                **admin_event_metadata(dict(row)),
            ),
        )
        connection.execute(
            "DELETE FROM coverage_gap_events WHERE raw_id=? AND issue=?",
            (row["raw_id"], UNKNOWN_REQUEST_TIER_ISSUE),
        )
        connection.execute("DELETE FROM pricing_gap_events WHERE raw_id=?", (row["raw_id"],))
        if written:
            promoted += 1
    return promoted


T_OPEN = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
T_REV1_FROM = datetime(2026, 7, 1, 0, 0, 0, tzinfo=UTC)
T_REV1_TO = datetime(2026, 8, 1, 0, 0, 0, tzinfo=UTC)
T_REV2_FROM = datetime(2026, 8, 10, 0, 0, 0, tzinfo=UTC)
T_CONTIG_FROM = datetime(2026, 7, 15, 0, 0, 0, tzinfo=UTC)
T_CONTIG_MID = datetime(2026, 8, 1, 0, 0, 0, tzinfo=UTC)
T_ALIAS_FROM = datetime(2026, 9, 1, 0, 0, 0, tzinfo=UTC)


def _card(
    model_key: str,
    effective_from: datetime,
    effective_to: datetime | None = None,
    *,
    input_rate: str = "2",
    output_rate: str = "8",
    aliases: tuple[str, ...] = (),
    long_context_threshold: int | None = None,
    long_input_multiplier: str = "1",
    long_output_multiplier: str = "1",
    is_exact: bool = True,
) -> Price:
    return Price(
        model_key=model_key,
        input_per_mtok=Decimal(input_rate),
        cached_input_per_mtok=Decimal("0.2"),
        cache_write_per_mtok=Decimal("2.5"),
        cache_write_1h_per_mtok=Decimal("4"),
        output_per_mtok=Decimal(output_rate),
        long_context_threshold=long_context_threshold,
        long_input_multiplier=Decimal(long_input_multiplier),
        long_output_multiplier=Decimal(long_output_multiplier),
        effective_from=effective_from,
        effective_to=effective_to,
        source_url=f"https://developers.openai.com/api/docs/models/{model_key}",
        aliases=aliases,
        provider="openai",
        is_exact=is_exact,
    )


def _build_pricing() -> PricingEngine:
    return PricingEngine(
        [
            # 1. Model with one open-ended card.
            _card("model-open", T_OPEN),
            # 2. Model with two revisions (first has effective_to, with a gap before second).
            _card("model-rev", T_REV1_FROM, T_REV1_TO, input_rate="10", output_rate="30"),
            _card("model-rev", T_REV2_FROM, None, input_rate="5", output_rate="15"),
            # 2b. Contiguous two-revision model (second starts exactly at first's effective_to).
            _card("model-contig", T_CONTIG_FROM, T_CONTIG_MID, input_rate="4", output_rate="12"),
            _card("model-contig", T_CONTIG_MID, None, input_rate="3", output_rate="9"),
            # 3. Model priced only via an alias (test rows query "model-alias").
            _card(
                "model-canon",
                T_ALIAS_FROM,
                None,
                input_rate="6",
                output_rate="18",
                aliases=("model-alias",),
                long_context_threshold=100_000,
                long_input_multiplier="2",
                long_output_multiplier="1.5",
                is_exact=False,
            ),
            # 4. "model-nocard" intentionally has no Price card.
        ]
    )


_UNSET = object()


def _insert_unpriced_row(
    connection,
    *,
    raw_id: str,
    model_key: str,
    occurred_at: str,
    source: str = "codex_local",
    tool_key: str = "codex",
    session_id: str | None = "sess-1",
    project: str | None = "proj",
    input_tokens: int = 1_000,
    cached_input_tokens: int = 200,
    cache_write_tokens: int = 100,
    cache_write_1h_tokens: int = 0,
    output_tokens: int = 500,
    reasoning_tokens: int | None = None,
    unclassified_tokens: int = 0,
    telemetry_complete: int = 1,
    admin_request_count: int | None = None,
    admin_context_window: str | None = None,
    organization_scope: str | None = None,
    cost_usd: float | None = None,
    occurred_epoch_us: int | None | object = _UNSET,
    ingested_at: str = "2026-09-15T00:00:00Z",
    grok_turn_elapsed_ms: int | None = None,
) -> None:
    if occurred_epoch_us is _UNSET:
        parsed = parse_utc(occurred_at)
        epoch_val = None if parsed is None else epoch_micros(parsed)
    else:
        epoch_val = occurred_epoch_us
    connection.execute(
        """
        INSERT INTO unpriced_usage_events(
            source, tool_key, model_key, occurred_at, session_id, project,
            input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
            output_tokens, reasoning_tokens, unclassified_tokens, telemetry_complete,
            admin_request_count, admin_context_window, organization_scope, cost_usd,
            occurred_epoch_us, raw_id, ingested_at, grok_turn_elapsed_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source,
            tool_key,
            model_key,
            occurred_at,
            session_id,
            project,
            input_tokens,
            cached_input_tokens,
            cache_write_tokens,
            cache_write_1h_tokens,
            output_tokens,
            reasoning_tokens,
            unclassified_tokens,
            telemetry_complete,
            admin_request_count,
            admin_context_window,
            organization_scope,
            cost_usd,
            epoch_val,
            raw_id,
            ingested_at,
            grok_turn_elapsed_ms,
        ),
    )


def _insert_coverage_gap(
    connection,
    *,
    raw_id: str,
    model_key: str,
    occurred_at: str,
    issue: str = UNKNOWN_REQUEST_TIER_ISSUE,
    source: str = "codex_local",
    tool_key: str = "codex",
) -> None:
    connection.execute(
        """
        INSERT INTO coverage_gap_events(raw_id, source, tool_key, model_key, occurred_at, issue)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (raw_id, source, tool_key, model_key, occurred_at, issue),
    )


def _insert_pricing_gap(
    connection,
    *,
    raw_id: str,
    model_key: str,
    occurred_at: str,
    source: str = "codex_local",
) -> None:
    connection.execute(
        """
        INSERT INTO pricing_gap_events(raw_id, model_key, source, occurred_at)
        VALUES (?, ?, ?, ?)
        """,
        (raw_id, model_key, source, occurred_at),
    )


# Only `ingested_at` uses utc_now() among the four tables affected by promotion.
_WALL_CLOCK_COLUMNS: dict[str, frozenset[str]] = {
    "usage_events": frozenset({"ingested_at"}),
    "unpriced_usage_events": frozenset({"ingested_at"}),
    "coverage_gap_events": frozenset(),
    "pricing_gap_events": frozenset(),
}


def _snapshot_tables(connection) -> dict[str, list[dict]]:
    snapshot: dict[str, list[dict]] = {}
    for table, ignored in _WALL_CLOCK_COLUMNS.items():
        rows = [
            {k: v for k, v in dict(row).items() if k not in ignored}
            for row in connection.execute(f"SELECT * FROM {table}").fetchall()
        ]
        rows.sort(key=lambda r: r["raw_id"])
        snapshot[table] = rows
    return snapshot


def _assert_promote_equivalent(tmp_path: Path, seed_fn, pricing) -> tuple[int, dict[str, list[dict]]]:
    seed_db = tmp_path / "seed.db"
    baseline_db = tmp_path / "baseline.db"
    current_db = tmp_path / "current.db"

    initialize(seed_db)
    with connect(seed_db) as conn:
        seed_fn(conn)

    backup_database(seed_db, baseline_db)
    backup_database(seed_db, current_db)

    with connect(baseline_db) as conn_base:
        ret_base = _baseline_promote(conn_base, pricing)
        snap_base = _snapshot_tables(conn_base)

    with connect(current_db) as conn_curr:
        ret_curr = promote_priced_unpriced_events(conn_curr, pricing)
        snap_curr = _snapshot_tables(conn_curr)

    assert ret_curr == ret_base
    for table in _WALL_CLOCK_COLUMNS:
        assert snap_curr[table] == snap_base[table], f"mismatch in table {table}"
    return ret_curr, snap_curr


def test_boundaries_and_timestamp_formats_equivalence(tmp_path: Path) -> None:
    pricing = _build_pricing()

    def seed(conn) -> None:
        cases = [
            # Before earliest card overall (multiple days and 1 us before).
            ("open-3d-before", "model-open", "2026-05-29T00:00:00Z", None),
            ("open-1d-before", "model-open", "2026-05-31T00:00:00Z", _UNSET),
            ("open-1us-before", "model-open", "2026-05-31T23:59:59.999999Z", _UNSET),
            # Exact effective_from in Z, +00:00, and non-UTC offsets (both sides).
            ("open-exact-z", "model-open", "2026-06-01T00:00:00Z", _UNSET),
            ("open-exact-plus00", "model-open", "2026-06-01T00:00:00+00:00", _UNSET),
            ("open-exact-plus0530", "model-open", "2026-06-01T05:30:00+05:30", _UNSET),
            ("open-exact-minus0400", "model-open", "2026-05-31T20:00:00-04:00", _UNSET),
            ("open-before-plus0200", "model-open", "2026-06-01T01:00:00+02:00", _UNSET),
            ("open-after-z", "model-open", "2026-06-15T12:00:00Z", _UNSET),
            # Naive timestamps (no offset).
            ("open-naive-before", "model-open", "2026-05-31T10:00:00", _UNSET),
            ("open-naive-edge", "model-open", "2026-05-31T23:00:00", _UNSET),
            ("open-naive-at", "model-open", "2026-06-01T00:00:00", _UNSET),
            ("open-naive-after", "model-open", "2026-06-10T08:30:00", _UNSET),
            # NULL occurred_epoch_us (before and after).
            ("open-null-epoch-before", "model-open", "2026-05-31T23:59:59.999999Z", None),
            ("open-null-epoch-at", "model-open", "2026-06-01T00:00:00Z", None),
            ("open-null-epoch-old", "model-open", "2026-04-01T00:00:00Z", None),
            # occurred_epoch_us disagrees with occurred_at by a few hours.
            (
                "open-skew-early-epoch-promotable",
                "model-open",
                "2026-06-01T00:00:00Z",
                epoch_micros(T_OPEN - timedelta(hours=18)),
            ),
            (
                "open-skew-late-epoch-unpromotable",
                "model-open",
                "2026-05-31T23:00:00Z",
                epoch_micros(T_OPEN + timedelta(hours=6)),
            ),
            # Two-revision model with a gap [2026-08-01, 2026-08-10).
            ("rev-before", "model-rev", "2026-06-30T23:59:59.999999Z", _UNSET),
            ("rev-r1-start", "model-rev", "2026-07-01T00:00:00Z", _UNSET),
            ("rev-r1-mid", "model-rev", "2026-07-15T12:00:00+00:00", _UNSET),
            ("rev-gap-start", "model-rev", "2026-08-01T00:00:00Z", _UNSET),
            ("rev-gap-mid", "model-rev", "2026-08-05T12:00:00Z", _UNSET),
            ("rev-gap-1us-before-r2", "model-rev", "2026-08-09T23:59:59.999999Z", _UNSET),
            ("rev-r2-start", "model-rev", "2026-08-10T00:00:00Z", _UNSET),
            ("rev-r2-after", "model-rev", "2026-08-20T00:00:00Z", _UNSET),
            # Contiguous two-revision model.
            ("contig-1us-before-r1", "model-contig", "2026-07-14T23:59:59.999999Z", _UNSET),
            ("contig-1us-before-r2", "model-contig", "2026-07-31T23:59:59.999999Z", _UNSET),
            ("contig-r2-exact", "model-contig", "2026-08-01T00:00:00Z", _UNSET),
            # Alias-only model.
            ("alias-1us-before", "model-alias", "2026-08-31T23:59:59.999999Z", _UNSET),
            ("alias-exact", "model-alias", "2026-09-01T00:00:00Z", _UNSET),
            ("alias-after", "model-alias", "2026-09-05T03:00:00-03:00", _UNSET),
            # Model with no card at all.
            ("nocard-early", "model-nocard", "2026-05-01T00:00:00Z", _UNSET),
            ("nocard-late", "model-nocard", "2026-09-10T00:00:00Z", _UNSET),
        ]
        for raw_id, model_key, occurred_at, epoch_val in cases:
            _insert_unpriced_row(
                conn,
                raw_id=raw_id,
                model_key=model_key,
                occurred_at=occurred_at,
                occurred_epoch_us=epoch_val,
            )
            _insert_coverage_gap(
                conn,
                raw_id=raw_id,
                model_key=model_key,
                occurred_at=occurred_at,
            )
            _insert_pricing_gap(
                conn,
                raw_id=raw_id,
                model_key=model_key,
                occurred_at=occurred_at,
            )

    promoted, snap = _assert_promote_equivalent(tmp_path, seed, pricing)
    # Sanity: ensure both promotions and non-promotions actually occurred.
    assert promoted > 0
    assert snap["unpriced_usage_events"]
    assert snap["pricing_gap_events"]
    assert snap["coverage_gap_events"]


def test_errors_incomplete_and_gap_deletions_equivalence(tmp_path: Path) -> None:
    pricing = _build_pricing()

    def seed(conn) -> None:
        # telemetry_complete = 0 across promotable, alias, and unknown models.
        for raw_id, model_key, at in (
            ("incomplete-open", "model-open", "2026-06-10T00:00:00Z"),
            ("incomplete-alias", "model-alias", "2026-09-05T00:00:00Z"),
            ("incomplete-nocard", "model-nocard", "2026-09-05T00:00:00Z"),
        ):
            _insert_unpriced_row(
                conn,
                raw_id=raw_id,
                model_key=model_key,
                occurred_at=at,
                telemetry_complete=0,
            )
            _insert_coverage_gap(
                conn,
                raw_id=raw_id,
                model_key=model_key,
                occurred_at=at,
                issue=INCOMPLETE_TELEMETRY_ISSUE,
            )
            _insert_pricing_gap(conn, raw_id=raw_id, model_key=model_key, occurred_at=at)

        # Invalid token counts causing compute() to raise ValueError, both before and after card.
        _insert_unpriced_row(
            conn,
            raw_id="bad-cached-after",
            model_key="model-open",
            occurred_at="2026-06-10T00:00:00Z",
            input_tokens=100,
            cached_input_tokens=150,
        )
        _insert_unpriced_row(
            conn,
            raw_id="bad-cached-before",
            model_key="model-open",
            occurred_at="2026-05-01T00:00:00Z",
            input_tokens=100,
            cached_input_tokens=150,
        )
        _insert_unpriced_row(
            conn,
            raw_id="bad-cw1h-after",
            model_key="model-open",
            occurred_at="2026-06-10T00:00:00Z",
            cache_write_tokens=10,
            cache_write_1h_tokens=20,
        )
        _insert_unpriced_row(
            conn,
            raw_id="bad-neg-output",
            model_key="model-rev",
            occurred_at="2026-07-10T00:00:00Z",
            output_tokens=-5,
        )

        # UncertainAggregatePriceError vs resolved admin bucket.
        _insert_unpriced_row(
            conn,
            raw_id="admin-uncertain",
            model_key="model-alias",
            occurred_at="2026-09-05T00:00:00Z",
            source="openai_admin",
            tool_key="openai-admin",
            input_tokens=150_000,
            admin_request_count=2,
        )
        _insert_coverage_gap(
            conn,
            raw_id="admin-uncertain",
            model_key="model-alias",
            occurred_at="2026-09-05T00:00:00Z",
            source="openai_admin",
            tool_key="openai-admin",
            issue=UNKNOWN_REQUEST_TIER_ISSUE,
        )
        _insert_unpriced_row(
            conn,
            raw_id="admin-resolved",
            model_key="model-alias",
            occurred_at="2026-09-05T00:00:00Z",
            source="openai_admin",
            tool_key="openai-admin",
            input_tokens=150_000,
            admin_request_count=1,
        )
        _insert_coverage_gap(
            conn,
            raw_id="admin-resolved",
            model_key="model-alias",
            occurred_at="2026-09-05T00:00:00Z",
            source="openai_admin",
            tool_key="openai-admin",
            issue=UNKNOWN_REQUEST_TIER_ISSUE,
        )
        _insert_pricing_gap(
            conn,
            raw_id="admin-resolved",
            model_key="model-alias",
            occurred_at="2026-09-05T00:00:00Z",
            source="openai_admin",
        )

        # Promotable row with a non-UNKNOWN_REQUEST_TIER_ISSUE coverage gap (must NOT be deleted).
        _insert_unpriced_row(
            conn,
            raw_id="keep-other-coverage-issue",
            model_key="model-open",
            occurred_at="2026-06-15T00:00:00Z",
        )
        _insert_coverage_gap(
            conn,
            raw_id="keep-other-coverage-issue",
            model_key="model-open",
            occurred_at="2026-06-15T00:00:00Z",
            issue="Some unrelated coverage issue",
        )
        _insert_pricing_gap(
            conn,
            raw_id="keep-other-coverage-issue",
            model_key="model-open",
            occurred_at="2026-06-15T00:00:00Z",
        )

        # Pre-existing usage_events row with matching raw_id (tests written=False path).
        upsert_usage_event(
            conn,
            UsageEvent(
                source="codex_local",
                tool_key="codex",
                model_key="model-open",
                occurred_at="2026-06-20T00:00:00Z",
                session_id="sess-1",
                project="proj",
                input_tokens=1_000,
                cached_input_tokens=200,
                cache_write_tokens=100,
                cache_write_1h_tokens=0,
                output_tokens=500,
                reasoning_tokens=None,
                cost_usd=None,
                computed_cost_usd=0.005,
                raw_id="existing-in-usage",
                ingested_at="2026-06-20T00:00:01Z",
                is_exact=True,
            ),
        )
        _insert_unpriced_row(
            conn,
            raw_id="existing-in-usage",
            model_key="model-open",
            occurred_at="2026-06-20T00:00:00Z",
        )
        _insert_coverage_gap(
            conn,
            raw_id="existing-in-usage",
            model_key="model-open",
            occurred_at="2026-06-20T00:00:00Z",
            issue=UNKNOWN_REQUEST_TIER_ISSUE,
        )
        _insert_pricing_gap(
            conn,
            raw_id="existing-in-usage",
            model_key="model-open",
            occurred_at="2026-06-20T00:00:00Z",
        )

    promoted, snap = _assert_promote_equivalent(tmp_path, seed, pricing)
    assert promoted == 2
    assert {r["raw_id"] for r in snap["coverage_gap_events"]} == {
        "incomplete-open",
        "incomplete-alias",
        "incomplete-nocard",
        "admin-uncertain",
        "keep-other-coverage-issue",
    }
    assert {r["raw_id"] for r in snap["pricing_gap_events"]} == {
        "incomplete-open",
        "incomplete-alias",
        "incomplete-nocard",
    }


def test_only_unpromotable_models_or_empty_equivalence(tmp_path: Path) -> None:
    pricing = _build_pricing()

    promoted_empty, snap_empty = _assert_promote_equivalent(
        tmp_path / "empty", lambda conn: None, pricing
    )
    assert promoted_empty == 0
    assert snap_empty["usage_events"] == []
    assert snap_empty["unpriced_usage_events"] == []

    def seed_unpromotable(conn) -> None:
        _insert_unpriced_row(
            conn,
            raw_id="nocard-1",
            model_key="model-nocard",
            occurred_at="2026-09-05T00:00:00Z",
        )
        _insert_unpriced_row(
            conn,
            raw_id="incomplete-1",
            model_key="model-open",
            occurred_at="2026-09-05T00:00:00Z",
            telemetry_complete=0,
        )

    promoted, snap = _assert_promote_equivalent(
        tmp_path / "unpromotable", seed_unpromotable, pricing
    )
    assert promoted == 0
    assert snap["usage_events"] == []
    assert len(snap["unpriced_usage_events"]) == 2


def test_card_dated_at_the_calendar_start_equivalence(tmp_path: Path) -> None:
    # The read is narrowed to two days before the earliest card. A card from 0001-01-01 has no
    # date two days earlier; promotion must still run (baseline promotes the row) instead of
    # aborting with OverflowError.
    pricing = PricingEngine([_card("model-ancient", datetime(1, 1, 1, tzinfo=UTC))])

    def seed(conn) -> None:
        _insert_unpriced_row(
            conn, raw_id="ancient-1", model_key="model-ancient", occurred_at="2026-09-05T00:00:00Z"
        )

    promoted, snap = _assert_promote_equivalent(tmp_path / "ancient", seed, pricing)
    assert promoted == 1
    assert [row["raw_id"] for row in snap["usage_events"]] == ["ancient-1"]
    assert snap["unpriced_usage_events"] == []


@pytest.mark.parametrize("seed", [1, 7, 42, 99, 2026])
def test_randomized_equivalence(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    pricing = _build_pricing()

    models = [
        "model-open",
        "model-rev",
        "model-contig",
        "model-alias",
        "model-nocard",
        "unknown-x",
    ]
    anchor_times = [
        T_OPEN - timedelta(days=5),
        T_OPEN - timedelta(hours=30),
        T_OPEN - timedelta(microseconds=1),
        T_OPEN,
        T_REV1_FROM - timedelta(microseconds=1),
        T_REV1_FROM,
        T_REV1_TO - timedelta(microseconds=1),
        T_REV1_TO,
        T_REV1_TO + timedelta(days=4),
        T_REV2_FROM - timedelta(microseconds=1),
        T_REV2_FROM,
        T_CONTIG_FROM - timedelta(microseconds=1),
        T_CONTIG_MID - timedelta(microseconds=1),
        T_CONTIG_MID,
        T_ALIAS_FROM - timedelta(microseconds=1),
        T_ALIAS_FROM,
        T_ALIAS_FROM + timedelta(days=10),
    ]
    offsets = [
        "Z",
        "+00:00",
        timezone(timedelta(hours=5, minutes=30)),
        timezone(timedelta(hours=-4)),
        timezone(timedelta(hours=2)),
        None,  # naive
    ]

    def _format_ts(moment: datetime, fmt) -> str:
        if fmt == "Z":
            return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")
        if fmt == "+00:00":
            return moment.astimezone(UTC).isoformat()
        if fmt is None:
            return moment.astimezone(UTC).replace(tzinfo=None).isoformat()
        return moment.astimezone(fmt).isoformat()

    def seed_db(conn) -> None:
        for i in range(300):
            model_key = rng.choice(models)
            base_dt = rng.choice(anchor_times) + timedelta(
                seconds=rng.randint(-3600, 3600) if rng.random() < 0.5 else 0
            )
            occurred_at = _format_ts(base_dt, rng.choice(offsets))

            epoch_mode = rng.random()
            if epoch_mode < 0.2:
                epoch_val = None
            elif epoch_mode < 0.45:
                # Disagree by a few hours (within the 2-day slack).
                skew = timedelta(hours=rng.choice([-12, -5, -1, 1, 5, 12]))
                parsed = parse_utc(occurred_at)
                epoch_val = None if parsed is None else epoch_micros(parsed + skew)
            else:
                epoch_val = _UNSET

            telemetry_complete = 0 if rng.random() < 0.1 else 1
            input_tokens = rng.choice([0, 500, 10_000, 120_000])
            cached_input_tokens = (
                input_tokens + 10
                if rng.random() < 0.06
                else rng.randint(0, input_tokens)
            )
            cache_write_tokens = rng.choice([0, 50, 500])
            cache_write_1h_tokens = (
                cache_write_tokens + 5
                if rng.random() < 0.04
                else rng.randint(0, cache_write_tokens)
            )
            output_tokens = rng.choice([0, 250, 2_000])

            is_admin = rng.random() < 0.12
            source = "openai_admin" if is_admin else "codex_local"
            tool_key = "openai-admin" if is_admin else "codex"
            admin_request_count = rng.choice([None, 1, 2]) if is_admin else None

            raw_id = f"rand-{seed}-{i}"
            _insert_unpriced_row(
                conn,
                raw_id=raw_id,
                model_key=model_key,
                occurred_at=occurred_at,
                source=source,
                tool_key=tool_key,
                input_tokens=input_tokens,
                cached_input_tokens=cached_input_tokens,
                cache_write_tokens=cache_write_tokens,
                cache_write_1h_tokens=cache_write_1h_tokens,
                output_tokens=output_tokens,
                telemetry_complete=telemetry_complete,
                admin_request_count=admin_request_count,
                occurred_epoch_us=epoch_val,
            )
            if rng.random() < 0.5:
                issue = (
                    UNKNOWN_REQUEST_TIER_ISSUE
                    if rng.random() < 0.7
                    else INCOMPLETE_TELEMETRY_ISSUE
                )
                _insert_coverage_gap(
                    conn,
                    raw_id=raw_id,
                    model_key=model_key,
                    occurred_at=occurred_at,
                    source=source,
                    tool_key=tool_key,
                    issue=issue,
                )
            if rng.random() < 0.5:
                _insert_pricing_gap(
                    conn,
                    raw_id=raw_id,
                    model_key=model_key,
                    occurred_at=occurred_at,
                    source=source,
                )

    _assert_promote_equivalent(tmp_path, seed_db, pricing)


def test_no_index_else_branch_equivalence(tmp_path: Path) -> None:
    # 1. Real PricingEngine with no cards (_index is empty {}, hits else branch).
    empty_engine = PricingEngine([])

    def seed(conn) -> None:
        _insert_unpriced_row(
            conn,
            raw_id="else-valid",
            model_key="model-open",
            occurred_at="2026-06-10T00:00:00Z",
        )
        _insert_unpriced_row(
            conn,
            raw_id="else-bad-tokens",
            model_key="model-open",
            occurred_at="2026-06-10T00:00:00Z",
            input_tokens=10,
            cached_input_tokens=20,
        )
        _insert_unpriced_row(
            conn,
            raw_id="else-unknown",
            model_key="model-nocard",
            occurred_at="2026-06-10T00:00:00Z",
        )
        _insert_unpriced_row(
            conn,
            raw_id="else-incomplete",
            model_key="model-open",
            occurred_at="2026-06-10T00:00:00Z",
            telemetry_complete=0,
        )
        _insert_coverage_gap(
            conn,
            raw_id="else-valid",
            model_key="model-open",
            occurred_at="2026-06-10T00:00:00Z",
        )
        _insert_pricing_gap(
            conn,
            raw_id="else-valid",
            model_key="model-open",
            occurred_at="2026-06-10T00:00:00Z",
        )

    promoted_empty, _ = _assert_promote_equivalent(tmp_path / "empty", seed, empty_engine)
    assert promoted_empty == 0

    # 2. Minimal fake without _index (exercises promotion inside the else branch).
    delegate = _build_pricing()

    def _compute(**kwargs):
        return delegate.compute(**kwargs)

    def _resolve(model_key, occurred_at):
        return delegate.resolve(model_key, occurred_at)

    fake_no_index = SimpleNamespace(compute=_compute, resolve=_resolve)
    promoted_fake, snap_fake = _assert_promote_equivalent(tmp_path / "fake", seed, fake_no_index)
    assert promoted_fake == 1
    assert [r["raw_id"] for r in snap_fake["usage_events"]] == ["else-valid"]
    assert snap_fake["coverage_gap_events"] == []
    assert snap_fake["pricing_gap_events"] == []


@pytest.mark.parametrize("tracked", [False, True])
def test_paged_promotion_preserves_order_across_deletes(tmp_path, monkeypatch, tracked):
    from spend_app.adapters import common

    monkeypatch.setattr(common, "_PROMOTION_PAGE_SIZE", 3)
    path = tmp_path / "promotions.db"
    initialize(path)
    pricing = _build_pricing()
    with connect(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if tracked:
            promote_priced_unpriced_events(conn, pricing, only_pending=True)
        expected, retained = [], []
        for i in range(23):
            raw = f"row-{22-i}"
            eligible = i % 4 != 2
            _insert_unpriced_row(
                conn, raw_id=raw, model_key="model-open",
                occurred_at="2026-07-01T00:00:00Z" if eligible else "2025-01-01T00:00:00Z",
            )
            (expected if eligible else retained).append(raw)
        assert promote_priced_unpriced_events(conn, pricing, only_pending=tracked) == len(expected)
        assert [r[0] for r in conn.execute("SELECT raw_id FROM usage_events ORDER BY id")] == expected
        assert [r[0] for r in conn.execute("SELECT raw_id FROM unpriced_usage_events ORDER BY id")] == retained
        assert promote_priced_unpriced_events(conn, pricing, only_pending=tracked) == 0
