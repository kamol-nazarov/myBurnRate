from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable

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
from spend_app.pricing import (
    Price,
    PricingEngine,
    UncertainAggregatePriceError,
    UnpricedModelError,
    snapshot_pricing,
)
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
    credit_usage: str | None = None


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
        telemetry_complete=row.telemetry_complete and not row.unclassified_tokens,
        grok_turn_elapsed_ms=row.grok_turn_elapsed_ms,
        credit_usage=row.credit_usage,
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
) -> int:
    """Move unpriced rows that a price card now covers into ``usage_events``.

    ``only_pending`` is for a caller that holds the write lock for the whole sweep
    (``persist_rows``). While the stored state still names this pricing digest and the same
    tracking objects (the table that lists every unpriced row written since the last sweep, and
    its triggers, with the identity they had then), the only rows that can have become promotable
    are the listed ones. Anything else (first sweep, new prices, a missing, recreated or edited
    trigger, a database without the objects) scans everything, as every sweep once did.
    The digest recorded with the scan is that of the engine the scan used, never a caller's.
    """
    # A direct caller may hold the live, replaceable engine: pin it here so the digest and the scan
    # are of one calendar (a view of an already pinned engine is itself).
    pricing = snapshot_pricing(pricing)
    if not only_pending:
        return _promote_scan(connection, pricing, pending_only=False)
    digest = _promotion_digest(pricing)
    token = _tracking_token(connection)
    if digest is None or token is None:
        return _promote_scan(connection, pricing, pending_only=False)
    state = _read_sweep_state(connection, PROMOTE_STATE_KEY)
    deferred = []
    promoted = _promote_scan(connection, pricing, pending_only=state == [digest, token], deferred=deferred)
    connection.execute("DELETE FROM unpriced_pending")
    if deferred:
        # The priced copy may be withdrawn without a change to the staged
        # copy. Keep just those older candidates eligible for the next sweep.
        connection.executemany("INSERT INTO unpriced_pending(uid) VALUES(?)", deferred)
    _write_sweep_state(connection, PROMOTE_STATE_KEY, [digest, token])
    return promoted


def _promotion_digest(pricing) -> str | None:
    from spend_app.pricing import pricing_digest

    prices = getattr(pricing, "prices", None)
    if not isinstance(prices, tuple) or not prices or not isinstance(getattr(pricing, "_index", None), dict):
        return None
    return pricing_digest(pricing)


def _tracking_token(connection) -> str | None:
    """Identity of the tracking objects, repairing them first when they are missing or edited.

    A repair runs in the caller's transaction and drops both stored sweep states, so the sweeps
    that follow scan everything. None when the connection has no such tables at all.
    """
    from spend_app.db import _sweep_tracking_token, ensure_sweep_tracking

    try:
        token = _sweep_tracking_token(connection)
        if token is None:
            if ensure_sweep_tracking(connection):
                token = _sweep_tracking_token(connection)
                # the repair dropped the stored states; the caller reads them after this
        return token
    except sqlite3.Error:
        return None


_PROMOTION_PAGE_SIZE = 256


def _promotion_rows(connection, models, pending_only):
    """Read stable pages in id order inside the writer's transaction.

    Promoting deletes the staged row and its pending marker. Finish each
    SELECT before writing, and advance by id so deletes cannot skip rows.
    A standalone read without a pinned transaction keeps its single snapshot.
    """
    if pending_only:
        # Walk only the remaining marked ids. Both join columns are integer
        # primary keys, so sparse updates need no history scan or sort.
        query = ("SELECT e.* FROM unpriced_pending AS p CROSS JOIN unpriced_usage_events AS e "
                 "ON e.id = p.uid WHERE e.telemetry_complete != 0")
        key = "p.uid"
    else:
        query = "SELECT * FROM unpriced_usage_events WHERE telemetry_complete != 0"
        key = "rowid"
    if models:
        query += " AND model_key IN (" + ",".join("?" for _ in models) + ")"
    if not connection.in_transaction:
        yield from connection.execute(query + f" ORDER BY {key}", models).fetchall()
        return
    last = None
    while True:
        sql, args = query, models
        if last is not None:
            sql += f" AND {key} > ?"
            args = (*models, last)
        page = connection.execute(
            sql + f" ORDER BY {key} LIMIT ?", (*args, _PROMOTION_PAGE_SIZE)
        ).fetchall()
        if not page:
            return
        last = page[-1]["id"]
        yield from page
        if len(page) < _PROMOTION_PAGE_SIZE:
            return
        del page


def _promote_scan(connection, pricing: PricingEngine, *, pending_only: bool, deferred=None) -> int:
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
        # No SQL narrowing by stored epoch: every complete row of a priced model is tried and the
        # exact per-row check below decides, as 7c90b0d does. (A floor derived from stored epochs
        # skips a row whose epoch is off, which no price rule justifies.)
        rows = _promotion_rows(connection, promotable_models, pending_only)
    else:
        rows = _promotion_rows(connection, (), False)
    for row in rows:
        # Older stores may have marked a row complete despite a residual
        # count. The priced table cannot retain that measurement.
        if not row["telemetry_complete"] or row["unclassified_tokens"]:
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
        # An identical legacy twin can be repriced and folded as before.
        # Conflicting observations must keep the priced evidence, including
        # reported charges, credit readings, scope and token components.
        prior = connection.execute("SELECT * FROM usage_events WHERE raw_id=?", (row["raw_id"],)).fetchone()
        if prior is not None and any(
            prior[col] != row[col] for col in prior.keys()
            if col not in {"id", "ingested_at", "computed_cost_usd", "is_exact", "occurred_epoch_us"}
        ):
            if deferred is not None:
                deferred.append((row["id"],))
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
                credit_usage=row["credit_usage"],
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

    value = "|".join([str(SCHEMA_VERSION), __version__, *map(str, fields)])
    connection.execute(
        "INSERT INTO app_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def resolve_pricing_gaps(connection, pricing: PricingEngine, *, tracked: bool = False) -> None:
    """Keep ``pricing_gap_events`` and the ``pricing_gaps`` summary exact.

    Contract of the tracked sweep: it covers every product writer and ordinary DML by natural key
    (``raw_id`` for events, ``model_key`` for summaries), including REPLACE and conflicting UPDATEs.
    It does not cover a direct write that assigns the hidden ``rowid`` of either table (that could
    displace a row without any trigger running); no product code does, and a best-effort static test (not a SQL parser) watches for it.
    The displaced row's DELETE trigger does not run on a REPLACE (other triggers do). Dead ids in
    ``unpriced_pending`` after an implicit REPLACE or a rekey are storage only: the next successful
    tracked sweep clears them.

    A price is not resolution. A gap event is cleared only after its raw_id has been staged into
    ``usage_events``; unstaged historical observations stay.

    Without ``tracked`` every gap event is checked against ``usage_events``. A caller that holds
    the write lock for the whole sweep (``persist_rows``) passes ``tracked``: triggers have listed
    every model whose gap events, summary row, or staged twin changed since the last sweep
    (``pricing_gap_dirty``), whoever wrote them, so only those models are cleared and summarised
    again. The stored state names the tracking objects as they were then; if they are missing,
    recreated or edited, everything is redone. Marks written after this sweep (by a finalize
    callback, or by another writer once this transaction ends) stay for the next one.
    """
    del pricing
    token = _tracking_token(connection) if tracked else None
    state = _read_sweep_state(connection, GAP_STATE_KEY) if token is not None else None
    if token is None or state != [token]:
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
        affected = sorted(row[0] for row in connection.execute("SELECT model_key FROM pricing_gap_dirty"))
        for index in range(0, len(affected), 500):
            chunk = affected[index : index + 500]
            marks = ",".join("?" for _ in chunk)
            connection.execute(
                f"""
                DELETE FROM pricing_gap_events
                WHERE model_key IN ({marks}) AND EXISTS (
                    SELECT 1 FROM usage_events WHERE usage_events.raw_id = pricing_gap_events.raw_id
                )
                """,
                chunk,
            )
    if affected is None:
        _summarise_gap_models(connection, None)
    else:
        for index in range(0, len(affected), 500):  # a long dirty list must not need that many binds at once
            _summarise_gap_models(connection, affected[index : index + 500])
    if token is not None:
        # This sweep's own writes marked their models too; they are done. Writers are serialised
        # by SQLite and this transaction holds the write lock, so no other mark can be dropped.
        connection.execute("DELETE FROM pricing_gap_dirty")
        _write_sweep_state(connection, GAP_STATE_KEY, [token])


def _summarise_gap_models(connection, models: list[str] | None) -> None:
    """Rebuild the ``pricing_gaps`` rows of ``models`` from their events (all of them when None)."""
    scope, scope_args = "", ()
    if models is not None:
        scope, scope_args = f"WHERE model_key IN ({','.join('?' for _ in models)}) ", tuple(models)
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
    if models is None:
        if keep:
            placeholders = ",".join("?" for _ in keep)
            connection.execute(
                f"DELETE FROM pricing_gaps WHERE model_key NOT IN ({placeholders})",
                tuple(keep),
            )
        else:
            connection.execute("DELETE FROM pricing_gaps")
    else:
        for model in sorted(set(models) - keep):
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

def _usage_mark(connection: sqlite3.Connection) -> int:
    return connection.execute("SELECT COALESCE(MAX(seq),0) FROM usage_changes").fetchone()[0]


def _usage_delta(connection: sqlite3.Connection, start: int, end: int, *, resumed: int | None) -> int:
    """Count local identities changed in this batch, including corrections and deletions.

    The run insert holds the SQLite writer lock, so both journal ranges belong to
    this transaction. A move between tables is one identity. Exclude the global
    price sweep, then include any adapter-specific repairs made by finalize.
    """
    if resumed is None:
        if start == end:
            return 0
        return connection.execute(
            "SELECT COUNT(DISTINCT raw_id) FROM usage_changes WHERE seq>? AND seq<=?",
            (start, end),
        ).fetchone()[0]
    return connection.execute(
        "SELECT COUNT(*) FROM (SELECT raw_id FROM usage_changes WHERE seq>? AND seq<=? "
        "UNION SELECT raw_id FROM usage_changes WHERE seq>?)",
        (start, end, resumed),
    ).fetchone()[0]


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
    # One immutable pricing snapshot for the whole call (a refresh may replace the live engine at any
    # moment): rows are priced, and promotion scans and is certified, under the same calendar.
    pricing = snapshot_pricing(pricing)
    usage_rows = tuple(usage_rows)
    observed_rows = len(usage_rows)
    cost_rows = tuple(cost_rows)
    unpriced: set[str] = set()
    priced_written = 0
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
        try:
            start = _usage_mark(connection)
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
                if not row.telemetry_complete or row.unclassified_tokens:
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
                        credit_usage=row.credit_usage,
                    ),
                ):
                    priced_written += 1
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
            end = _usage_mark(connection)
            promoted = promote_priced_unpriced_events(connection, pricing, only_pending=True)
            resolve_pricing_gaps(connection, pricing, tracked=True)
            resumed = None
            if finalize is not None:
                resumed = _usage_mark(connection)
                finalize(connection)
                if resumed == _usage_mark(connection):
                    resumed = None
            run.events_written = priced_written + promoted
            run.usage_rows_changed = _usage_delta(connection, start, end, resumed=resumed)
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
        # Preserve the original insertion counter and separate the work
        # performed by this adapter from the database-wide price sweep.
        "eventsWritten": run.events_written,
        "usageRowsChanged": run.usage_rows_changed,
        "repricedEvents": promoted,
        "unpricedEventsWritten": unpriced_written,
        "coverageGapsWritten": coverage_written,
        "costBucketsSeen": len(cost_rows),
        "costBucketsWritten": cost_buckets_written,
        "unpricedModels": sorted(unpriced),
        "quarantined": quarantined,
        "status": status,
        "issues": sorted(set(issues)),
    }
