"""Source and model counts shared by diagnostics, pricing coverage and health."""

from __future__ import annotations

import sqlite3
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


def _read(connection, lo, hi):
    rows = []
    for table in _TABLES:
        staged = table == "unpriced_usage_events"
        complete = "telemetry_complete AND unclassified_tokens=0" if staged else "1"
        missing = "SUM(cost_usd IS NULL)" if staged else "0"
        unknown = "+unclassified_tokens" if staged else ""
        visible = (
            " AND NOT EXISTS (SELECT 1 FROM usage_events p WHERE p.raw_id=e.raw_id)"
            if staged
            else ""
        )
        rows.extend(
            Observation(lo, staged, *row)
            for row in connection.execute(
                f"SELECT source, tool_key, model_key, {complete}, COUNT(*), "
                "SUM(MAX(COALESCE(input_tokens,0),COALESCE(cached_input_tokens,0))"
                f"+COALESCE(cache_write_tokens,0)+COALESCE(output_tokens,0){unknown}), "
                f"{missing}, MAX(occurred_at) FROM {table} e "
                f"WHERE occurred_epoch_us>=? AND occurred_epoch_us<?{visible} GROUP BY 1,2,3,4",
                (lo, hi),
            )
        )
    return tuple(rows)


def observations(connection, *, cuts=()):
    """Collect facts for exact half-open intervals, independent of the price amounts.

    Split at every requested observation or rate boundary. A change of the
    current clock or the contents of a rate card only needs the corresponding
    new cuts. Old databases, undated records and uncommitted changes use the
    direct SQL path, where canonical date parsing remains available.
    """
    from spend_app.aggregate import _connection_identity, _memo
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
        output = []
        for a, b, stamps in segments(start, end, revisions, cuts, recent_days=2):
            lo, hi = epoch_micros(a), epoch_micros(b)
            output.extend(
                _memo(
                    "inventory_slice",
                    (identity, lo, hi, stamps),
                    lambda lo=lo, hi=hi: _read(connection, lo, hi),
                    weight=len,
                )
            )
        return output
    finally:
        connection.rollback()
