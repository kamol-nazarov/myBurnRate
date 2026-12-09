"""Synthetic unit and integration tests for v0.6.23 harness & model coverage.

Covers:
  1. T3 Code Antigravity ACP protobuf conversation SQLite reader + dedup vs IDE RPC
  2. GitHub Copilot CLI per-call session.usage_record ingest + totalNanoAiu valuation
  3. Qoder token-bearing + zero-token credit-only rows, streaming dedup, billable vs list value
  4. OpenCode v2 (session_v2 + session_message without legacy session), subagents, OpenRouter reasoning
  5. MiniMax Agent runtime-state.sqlite ingest + session project join
  6. All 15 active models pricing resolution & valuation across harnesses
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from spend_app import aggregate, native_usage
from spend_app.adapters import (
    antigravity_local,
    copilot_local,
    minimax_local,
    opencode_granular,
    opencode_schema,
    qoder_local,
)
from spend_app.config import Settings
from spend_app.db import connect, initialize
from spend_app.pricing import PricingEngine

ROOT = Path(__file__).resolve().parents[1]
PRICING = PricingEngine.load(ROOT / "pricing")


def _settings(db_path: Path) -> Settings:
    return Settings(
        database_path=db_path,
        pricing_path=ROOT / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40000,
        logs_path=db_path.parent / "logs",
    )


# ---------------------------------------------------------------------------
# Protobuf encoder helpers for synthetic T3 Code Antigravity ACP fixtures
# ---------------------------------------------------------------------------


def _pb_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        chunk = val & 0x7F
        val >>= 7
        if val:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            break
    return bytes(out)


def _pb_field_int(num: int, val: int) -> bytes:
    return _pb_varint((num << 3) | 0) + _pb_varint(val)


def _pb_field_bytes(num: int, payload: bytes) -> bytes:
    return _pb_varint((num << 3) | 2) + _pb_varint(len(payload)) + payload


def _pb_field_str(num: int, text: str) -> bytes:
    return _pb_field_bytes(num, text.encode("utf-8"))


def _pb_ts(seconds: int, nanos: int = 0) -> bytes:
    return _pb_field_int(1, seconds) + (_pb_field_int(2, nanos) if nanos else b"")


def _make_t3_acp_db(
    db_path: Path,
    *,
    cascade_id: str,
    workspace_uri: str,
    entries: list[tuple[str, str, int, int, int, int, int]],
) -> None:
    """Create a synthetic T3 Code Antigravity ACP conversation DB.

    entries: list of (response_id, model, fresh_in, cache_read, thinking, visible, step_ts_sec)
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE trajectory_meta (
            trajectory_id TEXT,
            cascade_id TEXT,
            trajectory_type INTEGER,
            source INTEGER
        );
        CREATE TABLE trajectory_metadata_blob (id TEXT PRIMARY KEY, data BLOB);
        CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB, size INTEGER);
        CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, metadata BLOB);
        """
    )
    con.execute(
        "INSERT INTO trajectory_meta VALUES (?, ?, 1, 2)",
        ("traj-" + cascade_id, cascade_id),
    )
    ws_blob = _pb_field_bytes(1, _pb_field_str(1, workspace_uri)) + _pb_field_bytes(2, _pb_ts(1796830000))
    con.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (ws_blob,))

    for idx, (rid, model, fresh_in, cache_read, thinking, visible, step_ts) in enumerate(entries):
        total_out = thinking + visible
        f4 = (
            _pb_field_int(2, fresh_in)
            + _pb_field_int(3, total_out)
            + _pb_field_int(5, cache_read)
            + _pb_field_str(7, rid)
            + _pb_field_int(9, thinking)
            + _pb_field_int(10, visible)
        )
        kv_cascade = _pb_field_str(1, "cascade_id") + _pb_field_str(2, cascade_id)
        f1 = (
            _pb_field_bytes(4, f4)
            + _pb_field_str(19, model)
            + _pb_field_bytes(20, kv_cascade)
        )
        blob = _pb_field_bytes(1, f1)
        con.execute("INSERT INTO gen_metadata VALUES (?, ?, ?)", (idx, blob, len(blob)))
        step_meta = _pb_field_bytes(7, _pb_ts(step_ts)) + _pb_field_bytes(9, _pb_field_str(7, rid))
        con.execute("INSERT INTO steps VALUES (?, 1, 2, ?)", (idx, step_meta))

    con.commit()
    con.close()


# ---------------------------------------------------------------------------
# 1. T3 Code — Antigravity ACP
# ---------------------------------------------------------------------------


def test_antigravity_t3_acp_ingests_protobuf_db_without_ide_running(tmp_path: Path, monkeypatch) -> None:
    antigravity_local.reset_state()
    db_path = tmp_path / "spend.db"
    initialize(db_path)

    acp_dir = tmp_path / ".t3" / "userdata" / "providers" / "antigravity" / "acct1" / "antigravity-acp" / "conversations"
    acp_db = acp_dir / "conv-neon.db"
    ts_sec = int(datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC).timestamp())
    _make_t3_acp_db(
        acp_db,
        cascade_id="cascade-abc",
        workspace_uri="file:///C:/synthetic-workspace/gemini-4-neon__T4",
        entries=[
            ("resp-1", "gemini-4-neon", 10_000, 50_000, 1_200, 800, ts_sec),
            ("resp-2", "gemini-4-hydrogen", 5_000, 20_000, 300, 700, ts_sec + 30),
        ],
    )

    # Antigravity Desktop IDE is NOT running -> RPC raises RuntimeError, yet ACP still ingests.
    monkeypatch.setattr(
        antigravity_local,
        "_antigravity_local_connection",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("IDE not running")),
    )
    acp_glob = str(acp_dir / "*.db")
    res = antigravity_local.ingest(database_path=db_path, pricing=PRICING, acp_glob=acp_glob)
    assert res["status"] == "success"
    assert res["eventsWritten"] == 2
    assert res["unpricedEventsWritten"] == 0
    assert res["quarantined"] == 0
    assert res["acpFilesSeen"] == 1

    with connect(db_path) as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM usage_events ORDER BY occurred_at")]
    assert len(rows) == 2
    r1, r2 = rows
    assert r1["source"] == "antigravity_local"
    assert r1["tool_key"] == "antigravity"
    assert r1["model_key"] == "antigravity:gemini-4-neon"
    assert r1["project"] == "gemini-4-neon__T4"
    assert r1["input_tokens"] == 60_000
    assert r1["cached_input_tokens"] == 50_000
    assert r1["output_tokens"] == 2_000
    assert r1["reasoning_tokens"] == 1_200
    assert r1["raw_id"].startswith("antigravity-acp:")
    assert r2["model_key"] == "antigravity:gemini-4-hydrogen"
    assert r2["input_tokens"] == 25_000
    assert r2["output_tokens"] == 1_000

    # Verify non-collision with IDE RPC raw_id for same responseId.
    ide_rows = antigravity_local.parse_trajectory(
        {
            "cascadeId": "cascade-abc",
            "steps": [{"metadata": {"completedAt": "2026-12-09T10:00:00Z"}}],
            "generatorMetadata": [
                {
                    "stepIndices": [0],
                    "chatModel": {
                        "responseModel": "gemini-4-neon",
                        "usage": {
                            "responseId": "resp-1",
                            "inputTokens": 10_000,
                            "cacheReadTokens": 50_000,
                            "outputTokens": 2_000,
                        },
                    },
                }
            ],
        }
    )
    assert ide_rows[0].raw_id != r1["raw_id"]
    assert ide_rows[0].raw_id.startswith("antigravity-local:")

    # Second pass skips unchanged ACP DB cleanly.
    res2 = antigravity_local.ingest(database_path=db_path, pricing=PRICING, acp_glob=acp_glob)
    assert res2["status"] == "success"
    assert res2["eventsWritten"] == 0
    assert res2["acpFilesSkippedUnchanged"] == 1
    assert res2["eventsSeen"] == 2


# ---------------------------------------------------------------------------
# 2. GitHub Copilot CLI
# ---------------------------------------------------------------------------


def test_copilot_cli_ingests_per_call_usage_and_ignores_shutdown(tmp_path: Path) -> None:
    copilot_local.reset_file_cache()
    db_path = tmp_path / "spend.db"
    initialize(db_path)

    sess_dir = tmp_path / ".copilot" / "session-state" / "sess-uuid-1"
    sess_dir.mkdir(parents=True)
    events_file = sess_dir / "events.jsonl"
    lines = [
        {
            "type": "session.start",
            "timestamp": "2026-12-09T04:00:00.000Z",
            "data": {
                "sessionId": "sess-uuid-1",
                "startTime": "2026-12-09T04:00:00.000Z",
                "context": {"cwd": "C:/Dev/my-repo", "gitRoot": "C:/Dev/my-repo"},
            },
        },
        {
            "type": "session.usage_record",
            "id": "ev-1",
            "timestamp": "2026-12-09T04:01:00.000Z",
            "data": {
                "usage": {
                    "model": "mai-code-2-flash",
                    "modelDisplayName": "MAI-Code-2-Flash",
                    "inputTokens": 20_000,
                    "cacheReadTokens": 80_000,
                    "outputTokens": 1_000,
                    "reasoningTokens": 250,
                    "accounting": {
                        "sourceSessionId": "sess-uuid-1",
                        "sequence": 1,
                        "usageId": "u-1",
                    },
                    "copilotUsage": {
                        "totalNanoAiu": 165_000_000,  # $0.00165
                        "tokenDetails": [
                            {"tokenType": "input", "tokenCount": 20_000, "batchSize": 1_000_000, "costPerBatch": 5_000_000_000},
                            {"tokenType": "cache_read", "tokenCount": 80_000, "batchSize": 1_000_000, "costPerBatch": 500_000_000},
                            {"tokenType": "output", "tokenCount": 1_000, "batchSize": 1_000_000, "costPerBatch": 25_000_000_000},
                        ],
                    },
                }
            },
        },
        # Duplicate sequence must be deduplicated cleanly.
        {
            "type": "session.usage_record",
            "id": "ev-1-dup",
            "timestamp": "2026-12-09T04:01:00.000Z",
            "data": {
                "usage": {
                    "model": "mai-code-2-flash",
                    "accounting": {"sourceSessionId": "sess-uuid-1", "sequence": 1, "usageId": "u-1"},
                    "copilotUsage": {
                        "totalNanoAiu": 165_000_000,
                        "tokenDetails": [{"tokenType": "input", "tokenCount": 20_000}],
                    },
                }
            },
        },
        # session.shutdown summary must be ignored so nothing is double-counted.
        {
            "type": "session.shutdown",
            "timestamp": "2026-12-09T04:05:00.000Z",
            "data": {"accountingSnapshot": {"totalNanoAiu": 165_000_000}},
        },
    ]
    events_file.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    res = copilot_local.ingest(
        database_path=db_path,
        pricing=PRICING,
        session_glob=str(tmp_path / ".copilot" / "session-state" / "**" / "events.jsonl"),
    )
    assert res["status"] == "success"
    assert res["eventsWritten"] == 1
    assert res["unpricedEventsWritten"] == 0
    assert res["quarantined"] == 0
    assert res["duplicatesRemoved"] == 1

    with connect(db_path) as con:
        row = dict(con.execute("SELECT * FROM usage_events").fetchone())
    assert row["source"] == "copilot_local"
    assert row["tool_key"] == "copilot"
    assert row["model_key"] == "copilot:mai-code-2-flash"
    assert row["project"] == "my-repo"
    assert row["input_tokens"] == 100_000
    assert row["cached_input_tokens"] == 80_000
    assert row["output_tokens"] == 1_000
    assert row["reasoning_tokens"] == 250
    assert row["cost_usd"] == pytest.approx(0.00165)
    assert row["computed_cost_usd"] == pytest.approx(0.00165)

    now = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    report = native_usage.usage_report(_settings(db_path), PRICING, now=now, period="all")
    assert report["total"]["events"] == 1
    assert report["total"]["valueUsd"] == pytest.approx(0.00165)


# ---------------------------------------------------------------------------
# 3. Qoder CLI / Desktop (credit-only + token-bearing + dedup + provenance)
# ---------------------------------------------------------------------------


def test_qoder_credit_only_and_token_bearing_rows_and_dedup(tmp_path: Path) -> None:
    qoder_local.reset_file_cache()
    db_path = tmp_path / "spend.db"
    initialize(db_path)

    proj_dir = tmp_path / ".qoder" / "projects" / "C--Dev-demo"
    proj_dir.mkdir(parents=True)
    log_file = proj_dir / "q-sess-1.jsonl"
    lines = [
        # Streaming chunk 1 (lower credits) + chunk 2 (final credits) with same request_id -> deduplicated!
        {
            "type": "assistant",
            "sessionId": "q-sess-1",
            "cwd": "C:/Dev/demo",
            "timestamp": "2026-12-09T06:00:00.000Z",
            "uuid": "u-1a",
            "message": {
                "id": "m-1",
                "model": "qmodel_latest",
                "usage": {
                    "input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 0,
                    "request_id": "req-1",
                    "credits": 0.5,
                    "original_credits": 0.5,
                    "billable": True,
                },
            },
        },
        {
            "type": "assistant",
            "sessionId": "q-sess-1",
            "cwd": "C:/Dev/demo",
            "timestamp": "2026-12-09T06:00:01.000Z",
            "uuid": "u-1b",
            "message": {
                "id": "m-1",
                "model": "qmodel_latest",
                "usage": {
                    "input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 0,
                    "request_id": "req-1",
                    "credits": 1.5,
                    "original_credits": 1.5,
                    "billable": True,
                },
            },
        },
        # Free promo mmodel_latest (billable=False, original_credits=1.5 -> list value $0.02, billed $0)
        {
            "type": "assistant",
            "sessionId": "q-sess-1",
            "cwd": "C:/Dev/demo",
            "timestamp": "2026-12-09T06:01:00.000Z",
            "uuid": "u-2",
            "message": {
                "id": "m-2",
                "model": "mmodel_latest",
                "usage": {
                    "input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 0,
                    "request_id": "req-2",
                    "credits": 1.5,
                    "original_credits": 1.5,
                    "billable": False,
                },
            },
        },
        # Discounted mmodel_latest (billable=True, credits=1.2, original_credits=1.5)
        {
            "type": "assistant",
            "sessionId": "q-sess-1",
            "cwd": "C:/Dev/demo",
            "timestamp": "2026-12-09T06:02:00.000Z",
            "uuid": "u-3",
            "message": {
                "id": "m-3",
                "model": "xmodel",
                "usage": {
                    "input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 0,
                    "request_id": "req-3",
                    "credits": 0.75,
                    "original_credits": 0.75,
                    "billable": True,
                },
            },
        },
        # Token-bearing Qoder call
        {
            "type": "assistant",
            "sessionId": "q-sess-1",
            "cwd": "C:/Dev/demo",
            "timestamp": "2026-12-09T06:03:00.000Z",
            "uuid": "u-4",
            "message": {
                "id": "m-4",
                "model": "qmodel_latest",
                "usage": {
                    "input_tokens": 10_000,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 20_000,
                    "output_tokens": 1_000,
                    "request_id": "req-4",
                    "credits": 0,
                    "original_credits": 0,
                    "billable": True,
                },
            },
        },
    ]
    log_file.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    # Verify CreditProvenance distinction directly
    promo_prov = qoder_local.credit_provenance({"billable": False, "credits": 1.5, "original_credits": 1.5})
    assert promo_prov.billed_credits == Decimal(0)
    assert promo_prov.list_credits == Decimal("1.5")
    assert promo_prov.billed_value_usd == Decimal(0)
    assert promo_prov.list_value_usd == Decimal("0.02")

    disc_prov = qoder_local.credit_provenance({"billable": True, "credits": 1.2, "original_credits": 1.5})
    assert disc_prov.billed_value_usd == Decimal("0.016")
    assert disc_prov.list_value_usd == Decimal("0.02")

    res = qoder_local.ingest(
        database_path=db_path,
        pricing=PRICING,
        session_glob=str(tmp_path / ".qoder" / "projects" / "**" / "*.jsonl"),
    )
    assert res["status"] == "success"
    assert res["eventsWritten"] == 4
    assert res["unpricedEventsWritten"] == 0
    assert res["quarantined"] == 0
    assert res["duplicatesRemoved"] == 1

    with connect(db_path) as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM usage_events ORDER BY occurred_at")]
    assert [r["model_key"] for r in rows] == [
        "qoder:qwen4-max",
        "qoder:minimax-m4",
        "qoder:mimo-v2.6-pro",
        "qoder:qwen4-max",
    ]
    assert rows[0]["cost_usd"] == pytest.approx(0.02)
    assert rows[1]["cost_usd"] == pytest.approx(0.02)
    assert rows[2]["cost_usd"] == pytest.approx(0.01)
    assert rows[3]["cost_usd"] is None
    assert rows[3]["input_tokens"] == 30_000
    assert rows[3]["cached_input_tokens"] == 20_000
    assert rows[3]["output_tokens"] == 1_000
    assert all(r["is_exact"] == 0 for r in rows)

    now = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    expected_token_cost = float(
        PRICING.compute(
            model_key="qoder:qwen4-max",
            occurred_at=datetime(2026, 12, 9, 6, 3, 0, tzinfo=UTC),
            input_tokens=30_000,
            cached_input_tokens=20_000,
            cache_write_tokens=0,
            output_tokens=1_000,
        )
    )
    expected_total = 0.02 + 0.02 + 0.01 + expected_token_cost
    summary = aggregate.aggregate_summary(
        database_path=db_path,
        pricing=PRICING,
        window_key="all",
        tool="qoder",
        timezone="UTC",
        cache_threshold=0.75,
        now=now,
    )
    assert summary["totals"]["trackedValue"] == pytest.approx(expected_total, rel=1e-6)
    report = native_usage.usage_report(_settings(db_path), PRICING, now=now, period="all")
    assert report["total"]["valueUsd"] == pytest.approx(expected_total, rel=1e-6)


# ---------------------------------------------------------------------------
# 4. OpenCode v2 (session_v2 + subagents + no legacy session) & OpenRouter reasoning
# ---------------------------------------------------------------------------


def test_opencode_v2_only_db_joins_session_v2_and_adds_openrouter_reasoning(tmp_path: Path) -> None:
    src_db = tmp_path / "opencode.db"
    con = sqlite3.connect(src_db)
    con.executescript(
        """
        CREATE TABLE session_v2 (
            id TEXT PRIMARY KEY,
            parent_id TEXT,
            directory TEXT,
            path TEXT
        );
        CREATE TABLE session_message (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            type TEXT NOT NULL,
            time_updated INTEGER,
            data TEXT NOT NULL
        );
        """
    )
    con.execute("INSERT INTO session_v2 VALUES ('ses-parent', NULL, 'C:/Dev/bench-repo', NULL)")
    con.execute("INSERT INTO session_v2 VALUES ('ses-sub', 'ses-parent', '', NULL)")

    ts_ms = int(datetime(2026, 12, 9, 15, 30, 0, tzinfo=UTC).timestamp() * 1000)
    msg_parent = {
        "model": {"providerID": "openrouter", "id": "qwen/qwen4-35b-a3b"},
        "time": {"created": ts_ms - 1000, "completed": ts_ms},
        "tokens": {
            "input": 10_000,
            "output": 400,
            "reasoning": 600,
            "cache": {"read": 20_000, "write": 0},
        },
        "cost": 0.000408,
    }
    msg_sub = {
        "model": {"providerID": "openrouter", "id": "xiaomi/mimo-v2.6-flash"},
        "time": {"created": ts_ms + 1000, "completed": ts_ms + 2000},
        "tokens": {
            "input": 5_000,
            "output": 100,
            "reasoning": 200,
            "cache": {"read": 10_000, "write": 0},
        },
        "cost": 0.000812,
    }
    con.execute("INSERT INTO session_message VALUES ('m1', 'ses-parent', 'assistant', ?, ?)", (ts_ms, json.dumps(msg_parent)))
    con.execute("INSERT INTO session_message VALUES ('m2', 'ses-sub', 'assistant', ?, ?)", (ts_ms + 2000, json.dumps(msg_sub)))
    con.commit()
    con.close()

    assert "openrouter" in opencode_schema.SEPARATE_REASONING_PROVIDERS

    spend_db = tmp_path / "spend.db"
    initialize(spend_db)
    res = opencode_granular.ingest(database_path=spend_db, pricing=PRICING, source_database=src_db)
    assert res["status"] == "success"
    assert res["formats"] == ["v2"]
    assert res["eventsWritten"] == 2
    assert res["unpricedEventsWritten"] == 0

    with connect(spend_db) as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM usage_events ORDER BY occurred_at")]
    assert len(rows) == 2
    # Both main session and subagent inherit project from session_v2 (via parent_id walk).
    assert rows[0]["project"] == "bench-repo"
    assert rows[1]["project"] == "bench-repo"
    assert rows[0]["session_id"] == "ses-parent"
    assert rows[1]["session_id"] == "ses-sub"
    # Reasoning tokens added to output for OpenRouter while preserved in reasoning_tokens.
    assert rows[0]["output_tokens"] == 1_000
    assert rows[0]["reasoning_tokens"] == 600
    assert rows[1]["output_tokens"] == 300
    assert rows[1]["reasoning_tokens"] == 200


# ---------------------------------------------------------------------------
# 5. MiniMax Agent
# ---------------------------------------------------------------------------


def test_minimax_agent_ingests_runtime_sqlite_and_prices_m4_and_m31_flash(tmp_path: Path) -> None:
    src_db = tmp_path / ".minimax" / "v2" / "sqlite" / "runtime-state.sqlite"
    src_db.parent.mkdir(parents=True)
    con = sqlite3.connect(src_db)
    con.executescript(
        """
        CREATE TABLE local_runtime_sessions (
            session_id TEXT PRIMARY KEY,
            workspace_dir TEXT,
            project_workspace_dir TEXT
        );
        CREATE TABLE local_runtime_token_usage (
            id TEXT PRIMARY KEY,
            session_id TEXT,
            model TEXT,
            ts INTEGER,
            input_tokens INTEGER,
            output_tokens INTEGER,
            reasoning_tokens INTEGER,
            cache_read_tokens INTEGER,
            cache_write_tokens INTEGER,
            cost_usd REAL,
            raw TEXT
        );
        """
    )
    con.execute("INSERT INTO local_runtime_sessions VALUES ('mm-s1', 'C:/Users/u', 'C:/Dev/minimax-proj')")
    ts1 = int(datetime(2026, 12, 9, 2, 10, 0, tzinfo=UTC).timestamp() * 1000)
    ts2 = int(datetime(2026, 12, 8, 3, 46, 0, tzinfo=UTC).timestamp() * 1000)
    con.execute(
        "INSERT INTO local_runtime_token_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("row-m4", "mm-s1", "minimax/MiniMax-M4", ts1, 10_000, 2_000, 0, 100_000, 0, 0.0, '{"totalTokens":112000}'),
    )
    con.execute(
        "INSERT INTO local_runtime_token_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("row-m31", "mm-s1", "minimax/MiniMax-M3.1-Flash", ts2, 5_000, 1_000, 0, 20_000, 0, 0.0, '{"totalTokens":26000}'),
    )
    con.commit()
    con.close()

    spend_db = tmp_path / "spend.db"
    initialize(spend_db)
    res = minimax_local.ingest(database_path=spend_db, pricing=PRICING, source_database=src_db)
    assert res["status"] == "success"
    assert res["eventsWritten"] == 2
    assert res["unpricedEventsWritten"] == 0
    assert res["quarantined"] == 0

    with connect(spend_db) as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM usage_events ORDER BY occurred_at")]
    assert len(rows) == 2
    assert rows[0]["model_key"] == "minimax:minimax-m3.1-flash"
    assert rows[0]["project"] == "minimax-proj"
    assert rows[0]["input_tokens"] == 25_000
    assert rows[0]["cached_input_tokens"] == 20_000
    assert rows[0]["cost_usd"] is None

    assert rows[1]["model_key"] == "minimax:minimax-m4"
    assert rows[1]["input_tokens"] == 110_000
    assert rows[1]["cached_input_tokens"] == 100_000
    assert rows[1]["output_tokens"] == 2_000
    # 10k * 0.80/M + 100k * 0.05/M + 2k * 3.10/M = 0.008 + 0.005 + 0.0062 = $0.0192
    assert rows[1]["computed_cost_usd"] == pytest.approx(0.0192)

    # Re-ingest hits unchanged cache cleanly.
    res2 = minimax_local.ingest(database_path=spend_db, pricing=PRICING, source_database=src_db)
    assert res2["status"] == "success"
    assert res2.get("unchanged") is True


# ---------------------------------------------------------------------------
# 6. All 15 actively used models resolve & price cleanly across harnesses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model_key,expected_usd",
    [
        # 4 newly added cards
        ("muse:muse-ember-1.1", Decimal("0.0422")),  # 100k fresh*0.07 + 100k cached*0.002 + 100k out*0.35
        ("openrouter:qwen/qwen4-35b-a3b", Decimal("0.01692")),  # 100k*0.024 + 100k*0.0012 + 100k*0.144
        ("opencode:qwen/qwen4-35b-a3b", Decimal("0.01692")),
        ("openrouter:minimax/minimax-m4", Decimal("0.395")),  # 100k*0.80 + 100k*0.05 + 100k*3.10
        ("minimax:minimax-m4", Decimal("0.395")),
        ("qoder:minimax-m4", Decimal("0.395")),
        ("copilot:mai-code-2-flash", Decimal("0.0305")),  # 100k*0.05 + 100k*0.005 + 100k*0.25
        ("mai-code-2-flash", Decimal("0.0305")),
        # Other 11 active models + cross-harness aliases
        ("gpt-6.2-astra", None),
        ("gpt-6.1-terra", None),
        ("claude-opus-5-5", None),
        ("claude-haiku-5-5", None),
        ("gemini-4-neon", None),
        ("antigravity:gemini-4-neon", None),
        ("gemini-4-hydrogen", None),
        ("antigravity:gemini-4-hydrogen", None),
        ("openrouter:deepseek/deepseek-v4.1-flash-1017", None),
        ("opencode:deepseek/deepseek-v4.1-flash-1017", None),
        ("zcode:glm-5.4", None),
        ("opencode:glm-5.4", None),
        ("opencode-go:glm-5.4", None),
        ("openrouter:z-ai/glm-5.4", None),
        ("openrouter:xiaomi/mimo-v2.6-pro", None),
        ("qoder:mimo-v2.6-pro", None),
        ("openrouter:xiaomi/mimo-v2.6-flash", None),
        ("opencode:xiaomi/mimo-v2.6-flash", None),
        ("openrouter:qwen/qwen4-max", None),
        ("qoder:qwen4-max", None),
    ],
)
def test_all_15_active_models_resolve_cleanly(model_key: str, expected_usd: Decimal | None) -> None:
    when = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    cost = PRICING.compute(
        model_key=model_key,
        occurred_at=when,
        input_tokens=200_000,
        cached_input_tokens=100_000,
        cache_write_tokens=0,
        output_tokens=100_000,
    )
    assert cost >= 0
    if expected_usd is not None:
        assert cost == expected_usd
