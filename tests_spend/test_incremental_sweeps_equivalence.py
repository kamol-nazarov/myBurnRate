"""Randomized differential & safeguard tests for incremental promotion and gap sweeps.

Compares the incremental ``promote_priced_unpriced_events`` and ``resolve_pricing_gaps``
paths in ``spend_app/adapters/common.py`` against the exact 857eb0b baseline across
mixed randomized operation sequences, and verifies that deliberate safeguard mutations
are caught.
"""

from __future__ import annotations

import json
import random
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from spend_app import db, db_lifecycle
from spend_app.adapters import common
from spend_app.adapters.common import (
    UNKNOWN_REQUEST_TIER_ISSUE,
    UsageRow,
    _parse_occurred,
    admin_event_metadata,
    admin_row_pricing_args,
    event_is_exact,
    persist_rows,
    promote_priced_unpriced_events,
    resolve_pricing_gaps,
    utc_now,
)
from spend_app.auth_model import Principal
from spend_app.db import (
    UnpricedUsageEvent,
    UsageEvent,
    _remove_database_file,
    backup_database,
    connect,
    initialize,
    upsert_unpriced_event,
    upsert_usage_event,
)
from spend_app.machine_data import delete_machine_data
from spend_app.organization_store import remove_unscoped_twins
from spend_app.pricing import Price, PricingEngine, UnpricedModelError
from spend_app.timeutil import iso_utc


# ---------------------------------------------------------------------------
# Baseline reference implementations (from git show 857eb0b:spend_app/adapters/common.py)
# ---------------------------------------------------------------------------


def _baseline_promote(
    connection,
    pricing: PricingEngine,
    *,
    only_pending: bool = False,
    gap_models: set[str] | None = None,
) -> int:
    del only_pending, gap_models
    promoted = 0
    earliest: dict[str, datetime] = {}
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
        for model in promotable_models:
            starts = [getattr(price, "effective_from", None) for price in indexed_models[model]]
            if starts and all(isinstance(start, datetime) for start in starts):
                earliest[model] = min(starts)
        floor_sql, floor_args = "", []
        if len(earliest) == len(promotable_models):
            try:
                floor = min(earliest.values()) - timedelta(days=2)
            except OverflowError:
                floor = None
            if floor is not None:
                floor_sql, floor_args = (
                    " AND (occurred_epoch_us IS NULL OR occurred_epoch_us >= ?)",
                    [int(floor.timestamp() * 1_000_000)],
                )
        placeholders = ",".join("?" for _ in promotable_models)
        rows = connection.execute(
            f"SELECT * FROM unpriced_usage_events WHERE telemetry_complete != 0 "
            f"AND model_key IN ({placeholders}){floor_sql} ORDER BY rowid",
            [*promotable_models, *floor_args],
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT * FROM unpriced_usage_events WHERE telemetry_complete != 0"
        ).fetchall()
    for row in rows:
        if not row["telemetry_complete"]:
            continue
        occurred = _parse_occurred(row["occurred_at"])
        first_card = earliest.get(row["model_key"])
        if first_card is not None and occurred < first_card:
            continue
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


def _baseline_resolve_pricing_gaps(
    connection,
    pricing: PricingEngine,
    *,
    snapshot: list | None = None,
    touched_models: set[str] | None = None,
    touched_raw_ids: set[str] | None = None,
) -> None:
    del pricing, snapshot, touched_models, touched_raw_ids
    connection.execute(
        """
        DELETE FROM pricing_gap_events
        WHERE EXISTS (
            SELECT 1 FROM usage_events WHERE usage_events.raw_id = pricing_gap_events.raw_id
        )
        """
    )
    remaining = connection.execute(
        """
        SELECT model_key, source,
               MIN(occurred_at) AS first_seen_at,
               MAX(occurred_at) AS last_seen_at,
               COUNT(*) AS occurrences,
               MIN(raw_id) AS sample_raw_id
        FROM pricing_gap_events
        GROUP BY model_key
        """
    ).fetchall()
    keep = {row["model_key"] for row in remaining}
    if keep:
        placeholders = ",".join("?" for _ in keep)
        connection.execute(
            f"DELETE FROM pricing_gaps WHERE model_key NOT IN ({placeholders})",
            tuple(keep),
        )
    else:
        connection.execute("DELETE FROM pricing_gaps")
    for row in remaining:
        connection.execute(
            """
            INSERT INTO pricing_gaps(model_key, source, first_seen_at, last_seen_at, occurrences, sample_raw_id)
            VALUES(?, ?, ?, ?, ?, ?)
            ON CONFLICT(model_key) DO UPDATE SET
                source=excluded.source,
                first_seen_at=excluded.first_seen_at,
                last_seen_at=excluded.last_seen_at,
                occurrences=excluded.occurrences,
                sample_raw_id=excluded.sample_raw_id
            """,
            (
                row["model_key"],
                row["source"],
                row["first_seen_at"],
                row["last_seen_at"],
                row["occurrences"],
                row["sample_raw_id"],
            ),
        )


# ---------------------------------------------------------------------------
# Pricing engines & row builders
# ---------------------------------------------------------------------------


T_EARLY = datetime(2026, 5, 1, 0, 0, 0, tzinfo=UTC)
T_OPEN = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
T_REV1_FROM = datetime(2026, 7, 1, 0, 0, 0, tzinfo=UTC)
T_REV1_TO = datetime(2026, 8, 1, 0, 0, 0, tzinfo=UTC)
T_REV2_FROM = datetime(2026, 8, 10, 0, 0, 0, tzinfo=UTC)
T_LATE = datetime(2026, 8, 15, 0, 0, 0, tzinfo=UTC)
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


def _engine_base() -> PricingEngine:
    return PricingEngine(
        [
            _card("model-open", T_OPEN, input_rate="2", output_rate="8"),
            _card("model-rev", T_REV1_FROM, T_REV1_TO, input_rate="10", output_rate="30"),
            _card("model-rev", T_REV2_FROM, None, input_rate="5", output_rate="15"),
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
            _card("model-late", T_LATE, None, input_rate="4", output_rate="12"),
        ]
    )


def _engine_expanded() -> PricingEngine:
    return PricingEngine(
        [
            # Price changed -> pricing_digest changes.
            _card("model-open", T_OPEN, input_rate="3", output_rate="10"),
            _card("model-rev", T_REV1_FROM, T_REV1_TO, input_rate="10", output_rate="30"),
            _card("model-rev", T_REV2_FROM, None, input_rate="5", output_rate="15"),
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
            # Earlier effective_from -> historical model-late rows become promotable.
            _card("model-late", T_EARLY, None, input_rate="4", output_rate="12"),
            # Newly covered model that was unknown in base engine.
            _card("model-newcard", T_OPEN, None, input_rate="1.5", output_rate="6"),
        ]
    )


def _engine_empty() -> PricingEngine:
    return PricingEngine([])


# ---------------------------------------------------------------------------
# Snapshot & differential assertions
# ---------------------------------------------------------------------------


_COMPARED_TABLES: dict[str, frozenset[str]] = {
    "usage_events": frozenset({"ingested_at"}),
    "unpriced_usage_events": frozenset({"ingested_at"}),
    "coverage_gap_events": frozenset(),
    "pricing_gap_events": frozenset(),
    "pricing_gaps": frozenset(),
}


def _snapshot_tables(db_path: Path) -> dict[str, list[dict]]:
    with db.connect_readonly(db_path) as connection:
        snap: dict[str, list[dict]] = {}
        for table, ignored in _COMPARED_TABLES.items():
            rows = [
                {k: v for k, v in dict(row).items() if k not in ignored}
                for row in connection.execute(
                    f"SELECT rowid AS _rowid, * FROM {table} ORDER BY rowid"
                ).fetchall()
            ]
            snap[table] = rows
        return snap


def _assert_dbs_equal(
    base_db: Path,
    new_db: Path,
    *,
    base_ret: dict | None = None,
    new_ret: dict | None = None,
    step_label: str = "",
) -> None:
    if base_ret is not None or new_ret is not None:
        assert new_ret == base_ret, f"{step_label}: persist_rows return value mismatch"
    base_snap = _snapshot_tables(base_db)
    new_snap = _snapshot_tables(new_db)
    for table in _COMPARED_TABLES:
        assert new_snap[table] == base_snap[table], f"{step_label}: table {table} mismatch"


@contextmanager
def _use_baseline_sweeps():
    orig_promote = common.promote_priced_unpriced_events
    orig_resolve = common.resolve_pricing_gaps
    common.promote_priced_unpriced_events = _baseline_promote
    common.resolve_pricing_gaps = _baseline_resolve_pricing_gaps
    try:
        yield
    finally:
        common.promote_priced_unpriced_events = orig_promote
        common.resolve_pricing_gaps = orig_resolve


@contextmanager
def _trace_new_sql(sql_log: list[str]):
    orig_connect = common.connect

    @contextmanager
    def _traced_connect(path: Path):
        with orig_connect(path) as connection:
            connection.set_trace_callback(sql_log.append)
            try:
                yield connection
            finally:
                connection.set_trace_callback(None)

    common.connect = _traced_connect
    try:
        yield
    finally:
        common.connect = orig_connect


def _drop_pending_triggers(db_path: Path) -> None:
    with connect(db_path) as conn:
        conn.execute("DROP TRIGGER IF EXISTS unpriced_pending_insert")
        conn.execute("DROP TRIGGER IF EXISTS unpriced_pending_update")
        conn.execute("DELETE FROM unpriced_pending")


# ---------------------------------------------------------------------------
# Randomized operation harness
# ---------------------------------------------------------------------------


def _run_differential_sequence(
    tmp_path: Path,
    seed: int,
    *,
    num_ops: int = 35,
    on_after_init=None,
    on_before_new_step=None,
) -> tuple[int, int]:
    """Run identical random operations on baseline vs new DBs; return incremental step counts."""
    rng = random.Random(seed)
    base_db = tmp_path / "base.db"
    new_db = tmp_path / "new.db"
    base_bak = tmp_path / "base.bak.db"
    new_bak = tmp_path / "new.bak.db"

    initialize(base_db)
    initialize(new_db)
    # Baseline DB simulates the 857eb0b schema (no unpriced_pending triggers),
    # while new_db runs with the real new triggers intact.
    _drop_pending_triggers(base_db)
    if on_after_init is not None:
        on_after_init(base_db, new_db)
    _assert_dbs_equal(base_db, new_db, step_label="init")

    engines = {
        "base": _engine_base(),
        "expanded": _engine_expanded(),
        "empty": _engine_empty(),
    }
    current_engine_name = "base"

    counter = 0
    priced_rows: dict[str, UsageRow] = {}
    unpriced_rows: dict[str, UsageRow] = {}
    gap_raw_ids: list[str] = []
    admin_uncertain_rows: list[UsageRow] = []
    backup_taken = False
    backup_restored = False

    incremental_promote_steps = 0
    incremental_gap_steps = 0

    def next_id(prefix: str) -> str:
        nonlocal counter
        counter += 1
        return f"{prefix}-{seed}-{counter}"

    def make_row(
        *,
        raw_id: str | None = None,
        source: str | None = None,
        model_key: str | None = None,
        occurred_at: datetime | None = None,
        telemetry_complete: bool = True,
        input_tokens: int | None = None,
        cached_input_tokens: int | None = None,
        output_tokens: int | None = None,
        admin_request_count: int | None = None,
        organization_scope: str | None = None,
    ) -> UsageRow:
        src = source or rng.choice(["codex_local", "claude_local", "opencode_local"])
        tool_map = {
            "codex_local": "codex",
            "claude_local": "claude-code",
            "opencode_local": "opencode",
            "openai_admin": "openai-admin",
        }
        model = model_key or rng.choice(
            ["model-open", "model-rev", "model-alias", "model-late", "model-newcard", "model-always-gap"]
        )
        at = occurred_at or rng.choice(
            [
                T_EARLY + timedelta(days=5),
                T_OPEN + timedelta(days=3),
                T_REV1_FROM + timedelta(days=5),
                T_REV1_TO + timedelta(days=3),  # inside rev gap
                T_REV2_FROM + timedelta(days=2),
                T_LATE + timedelta(days=2),
                T_ALIAS_FROM + timedelta(days=3),
            ]
        )
        in_tok = input_tokens if input_tokens is not None else rng.choice([500, 2_000, 120_000])
        cached_tok = (
            cached_input_tokens
            if cached_input_tokens is not None
            else rng.randint(0, min(in_tok, 400))
        )
        out_tok = output_tokens if output_tokens is not None else rng.choice([100, 800])
        return UsageRow(
            source=src,
            tool_key=tool_map.get(src, "codex"),
            model_key=model,
            occurred_at=at,
            session_id=f"sess-{seed}-{counter % 5}",
            project="proj-a",
            input_tokens=in_tok,
            cached_input_tokens=cached_tok,
            cache_write_tokens=50,
            cache_write_1h_tokens=0,
            output_tokens=out_tok,
            reasoning_tokens=None,
            cost_usd=None,
            raw_id=raw_id or next_id("evt"),
            telemetry_complete=telemetry_complete,
            admin_request_count=admin_request_count,
            organization_scope=organization_scope,
        )

    def run_persist(source: str, rows: list[UsageRow], step_label: str) -> None:
        nonlocal incremental_promote_steps, incremental_gap_steps
        pricing = engines[current_engine_name]
        with _use_baseline_sweeps():
            base_ret = persist_rows(
                database_path=base_db, pricing=pricing, source=source, usage_rows=rows
            )
        sql_log: list[str] = []
        if on_before_new_step is not None:
            on_before_new_step(new_db)
        with _trace_new_sql(sql_log):
            new_ret = persist_rows(
                database_path=new_db, pricing=pricing, source=source, usage_rows=rows
            )
        _assert_dbs_equal(
            base_db, new_db, base_ret=base_ret, new_ret=new_ret, step_label=step_label
        )

        # Track whether incremental promotion & gap sweeps actually executed.
        used_pending_promote = any(
            "FROM unpriced_usage_events" in q and "unpriced_pending" in q for q in sql_log
        )
        used_full_promote = any(
            q.strip() == "SELECT DISTINCT model_key FROM unpriced_usage_events WHERE telemetry_complete != 0"
            for q in sql_log
        )
        if used_pending_promote and not used_full_promote:
            incremental_promote_steps += 1

        used_inc_gap = any(
            "DELETE FROM pricing_gap_events WHERE raw_id IN (SELECT raw_id FROM usage_events WHERE id >"
            in q
            for q in sql_log
        )
        used_full_gap = any(
            "DELETE FROM pricing_gap_events" in q and "WHERE EXISTS (" in q for q in sql_log
        )
        if used_inc_gap and not used_full_gap:
            incremental_gap_steps += 1

        if current_engine_name != "empty":
            with db.connect_readonly(new_db) as conn:
                assert conn.execute("SELECT count(*) FROM unpriced_pending").fetchone()[0] == 0

        # Refresh local tracking from the new DB's authoritative state.
        for r in rows:
            with db.connect_readonly(new_db) as conn:
                if conn.execute("SELECT 1 FROM usage_events WHERE raw_id=?", (r.raw_id,)).fetchone():
                    priced_rows[r.raw_id] = r
                    unpriced_rows.pop(r.raw_id, None)
                elif conn.execute(
                    "SELECT 1 FROM unpriced_usage_events WHERE raw_id=?", (r.raw_id,)
                ).fetchone():
                    unpriced_rows[r.raw_id] = r
                    priced_rows.pop(r.raw_id, None)
                if conn.execute(
                    "SELECT 1 FROM pricing_gap_events WHERE raw_id=?", (r.raw_id,)
                ).fetchone():
                    if r.raw_id not in gap_raw_ids:
                        gap_raw_ids.append(r.raw_id)

    def run_on_both(fn, step_label: str) -> None:
        with _use_baseline_sweeps():
            fn(base_db, is_baseline=True)
        if on_before_new_step is not None:
            on_before_new_step(new_db)
        fn(new_db, is_baseline=False)
        _assert_dbs_equal(base_db, new_db, step_label=step_label)

    # Guarantee every important scenario family occurs in every seed run, shuffled randomly.
    required_ops = [
        "batch_mixed",
        "batch_mixed",
        "batch_multi_source_gap",
        "resend_unpriced_inplace",
        "resend_gap_as_priced_direct",
        "resend_priced_as_unpriced",
        "pricing_expand",
        "pricing_revert",
        "sync_import_and_update",
        "sync_resolve_existing_gap",
        "repair_delete_gap_model",
        "repair_delete_usage_rows",
        "repair_delete_pricing_gaps",
        "repair_delete_gap_events_and_gaps",
        "repair_cursor_cleanup",
        "repair_machine_data",
        "repair_org_twins",
        "legacy_full_sweep",
        "re_initialize",
        "empty_batch",
    ]
    extra_choices = [
        "batch_mixed",
        "resend_unpriced_inplace",
        "pricing_expand",
        "pricing_revert",
        "pricing_empty_then_back",
        "sync_import_and_update",
        "repair_delete_pricing_gaps",
        "legacy_full_sweep",
        "empty_batch",
    ]
    while len(required_ops) < max(num_ops - 2, len(required_ops)):
        required_ops.append(rng.choice(extra_choices))
    rng.shuffle(required_ops)

    # Place backup & restore at valid ordered positions after initial batches.
    b_pos = rng.randint(4, len(required_ops) // 2)
    r_pos = rng.randint(b_pos + 3, len(required_ops))
    required_ops.insert(b_pos, "take_backup")
    required_ops.insert(r_pos + 1, "restore_backup")

    # Always start with a rich initial batch so subsequent ops have state to act on.
    init_batch = [
        make_row(model_key="model-open", occurred_at=T_OPEN + timedelta(days=1)),
        make_row(model_key="model-late", occurred_at=T_EARLY + timedelta(days=2)),
        make_row(model_key="model-newcard", occurred_at=T_OPEN + timedelta(days=2), source="codex_local"),
        make_row(model_key="model-newcard", occurred_at=T_OPEN + timedelta(days=3), source="claude_local"),
        make_row(model_key="model-always-gap", occurred_at=T_OPEN + timedelta(days=4), source="codex_local"),
        make_row(
            model_key="model-always-gap",
            occurred_at=T_OPEN + timedelta(days=5),
            source="opencode_local",
            telemetry_complete=False,
        ),
        make_row(
            source="openai_admin",
            model_key="model-alias",
            occurred_at=T_ALIAS_FROM + timedelta(days=2),
            input_tokens=150_000,
            admin_request_count=2,
        ),
    ]
    admin_uncertain_rows.append(init_batch[-1])
    run_persist("codex_local", init_batch, "step-0:initial")

    for idx, op in enumerate(required_ops, start=1):
        label = f"seed={seed}:step={idx}:{op}"

        if op == "batch_mixed":
            batch = [
                make_row(model_key="model-open"),
                make_row(model_key="model-rev"),
                make_row(model_key="model-alias"),
                make_row(model_key="model-late"),
                make_row(model_key="model-newcard"),
                make_row(model_key="model-always-gap"),
                make_row(model_key="model-open", telemetry_complete=False),
                # Malformed tokens -> quarantined
                make_row(model_key="model-open", input_tokens=100, cached_input_tokens=150),
            ]
            if admin_uncertain_rows and rng.random() < 0.5:
                prev_admin = admin_uncertain_rows[-1]
                batch.append(
                    UsageRow(
                        **{
                            **prev_admin.__dict__,
                            "admin_request_count": 1,
                        }
                    )
                )
            run_persist(rng.choice(["codex_local", "claude_local"]), batch, label)

        elif op == "batch_multi_source_gap":
            # Several sources sharing one unknown model_key, plus earlier/later timestamps
            model = rng.choice(["model-always-gap", "model-newcard"])
            for src in ("codex_local", "claude_local", "opencode_local"):
                r = make_row(
                    source=src,
                    model_key=model,
                    occurred_at=T_OPEN + timedelta(days=rng.randint(1, 20)),
                )
                run_persist(src, [r], f"{label}:{src}")
            # Also add an earlier occurred_at gap row for the same model to verify min/max & sample_raw_id
            early_gap = make_row(
                raw_id=next_id("aaa-early"),
                source="opencode_local",
                model_key=model,
                occurred_at=T_EARLY,
            )
            run_persist("opencode_local", [early_gap], f"{label}:earlier")

        elif op == "resend_unpriced_inplace":
            candidates = list(unpriced_rows.values())
            if not candidates:
                r = make_row(model_key="model-always-gap", input_tokens=300)
                run_persist(r.source, [r], f"{label}:seed")
                candidates = [r]
            target = rng.choice(candidates)
            updated = UsageRow(
                **{
                    **target.__dict__,
                    "output_tokens": target.output_tokens + 77,
                    "occurred_at": target.occurred_at + timedelta(hours=1),
                }
            )
            run_persist(updated.source, [updated], label)

        elif op == "resend_gap_as_priced_direct":
            # Ensure a gap row exists for a model that IS priced at a later date (model-late),
            # then re-send that SAME raw_id with occurred_at >= T_LATE without changing pricing!
            gap_row = make_row(
                model_key="model-late",
                occurred_at=T_EARLY + timedelta(days=1),
                source="codex_local",
            )
            current_engine_name = "base"
            run_persist("codex_local", [gap_row], f"{label}:create-gap")
            fixed_row = UsageRow(
                **{
                    **gap_row.__dict__,
                    "occurred_at": T_LATE + timedelta(days=2),
                }
            )
            run_persist("codex_local", [fixed_row], f"{label}:fix-occurred-at")

        elif op == "resend_priced_as_unpriced":
            candidates = list(priced_rows.values())
            if not candidates:
                r = make_row(model_key="model-open", occurred_at=T_OPEN + timedelta(days=2))
                run_persist(r.source, [r], f"{label}:seed")
                candidates = [r]
            target = rng.choice(candidates)
            # Re-send as unpriced (either telemetry_complete=False or unknown model)
            as_unpriced = UsageRow(
                **{
                    **target.__dict__,
                    "model_key": "model-always-gap" if rng.random() < 0.5 else target.model_key,
                    "telemetry_complete": False,
                }
            )
            run_persist(as_unpriced.source, [as_unpriced], label)

        elif op == "pricing_expand":
            current_engine_name = "expanded"
            # Run a small batch (or empty batch) so promotion + gap sweep run under expanded pricing
            rows = [make_row(model_key="model-newcard")] if rng.random() < 0.5 else []
            run_persist("codex_local", rows, label)

        elif op == "pricing_revert":
            current_engine_name = "base"
            rows = [make_row(model_key="model-open")] if rng.random() < 0.5 else []
            run_persist("codex_local", rows, label)

        elif op == "pricing_empty_then_back":
            prev = current_engine_name
            current_engine_name = "empty"
            run_persist("codex_local", [make_row(model_key="model-open")], f"{label}:empty")
            current_engine_name = prev
            run_persist("codex_local", [], f"{label}:restore")

        elif op == "sync_import_and_update":
            mid = f"mach-{seed}"
            raw_id = f"m:{mid}:{next_id('sync')}"
            # 1. Insert unpriced m: row directly (incomplete telemetry for priced model),
            #    then sweep so unpriced_pending is cleared cleanly before the later update.
            def _insert_sync_unpriced(db_path: Path, *, is_baseline: bool) -> None:
                del is_baseline
                with connect(db_path) as conn:
                    upsert_unpriced_event(
                        conn,
                        UnpricedUsageEvent(
                            source=f"sync:{mid}:codex_local",
                            tool_key="codex",
                            model_key="model-open",
                            occurred_at=iso_utc(T_OPEN + timedelta(days=2)),
                            session_id=f"m:{mid}:sess-1",
                            project="proj",
                            input_tokens=400,
                            cached_input_tokens=50,
                            cache_write_tokens=0,
                            cache_write_1h_tokens=0,
                            output_tokens=100,
                            reasoning_tokens=None,
                            unclassified_tokens=0,
                            telemetry_complete=False,
                            cost_usd=None,
                            raw_id=raw_id,
                            ingested_at=utc_now(),
                        ),
                    )

            run_on_both(_insert_sync_unpriced, f"{label}:insert-unpriced")
            run_persist("codex_local", [], f"{label}:after-insert")

            # 2. Update that m: row IN PLACE to telemetry_complete=True (triggers unpriced_pending_update!)
            def _update_sync_unpriced(db_path: Path, *, is_baseline: bool) -> None:
                del is_baseline
                with connect(db_path) as conn:
                    upsert_unpriced_event(
                        conn,
                        UnpricedUsageEvent(
                            source=f"sync:{mid}:codex_local",
                            tool_key="codex",
                            model_key="model-open",
                            occurred_at=iso_utc(T_OPEN + timedelta(days=2)),
                            session_id=f"m:{mid}:sess-1",
                            project="proj",
                            input_tokens=400,
                            cached_input_tokens=50,
                            cache_write_tokens=0,
                            cache_write_1h_tokens=0,
                            output_tokens=100,
                            reasoning_tokens=None,
                            unclassified_tokens=0,
                            telemetry_complete=True,
                            cost_usd=None,
                            raw_id=raw_id,
                            ingested_at=utc_now(),
                        ),
                    )

            run_on_both(_update_sync_unpriced, f"{label}:update-inplace")
            # Next persist_rows promotes the updated unpriced m: row
            run_persist("codex_local", [], f"{label}:sweep")

        elif op == "sync_resolve_existing_gap":
            # Create a gap row for m:mach, then stage that exact raw_id via upsert_usage_event directly,
            # then run persist_rows so watermark must detect the new usage_events row!
            mid = f"mach-{seed}"
            raw_id = f"m:{mid}:{next_id('syncgap')}"
            gap_row = make_row(
                raw_id=raw_id,
                source=f"sync:{mid}:codex_local",
                model_key="model-always-gap",
                occurred_at=T_OPEN + timedelta(days=3),
            )
            run_persist("codex_local", [gap_row], f"{label}:seed-gap")

            def _direct_stage(db_path: Path, *, is_baseline: bool) -> None:
                del is_baseline
                with connect(db_path) as conn:
                    upsert_usage_event(
                        conn,
                        UsageEvent(
                            source=f"sync:{mid}:codex_local",
                            tool_key="codex",
                            model_key="model-open",
                            occurred_at=iso_utc(T_OPEN + timedelta(days=3)),
                            session_id=f"m:{mid}:sess-gap",
                            project="proj",
                            input_tokens=500,
                            cached_input_tokens=0,
                            cache_write_tokens=0,
                            cache_write_1h_tokens=0,
                            output_tokens=100,
                            reasoning_tokens=None,
                            cost_usd=None,
                            computed_cost_usd=0.002,
                            raw_id=raw_id,
                            ingested_at=utc_now(),
                            is_exact=False,
                        ),
                    )

            run_on_both(_direct_stage, f"{label}:direct-upsert")
            run_persist("codex_local", [], f"{label}:sweep")

        elif op == "repair_delete_gap_model":
            def _del_model_gaps(db_path: Path, *, is_baseline: bool) -> None:
                del is_baseline
                with connect(db_path) as conn:
                    row = conn.execute("SELECT model_key FROM pricing_gap_events LIMIT 1").fetchone()
                    if row:
                        conn.execute("DELETE FROM pricing_gap_events WHERE model_key=?", (row[0],))

            run_on_both(_del_model_gaps, label)
            run_persist("codex_local", [], f"{label}:after")

        elif op == "repair_delete_usage_rows":
            def _del_usage(db_path: Path, *, is_baseline: bool) -> None:
                del is_baseline
                with connect(db_path) as conn:
                    ids = [r[0] for r in conn.execute("SELECT id FROM usage_events LIMIT 2").fetchall()]
                    if ids:
                        marks = ",".join("?" for _ in ids)
                        conn.execute(f"DELETE FROM usage_events WHERE id IN ({marks})", ids)

            run_on_both(_del_usage, label)
            run_persist("codex_local", [], f"{label}:after")

        elif op == "repair_delete_pricing_gaps":
            def _del_summary(db_path: Path, *, is_baseline: bool) -> None:
                del is_baseline
                with connect(db_path) as conn:
                    conn.execute("DELETE FROM pricing_gaps")

            run_on_both(_del_summary, label)
            run_persist("codex_local", [], f"{label}:after")

        elif op == "repair_delete_gap_events_and_gaps":
            def _del_both(db_path: Path, *, is_baseline: bool) -> None:
                del is_baseline
                with connect(db_path) as conn:
                    conn.execute("DELETE FROM pricing_gap_events")
                    conn.execute("DELETE FROM pricing_gaps")

            run_on_both(_del_both, label)
            run_persist("codex_local", [], f"{label}:after")

        elif op == "repair_cursor_cleanup":
            c_rows = [
                UsageRow(
                    source="cursor_local",
                    tool_key="cursor",
                    model_key="cursor:gpt-4",
                    occurred_at=T_OPEN + timedelta(days=2),
                    session_id="cursor-sess",
                    project="proj",
                    input_tokens=100,
                    cached_input_tokens=0,
                    cache_write_tokens=0,
                    cache_write_1h_tokens=0,
                    output_tokens=50,
                    reasoning_tokens=None,
                    cost_usd=None,
                    raw_id=next_id("cursor"),
                )
            ]
            run_persist("cursor_local", c_rows, f"{label}:seed")

            def _cursor_sql(db_path: Path, *, is_baseline: bool) -> None:
                del is_baseline
                with connect(db_path) as conn:
                    for table in ("usage_events", "unpriced_usage_events"):
                        conn.execute(f"DELETE FROM {table} WHERE tool_key='cursor'")
                    conn.execute("DELETE FROM coverage_gap_events WHERE tool_key='cursor'")
                    conn.execute("DELETE FROM pricing_gaps WHERE model_key LIKE 'cursor:%'")
                    conn.execute("DELETE FROM pricing_gap_events WHERE model_key LIKE 'cursor:%'")

            run_on_both(_cursor_sql, f"{label}:cleanup")
            run_persist("codex_local", [], f"{label}:after")

        elif op == "repair_machine_data":
            mid = f"mrevoked{seed}"
            m_src = f"sync:{mid}:codex_local"
            m_row = make_row(
                raw_id=f"m:{mid}:{next_id('gap')}",
                source=m_src,
                model_key="model-always-gap",
                occurred_at=T_OPEN + timedelta(days=8),
            )
            run_persist(m_src, [m_row], f"{label}:seed-machine")

            def _register_revoked(db_path: Path, *, is_baseline: bool) -> None:
                del is_baseline
                with connect(db_path) as conn:
                    row = conn.execute("SELECT value FROM app_meta WHERE key='machines.v1'").fetchone()
                    state = (
                        json.loads(row[0])
                        if row and row[0]
                        else {"version": 1, "hub_name": "hub", "machines": {}}
                    )
                    state["machines"][mid] = {
                        "id": mid,
                        "name": f"Machine {mid}",
                        "revoked": True,
                        "revoked_at": "2026-06-01T00:00:00Z",
                        "token_hash": "",
                    }
                    conn.execute(
                        "INSERT INTO app_meta(key, value) VALUES('machines.v1', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (json.dumps(state),),
                    )

            run_on_both(_register_revoked, f"{label}:register-revoked")

            def _del_machine(db_path: Path, *, is_baseline: bool) -> None:
                del is_baseline
                delete_machine_data(
                    db_path, mid, actor=Principal("system", "local-cli"), create_backup=False
                )

            run_on_both(_del_machine, f"{label}:delete-machine")
            run_persist("codex_local", [], f"{label}:after")

        elif op == "repair_org_twins":
            bare_id = next_id("org-bucket")
            scoped_id = f"{bare_id}:org:org-123"
            twin_rows = [
                make_row(
                    raw_id=bare_id,
                    source="openai_admin",
                    model_key="model-always-gap",
                    occurred_at=T_OPEN + timedelta(days=6),
                    organization_scope=None,
                ),
                make_row(
                    raw_id=scoped_id,
                    source="openai_admin",
                    model_key="model-always-gap",
                    occurred_at=T_OPEN + timedelta(days=6),
                    organization_scope="org-123",
                ),
            ]
            run_persist("openai_admin", twin_rows, f"{label}:seed-twins")

            def _remove_twins(db_path: Path, *, is_baseline: bool) -> None:
                del is_baseline
                with connect(db_path) as conn:
                    remove_unscoped_twins(conn)

            run_on_both(_remove_twins, f"{label}:remove-twins")
            run_persist("codex_local", [], f"{label}:after")

        elif op == "legacy_full_sweep":
            other_pricing = engines["expanded"] if current_engine_name == "base" else engines["base"]

            def _legacy_call(db_path: Path, *, is_baseline: bool) -> None:
                with connect(db_path) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if is_baseline:
                        _baseline_promote(conn, other_pricing)
                        _baseline_resolve_pricing_gaps(conn, other_pricing)
                    else:
                        promote_priced_unpriced_events(conn, other_pricing)
                        resolve_pricing_gaps(conn, other_pricing)

            run_on_both(_legacy_call, label)
            run_persist("codex_local", [], f"{label}:after")

        elif op == "re_initialize":
            def _reinit(db_path: Path, *, is_baseline: bool) -> None:
                del is_baseline
                initialize(db_path)

            run_on_both(_reinit, label)
            run_persist("codex_local", [], f"{label}:after")

        elif op == "empty_batch":
            run_persist("codex_local", [], label)

        elif op == "take_backup":
            backup_database(base_db, base_bak)
            backup_database(new_db, new_bak)
            backup_taken = True

        elif op == "restore_backup" and backup_taken and not backup_restored:
            def _restore(db_path: Path, bak_path: Path) -> None:
                db_lifecycle.end(db_path)
                _remove_database_file(db_path)
                backup_database(bak_path, db_path)
                db._clear_database_caches(db_path)
                initialize(db_path)

            _restore(base_db, base_bak)
            _restore(new_db, new_bak)
            _drop_pending_triggers(base_db)
            backup_restored = True
            _assert_dbs_equal(base_db, new_db, step_label=label)
            run_persist("codex_local", [make_row(model_key="model-open")], f"{label}:post-restore")

    return incremental_promote_steps, incremental_gap_steps


@pytest.mark.parametrize("seed", [1, 2, 7, 19, 42, 99])
def test_randomized_differential_equivalence(tmp_path: Path, seed: int) -> None:
    inc_promote, inc_gaps = _run_differential_sequence(tmp_path, seed, num_ops=35)
    assert inc_promote >= 5, f"expected incremental promotion sweeps, got {inc_promote}"
    assert inc_gaps >= 5, f"expected incremental gap sweeps, got {inc_gaps}"


# ---------------------------------------------------------------------------
# TEETH CHECK: verify deliberate safeguard mutations fail the differential test
# ---------------------------------------------------------------------------


def test_teeth_gap_sweep_ignores_watermark(tmp_path: Path, monkeypatch) -> None:
    """Mutation (1): gap sweep treats usage_events seq watermark as huge."""
    monkeypatch.setattr(common, "_usage_sequence", lambda _conn: 10**9)
    with pytest.raises(AssertionError, match="pricing_gap_events|pricing_gaps"):
        _run_differential_sequence(tmp_path, seed=1, num_ops=35)


def test_teeth_fingerprint_check_skipped(tmp_path: Path, monkeypatch) -> None:
    """Mutation (2): fingerprint check is skipped (always incremental) when repairs run."""
    monkeypatch.setattr(common, "pricing_gap_snapshot", lambda _conn: [0, None, None, 0])
    with pytest.raises(AssertionError, match="pricing_gaps|pricing_gap_events"):
        _run_differential_sequence(tmp_path, seed=1, num_ops=35)


def test_teeth_update_trigger_dropped(tmp_path: Path, monkeypatch) -> None:
    """Mutation (3): promotion trusts pending, but unpriced_pending_update trigger was dropped.

    Every initialize re-adds a missing trigger (``ensure_unpriced_pending``), so the mutation also
    switches that repair off; without it the drop would heal itself and prove nothing.
    """
    from spend_app import db as db_module

    monkeypatch.setattr(db_module, "ensure_unpriced_pending", lambda _connection: None)

    def _drop_update_trigger(_base_db: Path, new_db: Path) -> None:
        with connect(new_db) as conn:
            conn.execute("DROP TRIGGER IF EXISTS unpriced_pending_update")

    with pytest.raises(AssertionError, match="usage_events|unpriced_usage_events|return value"):
        _run_differential_sequence(tmp_path, seed=1, num_ops=35, on_after_init=_drop_update_trigger)


def test_teeth_promotion_ignores_digest_change(tmp_path: Path, monkeypatch) -> None:
    """Mutation (4): promotion treats pricing digest as unchanged across engine switches."""
    monkeypatch.setattr(common, "_promotion_digest", lambda _pricing: "constant-digest")
    with pytest.raises(AssertionError, match="usage_events|unpriced_usage_events|return value"):
        _run_differential_sequence(tmp_path, seed=1, num_ops=35)


def test_teeth_touched_models_passed_as_empty(tmp_path: Path, monkeypatch) -> None:
    """Mutation (5): persist_rows passes touched_models=set() to resolve_pricing_gaps."""
    real_resolve = common.resolve_pricing_gaps

    def _mutated_resolve(
        connection,
        pricing,
        *,
        snapshot=None,
        touched_models=None,
        touched_raw_ids=None,
    ):
        if touched_models is not None:
            touched_models = set()
        return real_resolve(
            connection,
            pricing,
            snapshot=snapshot,
            touched_models=touched_models,
            touched_raw_ids=touched_raw_ids,
        )

    monkeypatch.setattr(common, "resolve_pricing_gaps", _mutated_resolve)
    with pytest.raises(AssertionError, match="pricing_gaps"):
        _run_differential_sequence(tmp_path, seed=1, num_ops=35)
