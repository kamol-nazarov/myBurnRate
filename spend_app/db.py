from __future__ import annotations

import errno
import importlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, closing, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Iterator

from spend_app import connection_paths, db_lock, db_recovery, schema_handoff, usage_codec
from spend_app.subscriptions import (
    SUBSCRIPTION_SEED_VERSION_KEY,
    migrate_legacy_subscription_identities,
    migrate_legacy_zai_seed,
    seed_subscriptions,
)


SCHEMA_VERSION = 16


class UserFacingError(ValueError):
    """Validation error whose message is safe to return to the client."""

EXACT_USAGE_SOURCES = ("codex_local", "openai_admin", "claude_local", "anthropic_admin")

def _mark_dirty(table: str, key_sql: str) -> str:
    """Body of a trigger that records ``key_sql`` in ``table`` once (never INSERT OR IGNORE: inside
    ``INSERT ... ON CONFLICT DO UPDATE`` the outer statement's conflict handling wins and a key
    already listed would abort the upsert)."""
    column = "uid" if table == "unpriced_pending" else "model_key"
    return (
        f"INSERT INTO {table}({column}) SELECT {key_sql} "
        f"WHERE {key_sql} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM {table} WHERE {column} = {key_sql});"
    )


def _gap_triggers() -> tuple[tuple[str, str, str], ...]:
    dirty = lambda key: _mark_dirty("pricing_gap_dirty", key)  # noqa: E731
    out = []
    for table in ("pricing_gap_events", "pricing_gaps"):
        out.append(("trigger", f"{table}_dirty_insert",
                    f"CREATE TRIGGER {table}_dirty_insert AFTER INSERT ON {table} BEGIN {dirty('NEW.model_key')} END"))
        out.append(("trigger", f"{table}_dirty_update",
                    f"CREATE TRIGGER {table}_dirty_update AFTER UPDATE ON {table} BEGIN "
                    f"{dirty('OLD.model_key')} {dirty('NEW.model_key')} END"))
        out.append(("trigger", f"{table}_dirty_delete",
                    f"CREATE TRIGGER {table}_dirty_delete AFTER DELETE ON {table} BEGIN {dirty('OLD.model_key')} END"))
    # REPLACE removes the row it conflicts with without running its DELETE trigger (recursive_triggers
    # is off unless a connection turns it on), so the model that row held is marked before the write.
    # An INSERT OR IGNORE of an identical event must not mark anything: persist_rows does that every pass.
    held = "SELECT model_key FROM pricing_gap_events WHERE raw_id = NEW.raw_id"
    out.append(("trigger", "pricing_gap_events_dirty_replace",
                "CREATE TRIGGER pricing_gap_events_dirty_replace BEFORE INSERT ON pricing_gap_events "
                "WHEN EXISTS (SELECT 1 FROM pricing_gap_events WHERE raw_id = NEW.raw_id AND "
                "(model_key IS NOT NEW.model_key OR source IS NOT NEW.source OR occurred_at IS NOT NEW.occurred_at)) "
                f"BEGIN {dirty('(' + held + ')')} END"))
    out.append(("trigger", "pricing_gap_events_dirty_conflict",
                "CREATE TRIGGER pricing_gap_events_dirty_conflict BEFORE UPDATE OF raw_id ON pricing_gap_events "
                "WHEN NEW.raw_id IS NOT OLD.raw_id AND EXISTS (SELECT 1 FROM pricing_gap_events WHERE raw_id = NEW.raw_id) "
                f"BEGIN {dirty('(' + held + ')')} END"))
    # A usage row staged under the raw_id of a gap event makes that gap resolvable. The WHEN clause
    # keeps the body to the rows that can matter: one primary-key probe per inserted event.
    twin = "SELECT model_key FROM pricing_gap_events WHERE raw_id = NEW.raw_id"
    out.append(("trigger", "usage_events_gap_dirty_insert",
                "CREATE TRIGGER usage_events_gap_dirty_insert AFTER INSERT ON usage_events "
                "WHEN EXISTS (SELECT 1 FROM pricing_gap_events WHERE raw_id = NEW.raw_id) BEGIN "
                f"{dirty('(' + twin + ')')} END"))
    out.append(("trigger", "usage_events_gap_dirty_rawid",
                "CREATE TRIGGER usage_events_gap_dirty_rawid AFTER UPDATE OF raw_id ON usage_events "
                "WHEN EXISTS (SELECT 1 FROM pricing_gap_events WHERE raw_id = NEW.raw_id) BEGIN "
                f"{dirty('(' + twin + ')')} END"))
    return tuple(out)


# What the collection sweeps need beside the schema: lists of what changed since the last sweep,
# kept by triggers so that every writer (this app's, another build's, a repair) is covered.
# All additive. ``ensure_sweep_tracking`` adds them to a database that lacks them and, in the same
# transaction, forgets the sweeps' stored state, which no longer describes a continuous history.
SWEEP_TRACKING = (
    ("table", "unpriced_pending", "CREATE TABLE unpriced_pending (uid INTEGER PRIMARY KEY)"),
    ("trigger", "unpriced_pending_insert",
     "CREATE TRIGGER unpriced_pending_insert AFTER INSERT ON unpriced_usage_events "
     f"BEGIN {_mark_dirty('unpriced_pending', 'NEW.id')} END"),
    ("trigger", "unpriced_pending_update",
     "CREATE TRIGGER unpriced_pending_update AFTER UPDATE ON unpriced_usage_events "
     f"BEGIN {_mark_dirty('unpriced_pending', 'NEW.id')} END"),
    ("trigger", "unpriced_pending_delete",
     "CREATE TRIGGER unpriced_pending_delete AFTER DELETE ON unpriced_usage_events "
     "BEGIN DELETE FROM unpriced_pending WHERE uid = OLD.id; END"),
    ("table", "pricing_gap_dirty", "CREATE TABLE pricing_gap_dirty (model_key TEXT PRIMARY KEY)"),
    ("index", "idx_pricing_gap_events_model",
     "CREATE INDEX idx_pricing_gap_events_model ON pricing_gap_events(model_key)"),
    *_gap_triggers(),
)
SWEEP_STATE_KEYS = ("sweep.gaps.v1", "sweep.promote.v1")


def _normalized_sql(sql: str | None) -> str:
    text = " ".join((sql or "").split()).lower()
    return text.replace(" if not exists", "").rstrip(";")


def sweep_tracking_ready(connection: sqlite3.Connection) -> bool:
    """True when every object of ``SWEEP_TRACKING`` exists with exactly the expected definition."""
    return _sweep_tracking_token(connection) is not None


def _sweep_tracking_token(connection: sqlite3.Connection) -> str | None:
    """A token that changes whenever the schema does after one of the objects was dropped, recreated
    or edited; None when any is missing or differs from its expected definition.

    ``sqlite_master`` rowids alone are not enough: objects dropped from the end of it and recreated
    in order get the same rowids back. The schema cookie moves with every DDL statement, so a
    drop-and-recreate between two sweeps always changes the token (an unrelated schema change does
    too, and merely costs one full scan).
    """
    try:
        cookie = connection.execute("PRAGMA schema_version").fetchone()[0]
        stored = {
            row[0]: (row[1], row[2])
            for row in connection.execute(
                "SELECT name, rowid, sql FROM sqlite_master WHERE name IN (%s)"
                % ",".join("?" for _ in SWEEP_TRACKING),
                [name for _kind, name, _sql in SWEEP_TRACKING],
            )
        }
    except sqlite3.Error:
        return None
    parts = []
    for _kind, name, sql in SWEEP_TRACKING:
        entry = stored.get(name)
        if entry is None or _normalized_sql(entry[1]) != _normalized_sql(sql):
            return None
        parts.append(f"{name}:{entry[0]}")
    return f"{cookie};" + ",".join(parts)


def ensure_sweep_tracking(connection: sqlite3.Connection) -> bool:
    """Create or repair the sweep tracking objects. True when anything was (re)created.

    Runs in the caller's transaction, or in its own when there is none, and drops both sweeps'
    stored state in that same transaction: a missing or edited trigger means rows changed without
    being listed, so the next sweeps must scan everything.
    """
    if sweep_tracking_ready(connection):
        return False
    own = not connection.in_transaction
    if own:
        connection.execute("BEGIN IMMEDIATE")
    try:
        existing = {
            row[0]: row[1]
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE name IN (%s)" % ",".join("?" for _ in SWEEP_TRACKING),
                [name for _kind, name, _sql in SWEEP_TRACKING],
            )
        }
        for kind, name, sql in SWEEP_TRACKING:
            if name in existing:
                if _normalized_sql(existing[name]) == _normalized_sql(sql):
                    continue
                connection.execute(f"DROP {kind.upper()} {name}")
            connection.execute(sql)
        for key in SWEEP_STATE_KEYS:
            connection.execute("DELETE FROM app_meta WHERE key=?", (key,))
        if own:
            connection.execute("COMMIT")
    except BaseException:
        if own and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    return True


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    tool_key TEXT NOT NULL,
    model_key TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    session_id TEXT,
    project TEXT,
    input_tokens INTEGER NOT NULL CHECK (input_tokens >= 0),
    cached_input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (cached_input_tokens >= 0),
    cache_write_tokens INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_tokens >= 0),
    cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_1h_tokens >= 0),
    output_tokens INTEGER NOT NULL CHECK (output_tokens >= 0),
    reasoning_tokens INTEGER CHECK (reasoning_tokens IS NULL OR reasoning_tokens >= 0),
    cost_usd REAL,
    computed_cost_usd REAL NOT NULL CHECK (computed_cost_usd >= 0),
    is_exact INTEGER NOT NULL DEFAULT 0 CHECK (is_exact IN (0, 1)),
    admin_request_count INTEGER,
    admin_context_window TEXT,
    organization_scope TEXT,
    occurred_epoch_us INTEGER,
    raw_id TEXT NOT NULL UNIQUE,
    ingested_at TEXT NOT NULL,
    grok_turn_elapsed_ms INTEGER
);

CREATE INDEX IF NOT EXISTS idx_usage_events_occurred_at ON usage_events(occurred_at);
CREATE INDEX IF NOT EXISTS idx_usage_events_tool_model ON usage_events(tool_key, model_key);
CREATE INDEX IF NOT EXISTS idx_usage_events_session ON usage_events(session_id);

CREATE TABLE IF NOT EXISTS model_prices (
    model_key TEXT NOT NULL,
    input_per_mtok REAL NOT NULL CHECK (input_per_mtok >= 0),
    cached_input_per_mtok REAL NOT NULL CHECK (cached_input_per_mtok >= 0),
    cache_write_per_mtok REAL NOT NULL CHECK (cache_write_per_mtok >= 0),
    cache_write_1h_per_mtok REAL,
    output_per_mtok REAL NOT NULL CHECK (output_per_mtok >= 0),
    long_context_threshold INTEGER,
    long_input_multiplier REAL NOT NULL DEFAULT 1,
    long_output_multiplier REAL NOT NULL DEFAULT 1,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    source_url TEXT NOT NULL,
    PRIMARY KEY (model_key, effective_from)
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tool_key TEXT NOT NULL,
    name TEXT NOT NULL,
    amount_usd REAL NOT NULL CHECK (amount_usd >= 0),
    cadence TEXT NOT NULL CHECK (cadence IN ('monthly', 'quarterly', 'annual')),
    start_date TEXT NOT NULL,
    end_date TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    tool_key TEXT NOT NULL,
    project TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    model_key TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingest_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('running', 'success', 'failed', 'skipped', 'partial')),
    events_written INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_ingest_runs_source_id ON ingest_runs(source, id);
CREATE INDEX IF NOT EXISTS idx_ingest_runs_status_finished ON ingest_runs(status, finished_at);
CREATE INDEX IF NOT EXISTS idx_ingest_runs_started_at ON ingest_runs(started_at);

CREATE TABLE IF NOT EXISTS pricing_gaps (
    model_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    occurrences INTEGER NOT NULL DEFAULT 1,
    sample_raw_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pricing_gap_events (
    raw_id TEXT PRIMARY KEY,
    model_key TEXT NOT NULL,
    source TEXT NOT NULL,
    occurred_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS provider_cost_buckets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    starting_at TEXT NOT NULL,
    ending_at TEXT NOT NULL,
    project_id TEXT,
    line_item TEXT,
    model_key TEXT,
    cost_usd REAL NOT NULL CHECK (cost_usd >= 0),
    organization_scope TEXT,
    raw_id TEXT NOT NULL UNIQUE,
    ingested_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_provider_cost_buckets_time
ON provider_cost_buckets(starting_at, ending_at);

CREATE TABLE IF NOT EXISTS subscription_daily_costs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subscription_id INTEGER NOT NULL,
    tool_key TEXT NOT NULL,
    date TEXT NOT NULL,
    cost_usd REAL NOT NULL CHECK (cost_usd >= 0),
    raw_id TEXT NOT NULL UNIQUE,
    FOREIGN KEY(subscription_id) REFERENCES subscriptions(id)
);

CREATE INDEX IF NOT EXISTS idx_subscription_daily_costs_date
ON subscription_daily_costs(date, tool_key);

CREATE TABLE IF NOT EXISTS unpriced_usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    tool_key TEXT NOT NULL,
    model_key TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    session_id TEXT,
    project TEXT,
    input_tokens INTEGER NOT NULL,
    cached_input_tokens INTEGER NOT NULL,
    cache_write_tokens INTEGER NOT NULL,
    cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL,
    reasoning_tokens INTEGER,
    unclassified_tokens INTEGER NOT NULL DEFAULT 0,
    telemetry_complete INTEGER NOT NULL DEFAULT 1,
    admin_request_count INTEGER,
    admin_context_window TEXT,
    organization_scope TEXT,
    cost_usd REAL,
    occurred_epoch_us INTEGER,
    raw_id TEXT NOT NULL UNIQUE,
    ingested_at TEXT NOT NULL,
    grok_turn_elapsed_ms INTEGER
);

CREATE INDEX IF NOT EXISTS idx_unpriced_usage_time
ON unpriced_usage_events(occurred_at, tool_key, model_key);

CREATE TABLE IF NOT EXISTS coverage_gap_events (
    raw_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    tool_key TEXT NOT NULL,
    model_key TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    issue TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_coverage_gap_time
ON coverage_gap_events(occurred_at, tool_key, model_key);

CREATE TABLE IF NOT EXISTS opencode_session_progress (
    session_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER,
    cost_usd REAL,
    model_id TEXT,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (session_id, provider_id)
);
"""

QUOTAS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS quotas (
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
    observed_at TEXT,
    UNIQUE(provider_key, limit_key, polled_at, source)
);
"""

ACTIVITY_SCHEMA_SQL = QUOTAS_TABLE_SQL + """
CREATE INDEX IF NOT EXISTS idx_quotas_provider ON quotas(provider_key, polled_at);
CREATE INDEX IF NOT EXISTS idx_quotas_lane_id ON quotas(provider_key, limit_key, id);

CREATE TABLE IF NOT EXISTS agent_runs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    model_key TEXT,
    state TEXT NOT NULL,
    started_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_runs_last_seen ON agent_runs(last_seen_at);
"""

PACE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS quota_pace_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_key TEXT NOT NULL,
    limit_key TEXT NOT NULL,
    pct REAL NOT NULL,
    resets_at TEXT,
    sampled_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quota_pace_samples_window
    ON quota_pace_samples(provider_key, limit_key, sampled_at);

CREATE TABLE IF NOT EXISTS balance_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_key TEXT NOT NULL,
    source TEXT NOT NULL,
    usd REAL NOT NULL,
    sampled_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_balance_samples_source
    ON balance_samples(provider_key, source, sampled_at);
"""

ACTIVITY_SCHEMA_SQL += PACE_SCHEMA_SQL


@dataclass(frozen=True)
class UsageEvent:
    source: str
    tool_key: str
    model_key: str
    occurred_at: str
    session_id: str | None
    project: str | None
    input_tokens: int
    cached_input_tokens: int
    cache_write_tokens: int
    cache_write_1h_tokens: int
    output_tokens: int
    reasoning_tokens: int | None
    cost_usd: float | None
    computed_cost_usd: float
    raw_id: str
    ingested_at: str
    is_exact: bool = False
    admin_request_count: int | None = None
    admin_context_window: str | None = None
    organization_scope: str | None = None
    grok_turn_elapsed_ms: int | None = None
    credit_usage: str | None = None


@dataclass(frozen=True)
class ProviderCostBucket:
    source: str
    starting_at: str
    ending_at: str
    project_id: str | None
    line_item: str | None
    model_key: str | None
    cost_usd: float
    raw_id: str
    ingested_at: str
    organization_scope: str | None = None


@dataclass(frozen=True)
class UnpricedUsageEvent:
    source: str
    tool_key: str
    model_key: str
    occurred_at: str
    session_id: str | None
    project: str | None
    input_tokens: int
    cached_input_tokens: int
    cache_write_tokens: int
    cache_write_1h_tokens: int
    output_tokens: int
    reasoning_tokens: int | None
    unclassified_tokens: int
    telemetry_complete: bool
    cost_usd: float | None
    raw_id: str
    ingested_at: str
    admin_request_count: int | None = None
    admin_context_window: str | None = None
    organization_scope: str | None = None
    grok_turn_elapsed_ms: int | None = None
    credit_usage: str | None = None


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _is_symlink_or_surrogate(path: Path) -> bool:
    """True if ``path`` is a POSIX symlink, Windows junction/name-surrogate, or uninspectable."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    return connection_paths.is_name_surrogate(path)


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    is_memory = str(path) == ":memory:"
    db_path = Path(path)
    first = False
    wait = False
    if not is_memory:
        # Once this process has seen the database at a newer schema, it never writes to it:
        # the newer version owns these rows (see spend_app.schema_handoff).
        schema_handoff.refuse_writes(db_path)
        missing = not db_path.is_file()
        wait = missing or db_recovery.pending(db_path)
        if missing:
            resolved = str(db_path.resolve())
            with _RECOVERY_CHECKED_LOCK:
                first = resolved not in _RECOVERY_CHECKED
    admission = db_lock.exclusive(db_path) if wait else nullcontext()
    with admission, nullcontext() if is_memory else _recovery_lock(db_path):
        if is_memory:
            connection = sqlite3.connect(path, timeout=30)
        elif db_recovery.pending(db_path):
            raise sqlite3.OperationalError("An interrupted restore requires database initialization")
        elif first and not db_path.exists():
            # Allow bootstrap callers to create a new store only under the
            # OS lock. A connection to an initialized file must never create it.
            db_path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(path, timeout=30)
        else:
            uri = db_path.absolute().as_uri() + "?mode=rw"
            connection = sqlite3.connect(uri, uri=True, timeout=30)
        if os.name != "nt" and not is_memory:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        if not is_memory:
            mode_row = connection.execute("PRAGMA journal_mode").fetchone()
            if mode_row is None or str(mode_row[0]).lower() != "wal":
                connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA cache_size=-2000")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
    finally:
        connection.close()


@contextmanager
def connect_readonly(
    path: Path, *, busy_timeout_ms: int = 30000
) -> Iterator[sqlite3.Connection]:
    """Open an existing SQLite database strictly read-only without creating files or committing."""
    timeout_ms = max(0, int(busy_timeout_ms))
    is_memory = str(path) == ":memory:"
    lock = None if is_memory else _recovery_lock(Path(path))
    if lock is not None:
        lock.acquire()
    try:
        if is_memory:
            connection = sqlite3.connect(":memory:", timeout=timeout_ms / 1000.0)
        else:
            db_path = Path(path)
            if not db_path.is_file():
                raise FileNotFoundError(db_path)
            uri = db_path.resolve().as_uri() + "?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=timeout_ms / 1000.0)
    finally:
        if lock is not None:
            lock.release()
    try:
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={timeout_ms}")
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA cache_size=-2000")
        yield connection
    finally:
        connection.close()


_WAL_CHECKPOINT_MODES = frozenset({"PASSIVE", "TRUNCATE"})


def maintenance_checkpoint_and_optimize(
    path: Path, *, mode: str = "PASSIVE", busy_timeout_ms: int = 5000
) -> dict:
    """Run a bounded WAL checkpoint and SQLite query-planner optimize pass."""
    if not isinstance(mode, str) or mode not in _WAL_CHECKPOINT_MODES:
        raise ValueError(f"Unsupported WAL checkpoint mode: {mode!r}")
    timeout_ms = max(0, int(busy_timeout_ms))
    if str(path) == ":memory:":
        return {
            "ok": False,
            "mode": mode,
            "busy": 0,
            "walPages": 0,
            "checkpointedPages": 0,
        }
    db_path = Path(path)
    with _recovery_lock(db_path):
        if _is_symlink_or_surrogate(db_path) or not db_path.is_file():
            return {
                "ok": False,
                "mode": mode,
                "busy": 0,
                "walPages": 0,
                "checkpointedPages": 0,
            }
        connection = sqlite3.connect(db_path, timeout=timeout_ms / 1000.0)
    try:
        connection.execute(f"PRAGMA busy_timeout={timeout_ms}")
        row = connection.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
        busy, log_pages, checkpointed_pages = (
            (int(row[0]), int(row[1]), int(row[2])) if row is not None else (0, 0, 0)
        )
        connection.execute("PRAGMA analysis_limit=400")
        connection.execute("PRAGMA optimize")
        connection.execute("PRAGMA shrink_memory")
    finally:
        connection.close()
    return {
        "ok": True,
        "mode": mode,
        "busy": busy,
        "walPages": log_pages,
        "checkpointedPages": checkpointed_pages,
    }


# Space reclaim after the schema-14 usage_keys compaction. VACUUM rewrites
# the whole file and holds the database lock for part of that time, so it
# only runs when every production connection that could meet the lock waits
# longer than the estimated VACUUM time. Inventory of live-database users
# and their waits: connect() (all scheduler jobs, API/hub handlers, spoke
# sync, collector worker) sets busy_timeout=30000; connect_readonly now
# defaults to 30000 as well; the attention repository uses sqlite timeout=30.
# The explicit short-timeout readonly probes (1-5 s in the desktop window
# and diagnostics helpers) swallow sqlite errors instead of surfacing them,
# except the diagnostics quick_check, raised to 30 s alongside this change.
# The estimate assumes 50 MB/s: VACUUM measured ~100 MB/s on the 748 MB
# snapshot database (7.5 s), a 2x margin, and the lock is held only during
# VACUUM's copy-back part, not the whole run.
_RECLAIM_ONE_SHOT_MIN_TABLE_BYTES = 64 * 1024 * 1024
_RECLAIM_FREELIST_MIN_BYTES = 128 * 1024 * 1024
_RECLAIM_FREELIST_MIN_FRACTION = 0.10
_RECLAIM_RETRY_SECONDS = 3600.0
_RECLAIM_MIN_INTERVAL_SECONDS = 30 * 86400.0
_RECLAIM_EST_BYTES_PER_SEC = 50_000_000.0
_RECLAIM_MIN_BUSY_WAIT_S = 30.0


def _reclaim_marker(connection, key):
    row = connection.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone()
    if row is None:
        return None
    try:
        parsed = json.loads(row[0])
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _usage_keys_table_bytes(connection):
    try:
        row = connection.execute(
            "SELECT SUM(pgsize) FROM dbstat WHERE name='usage_keys'"
        ).fetchone()
    except sqlite3.Error:
        return None
    return None if row is None or row[0] is None else int(row[0])


def _reclaim_plan(db_path: Path) -> dict:
    """Read-only eligibility check for space reclaim (no writes)."""
    plan = {"eligible": False, "reason": "not_eligible"}
    if str(db_path) == ":memory:":
        plan["reason"] = "memory_database"
        return plan
    if _is_symlink_or_surrogate(db_path) or not db_path.is_file():
        plan["reason"] = "missing_database"
        return plan
    with connect(db_path) as connection:
        if not _table_exists(connection, "usage_keys") or not _table_exists(connection, "app_meta"):
            plan["reason"] = "not_initialized"
            return plan
        if _reclaim_marker(connection, USAGE_KEYS_COMPACT_MARKER) is None:
            plan["reason"] = "compaction_not_done"
            return plan
        now_epoch = time.time()
        attempt = _reclaim_marker(connection, USAGE_KEYS_COMPACT_ATTEMPT_KEY)
        if attempt is not None:
            try:
                if now_epoch - float(attempt.get("at_epoch", 0.0)) < _RECLAIM_RETRY_SECONDS:
                    plan["reason"] = "throttled"
                    return plan
            except (TypeError, ValueError):
                pass
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
        freelist = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
        reclaimed = _reclaim_marker(connection, USAGE_KEYS_COMPACT_RECLAIMED_KEY)
        plan["freelist_bytes"] = freelist * page_size
        plan["file_bytes"] = page_count * page_size
        if reclaimed is None:
            table_bytes = _usage_keys_table_bytes(connection)
            plan["table_bytes"] = table_bytes
            if table_bytes is not None and table_bytes < _RECLAIM_ONE_SHOT_MIN_TABLE_BYTES:
                plan["reason"] = "table_too_small"
                return plan
            plan["one_shot"] = True
        else:
            if plan["freelist_bytes"] < _RECLAIM_FREELIST_MIN_BYTES:
                plan["reason"] = "freelist_small"
                return plan
            if plan["file_bytes"] <= 0 or plan["freelist_bytes"] < (
                _RECLAIM_FREELIST_MIN_FRACTION * plan["file_bytes"]
            ):
                plan["reason"] = "freelist_fraction_small"
                return plan
            try:
                last_epoch = float(reclaimed.get("at_epoch", 0.0))
            except (TypeError, ValueError):
                last_epoch = 0.0
            if now_epoch - last_epoch < _RECLAIM_MIN_INTERVAL_SECONDS:
                plan["reason"] = "recently_reclaimed"
                return plan
        file_size = db_path.stat().st_size
        plan["file_bytes"] = file_size
        plan["estimated_vacuum_s"] = file_size / _RECLAIM_EST_BYTES_PER_SEC
        if plan["estimated_vacuum_s"] >= _RECLAIM_MIN_BUSY_WAIT_S:
            plan["reason"] = "vacuum_estimate_exceeds_busy_wait"
            return plan
        try:
            free = shutil.disk_usage(db_path.parent).free
        except OSError:
            free = 0
        if free < 2 * file_size + 64 * 1024 * 1024:
            plan["reason"] = "disk_space"
            return plan
    plan["eligible"] = True
    plan["reason"] = "eligible"
    return plan


def usage_keys_reclaim_due(path: Path) -> bool:
    """True when a reclaim attempt is worth pausing the scheduler for."""
    try:
        return bool(_reclaim_plan(Path(path)).get("eligible"))
    except Exception:
        return False


def _record_reclaim_attempt(db_path: Path) -> None:
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO app_meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (USAGE_KEYS_COMPACT_ATTEMPT_KEY, json.dumps({"at_epoch": time.time()})),
        )


def _checkpoint_truncate(connection) -> bool:
    connection.execute("PRAGMA busy_timeout=100")
    try:
        for _attempt in range(20):
            row = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if row is not None and int(row[0]) == 0 and int(row[1]) == int(row[2]):
                return True
            time.sleep(0.1)
        return False
    finally:
        connection.execute("PRAGMA busy_timeout=30000")


def maybe_reclaim_space(path: Path) -> dict:
    """VACUUM the database once compaction has shrunk usage_keys, safely.

    Caller (scheduler maintenance) pauses every scheduler job first. Refuses
    without a freshly verified backup, when the estimated VACUUM time could
    outlast the busy_timeout of production connections (30 s), when free
    disk cannot hold a backup plus the VACUUM copy, or when readers keep the
    WAL checkpoint busy. Every refusal after eligibility is recorded as an
    attempt (1 h throttle) and logged once at INFO; a completed reclaim
    logs one INFO line with sizes, duration, and the backup path.
    """
    db_path = Path(path)
    result = {"ran": False, "reason": "not_eligible", "backup": None}
    try:
        plan = _reclaim_plan(db_path)
    except Exception as exc:  # unreadable DB: stay quiet, retry next cycle
        result["reason"] = f"plan_failed:{type(exc).__name__}"
        return result
    result.update({k: plan.get(k) for k in ("one_shot", "file_bytes", "table_bytes", "freelist_bytes")})
    result["reason"] = plan["reason"]
    if plan["reason"] == "table_too_small":
        with connect(db_path) as connection:
            connection.execute(
                "INSERT INTO app_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO NOTHING",
                (
                    USAGE_KEYS_COMPACT_RECLAIMED_KEY,
                    json.dumps(
                        {
                            "at": utc_now(),
                            "at_epoch": time.time(),
                            "skipped": "table_too_small",
                            "table_bytes": plan.get("table_bytes"),
                        }
                    ),
                ),
            )
        return result
    if not plan["eligible"]:
        if plan["reason"] in ("vacuum_estimate_exceeds_busy_wait", "disk_space"):
            _record_reclaim_attempt(db_path)
            _LOG.info(
                "usage_keys reclaim deferred (%s): estimated VACUUM %.1fs for %s-byte file",
                plan["reason"],
                float(plan.get("estimated_vacuum_s") or 0.0),
                plan.get("file_bytes"),
            )
        return result
    _record_reclaim_attempt(db_path)
    backup = maybe_create_verified_backup(db_path, interval_seconds=0)
    result["backup"] = None if backup is None else str(backup)
    if backup is None:
        _LOG.info("usage_keys reclaim deferred (no verified backup): %s", db_path)
        result["reason"] = "no_verified_backup"
        return result
    file_before = db_path.stat().st_size
    began = time.perf_counter()
    # Follow maintenance_checkpoint_and_optimize: hold the recovery lock only
    # while opening our own connection, never across the VACUUM itself.
    with _recovery_lock(db_path):
        connection = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    try:
        connection.execute("PRAGMA busy_timeout=30000")
        if not _checkpoint_truncate(connection):
            _LOG.info("usage_keys reclaim deferred (WAL checkpoint busy): %s", db_path)
            result["reason"] = "checkpoint_busy"
            return result
        connection.execute("VACUUM")
        try:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.Error:
            pass  # best effort; VACUUM already succeeded
    except sqlite3.Error as exc:
        _LOG.info(
            "usage_keys reclaim deferred (VACUUM failed: %s): %s", type(exc).__name__, db_path
        )
        result["reason"] = f"vacuum_failed:{type(exc).__name__}"
        return result
    finally:
        connection.close()
    duration_s = time.perf_counter() - began
    file_after = db_path.stat().st_size
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO app_meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (
                USAGE_KEYS_COMPACT_RECLAIMED_KEY,
                json.dumps(
                    {
                        "at": utc_now(),
                        "at_epoch": time.time(),
                        "file_before": file_before,
                        "file_after": file_after,
                        "duration_s": round(duration_s, 3),
                        "backup": str(backup),
                    }
                ),
            ),
        )
    _LOG.info(
        "usage_keys reclaim complete: %s -> %s bytes in %.1fs (backup: %s)",
        file_before,
        file_after,
        duration_s,
        backup,
    )
    result.update(
        ran=True, reason="reclaimed", duration_s=duration_s,
        file_before=file_before, file_after=file_after,
    )
    return result


def _remove_database_file(path: Path) -> None:
    """Remove ``path`` and its ``-wal``/``-shm`` sidecars; a missing file is fine."""
    path.unlink(missing_ok=True)
    Path(f"{path}-wal").unlink(missing_ok=True)
    Path(f"{path}-shm").unlink(missing_ok=True)


def _as_utc(moment: datetime) -> datetime:
    """``moment`` in UTC; a time without a zone is taken to be UTC already."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def full_integrity_ok(connection: sqlite3.Connection) -> bool:
    """Check the complete database, including every index, on a short-lived reader.

    The default 2 MiB cache repeatedly evicts index pages during verification
    of large histories. The larger working set lasts only for this reader.
    """
    connection.execute("PRAGMA cache_size=-32768")
    results = connection.execute("PRAGMA integrity_check")
    first = results.fetchone()
    return first is not None and tuple(first) == ("ok",) and results.fetchone() is None


def backup_database(src: Path, dst: Path) -> Path:
    """Copy ``src`` to ``dst`` using SQLite's Online Backup API.

    Safe while the source is in WAL mode: pages are read from the live
    connection, so the destination is a consistent standalone database
    without copying ``-wal``/``-shm`` sidecars. Not called by initialize.
    """
    source_path = Path(src)
    dest_path = Path(dst)
    if not source_path.is_file():
        raise FileNotFoundError(source_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".burnrate-backup-", dir=dest_path.parent)
    os.close(fd)
    temporary = Path(name)
    try:
        with closing(sqlite3.connect(source_path, timeout=30)) as source:
            with closing(sqlite3.connect(temporary, timeout=30)) as dest:
                source.backup(dest)
                # Ensure the standalone backup is in DELETE journal mode so
                # read-only verification never spawns orphan -wal/-shm sidecars.
                dest.execute("PRAGMA journal_mode=DELETE")
        temporary.replace(dest_path)
    finally:
        _remove_database_file(temporary)
    try:
        from spend_app.local_access import protect_file

        protect_file(dest_path)
    except OSError:
        pass
    return dest_path


BACKUP_RETENTION_DEFAULT = 5
_AUTOMATIC_BACKUP_PREFIXES = (
    "auto-verified-",
    "pre-cursor-removal-",
    "pre-grok-dedupe-",
    "pre-muse-rollup-cleanup-",
    "pre-organization-twin-repair-",
    "pre-wheel-update-",
    "native-window.pre-wheel-update-",
    "before-machine-data-delete-",
)
# The folder an owner asks for with ``--keep-backup`` when deleting a computer's data.
PRE_DELETE_COPY_PREFIX = "before-machine-data-delete-"
# Every entry BURNRATE itself puts in ``backups/`` that is a copy of the usage database.
# ``native-window.*`` holds window preferences only; ``pre-subscription-terms-*`` is a
# one-off migration copy that retention does not count.
_DATABASE_BACKUP_PREFIXES = (
    *(prefix for prefix in _AUTOMATIC_BACKUP_PREFIXES if not prefix.startswith("native-window.")),
    "pre-subscription-terms-",
)
_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
_BACKUP_REMOVAL_ATTEMPTS = 3
# Rewritten in the same transaction as every delete of a computer's data. A backup reads
# it before and after copying, so a copy that was already being read when the delete
# committed is discarded instead of landing after the delete has cleared the folder.
DATA_DELETE_MARKER_KEY = "machine_data.delete_marker.v1"


def mark_data_delete(connection: sqlite3.Connection) -> None:
    """Record, inside the caller's transaction, that stored usage is being deleted."""
    connection.execute(
        "INSERT INTO app_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (DATA_DELETE_MARKER_KEY, uuid.uuid4().hex),
    )


def _data_delete_marker(db_path: Path) -> str | None:
    try:
        with connect_readonly(db_path, busy_timeout_ms=5000) as connection:
            row = connection.execute(
                "SELECT value FROM app_meta WHERE key=?", (DATA_DELETE_MARKER_KEY,)
            ).fetchone()
    except (sqlite3.DatabaseError, OSError):
        return None
    return None if row is None else str(row[0])


def _remove_backup_entry(entry: Path) -> bool:
    """Delete one file or folder in ``backups/``, retrying briefly while something has it open."""
    for attempt in range(1, _BACKUP_REMOVAL_ATTEMPTS + 1):
        try:
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink(missing_ok=True)
            return True
        except OSError:
            if attempt < _BACKUP_REMOVAL_ATTEMPTS:
                time.sleep(0.05 * attempt)
    return False


def remove_database_backups(
    backups_dir: Path, *, keep_pre_delete_copies: bool = False
) -> tuple[int, list[str]]:
    """Remove every copy of the database that BURNRATE itself put in ``backups_dir``.

    Each of them still holds the rows a data delete has just taken out of the live
    database. ``keep_pre_delete_copies`` spares the ``before-machine-data-delete-*``
    folders, which exist only because an owner asked for one. Entries BURNRATE did
    not create and ``corrupt-*`` quarantine folders are never touched.

    Returns how many copies were removed and the names of the entries that could not be.
    """
    folder = Path(backups_dir)
    if not folder.is_dir():
        return 0, []
    try:
        entries = sorted(folder.iterdir(), key=lambda entry: entry.name)
    except OSError:
        return 0, [folder.name]
    removed = 0
    failed: list[str] = []
    for entry in entries:
        name = entry.name
        if not name.startswith(_DATABASE_BACKUP_PREFIXES):
            continue
        if keep_pre_delete_copies and name.startswith(PRE_DELETE_COPY_PREFIX):
            continue
        if _is_symlink_or_surrogate(entry):
            continue
        if name.endswith(db_lock.OWN_SIDECAR_SUFFIXES):
            continue  # the start-up lock of a copy opened in place: left alone, and not a copy
        if not _remove_backup_entry(entry):
            failed.append(name)
        elif not name.endswith(_SQLITE_SIDECAR_SUFFIXES):
            removed += 1
    return removed, failed


def prune_automatic_backups(backups_dir: Path, *, keep: int | None = None) -> int:
    """Keep only the newest ``keep`` automatic BURNRATE backup entries.

    Manual user-named folders/files inside ``backups_dir`` are never touched.
    """
    folder = Path(backups_dir)
    if not folder.is_dir():
        return 0
    if keep is None:
        raw = os.getenv("BURNRATE_BACKUP_RETENTION_COUNT", str(BACKUP_RETENTION_DEFAULT)).strip()
        try:
            keep = max(0, int(raw))
        except ValueError:
            keep = BACKUP_RETENTION_DEFAULT
    candidates: list[tuple[float, Path]] = []
    try:
        entries = list(folder.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.startswith(_AUTOMATIC_BACKUP_PREFIXES):
            continue
        if entry.name.endswith(("-wal", "-shm")) or entry.name.endswith(db_lock.OWN_SIDECAR_SUFFIXES):
            continue  # a database kept here may have SQLite's sidecars and BURNRATE's lock: not entries
        try:
            if _is_symlink_or_surrogate(entry):
                continue
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        candidates.append((mtime, entry))
    if len(candidates) <= keep:
        return 0
    candidates.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    removed = 0
    for _mtime, stale in candidates[keep:]:
        try:
            if stale.is_dir():
                shutil.rmtree(stale, ignore_errors=False)
            else:
                _remove_database_file(stale)
            removed += 1
        except OSError:
            continue
    return removed


def maybe_create_verified_backup(
    path: Path,
    *,
    interval_seconds: float = 24 * 3600,
    now: datetime | None = None,
) -> Path | None:
    """Create a verified ``auto-verified-*.db`` backup if missing or older than ``interval_seconds``."""
    if str(path) == ":memory:":
        return None
    db_path = Path(path)
    if _is_symlink_or_surrogate(db_path) or not db_path.is_file():
        return None
    backups_dir = db_path.parent / "backups"
    if backups_dir.exists() and _is_symlink_or_surrogate(backups_dir):
        return None
    current_dt = _as_utc(now or datetime.now(UTC))
    current_ts = current_dt.timestamp()
    latest_mtime: float | None = None
    if backups_dir.is_dir():
        try:
            entries = list(backups_dir.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if not (entry.name.startswith("auto-verified-") and entry.name.endswith(".db")):
                continue
            if _is_symlink_or_surrogate(entry) or not entry.is_file():
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if latest_mtime is None or mtime > latest_mtime:
                latest_mtime = mtime
    if latest_mtime is not None and (current_ts - latest_mtime) < float(interval_seconds):
        return None
    # Skip uninitialized 0-table databases (or non-BURNRATE files) so we never
    # write useless auto-verified backups of empty files.
    try:
        with connect_readonly(db_path, busy_timeout_ms=5000) as probe_conn:
            has_usage_events = probe_conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_events' LIMIT 1"
            ).fetchone()
    except (sqlite3.DatabaseError, OSError):
        return None
    if not has_usage_events:
        return None
    stamp = current_dt.strftime("%Y%m%dT%H%M%SZ")
    target = backups_dir / f"auto-verified-{stamp}-{uuid.uuid4().hex[:8]}.db"
    delete_marker = _data_delete_marker(db_path)
    backup_database(db_path, target)
    verified = False
    try:
        with connect_readonly(target, busy_timeout_ms=5000) as check_conn:
            rows = [tuple(r) for r in check_conn.execute("PRAGMA quick_check").fetchall()]
            verified = rows == [("ok",)]
    except (sqlite3.DatabaseError, OSError):
        verified = False
    if not verified:
        target.unlink(missing_ok=True)
        return None
    if _data_delete_marker(db_path) != delete_marker:
        # A computer's data was deleted while this copy was being read, so it may hold it.
        target.unlink(missing_ok=True)
        return None
    if now is not None:
        try:
            os.utime(target, (current_ts, current_ts))
        except OSError:
            pass
    prune_automatic_backups(backups_dir)
    return target


_SQLITE_READONLY_RECOVERY_CODES = frozenset(
    {
        getattr(sqlite3, "SQLITE_READONLY_RECOVERY", 264),
        getattr(sqlite3, "SQLITE_READONLY_CANTLOCK", 520),
        getattr(sqlite3, "SQLITE_READONLY_ROLLBACK", 776),
        getattr(sqlite3, "SQLITE_READONLY_DBMOVED", 1032),
        getattr(sqlite3, "SQLITE_READONLY_CANTINIT", 1288),
    }
)
_SQLITE_READONLY_PRIMARY = getattr(sqlite3, "SQLITE_READONLY", 8)

_RECOVERY_LOCKS_GUARD = threading.Lock()
_RECOVERY_LOCKS: dict[str, threading.RLock] = {}
_RECOVERY_CHECKED_LOCK = threading.Lock()
_RECOVERY_CHECKED: set[str] = set()
_OPEN_FILES: dict[str, tuple[int, int]] = {}


def _file_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino


def _recovery_lock(path: Path) -> threading.RLock:
    key = os.path.normcase(str(path.resolve()))
    with _RECOVERY_LOCKS_GUARD:
        lock = _RECOVERY_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _RECOVERY_LOCKS[key] = lock
        return lock


def _is_readonly_recovery_error(db_path: Path, exc: BaseException) -> bool:
    """True when a read-only open/query failed solely because WAL/hot-journal recovery needs RW access."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    if not db_path.is_file() or _is_symlink_or_surrogate(db_path):
        return False
    if not os.access(db_path, os.W_OK):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and code in _SQLITE_READONLY_RECOVERY_CODES:
        return True
    has_recovery_sidecar = (
        Path(f"{db_path}-wal").exists() or Path(f"{db_path}-journal").exists()
    )
    if not has_recovery_sidecar:
        return False
    if isinstance(code, int) and code == _SQLITE_READONLY_PRIMARY:
        return True
    return code is None and "readonly" in str(exc).lower()


def _is_sqlite_corruption_error(exc: sqlite3.DatabaseError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in {11, 26}:  # SQLITE_CORRUPT, SQLITE_NOTADB
        return True
    msg = str(exc).lower()
    if any(token in msg for token in ("malformed", "not a database", "corrupt")):
        return True
    if type(exc) is sqlite3.DatabaseError and not any(
        token in msg for token in ("locked", "busy", "readonly", "unable to open", "disk i/o")
    ):
        return True
    return False


def _run_health_probe(conn: sqlite3.Connection) -> bool:
    """Return True if the connection's database fails quick_check, False if healthy."""
    rows = [tuple(r) for r in conn.execute("PRAGMA quick_check").fetchall()]
    if rows != [("ok",)]:
        return True
    conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
    return False


def _probe_database_corrupt(db_path: Path) -> bool:
    """Probe ``db_path`` for SQLite corruption, falling back to RW for WAL/hot-journal crash recovery."""
    try:
        with connect_readonly(db_path, busy_timeout_ms=15000) as probe:
            return _run_health_probe(probe)
    except sqlite3.OperationalError as exc:
        if _is_readonly_recovery_error(db_path, exc):
            conn = sqlite3.connect(db_path, timeout=15)
            try:
                conn.execute("PRAGMA busy_timeout=15000")
                return _run_health_probe(conn)
            except sqlite3.DatabaseError as rw_exc:
                if _is_sqlite_corruption_error(rw_exc):
                    return True
                raise
            finally:
                conn.close()
        if _is_sqlite_corruption_error(exc):
            return True
        raise
    except sqlite3.DatabaseError as exc:
        if _is_sqlite_corruption_error(exc):
            return True
        raise


def _clear_database_caches(path: Path) -> None:
    resolved = str(Path(path).resolve())
    targets = {resolved, str(path)}
    with _RECOVERY_CHECKED_LOCK:
        _RECOVERY_CHECKED.difference_update(targets)
        for key in targets:
            _OPEN_FILES.pop(key, None)
    with _USAGE_KEYS_LOCK:
        _USAGE_KEYS_READY.difference_update(targets)
        _USAGE_KEYS_DONE.difference_update(targets)
        _USAGE_KEYS_COMPACT_DONE.difference_update(targets)
    with _RETIRED_USAGE_LOCK:
        _RETIRED_USAGE_CHECKED.difference_update(targets)
    with _GROK_DEDUPE_LOCK:
        _GROK_DEDUPE_CHECKED.difference_update(targets)
    with _MUSE_ROLLUP_LOCK:
        _MUSE_ROLLUP_CHECKED.difference_update(targets)
    for mod_name, fn_name in (
        ("spend_app.aggregate", "evict_database_memo"),
        ("spend_app.plans_value_store", "evict_plans_value_cache"),
        ("spend_app.adapters.file_cache", "clear_cache"),
        ("spend_app.adapters.unchanged", "clear_cache"),
        ("spend_app.adapters.codex_local", "clear_cache"),
        ("spend_app.adapters.claude_local", "clear_cache"),
        ("spend_app.adapters.muse_local", "clear_cache"),
        ("spend_app.adapters.copilot_local", "clear_cache"),
        ("spend_app.adapters.qoder_local", "clear_cache"),
        ("spend_app.adapters.antigravity_local", "clear_cache"),
    ):
        try:
            getattr(importlib.import_module(mod_name), fn_name)(path)
        except Exception:
            pass


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    """True when ``name`` is a table here; an index or view of that name does not count.

    ``name`` is always one of this module's own table names.
    """
    sql = f"SELECT 1 FROM sqlite_master WHERE type='table' AND name='{name}'"
    return connection.execute(sql).fetchone() is not None


def _is_verified_restore_candidate(candidate: Path) -> bool:
    if _is_symlink_or_surrogate(candidate) or not candidate.is_file():
        return False
    try:
        uri = candidate.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA query_only=ON")
            rows = [tuple(r) for r in conn.execute("PRAGMA quick_check").fetchall()]
            if rows != [("ok",)]:
                return False
            if not _table_exists(conn, "app_meta"):
                return False
            ver_row = conn.execute(
                "SELECT value FROM app_meta WHERE key='schema_version'"
            ).fetchone()
            if ver_row is None:
                return False
            version = int(ver_row[0])
            return 0 <= version <= SCHEMA_VERSION
    except (sqlite3.DatabaseError, OSError, TypeError, ValueError):
        return False


def _seed_fresh_database_file(target: Path) -> None:
    """Seed a clean baseline BURNRATE schema into ``target`` via raw sqlite3 without module locks.

    Called inside ``_recovery_lock(db_path)`` during ``reinitialized_fresh`` staging so
    a concurrent ``connect()`` never observes a missing or 0-table database file once the
    leaf recovery lock is released.
    """
    with closing(sqlite3.connect(target, timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA_SQL)
        ensure_activity_table_shapes(conn)
        ensure_quota_pace_table(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS subscription_plans("
            "id INTEGER PRIMARY KEY, version INTEGER NOT NULL DEFAULT 1, end_date TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS subscription_mutations("
            "request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, response TEXT NOT NULL)"
        )
        sub_cols = {row[1] for row in conn.execute("PRAGMA table_info(subscriptions)")}
        if "plan_id" not in sub_cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN plan_id INTEGER REFERENCES subscription_plans(id)"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_subscription_terms_plan "
            "ON subscriptions(plan_id,start_date)"
        )
        daily_cols = {row[1] for row in conn.execute("PRAGMA table_info(subscription_daily_costs)")}
        if "cost_decimal" not in daily_cols:
            conn.execute("ALTER TABLE subscription_daily_costs ADD COLUMN cost_decimal TEXT")
        migrate_release_a(conn)
        seed_subscriptions(conn)
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
        # Keep the staged file in DELETE journal mode so atomic replace leaves no sidecars.
        conn.execute("PRAGMA journal_mode=DELETE")


def _find_verified_backup_candidate(backups_dir: Path) -> Path | None:
    if not backups_dir.is_dir() or _is_symlink_or_surrogate(backups_dir):
        return None
    candidates: list[tuple[float, Path]] = []
    try:
        entries = list(backups_dir.iterdir())
    except OSError:
        return None
    for entry in entries:
        if entry.name.startswith("corrupt-"):
            continue
        if _is_symlink_or_surrogate(entry):
            continue
        if not entry.is_file() or entry.suffix != ".db":
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        candidates.append((mtime, entry))
    candidates.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    for _mtime, candidate in candidates:
        if _is_verified_restore_candidate(candidate):
            return candidate
    return None


def recover_corrupt_database(
    path: Path,
    *,
    allow_fresh_reinit: bool = True,
    now: datetime | None = None,
) -> dict | None:
    """Detect genuine SQLite corruption, quarantine files, and restore from a verified backup.

    Healthy databases (including valid SQLite databases with unknown schemas)
    return ``None`` untouched. Symlinks and Windows name-surrogate junctions
    on the database or its WAL/SHM/journal sidecars are rejected immediately.

    Lock-ordering invariant: ``_recovery_lock(db_path)`` is a strict leaf lock
    (bottom of the lock hierarchy). No higher-level module locks (cache locks,
    ``db_secret_lock``, migration locks, etc.) may ever be acquired while it is
    held; cache eviction runs strictly after ``_recovery_lock(db_path)`` is
    released.
    """
    if str(path) == ":memory:":
        return None
    db_path = Path(path)
    if _is_symlink_or_surrogate(db_path):
        raise RuntimeError(f"Refusing to access symlinked or reparse database: {db_path}")

    # Import before entering leaf _recovery_lock(db_path) to avoid acquiring
    # Python's import lock while holding the recovery lock.
    from spend_app.local_access import protect_file

    def restore(*, allow_fresh_reinit: bool) -> dict | None:
        if _is_symlink_or_surrogate(db_path):
            raise RuntimeError(f"Refusing to access symlinked or reparse database: {db_path}")
        if not db_path.exists():
            return None
        if not db_path.is_file():
            raise RuntimeError(f"Database path is not a regular file: {db_path}")

        wal_path = Path(f"{db_path}-wal")
        shm_path = Path(f"{db_path}-shm")
        journal_path = Path(f"{db_path}-journal")
        for sidecar in (wal_path, shm_path, journal_path):
            if _is_symlink_or_surrogate(sidecar):
                raise RuntimeError(f"Refusing to access symlinked or reparse sidecar: {sidecar}")

        # Re-probe corruption while holding the per-DB lock so a concurrent
        # recovery that already restored the DB causes waiters to return None.
        if not _probe_database_corrupt(db_path):
            return None

        backups_dir = db_path.parent / "backups"
        if backups_dir.exists() and _is_symlink_or_surrogate(backups_dir):
            raise RuntimeError(f"Refusing to use symlinked or reparse backups directory: {backups_dir}")

        candidate = _find_verified_backup_candidate(backups_dir)
        if candidate is None and not allow_fresh_reinit:
            raise RuntimeError(
                "Database is corrupted and no verified backup is available for restore."
            )

        # Stage the verified backup (or clean baseline schema when reinitializing
        # fresh) BEFORE moving any live artifact so a transient failure never
        # leaves db_path missing or exposes an empty 0-table DB to concurrent connect().
        staging_path: Path | None = None
        fd, staging_name = tempfile.mkstemp(prefix=".burnrate-restore-", dir=db_path.parent)
        os.close(fd)
        staging_path = Path(staging_name)
        try:
            if candidate is not None:
                backup_database(candidate, staging_path)
            else:
                _seed_fresh_database_file(staging_path)
        except Exception:
            _remove_database_file(staging_path)
            raise

        moved_artifacts: list[tuple[Path, Path]] = []
        qdir: Path | None = None
        marked = False
        try:
            current_dt = _as_utc(now or datetime.now(UTC))
            stamp = current_dt.strftime("%Y%m%dT%H%M%SZ")
            backups_dir.mkdir(parents=True, exist_ok=True)
            candidate_qdir = backups_dir / f"corrupt-{stamp}"
            if candidate_qdir.exists():
                candidate_qdir = backups_dir / f"corrupt-{stamp}-{uuid.uuid4().hex[:8]}"
            candidate_qdir.mkdir(parents=True, exist_ok=False)
            qdir = candidate_qdir
            if os.name != "nt":
                for folder in (backups_dir, qdir):
                    try:
                        os.chmod(folder, 0o700)
                    except OSError:
                        pass

            db_recovery.begin(db_path, qdir, staging_path, candidate)
            marked = True
            # Quarantine sidecars BEFORE moving db_path so a concurrent connect()
            # can never create a fresh DB file next to a still-present corrupt -wal.
            for artifact in (wal_path, shm_path, journal_path, db_path):
                if _is_symlink_or_surrogate(artifact):
                    raise RuntimeError(f"Refusing to quarantine symlinked or reparse file: {artifact}")
                if not artifact.exists():
                    continue
                dest = qdir / artifact.name
                try:
                    db_recovery.move(artifact, dest)
                except FileNotFoundError:
                    # The last SQLite reader can checkpoint and retire its
                    # sidecars while we wait for Windows to release them.
                    if artifact != db_path and not os.path.lexists(artifact) and qdir.is_dir():
                        continue
                    raise
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    shutil.move(str(artifact), str(dest))
                moved_artifacts.append((artifact, dest))
                try:
                    protect_file(dest)
                except OSError:
                    if os.name != "nt":
                        try:
                            os.chmod(dest, 0o600)
                        except OSError:
                            pass

            if staging_path is not None:
                db_recovery.move(staging_path, db_path)
                staging_path = None
                try:
                    protect_file(db_path)
                except OSError:
                    if os.name != "nt":
                        try:
                            os.chmod(db_path, 0o600)
                        except OSError:
                            pass
        except Exception:
            if staging_path is None:
                # The replacement was already published. Its marker allows
                # a later initializer to finish without reverting new writes.
                raise
            # Roll back ALL moved artifacts regardless of allow_fresh_reinit.
            for orig, qdest in reversed(moved_artifacts):
                if qdest.exists() and not orig.exists():
                    try:
                        db_recovery.move(qdest, orig)
                    except OSError as rb_exc:
                        if rb_exc.errno == errno.EXDEV:
                            try:
                                shutil.move(str(qdest), str(orig))
                            except OSError:
                                pass
            if qdir is not None and qdir.is_dir():
                unrestored = {
                    qdest
                    for orig, qdest in moved_artifacts
                    if qdest.exists() and not orig.exists()
                }
                if marked and not unrestored:
                    db_recovery.finish(db_path)
                try:
                    for leftover in list(qdir.iterdir()):
                        if leftover in unrestored:
                            continue
                        try:
                            leftover.unlink(missing_ok=True)
                        except OSError:
                            pass
                except OSError:
                    pass
                try:
                    qdir.rmdir()
                except OSError:
                    pass
            raise
        finally:
            if staging_path is not None:
                _remove_database_file(staging_path)

        db_recovery.finish(db_path)
        return receipt(qdir, candidate.name if candidate else None)

    def receipt(folder: Path, backup: str | None) -> dict:
        return {
            "recovered": True,
            "action": "restored_backup" if backup else "reinitialized_fresh",
            "quarantineDir": str(folder),
            "restoredFrom": backup,
        }

    # Resume before the existence check. A missing file can be the interval
    # between quarantine and publication, not a first launch.
    with db_lock.exclusive(db_path), _recovery_lock(db_path):
        interrupted = db_recovery.resume(db_path, _find_verified_backup_candidate)
        if interrupted and interrupted.published:
            result = receipt(interrupted.folder, interrupted.backup)
        else:
            require_backup = interrupted is not None and interrupted.backup is not None
            result = restore(allow_fresh_reinit=allow_fresh_reinit and not require_backup)

    # Strictly AFTER releasing leaf _recovery_lock(db_path): clear higher-level caches
    # so no lock-order inversion with file_cache._LOCK, _USAGE_KEYS_LOCK, etc. is possible.
    if interrupted or result is not None:
        _clear_database_caches(db_path)
    return result


@contextmanager
def _rebuild_transaction(connection: sqlite3.Connection) -> Iterator[None]:
    """Rebuild tables in one immediate transaction with foreign keys off.

    Whatever the caller had open is committed first. A failure in the ``with``
    block rolls the rebuild back, and foreign keys are switched on again either
    way, so a failed rebuild leaves the table as it was.
    """
    connection.commit()
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise
    finally:
        connection.execute("PRAGMA foreign_keys=ON")


def rebuild_subscriptions_for_quarterly(connection: sqlite3.Connection) -> None:
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='subscriptions'"
    ).fetchone()
    if row is None or "quarterly" in (row[0] or ""):
        return
    with _rebuild_transaction(connection):
        connection.execute("DROP TABLE IF EXISTS subscriptions_rebuild")
        connection.execute(
            """
            CREATE TABLE subscriptions_rebuild (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tool_key TEXT NOT NULL,
                name TEXT NOT NULL,
                amount_usd REAL NOT NULL CHECK (amount_usd >= 0),
                cadence TEXT NOT NULL CHECK (cadence IN ('monthly', 'quarterly', 'annual')),
                start_date TEXT NOT NULL,
                end_date TEXT
            )
            """
        )
        connection.execute(
            """
            INSERT INTO subscriptions_rebuild(id, tool_key, name, amount_usd, cadence, start_date, end_date)
            SELECT id, tool_key, name, amount_usd, cadence, start_date, end_date FROM subscriptions
            """
        )
        connection.execute("DROP TABLE subscriptions")
        connection.execute("ALTER TABLE subscriptions_rebuild RENAME TO subscriptions")
        violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError("subscriptions rebuild produced foreign key violations")


def rebuild_ingest_runs_for_partial(connection: sqlite3.Connection) -> None:
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='ingest_runs'"
    ).fetchone()
    if row is None or "partial" in (row[0] or ""):
        return
    with _rebuild_transaction(connection):
        connection.execute("DROP TABLE IF EXISTS ingest_runs_rebuild")
        connection.execute(
            """
            CREATE TABLE ingest_runs_rebuild (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL CHECK (status IN ('running', 'success', 'failed', 'skipped', 'partial')),
                events_written INTEGER NOT NULL DEFAULT 0,
                error TEXT
            )
            """
        )
        connection.execute(
            """
            INSERT INTO ingest_runs_rebuild(id, source, started_at, finished_at, status, events_written, error)
            SELECT id, source, started_at, finished_at, status, events_written, error FROM ingest_runs
            """
        )
        connection.execute("DROP TABLE ingest_runs")
        connection.execute("ALTER TABLE ingest_runs_rebuild RENAME TO ingest_runs")


def ensure_quota_pace_table(connection: sqlite3.Connection) -> None:
    connection.executescript(PACE_SCHEMA_SQL)


LOCAL_USAGE_HISTORY_INDEXES = {
    "idx_usage_events_local_source_ingested": "usage_events",
    "idx_unpriced_usage_local_source_ingested": "unpriced_usage_events",
}

TRAYCER_SOURCE_INDEXES = {
    "idx_usage_events_traycer_session": "usage_events",
    "idx_unpriced_usage_traycer_session": "unpriced_usage_events",
}


def ensure_local_usage_history_indexes(connection: sqlite3.Connection) -> None:
    for index, table in LOCAL_USAGE_HISTORY_INDEXES.items():
        connection.execute(
            f"CREATE INDEX IF NOT EXISTS {index} ON {table}(source, ingested_at DESC) "
            "WHERE raw_id NOT LIKE 'm:%'"
        )


def ensure_traycer_source_indexes(connection: sqlite3.Connection) -> None:
    for index, table in TRAYCER_SOURCE_INDEXES.items():
        connection.execute(
            f"CREATE INDEX IF NOT EXISTS {index} ON {table}(session_id, tool_key) "
            "WHERE source = 'traycer_local'"
        )
    # The Traycer overlap checks look up native (non-Traycer) rows by session, which the partial
    # indexes above cannot serve. usage_events has idx_usage_events_session for that; without the
    # same index the unpriced table was scanned once per Traycer session on every collection pass.
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_unpriced_usage_session ON unpriced_usage_events(session_id)"
    )
    tables = {
        row[0]
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "quotas" in tables:
        connection.execute("CREATE INDEX IF NOT EXISTS idx_quotas_polled_at ON quotas(polled_at)")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_quotas_lane_polled "
            "ON quotas(provider_key, limit_key, polled_at DESC, id DESC)"
        )
    if "ingest_runs" in tables:
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_ingest_runs_source_status_finished "
            "ON ingest_runs(source, status, finished_at)"
        )


def ensure_activity_table_shapes(connection: sqlite3.Connection) -> None:
    quota_columns = {row[1] for row in connection.execute("PRAGMA table_info('quotas')")}
    agent_columns = {row[1] for row in connection.execute("PRAGMA table_info('agent_runs')")}
    stale_quotas = bool(quota_columns) and "provider_key" not in quota_columns
    stale_agent_runs = bool(agent_columns) and "run_id" in agent_columns
    if stale_quotas or stale_agent_runs:
        with _rebuild_transaction(connection):
            if stale_quotas:
                connection.execute("DROP TABLE quotas")
            if stale_agent_runs:
                connection.execute("DROP TABLE agent_runs")
    connection.executescript(ACTIVITY_SCHEMA_SQL)


REQUIRED_SCHEMA_OBJECTS = frozenset(
    {
        "app_meta",
        "usage_events",
        "unpriced_usage_events",
        "model_prices",
        "subscriptions",
        "subscription_plans",
        "subscription_mutations",
        "subscription_daily_costs",
        "sessions",
        "ingest_runs",
        "pricing_gaps",
        "pricing_gap_events",
        "provider_cost_buckets",
        "coverage_gap_events",
        "opencode_session_progress",
        "quotas",
        "quota_pace_samples",
        "balance_samples",
        "agent_runs",
        "idx_quota_pace_samples_window",
        "idx_balance_samples_source",
        "idx_ingest_runs_source_id",
        "idx_ingest_runs_status_finished",
        "idx_ingest_runs_started_at",
        "idx_usage_events_epoch",
        "idx_unpriced_usage_epoch",
        *LOCAL_USAGE_HISTORY_INDEXES,
        *TRAYCER_SOURCE_INDEXES,
        "idx_unpriced_usage_session",
        "idx_quotas_polled_at",
        "idx_quotas_lane_polled",
        "idx_ingest_runs_source_status_finished",
    }
)

INGEST_RUN_RETENTION_HOURS = 24
INGEST_RUN_KEEP_PER_SOURCE = 200


def schema_is_current(connection: sqlite3.Connection) -> bool:
    """True when the database already carries the current schema and seeds.

    Every scheduler job and poller calls ``initialize`` defensively. Running
    the full migration script each time cost a write transaction every few
    seconds (the schema-version upsert) and contended with ingest writers.
    A current database is recognised by its version stamp, seed stamp and the
    presence of every required table and index, so a partially migrated or
    externally modified file still takes the full path.
    """
    try:
        rows = connection.execute(
            "SELECT key, value FROM app_meta WHERE key IN ('schema_version', ?)",
            (SUBSCRIPTION_SEED_VERSION_KEY,),
        ).fetchall()
    except sqlite3.OperationalError:
        return False
    meta = {row[0]: row[1] for row in rows}
    if meta.get("schema_version") != str(SCHEMA_VERSION):
        return False
    if SUBSCRIPTION_SEED_VERSION_KEY not in meta:
        return False
    present = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
        )
    }
    return REQUIRED_SCHEMA_OBJECTS <= present and sweep_tracking_ready(connection)


def _iso_before(stamp: str, delta: timedelta) -> str:
    """``stamp`` moved back by ``delta``, as an ISO string in the zone ``stamp`` uses."""
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return (moment - delta).isoformat().replace("+00:00", "Z")


def prune_ingest_runs(
    connection: sqlite3.Connection,
    *,
    now: str | None = None,
    retention_hours: int = INGEST_RUN_RETENTION_HOURS,
    keep_per_source: int = INGEST_RUN_KEEP_PER_SOURCE,
) -> int:
    """Drop finished ingest-run history older than the retention window.

    The 15-second local cadence writes five run rows per cycle (about 29k per
    day). Nothing reads history beyond the latest run per source and the
    latest success, so old rows only slowed those lookups and grew the file.
    The newest ``keep_per_source`` rows of every source are always kept, so
    the latest status and last success survive even for dormant sources.
    """
    cutoff = _iso_before(now or utc_now(), timedelta(hours=retention_hours))
    if not _table_exists(connection, "ingest_runs"):
        return 0
    cursor = connection.execute(
        """
        DELETE FROM ingest_runs
        WHERE finished_at IS NOT NULL
          AND started_at < ?
          AND id NOT IN (
              SELECT r.id FROM ingest_runs AS r
              WHERE r.source = ingest_runs.source
              ORDER BY r.id DESC LIMIT ?
          )
          AND id NOT IN (
              SELECT MAX(id) FROM ingest_runs
              WHERE status IN ('success', 'partial') GROUP BY source
          )
        """,
        (cutoff, int(keep_per_source)),
    )
    return int(cursor.rowcount or 0)


QUOTA_RETENTION_DAYS = 30
QUOTA_KEEP_PER_LANE = 5


def prune_quotas(
    connection: sqlite3.Connection,
    *,
    now: str | None = None,
    retention_days: int = QUOTA_RETENTION_DAYS,
    keep_per_lane: int = QUOTA_KEEP_PER_LANE,
) -> int:
    """Drop quota snapshots and pace samples older than ``retention_days``.

    Always retains the newest ``keep_per_lane`` snapshots per ``(provider_key,
    limit_key, sync-origin)`` so dormant or synced providers keep their last
    known status.
    """
    cutoff = _iso_before(now or utc_now(), timedelta(days=retention_days))
    removed = 0
    if _table_exists(connection, "quotas"):
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_quotas_lane_id ON quotas(provider_key, limit_key, id)"
        )
        cur = connection.execute(
            """
            DELETE FROM quotas
            WHERE polled_at < ?
              AND id NOT IN (
                  SELECT q.id FROM quotas AS q
                  WHERE q.provider_key = quotas.provider_key
                    AND q.limit_key = quotas.limit_key
                    AND (CASE WHEN q.source LIKE 'sync:%' THEN q.source ELSE '' END)
                        = (CASE WHEN quotas.source LIKE 'sync:%' THEN quotas.source ELSE '' END)
                  ORDER BY q.id DESC LIMIT ?
              )
            """,
            (cutoff, int(keep_per_lane)),
        )
        removed += int(cur.rowcount or 0)
    if _table_exists(connection, "quota_pace_samples"):
        cur_pace = connection.execute(
            "DELETE FROM quota_pace_samples WHERE sampled_at < ?",
            (cutoff,),
        )
        removed += int(cur_pace.rowcount or 0)
    return removed


BALANCE_RETENTION_DAYS = 90
BALANCE_KEEP_PER_LANE = 5
OWNER_SESSION_RETENTION_DAYS = 30
REQUEST_RECEIPT_RETENTION_DAYS = 7
MAX_ATTENTION_REQUEST_KEYS = 200
MAX_CONNECTION_REQUEST_RECEIPTS = 100


def prune_retention_tables(
    connection: sqlite3.Connection,
    *,
    now: str | None = None,
    balance_retention_days: int = BALANCE_RETENTION_DAYS,
    balance_keep_per_lane: int = BALANCE_KEEP_PER_LANE,
    session_retention_days: int = OWNER_SESSION_RETENTION_DAYS,
    request_retention_days: int = REQUEST_RECEIPT_RETENTION_DAYS,
    max_connection_requests: int = MAX_CONNECTION_REQUEST_RECEIPTS,
) -> dict[str, int]:
    """Prune unbounded secondary tables and idempotency receipts safely.

    Never deletes usage accounting rows or active ingestion cursor checkpoints
    that prevent double-counting.
    """
    stamp = now or utc_now()
    now_dt = _as_utc(datetime.fromisoformat(stamp.replace("Z", "+00:00")))
    balance_cutoff = (now_dt - timedelta(days=balance_retention_days)).isoformat().replace("+00:00", "Z")
    session_cutoff = (now_dt - timedelta(days=session_retention_days)).isoformat().replace("+00:00", "Z")
    request_cutoff = now_dt - timedelta(days=request_retention_days)
    counts = {
        "balance_samples": 0,
        "owner_sessions": 0,
        "attention_requests": 0,
        "connection_requests": 0,
    }
    if _table_exists(connection, "balance_samples"):
        cur = connection.execute(
            """
            DELETE FROM balance_samples
            WHERE sampled_at < ?
              AND id NOT IN (
                  SELECT b.id FROM balance_samples AS b
                  WHERE b.provider_key = balance_samples.provider_key
                    AND b.source = balance_samples.source
                  ORDER BY b.id DESC LIMIT ?
              )
            """,
            (balance_cutoff, int(balance_keep_per_lane)),
        )
        counts["balance_samples"] = int(cur.rowcount or 0)

    if _table_exists(connection, "owner_sessions"):
        cur = connection.execute(
            """
            DELETE FROM owner_sessions
            WHERE (revoked_at IS NOT NULL AND revoked_at < ?)
               OR expires_at < ?
            """,
            (session_cutoff, session_cutoff),
        )
        counts["owner_sessions"] = int(cur.rowcount or 0)

    if _table_exists(connection, "app_meta"):
        attn_rows = connection.execute(
            "SELECT key, value FROM app_meta WHERE key LIKE 'attention.v1.request.%' ORDER BY rowid ASC"
        ).fetchall()
        legacy_keys: list[str] = []
        expired_keys: list[str] = []
        for row in attn_rows:
            k, raw_v = row[0], row[1]
            parsed = None
            try:
                parsed = json.loads(raw_v) if raw_v else None
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and isinstance(parsed.get("at"), str):
                try:
                    recorded_dt = datetime.fromisoformat(parsed["at"].replace("Z", "+00:00"))
                    if recorded_dt.tzinfo is None:
                        recorded_dt = recorded_dt.replace(tzinfo=UTC)
                    if recorded_dt < request_cutoff:
                        expired_keys.append(k)
                except ValueError:
                    expired_keys.append(k)
            else:
                legacy_keys.append(k)
        if len(legacy_keys) > MAX_ATTENTION_REQUEST_KEYS:
            expired_keys.extend(legacy_keys[: len(legacy_keys) - MAX_ATTENTION_REQUEST_KEYS])
        for k in expired_keys:
            counts["attention_requests"] += int(
                connection.execute("DELETE FROM app_meta WHERE key=?", (k,)).rowcount or 0
            )

        conn_row = connection.execute(
            "SELECT value FROM app_meta WHERE key='connections.v2'"
        ).fetchone()
        if conn_row and conn_row[0]:
            try:
                state = json.loads(conn_row[0])
            except ValueError:
                state = None
            if isinstance(state, dict) and isinstance(state.get("requests"), dict):
                reqs = state["requests"]
                if len(reqs) > max_connection_requests:
                    keys = list(reqs.keys())
                    drop = keys[: len(keys) - max_connection_requests]
                    for k in drop:
                        reqs.pop(k, None)
                    connection.execute(
                        "UPDATE app_meta SET value=? WHERE key='connections.v2'",
                        (json.dumps(state, sort_keys=True),),
                    )
                    counts["connection_requests"] = len(drop)
    return counts


# Acknowledged usage checkpoints kept behind the oldest hub position. Each is
# one small row; together they let a computer resend exactly what a hub lost
# when it was restored from a backup, instead of its whole history.
USAGE_MARKS_RETAINED = 20_000


def prune_usage_changes(
    connection: sqlite3.Connection,
    *,
    acknowledged_seq: int | None = None,
) -> int:
    """Compact ``usage_changes`` by removing Hub-acknowledged rows and superseded duplicates.

    - When one or more ``sync.cursor.v1:*`` entries exist in ``app_meta``, any
      journal entry ``seq <= min(cursor.change_seq)`` has already been received
      by every paired Hub and is deleted.
    - Superseded earlier entries for the same ``raw_id`` are also compacted to
      their latest ``seq``, matching ``export_sync_batch``'s identity collapse.
    """
    if not _table_exists(connection, "usage_changes"):
        return 0
    removed = 0
    safe_seq: int | None = None
    if _table_exists(connection, "app_meta"):
        rows = connection.execute(
            "SELECT value FROM app_meta WHERE key >= 'sync.cursor.v1:' AND key < 'sync.cursor.v1;'"
        ).fetchall()
        seqs: list[int] = []
        for (raw_val,) in rows:
            try:
                parsed = json.loads(raw_val)
                seqs.append(int(parsed.get("change_seq") or 0))
            except (ValueError, TypeError, AttributeError):
                seqs.append(0)
        if seqs:
            safe_seq = min(seqs)
    if safe_seq is None and acknowledged_seq is not None and acknowledged_seq > 0:
        safe_seq = int(acknowledged_seq)
    if safe_seq is not None and safe_seq > 0:
        cur = connection.execute("DELETE FROM usage_changes WHERE seq <= ?", (safe_seq,))
        removed += int(cur.rowcount or 0)
        # Keep the acknowledged checkpoint itself. Superseded unacknowledged
        # mutations remain provable even after the lightweight journal folds them.
        # Keep a bounded run of older checkpoints too: a hub restored from a
        # backup is behind this position and needs the changes after its own.
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='usage_change_marks'"
        ).fetchone():
            connection.execute(
                "DELETE FROM usage_change_marks WHERE seq < ?", (safe_seq - USAGE_MARKS_RETAINED,)
            )
    cur_dedup = connection.execute(
        """
        DELETE FROM usage_changes
        WHERE seq NOT IN (
            SELECT MAX(seq) FROM usage_changes GROUP BY raw_id
        )
        """
    )
    removed += int(cur_dedup.rowcount or 0)
    from spend_app.sync_continuity import prune_received_journal
    prune_received_journal(connection)
    return removed


_USAGE_CACHE_HOUR_US = 3_600_000_000


def _usage_cache_bucket_sql(reference: str) -> str:
    # SQLite integer division truncates toward zero; keep pre-epoch hours
    # aligned with Python's floor division as well.
    epoch = f"{reference}.occurred_epoch_us" if reference else "occurred_epoch_us"
    return (
        f"CASE WHEN {epoch} >= 0 THEN {epoch} / {_USAGE_CACHE_HOUR_US} "
        f"ELSE ({epoch} - {_USAGE_CACHE_HOUR_US - 1}) / {_USAGE_CACHE_HOUR_US} END"
    )


@contextmanager
def _once_meta_migration(path: Path, marker: str) -> Iterator[sqlite3.Connection | None]:
    """Double-checked ``app_meta`` guard under ``BEGIN IMMEDIATE``."""
    with connect(path) as connection:
        if connection.execute("SELECT 1 FROM app_meta WHERE key=?", (marker,)).fetchone():
            yield None
            return
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute("SELECT 1 FROM app_meta WHERE key=?", (marker,)).fetchone():
            yield None
            return
        yield connection


_USAGE_CACHE_TABLE = (
    "CREATE TABLE IF NOT EXISTS usage_cache_revisions ("
    "bucket INTEGER PRIMARY KEY, revision INTEGER NOT NULL) WITHOUT ROWID"
)

_PRICED_LINKS = (
    ("insert", "INSERT", "NEW.raw_id"),
    ("delete", "DELETE", "OLD.raw_id"),
    ("rename", "UPDATE OF raw_id", "OLD.raw_id,NEW.raw_id"),
)


def usage_cache_links_ready(connection: sqlite3.Connection) -> bool:
    return connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND tbl_name='usage_events' "
        "AND name IN ('cache_staged_insert','cache_staged_delete','cache_staged_rename')"
    ).fetchone()[0] == len(_PRICED_LINKS)


def ensure_usage_cache_links(connection: sqlite3.Connection) -> None:
    """Invalidate a staged event's hour when its priced copy appears or disappears.

    Today's upserts remove the opposite copy. An older store can contain
    both, in different hours. Look up just the affected IDs via the unique
    index. Never delete the older evidence or scan the history for twins.
    """
    connection.execute(_USAGE_CACHE_TABLE)
    for name, action, ids in _PRICED_LINKS:
        guard = "WHEN NEW.raw_id != OLD.raw_id " if name == "rename" else ""
        connection.execute(
            f"CREATE TRIGGER IF NOT EXISTS cache_staged_{name} "
            f"AFTER {action} ON usage_events {guard}BEGIN "
            "INSERT INTO usage_cache_revisions(bucket, revision) "
            f"SELECT {_usage_cache_bucket_sql('')},1 FROM unpriced_usage_events "
            f"WHERE raw_id IN ({ids}) AND occurred_epoch_us IS NOT NULL "
            "ON CONFLICT(bucket) DO UPDATE SET revision=usage_cache_revisions.revision+1; END"
        )


def _apply_usage_cache_revisions(connection: sqlite3.Connection) -> None:
    marker = "cache.usage-revisions.v1"
    connection.execute(_USAGE_CACHE_TABLE)

    def touch(reference: str, condition: str) -> str:
        return (
            "INSERT INTO usage_cache_revisions(bucket, revision) "
            f"SELECT {_usage_cache_bucket_sql(reference)}, 1 WHERE {condition} "
            "ON CONFLICT(bucket) DO UPDATE SET revision=usage_cache_revisions.revision+1;"
        )

    for table in ("usage_events", "unpriced_usage_events"):
        for action, reference in (("INSERT", "NEW"), ("DELETE", "OLD")):
            connection.execute(
                f"CREATE TRIGGER IF NOT EXISTS cache_{table}_{action.lower()} "
                f"AFTER {action} ON {table} "
                f"BEGIN {touch(reference, reference + '.occurred_epoch_us IS NOT NULL')} END"
            )
        new_bucket = _usage_cache_bucket_sql("NEW")
        old_bucket = _usage_cache_bucket_sql("OLD")
        connection.execute(
            f"CREATE TRIGGER IF NOT EXISTS cache_{table}_update AFTER UPDATE ON {table} "
            f"BEGIN {touch('OLD', 'OLD.occurred_epoch_us IS NOT NULL')} "
            + touch(
                "NEW",
                "NEW.occurred_epoch_us IS NOT NULL AND "
                f"(OLD.occurred_epoch_us IS NULL OR ({new_bucket}) != ({old_bucket}))",
            )
            + " END"
        )
        connection.execute(
            "INSERT OR IGNORE INTO usage_cache_revisions(bucket, revision) "
            f"SELECT {_usage_cache_bucket_sql('')}, 1 FROM {table} "
            "WHERE occurred_epoch_us IS NOT NULL GROUP BY 1"
        )
    connection.execute("INSERT INTO app_meta(key,value) VALUES(?, '1')", (marker,))


def ensure_usage_cache_revisions(path: Path) -> None:
    """Track changed usage hours independently of the compacted sync journal.

    Revisions include local and imported rows, and persist deletion
    tombstones. A recent insert must not invalidate cached settled history.
    The additive table, triggers, seed and readiness marker commit together.
    """
    marker = "cache.usage-revisions.v1"
    with _once_meta_migration(path, marker) as connection:
        if connection is None:
            return
        _apply_usage_cache_revisions(connection)


def has_usage_cache_revisions(connection: sqlite3.Connection) -> bool:
    """True when usage_events / unpriced_usage_events mutation triggers are installed."""
    try:
        return (
            connection.execute(
                "SELECT 1 FROM app_meta WHERE key = 'cache.usage-revisions.v1' LIMIT 1"
            ).fetchone()
            is not None
        )
    except sqlite3.OperationalError:
        return False


def usage_cache_revision(
    connection: sqlite3.Connection, start: datetime, end: datetime
) -> tuple[tuple[int, int], ...]:
    """Revisions for hours intersecting half-open ``[start, end)``.

    Model/tool/machine corrections can leave token sums and ingest stamps
    unchanged. Hour-scoped revisions catch them without a history scan or
    invalidating settled rows for activity in the recent live slice.
    """
    from spend_app.timeutil import epoch_micros

    start_us, end_us = epoch_micros(start), epoch_micros(end)
    if end_us <= start_us:
        return ()
    return tuple(
        tuple(row)
        for row in connection.execute(
            "SELECT bucket, revision FROM usage_cache_revisions "
            "WHERE bucket >= ? AND bucket <= ? ORDER BY bucket",
            (start_us // _USAGE_CACHE_HOUR_US, (end_us - 1) // _USAGE_CACHE_HOUR_US),
        )
    )


INGEST_ERROR_REDACT_KEY = "repair.ingest_error_redaction.v1"
SETUP_META_KEY = "app_setup.v1"
SPOKE_SYNC_ERROR_REDACT_KEY = "repair.spoke_sync_error_redaction.v1"
INGEST_ERROR_REDACT_BATCH_SIZE = 500


def _redact_legacy_sync_error_in_tx(connection) -> bool:
    """Rewrite any non-fixed spokeConfig.lastSyncError in app_setup.v1 to 'sync_failed'."""
    row = connection.execute(
        "SELECT value FROM app_meta WHERE key=?", (SETUP_META_KEY,)
    ).fetchone()
    if not row or not row[0]:
        return False
    try:
        data = json.loads(row[0])
    except ValueError:
        return True
    if not isinstance(data, dict):
        return True
    spoke = data.get("spokeConfig")
    if isinstance(spoke, dict) and "lastSyncError" in spoke:
        current = spoke.get("lastSyncError")
        if current not in (None, ""):
            from spend_app.setup_wizard import normalize_spoke_sync_error

            normalized = normalize_spoke_sync_error(current)
        else:
            normalized = None
        if normalized != current:
            spoke["lastSyncError"] = normalized
            connection.execute(
                "UPDATE app_meta SET value=? WHERE key=?",
                (
                    json.dumps(data, separators=(",", ":"), sort_keys=True),
                    SETUP_META_KEY,
                ),
            )
    return True


def redact_legacy_ingest_errors(
    path: Path,
    *,
    batch_size: int = INGEST_ERROR_REDACT_BATCH_SIZE,
) -> int:
    """Scrub pre-existing ingest_runs.error rows and legacy lastSyncError once per database."""
    from spend_app.redact import redact

    db_path = Path(path)
    with connect(db_path) as connection:
        ingest_done = bool(
            connection.execute(
                "SELECT 1 FROM app_meta WHERE key=?", (INGEST_ERROR_REDACT_KEY,)
            ).fetchone()
        )
        sync_done = bool(
            connection.execute(
                "SELECT 1 FROM app_meta WHERE key=?", (SPOKE_SYNC_ERROR_REDACT_KEY,)
            ).fetchone()
        )
        has_setup = bool(
            connection.execute(
                "SELECT 1 FROM app_meta WHERE key=?", (SETUP_META_KEY,)
            ).fetchone()
        )
        if ingest_done and (sync_done or not has_setup):
            return 0

    if not sync_done or not ingest_done:
        with connect(db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if _redact_legacy_sync_error_in_tx(connection):
                connection.execute(
                    "INSERT INTO app_meta(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (SPOKE_SYNC_ERROR_REDACT_KEY, json.dumps({"at": utc_now()})),
                )

    if ingest_done:
        return 0

    step = max(1, int(batch_size))
    last_rowid = 0
    updated = 0
    while True:
        with connect(db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM app_meta WHERE key=?", (INGEST_ERROR_REDACT_KEY,)
            ).fetchone():
                return updated
            batch = connection.execute(
                "SELECT rowid, error FROM ingest_runs "
                "WHERE rowid > ? AND error IS NOT NULL AND error != '' "
                "ORDER BY rowid LIMIT ?",
                (last_rowid, step),
            ).fetchall()
            for row_id, error in batch:
                last_rowid = int(row_id)
                cleaned = redact(error, 1000)
                if cleaned != error:
                    connection.execute(
                        "UPDATE ingest_runs SET error=? WHERE rowid=?", (cleaned, row_id)
                    )
                    updated += 1
            if len(batch) < step:
                connection.execute(
                    "INSERT INTO app_meta(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (
                        INGEST_ERROR_REDACT_KEY,
                        json.dumps({"updatedRows": updated, "at": utc_now()}),
                    ),
                )
                return updated


def migrate_setup_hub_url(path: Path) -> bool:
    """Update the configured origin without transferring credentials to it."""
    from spend_app.config import resolve_hub_url
    from spend_app.connection_secrets import (
        MACHINE_TOKEN_VAULT_REF, OWNER_SESSION_VAULT_REF, db_secret_lock, get_vault,
    )
    from spend_app.hub_origin import hub_origin

    try:
        resolved = resolve_hub_url()
    except ValueError:
        resolved = ""

    def _needs_update(state: dict) -> bool:
        account = state.get("account")
        if isinstance(account, dict) and "serverUrl" in account:
            return True
        spoke = state.get("spokeConfig")
        if resolved and isinstance(spoke, dict) and (spoke.get("hubUrl") or spoke.get("enabled")):
            if str(spoke.get("hubUrl") or "").strip().rstrip("/") != resolved:
                return True
        return False

    with db_secret_lock(path), connect(path) as connection:
        row = connection.execute(
            "SELECT value FROM app_meta WHERE key=?", (SETUP_META_KEY,)
        ).fetchone()
        if not row or not row[0]:
            return False
        try:
            parsed = json.loads(row[0])
        except ValueError:
            return False
        if not isinstance(parsed, dict) or not _needs_update(parsed):
            return False
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT value FROM app_meta WHERE key=?", (SETUP_META_KEY,)
        ).fetchone()
        if not row or not row[0]:
            return False
        try:
            parsed = json.loads(row[0])
        except ValueError:
            return False
        if not isinstance(parsed, dict) or not _needs_update(parsed):
            return False
        account = parsed.get("account")
        if isinstance(account, dict):
            account.pop("serverUrl", None)
        spoke = parsed.get("spokeConfig")
        if resolved and isinstance(spoke, dict) and (spoke.get("hubUrl") or spoke.get("enabled")):
            old_url = spoke.get("credentialOrigin") or spoke.get("hubUrl")
            try:
                same_origin = bool(old_url and hub_origin(old_url) == resolved)
            except ValueError:
                same_origin = False
            if not same_origin:
                connection.execute("PRAGMA secure_delete = ON")
                spoke.pop("token", None)
                spoke.pop("ownerSession", None)
                spoke.pop("ownerSessionExpiresAt", None)
                spoke.pop("tokenExpiresAt", None)
                spoke["credentialOrigin"] = old_url or None
                spoke["credentialGeneration"] = int(spoke.get("credentialGeneration") or 0) + 1
                spoke["enabled"] = False
                spoke["signedOut"] = True
                spoke["requiresHubSignIn"] = True
                try:
                    from spend_app.connection_secrets import credential_origin_ref

                    vault = get_vault(path)
                    for reference in (MACHINE_TOKEN_VAULT_REF, OWNER_SESSION_VAULT_REF):
                        try:
                            prior = vault.get(reference)
                        except Exception:
                            prior = None
                        vault.delete(reference)
                        if isinstance(prior, str) and prior.strip():
                            try:
                                vault.delete(credential_origin_ref(prior.strip()))
                            except Exception:
                                pass
                except Exception:
                    # The persisted scope still prevents a failed vault
                    # deletion from authorizing a credential at the new hub.
                    pass
            spoke["hubUrl"] = resolved
        connection.execute(
            "INSERT INTO app_meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (SETUP_META_KEY, json.dumps(parsed, separators=(",", ":"), sort_keys=True)),
        )
        return True


def _apply_sync_storage(connection: sqlite3.Connection) -> None:
    from spend_app.organization import PROVIDER_COST_ID_SQL

    marker = "sync.safe_storage.v1"
    for table in ("sync_usage_receipts", "sync_usage_conflicts"):
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        if "received_at" not in columns:
            connection.execute(
                f"ALTER TABLE {table} ADD COLUMN received_at INTEGER NOT NULL DEFAULT 0"
            )
        connection.execute(f"UPDATE {table} SET received_at=unixepoch() WHERE received_at=0")
        connection.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{table}_received ON {table}(machine_id, received_at, mark)"
        )
    connection.execute(
        f"CREATE INDEX IF NOT EXISTS idx_provider_cost_buckets_identity "
        f"ON provider_cost_buckets(({PROVIDER_COST_ID_SQL})) WHERE organization_scope IS NOT NULL"
    )
    invalid_price = (
        "(typeof(computed_cost_usd) NOT IN ('integer','real') "
        "OR abs(computed_cost_usd) > 1.7976931348623157e308)"
    )
    event_fields = (
        "source,tool_key,model_key,occurred_at,session_id,project,input_tokens,cached_input_tokens,"
        "cache_write_tokens,cache_write_1h_tokens,output_tokens,reasoning_tokens,raw_id,ingested_at,"
        "admin_request_count,admin_context_window,organization_scope,occurred_epoch_us,grok_turn_elapsed_ms,credit_usage"
    )
    connection.execute(
        f"INSERT OR IGNORE INTO unpriced_usage_events({event_fields},telemetry_complete,unclassified_tokens,cost_usd) "
        f"SELECT {event_fields},1,0,cost_usd FROM usage_events WHERE {invalid_price}"
    )
    connection.execute(f"DELETE FROM usage_events WHERE {invalid_price}")
    for table in ("usage_events", "unpriced_usage_events"):
        connection.execute(
            f"UPDATE {table} SET cost_usd=NULL WHERE cost_usd IS NOT NULL AND "
            "(typeof(cost_usd) NOT IN ('integer','real') OR abs(cost_usd) > 1.7976931348623157e308)"
        )
    connection.execute("INSERT INTO app_meta(key,value) VALUES(?, '1')", (marker,))


def ensure_sync_storage(path: Path) -> None:
    """Age sync receipts and keep corrupt stored amounts eligible for repricing."""
    marker = "sync.safe_storage.v1"
    with _once_meta_migration(path, marker) as connection:
        if connection is None:
            return
        _apply_sync_storage(connection)


def ensure_quota_origin_uniqueness(path: Path) -> None:
    """Preserve quota observations from distinct sources at the same instant."""
    marker = "quotas.origin_uniqueness.v1"
    with _once_meta_migration(path, marker) as connection:
        if connection is None:
            return
        schema = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='quotas'"
        ).fetchone()[0]
        if "UNIQUE(provider_key, limit_key, polled_at, source)" not in schema:
            columns = "id, provider_key, limit_key, label, used, allowance, unit, pct, resets_at, source, is_payg, polled_at"
            connection.execute(QUOTAS_TABLE_SQL.replace("IF NOT EXISTS quotas", "quotas_with_origin"))
            connection.execute(f"INSERT INTO quotas_with_origin({columns}) SELECT {columns} FROM quotas")
            connection.execute("DROP TABLE quotas")
            connection.execute("ALTER TABLE quotas_with_origin RENAME TO quotas")
            connection.execute("CREATE INDEX idx_quotas_provider ON quotas(provider_key, polled_at)")
            connection.execute("CREATE INDEX idx_quotas_lane_id ON quotas(provider_key, limit_key, id)")
        connection.execute("INSERT INTO app_meta(key,value) VALUES(?, '1')", (marker,))


def ensure_quota_observed_at(path: Path) -> None:
    """Give quota rows room for the time their reading was really taken.

    ``polled_at`` is the last poll that confirmed a value. ``observed_at`` is
    when the source says it took the reading, which for a cached reading can
    be days earlier. Rows stored before the column existed keep NULL: their
    age is unknown and is never assumed.

    The column and the marker are written in one transaction, so an upgrade
    stopped part-way leaves the table as it was and the next start runs this
    again. A table that already has the column only gets the marker.
    """
    marker = "quotas.observed_at.v1"
    with _once_meta_migration(path, marker) as connection:
        if connection is None:
            return
        columns = {row[1] for row in connection.execute("PRAGMA table_info(quotas)")}
        if "observed_at" not in columns:
            connection.execute("ALTER TABLE quotas ADD COLUMN observed_at TEXT")
        connection.execute("INSERT INTO app_meta(key,value) VALUES(?, '1')", (marker,))


def ensure_usage_change_journal(path: Path) -> None:
    """Capture every local usage mutation, including SQL-based parser repairs.

    Trigger writes commit or roll back with their event mutation. The journal
    stores identities, not another copy of usage payloads; exporters resolve
    the latest state in one read transaction. Imported machine rows never echo.
    Existing rows seed the first sequence so legacy ID cursors can be upgraded.
    """
    v1 = "usage_changes.initialized.v1"
    marker = "usage_changes.checkpoints.v2"
    with connect(path) as connection:
        def migrated() -> bool:
            return connection.execute(
                "SELECT COUNT(*) FROM app_meta WHERE key IN (?,?)", (v1, marker)
            ).fetchone()[0] == 2

        if migrated():
            return
        connection.execute("BEGIN IMMEDIATE")
        if migrated():
            return
        seed = not connection.execute("SELECT 1 FROM app_meta WHERE key=?", (v1,)).fetchone()
        _apply_usage_change_journal(connection, seed=seed)


def _apply_usage_change_journal(connection: sqlite3.Connection, *, seed: bool) -> None:
    v1 = "usage_changes.initialized.v1"
    marker = "usage_changes.checkpoints.v2"
    connection.execute(
        "CREATE TABLE IF NOT EXISTS usage_changes ("
        "seq INTEGER PRIMARY KEY AUTOINCREMENT, raw_id TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS usage_change_marks ("
        "seq INTEGER PRIMARY KEY, raw_id TEXT NOT NULL, mark TEXT NOT NULL, "
        "legacy INTEGER NOT NULL DEFAULT 0)"
    )
    columns = {row[1] for row in connection.execute("PRAGMA table_info(usage_change_marks)")}
    if "legacy" not in columns:
        connection.execute("ALTER TABLE usage_change_marks ADD COLUMN legacy INTEGER NOT NULL DEFAULT 0")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_usage_change_marks_raw ON usage_change_marks(raw_id, seq)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS sync_usage_receipts ("
        "machine_id TEXT NOT NULL, mark BLOB NOT NULL, PRIMARY KEY(machine_id, mark)) WITHOUT ROWID"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS sync_usage_conflicts ("
        "machine_id TEXT NOT NULL, mark BLOB NOT NULL, raw_id TEXT NOT NULL, change TEXT NOT NULL, "
        "PRIMARY KEY(machine_id,mark)) WITHOUT ROWID"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_sync_usage_conflicts_raw ON sync_usage_conflicts(machine_id,raw_id)"
    )
    if seed:
        connection.execute("DELETE FROM usage_change_marks")
    connection.execute(
        "INSERT OR IGNORE INTO usage_change_marks(seq,raw_id,mark,legacy) "
        "SELECT seq,raw_id,lower(hex(randomblob(16))),1 FROM usage_changes"
    )
    connection.execute(
        "CREATE TRIGGER IF NOT EXISTS journal_usage_changes_checkpoint AFTER INSERT ON usage_changes "
        "BEGIN INSERT INTO usage_change_marks(seq,raw_id,mark) "
        "VALUES(NEW.seq,NEW.raw_id,lower(hex(randomblob(16)))); END"
    )
    for table in ("usage_events", "unpriced_usage_events"):
        for action, reference in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
            connection.execute(
                f"CREATE TRIGGER IF NOT EXISTS journal_{table}_{action.lower()} "
                f"AFTER {action} ON {table} WHEN {reference}.raw_id NOT LIKE 'm:%' "
                f"BEGIN INSERT INTO usage_changes(raw_id) VALUES({reference}.raw_id); END"
            )
        connection.execute(
            f"CREATE TRIGGER IF NOT EXISTS journal_{table}_rename AFTER UPDATE OF raw_id ON {table} "
            "WHEN OLD.raw_id != NEW.raw_id AND OLD.raw_id NOT LIKE 'm:%' "
            "BEGIN INSERT INTO usage_changes(raw_id) VALUES(OLD.raw_id); END"
        )
        if seed:
            connection.execute(
                f"INSERT INTO usage_changes(raw_id) SELECT raw_id FROM {table} "
                "WHERE raw_id NOT LIKE 'm:%' ORDER BY id"
            )
    if seed:
        connection.execute("UPDATE usage_change_marks SET legacy=1")
    connection.executemany(
        "INSERT OR IGNORE INTO app_meta(key,value) VALUES(?, '1')", ((v1,), (marker,))
    )


# Event identity and alias records (one or more per usage event) live in their
# own compact table: a 32-byte digest instead of a 90-character text key that
# app_meta stored twice (row and index), and large values compressed. Keys keep
# their app_meta spelling at the call sites; usage_repair.read_meta/write_meta
# route them here. Records still in app_meta move over in small background
# steps (migrate_usage_keys_step), and reads fall back to app_meta until then.
USAGE_KEYS_SQL = """
CREATE TABLE IF NOT EXISTS usage_keys (
    kind INTEGER NOT NULL,
    source TEXT NOT NULL,
    digest BLOB NOT NULL,
    value NOT NULL,
    PRIMARY KEY (kind, source, digest)
) WITHOUT ROWID;
"""
USAGE_KEY_PREFIXES = {"usage.alias.v1:": 0, "usage.identity.v1:": 1}
USAGE_KEYS_MARKER = "usage_keys.migrated.v1"
USAGE_KEYS_STEP_ROWS = 10000
# Legacy threshold (pre-schema-14 JSON text at least this long was stored
# zlib-compressed). Kept for callers/tests that reference it; the v2 codec in
# spend_app.usage_codec chooses per value instead.
USAGE_VALUE_COMPRESS_AT = 160
_USAGE_KEYS_READY: set[str] = set()
_USAGE_KEYS_DONE: set[str] = set()
_USAGE_KEYS_LOCK = threading.Lock()
_LOG = logging.getLogger(__name__)

# Schema 14 re-encodes every usage_keys value into the compact v2 codec
# (spend_app.usage_codec) in short background steps, like the app_meta move
# above. The cursor and done markers live in app_meta; the cursor advances
# in the same transaction as the batch it records, so a crash rolls both
# back together and the next step simply redoes or skips the batch.
# Schema 16 folds the source names into stable one-byte identifiers. A
# completed v2 value pass must not suppress this new key pass.
USAGE_KEYS_COMPACT_MARKER = "usage_keys.compact.v3"
USAGE_KEYS_COMPACT_CURSOR_KEY = "usage_keys.compact.v3.cursor"
USAGE_KEYS_COMPACT_RECLAIMED_KEY = "usage_keys.compact.v3.reclaimed"
USAGE_KEYS_COMPACT_ATTEMPT_KEY = "usage_keys.compact.v3.reclaim_attempt"
USAGE_KEYS_COMPACT_STEP_ROWS = 2000
USAGE_KEYS_COMPACT_STEP_SECONDS = 0.12
USAGE_KEYS_COMPACT_PASS_BUDGET_SECONDS = 1.5
_USAGE_KEYS_COMPACT_DONE: set[str] = set()


def split_usage_key(key: str) -> tuple[int, str, bytes] | None:
    """``usage.alias.v1:<source>:<sha256 hex>`` -> (kind, source, digest), else None."""
    for prefix, kind in USAGE_KEY_PREFIXES.items():
        if key.startswith(prefix):
            source, _, digest = key[len(prefix):].partition(":")
            if len(digest) == 64:
                try:
                    return kind, source, bytes.fromhex(digest)
                except ValueError:
                    pass
            return kind, source, digest.encode("utf-8")
    return None


def encode_usage_value(value) -> bytes:
    return usage_codec.encode(value)


def decode_usage_value(stored):
    return usage_codec.decode(stored)


# An existing text key stays in place until the background pass reaches
# it. New keys use the compact code only after the schema handoff. Both
# decisions happen inside the INSERT's snapshot, including legacy imports.
_SOURCE_CODE_SCHEMA = 16
USAGE_KEY_VALUES = f"""VALUES(
    ?1, CASE WHEN (SELECT CAST(value AS INTEGER) FROM app_meta WHERE key='schema_version') >= {_SOURCE_CODE_SCHEMA}
              AND NOT EXISTS (SELECT 1 FROM usage_keys WHERE kind=?1 AND source=?2 AND digest=?3)
             THEN ?5 ELSE ?2 END, ?3, ?4
)"""


def migrate_usage_keys(path: Path) -> None:
    """Create the identity table once per database and process (cheap)."""
    marker = str(Path(path).resolve())
    if marker in _USAGE_KEYS_READY:
        return
    with _USAGE_KEYS_LOCK:
        if marker in _USAGE_KEYS_READY:
            return
        with connect(Path(path)) as connection:
            connection.executescript(USAGE_KEYS_SQL)
        _USAGE_KEYS_READY.add(marker)


def migrate_usage_keys_step(path: Path, limit: int = USAGE_KEYS_STEP_ROWS) -> int:
    """Move up to ``limit`` identity records out of app_meta in one short transaction.

    Returns how many moved; 0 once nothing is left (then the marker is written
    and later calls are free). A record already rewritten in usage_keys keeps
    its newer value.
    """
    path = Path(path)
    marker = str(path.resolve())
    if marker in _USAGE_KEYS_DONE or not path.exists():
        return 0
    moved = 0
    with connect(path) as connection:
        if not _table_exists(connection, "app_meta"):
            return 0  # not initialized yet; nothing to move
        connection.executescript(USAGE_KEYS_SQL)
        if connection.execute("SELECT 1 FROM app_meta WHERE key=?", (USAGE_KEYS_MARKER,)).fetchone():
            _USAGE_KEYS_DONE.add(marker)
            return 0
        connection.execute("BEGIN IMMEDIATE")
        for prefix in USAGE_KEY_PREFIXES:
            # A key range (not LIKE) so the primary-key index is used.
            low, high = prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)
            batch = connection.execute(
                "SELECT key, value FROM app_meta WHERE key >= ? AND key < ? ORDER BY key LIMIT ?",
                (low, high, limit - moved),
            ).fetchall()
            if not batch:
                continue
            rows = sorted((*split_usage_key(key), encode_usage_value(json.loads(value))) for key, value in batch)
            coded = [(*row, usage_codec.SOURCE_CODES[row[1]]) for row in rows if row[1] in usage_codec.SOURCE_CODES]
            if coded:
                connection.executemany(
                    "INSERT OR IGNORE INTO usage_keys(kind, source, digest, value) " + USAGE_KEY_VALUES, coded)
            connection.executemany(
                "INSERT OR IGNORE INTO usage_keys(kind, source, digest, value) VALUES(?,?,?,?)",
                (row for row in rows if row[1] not in usage_codec.SOURCE_CODES))
            connection.execute("DELETE FROM app_meta WHERE key >= ? AND key <= ?", (low, batch[-1][0]))
            moved += len(batch)
            if moved >= limit:
                break
        if moved == 0:
            connection.execute(
                "INSERT INTO app_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO NOTHING",
                (USAGE_KEYS_MARKER, json.dumps({"at": utc_now()})),
            )
            _USAGE_KEYS_DONE.add(marker)
    return moved


def _is_compact_usage_value(stored) -> bool:
    return isinstance(stored, (bytes, bytearray)) and stored[:1] == b"\x00"


def compact_usage_keys_step(
    path: Path,
    limit: int = USAGE_KEYS_COMPACT_STEP_ROWS,
    deadline_s: float = USAGE_KEYS_COMPACT_STEP_SECONDS,
) -> int:
    """Compact up to ``limit`` legacy usage_keys rows in one short transaction.

    Returns how many rows the cursor advanced over (rewritten or already
    v2); 0 once nothing is left (then the done marker is written and later
    calls are free). Rows are visited in primary-key order after the cursor
    persisted in app_meta, updated in the same transaction, so the step is
    resumable and idempotent after a crash at any point. The UPDATE is
    guarded by the exact old stored value, so a concurrent write_meta of a
    newer value is never overwritten with the older decoded one. Processing
    stops at ``deadline_s`` (checked every 128 rows) so one step holds the
    write lock only briefly; the write lock is released between steps.
    """
    path = Path(path)
    marker = str(path.resolve())
    if marker in _USAGE_KEYS_COMPACT_DONE or not path.exists():
        return 0
    processed = 0
    with connect(path) as connection:
        if not _table_exists(connection, "usage_keys"):
            return 0  # not initialized yet; nothing to compact
        if not connection.execute(
            "SELECT 1 FROM app_meta WHERE key='schema_version' AND CAST(value AS INTEGER) BETWEEN ? AND ?",
            (_SOURCE_CODE_SCHEMA, SCHEMA_VERSION),
        ).fetchone():
            return 0
        if connection.execute(
            "SELECT 1 FROM app_meta WHERE key=?", (USAGE_KEYS_COMPACT_MARKER,)
        ).fetchone():
            _USAGE_KEYS_COMPACT_DONE.add(marker)
            return 0
        connection.execute("BEGIN IMMEDIATE")
        cursor = None
        cursor_row = connection.execute(
            "SELECT value FROM app_meta WHERE key=?", (USAGE_KEYS_COMPACT_CURSOR_KEY,)
        ).fetchone()
        if cursor_row is not None:
            try:
                kind, source, digest_hex = json.loads(cursor_row[0])
                cursor = (int(kind), str(source), bytes.fromhex(str(digest_hex)))
            except (TypeError, ValueError):
                cursor = None  # unreadable cursor: rescan (v2 rows are skipped)
        if cursor is None:
            rows = connection.execute(
                "SELECT kind, source, digest, value FROM usage_keys WHERE typeof(source)='text' "
                "ORDER BY kind, source, digest LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT kind, source, digest, value FROM usage_keys "
                "WHERE (kind, source, digest) > (?, ?, ?) AND typeof(source)='text' "
                "ORDER BY kind, source, digest LIMIT ?",
                (*cursor, limit),
            ).fetchall()
        if not rows:
            connection.execute(
                "INSERT INTO app_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO NOTHING",
                (USAGE_KEYS_COMPACT_MARKER, json.dumps({"at": utc_now()})),
            )
            _USAGE_KEYS_COMPACT_DONE.add(marker)
            return 0
        began = time.perf_counter()
        updates = []
        last = None
        for index, (kind, source, digest, value) in enumerate(rows):
            if index and index % 128 == 0 and time.perf_counter() - began > deadline_s:
                break
            processed += 1
            last = (kind, source, digest)
            code = usage_codec.SOURCE_CODES.get(source, source)
            compact = _is_compact_usage_value(value)
            if compact and code == source:
                continue
            encoded = value if compact else encode_usage_value(decode_usage_value(value))
            updates.append((code, encoded, kind, source, digest, value))
        if updates:
            connection.executemany(
                "UPDATE usage_keys SET source=?, value=? WHERE kind=? AND source=? AND digest=? AND value=?",
                updates,
            )
        connection.execute(
            "INSERT INTO app_meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (
                USAGE_KEYS_COMPACT_CURSOR_KEY,
                json.dumps([last[0], last[1], last[2].hex()]),
            ),
        )
    return processed


def compact_usage_keys_steps(
    path: Path, *, budget_s: float = USAGE_KEYS_COMPACT_PASS_BUDGET_SECONDS
) -> int:
    """Run compaction steps back to back within a per-pass time budget.

    Each step is its own short transaction releasing the write lock between
    steps; the loop stops at ``budget_s`` so a collection pass gains at most
    roughly the budget (plus one step's check granularity). Returns the
    number of rows compacted during this call.
    """
    deadline = time.monotonic() + max(0.0, float(budget_s))
    total = 0
    while True:
        moved = compact_usage_keys_step(path)
        total += moved
        if moved == 0 or time.monotonic() >= deadline:
            return total


# Cursor usage duplicates SuperGrok usage, so BURNRATE neither collects nor
# counts it. Sources whose old collection runs and rows are retired:
RETIRED_SOURCES = frozenset({"cursor_local", "cursor_usage_service", "cursor_admin", "cursor_csv"})
RETIRED_USAGE_KEY = "retired_usage.cursor.v1"
_RETIRED_USAGE_CHECKED: set[str] = set()
_RETIRED_USAGE_LOCK = threading.Lock()


def _run_one_time_repair(
    path: Path,
    *,
    lock: threading.Lock,
    checked: set[str],
    meta_key: str,
    probe_sql: str,
    backup_prefix: str,
    backup_error: str,
    apply_repair,
) -> int:
    path = Path(path)
    marker = str(path.resolve())
    if marker in checked:
        return 0
    with lock:
        if marker in checked:
            return 0
        with connect(path) as connection:
            if connection.execute("SELECT 1 FROM app_meta WHERE key=?", (meta_key,)).fetchone():
                checked.add(marker)
                return 0
            recorded = bool(connection.execute(probe_sql).fetchone()[0])
        if recorded:
            target = path.parent / "backups" / (
                f"{backup_prefix}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}.db"
            )
            backup_database(path, target)
            with closing(sqlite3.connect(target)) as backup:
                if not full_integrity_ok(backup):
                    raise RuntimeError(backup_error)
        with connect(path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            removed = apply_repair(connection, recorded)
            connection.execute(
                "INSERT INTO app_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (meta_key, json.dumps({"removedEvents": removed, "at": utc_now()})),
            )
        checked.add(marker)
        return removed


def retire_cursor_usage(path: Path) -> int:
    """Remove recorded Cursor usage once per database, after a verified backup.

    Runs on every database (local or Hub, including rows synced from other
    computers) and records a marker so later calls are a single lookup. The
    schema version is unchanged, so an older BURNRATE can still open the file.
    """
    def _apply(connection: sqlite3.Connection, _recorded: bool) -> int:
        sources = sorted(RETIRED_SOURCES)
        marks = ",".join("?" for _ in sources)
        removed = 0
        for table in ("usage_events", "unpriced_usage_events"):
            removed += connection.execute(f"DELETE FROM {table} WHERE tool_key='cursor'").rowcount
        connection.execute("DELETE FROM sessions WHERE tool_key='cursor'")
        connection.execute("DELETE FROM coverage_gap_events WHERE tool_key='cursor'")
        connection.execute("DELETE FROM pricing_gaps WHERE model_key LIKE 'cursor:%'")
        connection.execute("DELETE FROM pricing_gap_events WHERE model_key LIKE 'cursor:%'")
        connection.execute(f"DELETE FROM provider_cost_buckets WHERE source IN ({marks})", sources)
        connection.execute(f"DELETE FROM ingest_runs WHERE source IN ({marks})", sources)
        connection.execute("DELETE FROM quotas WHERE provider_key='cursor'")
        connection.execute("DELETE FROM quota_pace_samples WHERE provider_key='cursor'")
        connection.execute("DELETE FROM agent_runs WHERE model_key LIKE 'cursor:%'")
        # Ingest identity bookkeeping for the retired sources.
        connection.execute(
            "DELETE FROM app_meta WHERE key LIKE 'usage.alias.v1:cursor%' OR key LIKE 'usage.identity.v1:cursor%'"
        )
        connection.execute("DELETE FROM usage_keys WHERE source LIKE 'cursor%'")
        return removed

    return _run_one_time_repair(
        path,
        lock=_RETIRED_USAGE_LOCK,
        checked=_RETIRED_USAGE_CHECKED,
        meta_key=RETIRED_USAGE_KEY,
        probe_sql=(
            "SELECT EXISTS(SELECT 1 FROM usage_events WHERE tool_key='cursor') "
            "OR EXISTS(SELECT 1 FROM unpriced_usage_events WHERE tool_key='cursor')"
        ),
        backup_prefix="pre-cursor-removal",
        backup_error="Backup before removing Cursor usage failed; nothing was removed",
        apply_repair=_apply,
    )


# Grok Build usage used to be stored twice: once per model call (unified.jsonl)
# and once per completed turn (updates.jsonl). The repair keeps the turn and
# drops the calls it covers, on every database including a hub.
GROK_DEDUPE_KEY = "repair.grok_call_dedupe.v1"
_GROK_DEDUPE_CHECKED: set[str] = set()
_GROK_DEDUPE_LOCK = threading.Lock()


def dedupe_grok_calls(path: Path) -> int:
    """Remove per-call Grok rows a stored turn already counts, once per database.

    Takes a verified backup first when there is anything to remove, and
    records a marker so later calls are a single lookup.
    """
    def _apply(connection: sqlite3.Connection, recorded: bool) -> int:
        if not recorded:
            return 0
        from spend_app.adapters.grok_native import drop_covered_calls

        return drop_covered_calls(connection)

    return _run_one_time_repair(
        path,
        lock=_GROK_DEDUPE_LOCK,
        checked=_GROK_DEDUPE_CHECKED,
        meta_key=GROK_DEDUPE_KEY,
        probe_sql=(
            "SELECT EXISTS(SELECT 1 FROM unpriced_usage_events WHERE grok_turn_elapsed_ms IS NOT NULL) "
            "OR EXISTS(SELECT 1 FROM usage_events WHERE grok_turn_elapsed_ms IS NOT NULL)"
        ),
        backup_prefix="pre-grok-dedupe",
        backup_error="Backup before removing duplicate Grok usage failed; nothing was removed",
        apply_repair=_apply,
    )


MUSE_ROLLUP_CLEANUP_KEY = "repair.muse_rollup_cleanup.v1"
_MUSE_ROLLUP_CHECKED: set[str] = set()
_MUSE_ROLLUP_LOCK = threading.Lock()


def retire_muse_rollup_events(path: Path) -> int:
    """Remove non-turn ``muse:unknown`` rollup rows ingested by older Muse parsers.

    Muse Code ``runtime.session`` checkpoints and child-lifecycle summaries
    carried cumulative usage without a model identifier. Removing those stale
    ``muse:unknown`` rows once per database (local and Hub) clears false
    ``Partial`` badges while ``muse-session-4`` re-parses real turns in place.
    """
    def _apply(connection: sqlite3.Connection, recorded: bool) -> int:
        if not recorded:
            return 0
        removed = connection.execute(
            "DELETE FROM unpriced_usage_events "
            "WHERE tool_key='muse' AND model_key='muse:unknown' AND (source='muse_local' OR source LIKE 'sync:%')"
        ).rowcount
        connection.execute(
            "DELETE FROM coverage_gap_events "
            "WHERE tool_key='muse' AND model_key='muse:unknown' AND (source='muse_local' OR source LIKE 'sync:%')"
        )
        connection.execute(
            "DELETE FROM pricing_gap_events "
            "WHERE model_key='muse:unknown' AND (source='muse_local' OR source LIKE 'sync:%')"
        )
        connection.execute(
            "DELETE FROM pricing_gaps "
            "WHERE model_key='muse:unknown' "
            "AND NOT EXISTS (SELECT 1 FROM unpriced_usage_events WHERE model_key='muse:unknown')"
        )
        return removed

    return _run_one_time_repair(
        path,
        lock=_MUSE_ROLLUP_LOCK,
        checked=_MUSE_ROLLUP_CHECKED,
        meta_key=MUSE_ROLLUP_CLEANUP_KEY,
        probe_sql=(
            "SELECT EXISTS(SELECT 1 FROM unpriced_usage_events "
            "WHERE tool_key='muse' AND model_key='muse:unknown' AND (source='muse_local' OR source LIKE 'sync:%'))"
        ),
        backup_prefix="pre-muse-rollup-cleanup",
        backup_error="Backup before removing Muse rollup events failed; nothing was removed",
        apply_repair=_apply,
    )


# An organization bucket used to be stored twice when the provider confirmed
# the organization on one pass and not on another: once as ``<raw_id>`` and
# once as ``<raw_id>:org:<scope>``. The repair keeps the scoped row, on every
# database including a hub.
ORGANIZATION_TWIN_REPAIR_KEY = "repair.organization_unscoped_twins.v1"
_ORGANIZATION_TWIN_CHECKED: set[str] = set()
_ORGANIZATION_TWIN_LOCK = threading.Lock()


def remove_unscoped_organization_twins(path: Path) -> int:
    """Remove unscoped organization rows whose scoped twin is stored, once per database.

    Takes a verified backup first when there is anything to remove, and
    records a marker so later calls are a single lookup. Local removals are
    journaled like any other usage correction, so a hub receives them.
    """
    from spend_app.organization_store import (
        UNSCOPED_TWIN_PROBE_SQL,
        note_stored_scopes,
        remove_unscoped_twins,
    )

    def _apply(connection: sqlite3.Connection, recorded: bool) -> int:
        removed = remove_unscoped_twins(connection) if recorded else 0
        note_stored_scopes(connection)
        return removed

    return _run_one_time_repair(
        path,
        lock=_ORGANIZATION_TWIN_LOCK,
        checked=_ORGANIZATION_TWIN_CHECKED,
        meta_key=ORGANIZATION_TWIN_REPAIR_KEY,
        probe_sql=UNSCOPED_TWIN_PROBE_SQL,
        backup_prefix="pre-organization-twin-repair",
        backup_error="Backup before removing duplicate organization usage failed; nothing was removed",
        apply_repair=_apply,
    )


def _ensure_provider_cost_journal(path: Path) -> None:
    # Imported here: provider_cost_sync imports ``connect`` from this module.
    from spend_app.provider_cost_sync import ensure_provider_cost_journal

    ensure_provider_cost_journal(path)


def _scrub_synced_activity_titles(path: Path) -> None:
    # Imported here: sync_privacy imports ``connect`` from this module.
    from spend_app.sync_privacy import scrub_synced_activity_titles

    scrub_synced_activity_titles(path)


# The one-time steps ``_initialize_steps`` runs after the schema upgrade, in
# this order, each with the ``app_meta`` markers that record it. A step runs
# again while any of its markers is missing. Steps are named, not referenced:
# ``_initialize_steps`` looks each one up in this module when it runs, so a
# patched ``db.<step>`` is used, as it was when the steps were listed inline.
_INITIALIZE_ONCE_STEPS = (
    (("quotas.origin_uniqueness.v1",), "ensure_quota_origin_uniqueness"),
    (("quotas.observed_at.v1",), "ensure_quota_observed_at"),
    (("usage_changes.initialized.v1", "usage_changes.checkpoints.v2"), "ensure_usage_change_journal"),
    (("provider_cost_changes.initialized.v1",), "_ensure_provider_cost_journal"),
    (("cache.usage-revisions.v1",), "ensure_usage_cache_revisions"),
    (("sync.safe_storage.v1",), "ensure_sync_storage"),
    (("usage_keys.migrated.v1",), "migrate_usage_keys"),
    (("retired_usage.cursor.v1",), "retire_cursor_usage"),
    (("repair.grok_call_dedupe.v1",), "dedupe_grok_calls"),
    (("repair.muse_rollup_cleanup.v1",), "retire_muse_rollup_events"),
    (("repair.organization_unscoped_twins.v1",), "remove_unscoped_organization_twins"),
    (
        ("repair.ingest_error_redaction.v1", "repair.spoke_sync_error_redaction.v1"),
        "redact_legacy_ingest_errors",
    ),
    (("sync.activity_tool_labels.v1",), "_scrub_synced_activity_titles"),
)
_INITIALIZE_ONCE_MARKERS = tuple(
    marker for markers, _step in _INITIALIZE_ONCE_STEPS for marker in markers
)


def _present_init_markers(path: Path) -> set[str]:
    if str(path) == ":memory:" or not Path(path).is_file():
        return set()
    placeholders = ",".join("?" for _ in _INITIALIZE_ONCE_MARKERS)
    try:
        with connect_readonly(Path(path)) as connection:
            return {
                row[0]
                for row in connection.execute(
                    f"SELECT key FROM app_meta WHERE key IN ({placeholders})",
                    _INITIALIZE_ONCE_MARKERS,
                )
            }
    except sqlite3.Error:
        return set()


# Keep in lockstep with _INITIALIZE_ONCE_STEPS and _initialize_steps(): every
# schema object, trigger, index, and app_meta marker added to the full
# initialization path must be mirrored here (enforced by
# tests_spend/test_fresh_init_equivalence.py).
def _initialize_fresh_steps_in_one_tx(path: Path) -> bool:
    from spend_app import auth_model, profile_store
    from spend_app.provider_cost_sync import apply_provider_cost_journal_on_connection

    db_path = Path(path)
    markers = ",".join("?" for _ in _INITIALIZE_ONCE_MARKERS)
    with connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        # Another process may have opened the same new file and started the ordinary steps,
        # each of which commits its own marker. If any has, finish the ordinary way: the steps
        # below insert those markers and would collide.
        busy = connection.execute(
            "SELECT EXISTS(SELECT 1 FROM usage_events) "
            "OR EXISTS(SELECT 1 FROM unpriced_usage_events) "
            "OR EXISTS(SELECT 1 FROM ingest_runs) "
            "OR EXISTS(SELECT 1 FROM provider_cost_buckets) "
            "OR EXISTS(SELECT 1 FROM quotas) "
            "OR EXISTS(SELECT 1 FROM app_meta WHERE key IN ("
            "'connections.v1','connections.v2','machines.v1','accounts.v1','app_setup.v1','burnrate.connections.v1'"
            f")) OR EXISTS(SELECT 1 FROM app_meta WHERE key IN ({markers}))",
            _INITIALIZE_ONCE_MARKERS,
        ).fetchone()[0]
        if busy:
            return False
        schema = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='quotas'"
        ).fetchone()
        if schema is None or "UNIQUE(provider_key, limit_key, polled_at, source)" not in schema[0]:
            return False
        _apply_usage_change_journal(connection, seed=False)
        apply_provider_cost_journal_on_connection(connection)
        _apply_usage_cache_revisions(connection)
        _apply_sync_storage(connection)
        connection.execute(USAGE_KEYS_SQL.strip().rstrip(";"))
        auth_model.apply_fresh_schema_on_connection(connection)
        profile_store.ensure_migrated(connection)
        now_stamp = utc_now()
        zero_repair = json.dumps({"removedEvents": 0, "at": now_stamp})
        ingest_ok = json.dumps({"updatedRows": 0, "at": now_stamp})
        connection.executemany(
            "INSERT OR IGNORE INTO app_meta(key, value) VALUES(?, ?)",
            (
                ("quotas.origin_uniqueness.v1", "1"),
                ("quotas.observed_at.v1", "1"),
                (RETIRED_USAGE_KEY, zero_repair),
                (GROK_DEDUPE_KEY, zero_repair),
                (MUSE_ROLLUP_CLEANUP_KEY, zero_repair),
                (ORGANIZATION_TWIN_REPAIR_KEY, zero_repair),
                (INGEST_ERROR_REDACT_KEY, ingest_ok),
                ("sync.activity_tool_labels.v1", "1"),
            ),
        )
    resolved = str(db_path.resolve())
    with _USAGE_KEYS_LOCK:
        _USAGE_KEYS_READY.add(resolved)
    with _RETIRED_USAGE_LOCK:
        _RETIRED_USAGE_CHECKED.add(resolved)
    with _GROK_DEDUPE_LOCK:
        _GROK_DEDUPE_CHECKED.add(resolved)
    with _MUSE_ROLLUP_LOCK:
        _MUSE_ROLLUP_CHECKED.add(resolved)
    with _ORGANIZATION_TWIN_LOCK:
        _ORGANIZATION_TWIN_CHECKED.add(resolved)
    return True


def _initialize_steps(path: Path) -> None:
    from spend_app.subscription_schema import upgrade_database
    is_memory = str(path) == ":memory:"
    db_path = Path(path)
    was_absent = not is_memory and (not db_path.exists() or db_path.stat().st_size == 0)
    upgrade_database(path, _initialize_base)
    if was_absent and _initialize_fresh_steps_in_one_tx(path):
        return
    done = _present_init_markers(path)
    for markers, step in _INITIALIZE_ONCE_STEPS:
        if not done.issuperset(markers):
            globals()[step](path)
    migrate_setup_hub_url(path)
    from spend_app.auth_model import ensure_schema
    ensure_schema(path)
    from spend_app.connections import Store
    Store(path).bootstrap()


def _initialize_base(path: Path) -> None:
    with connect(path) as connection:
        if schema_is_current(connection):
            # Cheap row-level migrations stay on every call: they only touch
            # the handful of subscription rows and write nothing when there
            # is nothing legacy to rename.
            migrate_legacy_zai_seed(connection)
            migrate_legacy_subscription_identities(connection)
            seed_subscriptions(connection)
            return
        try:
            previous_row = connection.execute(
                "SELECT value FROM app_meta WHERE key='schema_version'"
            ).fetchone()
            previous_version = int(previous_row[0]) if previous_row else 0
        except sqlite3.OperationalError:
            previous_version = 0
        connection.executescript(SCHEMA_SQL)
        ensure_activity_table_shapes(connection)
        ensure_quota_pace_table(connection)
        rebuild_subscriptions_for_quarterly(connection)
        rebuild_ingest_runs_for_partial(connection)
        # The rebuild above recreates ingest_runs without its indexes.
        connection.executescript(
            "CREATE INDEX IF NOT EXISTS idx_ingest_runs_source_id ON ingest_runs(source, id);"
            "CREATE INDEX IF NOT EXISTS idx_ingest_runs_status_finished ON ingest_runs(status, finished_at);"
            "CREATE INDEX IF NOT EXISTS idx_ingest_runs_started_at ON ingest_runs(started_at);"
        )
        usage_columns = {row[1] for row in connection.execute("PRAGMA table_info('usage_events')")}
        if "cache_write_1h_tokens" not in usage_columns:
            connection.execute(
                "ALTER TABLE usage_events ADD COLUMN cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0"
            )
        price_columns = {row[1] for row in connection.execute("PRAGMA table_info('model_prices')")}
        if "cache_write_1h_per_mtok" not in price_columns:
            connection.execute("ALTER TABLE model_prices ADD COLUMN cache_write_1h_per_mtok REAL")
        unpriced_columns = {
            row[1] for row in connection.execute("PRAGMA table_info('unpriced_usage_events')")
        }
        if "unclassified_tokens" not in unpriced_columns:
            connection.execute(
                "ALTER TABLE unpriced_usage_events ADD COLUMN unclassified_tokens INTEGER NOT NULL DEFAULT 0"
            )
        if "telemetry_complete" not in unpriced_columns:
            connection.execute(
                "ALTER TABLE unpriced_usage_events ADD COLUMN telemetry_complete INTEGER NOT NULL DEFAULT 1"
            )
        if "is_exact" not in usage_columns:
            connection.execute(
                "ALTER TABLE usage_events ADD COLUMN is_exact INTEGER NOT NULL DEFAULT 0"
            )
            placeholders = ",".join("?" for _ in EXACT_USAGE_SOURCES)
            connection.execute(
                f"UPDATE usage_events SET is_exact = CASE WHEN source IN ({placeholders}) "
                "THEN 1 ELSE 0 END",
                EXACT_USAGE_SOURCES,
            )
        if previous_version < 5:
            connection.execute("DELETE FROM pricing_gaps")
            connection.execute("DELETE FROM pricing_gap_events")
        migrate_release_a(connection)
        backfill_event_epochs(connection)
        migrate_legacy_zai_seed(connection)
        migrate_legacy_subscription_identities(connection)
        seed_subscriptions(connection)
        connection.execute(
            "INSERT INTO app_meta(key, value) VALUES('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(SCHEMA_VERSION),),
        )


def schema_is_behind(path: Path, *, require_stored: bool = False) -> bool:
    """True when this file's stored schema is older than this build's (an upgrade is pending).

    Read-only, like ``_present_init_markers``: used only to tell a caller whether a
    BURNRATE service that has bound its port but not answered yet really has schema work
    to do. A file from a newer build is not behind (that is the hand-off case), and an
    unreadable file says "unknown", which must not extend anybody's wait.

    When ``require_stored`` is False (default), a missing or uninitialized file counts as
    behind so start-up waiters protect a first install. When ``require_stored`` is True,
    returns True only when the file exists and its stored ``schema_version`` is lower
    than ``SCHEMA_VERSION`` (for user-facing "Updating your data" copy).
    """
    db_path = Path(path)
    if str(db_path) == ":memory:":
        return False
    if not db_path.is_file():
        return not require_stored
    try:
        with connect_readonly(db_path, busy_timeout_ms=2000) as connection:
            row = connection.execute(
                "SELECT value FROM app_meta WHERE key='schema_version'"
            ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return not require_stored
        return False
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return False
    if row is None:
        return not require_stored
    try:
        return int(row[0]) < SCHEMA_VERSION
    except (TypeError, ValueError):
        return False


_PASS_SCHEMAS: ContextVar[dict | None] = ContextVar("collection_pass_schemas", default=None)


@contextmanager
def collection_schemas():
    """Keep initialization receipts only for the duration of a single collector pass."""
    token = _PASS_SCHEMAS.set({})
    try:
        yield
    finally:
        _PASS_SCHEMAS.reset(token)


def _collection_schema_stamp(path: Path):
    """Cheap read-only confirmation before reusing that pass's first setup.

    The file identity detects replacement. SQLite's schema cookie changes on
    DDL (including changes to audit triggers). The application version and
    migration markers can also change without DDL. Missing state, errors or
    an in-progress upgrade must fall through to the normal initialization.
    """
    try:
        info = path.stat()
        if not info.st_ino:
            return None
        with connect_readonly(path) as connection:
            connection.execute("BEGIN")
            if not schema_is_current(connection):
                return None
            cookie = connection.execute("PRAGMA schema_version").fetchone()[0]
            keys = (*_INITIALIZE_ONCE_MARKERS, SETUP_META_KEY)
            markers = tuple(
                row[0] for row in connection.execute(
                    f"SELECT key FROM app_meta WHERE key IN ({','.join('?' for _ in keys)}) ORDER BY key", keys
                )
            )
            return info.st_dev, info.st_ino, cookie, markers
    except (OSError, sqlite3.Error):
        return None


def initialize(path: Path) -> None:
    is_memory = str(path) == ":memory:"
    db_path = Path(path)
    if not is_memory and _is_symlink_or_surrogate(db_path):
        raise RuntimeError(f"Refusing to access symlinked or reparse database: {db_path}")
    resolved = None if is_memory else str(db_path.resolve())
    already_checked = False
    replaced = False
    if resolved is not None:
        with _RECOVERY_CHECKED_LOCK:
            already_checked = resolved in _RECOVERY_CHECKED
            known = _OPEN_FILES.get(resolved)
        if already_checked:
            actual = _file_identity(db_path)
            replaced = actual is None or (known is not None and known != actual) or db_recovery.pending(db_path)
            if replaced:
                already_checked = False
    receipts = _PASS_SCHEMAS.get() if resolved is not None else None
    if already_checked and receipts is not None and resolved in receipts:
        schema_handoff.refuse_writes(db_path)
        if _collection_schema_stamp(db_path) == receipts[resolved]:
            return
        del receipts[resolved]

    # The first initialize of a process holds the file's start-up lock from the corruption probe to
    # the end of the schema work (see spend_app.db_lock): another process then sees the file only
    # once this one is done with it.
    began = time.perf_counter_ns()
    with nullcontext() if (is_memory or already_checked) else db_lock.exclusive(db_path):
        locked = time.perf_counter_ns()
        recovery: dict | None = None
        if replaced:
            _clear_database_caches(db_path)
        if not already_checked:
            # recover_corrupt_database() acquires leaf _recovery_lock(db_path) ONLY
            # around the corruption probe + filesystem swap/fresh-seed and releases
            # it before clearing caches or running _initialize_steps().
            recovery = recover_corrupt_database(path, allow_fresh_reinit=True)

        checked = time.perf_counter_ns()
        try:
            _initialize_steps(path)
        except schema_handoff.DatabaseUpgradedError as exc:
            # One handoff per process: one WARNING, no traceback, no more writes. The
            # file is fine (just newer), so later calls skip the corruption probe and
            # fail fast in the schema check instead.
            schema_handoff.record(exc, db_path)
            if resolved is not None:
                with _RECOVERY_CHECKED_LOCK:
                    _RECOVERY_CHECKED.add(resolved)
            raise
        except sqlite3.DatabaseError as exc:
            if resolved is not None:
                with _RECOVERY_CHECKED_LOCK:
                    _RECOVERY_CHECKED.discard(resolved)
            if not _is_sqlite_corruption_error(exc):
                raise
            recovery = recover_corrupt_database(path, allow_fresh_reinit=True)
            _initialize_steps(path)

        if recovery is not None:
            receipt = {**recovery, "at": utc_now()}
            with connect(db_path) as connection:
                # The restored file's sweep state is for the rows it held, not these.
                connection.execute("DELETE FROM app_meta WHERE key LIKE 'sweep.%.v1'")
                connection.execute(
                    "INSERT INTO app_meta(key, value) VALUES('db_recovery.last', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (json.dumps(receipt, sort_keys=True),),
                )
        if resolved is not None:
            identity = _file_identity(db_path)
            with _RECOVERY_CHECKED_LOCK:
                _RECOVERY_CHECKED.add(resolved)
                if identity is not None:
                    _OPEN_FILES[resolved] = identity
            if receipts is not None:
                current = _collection_schema_stamp(db_path)
                if current is not None:
                    receipts[resolved] = current
            if not already_checked:
                _LOG.info(
                    "Database startup lock_ms=%.1f integrity_and_recovery_ms=%.1f schema_and_setup_ms=%.1f",
                    (locked - began) / 1e6, (checked - locked) / 1e6, (time.perf_counter_ns() - checked) / 1e6,
                )


def _same_content(existing: sqlite3.Row | None, values: dict) -> bool:
    """True when the stored row already carries these values (ignoring ingested_at)."""
    if existing is None:
        return False
    for column, value in values.items():
        if column == "ingested_at":
            continue
        stored = existing[column]
        if isinstance(value, bool):
            value = int(value)
        if stored == value:
            continue
        if (
            isinstance(stored, (int, float))
            and isinstance(value, (int, float))
            and float(stored) == float(value)
        ):
            continue
        return False
    return True


def _event_epoch(value: str | None) -> int | None:
    """Canonical integer epoch microseconds for an event timestamp, or None.

    Query ordering and window filtering use this fixed-width column: ISO TEXT
    ordering silently drops a within-second event when source precision is
    mixed. Rows whose timestamp cannot be parsed stay queryable by text but
    fall outside epoch windows (they were unplaceable anyway).
    """
    if value is None:
        return None
    from spend_app.timeutil import epoch_micros, parse_utc

    parsed = parse_utc(value)
    return None if parsed is None else epoch_micros(parsed)


def migrate_release_a(connection: sqlite3.Connection) -> None:
    """Schema 11: canonical event epoch column (backfilled) and progress state.

    Additive only: existing ids, ISO timestamps and Decimal-backed costs are
    untouched, the backfill is derivable (idempotent), and a failure rolls
    back with the caller's transaction so the verified old database remains.
    """
    for table in ("usage_events", "unpriced_usage_events"):
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info('{table}')")}
        if not columns:
            continue
        if "occurred_epoch_us" not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN occurred_epoch_us INTEGER")
        for key, sql_type in (
            ("grok_turn_elapsed_ms", "INTEGER"),
            ("admin_request_count", "INTEGER"),
            ("admin_context_window", "TEXT"),
            ("organization_scope", "TEXT"),
            # Added last on fresh and upgraded stores so both have the same layout.
            ("credit_usage", "TEXT"),
        ):
            if key not in columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {key} {sql_type}")
    # Older runs keep their original insertion count. A NULL delta means
    # this run did not distinguish source changes from global price sweeps.
    run_columns = {row[1] for row in connection.execute("PRAGMA table_info('ingest_runs')")}
    if run_columns and "usage_rows_changed" not in run_columns:
        connection.execute("ALTER TABLE ingest_runs ADD COLUMN usage_rows_changed INTEGER")
    cost_columns = {row[1] for row in connection.execute("PRAGMA table_info('provider_cost_buckets')")}
    if cost_columns and "organization_scope" not in cost_columns:
        connection.execute("ALTER TABLE provider_cost_buckets ADD COLUMN organization_scope TEXT")
    ensure_local_usage_history_indexes(connection)
    ensure_traycer_source_indexes(connection)
    connection.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_usage_events_epoch ON usage_events(occurred_epoch_us);
        CREATE INDEX IF NOT EXISTS idx_unpriced_usage_epoch ON unpriced_usage_events(occurred_epoch_us);
        CREATE TABLE IF NOT EXISTS opencode_session_progress (
            session_id TEXT NOT NULL,
            provider_id TEXT NOT NULL,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            cached_input_tokens INTEGER NOT NULL DEFAULT 0,
            cache_write_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            reasoning_tokens INTEGER,
            cost_usd REAL,
            model_id TEXT,
            observed_at TEXT NOT NULL,
            PRIMARY KEY (session_id, provider_id)
        );
        """
    )


def backfill_event_epochs(connection: sqlite3.Connection, *, batch_size: int = 5000) -> int:
    """Populate occurred_epoch_us from the ISO timestamps; idempotent.

    Returns the number of rows updated. Safe to run repeatedly: only rows
    with a NULL epoch are visited, and repeated runs after an interrupted
    upgrade finish the remaining rows.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    updated = 0
    invalid = {}
    for table in ("usage_events", "unpriced_usage_events"):
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info('{table}')")}
        if "occurred_epoch_us" not in columns:
            continue
        last_id = 0
        invalid_count = 0
        while True:
            rows = connection.execute(
                f"SELECT id, occurred_at FROM {table} WHERE occurred_epoch_us IS NULL AND id>? ORDER BY id LIMIT ?",
                (last_id, batch_size),
            ).fetchall()
            if not rows:
                break
            for row in rows:
                last_id = row["id"]
                epoch = _event_epoch(row["occurred_at"])
                if epoch is None:
                    invalid_count += 1
                    continue
                connection.execute(
                    f"UPDATE {table} SET occurred_epoch_us=? WHERE id=?",
                    (epoch, row["id"]),
                )
                updated += 1
        if invalid_count:
            invalid[table] = invalid_count
    # Keep a bounded diagnostic, without retaining bad source text. Some unit
    # callers use minimal in-memory tables with no app_meta.
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='app_meta' AND type='table'").fetchone():
        if invalid:
            connection.execute(
                "INSERT INTO app_meta(key,value) VALUES('migration.invalid_event_timestamps', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(invalid, sort_keys=True),),
            )
        else:
            connection.execute("DELETE FROM app_meta WHERE key='migration.invalid_event_timestamps'")
    return updated


def _upsert_event_row(
    connection: sqlite3.Connection, event: UsageEvent | UnpricedUsageEvent, *, target: str, opposite: str
) -> bool:
    values = asdict(event)
    values["occurred_epoch_us"] = _event_epoch(event.occurred_at)
    columns = tuple(values)
    existing = connection.execute(
        f"SELECT {','.join(columns)} FROM {target} WHERE raw_id=?", (event.raw_id,)
    ).fetchone()
    if _same_content(existing, values):
        # Read-only local stores (OpenCode, Traycer) are re-read every
        # cycle; rewriting unchanged rows only churned the WAL and made
        # ingested_at meaningless as a change marker.
        connection.execute(f"DELETE FROM {opposite} WHERE raw_id=?", (event.raw_id,))
        return False
    placeholders = ",".join("?" for _ in columns)
    updates = ",".join(f"{column}=excluded.{column}" for column in columns if column != "raw_id")
    connection.execute(
        f"INSERT INTO {target}({','.join(columns)}) VALUES({placeholders}) "
        f"ON CONFLICT(raw_id) DO UPDATE SET {updates}",
        tuple(values[column] for column in columns),
    )
    connection.execute(f"DELETE FROM {opposite} WHERE raw_id=?", (event.raw_id,))
    return existing is None


def upsert_usage_event(connection: sqlite3.Connection, event: UsageEvent) -> bool:
    return _upsert_event_row(connection, event, target="usage_events", opposite="unpriced_usage_events")


def upsert_cost_bucket(connection: sqlite3.Connection, bucket: ProviderCostBucket) -> bool:
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")
    values = asdict(bucket)
    columns = tuple(values)
    existing = connection.execute(
        f"SELECT {','.join(columns)} FROM provider_cost_buckets WHERE raw_id = ?", (bucket.raw_id,)
    ).fetchone()
    if _same_content(existing, values):
        return False
    if existing is not None and not bucket.raw_id.startswith("m:"):
        # Date-ordering protects the hub from stale replays. Preserve local
        # correction order when the wall clock repeats or moves backward.
        from spend_app.timeutil import iso_utc, parse_utc

        observed = parse_utc(bucket.ingested_at)
        previous = parse_utc(existing["ingested_at"])
        if previous is not None and observed is not None and observed <= previous:
            values["ingested_at"] = iso_utc(previous + timedelta(microseconds=1))
    placeholders = ",".join("?" for _ in columns)
    updates = ",".join(f"{column}=excluded.{column}" for column in columns if column != "raw_id")
    connection.execute(
        f"INSERT INTO provider_cost_buckets({','.join(columns)}) VALUES({placeholders}) "
        f"ON CONFLICT(raw_id) DO UPDATE SET {updates}",
        tuple(values[column] for column in columns),
    )
    return existing is None


def upsert_unpriced_event(connection: sqlite3.Connection, event: UnpricedUsageEvent) -> bool:
    return _upsert_event_row(connection, event, target="unpriced_usage_events", opposite="usage_events")


def upsert_quota(
    connection: sqlite3.Connection,
    *,
    provider_key: str,
    limit_key: str,
    label: str,
    unit: str,
    source: str,
    polled_at: str,
    used: float | None = None,
    allowance: float | None = None,
    pct: float | None = None,
    resets_at: str | None = None,
    is_payg: bool | None = None,
    observed_at: str | None = None,
) -> bool:
    """Store one quota row. ``observed_at`` is when its reading was taken, when the source says."""
    existed = connection.execute(
        "SELECT 1 FROM quotas WHERE provider_key=? AND limit_key=? AND polled_at=? AND source=?",
        (provider_key, limit_key, polled_at, source),
    ).fetchone() is not None
    connection.execute(
        """
        INSERT INTO quotas(
            provider_key, limit_key, label, used, allowance, unit, pct, resets_at,
            source, is_payg, polled_at, observed_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(provider_key, limit_key, polled_at, source) DO UPDATE SET
            label=excluded.label,
            used=excluded.used,
            allowance=excluded.allowance,
            unit=excluded.unit,
            pct=excluded.pct,
            resets_at=excluded.resets_at,
            is_payg=excluded.is_payg,
            observed_at=excluded.observed_at
        """,
        (
            provider_key,
            limit_key,
            label,
            used,
            allowance,
            unit,
            pct,
            resets_at,
            source,
            is_payg,
            polled_at,
            observed_at,
        ),
    )
    return not existed


MAX_AGENT_RUN_NAME_LENGTH = 120


def cap_agent_run_name(name: str) -> str:
    text = str(name)
    if len(text) <= MAX_AGENT_RUN_NAME_LENGTH:
        return text
    return text[: MAX_AGENT_RUN_NAME_LENGTH - 1] + "…"


def upsert_agent_run(
    connection: sqlite3.Connection,
    *,
    id: str,
    name: str,
    model_key: str | None,
    state: str,
    started_at: str,
    last_seen_at: str,
) -> bool:
    if os.getenv("BURNRATE_HIDE_LOCAL_TITLES", "").strip().lower() in {"1", "true", "yes"}:
        from spend_app.sync_privacy import synced_activity_name

        name = synced_activity_name(id)
    else:
        from spend_app.redact import redact

        name = redact(str(name))
    name = cap_agent_run_name(name)
    existed = connection.execute(
        "SELECT 1 FROM agent_runs WHERE id = ?", (id,)
    ).fetchone() is not None
    connection.execute(
        """
        INSERT INTO agent_runs(id, name, model_key, state, started_at, last_seen_at)
        VALUES(?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            name=excluded.name,
            model_key=excluded.model_key,
            state=excluded.state,
            started_at=excluded.started_at,
            last_seen_at=excluded.last_seen_at
        WHERE name IS NOT excluded.name
           OR model_key IS NOT excluded.model_key
           OR state IS NOT excluded.state
           OR started_at IS NOT excluded.started_at
           OR last_seen_at IS NOT excluded.last_seen_at
        """,
        (id, name, model_key, state, started_at, last_seen_at),
    )
    return not existed


def record_coverage_gap(
    connection: sqlite3.Connection,
    *,
    raw_id: str,
    source: str,
    tool_key: str,
    model_key: str,
    occurred_at: str,
    issue: str,
) -> None:
    connection.execute(
        """
        INSERT INTO coverage_gap_events(raw_id,source,tool_key,model_key,occurred_at,issue)
        VALUES(?,?,?,?,?,?)
        ON CONFLICT(raw_id) DO UPDATE SET
            source=excluded.source,
            tool_key=excluded.tool_key,
            model_key=excluded.model_key,
            occurred_at=excluded.occurred_at,
            issue=excluded.issue
        """,
        (raw_id, source, tool_key, model_key, occurred_at, issue),
    )


# While an extra profile is collected, its rows and sessions are recorded under
# that profile's card key (see adapters.profiles_local): {"claude-code": "claude-code-work"}.
TOOL_KEY_OVERRIDES: ContextVar[dict | None] = ContextVar("tool_key_overrides", default=None)
PRESERVE_EXISTING_TOOL_KEYS: ContextVar[bool] = ContextVar("preserve_existing_tool_keys", default=False)


def upsert_session(
    connection: sqlite3.Connection,
    *,
    session_id: str,
    tool_key: str,
    project: str | None,
    started_at: str,
    ended_at: str | None,
    model_key: str,
) -> None:
    overrides = TOOL_KEY_OVERRIDES.get()
    if overrides:
        tool_key = overrides.get(tool_key, tool_key)
    tool_key_update = "sessions.tool_key" if PRESERVE_EXISTING_TOOL_KEYS.get() else "excluded.tool_key"
    connection.execute(
        f"""
        INSERT INTO sessions(session_id, tool_key, project, started_at, ended_at, model_key)
        VALUES(?, ?, ?, ?, ?, ?)
        ON CONFLICT(session_id) DO UPDATE SET
            tool_key={tool_key_update},
            project=COALESCE(excluded.project, sessions.project),
            started_at=MIN(sessions.started_at, excluded.started_at),
            ended_at=MAX(COALESCE(sessions.ended_at, excluded.ended_at), COALESCE(excluded.ended_at, sessions.ended_at)),
            model_key=excluded.model_key
        """,
        (session_id, tool_key, project, started_at, ended_at, model_key),
    )


def record_pricing_gap(
    connection: sqlite3.Connection,
    *,
    model_key: str,
    source: str,
    occurred_at: str,
    raw_id: str,
) -> None:
    inserted = connection.execute(
        "INSERT OR IGNORE INTO pricing_gap_events(raw_id,model_key,source,occurred_at) VALUES(?,?,?,?)",
        (raw_id, model_key, source, occurred_at),
    ).rowcount
    if not inserted:
        return
    connection.execute(
        """
        INSERT INTO pricing_gaps(model_key, source, first_seen_at, last_seen_at, occurrences, sample_raw_id)
        VALUES(?, ?, ?, ?, 1, ?)
        ON CONFLICT(model_key) DO UPDATE SET
            last_seen_at=MAX(pricing_gaps.last_seen_at, excluded.last_seen_at),
            occurrences=pricing_gaps.occurrences + 1,
            sample_raw_id=excluded.sample_raw_id
        """,
        (model_key, source, occurred_at, occurred_at, raw_id),
    )


def write_opencode_progress(
    connection: sqlite3.Connection,
    *,
    session_id: str,
    provider_id: str,
    input_tokens: int,
    cached_input_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    reasoning_tokens: int | None,
    cost_usd: float | None,
    model_id: str | None,
    observed_at: str,
) -> None:
    connection.execute(
        """
        INSERT INTO opencode_session_progress(
            session_id, provider_id, input_tokens, cached_input_tokens, cache_write_tokens,
            output_tokens, reasoning_tokens, cost_usd, model_id, observed_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(session_id, provider_id) DO UPDATE SET
            input_tokens=excluded.input_tokens,
            cached_input_tokens=excluded.cached_input_tokens,
            cache_write_tokens=excluded.cache_write_tokens,
            output_tokens=excluded.output_tokens,
            reasoning_tokens=excluded.reasoning_tokens,
            cost_usd=excluded.cost_usd,
            model_id=excluded.model_id,
            observed_at=excluded.observed_at
        """,
        (
            session_id,
            provider_id,
            input_tokens,
            cached_input_tokens,
            cache_write_tokens,
            output_tokens,
            reasoning_tokens,
            cost_usd,
            model_id,
            observed_at,
        ),
    )


def sync_model_prices(connection: sqlite3.Connection, prices: object) -> int:
    written = 0
    for price in getattr(prices, "prices", ()):  # PricingEngine without a circular import.
        connection.execute(
            """
            INSERT INTO model_prices(
                model_key, input_per_mtok, cached_input_per_mtok, cache_write_per_mtok,
                cache_write_1h_per_mtok, output_per_mtok, long_context_threshold, long_input_multiplier,
                long_output_multiplier, effective_from, effective_to, source_url
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(model_key, effective_from) DO UPDATE SET
                input_per_mtok=excluded.input_per_mtok,
                cached_input_per_mtok=excluded.cached_input_per_mtok,
                cache_write_per_mtok=excluded.cache_write_per_mtok,
                cache_write_1h_per_mtok=excluded.cache_write_1h_per_mtok,
                output_per_mtok=excluded.output_per_mtok,
                long_context_threshold=excluded.long_context_threshold,
                long_input_multiplier=excluded.long_input_multiplier,
                long_output_multiplier=excluded.long_output_multiplier,
                effective_to=excluded.effective_to,
                source_url=excluded.source_url
            WHERE input_per_mtok IS NOT excluded.input_per_mtok
               OR cached_input_per_mtok IS NOT excluded.cached_input_per_mtok
               OR cache_write_per_mtok IS NOT excluded.cache_write_per_mtok
               OR cache_write_1h_per_mtok IS NOT excluded.cache_write_1h_per_mtok
               OR output_per_mtok IS NOT excluded.output_per_mtok
               OR long_context_threshold IS NOT excluded.long_context_threshold
               OR long_input_multiplier IS NOT excluded.long_input_multiplier
               OR long_output_multiplier IS NOT excluded.long_output_multiplier
               OR effective_to IS NOT excluded.effective_to
               OR source_url IS NOT excluded.source_url
            """,
            (
                price.model_key,
                float(price.input_per_mtok),
                float(price.cached_input_per_mtok),
                float(price.cache_write_per_mtok),
                float(price.cache_write_1h_per_mtok) if price.cache_write_1h_per_mtok else None,
                float(price.output_per_mtok),
                price.long_context_threshold,
                float(price.long_input_multiplier),
                float(price.long_output_multiplier),
                price.effective_from.isoformat(),
                price.effective_to.isoformat() if price.effective_to else None,
                price.source_url,
            ),
        )
        written += 1
    return written
