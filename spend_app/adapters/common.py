from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable

from spend_app import db_lifecycle
from spend_app.db import (
    EXACT_USAGE_SOURCES,
    ProviderCostBucket,
    UnpricedUsageEvent,
    UsageEvent,
    connect,
    initialize,
    record_coverage_gap,
    record_pricing_gap,
    sync_model_prices,
    upsert_cost_bucket,
    upsert_usage_event,
    upsert_unpriced_event,
    utc_now,
)
from spend_app.ingest import IngestRun
from spend_app.organization import (
    ORGANIZATION_SOURCES,
    admin_event_metadata,
    admin_pricing_args,
    admin_row_pricing_args,
)
from spend_app.redact import redact
from spend_app.pricing import Price, PricingEngine, UncertainAggregatePriceError, UnpricedModelError
from spend_app.timeutil import iso_utc

HEALTHY_INGEST_STATUSES = frozenset({"success", "partial"})
INCOMPLETE_TELEMETRY_ISSUE = (
    "Token components are incomplete; cache rate is unavailable for this event."
)
UNKNOWN_REQUEST_TIER_ISSUE = "Reporting bucket does not determine a request pricing tier."


def stable_id(prefix: str, *parts: object) -> str:
    canonical = json.dumps(parts, separators=(",", ":"), sort_keys=True, default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{prefix}:{digest}"


@dataclass(frozen=True)
class UsageRow:
    source: str
    tool_key: str
    model_key: str
    occurred_at: datetime
    session_id: str | None
    project: str | None
    input_tokens: int
    cached_input_tokens: int
    cache_write_tokens: int
    cache_write_1h_tokens: int
    output_tokens: int
    reasoning_tokens: int | None
    cost_usd: float | None
    raw_id: str
    unclassified_tokens: int = 0
    telemetry_complete: bool = True
    admin_request_count: int | None = None
    admin_context_window: str | None = None
    organization_scope: str | None = None
    grok_turn_elapsed_ms: int | None = None


@dataclass(frozen=True)
class CostRow:
    source: str
    starting_at: datetime
    ending_at: datetime
    project_id: str | None
    line_item: str | None
    model_key: str | None
    cost_usd: float
    raw_id: str
    organization_scope: str | None = None


def public_error(exc: BaseException) -> str:
    """Return a fixed diagnostic sentence by default, or redacted raw text when debugging."""

    if os.environ.get("BURNRATE_DEBUG_ERRORS") == "1":
        return redact(str(exc), 1000)
    if isinstance(exc, PermissionError):
        return "Permission denied reading the connected source. Recheck access."
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in {401, 403}:
        return "Connected provider rejected the credential or its read scope."
    if status == 429:
        return "Connected provider rate limited collection. Wait for the normal retry cadence."
    return "Connected source could not be imported. Recheck its location, schema or provider access."


def event_is_exact(source: str, price: Price) -> bool:
    """Invoice-exact only when both the source and the YAML card are exact."""
    return source in EXACT_USAGE_SOURCES and price.is_exact


def skipped_result(*, database_path: Path, source: str, reason: str) -> dict:
    return _terminal_result(
        database_path=database_path, source=source, status="skipped", reason=reason
    )


def failed_result(*, database_path: Path, source: str, reason: str) -> dict:
    return _terminal_result(
        database_path=database_path, source=source, status="failed", reason=reason
    )


def _terminal_result(*, database_path: Path, source: str, status: str, reason: str) -> dict:
    initialize(database_path)
    with connect(database_path) as connection:
        run = IngestRun.start(connection, source)
        run.finish(status=status, error=reason)
    return {
        "source": source,
        "eventsSeen": 0,
        "eventsWritten": 0,
        "costBucketsSeen": 0,
        "costBucketsWritten": 0,
        "unpricedEventsWritten": 0,
        "coverageGapsWritten": 0,
        "unpricedModels": [],
        "quarantined": 0,
        "status": status,
        "reason": reason,
    }


def _parse_occurred(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _unpriced_from_row(row: UsageRow) -> UnpricedUsageEvent:
    return UnpricedUsageEvent(
        source=row.source,
        tool_key=row.tool_key,
        model_key=row.model_key,
        occurred_at=iso_utc(row.occurred_at),
        session_id=row.session_id,
        project=row.project,
        input_tokens=row.input_tokens,
        cached_input_tokens=row.cached_input_tokens,
        cache_write_tokens=row.cache_write_tokens,
        cache_write_1h_tokens=row.cache_write_1h_tokens,
        output_tokens=row.output_tokens,
        reasoning_tokens=row.reasoning_tokens,
        unclassified_tokens=row.unclassified_tokens,
        telemetry_complete=row.telemetry_complete,
        grok_turn_elapsed_ms=row.grok_turn_elapsed_ms,
        cost_usd=row.cost_usd,
        raw_id=row.raw_id,
        ingested_at=utc_now(),
        admin_request_count=row.admin_request_count,
        admin_context_window=row.admin_context_window,
        organization_scope=row.organization_scope,
    )


def promote_priced_unpriced_events(
    connection,
    pricing: PricingEngine,
    *,
    only_pending: bool = False,
    gap_models: set[str] | None = None,
) -> int:
    """Move unpriced rows that a price card now covers into ``usage_events``.

    ``only_pending`` is for a caller that holds the write lock for the whole
    sweep (``persist_rows``). While the stored pricing digest still matches, the
    only rows that can have become promotable are those written to
    ``unpriced_usage_events`` since the last sweep, which the table's triggers
    list in ``unpriced_pending``. Any other state (first sweep, new prices, an
    older database) scans everything, as every sweep once did. ``gap_models``
    collects the models whose gap events a promotion deleted.
    """
    if not only_pending:
        return _promote_scan(connection, pricing, pending_only=False, gap_models=gap_models)
    digest = _promotion_digest(pricing)
    try:
        state = _read_sweep_state(connection, PROMOTE_STATE_KEY)
        incremental = digest is not None and state == [digest]
        promoted = _promote_scan(connection, pricing, pending_only=incremental, gap_models=gap_models)
        if digest is not None:
            connection.execute("DELETE FROM unpriced_pending")
            _write_sweep_state(connection, PROMOTE_STATE_KEY, [digest])
        return promoted
    except sqlite3.OperationalError as exc:
        if "unpriced_pending" not in str(exc) and "app_meta" not in str(exc):
            raise
        # No pending table (a connection that skipped initialize): scan everything.
        return _promote_scan(connection, pricing, pending_only=False, gap_models=gap_models)


def _promotion_digest(pricing) -> str | None:
    from spend_app.pricing import pricing_digest

    prices = getattr(pricing, "prices", None)
    if not isinstance(prices, tuple) or not prices or not isinstance(getattr(pricing, "_index", None), dict):
        return None
    return pricing_digest(pricing)


def _promote_scan(
    connection, pricing: PricingEngine, *, pending_only: bool, gap_models: set[str] | None = None
) -> int:
    promoted = 0
    pending_sql = " AND id IN (SELECT uid FROM unpriced_pending)" if pending_only else ""
    earliest: dict[str, datetime] = {}
    indexed_models = getattr(pricing, "_index", None)
    if isinstance(indexed_models, dict) and indexed_models:
        distinct_models = [
            row[0]
            for row in connection.execute(
                "SELECT DISTINCT model_key FROM unpriced_usage_events WHERE telemetry_complete != 0"
                + pending_sql
            ).fetchall()
        ]
        promotable_models = [m for m in distinct_models if m in indexed_models]
        if not promotable_models:
            return 0
        # PricingEngine.resolve() needs a card with effective_from <= occurred_at, so a row dated
        # before the earliest card for its model can never be priced. Most unpriced rows stay
        # unpriced for exactly that reason, and every collection pass used to re-price them all.
        # They are now skipped before any pricing work; every other row is tried as before.
        for model in promotable_models:
            starts = [getattr(price, "effective_from", None) for price in indexed_models[model]]
            if starts and all(isinstance(start, datetime) for start in starts):
                earliest[model] = min(starts)
        floor_sql, floor_args = "", []
        if len(earliest) == len(promotable_models):
            # Narrow the read too. Two days of slack keeps any row whose stored epoch and
            # parsed time could disagree; the exact check below decides. A card dated within two
            # days of the calendar's start has no floor to subtract from, so nothing is narrowed.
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
        # rowid order is the order the unfiltered scan always produced, so rows are promoted,
        # and usage_events ids assigned, exactly as before.
        rows = connection.execute(
            f"SELECT * FROM unpriced_usage_events WHERE telemetry_complete != 0 "
            f"AND model_key IN ({placeholders}){floor_sql}{pending_sql} ORDER BY rowid",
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
        if gap_models is not None:
            gap_models.update(
                m[0]
                for m in connection.execute(
                    "SELECT model_key FROM pricing_gap_events WHERE raw_id=?", (row["raw_id"],)
                )
            )
        connection.execute("DELETE FROM pricing_gap_events WHERE raw_id=?", (row["raw_id"],))
        if written:
            promoted += 1
    return promoted


GAP_STATE_KEY = "sweep.gaps.v1"
PROMOTE_STATE_KEY = "sweep.promote.v1"


def _read_sweep_state(connection, key: str) -> list[str] | None:
    """The fields stored by ``_write_sweep_state``, or None when absent or from another build.

    A plain ``|`` list, not JSON: this runs on every collection pass.
    """
    from spend_app import __version__
    from spend_app.db import SCHEMA_VERSION

    row = connection.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone()
    if row is None or not isinstance(row[0], str):
        return None
    fields = row[0].split("|")
    if len(fields) < 2 or fields[0] != str(SCHEMA_VERSION) or fields[1] != __version__:
        return None
    return fields[2:]


def _write_sweep_state(connection, key: str, fields: list) -> None:
    from spend_app import __version__
    from spend_app.db import SCHEMA_VERSION

    value = "|".join([str(SCHEMA_VERSION), __version__, *("-" if f is None else str(f) for f in fields)])
    connection.execute(
        "INSERT INTO app_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def _parse_gap_state(fields: list[str] | None) -> tuple[int, list] | None:
    """(usage_events sequence, gap-table snapshot) from stored fields; None if unusable."""
    if fields is None or len(fields) != 5:
        return None
    try:
        return int(fields[0]), [None if f == "-" else int(f) for f in fields[1:]]
    except ValueError:
        return None


def pricing_gap_snapshot(connection) -> list | None:
    """What the gap tables look like now, to tell a later sweep that someone else changed them.

    Read once the write lock is held and before this call's own gap inserts.
    """
    try:
        events = connection.execute(
            "SELECT count(*), min(rowid), max(rowid) FROM pricing_gap_events"
        ).fetchone()
        gaps = connection.execute("SELECT count(*) FROM pricing_gaps").fetchone()
        return [events[0], events[1], events[2], gaps[0]]
    except sqlite3.OperationalError:
        return None


def _usage_sequence(connection) -> int:
    row = connection.execute("SELECT seq FROM sqlite_sequence WHERE name='usage_events'").fetchone()
    return int(row[0]) if row else 0


def resolve_pricing_gaps(
    connection,
    pricing: PricingEngine,
    *,
    snapshot: list | None = None,
    touched_models: set[str] | None = None,
    touched_raw_ids: set[str] | None = None,
) -> None:
    """Keep ``pricing_gap_events`` and the ``pricing_gaps`` summary exact.

    A price is not resolution. A gap event is cleared only after its raw_id has
    been staged into ``usage_events``; unstaged historical observations stay.

    Without ``snapshot`` every gap event is checked against ``usage_events``.
    With the snapshot ``persist_rows`` took when it got the write lock, only
    rows staged since the last sweep are checked (``usage_events.id`` only
    grows: it is AUTOINCREMENT and no writer sets it), and only the models
    whose events changed are summarised again. If the stored sweep state is
    missing, from another build, or the gap tables differ from the snapshot
    (a repair or another writer changed them), everything is redone.
    """
    del pricing
    state = None
    if snapshot is not None:
        try:
            state = _parse_gap_state(_read_sweep_state(connection, GAP_STATE_KEY))
            sequence = _usage_sequence(connection)
        except sqlite3.OperationalError:
            state = None
        if state is not None and (state[1] != snapshot or state[0] > sequence):
            state = None
    if state is None:
        affected = None
        connection.execute(
            """
            DELETE FROM pricing_gap_events
            WHERE EXISTS (
                SELECT 1 FROM usage_events WHERE usage_events.raw_id = pricing_gap_events.raw_id
            )
            """
        )
    else:
        affected = {str(model) for model in (touched_models or ())}
        watermark = state[0]
        staged = "raw_id IN (SELECT raw_id FROM usage_events WHERE id > ?)"
        affected.update(
            row[0]
            for row in connection.execute(
                f"SELECT DISTINCT model_key FROM pricing_gap_events WHERE {staged}", (watermark,)
            )
        )
        connection.execute(f"DELETE FROM pricing_gap_events WHERE {staged}", (watermark,))
        recorded = sorted(touched_raw_ids or ())
        for index in range(0, len(recorded), 500):
            chunk = recorded[index : index + 500]
            marks = ",".join("?" for _ in chunk)
            twin = (
                f"raw_id IN ({marks}) AND EXISTS "
                "(SELECT 1 FROM usage_events WHERE usage_events.raw_id = pricing_gap_events.raw_id)"
            )
            affected.update(
                row[0]
                for row in connection.execute(f"SELECT DISTINCT model_key FROM pricing_gap_events WHERE {twin}", chunk)
            )
            connection.execute(f"DELETE FROM pricing_gap_events WHERE {twin}", chunk)
    scope, scope_args = "", ()
    if affected is not None:
        if not affected:
            _store_gap_state(connection, snapshot is not None)
            return
        marks = ",".join("?" for _ in affected)
        scope, scope_args = f"WHERE model_key IN ({marks}) ", tuple(sorted(affected))
    remaining = connection.execute(
        f"""
        SELECT model_key, source,
               MIN(occurred_at) AS first_seen_at,
               MAX(occurred_at) AS last_seen_at,
               COUNT(*) AS occurrences,
               MIN(raw_id) AS sample_raw_id
        FROM pricing_gap_events
        {scope}GROUP BY model_key
        """,
        scope_args,
    ).fetchall()
    keep = {row["model_key"] for row in remaining}
    if affected is None:
        if keep:
            placeholders = ",".join("?" for _ in keep)
            connection.execute(
                f"DELETE FROM pricing_gaps WHERE model_key NOT IN ({placeholders})",
                tuple(keep),
            )
        else:
            connection.execute("DELETE FROM pricing_gaps")
    else:
        for model in sorted(affected - keep):
            connection.execute("DELETE FROM pricing_gaps WHERE model_key=?", (model,))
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
    _store_gap_state(connection, snapshot is not None)


def _store_gap_state(connection, enabled: bool) -> None:
    if not enabled:
        return
    try:
        _write_sweep_state(
            connection,
            GAP_STATE_KEY,
            [_usage_sequence(connection), *(pricing_gap_snapshot(connection) or [None] * 4)],
        )
    except sqlite3.OperationalError:
        pass


def _preserve_existing_tool_keys(
    connection: sqlite3.Connection, usage_rows: tuple[UsageRow, ...]
) -> tuple[UsageRow, ...]:
    """Preserve the stored ``tool_key`` when updating pre-existing events."""
    raw_ids_by_source: dict[str, list[str]] = {}
    for row in usage_rows:
        raw_ids_by_source.setdefault(row.source, []).append(row.raw_id)
    existing_tools: dict[tuple[str, str], str] = {}
    for row_source, raw_ids in raw_ids_by_source.items():
        for index in range(0, len(raw_ids), 500):
            chunk = raw_ids[index : index + 500]
            marks = ",".join("?" for _ in chunk)
            for table in ("usage_events", "unpriced_usage_events"):
                for raw_id, tool_key in connection.execute(
                    f"SELECT raw_id, tool_key FROM {table} WHERE source = ? AND raw_id IN ({marks})",
                    (row_source, *chunk),
                ):
                    existing_tools.setdefault((row_source, raw_id), tool_key)
    return tuple(
        replace(row, tool_key=existing_tools[(row.source, row.raw_id)])
        if (row.source, row.raw_id) in existing_tools
        and existing_tools[(row.source, row.raw_id)] != row.tool_key
        else row
        for row in usage_rows
    )

def persist_rows(
    *,
    database_path: Path,
    pricing: PricingEngine,
    source: str,
    usage_rows: Iterable[UsageRow],
    cost_rows: Iterable[CostRow] = (),
    finalize: "Callable[[sqlite3.Connection], None] | None" = None,
    prepare: "Callable[[sqlite3.Connection, tuple], Iterable[UsageRow]] | None" = None,
    issues: Iterable[str] = (),
) -> dict:
    """Persist one ingest cycle atomically, including the run health record.

    ``finalize`` (used by cumulative-session adapters) runs inside the same
    transaction after the rows are written, so derived state — such as a
    delta baseline — can never commit without its rows or vice versa.
    """
    initialize(database_path)
    db_lifecycle.require_writable(database_path)
    usage_rows = tuple(usage_rows)
    observed_rows = len(usage_rows)
    cost_rows = tuple(cost_rows)
    unpriced: set[str] = set()
    unpriced_written = 0
    coverage_written = 0
    cost_buckets_written = 0
    quarantined = 0
    unknown_request_tier = False
    status = "success"
    with connect(database_path) as connection:
        # The default 2 MB page cache cannot hold the index pages a batch touches in a big history.
        connection.execute("PRAGMA cache_size=-65536")
        sync_model_prices(connection, pricing)
        run = IngestRun.start(connection, source)
        # The write lock is held now: what the gap tables hold here is what this call starts from.
        gap_snapshot = pricing_gap_snapshot(connection)
        gap_models: set[str] = set()
        gap_raw_ids: set[str] = set()
        try:
            if prepare is not None:
                usage_rows = tuple(prepare(connection, usage_rows))
            from spend_app.db import PRESERVE_EXISTING_TOOL_KEYS, TOOL_KEY_OVERRIDES
            overrides = TOOL_KEY_OVERRIDES.get()
            if overrides:
                usage_rows = tuple(replace(row, tool_key=overrides.get(row.tool_key, row.tool_key)) for row in usage_rows)
            if PRESERVE_EXISTING_TOOL_KEYS.get() and usage_rows:
                usage_rows = _preserve_existing_tool_keys(connection, usage_rows)
            issues = tuple(issues)
            for row in usage_rows:
                if not row.telemetry_complete:
                    try:
                        pricing.resolve(row.model_key, row.occurred_at)
                    except UnpricedModelError:
                        unpriced.add(row.model_key)
                        record_pricing_gap(
                            connection,
                            model_key=row.model_key,
                            source=source,
                            occurred_at=iso_utc(row.occurred_at),
                            raw_id=row.raw_id,
                        )
                        gap_models.add(row.model_key)
                        gap_raw_ids.add(row.raw_id)
                        if upsert_unpriced_event(connection, _unpriced_from_row(row)):
                            unpriced_written += 1
                        record_coverage_gap(
                            connection,
                            raw_id=row.raw_id,
                            source=row.source,
                            tool_key=row.tool_key,
                            model_key=row.model_key,
                            occurred_at=iso_utc(row.occurred_at),
                            issue=INCOMPLETE_TELEMETRY_ISSUE,
                        )
                        continue
                    # Priced but unclassifiable: never invent a $0 computed cost.
                    if upsert_unpriced_event(connection, _unpriced_from_row(row)):
                        coverage_written += 1
                    record_coverage_gap(
                        connection,
                        raw_id=row.raw_id,
                        source=row.source,
                        tool_key=row.tool_key,
                        model_key=row.model_key,
                        occurred_at=iso_utc(row.occurred_at),
                        issue=INCOMPLETE_TELEMETRY_ISSUE,
                    )
                    continue
                try:
                    computed = pricing.compute(
                        model_key=row.model_key,
                        occurred_at=row.occurred_at,
                        input_tokens=row.input_tokens,
                        cached_input_tokens=row.cached_input_tokens,
                        cache_write_tokens=row.cache_write_tokens,
                        cache_write_1h_tokens=row.cache_write_1h_tokens,
                        output_tokens=row.output_tokens,
                        **admin_pricing_args(row.source, row.admin_request_count),
                    )
                    price = pricing.resolve(row.model_key, row.occurred_at)
                except UncertainAggregatePriceError:
                    unknown_request_tier = True
                    if upsert_unpriced_event(connection, _unpriced_from_row(row)):
                        coverage_written += 1
                    record_coverage_gap(
                        connection,
                        raw_id=row.raw_id,
                        source=row.source,
                        tool_key=row.tool_key,
                        model_key=row.model_key,
                        occurred_at=iso_utc(row.occurred_at),
                        issue=UNKNOWN_REQUEST_TIER_ISSUE,
                    )
                    continue
                except UnpricedModelError:
                    unpriced.add(row.model_key)
                    record_pricing_gap(
                        connection,
                        model_key=row.model_key,
                        source=source,
                        occurred_at=iso_utc(row.occurred_at),
                        raw_id=row.raw_id,
                    )
                    gap_models.add(row.model_key)
                    gap_raw_ids.add(row.raw_id)
                    if upsert_unpriced_event(connection, _unpriced_from_row(row)):
                        unpriced_written += 1
                    continue
                except ValueError as exc:
                    quarantined += 1
                    record_coverage_gap(
                        connection,
                        raw_id=row.raw_id,
                        source=row.source,
                        tool_key=row.tool_key,
                        model_key=row.model_key,
                        occurred_at=iso_utc(row.occurred_at),
                        issue=str(exc),
                    )
                    continue
                if upsert_usage_event(
                    connection,
                    UsageEvent(
                        source=row.source,
                        tool_key=row.tool_key,
                        model_key=row.model_key,
                        occurred_at=iso_utc(row.occurred_at),
                        session_id=row.session_id,
                        project=row.project,
                        input_tokens=row.input_tokens,
                        cached_input_tokens=row.cached_input_tokens,
                        cache_write_tokens=row.cache_write_tokens,
                        cache_write_1h_tokens=row.cache_write_1h_tokens,
                        output_tokens=row.output_tokens,
                        reasoning_tokens=row.reasoning_tokens,
                        cost_usd=row.cost_usd,
                        computed_cost_usd=float(computed),
                        raw_id=row.raw_id,
                        ingested_at=utc_now(),
                        is_exact=event_is_exact(row.source, price),
                        admin_request_count=row.admin_request_count,
                        admin_context_window=row.admin_context_window,
                        organization_scope=row.organization_scope,
                        grok_turn_elapsed_ms=row.grok_turn_elapsed_ms,
                    ),
                ):
                    run.events_written += 1
                if row.source in ORGANIZATION_SOURCES:
                    connection.execute(
                        "DELETE FROM coverage_gap_events WHERE raw_id=? AND issue=?",
                        (row.raw_id, UNKNOWN_REQUEST_TIER_ISSUE),
                    )
            for row in cost_rows:
                if upsert_cost_bucket(
                    connection,
                    ProviderCostBucket(
                        source=row.source,
                        starting_at=iso_utc(row.starting_at),
                        ending_at=iso_utc(row.ending_at),
                        project_id=row.project_id,
                        line_item=row.line_item,
                        model_key=row.model_key,
                        cost_usd=row.cost_usd,
                        raw_id=row.raw_id,
                        ingested_at=utc_now(),
                        organization_scope=row.organization_scope,
                    ),
                ):
                    cost_buckets_written += 1
            promoted = promote_priced_unpriced_events(
                connection, pricing, only_pending=True, gap_models=gap_models
            )
            run.events_written += promoted
            resolve_pricing_gaps(
                connection,
                pricing,
                snapshot=gap_snapshot,
                touched_models=gap_models,
                touched_raw_ids=gap_raw_ids,
            )
            if finalize is not None:
                finalize(connection)
            error = f"Unpriced models: {', '.join(sorted(unpriced))}" if unpriced else None
            if quarantined and error is None:
                error = f"Quarantined malformed rows: {quarantined}"
            elif quarantined:
                error = f"{error}; quarantined malformed rows: {quarantined}"
            if unknown_request_tier:
                issues = (*issues, UNKNOWN_REQUEST_TIER_ISSUE)
            if issues:
                error = (error + "; " if error else "") + ", ".join(sorted(set(issues)))
            status = "partial" if unpriced or quarantined or issues else "success"
            run.finish(status=status, error=error)
        except Exception as exc:
            run.finish(status="failed", error=public_error(exc))
            raise
    return {
        "source": source,
        "eventsSeen": observed_rows,
        "eventsAccepted": max(0, len(usage_rows) - quarantined),
        "eventsWritten": run.events_written,
        "unpricedEventsWritten": unpriced_written,
        "coverageGapsWritten": coverage_written,
        "costBucketsSeen": len(cost_rows),
        "costBucketsWritten": cost_buckets_written,
        "unpricedModels": sorted(unpriced),
        "quarantined": quarantined,
        "status": status,
        "issues": sorted(set(issues)),
    }
