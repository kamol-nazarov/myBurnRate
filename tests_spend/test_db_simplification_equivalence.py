"""Old (merged #69 + #70 base) vs new (this branch) equivalence tests for spend_app/db.py.

Proves that the wave-3 simplification refactor in spend_app/db.py produces
identical schemas (including unnormalised sqlite_master.sql), app_meta entries,
table rows/rowids, return values, filesystem side effects (including -wal/-shm
sidecars), failure/rollback semantics, and SQL statement sequences as the
verbatim pre-refactor module: spend_app/db.py of the clean merge of #69
(ba495fc) and #70 (5c5e79f), without this branch's commits.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import random
import re
import shutil
import sqlite3
import sys
import uuid
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

import spend_app.db as new_db
from spend_app import auth_model, claude_accounts, opencode_profiles, subscription_schema
from tests_spend.test_db import (
    LEGACY_V7_SQL,
    LEGACY_V8_SQL,
    STALE_ACTIVITY_SQL,
    make_legacy_v7_database,
    make_legacy_v8_database,
)

# The "old" module is spend_app/db.py of the clean merge of ba495fc
# (simplify/collect-index, #69) and 5c5e79f (simplify/ci, #70): the base this
# branch is measured against, without this branch's changes.
# test_fixture_is_the_merged_base_db_module checks the file is that git blob.
_FIXTURE_PATH = Path(__file__).with_name("_db_base_fixture.py")
_FIXTURE_BLOB = "8202d1a137ade10a8c9eed4d85d25d8a0a13b73c"
_FROZEN_DT = datetime(2026, 9, 15, 12, 34, 56, 789012, tzinfo=UTC)
_FROZEN_ISO = "2026-09-15T12:34:56.789012Z"
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")


def _load_old_db_module():
    name = "_db_base_fixture"
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, _FIXTURE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Register before exec_module so @dataclass resolves cls.__module__.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


old_db = _load_old_db_module()


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return _FROZEN_DT.replace(tzinfo=None)
        return _FROZEN_DT.astimezone(tz)


def _freeze_env(monkeypatch: pytest.MonkeyPatch, *, freeze_datetime: bool = True) -> None:
    """Freeze clocks and host profile discovery across both db modules."""
    monkeypatch.setattr(old_db, "utc_now", lambda: _FROZEN_ISO)
    monkeypatch.setattr(new_db, "utc_now", lambda: _FROZEN_ISO)
    monkeypatch.setattr(auth_model, "moment", lambda now=None: _FROZEN_DT if now is None else now)
    monkeypatch.setattr(claude_accounts, "extra_accounts", lambda: [])
    monkeypatch.setattr(opencode_profiles, "extra_profiles", lambda: [])
    if freeze_datetime:
        monkeypatch.setattr(old_db, "datetime", _FrozenDatetime)
        monkeypatch.setattr(new_db, "datetime", _FrozenDatetime)
        monkeypatch.setattr(subscription_schema, "datetime", _FrozenDatetime)


def _make_deterministic_uuid_fn():
    state = {"n": 0}

    def _next_uuid() -> uuid.UUID:
        state["n"] += 1
        return uuid.UUID(int=state["n"])

    return _next_uuid


def _checkpoint_and_close(db_path: Path) -> None:
    """Flush WAL frames into the main .db file and close cleanly."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()


def _copy_db_clean(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return dst


def _table_pk_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    info = conn.execute(f"PRAGMA table_info('{table}')").fetchall()
    pk_cols = [row for row in info if row[5] > 0]
    pk_cols.sort(key=lambda row: row[5])
    return [row[1] for row in pk_cols]


def _snapshot_db(db_path: Path, *, check_integrity: bool = True) -> dict:
    """Capture full schema (unnormalised sql), PRAGMAs, app_meta, and all rows."""
    conn = sqlite3.connect(db_path)
    try:
        if check_integrity:
            assert [tuple(r) for r in conn.execute("PRAGMA integrity_check").fetchall()] == [("ok",)]
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        master_rows = [
            (row[0], row[1], row[2], row[3] or "")
            for row in conn.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()
        ]
        tables: dict[str, list[dict]] = {}
        for _typ, name, _tbl, sql in master_rows:
            if _typ != "table":
                continue
            col_names = [row[1] for row in conn.execute(f"PRAGMA table_info('{name}')").fetchall()]
            is_without_rowid = "WITHOUT ROWID" in sql.upper()
            if is_without_rowid:
                pk_cols = _table_pk_columns(conn, name)
                order_expr = ", ".join(f'"{c}" ASC' for c in pk_cols) or "1"
                rows_raw = conn.execute(f'SELECT * FROM "{name}" ORDER BY {order_expr}').fetchall()
                row_dicts = [dict(zip(col_names, r)) for r in rows_raw]
            else:
                rows_raw = conn.execute(f'SELECT rowid, * FROM "{name}" ORDER BY rowid ASC').fetchall()
                row_dicts = []
                for r in rows_raw:
                    d = {"__rowid__": r[0]}
                    d.update(zip(col_names, r[1:]))
                    row_dicts.append(d)
            if name == "usage_change_marks":
                for row in row_dicts:
                    assert _HEX32_RE.fullmatch(str(row["mark"])), f"bad mark {row['mark']!r}"
                    row["mark"] = "<RANDOM_MARK_HEX32>"
            # WS2 (schema 14): the frozen fixture keeps the legacy codec and
            # schema 13; compare usage_keys by decoded value and normalize
            # the schema_version stamp instead of raw stored bytes.
            if name == "usage_keys":
                for row in row_dicts:
                    try:
                        row["value"] = new_db.decode_usage_value(row["value"])
                    except Exception:
                        pass
            if name == "app_meta":
                for row in row_dicts:
                    if row.get("key") == "schema_version":
                        row["value"] = "<SCHEMA_VERSION>"
            tables[name] = row_dicts
        app_meta = (
            {row["key"]: row["value"] for row in tables["app_meta"]}
            if "app_meta" in tables
            else None
        )
        return {
            "journal_mode": journal_mode,
            "user_version": user_version,
            "sqlite_master": master_rows,
            "app_meta": app_meta,
            "tables": tables,
        }
    finally:
        conn.close()


def _snapshot_tree(root: Path) -> dict[str, tuple[str, bytes | None]]:
    """Capture exact files and directories under root (including -wal/-shm sidecars)."""
    out: dict[str, tuple[str, bytes | None]] = {}
    for entry in sorted(root.rglob("*")):
        rel = entry.relative_to(root).as_posix()
        if entry.name.endswith(".init.lock"):
            # The start-up lock (spend_app.db_lock) is a sidecar of the new build only; it is not database content.
            continue
        if entry.is_dir():
            out[rel] = ("dir", None)
        else:
            out[rel] = ("file", entry.read_bytes())
    return out


class SpyConnection:
    """Wraps a real sqlite3.Connection and records every SQL/transaction call."""

    def __init__(self, conn: sqlite3.Connection, *, fail_on_substring: str | None = None) -> None:
        self._conn = conn
        self._fail_on_substring = fail_on_substring
        self.events: list[tuple] = []

    def _check_fail(self, sql: str) -> None:
        if self._fail_on_substring and self._fail_on_substring in sql:
            raise sqlite3.OperationalError(f"injected failure on: {sql.strip()}")

    def commit(self) -> None:
        self.events.append(("commit",))
        self._conn.commit()

    def rollback(self) -> None:
        self.events.append(("rollback",))
        self._conn.rollback()

    def execute(self, sql: str, parameters=None):
        if parameters is None:
            self.events.append(("execute", sql))
            self._check_fail(sql)
            return self._conn.execute(sql)
        norm_params = tuple(parameters) if isinstance(parameters, (list, tuple)) else parameters
        self.events.append(("execute", sql, norm_params))
        self._check_fail(sql)
        return self._conn.execute(sql, parameters)

    def executemany(self, sql: str, seq_of_parameters):
        materialized = [tuple(p) if isinstance(p, (list, tuple)) else p for p in seq_of_parameters]
        self.events.append(("executemany", sql, materialized))
        self._check_fail(sql)
        return self._conn.executemany(sql, materialized)

    def executescript(self, sql_script: str):
        self.events.append(("executescript", sql_script))
        self._check_fail(sql_script)
        return self._conn.executescript(sql_script)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        self.close()
        return False

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


def _run_with_sql_trace(monkeypatch: pytest.MonkeyPatch, fn):
    """Capture SQLite trace callbacks across all sqlite3 connections opened inside fn()."""
    traced: list[str] = []
    orig_connect = sqlite3.connect

    def _traced(sql):
        # WS2 (schema 14): normalize the deliberately changed literals —
        # busy_timeout default (15000 -> 30000), the schema_version stamp,
        # and usage_keys value bytes (legacy text/zlib vs v2 codec).
        sql = re.sub(r"busy_timeout=\d+", "busy_timeout=<N>", sql)
        sql = re.sub(r"('schema_version',\s*')\d+(')", r"\1<V>\2", sql)
        if "INTO usage_keys" in sql:
            sql = re.sub(r",\s*(?:[Xx]'[^']*'|'(?:[^']|'')*')\)$", ", <VALUE>)", sql)
        traced.append(sql)

    def _traced_connect(*args, **kwargs):
        conn = orig_connect(*args, **kwargs)
        conn.set_trace_callback(_traced)
        return conn

    monkeypatch.setattr(sqlite3, "connect", _traced_connect)
    try:
        result = fn()
    finally:
        monkeypatch.setattr(sqlite3, "connect", orig_connect)
    return result, traced


def _seed_v7_edge_cases(raw: sqlite3.Connection, rng: random.Random) -> None:
    """Add edge cases and seeded random rows valid under LEGACY_V7_SQL."""
    for i in range(6):
        source = rng.choice(["codex_local", "claude_local", "grok_local", "cursor_admin"])
        tool = "cursor" if source == "cursor_admin" else source.split("_")[0]
        model = "cursor:grok-4.6" if tool == "cursor" else rng.choice(["gpt-5.6-sol", "claude-sonnet-4-6"])
        raw.execute(
            """
            INSERT INTO usage_events(
                source, tool_key, model_key, occurred_at, session_id, project,
                input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
                output_tokens, reasoning_tokens, cost_usd, computed_cost_usd, raw_id, ingested_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, NULL, ?, ?, ?, ?)
            """,
            (
                source,
                tool,
                model,
                f"2026-08-30T1{i}:00:00Z",
                f"s-v7-{i}",
                "proj-v7",
                100 + i * 50,
                10,
                50 + i * 10,
                None,
                0.01 * (i + 1),
                f"v7-rand:{i}",
                "2026-08-30T20:00:00Z",
            ),
        )
    raw.execute(
        "INSERT INTO pricing_gaps(model_key, source, first_seen_at, last_seen_at, occurrences, sample_raw_id) "
        "VALUES('cursor:old', 'cursor_admin', '2026-08-01T00:00:00Z', '2026-08-02T00:00:00Z', 2, 'v7:c1')"
    )
    raw.execute(
        "INSERT INTO pricing_gap_events(raw_id, model_key, source, occurred_at) "
        "VALUES('v7:c1', 'cursor:old', 'cursor_admin', '2026-08-01T00:00:00Z')"
    )
    raw.execute(
        "INSERT INTO app_meta(key, value) VALUES('usage.alias.v1:codex:" + ("a" * 64) + "', '{\"target\":\"r1\"}')"
    )
    raw.execute(
        "INSERT INTO app_meta(key, value) VALUES('usage.identity.v1:cursor:" + ("b" * 64) + "', '{\"id\":\"c1\"}')"
    )


def _seed_v8_edge_cases(raw: sqlite3.Connection, rng: random.Random) -> None:
    """Add edge cases and seeded random rows valid under LEGACY_V8_SQL."""
    for i in range(4):
        source = rng.choice(["codex_local", "claude_local", "grok_local", "cursor_admin"])
        tool = "cursor" if source == "cursor_admin" else source.split("_")[0]
        model = "cursor:grok-4.6" if tool == "cursor" else "gpt-5.6-sol"
        raw.execute(
            """
            INSERT INTO usage_events(
                source, tool_key, model_key, occurred_at, session_id, project,
                input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
                output_tokens, reasoning_tokens, cost_usd, computed_cost_usd, is_exact,
                raw_id, ingested_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, NULL, NULL, ?, 1, ?, ?)
            """,
            (
                source,
                tool,
                model,
                f"2026-08-30T1{i}:00:00Z",
                f"s-v8-{i}",
                "proj-v8",
                100 + i * 50,
                50 + i * 10,
                0.01 * (i + 1),
                f"v8-rand:{i}",
                "2026-08-30T20:00:00Z",
            ),
        )
    raw.execute(
        "INSERT INTO app_meta(key, value) VALUES(?, ?)",
        ("usage.alias.v1:codex:" + ("a" * 64), json.dumps({"target": "r1"})),
    )
    raw.execute(
        "INSERT INTO app_meta(key, value) VALUES(?, ?)",
        ("usage.identity.v1:cursor:" + ("b" * 64), json.dumps({"id": "c1"})),
    )
    raw.execute(
        "INSERT INTO agent_runs(id, name, model_key, state, started_at, last_seen_at) "
        "VALUES('m:laptop-1:codex:run-v8', 'Leaked Local Folder Name', 'gpt-5.6-sol', 'complete', "
        "'2026-08-31T08:00:00Z', '2026-08-31T08:05:00Z')"
    )
    raw.execute(
        "INSERT INTO agent_runs(id, name, model_key, state, started_at, last_seen_at) "
        "VALUES('cursor:run-v8', 'Cursor Run', 'cursor:grok-4.6', 'complete', "
        "'2026-08-31T08:00:00Z', '2026-08-31T08:05:00Z')"
    )
    raw.execute(
        "INSERT INTO quotas(provider_key, limit_key, label, used, allowance, unit, pct, resets_at, source, is_payg, polled_at) "
        "VALUES('cursor', 'monthly', 'Cursor monthly', 10, 500, 'requests', 2.0, NULL, 'cursor_admin', 0, '2026-08-31T12:00:00Z')"
    )


def _seed_rich_current_edges(conn: sqlite3.Connection, *, seed: int = 1337) -> None:
    """Seed a current-schema database with every edge case targeted by one-time steps."""
    rng = random.Random(seed)
    # 1. Cursor rows across usage, unpriced, sessions, gaps, quotas, ingest, buckets, agent_runs, app_meta, usage_keys
    conn.execute(
        """
        INSERT INTO usage_events(
            source, tool_key, model_key, occurred_at, session_id, project,
            input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
            output_tokens, reasoning_tokens, cost_usd, computed_cost_usd, is_exact,
            raw_id, ingested_at
        ) VALUES('cursor_admin', 'cursor', 'cursor:grok-4.6', '2026-09-01T10:00:00Z', 'cur-s1', 'p',
            500, 0, 0, 0, 100, NULL, 0.02, 0.02, 0, 'cursor:e1', '2026-09-01T10:01:00Z')
        """
    )
    conn.execute(
        """
        INSERT INTO unpriced_usage_events(
            source, tool_key, model_key, occurred_at, session_id, project,
            input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
            output_tokens, reasoning_tokens, unclassified_tokens, telemetry_complete,
            cost_usd, raw_id, ingested_at
        ) VALUES('cursor_local', 'cursor', 'cursor:gpt-5', '2026-09-01T11:00:00Z', 'cur-s1', 'p',
            300, 0, 0, 0, 50, NULL, 0, 1, NULL, 'cursor:u1', '2026-09-01T11:01:00Z')
        """
    )
    conn.execute(
        "INSERT INTO sessions(session_id, tool_key, project, started_at, ended_at, model_key) "
        "VALUES('cur-s1', 'cursor', 'p', '2026-09-01T10:00:00Z', '2026-09-01T10:05:00Z', 'cursor:gpt-5')"
    )
    conn.execute(
        "INSERT INTO sessions(session_id, tool_key, project, started_at, ended_at, model_key) "
        "VALUES('codex-s1', 'codex', 'p', '2026-09-01T10:00:00Z', '2026-09-01T10:05:00Z', 'gpt-5.6-sol')"
    )
    conn.execute(
        "INSERT INTO coverage_gap_events(raw_id, source, tool_key, model_key, occurred_at, issue) "
        "VALUES('cursor:u1', 'cursor_local', 'cursor', 'cursor:gpt-5', '2026-09-01T11:00:00Z', 'missing')"
    )
    conn.execute(
        "INSERT INTO pricing_gaps(model_key, source, first_seen_at, last_seen_at, occurrences, sample_raw_id) "
        "VALUES('cursor:gpt-5', 'cursor_local', '2026-09-01T11:00:00Z', '2026-09-01T11:00:00Z', 1, 'cursor:u1')"
    )
    conn.execute(
        "INSERT INTO pricing_gap_events(raw_id, model_key, source, occurred_at) "
        "VALUES('cursor:u1', 'cursor:gpt-5', 'cursor_local', '2026-09-01T11:00:00Z')"
    )
    # 2. Muse rollup rows (local and synced) + real muse row
    for idx, src in enumerate(("muse_local", "sync:hub-a")):
        rid = f"muse:rollup:{idx}"
        conn.execute(
            """
            INSERT INTO unpriced_usage_events(
                source, tool_key, model_key, occurred_at, session_id, project,
                input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
                output_tokens, reasoning_tokens, unclassified_tokens, telemetry_complete,
                cost_usd, raw_id, ingested_at
            ) VALUES(?, 'muse', 'muse:unknown', '2026-09-02T09:00:00Z', ?, NULL,
                200, 0, 0, 0, 50, NULL, 0, 1, NULL, ?, '2026-09-02T09:01:00Z')
            """,
            (src, f"ms-{idx}", rid),
        )
        conn.execute(
            "INSERT INTO coverage_gap_events(raw_id, source, tool_key, model_key, occurred_at, issue) "
            "VALUES(?, 'muse', 'muse', 'muse:unknown', '2026-09-02T09:00:00Z', 'unpriced')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO pricing_gap_events(raw_id, model_key, source, occurred_at) "
            "VALUES(?, 'muse:unknown', ?, '2026-09-02T09:00:00Z')",
            (rid, src),
        )
    conn.execute(
        "INSERT INTO pricing_gaps(model_key, source, first_seen_at, last_seen_at, occurrences, sample_raw_id) "
        "VALUES('muse:unknown', 'muse_local', '2026-09-02T09:00:00Z', '2026-09-02T09:00:00Z', 2, 'muse:rollup:0')"
    )
    # 3. Grok per-call + completed turn rows (with grok_turn_elapsed_ms)
    for rid, at, inp, out, model, elapsed in (
        ("grok-local:call-1", "2026-09-03T10:00:05Z", 100, 20, "grok-4.7", None),
        ("grok-native-usage:turn-1", "2026-09-03T10:00:10Z", 300, 40, "supergrok:grok-4.7-build", 60_000),
    ):
        conn.execute(
            """
            INSERT INTO unpriced_usage_events(
                source, tool_key, model_key, occurred_at, session_id, project,
                input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
                output_tokens, reasoning_tokens, unclassified_tokens, telemetry_complete,
                cost_usd, raw_id, ingested_at, grok_turn_elapsed_ms
            ) VALUES('grok_local', 'grok', ?, ?, 'grok-sess-1', NULL,
                ?, 0, 0, 0, ?, NULL, 0, 1, NULL, ?, '2026-09-03T10:01:00Z', ?)
            """,
            (model, at, inp, out, rid, elapsed),
        )
    # 4. Quotas + agent_runs (m: id and cursor id)
    conn.execute(
        "INSERT INTO quotas(provider_key, limit_key, label, used, allowance, unit, pct, resets_at, source, is_payg, polled_at) "
        "VALUES('cursor', 'monthly', 'Cursor', 5, 100, 'requests', 5.0, NULL, 'cursor_admin', 0, '2026-09-04T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO quotas(provider_key, limit_key, label, used, allowance, unit, pct, resets_at, source, is_payg, polled_at) "
        "VALUES('openai', 'rpm', 'OpenAI', 10, 100, 'requests', 10.0, NULL, 'openai_admin', 1, '2026-09-04T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO agent_runs(id, name, model_key, state, started_at, last_seen_at) "
        "VALUES('m:laptop-1:codex:job-1', 'Sensitive Local Repo Name', 'gpt-5.6-sol', 'complete', "
        "'2026-09-04T01:00:00Z', '2026-09-04T01:05:00Z')"
    )
    conn.execute(
        "INSERT INTO agent_runs(id, name, model_key, state, started_at, last_seen_at) "
        "VALUES('cursor:job-1', 'Cursor job', 'cursor:grok-4.6', 'complete', "
        "'2026-09-04T01:00:00Z', '2026-09-04T01:05:00Z')"
    )
    # 5. Ingest runs with secret errors needing redaction + cursor ingest run
    conn.execute(
        "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written, error) "
        "VALUES('cursor_admin', '2026-09-04T02:00:00Z', '2026-09-04T02:01:00Z', 'failed', 0, 'old error')"
    )
    conn.execute(
        "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written, error) "
        "VALUES('openai_admin', '2026-09-04T03:00:00Z', '2026-09-04T03:01:00Z', 'failed', 0, "
        "'HTTP 401 Authorization: Bearer sk-proj-supersecret1234567890')"
    )
    # 6. Provider cost buckets (unscoped + scoped twins + cursor)
    for src, rid, org in (
        ("cursor_admin", "cur:bucket:1", None),
        ("openai_admin", "oai:bucket:2026-09-01", None),
        ("openai_admin", "oai:bucket:2026-09-01:org:org-abc", "org-abc"),
    ):
        conn.execute(
            "INSERT INTO provider_cost_buckets(source, starting_at, ending_at, project_id, line_item, model_key, cost_usd, organization_scope, raw_id, ingested_at) "
            "VALUES(?, '2026-09-01T00:00:00Z', '2026-09-02T00:00:00Z', NULL, 'tokens', 'gpt-5', 1.25, ?, ?, '2026-09-01T12:00:00Z')",
            (src, org, rid),
        )
    # 7. Seeded random normal usage events
    for i in range(8):
        conn.execute(
            """
            INSERT INTO usage_events(
                source, tool_key, model_key, occurred_at, session_id, project,
                input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
                output_tokens, reasoning_tokens, cost_usd, computed_cost_usd, is_exact,
                raw_id, ingested_at
            ) VALUES('codex_local', 'codex', 'gpt-5.6-sol', ?, ?, ?, ?, 0, 0, 0, ?, NULL, NULL, ?, 1, ?, ?)
            """,
            (
                f"2026-09-0{rng.randint(1, 9)}T12:00:00Z",
                f"rand-s-{i}",
                f"proj-{rng.randint(1, 3)}",
                rng.randint(100, 1000),
                rng.randint(10, 200),
                round(rng.uniform(0.001, 0.5), 4),
                f"rand-usage-{seed}-{i}",
                "2026-09-10T00:00:00Z",
            ),
        )
    # 8. Legacy app_meta keys + spoke sync error needing redaction
    conn.execute(
        "INSERT OR REPLACE INTO app_meta(key, value) VALUES(?, ?)",
        ("usage.alias.v1:codex:" + ("c" * 64), json.dumps({"canonical": "x1"})),
    )
    conn.execute(
        "INSERT OR REPLACE INTO app_meta(key, value) VALUES(?, ?)",
        ("usage.identity.v1:cursor:" + ("d" * 64), json.dumps({"identity": "cur1"})),
    )
    conn.execute(
        "INSERT OR REPLACE INTO app_meta(key, value) VALUES(?, ?)",
        (
            "app_setup.v1",
            json.dumps({"spokeConfig": {"lastSyncError": "Bearer sk-spoke-secret-9999999999"}}),
        ),
    )


def _prepare_legacy_schema(seed_path: Path, kind: str) -> None:
    rng = random.Random(42)
    if kind == "v7":
        make_legacy_v7_database(seed_path)
        _checkpoint_and_close(seed_path)
        with sqlite3.connect(seed_path) as raw:
            _seed_v7_edge_cases(raw, rng)
        _checkpoint_and_close(seed_path)
    elif kind == "v8":
        make_legacy_v8_database(seed_path)
        _checkpoint_and_close(seed_path)
        with sqlite3.connect(seed_path) as raw:
            _seed_v8_edge_cases(raw, rng)
        _checkpoint_and_close(seed_path)
    elif kind == "v8_old_ingest_runs":
        make_legacy_v8_database(seed_path)
        _checkpoint_and_close(seed_path)
        with sqlite3.connect(seed_path) as raw:
            _seed_v8_edge_cases(raw, rng)
            raw.execute(
                """
                CREATE TABLE ingest_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT NOT NULL CHECK (status IN ('running', 'success', 'failed', 'skipped')),
                    events_written INTEGER NOT NULL DEFAULT 0,
                    error TEXT
                )
                """
            )
            raw.execute(
                "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written, error) "
                "VALUES('codex_local', '2026-08-30T10:00:00Z', '2026-08-30T10:01:00Z', 'success', 3, NULL)"
            )
        _checkpoint_and_close(seed_path)
    elif kind == "stale_activity":
        conn = sqlite3.connect(seed_path)
        try:
            conn.executescript(STALE_ACTIVITY_SQL)
            conn.execute(
                "INSERT INTO quotas(tool_key, name, unit, allowance, used, pct, resets_at, source, captured_at, raw_id) "
                "VALUES('codex', 'Codex', 'pct', 100, 10, 10.0, NULL, 'codex_local', '2026-08-30T00:00:00Z', 'q:stale')"
            )
            conn.execute(
                "INSERT INTO agent_runs(source, tool_key, run_id, session_id, project, model_key, started_at, ended_at, raw_id, ingested_at) "
                "VALUES('traycer', 'traycer', 'r1', NULL, NULL, 'gpt-5', '2026-08-30T00:00:00Z', NULL, 'ar:stale', '2026-08-30T00:00:00Z')"
            )
            conn.commit()
        finally:
            conn.close()
    elif kind == "activity_only":
        conn = sqlite3.connect(seed_path)
        try:
            conn.executescript(
                """
                CREATE TABLE quotas (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider_key TEXT NOT NULL,
                    limit_key TEXT NOT NULL,
                    label TEXT NOT NULL,
                    used REAL,
                    allowance REAL,
                    unit TEXT NOT NULL,
                    pct REAL,
                    resets_at TEXT,
                    source TEXT NOT NULL,
                    is_payg BOOLEAN CHECK (is_payg IS NULL OR is_payg IN (0, 1)),
                    polled_at TEXT NOT NULL,
                    UNIQUE(provider_key, limit_key, polled_at)
                );
                CREATE TABLE agent_runs (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    model_key TEXT,
                    state TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                );
                INSERT INTO quotas(provider_key, limit_key, label, used, allowance, unit, pct, resets_at, source, is_payg, polled_at)
                VALUES('openai', 'rpm', 'RPM', 10, 100, 'req', 10.0, NULL, 'openai_admin', 1, '2026-08-31T00:00:00Z');
                INSERT INTO agent_runs(id, name, model_key, state, started_at, last_seen_at)
                VALUES('m:laptop:codex:act-1', 'Secret Title', 'gpt-5.6-sol', 'running', '2026-08-31T00:00:00Z', '2026-08-31T00:01:00Z');
                """
            )
            conn.commit()
        finally:
            conn.close()
    elif kind == "zero_table":
        seed_path.write_bytes(b"")
    elif kind == "v9_rollback":
        new_db._initialize_base(seed_path)
        with new_db.connect(seed_path) as conn:
            conn.execute("UPDATE app_meta SET value='9' WHERE key='schema_version'")
            conn.execute(
                "INSERT INTO subscriptions(name, tool_key, amount_usd, cadence, start_date, end_date) "
                "VALUES('Legacy', 'codex', 100, 'monthly', '2026-09-01', '2026-09-20')"
            )
            conn.execute(
                "INSERT INTO subscription_daily_costs(subscription_id, tool_key, date, cost_usd, raw_id) "
                "VALUES(1, 'codex', '2026-09-01', 5.0, 'sub:1:2026-09-01')"
            )
            _seed_rich_current_edges(conn, seed=9)
        _checkpoint_and_close(seed_path)
    elif kind == "v10_rollback":
        new_db.initialize(seed_path)
        with new_db.connect(seed_path) as conn:
            conn.execute("UPDATE app_meta SET value='10' WHERE key='schema_version'")
            for trigger in (
                "cache_usage_events_insert",
                "cache_usage_events_update",
                "cache_usage_events_delete",
                "cache_unpriced_usage_events_insert",
                "cache_unpriced_usage_events_update",
                "cache_unpriced_usage_events_delete",
                "cache_staged_insert",
                "cache_staged_delete",
                "cache_staged_rename",
            ):
                conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            conn.execute("DROP TABLE IF EXISTS usage_cache_revisions")
            conn.execute("DELETE FROM app_meta WHERE key='cache.usage-revisions.v1'")
            conn.execute("DROP INDEX IF EXISTS idx_usage_events_epoch")
            conn.execute("ALTER TABLE usage_events DROP COLUMN occurred_epoch_us")
            conn.execute(
                """
                INSERT INTO usage_events(
                    source, tool_key, model_key, occurred_at, session_id, project,
                    input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
                    output_tokens, reasoning_tokens, cost_usd, computed_cost_usd, is_exact,
                    raw_id, ingested_at
                ) VALUES('codex_local', 'codex', 'gpt-6-astra', '2026-09-01T12:00:00.500000+00:00',
                    's-v10', NULL, 1000, 0, 0, 0, 200, NULL, NULL, 0.01, 1,
                    'v10:mixed-precision', '2026-09-01T12:00:01Z')
                """
            )
            _seed_rich_current_edges(conn, seed=10)
        _checkpoint_and_close(seed_path)
    elif kind == "v11_rollback":
        new_db.initialize(seed_path)
        with new_db.connect(seed_path) as conn:
            conn.execute("UPDATE app_meta SET value='11' WHERE key='schema_version'")
            for tbl in ("usage_changes", "usage_change_marks", "sync_usage_receipts", "sync_usage_conflicts"):
                conn.execute(f"DROP TABLE IF EXISTS {tbl}")
            for tbl in ("usage_events", "unpriced_usage_events"):
                for act in ("insert", "update", "delete", "rename"):
                    conn.execute(f"DROP TRIGGER IF EXISTS journal_{tbl}_{act}")
            conn.execute("DELETE FROM app_meta WHERE key LIKE 'usage_changes.%'")
            _seed_rich_current_edges(conn, seed=11)
        _checkpoint_and_close(seed_path)
    elif kind == "v12_rollback":
        new_db.initialize(seed_path)
        with new_db.connect(seed_path) as conn:
            _seed_rich_current_edges(conn, seed=12)
            conn.execute("ALTER TABLE usage_events DROP COLUMN grok_turn_elapsed_ms")
            conn.execute("ALTER TABLE unpriced_usage_events DROP COLUMN grok_turn_elapsed_ms")
            conn.execute("UPDATE app_meta SET value='12' WHERE key='schema_version'")
        _checkpoint_and_close(seed_path)
    else:
        raise AssertionError(f"unknown schema kind: {kind}")


# ---------------------------------------------------------------------------
# Area A: _initialize_steps, initialize, _INITIALIZE_ONCE_MARKERS, usage_keys
# ---------------------------------------------------------------------------


def test_initialize_once_markers_match() -> None:
    assert old_db._INITIALIZE_ONCE_MARKERS == new_db._INITIALIZE_ONCE_MARKERS
    assert len(new_db._INITIALIZE_ONCE_MARKERS) == 15


def test_fixture_is_the_merged_base_db_module() -> None:
    """The old module is the recorded git blob: db.py of #69 + #70 without this branch."""
    data = _FIXTURE_PATH.read_bytes()
    digest = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
    assert digest == _FIXTURE_BLOB
    assert Path(old_db.__file__) == _FIXTURE_PATH
    # It carries #70's restructuring and #69's index, and none of this branch's helpers.
    for name in (
        "_initialize_fresh_steps_in_one_tx",
        "_apply_sync_storage",
        "_apply_usage_change_journal",
        "_apply_usage_cache_revisions",
    ):
        assert callable(getattr(old_db, name))
    assert "idx_unpriced_usage_session" in old_db.REQUIRED_SCHEMA_OBJECTS
    for name in ("_table_exists", "_INITIALIZE_ONCE_STEPS", "_rebuild_transaction"):
        assert not hasattr(old_db, name)


def test_initialize_steps_looks_up_each_step_at_call_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A patched ``db.<step>`` redirects ``initialize()``, as it did when the steps were inline."""
    _freeze_env(monkeypatch)
    db_path = tmp_path / "spend.db"
    new_db.initialize(db_path)
    with new_db.connect(db_path) as conn:
        conn.execute("DELETE FROM app_meta WHERE key='repair.grok_call_dedupe.v1'")
    _checkpoint_and_close(db_path)

    calls: list[Path] = []

    def _record(path: Path) -> int:
        calls.append(Path(path))
        return 0

    monkeypatch.setattr(new_db, "dedupe_grok_calls", _record)
    new_db.initialize(db_path)
    assert calls == [db_path]

    # Every step is stored by name and looked up in the module when it runs.
    for _markers, step in new_db._INITIALIZE_ONCE_STEPS:
        assert isinstance(step, str)
        assert callable(getattr(new_db, step))

    # The two steps from modules that import ``connect`` import it inside the call.
    for wrapper, module_name, target in (
        ("_ensure_provider_cost_journal", "spend_app.provider_cost_sync", "ensure_provider_cost_journal"),
        ("_scrub_synced_activity_titles", "spend_app.sync_privacy", "scrub_synced_activity_titles"),
    ):
        assert dict((m[0], s) for m, s in new_db._INITIALIZE_ONCE_STEPS if len(m) == 1)[
            {"_ensure_provider_cost_journal": "provider_cost_changes.initialized.v1",
             "_scrub_synced_activity_titles": "sync.activity_tool_labels.v1"}[wrapper]
        ] == wrapper
        monkeypatch.setattr(importlib.import_module(module_name), target, _record)
        calls.clear()
        getattr(new_db, wrapper)(db_path)
        assert calls == [db_path]


@pytest.mark.parametrize(
    "kind",
    [
        "v7",
        "v8",
        "v8_old_ingest_runs",
        "stale_activity",
        "activity_only",
        "zero_table",
        "v9_rollback",
        "v10_rollback",
        "v11_rollback",
        "v12_rollback",
    ],
)
def test_initialize_steps_legacy_schemas_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _freeze_env(monkeypatch)
    seed_db = tmp_path / "seed" / "spend.db"
    seed_db.parent.mkdir(parents=True, exist_ok=True)
    _prepare_legacy_schema(seed_db, kind)

    old_file = _copy_db_clean(seed_db, tmp_path / "old" / "spend.db")
    new_file = _copy_db_clean(seed_db, tmp_path / "new" / "spend.db")

    old_db._initialize_steps(old_file)
    new_db._initialize_steps(new_file)
    assert _snapshot_db(old_file) == _snapshot_db(new_file)

    # Second initialization on the already-current database must also match.
    old_db._initialize_steps(old_file)
    new_db._initialize_steps(new_file)
    assert _snapshot_db(old_file) == _snapshot_db(new_file)


@pytest.mark.parametrize("kind", ["zero_table", "v8", "v10_rollback"])
def test_initialize_full_and_second_pass_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _freeze_env(monkeypatch)
    seed_db = tmp_path / "seed" / "spend.db"
    seed_db.parent.mkdir(parents=True, exist_ok=True)
    _prepare_legacy_schema(seed_db, kind)

    old_file = _copy_db_clean(seed_db, tmp_path / "old" / "spend.db")
    new_file = _copy_db_clean(seed_db, tmp_path / "new" / "spend.db")

    old_db.initialize(old_file)
    new_db.initialize(new_file)
    assert _snapshot_db(old_file) == _snapshot_db(new_file)

    old_db.initialize(old_file)
    new_db.initialize(new_file)
    assert _snapshot_db(old_file) == _snapshot_db(new_file)


def _prepare_current_with_removed_markers(seed_db: Path, removed_markers: set[str]) -> None:
    new_db.initialize(seed_db)
    with new_db.connect(seed_db) as conn:
        _seed_rich_current_edges(conn, seed=77)
        if "quotas.origin_uniqueness.v1" in removed_markers:
            conn.execute("DROP TABLE quotas")
            conn.execute(
                """
                CREATE TABLE quotas (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider_key TEXT NOT NULL,
                    limit_key TEXT NOT NULL,
                    label TEXT NOT NULL,
                    used REAL,
                    allowance REAL,
                    unit TEXT NOT NULL,
                    pct REAL,
                    resets_at TEXT,
                    source TEXT NOT NULL,
                    is_payg BOOLEAN CHECK (is_payg IS NULL OR is_payg IN (0, 1)),
                    polled_at TEXT NOT NULL,
                    UNIQUE(provider_key, limit_key, polled_at)
                )
                """
            )
            conn.execute(
                "INSERT INTO quotas(provider_key, limit_key, label, used, allowance, unit, pct, resets_at, source, is_payg, polled_at) "
                "VALUES('openai', 'rpm', 'OpenAI', 10, 100, 'requests', 10.0, NULL, 'openai_admin', 1, '2026-09-04T00:00:00Z')"
            )
        if "quotas.observed_at.v1" in removed_markers:
            # Recreate quotas without observed_at when testing that migration step.
            cols = {row[1] for row in conn.execute("PRAGMA table_info('quotas')")}
            if "observed_at" in cols:
                conn.execute("ALTER TABLE quotas DROP COLUMN observed_at")
        if "cache.usage-revisions.v1" in removed_markers:
            for trigger in (
                "cache_usage_events_insert",
                "cache_usage_events_update",
                "cache_usage_events_delete",
                "cache_unpriced_usage_events_insert",
                "cache_unpriced_usage_events_update",
                "cache_unpriced_usage_events_delete",
                "cache_staged_insert",
                "cache_staged_delete",
                "cache_staged_rename",
            ):
                conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            conn.execute("DROP TABLE IF EXISTS usage_cache_revisions")
        if "usage_changes.initialized.v1" in removed_markers:
            conn.execute("DELETE FROM usage_change_marks")
            conn.execute("DELETE FROM usage_changes")
        for key in removed_markers:
            conn.execute("DELETE FROM app_meta WHERE key=?", (key,))
    _checkpoint_and_close(seed_db)


@pytest.mark.parametrize("marker", list(new_db._INITIALIZE_ONCE_MARKERS))
def test_initialize_steps_each_missing_marker_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    _freeze_env(monkeypatch)
    seed_db = tmp_path / "seed" / "spend.db"
    seed_db.parent.mkdir(parents=True, exist_ok=True)
    _prepare_current_with_removed_markers(seed_db, {marker})

    old_file = _copy_db_clean(seed_db, tmp_path / "old" / "spend.db")
    new_file = _copy_db_clean(seed_db, tmp_path / "new" / "spend.db")

    old_db._initialize_steps(old_file)
    new_db._initialize_steps(new_file)
    assert _snapshot_db(old_file) == _snapshot_db(new_file)

    old_db._initialize_steps(old_file)
    new_db._initialize_steps(new_file)
    assert _snapshot_db(old_file) == _snapshot_db(new_file)


@pytest.mark.parametrize("seed", [101, 202, 303, 404, 505])
def test_initialize_steps_random_marker_subsets_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    _freeze_env(monkeypatch)
    rng = random.Random(seed)
    all_markers = list(new_db._INITIALIZE_ONCE_MARKERS)
    subset = set(rng.sample(all_markers, k=rng.randint(2, 8)))

    seed_db = tmp_path / "seed" / "spend.db"
    seed_db.parent.mkdir(parents=True, exist_ok=True)
    _prepare_current_with_removed_markers(seed_db, subset)

    old_file = _copy_db_clean(seed_db, tmp_path / "old" / "spend.db")
    new_file = _copy_db_clean(seed_db, tmp_path / "new" / "spend.db")

    old_db._initialize_steps(old_file)
    new_db._initialize_steps(new_file)
    assert _snapshot_db(old_file) == _snapshot_db(new_file)

    old_db._initialize_steps(old_file)
    new_db._initialize_steps(new_file)
    assert _snapshot_db(old_file) == _snapshot_db(new_file)


def test_migrate_usage_keys_step_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze_env(monkeypatch)
    # 1. Missing file and DB lacking app_meta
    assert old_db.migrate_usage_keys_step(tmp_path / "missing_old.db") == 0
    assert new_db.migrate_usage_keys_step(tmp_path / "missing_new.db") == 0

    no_meta_seed = tmp_path / "no_meta.db"
    with sqlite3.connect(no_meta_seed) as raw:
        raw.execute("CREATE TABLE other(x INTEGER)")
    _checkpoint_and_close(no_meta_seed)
    old_nm = _copy_db_clean(no_meta_seed, tmp_path / "old_nm" / "spend.db")
    new_nm = _copy_db_clean(no_meta_seed, tmp_path / "new_nm" / "spend.db")
    assert old_db.migrate_usage_keys_step(old_nm) == 0
    assert new_db.migrate_usage_keys_step(new_nm) == 0
    assert _snapshot_db(old_nm) == _snapshot_db(new_nm)

    # 2. Populated DB with both compressed (>160 chars) and uncompressed legacy keys
    seed_db = tmp_path / "seed" / "spend.db"
    seed_db.parent.mkdir(parents=True, exist_ok=True)
    new_db.initialize(seed_db)
    with new_db.connect(seed_db) as conn:
        conn.execute("DELETE FROM app_meta WHERE key=?", (new_db.USAGE_KEYS_MARKER,))
        for i in range(11):
            digest = f"{i:064x}"
            prefix = "usage.alias.v1:codex:" if i % 2 == 0 else "usage.identity.v1:claude:"
            payload = {"idx": i, "pad": ("z" * 200) if i % 3 == 0 else "short"}
            conn.execute(
                "INSERT INTO app_meta(key, value) VALUES(?, ?)",
                (prefix + digest, json.dumps(payload)),
            )
    _checkpoint_and_close(seed_db)

    old_file = _copy_db_clean(seed_db, tmp_path / "old" / "spend.db")
    new_file = _copy_db_clean(seed_db, tmp_path / "new" / "spend.db")
    while True:
        r_old = old_db.migrate_usage_keys_step(old_file, limit=4)
        r_new = new_db.migrate_usage_keys_step(new_file, limit=4)
        assert r_old == r_new
        assert _snapshot_db(old_file) == _snapshot_db(new_file)
        if r_new == 0:
            break
    assert old_db.migrate_usage_keys_step(old_file, limit=4) == 0
    assert new_db.migrate_usage_keys_step(new_file, limit=4) == 0


# ---------------------------------------------------------------------------
# Area B: Retention prunes
# ---------------------------------------------------------------------------


def _seed_retention_database(seed_db: Path, seed: int) -> None:
    rng = random.Random(seed)
    new_db.initialize(seed_db)
    anchor = _FROZEN_DT
    fmt_choices = [
        lambda dt: dt.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        lambda dt: dt.astimezone(UTC).isoformat(),
        lambda dt: dt.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat(),
        lambda dt: dt.astimezone(timezone(timedelta(hours=-4))).isoformat(),
        lambda dt: dt.astimezone(UTC).replace(tzinfo=None).isoformat(),
    ]
    with new_db.connect(seed_db) as conn:
        # 1. ingest_runs: dormant source <= keep, active source > keep straddling boundaries
        for i, hrs in enumerate([10, 48, 72]):
            at = (anchor - timedelta(hours=hrs)).isoformat().replace("+00:00", "Z")
            conn.execute(
                "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written, error) "
                "VALUES('dormant_src', ?, ?, 'success', 1, NULL)",
                (at, at),
            )
        for i in range(18):
            offset_h = rng.choice([0, 23, 24, 25, 48, 72, 120])
            dt = anchor - timedelta(hours=offset_h, microseconds=rng.choice([0, 1, -1, 5000]))
            at = rng.choice(fmt_choices)(dt)
            conn.execute(
                "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written, error) "
                "VALUES(?, ?, ?, ?, ?, NULL)",
                (rng.choice(["codex_local", "claude_local"]), at, at, rng.choice(["success", "failed"]), i),
            )
        # 2. quotas & quota_pace_samples across lanes & boundaries
        for lane in ("lane_a", "lane_b"):
            for i in range(12):
                dt = anchor - timedelta(days=rng.choice([0, 6, 7, 8, 29, 30, 31, 90]), microseconds=rng.choice([0, 1]))
                polled = rng.choice(fmt_choices)(dt)
                conn.execute(
                    "INSERT OR IGNORE INTO quotas(provider_key, limit_key, label, used, allowance, unit, pct, resets_at, source, is_payg, polled_at) "
                    "VALUES('openai', ?, 'Limit', ?, 100, 'req', 10.0, NULL, ?, 0, ?)",
                    (lane, float(i), f"src_{i % 2}", polled),
                )
        for i in range(12):
            dt = anchor - timedelta(days=rng.choice([1, 7, 29, 30, 31, 60]))
            conn.execute(
                "INSERT INTO quota_pace_samples(provider_key, limit_key, pct, resets_at, sampled_at) "
                "VALUES('openai', 'rpm', 50.0, NULL, ?)",
                (rng.choice(fmt_choices)(dt),),
            )
        # 3. balance_samples
        for i in range(12):
            dt = anchor - timedelta(days=rng.choice([5, 30, 89, 90, 91, 180]))
            conn.execute(
                "INSERT INTO balance_samples(provider_key, source, usd, sampled_at) "
                "VALUES('openai', 'openai_admin', ?, ?)",
                (10.0 + i, rng.choice(fmt_choices)(dt)),
            )
        # 4. owner_sessions (expired, revoked, neither)
        for i in range(10):
            dt_old = rng.choice(fmt_choices)(anchor - timedelta(days=45))
            dt_new = rng.choice(fmt_choices)(anchor - timedelta(days=2))
            conn.execute(
                "INSERT INTO owner_sessions(id, owner_id, role, token_hash, created_at, last_used_at, expires_at, revoked_at, device_label) "
                "VALUES(?, 'o1', 'owner', 'h', ?, ?, ?, ?, 'dev')",
                (
                    f"osess-{seed}-{i}",
                    dt_old,
                    dt_old,
                    dt_old if i % 2 == 0 else dt_new,
                    dt_old if i % 3 == 0 else None,
                ),
            )
        # 5. app_meta attention.v1.request.* (timestamped + unparseable + naive + offset + non-JSON + legacy)
        #    and connections.v2 requests (> max_connection_requests)
        old_dt = anchor - timedelta(days=40)
        fresh_dt = anchor - timedelta(days=2)
        old_iso = old_dt.isoformat().replace("+00:00", "Z")
        fresh_iso = fresh_dt.isoformat().replace("+00:00", "Z")
        old_naive = old_dt.astimezone(UTC).replace(tzinfo=None).isoformat()
        fresh_naive = fresh_dt.astimezone(UTC).replace(tzinfo=None).isoformat()
        old_offset = old_dt.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat()
        fresh_offset = fresh_dt.astimezone(timezone(timedelta(hours=-4))).isoformat()
        attention_rows = [
            ("attention.v1.request.expired_utc", json.dumps({"at": old_iso})),
            ("attention.v1.request.fresh_utc", json.dumps({"at": fresh_iso})),
            ("attention.v1.request.bad_at", json.dumps({"at": "not-a-timestamp"})),
            ("attention.v1.request.naive_old", json.dumps({"at": old_naive})),
            ("attention.v1.request.naive_fresh", json.dumps({"at": fresh_naive})),
            ("attention.v1.request.offset_old", json.dumps({"at": old_offset})),
            ("attention.v1.request.offset_fresh", json.dumps({"at": fresh_offset})),
            ("attention.v1.request.bad_json", "not-json"),
            ("attention.v1.request.legacy_no_at", json.dumps({"resolvedAt": old_iso, "createdAt": old_iso})),
        ]
        for key, value in attention_rows:
            conn.execute("INSERT INTO app_meta(key, value) VALUES(?, ?)", (key, value))
        conn.execute(
            "INSERT OR REPLACE INTO app_meta(key, value) VALUES('connections.v2', ?)",
            (
                json.dumps(
                    {
                        "requests": {
                            f"req-{i}": {"at": old_iso if i < 3 else fresh_iso}
                            for i in range(5)
                        },
                        "paired": {"hub-1": {"name": "Office Hub"}},
                    }
                ),
            ),
        )
        # 6. usage_changes + usage_change_marks + sync.cursor.v1:*
        for i in range(1, 16):
            raw_id = f"ev:{i % 5}"  # deliberate duplicate raw_ids to test compaction
            conn.execute("INSERT INTO usage_changes(seq, raw_id) VALUES(?, ?)", (i, raw_id))
            conn.execute(
                "UPDATE usage_change_marks SET mark=? WHERE seq=?",
                (f"{i:032x}", i),
            )
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES('sync.cursor.v1:m1', ?)",
            (json.dumps({"seq": 10}),),
        )
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES('sync.cursor.v1:m2', ?)",
            (json.dumps({"seq": 7}),),
        )
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES('sync.cursor.v1:m3', 'not-a-seq')"
        )
    _checkpoint_and_close(seed_db)


@pytest.mark.parametrize(
    "now_arg",
    [
        "2026-09-15T12:34:56Z",
        "2026-09-15T12:34:56+00:00",
        "2026-09-15T18:04:56+05:30",
        "2026-09-15T08:34:56-04:00",
        "2026-09-15T12:34:56",
        "2026-09-15T12:34:56.789012Z",
        "2026-09-15T18:04:56.789012+05:30",
        None,
    ],
)
@pytest.mark.parametrize("keep_count", [1, 2])
def test_retention_prunes_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, now_arg: str | None, keep_count: int
) -> None:
    _freeze_env(monkeypatch)
    seed_db = tmp_path / "seed" / "spend.db"
    seed_db.parent.mkdir(parents=True, exist_ok=True)
    _seed_retention_database(seed_db, seed=keep_count * 17)

    old_file = _copy_db_clean(seed_db, tmp_path / "old" / "spend.db")
    new_file = _copy_db_clean(seed_db, tmp_path / "new" / "spend.db")

    with old_db.connect(old_file) as c_old, new_db.connect(new_file) as c_new:
        r1_old = old_db.prune_ingest_runs(c_old, retention_hours=24, keep_per_source=keep_count, now=now_arg)
        r1_new = new_db.prune_ingest_runs(c_new, retention_hours=24, keep_per_source=keep_count, now=now_arg)
        assert r1_old == r1_new

        r2_old = old_db.prune_quotas(c_old, retention_days=7, keep_per_lane=keep_count, now=now_arg)
        r2_new = new_db.prune_quotas(c_new, retention_days=7, keep_per_lane=keep_count, now=now_arg)
        assert r2_old == r2_new

        r3_old = old_db.prune_retention_tables(
            c_old,
            balance_retention_days=30,
            session_retention_days=30,
            request_retention_days=30,
            max_connection_requests=2,
            now=now_arg,
        )
        r3_new = new_db.prune_retention_tables(
            c_new,
            balance_retention_days=30,
            session_retention_days=30,
            request_retention_days=30,
            max_connection_requests=2,
            now=now_arg,
        )
        assert r3_old == r3_new
        assert r3_old["connection_requests"] == 3
        assert r3_old["attention_requests"] == 4
        assert r3_new["connection_requests"] == 3
        assert r3_new["attention_requests"] == 4

        r4_old = old_db.prune_usage_changes(c_old)
        r4_new = new_db.prune_usage_changes(c_new)
        assert r4_old == r4_new

    assert _snapshot_db(old_file) == _snapshot_db(new_file)


def test_retention_prunes_missing_tables_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze_env(monkeypatch)
    # 1. Empty 0-table database
    empty_seed = tmp_path / "empty.db"
    sqlite3.connect(empty_seed).close()
    old_e = _copy_db_clean(empty_seed, tmp_path / "old_e" / "spend.db")
    new_e = _copy_db_clean(empty_seed, tmp_path / "new_e" / "spend.db")

    with old_db.connect(old_e) as c_old, new_db.connect(new_e) as c_new:
        assert old_db.prune_ingest_runs(c_old) == new_db.prune_ingest_runs(c_new) == 0
        assert old_db.prune_quotas(c_old) == new_db.prune_quotas(c_new) == 0
        assert old_db.prune_retention_tables(c_old) == new_db.prune_retention_tables(c_new)
        assert old_db.prune_usage_changes(c_old) == new_db.prune_usage_changes(c_new) == 0
    assert _snapshot_db(old_e) == _snapshot_db(new_e)

    # 2. Partial tables: usage_changes without app_meta, quota_pace_samples without quotas
    partial_seed = tmp_path / "partial.db"
    with sqlite3.connect(partial_seed) as raw:
        raw.executescript(
            """
            CREATE TABLE quota_pace_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider_key TEXT NOT NULL,
                limit_key TEXT NOT NULL,
                pct REAL NOT NULL,
                resets_at TEXT,
                sampled_at TEXT NOT NULL
            );
            INSERT INTO quota_pace_samples(provider_key, limit_key, pct, resets_at, sampled_at)
            VALUES('openai', 'rpm', 10.0, NULL, '2026-01-01T00:00:00Z');
            CREATE TABLE usage_changes (seq INTEGER PRIMARY KEY AUTOINCREMENT, raw_id TEXT NOT NULL);
            INSERT INTO usage_changes(seq, raw_id) VALUES(1, 'a'), (2, 'a');
            """
        )
    _checkpoint_and_close(partial_seed)
    old_p = _copy_db_clean(partial_seed, tmp_path / "old_p" / "spend.db")
    new_p = _copy_db_clean(partial_seed, tmp_path / "new_p" / "spend.db")
    with old_db.connect(old_p) as c_old, new_db.connect(new_p) as c_new:
        assert old_db.prune_quotas(c_old, now="2026-09-15T00:00:00Z") == new_db.prune_quotas(
            c_new, now="2026-09-15T00:00:00Z"
        ) == 1
        assert old_db.prune_usage_changes(c_old) == new_db.prune_usage_changes(c_new) == 1
    assert _snapshot_db(old_p) == _snapshot_db(new_p)


# ---------------------------------------------------------------------------
# Area C: Rebuild frame (_rebuild_transaction and three rebuild functions)
# ---------------------------------------------------------------------------


def _seed_subscriptions_legacy(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tool_key TEXT NOT NULL,
                name TEXT NOT NULL,
                amount_usd REAL NOT NULL CHECK (amount_usd >= 0),
                cadence TEXT NOT NULL CHECK (cadence IN ('monthly', 'annual')),
                start_date TEXT NOT NULL,
                end_date TEXT,
                plan_id INTEGER
            );
            CREATE TABLE subscription_daily_costs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subscription_id INTEGER NOT NULL,
                tool_key TEXT NOT NULL,
                date TEXT NOT NULL,
                cost_usd REAL NOT NULL CHECK (cost_usd >= 0),
                raw_id TEXT NOT NULL UNIQUE,
                FOREIGN KEY(subscription_id) REFERENCES subscriptions(id)
            );
            INSERT INTO subscriptions(tool_key, name, amount_usd, cadence, start_date)
            VALUES('codex', 'Codex Pro', 20.0, 'monthly', '2026-08-01');
            INSERT INTO subscription_daily_costs(subscription_id, tool_key, date, cost_usd, raw_id)
            VALUES(1, 'codex', '2026-08-01', 0.66, 's:1:2026-08-01');
            """
        )
    _checkpoint_and_close(path)


def _seed_ingest_runs_legacy(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE ingest_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL CHECK (status IN ('running', 'success', 'failed', 'skipped')),
                events_written INTEGER NOT NULL DEFAULT 0,
                error TEXT
            );
            INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written, error)
            VALUES('codex_local', '2026-09-01T00:00:00Z', '2026-09-01T00:01:00Z', 'success', 5, NULL);
            """
        )
    _checkpoint_and_close(path)


def _seed_stale_activity(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(STALE_ACTIVITY_SQL)
        conn.execute(
            "INSERT INTO quotas(tool_key, name, unit, allowance, used, pct, resets_at, source, captured_at, raw_id) "
            "VALUES('codex', 'Codex', 'pct', 100, 10, 10.0, NULL, 'codex_local', '2026-09-01T00:00:00Z', 'q:1')"
        )
    _checkpoint_and_close(path)


def test_rebuild_functions_equivalence_and_spy_sequence(tmp_path: Path) -> None:
    builders = [
        ("subscriptions", _seed_subscriptions_legacy, "rebuild_subscriptions_for_quarterly", "subscriptions_rebuild"),
        ("ingest_runs", _seed_ingest_runs_legacy, "rebuild_ingest_runs_for_partial", "ingest_runs_rebuild"),
        ("activity", _seed_stale_activity, "ensure_activity_table_shapes", "DROP TABLE quotas"),
    ]
    for label, seed_fn, fn_name, sentinel_sql in builders:
        seed_db = tmp_path / label / "seed.db"
        seed_db.parent.mkdir(parents=True, exist_ok=True)
        seed_fn(seed_db)

        old_file = _copy_db_clean(seed_db, tmp_path / label / "old.db")
        new_file = _copy_db_clean(seed_db, tmp_path / label / "new.db")

        with old_db.connect(old_file) as raw_old, new_db.connect(new_file) as raw_new:
            spy_old = SpyConnection(raw_old)
            spy_new = SpyConnection(raw_new)
            getattr(old_db, fn_name)(spy_old)
            getattr(new_db, fn_name)(spy_new)

            assert spy_old.events == spy_new.events
            assert spy_new.events[1:]  # non-trivial sequence
            assert ("commit",) in spy_new.events
            fk_off_idx = spy_new.events.index(("execute", "PRAGMA foreign_keys=OFF"))
            begin_idx = spy_new.events.index(("execute", "BEGIN IMMEDIATE"))
            commit_idx = spy_new.events.index(("execute", "COMMIT"))
            fk_on_idx = spy_new.events.index(("execute", "PRAGMA foreign_keys=ON"))
            assert spy_new.events[fk_off_idx - 1] == ("commit",)
            assert fk_off_idx < begin_idx < commit_idx < fk_on_idx
            assert any(sentinel_sql in str(ev[1]) for ev in spy_new.events[begin_idx + 1 : commit_idx])
            assert raw_old.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert raw_new.execute("PRAGMA foreign_keys").fetchone()[0] == 1

        # Second call (no-op) and unnormalised sqlite_master.sql parity
        with old_db.connect(old_file) as raw_old, new_db.connect(new_file) as raw_new:
            spy_old2 = SpyConnection(raw_old)
            spy_new2 = SpyConnection(raw_new)
            getattr(old_db, fn_name)(spy_old2)
            getattr(new_db, fn_name)(spy_new2)
            assert spy_old2.events == spy_new2.events
        assert _snapshot_db(old_file) == _snapshot_db(new_file)


def test_rebuild_preexisting_tx_and_failure_rollback_equivalence(tmp_path: Path) -> None:
    # 1. Pre-existing uncommitted transaction is committed before rebuild runs.
    seed_sub = tmp_path / "pretx" / "seed.db"
    seed_sub.parent.mkdir(parents=True, exist_ok=True)
    _seed_subscriptions_legacy(seed_sub)
    old_pre = _copy_db_clean(seed_sub, tmp_path / "pretx" / "old.db")
    new_pre = _copy_db_clean(seed_sub, tmp_path / "pretx" / "new.db")

    for mod, db_file in ((old_db, old_pre), (new_db, new_pre)):
        with mod.connect(db_file) as conn:
            conn.execute(
                "INSERT INTO subscriptions(tool_key, name, amount_usd, cadence, start_date) "
                "VALUES('claude', 'Claude Pro', 20.0, 'monthly', '2026-09-01')"
            )
            mod.rebuild_subscriptions_for_quarterly(conn)
    assert _snapshot_db(old_pre) == _snapshot_db(new_pre)
    assert len(_snapshot_db(new_pre)["tables"]["subscriptions"]) == 2

    # 2. Failure paths for all three rebuild functions: exception propagates, ROLLBACK runs, FK back ON, state intact.
    # 2a. rebuild_subscriptions_for_quarterly natural FK violation failure path
    fk_seed = tmp_path / "fail_sub" / "seed.db"
    fk_seed.parent.mkdir(parents=True, exist_ok=True)
    _seed_subscriptions_legacy(fk_seed)
    with sqlite3.connect(fk_seed) as raw:
        raw.execute("PRAGMA journal_mode=WAL")
        raw.execute("PRAGMA foreign_keys=OFF")
        raw.execute(
            "INSERT INTO subscription_daily_costs(subscription_id, tool_key, date, cost_usd, raw_id) "
            "VALUES(9999, 'codex', '2026-09-02', 1.0, 'broken-fk')"
        )
        raw.commit()
    _checkpoint_and_close(fk_seed)

    old_fsub = _copy_db_clean(fk_seed, tmp_path / "fail_sub" / "old.db")
    new_fsub = _copy_db_clean(fk_seed, tmp_path / "fail_sub" / "new.db")
    before_sub = _snapshot_db(old_fsub, check_integrity=False)

    with old_db.connect(old_fsub) as raw_old, new_db.connect(new_fsub) as raw_new:
        spy_old = SpyConnection(raw_old)
        spy_new = SpyConnection(raw_new)
        with pytest.raises(RuntimeError, match="foreign key violations") as exc_old:
            old_db.rebuild_subscriptions_for_quarterly(spy_old)
        with pytest.raises(RuntimeError, match="foreign key violations") as exc_new:
            new_db.rebuild_subscriptions_for_quarterly(spy_new)
        assert str(exc_old.value) == str(exc_new.value)
        assert spy_old.events == spy_new.events
        assert ("execute", "ROLLBACK") in spy_new.events
        assert ("execute", "COMMIT") not in spy_new.events
        assert spy_new.events[-1] == ("execute", "PRAGMA foreign_keys=ON")
        assert raw_old.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert raw_new.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert _snapshot_db(old_fsub, check_integrity=False) == before_sub
    assert _snapshot_db(new_fsub, check_integrity=False) == before_sub

    # 2b. Injected failure mid-body for ingest_runs and activity shapes
    for label, seed_fn, fn_name, fail_substr in (
        ("fail_ingest", _seed_ingest_runs_legacy, "rebuild_ingest_runs_for_partial", "RENAME TO ingest_runs"),
        ("fail_activity", _seed_stale_activity, "ensure_activity_table_shapes", "DROP TABLE agent_runs"),
    ):
        s_db = tmp_path / label / "seed.db"
        s_db.parent.mkdir(parents=True, exist_ok=True)
        seed_fn(s_db)
        old_f = _copy_db_clean(s_db, tmp_path / label / "old.db")
        new_f = _copy_db_clean(s_db, tmp_path / label / "new.db")
        before = _snapshot_db(old_f)

        with old_db.connect(old_f) as raw_old, new_db.connect(new_f) as raw_new:
            spy_old = SpyConnection(raw_old, fail_on_substring=fail_substr)
            spy_new = SpyConnection(raw_new, fail_on_substring=fail_substr)
            with pytest.raises(sqlite3.OperationalError, match="injected failure") as exc_old:
                getattr(old_db, fn_name)(spy_old)
            with pytest.raises(sqlite3.OperationalError, match="injected failure") as exc_new:
                getattr(new_db, fn_name)(spy_new)
            assert str(exc_old.value) == str(exc_new.value)
            assert spy_old.events == spy_new.events
            assert ("execute", "ROLLBACK") in spy_new.events
            assert ("execute", "COMMIT") not in spy_new.events
            assert spy_new.events[-1] == ("execute", "PRAGMA foreign_keys=ON")
            assert raw_old.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert raw_new.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert _snapshot_db(old_f) == before
        assert _snapshot_db(new_f) == before


# ---------------------------------------------------------------------------
# Area D: Backup and recovery
# ---------------------------------------------------------------------------


def test_backup_database_equivalence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src.db"
    new_db.initialize(src)
    with new_db.connect(src) as conn:
        _seed_rich_current_edges(conn, seed=19)

    old_dst = old_db.backup_database(src, tmp_path / "old_out" / "backup.db")
    new_dst = new_db.backup_database(src, tmp_path / "new_out" / "backup.db")
    assert old_dst.name == new_dst.name
    assert _snapshot_db(old_dst) == _snapshot_db(new_dst)
    assert _snapshot_tree(tmp_path / "old_out") == _snapshot_tree(tmp_path / "new_out")

    # Failure during backup leaves zero temp files or -wal/-shm sidecars behind.
    for mod, side in ((old_db, "old_fail"), (new_db, "new_fail")):
        out_dir = tmp_path / side
        out_dir.mkdir()
        orig_replace = Path.replace

        def _fail_temp_replace(self_p: Path, dst: Path, _orig=orig_replace):
            if self_p.name.startswith(".burnrate-backup-"):
                Path(f"{self_p}-wal").write_bytes(b"tmp-wal")
                Path(f"{self_p}-shm").write_bytes(b"tmp-shm")
                raise OSError("disk full on replace")
            return _orig(self_p, dst)

        with monkeypatch.context() as m:
            m.setattr(Path, "replace", _fail_temp_replace)
            with pytest.raises(OSError, match="disk full on replace"):
                mod.backup_database(src, out_dir / "backup.db")
    assert _snapshot_tree(tmp_path / "old_fail") == _snapshot_tree(tmp_path / "new_fail") == {}


@pytest.mark.parametrize("keep_arg", [None, 2, 0])
def test_prune_automatic_backups_with_sidecars_equivalence(
    tmp_path: Path, keep_arg: int | None
) -> None:
    def _build_backup_dir(base: Path) -> Path:
        bdir = base / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        # Seed automatic backup files WITH companion -wal and -shm sidecars,
        # corrupt-* directories, and unrelated files that must survive.
        entries: list[tuple[str, bool, int]] = [
            ("auto-verified-20260901T000000Z.db", False, 1000),
            ("pre-cursor-removal-20260902T000000Z.db", False, 2000),
            ("before-machine-data-delete-20260903T000000Z", True, 3000),
            ("auto-verified-20260904T000000Z.db", False, 4000),
            ("corrupt-20260905T000000Z", True, 5000),
            ("unrelated.db", False, 500),
            ("notes.txt", False, 500),
        ]
        for name, is_dir, mtime in entries:
            target = bdir / name
            if is_dir:
                target.mkdir()
                (target / "spend.db").write_bytes(b"corrupt")
            else:
                target.write_bytes(b"payload-" + name.encode("ascii"))
                if name.endswith(".db") and name != "unrelated.db":
                    Path(f"{target}-wal").write_bytes(b"wal-bytes")
                    Path(f"{target}-shm").write_bytes(b"shm-bytes")
            os.utime(target, (mtime, mtime))
        return bdir

    # Missing dir first
    assert old_db.prune_automatic_backups(tmp_path / "absent_old") == 0
    assert new_db.prune_automatic_backups(tmp_path / "absent_new") == 0

    old_bdir = _build_backup_dir(tmp_path / "old")
    new_bdir = _build_backup_dir(tmp_path / "new")
    rem_old = old_db.prune_automatic_backups(old_bdir, keep=keep_arg)
    rem_new = new_db.prune_automatic_backups(new_bdir, keep=keep_arg)
    assert rem_old == rem_new
    assert _snapshot_tree(old_bdir) == _snapshot_tree(new_bdir)
    # Confirm sidecars of pruned .db files were also unlinked when pruning happened.
    if keep_arg == 0:
        assert not (new_bdir / "auto-verified-20260904T000000Z.db-wal").exists()
        assert not (new_bdir / "auto-verified-20260904T000000Z.db-shm").exists()


def test_is_verified_restore_candidate_equivalence(tmp_path: Path) -> None:
    valid = tmp_path / "valid.db"
    new_db.initialize(valid)
    with new_db.connect(valid) as conn:
        # WS2 (schema 14): stamp at the fixture version so both modules
        # accept this candidate (the fixture refuses newer schemas).
        conn.execute(
            "UPDATE app_meta SET value=? WHERE key='schema_version'",
            (str(old_db.SCHEMA_VERSION),),
        )
    _checkpoint_and_close(valid)

    missing_meta = tmp_path / "no_meta.db"
    with sqlite3.connect(missing_meta) as raw:
        raw.execute("CREATE TABLE t(x INTEGER)")
    _checkpoint_and_close(missing_meta)

    view_meta = tmp_path / "view_meta.db"
    with sqlite3.connect(view_meta) as raw:
        raw.execute("CREATE TABLE real_t(key TEXT, value TEXT)")
        raw.execute("INSERT INTO real_t VALUES('schema_version', ?)", (str(new_db.SCHEMA_VERSION),))
        raw.execute("CREATE VIEW app_meta AS SELECT key, value FROM real_t")
    _checkpoint_and_close(view_meta)

    future_ver = tmp_path / "future.db"
    new_db.initialize(future_ver)
    with new_db.connect(future_ver) as conn:
        conn.execute("UPDATE app_meta SET value='999' WHERE key='schema_version'")
    _checkpoint_and_close(future_ver)

    bad_ver = tmp_path / "bad_ver.db"
    new_db.initialize(bad_ver)
    with new_db.connect(bad_ver) as conn:
        conn.execute("UPDATE app_meta SET value='not-int' WHERE key='schema_version'")
    _checkpoint_and_close(bad_ver)

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite file at all" * 20)

    subdir = tmp_path / "adir"
    subdir.mkdir()

    for candidate, expected in (
        (valid, True),
        (missing_meta, False),
        (view_meta, False),
        (future_ver, False),
        (bad_ver, False),
        (corrupt, False),
        (subdir, False),
        (tmp_path / "nonexistent.db", False),
    ):
        assert old_db._is_verified_restore_candidate(candidate) is expected
        assert new_db._is_verified_restore_candidate(candidate) is expected


@pytest.mark.parametrize(
    "now_dt",
    [
        datetime(2026, 9, 15, 12, 0, 0, tzinfo=UTC),
        datetime(2026, 9, 15, 17, 30, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))),
        datetime(2026, 9, 15, 12, 0, 0),
        None,
    ],
)
def test_maybe_create_verified_backup_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, now_dt: datetime | None
) -> None:
    _freeze_env(monkeypatch)
    # 1. Missing db -> None
    assert old_db.maybe_create_verified_backup(tmp_path / "missing_o.db", now=now_dt) is None
    assert new_db.maybe_create_verified_backup(tmp_path / "missing_n.db", now=now_dt) is None

    # 2. Healthy DB with stale backups (including -wal/-shm sidecars) -> creates verified backup & prunes
    seed_db = tmp_path / "seed.db"
    new_db.initialize(seed_db)
    with new_db.connect(seed_db) as conn:
        _seed_rich_current_edges(conn, seed=31)
    _checkpoint_and_close(seed_db)

    old_dir = tmp_path / "old"
    new_dir = tmp_path / "new"
    old_file = _copy_db_clean(seed_db, old_dir / "spend.db")
    new_file = _copy_db_clean(seed_db, new_dir / "spend.db")

    for base in (old_dir, new_dir):
        bdir = base / "backups"
        bdir.mkdir()
        for idx in range(6):
            stale = bdir / f"auto-verified-2026090{idx}T000000Z.db"
            shutil.copy2(seed_db, stale)
            Path(f"{stale}-wal").write_bytes(b"stale-wal")
            Path(f"{stale}-shm").write_bytes(b"stale-shm")
            mtime = 1700000000 + idx * 100
            os.utime(stale, (mtime, mtime))

    monkeypatch.setattr(old_db.uuid, "uuid4", _make_deterministic_uuid_fn())
    monkeypatch.setattr(new_db.uuid, "uuid4", _make_deterministic_uuid_fn())
    out_old = old_db.maybe_create_verified_backup(old_file, interval_seconds=12 * 3600, now=now_dt)
    out_new = new_db.maybe_create_verified_backup(new_file, interval_seconds=12 * 3600, now=now_dt)
    assert out_old is not None and out_new is not None
    assert out_old.name == out_new.name
    assert _snapshot_db(out_old) == _snapshot_db(out_new)
    assert _snapshot_tree(old_dir / "backups") == _snapshot_tree(new_dir / "backups")
    # Confirm oldest stale backup and its -wal/-shm sidecars were pruned
    assert not (new_dir / "backups" / "auto-verified-20260900T000000Z.db-wal").exists()

    # 3. Immediate second call within interval_seconds -> None
    assert old_db.maybe_create_verified_backup(old_file, interval_seconds=12 * 3600, now=now_dt) is None
    assert new_db.maybe_create_verified_backup(new_file, interval_seconds=12 * 3600, now=now_dt) is None


@pytest.mark.parametrize(
    "now_dt",
    [
        datetime(2026, 9, 15, 12, 0, 0, tzinfo=UTC),
        datetime(2026, 9, 15, 17, 30, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))),
        datetime(2026, 9, 15, 12, 0, 0),
        None,
    ],
)
def test_recover_corrupt_database_paths_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, now_dt: datetime | None
) -> None:
    _freeze_env(monkeypatch)

    # Seed valid backup DB
    good_seed = tmp_path / "good_seed.db"
    new_db.initialize(good_seed)
    with new_db.connect(good_seed) as conn:
        # WS2 (schema 14): stamp at the fixture version so both modules
        # accept this seed as a verified restore backup.
        conn.execute(
            "UPDATE app_meta SET value=? WHERE key='schema_version'",
            (str(old_db.SCHEMA_VERSION),),
        )
        _seed_rich_current_edges(conn, seed=55)
    _checkpoint_and_close(good_seed)

    # A. Missing DB and healthy DB -> None
    assert old_db.recover_corrupt_database(tmp_path / "absent_o.db", now=now_dt) is None
    assert new_db.recover_corrupt_database(tmp_path / "absent_n.db", now=now_dt) is None

    old_ok = _copy_db_clean(good_seed, tmp_path / "ok_old" / "spend.db")
    new_ok = _copy_db_clean(good_seed, tmp_path / "ok_new" / "spend.db")
    assert old_db.recover_corrupt_database(old_ok, now=now_dt) is None
    assert new_db.recover_corrupt_database(new_ok, now=now_dt) is None

    # B. Restore from verified backup (with corrupt -wal/-shm sidecars and a corrupt newer verified backup candidate)
    for mode in ("restore", "reinit_fresh", "disallow_fresh"):
        old_dir = tmp_path / mode / "old"
        new_dir = tmp_path / mode / "new"
        for side_dir in (old_dir, new_dir):
            side_dir.mkdir(parents=True, exist_ok=True)
            db_file = side_dir / "spend.db"
            db_file.write_bytes(b"corrupted header" * 30)
            Path(f"{db_file}-wal").write_bytes(b"corrupt-wal-sidecar")
            Path(f"{db_file}-shm").write_bytes(b"corrupt-shm-sidecar")
            bdir = side_dir / "backups"
            bdir.mkdir()
            if mode == "restore":
                good_bk = bdir / "verified-20260914T000000Z.db"
                shutil.copy2(good_seed, good_bk)
                bad_newer = bdir / "verified-20260915T000000Z.db"
                bad_newer.write_bytes(b"corrupt backup")
                os.utime(good_bk, (1700000000, 1700000000))
                os.utime(bad_newer, (1700001000, 1700001000))
            else:
                # Invalid backup where app_meta is a view (tests _table_exists inside _is_verified_restore_candidate)
                view_bk = bdir / "verified-20260914T000000Z.db"
                with sqlite3.connect(view_bk) as raw:
                    raw.execute("CREATE TABLE backing(key TEXT, value TEXT)")
                    raw.execute("INSERT INTO backing VALUES('schema_version', ?)", (str(new_db.SCHEMA_VERSION),))
                    raw.execute("CREATE VIEW app_meta AS SELECT key, value FROM backing")

        if mode == "disallow_fresh":
            with pytest.raises(RuntimeError, match="no verified backup"):
                old_db.recover_corrupt_database(old_dir / "spend.db", allow_fresh_reinit=False, now=now_dt)
            with pytest.raises(RuntimeError, match="no verified backup"):
                new_db.recover_corrupt_database(new_dir / "spend.db", allow_fresh_reinit=False, now=now_dt)
            assert _snapshot_tree(old_dir) == _snapshot_tree(new_dir)
        else:
            u_old = _make_deterministic_uuid_fn()
            u_new = _make_deterministic_uuid_fn()
            monkeypatch.setattr(old_db.uuid, "uuid4", u_old)
            monkeypatch.setattr(new_db.uuid, "uuid4", u_new)
            res_old = old_db.recover_corrupt_database(old_dir / "spend.db", allow_fresh_reinit=True, now=now_dt)
            res_new = new_db.recover_corrupt_database(new_dir / "spend.db", allow_fresh_reinit=True, now=now_dt)
            assert res_old is not None and res_new is not None
            # Compare normalized quarantine_dir relative to each root
            norm_old = {**res_old, "quarantineDir": Path(res_old["quarantineDir"]).name}
            norm_new = {**res_new, "quarantineDir": Path(res_new["quarantineDir"]).name}
            assert norm_old == norm_new
            expected = _snapshot_db(old_dir / "spend.db")
            if mode == "reinit_fresh":
                expected["sqlite_master"].remove((
                    "index", "idx_usage_events_project", "usage_events",
                    "CREATE INDEX idx_usage_events_project ON usage_events(project)",
                ))
                # Only the empty tables in a fresh recovery gain the nullable
                # credit and activity fields. A verified restore must stay byte-compatible.
                for index, (kind, name, table, sql) in enumerate(expected["sqlite_master"]):
                    if kind == "table" and name in ("usage_events", "unpriced_usage_events", "ingest_runs"):
                        assert sql.endswith(")") and expected["tables"][name] == []
                        added = "usage_rows_changed INTEGER" if name == "ingest_runs" else "credit_usage TEXT"
                        expected["sqlite_master"][index] = (kind, name, table, sql[:-1] + f", {added})")
            assert expected == _snapshot_db(new_dir / "spend.db")
            # Compare the schema stamp and new field explicitly above. Every
            # other file in the tree must still match byte for byte.
            tree_old = _snapshot_tree(old_dir)
            tree_new = _snapshot_tree(new_dir)
            assert tree_old.keys() == tree_new.keys()
            for entry_name in tree_old:
                if entry_name != "spend.db":
                    assert tree_old[entry_name] == tree_new[entry_name], entry_name
            assert not (new_dir / "spend.db-wal").exists()
            assert not (new_dir / "spend.db-shm").exists()


def test_recover_corrupt_database_failed_staging_and_quarantine_rollback_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze_env(monkeypatch)
    # 1. Failed staging: creates staging file + -wal/-shm sidecars then raises -> all staging files must be cleaned up.
    for mod, side in ((old_db, "old"), (new_db, "new")):
        sdir = tmp_path / "stage_fail" / side
        sdir.mkdir(parents=True, exist_ok=True)
        db_file = sdir / "spend.db"
        db_file.write_bytes(b"corrupt data" * 20)

        def _failing_seed(staging: Path) -> None:
            staging.write_bytes(b"partial-stage")
            Path(f"{staging}-wal").write_bytes(b"stage-wal")
            Path(f"{staging}-shm").write_bytes(b"stage-shm")
            raise RuntimeError("staging exploded")

        with monkeypatch.context() as m:
            m.setattr(mod, "_seed_fresh_database_file", _failing_seed)
            m.setattr(mod.uuid, "uuid4", _make_deterministic_uuid_fn())
            with pytest.raises(RuntimeError, match="staging exploded"):
                mod.recover_corrupt_database(db_file, allow_fresh_reinit=True)
        leftover = list(sdir.glob(".burnrate-restore-*"))
        assert leftover == []

    assert _snapshot_tree(tmp_path / "stage_fail" / "old") == _snapshot_tree(tmp_path / "stage_fail" / "new")

    # 2. Failed quarantine move rollback: fail when moving the 2nd artifact -> original corrupt files restored.
    for mod, side in ((old_db, "old"), (new_db, "new")):
        qdir_root = tmp_path / "quarantine_fail" / side
        qdir_root.mkdir(parents=True, exist_ok=True)
        db_file = qdir_root / "spend.db"
        db_file.write_bytes(b"corrupt data" * 20)
        Path(f"{db_file}-wal").write_bytes(b"corrupt-wal")

        orig_replace = Path.replace

        def _fail_db_quarantine(self_path: Path, dst: Path, _orig=orig_replace):
            if self_path.name == "spend.db" and "corrupt-" in str(dst):
                raise OSError("move failed mid-quarantine")
            return _orig(self_path, dst)

        with monkeypatch.context() as m:
            m.setattr(Path, "replace", _fail_db_quarantine)
            m.setattr(mod.uuid, "uuid4", _make_deterministic_uuid_fn())
            with pytest.raises(OSError, match="move failed mid-quarantine"):
                mod.recover_corrupt_database(db_file, allow_fresh_reinit=True)

    assert _snapshot_tree(tmp_path / "quarantine_fail" / "old") == _snapshot_tree(
        tmp_path / "quarantine_fail" / "new"
    )
    assert (tmp_path / "quarantine_fail" / "new" / "spend.db-wal").read_bytes() == b"corrupt-wal"


# ---------------------------------------------------------------------------
# Area E: Statement-level SQL equivalence across all changed SQL functions
# ---------------------------------------------------------------------------


def _usage_migration_trace(statements, *, expect_alter, activity_probes):
    """Check the schema 15 and 16 additions and compare every prior statement.

    The shared upgrade runs after both initializers. In the new build the
    first initializer already adds the columns. In the frozen base the
    shared upgrade adds them. Fresh recovery runs only its own initializer.
    """
    expected = [f"ALTER TABLE {t} ADD COLUMN credit_usage TEXT"
                for t in ("usage_events", "unpriced_usage_events")]
    expected.append("ALTER TABLE ingest_runs ADD COLUMN usage_rows_changed INTEGER")
    probe = "PRAGMA table_info('ingest_runs')"
    assert statements.count(probe) == activity_probes
    assert [s for s in statements if s in expected] == (expected if expect_alter else [])
    return [s for s in statements if s not in expected and s != probe]


def test_statement_level_sql_equivalence_path_functions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze_env(monkeypatch)

    # 1. _initialize_steps on v8 and on already-current DB
    v8_seed = tmp_path / "v8.db"
    _prepare_legacy_schema(v8_seed, "v8")
    old_v8 = _copy_db_clean(v8_seed, tmp_path / "old_v8" / "spend.db")
    new_v8 = _copy_db_clean(v8_seed, tmp_path / "new_v8" / "spend.db")

    _, sql_init_old = _run_with_sql_trace(monkeypatch, lambda: old_db._initialize_steps(old_v8))
    _, sql_init_new = _run_with_sql_trace(monkeypatch, lambda: new_db._initialize_steps(new_v8))
    # Preserve the additional field on both sides of the unpriced promotion.
    expected = [
        sql.replace("occurred_epoch_us,grok_turn_elapsed_ms", "occurred_epoch_us,grok_turn_elapsed_ms,credit_usage")
        if sql.startswith("INSERT OR IGNORE INTO unpriced_usage_events(") else sql
        for sql in sql_init_old
    ]
    # The frozen initializer creates this exact index, then the shared
    # upgrader retires it. The candidate never creates it in the first place.
    legacy_index = "\nCREATE INDEX IF NOT EXISTS idx_usage_events_project ON usage_events(project);"
    expected.remove(legacy_index)
    expected.remove("DROP INDEX idx_usage_events_project")
    assert _usage_migration_trace(expected, expect_alter=True, activity_probes=1) == _usage_migration_trace(
        sql_init_new, expect_alter=True, activity_probes=2
    )

    _, sql_noop_old = _run_with_sql_trace(monkeypatch, lambda: old_db._initialize_steps(old_v8))
    _, sql_noop_new = _run_with_sql_trace(monkeypatch, lambda: new_db._initialize_steps(new_v8))
    assert sql_noop_old == sql_noop_new

    # 2. _present_init_markers
    markers_old, sql_m_old = _run_with_sql_trace(monkeypatch, lambda: old_db._present_init_markers(old_v8))
    markers_new, sql_m_new = _run_with_sql_trace(monkeypatch, lambda: new_db._present_init_markers(new_v8))
    assert markers_old == markers_new
    assert sql_m_old == sql_m_new

    # 3. migrate_usage_keys_step
    uk_seed = tmp_path / "uk_seed.db"
    new_db.initialize(uk_seed)
    with new_db.connect(uk_seed) as conn:
        # WS2 (schema 14): seed at the fixture's schema version so both
        # modules accept the copies as restore candidates (step 4 below).
        conn.execute(
            "UPDATE app_meta SET value=? WHERE key='schema_version'",
            (str(old_db.SCHEMA_VERSION),),
        )
        conn.execute("DELETE FROM app_meta WHERE key=?", (new_db.USAGE_KEYS_MARKER,))
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES(?, ?)",
            ("usage.alias.v1:codex:" + ("e" * 64), '{"k":"v"}'),
        )
    _checkpoint_and_close(uk_seed)
    old_uk = _copy_db_clean(uk_seed, tmp_path / "old_uk" / "spend.db")
    new_uk = _copy_db_clean(uk_seed, tmp_path / "new_uk" / "spend.db")

    r_uk_old, sql_uk_old = _run_with_sql_trace(monkeypatch, lambda: old_db.migrate_usage_keys_step(old_uk, limit=10))
    r_uk_new, sql_uk_new = _run_with_sql_trace(monkeypatch, lambda: new_db.migrate_usage_keys_step(new_uk, limit=10))
    assert r_uk_old == r_uk_new
    assert sql_uk_old == sql_uk_new

    # 4. _is_verified_restore_candidate
    vc_old, sql_vc_old = _run_with_sql_trace(monkeypatch, lambda: old_db._is_verified_restore_candidate(old_uk))
    vc_new, sql_vc_new = _run_with_sql_trace(monkeypatch, lambda: new_db._is_verified_restore_candidate(new_uk))
    assert vc_old == vc_new is True
    assert sql_vc_old == sql_vc_new

    # 5. backup_database
    _, sql_bk_old = _run_with_sql_trace(
        monkeypatch, lambda: old_db.backup_database(old_uk, tmp_path / "bk_o" / "b.db")
    )
    _, sql_bk_new = _run_with_sql_trace(
        monkeypatch, lambda: new_db.backup_database(new_uk, tmp_path / "bk_n" / "b.db")
    )
    assert sql_bk_old == sql_bk_new

    # 6. recover_corrupt_database (fresh reinit)
    for side in ("old", "new"):
        cdir = tmp_path / f"rec_{side}"
        cdir.mkdir()
        (cdir / "spend.db").write_bytes(b"corrupt-bytes" * 20)
    monkeypatch.setattr(old_db.uuid, "uuid4", _make_deterministic_uuid_fn())
    monkeypatch.setattr(new_db.uuid, "uuid4", _make_deterministic_uuid_fn())
    _, sql_rec_old = _run_with_sql_trace(
        monkeypatch, lambda: old_db.recover_corrupt_database(tmp_path / "rec_old" / "spend.db", allow_fresh_reinit=True)
    )
    _, sql_rec_new = _run_with_sql_trace(
        monkeypatch, lambda: new_db.recover_corrupt_database(tmp_path / "rec_new" / "spend.db", allow_fresh_reinit=True)
    )
    sql_rec_old.remove(legacy_index)
    assert _usage_migration_trace(sql_rec_old, expect_alter=False, activity_probes=0) == _usage_migration_trace(
        sql_rec_new, expect_alter=True, activity_probes=1
    )

    # 7. maybe_create_verified_backup SQL trace
    monkeypatch.setattr(old_db.uuid, "uuid4", _make_deterministic_uuid_fn())
    monkeypatch.setattr(new_db.uuid, "uuid4", _make_deterministic_uuid_fn())
    _, sql_mv_old = _run_with_sql_trace(
        monkeypatch, lambda: old_db.maybe_create_verified_backup(old_uk)
    )
    _, sql_mv_new = _run_with_sql_trace(
        monkeypatch, lambda: new_db.maybe_create_verified_backup(new_uk)
    )
    assert sql_mv_old == sql_mv_new


def test_statement_level_sql_equivalence_connection_functions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze_env(monkeypatch)
    seed_db = tmp_path / "seed.db"
    _seed_retention_database(seed_db, seed=99)

    old_file = _copy_db_clean(seed_db, tmp_path / "old" / "spend.db")
    new_file = _copy_db_clean(seed_db, tmp_path / "new" / "spend.db")

    with old_db.connect(old_file) as raw_old, new_db.connect(new_file) as raw_new:
        spy_old = SpyConnection(raw_old)
        spy_new = SpyConnection(raw_new)

        old_db.prune_ingest_runs(spy_old, retention_hours=24, keep_per_source=1, now=_FROZEN_ISO)
        new_db.prune_ingest_runs(spy_new, retention_hours=24, keep_per_source=1, now=_FROZEN_ISO)

        old_db.prune_quotas(spy_old, retention_days=7, keep_per_lane=1, now=_FROZEN_ISO)
        new_db.prune_quotas(spy_new, retention_days=7, keep_per_lane=1, now=_FROZEN_ISO)

        r3_old = old_db.prune_retention_tables(
            spy_old,
            balance_retention_days=30,
            session_retention_days=30,
            request_retention_days=30,
            max_connection_requests=2,
            now=_FROZEN_ISO,
        )
        r3_new = new_db.prune_retention_tables(
            spy_new,
            balance_retention_days=30,
            session_retention_days=30,
            request_retention_days=30,
            max_connection_requests=2,
            now=_FROZEN_ISO,
        )
        assert r3_old == r3_new
        assert r3_old["connection_requests"] == 3
        assert r3_old["attention_requests"] == 4

        old_db.prune_usage_changes(spy_old)
        new_db.prune_usage_changes(spy_new)

        assert spy_old.events == spy_new.events
