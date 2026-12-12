"""Source and model counts shared by diagnostics, pricing coverage and health."""

from __future__ import annotations

import sqlite3
from bisect import bisect_right
from typing import NamedTuple

from spend_app.db import has_usage_cache_revisions
from spend_app.timeutil import from_epoch_micros
from spend_app.usage_rollup import HOUR_US, segments


class Observation(NamedTuple):
    start_us: int
    staged: bool
    source: str
    tool: str
    model: str
    complete: int
    events: int
    tokens: int
    missing_cost: int
    last_seen: str


_TABLES = ("usage_events", "unpriced_usage_events")


def _columns(table):
    staged = table == "unpriced_usage_events"
    complete = "telemetry_complete AND unclassified_tokens=0" if staged else "1"
    missing = "cost_usd IS NULL" if staged else "0"
    unknown = "+unclassified_tokens" if staged else ""
    tokens = (
        "MAX(COALESCE(input_tokens,0),COALESCE(cached_input_tokens,0))"
        f"+COALESCE(cache_write_tokens,0)+COALESCE(output_tokens,0){unknown}"
    )
    visible = (
        " AND NOT EXISTS (SELECT 1 FROM usage_events p WHERE p.raw_id=e.raw_id)"
        if staged
        else ""
    )
    return staged, complete, tokens, missing, visible


def _read(connection, lo, hi):
    rows = []
    for table in _TABLES:
        staged, complete, tokens, missing, visible = _columns(table)
        rows.extend(
            Observation(lo, staged, *row)
            for row in connection.execute(
                f"SELECT source, tool_key, model_key, {complete}, COUNT(*), "
                f"SUM({tokens}), SUM({missing}), MAX(occurred_at) FROM {table} e "
                f"WHERE occurred_epoch_us>=? AND occurred_epoch_us<?{visible} GROUP BY 1,2,3,4",
                (lo, hi),
            )
        )
    return tuple(rows)


def _read_history(connection, keys, budget):
    """Build a cold inventory in storage order, retaining only grouped counts.

    Reading scattered history via the time index can require a random page
    read for each row. For a fully cold cache, scan each table once. Stop
    grouping and fall back to indexed slices on very high cardinality.
    """
    starts = [key[1] for key in keys]
    output = {}
    for table in _TABLES:
        staged, complete, tokens, missing, visible = _columns(table)
        groups = {}
        cursor = connection.cursor()
        cursor.row_factory = None
        try:
            cursor.execute(
                f"SELECT occurred_epoch_us,source,tool_key,model_key,{complete},"
                f"{tokens},{missing},occurred_at FROM {table} e NOT INDEXED "
                f"WHERE occurred_epoch_us IS NOT NULL{visible}"
            )
            for tick, source, tool, model, ok, amount, unset, stamp in cursor:
                i = bisect_right(starts, tick) - 1
                if i < 0 or tick >= keys[i][2]:
                    return None
                key = (starts[i], source, tool, model, ok)
                item = groups.get(key)
                if item is None:
                    if len(groups) >= budget:
                        return None
                    groups[key] = [1, amount, unset, stamp]
                else:
                    item[0] += 1
                    item[1] += amount
                    item[2] += unset
                    item[3] = max(item[3], stamp)
        finally:
            cursor.close()
        budget -= len(groups)
        for lo, source, tool, model, ok in sorted(groups):
            counts = groups[(lo, source, tool, model, ok)]
            output.setdefault(lo, []).append(
                Observation(lo, staged, source, tool, model, ok, *counts)
            )
    return output


def observations(connection, *, cuts=()):
    """Collect facts for exact half-open intervals, independent of the price amounts.

    Split at every requested observation or rate boundary. A change of the
    current clock or the contents of a rate card only needs the corresponding
    new cuts. Old databases, undated records and uncommitted changes use the
    direct SQL path, where canonical date parsing remains available.
    """
    from spend_app.aggregate import (
        _MEMO_BUDGETS,
        _connection_identity,
        _memo,
        _memo_snapshot,
    )
    from spend_app.timeutil import epoch_micros

    if not isinstance(connection, sqlite3.Connection) or connection.in_transaction:
        return None
    identity = _connection_identity(connection)
    if not identity or not has_usage_cache_revisions(connection):
        return None
    connection.execute("BEGIN")
    try:
        if any(
            connection.execute(
                f"SELECT 1 FROM {table} WHERE occurred_epoch_us IS NULL LIMIT 1"
            ).fetchone()
            for table in _TABLES
        ):
            return None
        revisions = connection.execute(
            "SELECT bucket, revision FROM usage_cache_revisions ORDER BY bucket"
        ).fetchall()
        if not revisions:
            return ()
        try:
            start = from_epoch_micros(revisions[0][0] * HOUR_US)
            end = from_epoch_micros((revisions[-1][0] + 1) * HOUR_US)
        except OverflowError:
            return None
        keys = [
            (identity, epoch_micros(a), epoch_micros(b), stamps)
            for a, b, stamps in segments(start, end, revisions, cuts)
        ]
        name = "inventory_slice"
        available = _memo_snapshot(name, keys)
        history = None

        def load(key):
            nonlocal history
            _, lo, hi, _ = key
            if key in available:
                return available[key]
            # Only the first miss's leader may start a full table scan.
            # Even a single reusable slice keeps us on the incremental path.
            if not available and len(keys) >= 32 and key == keys[0]:
                history = _read_history(connection, keys, _MEMO_BUDGETS[name])
            if history is not None:
                return tuple(history.pop(lo, ()))
            return _read(connection, lo, hi)

        output = []
        for key in keys:
            output.extend(_memo(name, key, lambda key=key: load(key), weight=len))
        return output
    finally:
        connection.rollback()
