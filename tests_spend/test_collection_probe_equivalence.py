"""Differential, plan, fallback, and reconcile equivalence tests for Traycer-Grok probe."""

from __future__ import annotations

import random
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spend_app.adapters import grok_native
from spend_app.adapters.common import UsageRow, stable_id
from spend_app.db import (
    UnpricedUsageEvent,
    UsageEvent,
    connect,
    initialize,
    upsert_unpriced_event,
    upsert_usage_event,
)
from spend_app.timeutil import iso_utc

BASE_TIME = datetime(2026, 9, 1, 12, 0, 0, tzinfo=UTC)

SOURCES = (
    "traycer_local",
    "grok_local",
    "claude_local",
    "codex_local",
    "opencode_local",
    "sync:m1:traycer_local",
    "sync:m2:grok_local",
)
TOOL_KEYS = (
    "grok",
    "grok-code",
    "grok-x",
    "claude",
    "claude-code",
    "opencode",
    "codex",
    "openrouter",
)


def _old_has_traycer_grok_rows(connection: sqlite3.Connection, table: str) -> bool:
    return (
        connection.execute(
            f"SELECT 1 FROM {table} WHERE source=? AND tool_key=? LIMIT 1",
            ("traycer_local", "grok"),
        ).fetchone()
        is not None
    )


def _usage_event(
    *,
    raw_id: str,
    source: str,
    tool_key: str,
    session_id: str | None,
    occurred_at: datetime = BASE_TIME,
) -> UsageEvent:
    return UsageEvent(
        source=source,
        tool_key=tool_key,
        model_key=f"{tool_key}:model-a",
        occurred_at=iso_utc(occurred_at),
        session_id=session_id,
        project="proj",
        input_tokens=100,
        cached_input_tokens=0,
        cache_write_tokens=0,
        cache_write_1h_tokens=0,
        output_tokens=20,
        reasoning_tokens=None,
        cost_usd=None,
        computed_cost_usd=0.001,
        raw_id=raw_id,
        ingested_at=iso_utc(occurred_at),
        is_exact=False,
    )


def _unpriced_event(
    *,
    raw_id: str,
    source: str,
    tool_key: str,
    session_id: str | None,
    occurred_at: datetime = BASE_TIME,
) -> UnpricedUsageEvent:
    return UnpricedUsageEvent(
        source=source,
        tool_key=tool_key,
        model_key=f"{tool_key}:unknown",
        occurred_at=iso_utc(occurred_at),
        session_id=session_id,
        project="proj",
        input_tokens=100,
        cached_input_tokens=0,
        cache_write_tokens=0,
        cache_write_1h_tokens=0,
        output_tokens=20,
        reasoning_tokens=None,
        unclassified_tokens=0,
        telemetry_complete=True,
        cost_usd=None,
        raw_id=raw_id,
        ingested_at=iso_utc(occurred_at),
    )


def _assert_probe_matches_old(connection: sqlite3.Connection, label: str = "") -> None:
    tables = ("usage_events", "unpriced_usage_events")
    for table in tables:
        expected = _old_has_traycer_grok_rows(connection, table)
        actual = grok_native._has_traycer_grok_rows(connection, table)
        assert actual == expected, f"{label} ({table}): got {actual!r}, expected {expected!r}"
    expected_any = any(_old_has_traycer_grok_rows(connection, table) for table in tables)
    actual_any = any(grok_native._has_traycer_grok_rows(connection, table) for table in tables)
    assert actual_any == expected_any, f"{label} (any): got {actual_any!r}, expected {expected_any!r}"


def _check_differential_probes(tmp_path: Path, seeds: range = range(45)) -> None:
    # Deterministic edge-case databases first.
    edge_cases = [
        ("empty", []),
        (
            "only_usage_match",
            [("usage", "traycer_local", "grok", "traycer:s1", "tr-1")],
        ),
        (
            "only_unpriced_match",
            [("unpriced", "traycer_local", "grok", "traycer:s2", "tr-2")],
        ),
        (
            "other_source_with_grok",
            [
                ("usage", "grok_local", "grok", "s3", "gl-1"),
                ("unpriced", "sync:m1:traycer_local", "grok", "m:m1:s3", "m:m1:sync-1"),
            ],
        ),
        (
            "traycer_grok_x_only",
            [
                ("usage", "traycer_local", "grok-x", "traycer:s4", "trx-1"),
                ("unpriced", "traycer_local", "grok-code", None, "trx-2"),
            ],
        ),
        (
            "null_session_and_m_prefix_match",
            [("unpriced", "traycer_local", "grok", None, "m:m1:tr-null")],
        ),
    ]
    for name, specs in edge_cases:
        db_path = tmp_path / f"edge_{name}.db"
        initialize(db_path)
        with connect(db_path) as conn:
            for idx, (target, source, tool_key, sid, raw_id) in enumerate(specs):
                at = BASE_TIME + timedelta(minutes=idx)
                if target == "usage":
                    upsert_usage_event(
                        conn,
                        _usage_event(raw_id=raw_id, source=source, tool_key=tool_key, session_id=sid, occurred_at=at),
                    )
                else:
                    upsert_unpriced_event(
                        conn,
                        _unpriced_event(raw_id=raw_id, source=source, tool_key=tool_key, session_id=sid, occurred_at=at),
                    )
            _assert_probe_matches_old(conn, label=f"edge:{name}")

    # Randomized differential databases.
    for seed in seeds:
        rng = random.Random(seed)
        db_path = tmp_path / f"rand_{seed}.db"
        initialize(db_path)
        # Allow some seeds to exclude exact ("traycer_local", "grok") matches so False cases
        # remain densely represented alongside near-misses ("grok-x", "sync:m1:traycer_local").
        allow_exact_match = (seed % 3) != 0
        row_count = rng.randint(0, 24)
        with connect(db_path) as conn:
            for i in range(row_count):
                target = rng.choice(("usage", "unpriced"))
                source = rng.choice(SOURCES)
                tool_key = rng.choice(TOOL_KEYS)
                if not allow_exact_match and source == "traycer_local" and tool_key == "grok":
                    tool_key = rng.choice(("grok-x", "grok-code", "claude"))
                sid = rng.choice((None, "", f"traycer:chat-{seed}-{i % 4}", f"m:m1:s-{i}"))
                raw_id = f"r-{seed}-{i}"
                if rng.random() < 0.5:
                    raw_id = f"m:m1:{raw_id}"
                at = BASE_TIME + timedelta(seconds=i * 17)
                if target == "usage":
                    upsert_usage_event(
                        conn,
                        _usage_event(raw_id=raw_id, source=source, tool_key=tool_key, session_id=sid, occurred_at=at),
                    )
                else:
                    upsert_unpriced_event(
                        conn,
                        _unpriced_event(raw_id=raw_id, source=source, tool_key=tool_key, session_id=sid, occurred_at=at),
                    )
            # Every third seed injects an explicit Traycer grok row with NULL or non-NULL session_id
            # into a random single table to verify True cases in both tables.
            if seed % 3 == 1:
                target = rng.choice(("usage", "unpriced"))
                sid = rng.choice((None, f"traycer:explicit-{seed}"))
                raw_id = rng.choice((f"explicit-{seed}", f"m:m1:explicit-{seed}"))
                if target == "usage":
                    upsert_usage_event(
                        conn,
                        _usage_event(raw_id=raw_id, source="traycer_local", tool_key="grok", session_id=sid),
                    )
                else:
                    upsert_unpriced_event(
                        conn,
                        _unpriced_event(raw_id=raw_id, source="traycer_local", tool_key="grok", session_id=sid),
                    )
            _assert_probe_matches_old(conn, label=f"seed={seed}")


def _check_fallback_equivalence(tmp_path: Path) -> None:
    # Case 1: drop idx_usage_events_traycer_session only.
    db1 = tmp_path / "drop_usage_idx.db"
    initialize(db1)
    with connect(db1) as conn:
        conn.execute("DROP INDEX idx_usage_events_traycer_session")
        upsert_usage_event(
            conn,
            _usage_event(raw_id="fb-u-near1", source="grok_local", tool_key="grok", session_id="s1"),
        )
        upsert_usage_event(
            conn,
            _usage_event(raw_id="fb-u-near2", source="traycer_local", tool_key="grok-x", session_id="traycer:s1"),
        )
        _assert_probe_matches_old(conn, label="drop-usage-idx:near-only")

        upsert_usage_event(
            conn,
            _usage_event(raw_id="fb-u-hit", source="traycer_local", tool_key="grok", session_id="traycer:s2"),
        )
        _assert_probe_matches_old(conn, label="drop-usage-idx:hit")

    # Case 2: drop idx_unpriced_usage_traycer_session only.
    db2 = tmp_path / "drop_unpriced_idx.db"
    initialize(db2)
    with connect(db2) as conn:
        conn.execute("DROP INDEX idx_unpriced_usage_traycer_session")
        upsert_unpriced_event(
            conn,
            _unpriced_event(raw_id="m:m1:fb-p-near1", source="sync:m1:traycer_local", tool_key="grok", session_id=None),
        )
        upsert_unpriced_event(
            conn,
            _unpriced_event(raw_id="fb-p-near2", source="traycer_local", tool_key="grok-code", session_id="traycer:s3"),
        )
        _assert_probe_matches_old(conn, label="drop-unpriced-idx:near-only")

        upsert_unpriced_event(
            conn,
            _unpriced_event(raw_id="fb-p-hit", source="traycer_local", tool_key="grok", session_id=None),
        )
        _assert_probe_matches_old(conn, label="drop-unpriced-idx:hit")

    # Case 3: drop both indexes.
    db3 = tmp_path / "drop_both_idx.db"
    initialize(db3)
    with connect(db3) as conn:
        conn.execute("DROP INDEX idx_usage_events_traycer_session")
        conn.execute("DROP INDEX idx_unpriced_usage_traycer_session")
        _assert_probe_matches_old(conn, label="drop-both-idx:empty")
        upsert_usage_event(
            conn,
            _usage_event(raw_id="fb-b-hit", source="traycer_local", tool_key="grok", session_id="traycer:both"),
        )
        _assert_probe_matches_old(conn, label="drop-both-idx:hit")


# ---------------------------------------------------------------------------
# 1. Differential test across edge cases + 45 random databases
# ---------------------------------------------------------------------------


def test_has_traycer_grok_rows_matches_old_query_across_random_dbs(tmp_path: Path) -> None:
    _check_differential_probes(tmp_path, seeds=range(45))


# ---------------------------------------------------------------------------
# 2. Missing-index fallback test
# ---------------------------------------------------------------------------


def test_has_traycer_grok_rows_fallback_when_traycer_indexes_missing(tmp_path: Path) -> None:
    _check_fallback_equivalence(tmp_path)


# ---------------------------------------------------------------------------
# 3. Query plan test
# ---------------------------------------------------------------------------


def test_has_traycer_grok_rows_uses_covering_partial_index(tmp_path: Path) -> None:
    db_path = tmp_path / "plan.db"
    initialize(db_path)
    with connect(db_path) as conn:
        for i in range(250):
            at = BASE_TIME + timedelta(seconds=i)
            upsert_usage_event(
                conn,
                _usage_event(
                    raw_id=f"gl-u-{i}",
                    source="grok_local",
                    tool_key="grok",
                    session_id=f"s-{i % 10}",
                    occurred_at=at,
                ),
            )
            upsert_unpriced_event(
                conn,
                _unpriced_event(
                    raw_id=f"gl-p-{i}",
                    source="grok_local",
                    tool_key="grok",
                    session_id=f"s-{i % 10}",
                    occurred_at=at,
                ),
            )
        # Non-grok Traycer rows to populate the partial index without matching tool_key='grok'.
        for i in range(10):
            upsert_usage_event(
                conn,
                _usage_event(
                    raw_id=f"tr-other-u-{i}",
                    source="traycer_local",
                    tool_key="grok-x" if i % 2 == 0 else "claude",
                    session_id=f"traycer:c-{i}",
                ),
            )
            upsert_unpriced_event(
                conn,
                _unpriced_event(
                    raw_id=f"tr-other-p-{i}",
                    source="traycer_local",
                    tool_key="grok-x" if i % 2 == 0 else "opencode",
                    session_id=f"traycer:c-{i}",
                ),
            )

        for table in ("usage_events", "unpriced_usage_events"):
            assert grok_native._has_traycer_grok_rows(conn, table) is False
            index_name = grok_native._TRAYCER_SESSION_INDEXES[table]
            plan_rows = conn.execute(
                f"EXPLAIN QUERY PLAN SELECT 1 FROM {table} INDEXED BY {index_name} "
                "WHERE source='traycer_local' AND tool_key=? LIMIT 1",
                ("grok",),
            ).fetchall()
            plan_text = " | ".join(str(row[-1]) for row in plan_rows)
            assert "SCAN" in plan_text, f"{table}: expected SCAN in plan, got {plan_text!r}"
            assert f"USING COVERING INDEX {index_name}" in plan_text, (
                f"{table}: expected covering partial index {index_name}, got {plan_text!r}"
            )
            assert "idx_usage_events_tool_model" not in plan_text, (
                f"{table}: must not touch idx_usage_events_tool_model, got {plan_text!r}"
            )
            assert "idx_unpriced_usage_time" not in plan_text, (
                f"{table}: unexpected index in plan: {plan_text!r}"
            )


# ---------------------------------------------------------------------------
# 4. TEETH CHECK: safeguard mutations must fail the differential & fallback tests
# ---------------------------------------------------------------------------


def test_teeth_wrong_predicate_like_grok(tmp_path: Path, monkeypatch) -> None:
    def _mutated(connection: sqlite3.Connection, table: str) -> bool:
        return (
            connection.execute(
                f"SELECT 1 FROM {table} WHERE source='traycer_local' AND tool_key LIKE 'grok%' LIMIT 1"
            ).fetchone()
            is not None
        )

    monkeypatch.setattr(grok_native, "_has_traycer_grok_rows", _mutated)
    with pytest.raises(AssertionError):
        _check_differential_probes(tmp_path, seeds=range(15))


def test_teeth_wrong_predicate_not_traycer_source(tmp_path: Path, monkeypatch) -> None:
    def _mutated(connection: sqlite3.Connection, table: str) -> bool:
        return (
            connection.execute(
                f"SELECT 1 FROM {table} WHERE source != 'traycer_local' AND tool_key=? LIMIT 1",
                ("grok",),
            ).fetchone()
            is not None
        )

    monkeypatch.setattr(grok_native, "_has_traycer_grok_rows", _mutated)
    with pytest.raises(AssertionError):
        _check_differential_probes(tmp_path, seeds=range(15))


def test_teeth_fallback_returns_false_always(tmp_path: Path, monkeypatch) -> None:
    def _mutated_fallback_false(connection: sqlite3.Connection, table: str) -> bool:
        try:
            return (
                connection.execute(
                    f"SELECT 1 FROM {table} INDEXED BY {grok_native._TRAYCER_SESSION_INDEXES[table]} "
                    "WHERE source='traycer_local' AND tool_key=? LIMIT 1",
                    ("grok",),
                ).fetchone()
                is not None
            )
        except sqlite3.OperationalError:
            return False

    monkeypatch.setattr(grok_native, "_has_traycer_grok_rows", _mutated_fallback_false)
    with pytest.raises(AssertionError):
        _check_fallback_equivalence(tmp_path)


# ---------------------------------------------------------------------------
# 5. reconcile() behavioural pair with vs without Traycer grok history
# ---------------------------------------------------------------------------


def test_reconcile_traycer_history_behaviour_pair(tmp_path: Path) -> None:
    db_without = tmp_path / "without_traycer.db"
    db_with = tmp_path / "with_traycer.db"
    initialize(db_without)
    initialize(db_with)

    with connect(db_with) as conn:
        upsert_usage_event(
            conn,
            _usage_event(
                raw_id="traycer-grok-history-1",
                source="traycer_local",
                tool_key="grok",
                session_id="traycer:chat-1",
                occurred_at=BASE_TIME - timedelta(days=1),
            ),
        )

    sid = "native-sess-1"
    call_id = "grok-local:call-1"
    total_id = stable_id("grok-native-total", sid)
    call_row = UsageRow(
        source="grok_local",
        tool_key="grok",
        model_key="supergrok:grok-4.6",
        occurred_at=BASE_TIME,
        session_id=sid,
        project="proj",
        input_tokens=100,
        cached_input_tokens=0,
        cache_write_tokens=0,
        cache_write_1h_tokens=0,
        output_tokens=20,
        reasoning_tokens=None,
        cost_usd=None,
        raw_id=call_id,
    )
    total_row = UsageRow(
        source="grok_local",
        tool_key="grok",
        model_key="supergrok:unknown",
        occurred_at=BASE_TIME + timedelta(seconds=10),
        session_id=sid,
        project=None,
        input_tokens=0,
        cached_input_tokens=0,
        cache_write_tokens=0,
        cache_write_1h_tokens=0,
        output_tokens=0,
        reasoning_tokens=None,
        cost_usd=None,
        raw_id=total_id,
        unclassified_tokens=1000,
        telemetry_complete=False,
    )

    # First: without a native total incoming, neither DB flags traycer history scope.
    for db_path in (db_without, db_with):
        issues_no_total: list[str] = []
        with connect(db_path) as conn:
            out_no_total = grok_native.reconcile(conn, [call_row], issues_no_total)
        assert issues_no_total == []
        assert [r.raw_id for r in out_no_total] == [call_id]

    # Second: with a native total incoming, only db_with flags the issue and drops the total.
    issues_without: list[str] = []
    with connect(db_without) as conn:
        rows_without = grok_native.reconcile(conn, [call_row, total_row], issues_without)

    issues_with: list[str] = []
    with connect(db_with) as conn:
        rows_with = grok_native.reconcile(conn, [call_row, total_row], issues_with)

    assert issues_without == []
    assert issues_with == ["grok_native_total_traycer_history_scope_unproven"]
    assert {r.raw_id: r.unclassified_tokens for r in rows_without} == {
        call_id: 0,
        total_id: 880,
    }
    assert [r.raw_id for r in rows_with] == [call_id]
    assert rows_with == [r for r in rows_without if r.raw_id == call_id]
