"""Equivalence tests for spend_app.aggregate._table_activity_stamp."""

from __future__ import annotations

import random
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spend_app import aggregate
from spend_app.db import connect, has_usage_cache_revisions, initialize
from spend_app.timeutil import epoch_micros, iso_utc

BASE_TIME = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
TABLES = ("usage_events", "unpriced_usage_events")
MODELS = ("gpt-5.6-sol", "claude-sonnet-4-6", "claude-opus-5-5", "unpriced-model-x")
TOOLS = ("codex", "claude-code", "opencode")
SOURCES = ("codex_local", "claude_local", "opencode_local")


def _old_stamp(connection) -> tuple:
    # Baseline from git show 7c90b0d:spend_app/aggregate.py
    usage = tuple(
        connection.execute(
            "SELECT COUNT(*), MAX(id), MAX(occurred_at) FROM usage_events"
        ).fetchone()
    )
    unpriced = tuple(
        connection.execute(
            "SELECT COUNT(*), MAX(id), MAX(occurred_at) FROM unpriced_usage_events"
        ).fetchone()
    )
    revs = tuple(
        connection.execute(
            "SELECT COUNT(*), COALESCE(SUM(revision), 0) FROM usage_cache_revisions"
        ).fetchone()
    )
    return usage, unpriced, revs


def _insert_row(
    conn: sqlite3.Connection,
    table: str,
    *,
    raw_id: str,
    occurred_at: str,
    occurred_epoch_us: int | None,
    model_key: str,
    tool_key: str,
    source: str,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float | None,
) -> int:
    ingested_at = iso_utc(BASE_TIME)
    if table == "usage_events":
        cur = conn.execute(
            """
            INSERT INTO usage_events(
                source, tool_key, model_key, occurred_at, session_id, project,
                input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
                output_tokens, reasoning_tokens, cost_usd, computed_cost_usd, is_exact,
                occurred_epoch_us, raw_id, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source,
                tool_key,
                model_key,
                occurred_at,
                "sess-1",
                "proj-1",
                input_tokens,
                10,
                0,
                0,
                output_tokens,
                None,
                cost_usd,
                0.01,
                1,
                occurred_epoch_us,
                raw_id,
                ingested_at,
            ),
        )
    else:
        cur = conn.execute(
            """
            INSERT INTO unpriced_usage_events(
                source, tool_key, model_key, occurred_at, session_id, project,
                input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
                output_tokens, reasoning_tokens, unclassified_tokens, telemetry_complete,
                cost_usd, occurred_epoch_us, raw_id, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source,
                tool_key,
                model_key,
                occurred_at,
                "sess-1",
                "proj-1",
                input_tokens,
                10,
                0,
                0,
                output_tokens,
                None,
                0,
                1,
                cost_usd,
                occurred_epoch_us,
                raw_id,
                ingested_at,
            ),
        )
    return int(cur.lastrowid)


def _pick_row(
    conn: sqlite3.Connection, rng: random.Random, table: str, *, with_epoch: bool | None
) -> sqlite3.Row | None:
    if with_epoch is True:
        where = "WHERE occurred_epoch_us IS NOT NULL"
    elif with_epoch is False:
        where = "WHERE occurred_epoch_us IS NULL"
    else:
        where = ""
    rows = conn.execute(
        f"SELECT id, occurred_at, occurred_epoch_us, model_key, cost_usd, input_tokens FROM {table} {where} ORDER BY id"
    ).fetchall()
    if not rows:
        return None
    return rng.choice(rows)


@pytest.mark.parametrize("seed", [1, 7, 42, 1337, 9999])
def test_table_activity_stamp_change_equivalence(tmp_path: Path, seed: int) -> None:
    db_path = tmp_path / f"stamp-equiv-{seed}.db"
    initialize(db_path)
    rng = random.Random(seed)
    seq = 0
    observed_ops: set[str] = set()

    mutation_kinds = (
        "insert_epoch",
        "insert_null_epoch",
        "delete_epoch",
        "delete_null_epoch",
        "update_cost",
        "update_tokens",
        "update_model_key",
        "update_move_hour",
        "update_epoch_to_null",
        "update_null_to_epoch",
        "update_noop_epoch",
        "update_noop_null",
    )

    with connect(db_path) as conn:
        assert has_usage_cache_revisions(conn)
        prev_old = _old_stamp(conn)
        prev_new = aggregate._table_activity_stamp(conn)

        for step in range(300):
            table = rng.choice(TABLES)
            # Bias slightly toward inserts early so all delete/update kinds trigger often.
            if step < 30:
                kind = rng.choice(
                    ("insert_epoch", "insert_null_epoch", "insert_epoch", "update_cost", "update_move_hour")
                )
            else:
                kind = rng.choice(mutation_kinds)

            applied = False
            if kind == "insert_epoch":
                seq += 1
                when = BASE_TIME + timedelta(hours=rng.randint(-48, 48), minutes=rng.randint(0, 59))
                _insert_row(
                    conn,
                    table,
                    raw_id=f"raw-{seed}-{seq}",
                    occurred_at=iso_utc(when),
                    occurred_epoch_us=epoch_micros(when),
                    model_key=rng.choice(MODELS),
                    tool_key=rng.choice(TOOLS),
                    source=rng.choice(SOURCES),
                    input_tokens=rng.randint(10, 5000),
                    output_tokens=rng.randint(1, 1000),
                    cost_usd=round(rng.uniform(0.0, 2.0), 4),
                )
                applied = True
            elif kind == "insert_null_epoch":
                seq += 1
                when = BASE_TIME + timedelta(hours=rng.randint(-48, 48), minutes=rng.randint(0, 59))
                _insert_row(
                    conn,
                    table,
                    raw_id=f"raw-{seed}-{seq}",
                    occurred_at=iso_utc(when),
                    occurred_epoch_us=None,
                    model_key=rng.choice(MODELS),
                    tool_key=rng.choice(TOOLS),
                    source=rng.choice(SOURCES),
                    input_tokens=rng.randint(10, 5000),
                    output_tokens=rng.randint(1, 1000),
                    cost_usd=None,
                )
                applied = True
            elif kind == "delete_epoch":
                row = _pick_row(conn, rng, table, with_epoch=True)
                if row is not None:
                    conn.execute(f"DELETE FROM {table} WHERE id = ?", (row["id"],))
                    applied = True
            elif kind == "delete_null_epoch":
                row = _pick_row(conn, rng, table, with_epoch=False)
                if row is not None:
                    conn.execute(f"DELETE FROM {table} WHERE id = ?", (row["id"],))
                    applied = True
            elif kind == "update_cost":
                row = _pick_row(conn, rng, table, with_epoch=None)
                if row is not None:
                    new_cost = round(rng.uniform(0.01, 5.0), 4)
                    if table == "usage_events":
                        conn.execute(
                            "UPDATE usage_events SET cost_usd = ?, computed_cost_usd = ? WHERE id = ?",
                            (new_cost, new_cost + 0.01, row["id"]),
                        )
                    else:
                        conn.execute(
                            "UPDATE unpriced_usage_events SET cost_usd = ? WHERE id = ?",
                            (new_cost, row["id"]),
                        )
                    applied = True
            elif kind == "update_tokens":
                row = _pick_row(conn, rng, table, with_epoch=None)
                if row is not None:
                    new_in = int(row["input_tokens"]) + rng.randint(1, 200)
                    if table == "usage_events":
                        conn.execute(
                            "UPDATE usage_events SET input_tokens = ?, output_tokens = output_tokens + 5 WHERE id = ?",
                            (new_in, row["id"]),
                        )
                    else:
                        conn.execute(
                            "UPDATE unpriced_usage_events SET input_tokens = ?, unclassified_tokens = unclassified_tokens + 3 WHERE id = ?",
                            (new_in, row["id"]),
                        )
                    applied = True
            elif kind == "update_model_key":
                row = _pick_row(conn, rng, table, with_epoch=None)
                if row is not None:
                    new_model = rng.choice([m for m in MODELS if m != row["model_key"]])
                    conn.execute(f"UPDATE {table} SET model_key = ? WHERE id = ?", (new_model, row["id"]))
                    applied = True
            elif kind == "update_move_hour":
                row = _pick_row(conn, rng, table, with_epoch=None)
                if row is not None:
                    shift_hours = rng.choice([-12, -3, -1, 1, 3, 12, 72])
                    new_dt = datetime.fromisoformat(row["occurred_at"].replace("Z", "+00:00")) + timedelta(
                        hours=shift_hours
                    )
                    new_epoch = epoch_micros(new_dt) if row["occurred_epoch_us"] is not None else None
                    conn.execute(
                        f"UPDATE {table} SET occurred_at = ?, occurred_epoch_us = ? WHERE id = ?",
                        (iso_utc(new_dt), new_epoch, row["id"]),
                    )
                    applied = True
            elif kind == "update_epoch_to_null":
                row = _pick_row(conn, rng, table, with_epoch=True)
                if row is not None:
                    conn.execute(f"UPDATE {table} SET occurred_epoch_us = NULL WHERE id = ?", (row["id"],))
                    applied = True
            elif kind == "update_null_to_epoch":
                row = _pick_row(conn, rng, table, with_epoch=False)
                if row is not None:
                    dt = datetime.fromisoformat(row["occurred_at"].replace("Z", "+00:00"))
                    conn.execute(
                        f"UPDATE {table} SET occurred_epoch_us = ? WHERE id = ?",
                        (epoch_micros(dt), row["id"]),
                    )
                    applied = True
            elif kind == "update_noop_epoch":
                row = _pick_row(conn, rng, table, with_epoch=True)
                if row is not None:
                    conn.execute(
                        f"UPDATE {table} SET model_key = model_key, input_tokens = input_tokens WHERE id = ?",
                        (row["id"],),
                    )
                    applied = True
            elif kind == "update_noop_null":
                row = _pick_row(conn, rng, table, with_epoch=False)
                if row is not None:
                    conn.execute(
                        f"UPDATE {table} SET model_key = model_key, input_tokens = input_tokens WHERE id = ?",
                        (row["id"],),
                    )
                    applied = True

            if applied:
                observed_ops.add(kind)

            cur_old = _old_stamp(conn)
            cur_new = aggregate._table_activity_stamp(conn)
            old_changed = cur_old != prev_old
            new_changed = cur_new != prev_new
            assert old_changed == new_changed, (
                f"seed={seed} step={step} table={table} kind={kind} applied={applied}: "
                f"old_changed={old_changed} ({prev_old} -> {cur_old}) vs "
                f"new_changed={new_changed} ({prev_new} -> {cur_new})"
            )
            prev_old = cur_old
            prev_new = cur_new

    assert observed_ops == set(mutation_kinds), f"unexercised mutations: {set(mutation_kinds) - observed_ops}"


def test_table_activity_stamp_no_triggers_fallback(tmp_path: Path) -> None:
    db_path = tmp_path / "stamp-no-triggers.db"
    initialize(db_path)

    with connect(db_path) as conn:
        _insert_row(
            conn,
            "usage_events",
            raw_id="u-epoch",
            occurred_at=iso_utc(BASE_TIME),
            occurred_epoch_us=epoch_micros(BASE_TIME),
            model_key="gpt-5.6-sol",
            tool_key="codex",
            source="codex_local",
            input_tokens=100,
            output_tokens=20,
            cost_usd=None,
        )
        _insert_row(
            conn,
            "unpriced_usage_events",
            raw_id="p-null",
            occurred_at=iso_utc(BASE_TIME - timedelta(hours=1)),
            occurred_epoch_us=None,
            model_key="unpriced-model-x",
            tool_key="codex",
            source="codex_local",
            input_tokens=50,
            output_tokens=10,
            cost_usd=None,
        )
        # Drop triggers and remove marker row to simulate a pre-trigger DB.
        for table in TABLES:
            for action in ("insert", "update", "delete"):
                conn.execute(f"DROP TRIGGER IF EXISTS cache_{table}_{action}")
        conn.execute("DELETE FROM app_meta WHERE key = 'cache.usage-revisions.v1'")

        assert not has_usage_cache_revisions(conn)
        assert aggregate._table_activity_stamp(conn) == _old_stamp(conn)

        # Further mutations under the fallback path must stay identical to _old_stamp.
        _insert_row(
            conn,
            "usage_events",
            raw_id="u-null-2",
            occurred_at=iso_utc(BASE_TIME + timedelta(hours=2)),
            occurred_epoch_us=None,
            model_key="claude-sonnet-4-6",
            tool_key="claude-code",
            source="claude_local",
            input_tokens=200,
            output_tokens=30,
            cost_usd=0.05,
        )
        assert aggregate._table_activity_stamp(conn) == _old_stamp(conn)

        conn.execute("DELETE FROM usage_events WHERE raw_id = 'u-epoch'")
        assert aggregate._table_activity_stamp(conn) == _old_stamp(conn)

        conn.execute("UPDATE unpriced_usage_events SET cost_usd = 0.12 WHERE raw_id = 'p-null'")
        assert aggregate._table_activity_stamp(conn) == _old_stamp(conn)
