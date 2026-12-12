"""Static guards, trigger/pending behaviour checks, and baseline compatibility tests."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from spend_app import db
from spend_app.adapters.common import (
    GAP_STATE_KEY,
    PROMOTE_STATE_KEY,
    UsageRow,
    persist_rows,
    promote_priced_unpriced_events,
)
from spend_app.db import UnpricedUsageEvent, connect, initialize, upsert_unpriced_event
from spend_app.pricing import Price, PricingEngine
from spend_app.timeutil import iso_utc

REPO_ROOT = Path(__file__).resolve().parents[1]
SPEND_APP_DIR = REPO_ROOT / "spend_app"

T_OPEN = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
T_LATE = datetime(2026, 8, 15, 0, 0, 0, tzinfo=UTC)


def _card(
    model_key: str,
    effective_from: datetime,
    *,
    input_rate: str = "2",
    output_rate: str = "8",
) -> Price:
    return Price(
        model_key=model_key,
        input_per_mtok=Decimal(input_rate),
        cached_input_per_mtok=Decimal("0.2"),
        cache_write_per_mtok=Decimal("2.5"),
        cache_write_1h_per_mtok=Decimal("4"),
        output_per_mtok=Decimal(output_rate),
        long_context_threshold=None,
        long_input_multiplier=Decimal("1"),
        long_output_multiplier=Decimal("1"),
        effective_from=effective_from,
        effective_to=None,
        source_url=f"https://developers.openai.com/api/docs/models/{model_key}",
        aliases=(),
        provider="openai",
        is_exact=True,
    )


def _sample_engine() -> PricingEngine:
    return PricingEngine(
        [
            _card("model-open", T_OPEN, input_rate="2", output_rate="8"),
            _card("model-late", T_LATE, input_rate="4", output_rate="12"),
        ]
    )


def _unpriced_event(
    raw_id: str,
    *,
    model_key: str = "model-open",
    input_tokens: int = 100,
    output_tokens: int = 25,
    telemetry_complete: bool = False,
    occurred_at: datetime = T_OPEN + timedelta(days=1),
) -> UnpricedUsageEvent:
    return UnpricedUsageEvent(
        source="codex_local",
        tool_key="codex",
        model_key=model_key,
        occurred_at=iso_utc(occurred_at),
        session_id="sess-pending",
        project="proj",
        input_tokens=input_tokens,
        cached_input_tokens=0,
        cache_write_tokens=0,
        cache_write_1h_tokens=0,
        output_tokens=output_tokens,
        reasoning_tokens=None,
        unclassified_tokens=0,
        telemetry_complete=telemetry_complete,
        cost_usd=None,
        raw_id=raw_id,
        ingested_at=db.utc_now(),
    )


# ---------------------------------------------------------------------------
# TEST 2a: Static guard on usage_events IDs and raw_ids
# ---------------------------------------------------------------------------


_FORBIDDEN_SQL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("INTO usage_events", re.compile(r"\bINTO\s+usage_events\b", re.IGNORECASE)),
    ("REPLACE INTO usage_events", re.compile(r"\bREPLACE\s+INTO\s+usage_events\b", re.IGNORECASE)),
    (
        "usage_events(id",
        re.compile(
            r"(?<!CREATE TABLE )(?<!CREATE TABLE IF NOT EXISTS )\busage_events\s*\(\s*id\b",
            re.IGNORECASE,
        ),
    ),
    ("SET id", re.compile(r"\bSET\s+(?:[\w.]+\.)?id\s*=", re.IGNORECASE)),
    ("SET raw_id", re.compile(r"\bSET\s+(?:[\w.]+\.)?raw_id\s*=", re.IGNORECASE)),
)
_GENERIC_INTO_TARGET_RE = re.compile(r"\bINTO\s+\{target\}\b", re.IGNORECASE)


def _extract_upsert_event_row_block(db_source: str) -> str:
    match = re.search(
        r"def _upsert_event_row\b.*?(?=\ndef |\Z)", db_source, flags=re.DOTALL
    )
    assert match is not None, "Expected _upsert_event_row in spend_app/db.py"
    return match.group(0)


def test_static_guard_usage_events_ids_only_grow() -> None:
    """Nothing in spend_app/ inserts explicit ids or rewrites usage_events.id/raw_id."""
    findings: list[str] = []
    db_file = SPEND_APP_DIR / "db.py"
    upsert_block = _extract_upsert_event_row_block(db_file.read_text(encoding="utf-8"))

    for py_path in sorted(SPEND_APP_DIR.rglob("*.py")):
        rel = py_path.relative_to(REPO_ROOT).as_posix()
        text = py_path.read_text(encoding="utf-8")
        collapsed = " ".join(text.split())

        for label, pattern in _FORBIDDEN_SQL_PATTERNS:
            for match in pattern.finditer(collapsed):
                snippet = collapsed[max(0, match.start() - 30) : match.end() + 40]
                findings.append(f"{rel}: matched {label!r} near {snippet!r}")

        for match in _GENERIC_INTO_TARGET_RE.finditer(collapsed):
            snippet = collapsed[max(0, match.start() - 20) : match.end() + 50]
            allowed = py_path == db_file and match.group(0) in " ".join(upsert_block.split())
            if not allowed:
                findings.append(
                    f"{rel}: unexpected dynamic INTO {{target}} outside db._upsert_event_row near {snippet!r}"
                )

    assert not findings, (
        "spend_app/ must keep usage_events.id strictly monotonic via AUTOINCREMENT and route "
        "event writes through spend_app/db.py:_upsert_event_row (which omits `id` and never mutates "
        "`raw_id` in place). Violations found:\n" + "\n".join(findings)
    )


# ---------------------------------------------------------------------------
# TEST 2b: Behavioural checks on unpriced_pending & triggers
# ---------------------------------------------------------------------------


def test_unpriced_pending_populated_by_insert_upsert_and_plain_update(tmp_path: Path) -> None:
    db_path = tmp_path / "pending.db"
    initialize(db_path)

    with db.connect_readonly(db_path) as conn:
        assert conn.execute("SELECT uid FROM unpriced_pending").fetchall() == []

    # 1. Insert populates unpriced_pending with the inserted row's id.
    with connect(db_path) as conn:
        upsert_unpriced_event(conn, _unpriced_event("raw-pending-1", output_tokens=10))
        row_id = conn.execute(
            "SELECT id FROM unpriced_usage_events WHERE raw_id='raw-pending-1'"
        ).fetchone()[0]
        pending_ids = [r[0] for r in conn.execute("SELECT uid FROM unpriced_pending ORDER BY uid")]
        assert pending_ids == [row_id]

    # Clear pending, then update the same row in place via plain SQL UPDATE.
    with connect(db_path) as conn:
        conn.execute("DELETE FROM unpriced_pending")
        for n in range(5):
            conn.execute(
                "UPDATE unpriced_usage_events SET output_tokens=? WHERE raw_id='raw-pending-1'",
                (20 + n,),
            )
        pending_ids = [r[0] for r in conn.execute("SELECT uid FROM unpriced_pending ORDER BY uid")]
        unpriced_count = conn.execute("SELECT count(*) FROM unpriced_usage_events").fetchone()[0]
        assert pending_ids == [row_id]
        assert len(pending_ids) <= unpriced_count

    # Clear pending, then update the same row via ON CONFLICT DO UPDATE (upsert_unpriced_event).
    with connect(db_path) as conn:
        conn.execute("DELETE FROM unpriced_pending")
        upsert_unpriced_event(conn, _unpriced_event("raw-pending-1", output_tokens=99))
        pending_ids = [r[0] for r in conn.execute("SELECT uid FROM unpriced_pending ORDER BY uid")]
        assert pending_ids == [row_id]

    # Updating the same row repeatedly via ON CONFLICT DO UPDATE while already pending must
    # remain bounded by unpriced_usage_events count and not fail or duplicate uids.
    with connect(db_path) as conn:
        for n in range(5):
            upsert_unpriced_event(
                conn,
                _unpriced_event(
                    "raw-pending-1",
                    output_tokens=200 + n,
                    telemetry_complete=(n == 4),
                ),
            )
        pending_ids = [r[0] for r in conn.execute("SELECT uid FROM unpriced_pending ORDER BY uid")]
        unpriced_ids = {
            r[0] for r in conn.execute("SELECT id FROM unpriced_usage_events").fetchall()
        }
        assert pending_ids == [row_id]
        assert len(pending_ids) <= len(unpriced_ids)
        assert set(pending_ids).issubset(unpriced_ids)

    # Identical re-upsert (_same_content) after clearing does not add a spurious pending entry.
    with connect(db_path) as conn:
        conn.execute("DELETE FROM unpriced_pending")
        upsert_unpriced_event(
            conn,
            _unpriced_event("raw-pending-1", output_tokens=204, telemetry_complete=True),
        )
        assert conn.execute("SELECT uid FROM unpriced_pending").fetchall() == []

    # Sweeping with only_pending=True empties unpriced_pending.
    with connect(db_path) as conn:
        promote_priced_unpriced_events(conn, _sample_engine(), only_pending=True)
        assert conn.execute("SELECT uid FROM unpriced_pending").fetchall() == []


def test_unpriced_pending_never_holds_unwritten_uid(tmp_path: Path) -> None:
    db_path = tmp_path / "pending_bounds.db"
    initialize(db_path)
    engine = _sample_engine()

    # Stage rows that stay unpriced (before earliest card and unknown model).
    rows = [
        UsageRow(
            source="codex_local",
            tool_key="codex",
            model_key="model-late",
            occurred_at=T_OPEN + timedelta(days=1),
            session_id="s1",
            project="proj",
            input_tokens=100,
            cached_input_tokens=0,
            cache_write_tokens=0,
            cache_write_1h_tokens=0,
            output_tokens=50,
            reasoning_tokens=None,
            cost_usd=None,
            raw_id=f"unp-{i}",
        )
        for i in range(4)
    ]
    persist_rows(database_path=db_path, pricing=engine, source="codex_local", usage_rows=rows)

    with connect(db_path) as conn:
        assert conn.execute("SELECT count(*) FROM unpriced_pending").fetchone()[0] == 0
        written_ids = {
            r[0] for r in conn.execute("SELECT id FROM unpriced_usage_events").fetchall()
        }
        # Plain UPDATE on two rows multiple times only queues those written uids.
        for rep in range(6):
            conn.execute(
                "UPDATE unpriced_usage_events SET output_tokens=? WHERE raw_id IN ('unp-0', 'unp-2')",
                (500 + rep,),
            )
        pending_ids = {r[0] for r in conn.execute("SELECT uid FROM unpriced_pending").fetchall()}
        assert pending_ids <= written_ids
        assert len(pending_ids) == 2 <= len(written_ids)
        # Never holds any uid that wasn't written to unpriced_usage_events.
        phantom = pending_ids - written_ids
        assert not phantom


# ---------------------------------------------------------------------------
# TEST 2c: Every SWEEP_TRACKING objects installed on every initialize path
# ---------------------------------------------------------------------------


def _assert_all_sweep_tracking_present(db_path: Path, label: str) -> None:
    assert len(db.SWEEP_TRACKING) >= 13
    expected = {(kind, name): db._normalized_sql(sql) for kind, name, sql in db.SWEEP_TRACKING}
    names = [name for _kind, name, _sql in db.SWEEP_TRACKING]
    with db.connect_readonly(db_path) as conn:
        actual = {
            (kind, name): db._normalized_sql(sql)
            for kind, name, sql in conn.execute(
                f"SELECT type, name, sql FROM sqlite_master WHERE name IN ({','.join('?' for _ in names)})",
                names,
            ).fetchall()
        }
        assert actual == expected, f"{label}: missing or mismatched SWEEP_TRACKING objects"
        assert db.sweep_tracking_ready(conn), f"{label}: sweep_tracking_ready is False"
        assert db._sweep_tracking_token(conn) is not None, f"{label}: tracking token is None"


def test_all_sweep_tracking_objects_installed_on_fresh_init(tmp_path: Path, monkeypatch) -> None:
    """Every SWEEP_TRACKING objects exist after the first initialize() on both fast and ordinary paths."""
    fast_db = tmp_path / "fast.db"
    ordinary_db = tmp_path / "ordinary.db"

    fast_calls: list[bool] = []
    real_fast = db._initialize_fresh_steps_in_one_tx

    def _spy_fast(path: Path) -> bool:
        res = real_fast(path)
        fast_calls.append(res)
        return res

    monkeypatch.setattr(db, "_initialize_fresh_steps_in_one_tx", _spy_fast)
    db.initialize(fast_db)
    assert fast_calls == [True]

    monkeypatch.setattr(db, "_initialize_fresh_steps_in_one_tx", lambda _path: False)
    db.initialize(ordinary_db)

    _assert_all_sweep_tracking_present(fast_db, "fast_init")
    _assert_all_sweep_tracking_present(ordinary_db, "ordinary_init")


def test_existing_current_database_gets_all_sweep_tracking_objects_on_next_initialize(
    tmp_path: Path,
) -> None:
    """A current-version DB missing any or all SWEEP_TRACKING objects gets them on initialize()."""
    path = tmp_path / "current_missing.db"
    db.initialize(path)
    with db.connect(path) as conn:
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES (?, 'stale'), (?, 'stale')",
            (GAP_STATE_KEY, PROMOTE_STATE_KEY),
        )
        for kind, name, _sql in reversed(db.SWEEP_TRACKING):
            conn.execute(f"DROP {kind.upper()} IF EXISTS {name}")
        assert not db.sweep_tracking_ready(conn)
        assert conn.execute("SELECT value FROM app_meta WHERE key='schema_version'").fetchone()[0] == str(
            db.SCHEMA_VERSION
        )

    db._RECOVERY_CHECKED.clear()
    db.initialize(path)
    _assert_all_sweep_tracking_present(path, "current_db_all_dropped")

    with db.connect_readonly(path) as conn:
        for key in (GAP_STATE_KEY, PROMOTE_STATE_KEY):
            assert conn.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone() is None

    # Dropping a single tracking trigger or editing one trigger definition is also repaired.
    with db.connect(path) as conn:
        conn.execute("DROP TRIGGER usage_events_gap_dirty_insert")
        conn.execute(
            "CREATE TRIGGER usage_events_gap_dirty_insert AFTER INSERT ON usage_events BEGIN SELECT 1; END"
        )
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES (?, 'stale'), (?, 'stale')",
            (GAP_STATE_KEY, PROMOTE_STATE_KEY),
        )
    db._RECOVERY_CHECKED.clear()
    db.initialize(path)
    _assert_all_sweep_tracking_present(path, "current_db_edited_trigger")
    with db.connect_readonly(path) as conn:
        for key in (GAP_STATE_KEY, PROMOTE_STATE_KEY):
            assert conn.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone() is None


def test_schema_12_database_gets_all_sweep_tracking_objects_on_initialize(tmp_path: Path) -> None:
    """A schema_version=12 DB missing SWEEP_TRACKING gets every object on next initialize()."""
    path = tmp_path / "v12.db"
    db.initialize(path)
    with db.connect(path) as conn:
        for kind, name, _sql in reversed(db.SWEEP_TRACKING):
            conn.execute(f"DROP {kind.upper()} IF EXISTS {name}")
        conn.execute("UPDATE app_meta SET value='12' WHERE key='schema_version'")
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES (?, 'stale'), (?, 'stale')",
            (GAP_STATE_KEY, PROMOTE_STATE_KEY),
        )
        assert not db.sweep_tracking_ready(conn)

    db._RECOVERY_CHECKED.clear()
    db.initialize(path)
    _assert_all_sweep_tracking_present(path, "schema_12_upgrade")
    with db.connect_readonly(path) as conn:
        assert conn.execute("SELECT value FROM app_meta WHERE key='schema_version'").fetchone()[0] == str(
            db.SCHEMA_VERSION
        )
        for key in (GAP_STATE_KEY, PROMOTE_STATE_KEY):
            assert conn.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone() is None


# ---------------------------------------------------------------------------
# TEST 2d: WHEN clause selectivity on usage_events_gap_dirty_insert at scale
# ---------------------------------------------------------------------------


def test_usage_events_gap_trigger_when_clause_runs_only_for_matching_raw_ids(
    tmp_path: Path,
) -> None:
    """Inserting 5,000 usage_events against 60,000 gap events fires the dirty body only for matches."""
    db_path = tmp_path / "trigger_scale.db"
    initialize(db_path)

    total_gaps = 60_000
    total_usage = 5_000
    hit_indices = (100, 1_200, 2_500, 3_800, 4_900)
    hit_models = {idx: f"hit-model-{pos}" for pos, idx in enumerate(hit_indices)}

    insert_sql = (
        "INSERT INTO usage_events("
        "source, tool_key, model_key, occurred_at, session_id, project, "
        "input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens, "
        "output_tokens, reasoning_tokens, cost_usd, computed_cost_usd, is_exact, "
        "raw_id, ingested_at"
        ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )

    def _usage_tuple(raw_id: str) -> tuple:
        return (
            "codex_local",
            "codex",
            "shared-gap-model-0",
            "2026-06-02T00:00:00Z",
            "sess-scale",
            "proj",
            100,
            0,
            0,
            0,
            25,
            None,
            None,
            0.001,
            0,
            raw_id,
            "2026-06-02T00:00:00Z",
        )

    with connect(db_path) as conn:
        gap_rows = [
            (
                f"scale-gap-{i}",
                hit_models[i] if i in hit_models else f"shared-gap-model-{i % 20}",
                "codex_local",
                "2026-06-01T00:00:00Z",
            )
            for i in range(total_gaps)
        ]
        conn.executemany(
            "INSERT INTO pricing_gap_events(raw_id, model_key, source, occurred_at) VALUES(?, ?, ?, ?)",
            gap_rows,
        )
        conn.execute("DELETE FROM pricing_gap_dirty")
        assert conn.execute("SELECT count(*) FROM pricing_gap_dirty").fetchone()[0] == 0

        # Measure baseline total_changes per non-matching usage_events insert (table + journal triggers).
        probe_before = conn.total_changes
        conn.execute(insert_sql, _usage_tuple("probe-nonmatching-raw-id"))
        per_insert_base_changes = conn.total_changes - probe_before
        assert conn.execute("SELECT count(*) FROM pricing_gap_dirty").fetchone()[0] == 0

        usage_rows = [
            _usage_tuple(f"scale-gap-{i}" if i in hit_models else f"normal-usage-{i}")
            for i in range(total_usage)
        ]

        sql_log: list[str] = []
        changes_before = conn.total_changes
        started = time.perf_counter()
        conn.set_trace_callback(sql_log.append)
        try:
            conn.executemany(insert_sql, usage_rows)
        finally:
            conn.set_trace_callback(None)
        elapsed = time.perf_counter() - started
        changes_delta = conn.total_changes - changes_before

        dirty_models = {
            row[0] for row in conn.execute("SELECT model_key FROM pricing_gap_dirty").fetchall()
        }

    assert dirty_models == set(hit_models.values())
    # total_changes must reflect ONLY the baseline changes per insert plus one pricing_gap_dirty
    # insert for each of the 5 matching raw_ids (never firing the dirty body for the 4,995 others).
    assert changes_delta == total_usage * per_insert_base_changes + len(hit_indices)
    trigger_body_traces = [q for q in sql_log if "pricing_gap_dirty" in q]
    assert len(trigger_body_traces) <= len(hit_indices)
    assert elapsed < 10.0, f"5,000 usage_events inserts took unexpectedly long: {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# TEST 3: Cross-build compatibility with BURNRATE_BASELINE_REPO (7c90b0d)
# ---------------------------------------------------------------------------


_COMPAT_SCRIPT = r"""
import json
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from spend_app.adapters.common import UsageRow, persist_rows
from spend_app.db import initialize
from spend_app.pricing import Price, PricingEngine

payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
db_path = Path(payload["db_path"])
cards = [
    Price(
        model_key=c["model_key"],
        input_per_mtok=Decimal(c["input_rate"]),
        cached_input_per_mtok=Decimal("0.2"),
        cache_write_per_mtok=Decimal("2.5"),
        cache_write_1h_per_mtok=Decimal("4"),
        output_per_mtok=Decimal(c["output_rate"]),
        long_context_threshold=None,
        long_input_multiplier=Decimal("1"),
        long_output_multiplier=Decimal("1"),
        effective_from=datetime.fromisoformat(c["effective_from"]),
        effective_to=None,
        source_url=f"https://developers.openai.com/api/docs/models/{c['model_key']}",
        aliases=(),
        provider="openai",
        is_exact=True,
    )
    for c in payload["cards"]
]
pricing = PricingEngine(cards)
initialize(db_path)
for step in payload["batches"]:
    rows = [
        UsageRow(
            source=r["source"],
            tool_key=r["tool_key"],
            model_key=r["model_key"],
            occurred_at=datetime.fromisoformat(r["occurred_at"]),
            session_id=r["session_id"],
            project=r["project"],
            input_tokens=r["input_tokens"],
            cached_input_tokens=r["cached_input_tokens"],
            cache_write_tokens=r["cache_write_tokens"],
            cache_write_1h_tokens=r["cache_write_1h_tokens"],
            output_tokens=r["output_tokens"],
            reasoning_tokens=None,
            cost_usd=None,
            raw_id=r["raw_id"],
            telemetry_complete=r["telemetry_complete"],
        )
        for r in step["rows"]
    ]
    persist_rows(
        database_path=db_path,
        pricing=pricing,
        source=step["source"],
        usage_rows=rows,
    )
"""

_COMPARED_TABLES: dict[str, frozenset[str]] = {
    "usage_events": frozenset({"ingested_at"}),
    "unpriced_usage_events": frozenset({"ingested_at"}),
    "coverage_gap_events": frozenset(),
    "pricing_gap_events": frozenset(),
    "pricing_gaps": frozenset(),
}


def _snapshot_tables(db_path: Path) -> dict[str, list[dict]]:
    with db.connect_readonly(db_path) as conn:
        snap: dict[str, list[dict]] = {}
        for table, ignored in _COMPARED_TABLES.items():
            snap[table] = [
                {k: v for k, v in dict(row).items() if k not in ignored}
                for row in conn.execute(
                    f"SELECT rowid AS _rowid, * FROM {table} ORDER BY rowid"
                ).fetchall()
            ]
        return snap


def test_baseline_build_interoperates_with_new_database(tmp_path: Path) -> None:
    baseline_raw = os.environ.get("BURNRATE_BASELINE_REPO", "").strip()
    if not baseline_raw:
        pytest.skip("BURNRATE_BASELINE_REPO is not set")
    baseline_repo = Path(baseline_raw)
    if not baseline_repo.is_dir():
        pytest.skip(f"BURNRATE_BASELINE_REPO directory does not exist: {baseline_repo}")
    baseline_python = baseline_repo / ".venv" / "Scripts" / "python.exe"
    if not baseline_python.is_file():
        baseline_python = baseline_repo / ".venv" / "bin" / "python"
    if not baseline_python.is_file():
        pytest.skip(f"Baseline .venv python not found under {baseline_repo}")

    cards_spec = [
        {
            "model_key": "model-open",
            "input_rate": "2",
            "output_rate": "8",
            "effective_from": T_OPEN.isoformat(),
        },
        {
            "model_key": "model-late",
            "input_rate": "4",
            "output_rate": "12",
            "effective_from": T_LATE.isoformat(),
        },
    ]
    pricing = _sample_engine()

    batch_1 = [
        {
            "source": "codex_local",
            "tool_key": "codex",
            "model_key": "model-open",
            "occurred_at": (T_OPEN + timedelta(days=1)).isoformat(),
            "session_id": "s-1",
            "project": "proj",
            "input_tokens": 500,
            "cached_input_tokens": 50,
            "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0,
            "output_tokens": 100,
            "raw_id": "compat-1",
            "telemetry_complete": True,
        },
        {
            "source": "codex_local",
            "tool_key": "codex",
            "model_key": "model-gap",
            "occurred_at": (T_OPEN + timedelta(days=2)).isoformat(),
            "session_id": "s-2",
            "project": "proj",
            "input_tokens": 300,
            "cached_input_tokens": 0,
            "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0,
            "output_tokens": 60,
            "raw_id": "compat-gap-1",
            "telemetry_complete": True,
        },
        {
            "source": "codex_local",
            "tool_key": "codex",
            "model_key": "model-late",
            "occurred_at": (T_OPEN + timedelta(days=3)).isoformat(),
            "session_id": "s-3",
            "project": "proj",
            "input_tokens": 400,
            "cached_input_tokens": 0,
            "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0,
            "output_tokens": 80,
            "raw_id": "compat-late-1",
            "telemetry_complete": True,
        },
    ]
    batch_2 = [
        {
            "source": "claude_local",
            "tool_key": "claude-code",
            "model_key": "model-open",
            "occurred_at": (T_OPEN + timedelta(days=4)).isoformat(),
            "session_id": "s-4",
            "project": "proj",
            "input_tokens": 700,
            "cached_input_tokens": 100,
            "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0,
            "output_tokens": 150,
            "raw_id": "compat-2",
            "telemetry_complete": True,
        },
        {
            "source": "claude_local",
            "tool_key": "claude-code",
            "model_key": "model-gap",
            "occurred_at": (T_OPEN + timedelta(days=5)).isoformat(),
            "session_id": "s-5",
            "project": "proj",
            "input_tokens": 250,
            "cached_input_tokens": 0,
            "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0,
            "output_tokens": 40,
            "raw_id": "compat-gap-2",
            "telemetry_complete": True,
        },
    ]
    batch_3 = [
        {
            "source": "codex_local",
            "tool_key": "codex",
            "model_key": "model-open",
            "occurred_at": (T_OPEN + timedelta(days=6)).isoformat(),
            "session_id": "s-6",
            "project": "proj",
            "input_tokens": 900,
            "cached_input_tokens": 0,
            "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0,
            "output_tokens": 200,
            "raw_id": "compat-3",
            "telemetry_complete": True,
        },
        {
            "source": "codex_local",
            "tool_key": "codex",
            "model_key": "model-late",
            "occurred_at": (T_LATE + timedelta(days=1)).isoformat(),
            "session_id": "s-7",
            "project": "proj",
            "input_tokens": 400,
            "cached_input_tokens": 0,
            "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0,
            "output_tokens": 80,
            "raw_id": "compat-late-1",
            "telemetry_complete": True,
        },
    ]

    def _to_usage_rows(spec: list[dict]) -> list[UsageRow]:
        return [
            UsageRow(
                source=r["source"],
                tool_key=r["tool_key"],
                model_key=r["model_key"],
                occurred_at=datetime.fromisoformat(r["occurred_at"]),
                session_id=r["session_id"],
                project=r["project"],
                input_tokens=r["input_tokens"],
                cached_input_tokens=r["cached_input_tokens"],
                cache_write_tokens=r["cache_write_tokens"],
                cache_write_1h_tokens=r["cache_write_1h_tokens"],
                output_tokens=r["output_tokens"],
                reasoning_tokens=None,
                cost_usd=None,
                raw_id=r["raw_id"],
                telemetry_complete=r["telemetry_complete"],
            )
            for r in spec
        ]

    mixed_db = tmp_path / "mixed.db"
    baseline_db = tmp_path / "all_baseline.db"
    script_file = tmp_path / "run_baseline.py"
    script_file.write_text(_COMPAT_SCRIPT, encoding="utf-8")

    # Phase 1: new build creates & populates mixed_db.
    initialize(mixed_db)
    persist_rows(
        database_path=mixed_db,
        pricing=pricing,
        source="codex_local",
        usage_rows=_to_usage_rows(batch_1),
    )
    db._clear_database_caches(mixed_db)

    # Schema 14+ cannot be opened by 0.6.21. Require a clean refusal and
    # check the old tables for writes before testing the forward upgrade.
    before_refusal = _snapshot_tables(mixed_db)
    step2_payload = tmp_path / "step2.json"
    step2_payload.write_text(
        json.dumps(
            {
                "db_path": str(mixed_db),
                "cards": cards_spec,
                "batches": [{"source": "claude_local", "rows": batch_2}],
            }
        ),
        encoding="utf-8",
    )
    env = {**os.environ, "PYTHONPATH": str(baseline_repo)}
    res2 = subprocess.run(
        [str(baseline_python), str(script_file), str(step2_payload)],
        cwd=str(baseline_repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res2.returncode != 0 and "newer schema" in res2.stderr, res2.stderr
    assert _snapshot_tables(mixed_db) == before_refusal

    # Start with the baseline's actual schema. Run the first two batches
    # there, then require a real upgrade with every original value intact.
    mixed_db = tmp_path / "upgrade.db"
    payload = json.loads(step2_payload.read_text(encoding="utf-8"))
    payload["db_path"] = str(mixed_db)
    payload["batches"].insert(0, {"source": "codex_local", "rows": batch_1})
    step2_payload.write_text(json.dumps(payload), encoding="utf-8")
    seeded = subprocess.run(
        [str(baseline_python), str(script_file), str(step2_payload)],
        cwd=str(baseline_repo), env=env, capture_output=True, text=True, timeout=120,
    )
    assert seeded.returncode == 0, seeded.stderr
    expected = _snapshot_tables(mixed_db)
    for table in ("usage_events", "unpriced_usage_events"):
        for row in expected[table]:
            row["credit_usage"] = None
    initialize(mixed_db)
    assert _snapshot_tables(mixed_db) == expected

    # Phase 3: new build persists batch_3 back on mixed_db.
    db._clear_database_caches(mixed_db)
    persist_rows(
        database_path=mixed_db,
        pricing=pricing,
        source="codex_local",
        usage_rows=_to_usage_rows(batch_3),
    )

    # Reference: fresh all-baseline run of batches 1, 2, 3.
    all_base_payload = tmp_path / "all_baseline.json"
    all_base_payload.write_text(
        json.dumps(
            {
                "db_path": str(baseline_db),
                "cards": cards_spec,
                "batches": [
                    {"source": "codex_local", "rows": batch_1},
                    {"source": "claude_local", "rows": batch_2},
                    {"source": "codex_local", "rows": batch_3},
                ],
            }
        ),
        encoding="utf-8",
    )
    res_ref = subprocess.run(
        [str(baseline_python), str(script_file), str(all_base_payload)],
        cwd=str(baseline_repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ref.returncode == 0, (
        f"All-baseline reference run failed (rc={res_ref.returncode}):\nSTDOUT:\n{res_ref.stdout}\nSTDERR:\n{res_ref.stderr}"
    )

    # Verify invariants on mixed_db.
    with db.connect_readonly(mixed_db) as conn:
        stale = conn.execute(
            """
            SELECT count(*) FROM pricing_gap_events p
            WHERE EXISTS (SELECT 1 FROM usage_events u WHERE u.raw_id = p.raw_id)
            """
        ).fetchone()[0]
        assert stale == 0, f"Found {stale} pricing_gap_events whose raw_id is already in usage_events"

        expected_summary = [
            tuple(r)
            for r in conn.execute(
                """
                SELECT model_key, source,
                       MIN(occurred_at) AS first_seen_at,
                       MAX(occurred_at) AS last_seen_at,
                       COUNT(*) AS occurrences,
                       MIN(raw_id) AS sample_raw_id
                FROM pricing_gap_events
                GROUP BY model_key
                ORDER BY model_key
                """
            ).fetchall()
        ]
        actual_summary = [
            tuple(r)
            for r in conn.execute(
                """
                SELECT model_key, source, first_seen_at, last_seen_at, occurrences, sample_raw_id
                FROM pricing_gaps
                ORDER BY model_key
                """
            ).fetchall()
        ]
        assert actual_summary == expected_summary

    # Verify full table equality with fresh all-baseline run.
    reference = _snapshot_tables(baseline_db)
    for table in ("usage_events", "unpriced_usage_events"):
        for row in reference[table]:
            row["credit_usage"] = None
    assert _snapshot_tables(mixed_db) == reference
