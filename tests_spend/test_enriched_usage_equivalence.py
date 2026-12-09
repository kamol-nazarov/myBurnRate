"""Equivalence tests for spend_app.aggregate._enriched_usage and callers."""

from __future__ import annotations

import json
import os
import random
import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spend_app import aggregate
from spend_app.db import (
    UnpricedUsageEvent,
    UsageEvent,
    connect,
    connect_readonly,
    initialize,
    upsert_quota,
    upsert_unpriced_event,
    upsert_usage_event,
)
from spend_app.organization import organization_scope, scoped_raw_id
from spend_app.pricing import PricingEngine
from spend_app.timeutil import epoch_micros, iso_utc

ROOT = Path(__file__).resolve().parents[1]
# A checkout of 7c90b0d (the milestone baseline): BURNRATE_BASELINE_ROOT, or a sibling worktree
# named simplify-baseline. Without one, the whole-endpoint comparison is skipped, never run
# against the current code by mistake.
BASELINE_ROOT = Path(os.environ.get("BURNRATE_BASELINE_ROOT") or ROOT.parent / "simplify-baseline")
requires_baseline = pytest.mark.skipif(
    not (BASELINE_ROOT / "spend_app" / "aggregate.py").is_file(),
    reason="needs a 7c90b0d checkout; set BURNRATE_BASELINE_ROOT",
)

BASE_TIME = datetime(2026, 11, 10, 0, 0, 0, tzinfo=UTC)
TOOLS = ("codex", "claude-code", "opencode", "grok", "antigravity")
MODELS_BY_TOOL = {
    "codex": ("gpt-5.6-sol", "gpt-5.6-terra", "unpriced-codex-model"),
    "claude-code": ("claude-sonnet-4-6", "claude-opus-5-5", "unpriced-claude-model"),
    "opencode": ("opencode:glm-5.4", "opencode:glm-5.3-flash"),
    "grok": ("supergrok:grok-4.7", "supergrok:grok-4.6"),
    "antigravity": ("antigravity:gemini-3.8-flash", "antigravity:gemini-3.8-flash-high"),
}
SOURCE_BY_TOOL = {
    "codex": "codex_local",
    "claude-code": "claude_local",
    "opencode": "opencode_local",
    "grok": "grok_local",
    "antigravity": "antigravity_local",
}
MACHINES = ("local", "ws-a", "laptop-b")


def _one_read(
    connection,
    pricing: PricingEngine,
    start: datetime,
    end: datetime,
    tool: str = "all",
    machine: str = "all",
) -> tuple[list[dict], list[dict]]:
    events, staged = aggregate._load_usage_events(connection, start, end, tool, machine)
    return aggregate._enrich(events, pricing), aggregate._enrich(staged, pricing)


def _make_raw_id(machine: str, base_id: str) -> str:
    return base_id if machine == "local" else f"m:{machine}:{base_id}"


def _insert_priced_row(
    conn: sqlite3.Connection,
    *,
    raw_id: str,
    tool_key: str,
    model_key: str,
    occurred_at: str,
    occurred_epoch_us: int | None,
    input_tokens: int = 1200,
    cached_input_tokens: int = 300,
    cache_write_tokens: int = 0,
    output_tokens: int = 150,
    cost_usd: float | None = None,
    computed_cost_usd: float = 0.01,
    is_exact: int = 0,
    session_id: str | None = "sess-1",
    project: str | None = "proj-alpha",
    source: str | None = None,
    organization_scope_val: str | None = None,
    ingested_at: str | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO usage_events(
            source, tool_key, model_key, occurred_at, session_id, project,
            input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
            output_tokens, reasoning_tokens, cost_usd, computed_cost_usd, is_exact,
            organization_scope, occurred_epoch_us, raw_id, ingested_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source or SOURCE_BY_TOOL.get(tool_key, "codex_local"),
            tool_key,
            model_key,
            occurred_at,
            session_id,
            project,
            input_tokens,
            cached_input_tokens,
            cache_write_tokens,
            0,
            output_tokens,
            None,
            cost_usd,
            computed_cost_usd,
            is_exact,
            organization_scope_val,
            occurred_epoch_us,
            raw_id,
            ingested_at or occurred_at,
        ),
    )
    return int(cur.lastrowid)


def _insert_unpriced_row(
    conn: sqlite3.Connection,
    *,
    raw_id: str,
    tool_key: str,
    model_key: str,
    occurred_at: str,
    occurred_epoch_us: int | None,
    input_tokens: int = 800,
    cached_input_tokens: int = 100,
    cache_write_tokens: int = 0,
    output_tokens: int = 90,
    unclassified_tokens: int = 0,
    telemetry_complete: int = 1,
    cost_usd: float | None = None,
    session_id: str | None = "sess-u",
    project: str | None = "proj-beta",
    source: str | None = None,
    organization_scope_val: str | None = None,
    ingested_at: str | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO unpriced_usage_events(
            source, tool_key, model_key, occurred_at, session_id, project,
            input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
            output_tokens, reasoning_tokens, unclassified_tokens, telemetry_complete,
            cost_usd, organization_scope, occurred_epoch_us, raw_id, ingested_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source or SOURCE_BY_TOOL.get(tool_key, "codex_local"),
            tool_key,
            model_key,
            occurred_at,
            session_id,
            project,
            input_tokens,
            cached_input_tokens,
            cache_write_tokens,
            0,
            output_tokens,
            None,
            unclassified_tokens,
            telemetry_complete,
            cost_usd,
            organization_scope_val,
            occurred_epoch_us,
            raw_id,
            ingested_at or occurred_at,
        ),
    )
    return int(cur.lastrowid)


def _seed_three_day_db(db_path: Path) -> None:
    initialize(db_path)
    with connect(db_path) as conn:
        # Hour boundary rows (-1 us, exact, +1 us) across several hours over 3 days.
        for idx, hour_offset in enumerate((0, 1, 5, 12, 23, 24, 36, 47, 48, 60, 71)):
            hour_dt = BASE_TIME + timedelta(hours=hour_offset)
            tool = TOOLS[idx % len(TOOLS)]
            model = MODELS_BY_TOOL[tool][0]
            machine = MACHINES[idx % len(MACHINES)]
            for delta_label, delta in (
                ("minus1", timedelta(microseconds=-1)),
                ("exact", timedelta(0)),
                ("plus1", timedelta(microseconds=1)),
            ):
                when = hour_dt + delta
                raw_id = _make_raw_id(machine, f"hb-{hour_offset}-{delta_label}")
                _insert_priced_row(
                    conn,
                    raw_id=raw_id,
                    tool_key=tool,
                    model_key=model,
                    occurred_at=iso_utc(when),
                    occurred_epoch_us=epoch_micros(when),
                    input_tokens=1000 + idx * 50,
                    cached_input_tokens=200 + idx * 10,
                    cache_write_tokens=30 if tool == "claude-code" else 0,
                    output_tokens=120 + idx * 5,
                    cost_usd=0.05 if tool == "opencode" else None,
                    is_exact=1 if tool in {"codex", "claude-code"} else 0,
                    session_id=f"sess-hb-{hour_offset}",
                    project=f"proj-{idx % 4}",
                )
            # Also place an unpriced row on exact hour and +1us at even offsets.
            if idx % 2 == 0:
                u_when = hour_dt
                _insert_unpriced_row(
                    conn,
                    raw_id=_make_raw_id(machine, f"uhb-{hour_offset}"),
                    tool_key=tool,
                    model_key=f"unpriced-{tool}",
                    occurred_at=iso_utc(u_when),
                    occurred_epoch_us=epoch_micros(u_when),
                    unclassified_tokens=40 if idx % 4 == 0 else 0,
                    telemetry_complete=0 if idx % 4 == 2 else 1,
                    cost_usd=0.02 if idx % 4 == 0 else None,
                    session_id=f"sess-uhb-{hour_offset}",
                    project=f"proj-{idx % 3}",
                )

        # Mid-hour rows spanning ~3 days across tools, models, and machines.
        for i in range(40):
            when = BASE_TIME + timedelta(minutes=i * 107 + 17, microseconds=i * 333)
            tool = TOOLS[i % len(TOOLS)]
            model = MODELS_BY_TOOL[tool][i % len(MODELS_BY_TOOL[tool])]
            machine = MACHINES[(i + 1) % len(MACHINES)]
            raw_id = _make_raw_id(machine, f"mid-{i}")
            if i % 3 == 0:
                _insert_unpriced_row(
                    conn,
                    raw_id=raw_id,
                    tool_key=tool,
                    model_key=model,
                    occurred_at=iso_utc(when),
                    occurred_epoch_us=epoch_micros(when),
                    input_tokens=500 + i * 25,
                    cached_input_tokens=100 + i * 5,
                    output_tokens=70 + i * 3,
                    cost_usd=0.03 if i % 6 == 0 else None,
                    session_id=f"sess-mid-{i % 7}",
                    project=f"proj-{i % 5}" if i % 7 != 0 else None,
                )
            else:
                _insert_priced_row(
                    conn,
                    raw_id=raw_id,
                    tool_key=tool,
                    model_key=model,
                    occurred_at=iso_utc(when),
                    occurred_epoch_us=epoch_micros(when),
                    input_tokens=1100 + i * 30,
                    cached_input_tokens=300 + i * 10,
                    output_tokens=150 + i * 4,
                    cost_usd=0.07 if tool == "grok" else None,
                    is_exact=1 if tool in {"codex", "claude-code"} else 0,
                    session_id=f"sess-mid-{i % 7}",
                    project=f"proj-{i % 5}" if i % 6 != 0 else None,
                )

        # NULL-epoch rows in both tables (must never appear in epoch windows, must affect stamp).
        _insert_priced_row(
            conn,
            raw_id="null-priced-1",
            tool_key="codex",
            model_key="gpt-5.6-sol",
            occurred_at=iso_utc(BASE_TIME + timedelta(hours=10)),
            occurred_epoch_us=None,
        )
        _insert_unpriced_row(
            conn,
            raw_id="null-unpriced-1",
            tool_key="claude-code",
            model_key="claude-sonnet-4-6",
            occurred_at=iso_utc(BASE_TIME + timedelta(hours=15)),
            occurred_epoch_us=None,
        )

        # One priced and one unpriced row sharing the exact same raw_id (NOT EXISTS path).
        shared_when = BASE_TIME + timedelta(hours=18, minutes=30)
        _insert_priced_row(
            conn,
            raw_id="shared-raw-id-not-exists",
            tool_key="codex",
            model_key="gpt-5.6-sol",
            occurred_at=iso_utc(shared_when),
            occurred_epoch_us=epoch_micros(shared_when),
            input_tokens=2222,
            cached_input_tokens=200,
            output_tokens=222,
            is_exact=1,
        )
        _insert_unpriced_row(
            conn,
            raw_id="shared-raw-id-not-exists",
            tool_key="codex",
            model_key="gpt-5.6-sol",
            occurred_at=iso_utc(shared_when),
            occurred_epoch_us=epoch_micros(shared_when),
            input_tokens=9999,
            cached_input_tokens=0,
            output_tokens=999,
        )


def _sample_window(rng: random.Random, shape: str) -> tuple[datetime, datetime]:
    anchor_hours = (0, 5, 12, 18, 24, 36, 48)
    if shape == "empty":
        h = rng.choice(anchor_hours)
        offset = rng.choice((timedelta(0), timedelta(minutes=17, microseconds=123)))
        pt = BASE_TIME + timedelta(hours=h) + offset
        return pt, pt
    if shape == "sub_hour":
        h = rng.choice((0, 5, 12, 18, 24, 36, 48, 60))
        start_off = rng.choice((timedelta(microseconds=1), timedelta(minutes=10), timedelta(minutes=25)))
        end_off = rng.choice((timedelta(minutes=40), timedelta(minutes=59, seconds=59), timedelta(hours=1) - timedelta(microseconds=1)))
        if end_off <= start_off:
            end_off = start_off + timedelta(minutes=15)
        start = BASE_TIME + timedelta(hours=h) + start_off
        end = BASE_TIME + timedelta(hours=h) + end_off
        return start, end
    if shape == "hour_aligned":
        h = rng.choice((0, 5, 12, 18, 24))
        dur_h = rng.choice((2, 6, 12, 24, 36))
        start = BASE_TIME + timedelta(hours=h)
        return start, start + timedelta(hours=dur_h)
    if shape == "span_2_47h":
        h = rng.choice((0, 5, 12, 18, 24))
        dur_h = rng.choice((3, 8, 16, 25, 42))
        head_off = rng.choice((timedelta(minutes=15), timedelta(seconds=1), timedelta(microseconds=1)))
        tail_off = rng.choice((timedelta(minutes=20), timedelta(minutes=45), timedelta(microseconds=1)))
        start = BASE_TIME + timedelta(hours=h) + head_off
        end = BASE_TIME + timedelta(hours=h + dur_h) + tail_off
        return start, end
    if shape == "exact_48h":
        h = rng.choice((0, 5, 12, 24))
        off = rng.choice((timedelta(0), timedelta(minutes=13, microseconds=7)))
        start = BASE_TIME + timedelta(hours=h) + off
        return start, start + timedelta(hours=48)
    # gt_48h
    h = rng.choice((0, 5, 12))
    extra = rng.choice((timedelta(microseconds=1), timedelta(minutes=30), timedelta(hours=12)))
    start = BASE_TIME + timedelta(hours=h)
    return start, start + timedelta(hours=48) + extra


def _pick_row(conn: sqlite3.Connection, rng: random.Random, table: str, *, with_epoch: bool | None = None):
    where = ""
    if with_epoch is True:
        where = "WHERE occurred_epoch_us IS NOT NULL AND raw_id != 'shared-raw-id-not-exists'"
    elif with_epoch is False:
        where = "WHERE occurred_epoch_us IS NULL"
    else:
        where = "WHERE raw_id != 'shared-raw-id-not-exists'"
    rows = conn.execute(
        f"SELECT id, raw_id, tool_key, model_key, occurred_at, occurred_epoch_us, input_tokens, cached_input_tokens, output_tokens "
        f"FROM {table} {where} ORDER BY id"
    ).fetchall()
    return rng.choice(rows) if rows else None


@pytest.mark.parametrize("seed", [11, 29, 73, 2026])
def test_enriched_usage_random_reads_and_mutations_without_memo_reset(
    tmp_path: Path,
    pricing_engine: PricingEngine,
    seed: int,
) -> None:
    db_path = tmp_path / f"enriched-equiv-{seed}.db"
    _seed_three_day_db(db_path)

    rng = random.Random(seed)
    seq = 0
    window_shapes = ("sub_hour", "hour_aligned", "span_2_47h", "exact_48h", "gt_48h", "empty")
    mutation_kinds = (
        "insert_priced",
        "insert_unpriced",
        "delete_row",
        "update_tokens",
        "update_cost",
        "update_model",
        "move_hour",
        "promote_unpriced",
        "flip_epoch_to_null",
        "flip_null_to_epoch",
    )
    seen_shapes: set[str] = set()
    seen_mutations: set[str] = set()
    # Keep recently queried (start, end, tool, machine) tuples so memo hits and
    # invalidations are exercised heavily without clearing aggregate._MEMO.
    recent_queries: list[tuple[datetime, datetime, str, str]] = []

    with connect(db_path) as conn:
        for step in range(210):
            # Interleave reads (~55%) and mutations (~45%), ensuring we always start
            # with reads to warm the memo before mutations hit cached slices.
            do_read = step < 12 or rng.random() < 0.55

            if do_read:
                if recent_queries and rng.random() < 0.35:
                    start, end, tool, machine = rng.choice(recent_queries)
                else:
                    shape = window_shapes[step % len(window_shapes)] if step < 12 else rng.choice(window_shapes)
                    seen_shapes.add(shape)
                    start, end = _sample_window(rng, shape)
                    tool = rng.choice(("all", *TOOLS))
                    machine = rng.choice(("all", *MACHINES))
                    recent_queries.append((start, end, tool, machine))
                    if len(recent_queries) > 16:
                        recent_queries.pop(0)

                actual = aggregate._enriched_usage(conn, pricing_engine, start, end, tool, machine)
                expected = _one_read(conn, pricing_engine, start, end, tool, machine)
                assert actual == expected, (
                    f"seed={seed} step={step} start={iso_utc(start)} end={iso_utc(end)} "
                    f"tool={tool} machine={machine}: len_actual=({len(actual[0])},{len(actual[1])}) "
                    f"len_expected=({len(expected[0])},{len(expected[1])})"
                )
                continue

            kind = mutation_kinds[step % len(mutation_kinds)] if step < 40 else rng.choice(mutation_kinds)
            applied = False
            if kind == "insert_priced":
                seq += 1
                tool = rng.choice(TOOLS)
                model = rng.choice(MODELS_BY_TOOL[tool])
                machine = rng.choice(MACHINES)
                when = BASE_TIME + timedelta(hours=rng.randint(0, 70), minutes=rng.choice((0, 17, 43)))
                use_null = rng.random() < 0.15
                _insert_priced_row(
                    conn,
                    raw_id=_make_raw_id(machine, f"dyn-p-{seed}-{seq}"),
                    tool_key=tool,
                    model_key=model,
                    occurred_at=iso_utc(when),
                    occurred_epoch_us=None if use_null else epoch_micros(when),
                    input_tokens=rng.randint(100, 4000),
                    cached_input_tokens=rng.randint(0, 100),
                    output_tokens=rng.randint(10, 500),
                )
                applied = True
            elif kind == "insert_unpriced":
                seq += 1
                tool = rng.choice(TOOLS)
                model = rng.choice(MODELS_BY_TOOL[tool])
                machine = rng.choice(MACHINES)
                when = BASE_TIME + timedelta(hours=rng.randint(0, 70), minutes=rng.choice((0, 22, 51)))
                use_null = rng.random() < 0.15
                _insert_unpriced_row(
                    conn,
                    raw_id=_make_raw_id(machine, f"dyn-u-{seed}-{seq}"),
                    tool_key=tool,
                    model_key=model,
                    occurred_at=iso_utc(when),
                    occurred_epoch_us=None if use_null else epoch_micros(when),
                    input_tokens=rng.randint(100, 3000),
                    cached_input_tokens=rng.randint(0, 100),
                    output_tokens=rng.randint(10, 400),
                )
                applied = True
            elif kind == "delete_row":
                table = rng.choice(("usage_events", "unpriced_usage_events"))
                row = _pick_row(conn, rng, table)
                if row is not None:
                    conn.execute(f"DELETE FROM {table} WHERE id = ?", (row["id"],))
                    applied = True
            elif kind == "update_tokens":
                table = rng.choice(("usage_events", "unpriced_usage_events"))
                row = _pick_row(conn, rng, table)
                if row is not None:
                    new_inp = int(row["input_tokens"]) + rng.randint(50, 500)
                    new_out = int(row["output_tokens"]) + rng.randint(10, 100)
                    conn.execute(
                        f"UPDATE {table} SET input_tokens = ?, output_tokens = ? WHERE id = ?",
                        (new_inp, new_out, row["id"]),
                    )
                    applied = True
            elif kind == "update_cost":
                table = rng.choice(("usage_events", "unpriced_usage_events"))
                row = _pick_row(conn, rng, table)
                if row is not None:
                    new_cost = rng.choice((None, round(rng.uniform(0.01, 1.5), 4)))
                    conn.execute(f"UPDATE {table} SET cost_usd = ? WHERE id = ?", (new_cost, row["id"]))
                    applied = True
            elif kind == "update_model":
                table = rng.choice(("usage_events", "unpriced_usage_events"))
                row = _pick_row(conn, rng, table)
                if row is not None:
                    candidates = MODELS_BY_TOOL.get(row["tool_key"], ("gpt-5.6-sol", "unpriced-model-z"))
                    others = [m for m in candidates if m != row["model_key"]] or ["unpriced-model-z"]
                    conn.execute(
                        f"UPDATE {table} SET model_key = ? WHERE id = ?",
                        (rng.choice(others), row["id"]),
                    )
                    applied = True
            elif kind == "move_hour":
                table = rng.choice(("usage_events", "unpriced_usage_events"))
                row = _pick_row(conn, rng, table, with_epoch=True)
                if row is not None:
                    dt = datetime.fromisoformat(row["occurred_at"].replace("Z", "+00:00"))
                    shifted = dt + timedelta(hours=rng.choice((-6, -2, -1, 1, 2, 6)))
                    if BASE_TIME <= shifted <= BASE_TIME + timedelta(hours=72):
                        conn.execute(
                            f"UPDATE {table} SET occurred_at = ?, occurred_epoch_us = ? WHERE id = ?",
                            (iso_utc(shifted), epoch_micros(shifted), row["id"]),
                        )
                        applied = True
            elif kind == "promote_unpriced":
                row = _pick_row(conn, rng, "unpriced_usage_events", with_epoch=True)
                if row is not None:
                    full = dict(
                        conn.execute("SELECT * FROM unpriced_usage_events WHERE id = ?", (row["id"],)).fetchone()
                    )
                    upsert_usage_event(
                        conn,
                        UsageEvent(
                            source=full["source"],
                            tool_key=full["tool_key"],
                            model_key=full["model_key"],
                            occurred_at=full["occurred_at"],
                            session_id=full["session_id"],
                            project=full["project"],
                            input_tokens=full["input_tokens"],
                            cached_input_tokens=full["cached_input_tokens"],
                            cache_write_tokens=full["cache_write_tokens"],
                            cache_write_1h_tokens=full["cache_write_1h_tokens"],
                            output_tokens=full["output_tokens"],
                            reasoning_tokens=full["reasoning_tokens"],
                            cost_usd=full["cost_usd"],
                            computed_cost_usd=0.02,
                            raw_id=full["raw_id"],
                            ingested_at=full["ingested_at"],
                        ),
                    )
                    applied = True
            elif kind == "flip_epoch_to_null":
                table = rng.choice(("usage_events", "unpriced_usage_events"))
                row = _pick_row(conn, rng, table, with_epoch=True)
                if row is not None:
                    conn.execute(f"UPDATE {table} SET occurred_epoch_us = NULL WHERE id = ?", (row["id"],))
                    applied = True
            elif kind == "flip_null_to_epoch":
                table = rng.choice(("usage_events", "unpriced_usage_events"))
                row = _pick_row(conn, rng, table, with_epoch=False)
                if row is not None:
                    dt = datetime.fromisoformat(row["occurred_at"].replace("Z", "+00:00"))
                    conn.execute(
                        f"UPDATE {table} SET occurred_epoch_us = ? WHERE id = ?",
                        (epoch_micros(dt), row["id"]),
                    )
                    applied = True

            if applied:
                conn.commit()
                seen_mutations.add(kind)

    assert seen_shapes == set(window_shapes)
    assert seen_mutations == set(mutation_kinds)


def test_enriched_usage_window_boundary_shapes_exact(
    tmp_path: Path,
    pricing_engine: PricingEngine,
) -> None:
    db_path = tmp_path / "enriched-windows.db"
    _seed_three_day_db(db_path)

    windows = [
        # Sub-hour containing boundary +1us and mid-hour rows
        (BASE_TIME + timedelta(microseconds=1), BASE_TIME + timedelta(minutes=45)),
        # Hour-aligned 6h
        (BASE_TIME, BASE_TIME + timedelta(hours=6)),
        # Non-hour-aligned crossing exact hour boundary rows (hits head/middle/tail split!)
        (BASE_TIME + timedelta(minutes=15), BASE_TIME + timedelta(hours=6, minutes=20)),
        (BASE_TIME + timedelta(hours=4, minutes=30), BASE_TIME + timedelta(hours=13, minutes=10)),
        # Exactly 48h (both aligned and unaligned)
        (BASE_TIME, BASE_TIME + timedelta(hours=48)),
        (BASE_TIME + timedelta(minutes=10), BASE_TIME + timedelta(hours=48, minutes=10)),
        # > 48h (bypass split)
        (BASE_TIME, BASE_TIME + timedelta(hours=48, microseconds=1)),
        (BASE_TIME + timedelta(minutes=5), BASE_TIME + timedelta(hours=70)),
        # Empty start == end (on-hour and mid-hour)
        (BASE_TIME + timedelta(hours=5), BASE_TIME + timedelta(hours=5)),
        (BASE_TIME + timedelta(hours=5, minutes=12), BASE_TIME + timedelta(hours=5, minutes=12)),
    ]

    with connect(db_path) as conn:
        for start, end in windows:
            for tool in ("all", "codex", "claude-code", "antigravity"):
                for machine in ("all", "local", "ws-a"):
                    actual = aggregate._enriched_usage(conn, pricing_engine, start, end, tool, machine)
                    expected = _one_read(conn, pricing_engine, start, end, tool, machine)
                    assert actual == expected, (
                        f"start={iso_utc(start)} end={iso_utc(end)} tool={tool} machine={machine}"
                    )


@pytest.mark.parametrize("machine", ["all", "local", "ws-a"])
def test_enriched_usage_fallback_organization_scope_and_cursor(
    tmp_path: Path,
    pricing_engine: PricingEngine,
    machine: str,
) -> None:
    db_path = tmp_path / "enriched-fallback.db"
    _seed_three_day_db(db_path)
    scope = organization_scope("openai_admin", "org-EnrichedFallback1")
    assert scope is not None
    bucket_raw = scoped_raw_id(f"openai-usage:{'a' * 64}", scope)

    start = BASE_TIME + timedelta(minutes=15)
    end = BASE_TIME + timedelta(hours=10, minutes=15)

    with connect(db_path) as conn:
        # Place one copy in head slice [00:15, 01:00) and one twin copy in middle slice [01:00, 10:00)
        # so cross-slice reconciliation is mandatory.
        upsert_usage_event(
            conn,
            UsageEvent(
                source="openai_admin",
                tool_key="codex",
                model_key="gpt-5.6-sol",
                occurred_at=iso_utc(BASE_TIME + timedelta(minutes=30)),
                session_id="org-s1",
                project="org-p1",
                input_tokens=1000,
                cached_input_tokens=200,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=100,
                reasoning_tokens=None,
                cost_usd=0.25,
                computed_cost_usd=0.25,
                raw_id=bucket_raw,
                ingested_at=iso_utc(BASE_TIME + timedelta(minutes=31)),
                is_exact=True,
                admin_request_count=1,
                organization_scope=scope,
            ),
        )
        upsert_usage_event(
            conn,
            UsageEvent(
                source="openai_admin",
                tool_key="codex",
                model_key="gpt-5.6-sol",
                occurred_at=iso_utc(BASE_TIME + timedelta(hours=3, minutes=30)),
                session_id="org-s1",
                project="org-p1",
                input_tokens=1000,
                cached_input_tokens=200,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=100,
                reasoning_tokens=None,
                cost_usd=0.30,
                computed_cost_usd=0.30,
                raw_id=f"m:ws-a:{bucket_raw}",
                ingested_at=iso_utc(BASE_TIME + timedelta(hours=3, minutes=35)),
                is_exact=True,
                admin_request_count=1,
                organization_scope=scope,
            ),
        )
        # Cursor dual-feed across middle and tail slices.
        upsert_usage_event(
            conn,
            UsageEvent(
                source="cursor_admin",
                tool_key="cursor",
                model_key="cursor:grok-4.6",
                occurred_at=iso_utc(BASE_TIME + timedelta(hours=6)),
                session_id="cur-s1",
                project="cur-p1",
                input_tokens=800,
                cached_input_tokens=100,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=90,
                reasoning_tokens=None,
                cost_usd=0.11,
                computed_cost_usd=0.11,
                raw_id="cursor-admin:shared-evt-99",
                ingested_at=iso_utc(BASE_TIME + timedelta(hours=6, minutes=1)),
            ),
        )
        upsert_usage_event(
            conn,
            UsageEvent(
                source="cursor_csv",
                tool_key="cursor",
                model_key="cursor:grok-4.6",
                occurred_at=iso_utc(BASE_TIME + timedelta(hours=10, minutes=5)),
                session_id="cur-s1",
                project="cur-p1",
                input_tokens=800,
                cached_input_tokens=100,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=90,
                reasoning_tokens=None,
                cost_usd=None,
                computed_cost_usd=0.0,
                raw_id="cursor-csv:shared-evt-99",
                ingested_at=iso_utc(BASE_TIME + timedelta(hours=10, minutes=6)),
            ),
        )
        upsert_unpriced_event(
            conn,
            UnpricedUsageEvent(
                source="cursor_csv",
                tool_key="cursor",
                model_key="cursor:unpriced",
                occurred_at=iso_utc(BASE_TIME + timedelta(hours=7)),
                session_id="cur-s2",
                project="cur-p1",
                input_tokens=300,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=30,
                reasoning_tokens=None,
                unclassified_tokens=0,
                telemetry_complete=True,
                cost_usd=0.04,
                raw_id="m:ws-a:cursor-csv:unpriced-evt-1",
                ingested_at=iso_utc(BASE_TIME + timedelta(hours=7, minutes=1)),
            ),
        )
        conn.commit()

        for tool in ("all", "codex", "cursor"):
            actual = aggregate._enriched_usage(conn, pricing_engine, start, end, tool, machine)
            expected = _one_read(conn, pricing_engine, start, end, tool, machine)
            assert actual == expected


def test_enriched_usage_pricing_change_does_not_serve_stale_memo(
    tmp_path: Path,
    pricing_engine: PricingEngine,
) -> None:
    db_path = tmp_path / "enriched-pricing-change.db"
    _seed_three_day_db(db_path)

    target_models = {"gpt-5.6-sol", "gpt-5.6-terra", "claude-sonnet-4-6", "claude-opus-5-5"}
    updated_prices = [
        replace(
            card,
            input_per_mtok=card.input_per_mtok * 3,
            output_per_mtok=card.output_per_mtok * 3,
        )
        if card.model_key in target_models
        else card
        for card in pricing_engine.prices
    ]
    pricing_v2 = PricingEngine(updated_prices).snapshot_engine()

    start = BASE_TIME + timedelta(minutes=20)
    end = BASE_TIME + timedelta(hours=14, minutes=10)

    with connect(db_path) as conn:
        first_res = aggregate._enriched_usage(conn, pricing_engine, start, end, "all", "all")
        assert first_res == _one_read(conn, pricing_engine, start, end, "all", "all")
        assert any(e["model_key"] in target_models for e in first_res[0])

        # Unchanged DB, different PricingEngine: must recompute rather than serve first_res.
        second_res = aggregate._enriched_usage(conn, pricing_v2, start, end, "all", "all")
        expected_v2 = _one_read(conn, pricing_v2, start, end, "all", "all")
        assert second_res == expected_v2
        assert second_res != first_res


def _start_baseline_worker():
    worker_code = """
import json, sys
from datetime import datetime
from pathlib import Path

baseline = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(baseline))
from spend_app import aggregate
from spend_app.pricing import PricingEngine

# Refuse to compare against anything but the baseline: the import must come from that checkout,
# and it must predate _enriched_usage.
assert Path(aggregate.__file__).resolve().is_relative_to(baseline), aggregate.__file__
assert not hasattr(aggregate, "_enriched_usage"), "baseline checkout already has _enriched_usage"
pricing = PricingEngine.load(baseline / "pricing").snapshot_engine()

for line in sys.stdin:
    req = json.loads(line)
    op = req["op"]
    db_path = Path(req["db_path"])
    now = datetime.fromisoformat(req["now"])
    if op == "summary":
        res = aggregate.aggregate_summary(
            database_path=db_path,
            pricing=pricing,
            window_key=req["window_key"],
            tool=req["tool"],
            timezone=req["timezone"],
            cache_threshold=req["cache_threshold"],
            now=now,
            machine=req["machine"],
        )
    elif op == "entity":
        res = aggregate.aggregate_entity(
            database_path=db_path,
            pricing=pricing,
            kind=req["kind"],
            key=req["key"],
            window_key=req["window_key"],
            timezone=req["timezone"],
            cache_threshold=req["cache_threshold"],
            now=now,
            machine=req["machine"],
        )
    elif op == "nav":
        res = aggregate.aggregate_nav(
            database_path=db_path,
            pricing=pricing,
            timezone=req["timezone"],
            now=now,
        )
    else:
        raise ValueError(f"unknown op: {op}")
    sys.stdout.write(json.dumps(res, sort_keys=True) + "\\n")
    sys.stdout.flush()
"""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    return subprocess.Popen(
        [sys.executable, "-c", worker_code, str(BASELINE_ROOT)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def _call_baseline(proc: subprocess.Popen, req: dict) -> str:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(json.dumps(req) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    if not line:
        err = proc.stderr.read() if proc.stderr is not None else ""
        raise RuntimeError(f"baseline worker exited unexpectedly: {err}")
    return line.rstrip("\r\n")


@requires_baseline
def test_whole_endpoints_match_baseline_interleaved_with_writes(
    tmp_path: Path,
    pricing_engine: PricingEngine,
) -> None:
    db_path = tmp_path / "endpoints-equiv.db"
    _seed_three_day_db(db_path)

    t0 = BASE_TIME + timedelta(hours=40, minutes=15)
    t1 = t0 + timedelta(minutes=25)
    t2 = t0 + timedelta(hours=9, minutes=10)
    timezone = "America/New_York"

    with connect(db_path) as conn:
        conn.execute(
            "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written) VALUES (?,?,?,?,?)",
            ("codex_local", iso_utc(t0 - timedelta(minutes=5)), iso_utc(t0 - timedelta(minutes=1)), "success", 10),
        )
        conn.execute(
            "INSERT INTO subscriptions(tool_key, name, amount_usd, cadence, start_date, end_date) VALUES (?,?,?,?,?,?)",
            ("claude-code", "Claude Max", 200.0, "monthly", "2026-01-01", None),
        )
        upsert_quota(
            conn,
            provider_key="codex",
            limit_key="5h",
            label="Codex 5h",
            unit="pct",
            pct=25.0,
            resets_at=iso_utc(t0 + timedelta(hours=3)),
            source="codex_local",
            polled_at=iso_utc(t0 - timedelta(minutes=2)),
        )

    proc = _start_baseline_worker()
    try:
        def check_all(now: datetime) -> None:
            for window_key in ("1d", "7d"):
                for tool in ("all", "codex"):
                    cur_sum = aggregate.aggregate_summary(
                        database_path=db_path,
                        pricing=pricing_engine,
                        window_key=window_key,
                        tool=tool,
                        timezone=timezone,
                        cache_threshold=0.75,
                        now=now,
                        machine="all",
                    )
                    base_sum_json = _call_baseline(
                        proc,
                        {
                            "op": "summary",
                            "db_path": str(db_path),
                            "window_key": window_key,
                            "tool": tool,
                            "timezone": timezone,
                            "cache_threshold": 0.75,
                            "now": now.isoformat(),
                            "machine": "all",
                        },
                    )
                    assert json.dumps(cur_sum, sort_keys=True) == base_sum_json, (
                        f"summary mismatch now={iso_utc(now)} window={window_key} tool={tool}"
                    )

            for kind, key in (("model", "gpt-5.6-sol"), ("tool", "claude-code")):
                cur_ent = aggregate.aggregate_entity(
                    database_path=db_path,
                    pricing=pricing_engine,
                    kind=kind,
                    key=key,
                    window_key="1d",
                    timezone=timezone,
                    cache_threshold=0.75,
                    now=now,
                    machine="all",
                )
                base_ent_json = _call_baseline(
                    proc,
                    {
                        "op": "entity",
                        "db_path": str(db_path),
                        "kind": kind,
                        "key": key,
                        "window_key": "1d",
                        "timezone": timezone,
                        "cache_threshold": 0.75,
                        "now": now.isoformat(),
                        "machine": "all",
                    },
                )
                assert json.dumps(cur_ent, sort_keys=True) == base_ent_json, (
                    f"entity mismatch now={iso_utc(now)} kind={kind} key={key}"
                )

            cur_nav = aggregate.aggregate_nav(
                database_path=db_path,
                pricing=pricing_engine,
                timezone=timezone,
                now=now,
            )
            base_nav_json = _call_baseline(
                proc,
                {
                    "op": "nav",
                    "db_path": str(db_path),
                    "timezone": timezone,
                    "now": now.isoformat(),
                },
            )
            assert json.dumps(cur_nav, sort_keys=True) == base_nav_json, (
                f"nav mismatch now={iso_utc(now)}"
            )

        # Pass 1 at t0 (warms memos in both current and baseline processes).
        check_all(t0)

        # Interleaved write #1: insert inside today's settled whole-hour range + update existing row.
        with connect(db_path) as conn:
            upsert_usage_event(
                conn,
                UsageEvent(
                    source="codex_local",
                    tool_key="codex",
                    model_key="gpt-5.6-sol",
                    occurred_at=iso_utc(t0 - timedelta(hours=3)),
                    session_id="interleaved-s1",
                    project="proj-0",
                    input_tokens=4500,
                    cached_input_tokens=1500,
                    cache_write_tokens=0,
                    cache_write_1h_tokens=0,
                    output_tokens=600,
                    reasoning_tokens=None,
                    cost_usd=None,
                    computed_cost_usd=0.05,
                    raw_id="interleaved-write-1",
                    ingested_at=iso_utc(t1),
                    is_exact=True,
                ),
            )
            conn.execute(
                "UPDATE usage_events SET output_tokens = output_tokens + 250 WHERE raw_id = 'mid-20'"
            )

        # Pass 2 at t1 without clearing memos.
        check_all(t1)

        # Interleaved write #2: delete an event, insert an unpriced event, update ingest_runs.
        with connect(db_path) as conn:
            conn.execute("DELETE FROM usage_events WHERE raw_id = 'hb-36-exact'")
            upsert_unpriced_event(
                conn,
                UnpricedUsageEvent(
                    source="claude_local",
                    tool_key="claude-code",
                    model_key="unpriced-claude-model",
                    occurred_at=iso_utc(t2 - timedelta(hours=2)),
                    session_id="interleaved-s2",
                    project="proj-1",
                    input_tokens=900,
                    cached_input_tokens=0,
                    cache_write_tokens=0,
                    cache_write_1h_tokens=0,
                    output_tokens=120,
                    reasoning_tokens=None,
                    unclassified_tokens=0,
                    telemetry_complete=True,
                    cost_usd=None,
                    raw_id="interleaved-unpriced-2",
                    ingested_at=iso_utc(t2),
                ),
            )
            conn.execute(
                "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written) VALUES (?,?,?,?,?)",
                ("claude_local", iso_utc(t2 - timedelta(minutes=2)), iso_utc(t2 - timedelta(seconds=30)), "success", 2),
            )

        # Pass 3 at t2 without clearing memos.
        check_all(t2)
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
        proc.wait(timeout=10)


@pytest.mark.parametrize("direction", ["later", "earlier"])
def test_a_write_committed_during_the_read_is_seen_whole_or_not_at_all(
    tmp_path: Path, pricing_engine: PricingEngine, monkeypatch, direction: str
) -> None:
    # Hours are read one statement at a time. A timestamp correction committed on another
    # connection between two of those reads must not show a row in two hours (moved later) or in
    # none (moved earlier): the result equals one read of the state before the write.
    db_path = tmp_path / "snapshot.db"
    _seed_three_day_db(db_path)
    with connect(db_path) as conn:
        epochs = [
            row[0]
            for row in conn.execute(
                "SELECT occurred_epoch_us FROM usage_events WHERE occurred_epoch_us IS NOT NULL "
                "ORDER BY occurred_epoch_us"
            )
        ]
    hour_us = 3_600_000_000
    # The first whole hour read is one that holds a priced row; the window spans eight hours.
    first_hour_us = (epochs[len(epochs) // 3] // hour_us) * hour_us
    first_hour = BASE_TIME + timedelta(microseconds=first_hour_us - epoch_micros(BASE_TIME))
    start, end = first_hour - timedelta(minutes=40), first_hour + timedelta(hours=7)
    in_first = [e for e in epochs if first_hour_us <= e < first_hour_us + hour_us]
    later_rows = [e for e in epochs if first_hour_us + 2 * hour_us <= e < first_hour_us + 6 * hour_us]
    assert in_first and later_rows, "the seed has no rows where this test needs them"
    if direction == "later":  # already read in the first hour, then moved into an hour not yet read
        moved_epoch, target_hour = in_first[0], first_hour + timedelta(hours=5)
    else:  # not yet read, then moved into the first hour, which has been read
        moved_epoch, target_hour = later_rows[0], first_hour
    with connect(db_path) as conn:
        moved = conn.execute(
            "SELECT raw_id FROM usage_events WHERE occurred_epoch_us = ? LIMIT 1", (moved_epoch,)
        ).fetchone()[0]
    aggregate.reset_memo()
    with connect_readonly(db_path) as conn:
        expected = _one_read(conn, pricing_engine, start, end)

    real_load = aggregate._load_enriched
    reads = {"count": 0}

    def load_then_move(connection, pricing, a, b, tool, machine):
        result = real_load(connection, pricing, a, b, tool, machine)
        reads["count"] += 1
        if reads["count"] == 2:  # the head slice and the first whole hour have been read
            new_time = target_hour + timedelta(minutes=30)
            with connect(db_path) as writer:
                writer.execute(
                    "UPDATE usage_events SET occurred_at=?, occurred_epoch_us=? WHERE raw_id=?",
                    (iso_utc(new_time), epoch_micros(new_time), moved),
                )
        return result

    monkeypatch.setattr(aggregate, "_load_enriched", load_then_move)
    with connect_readonly(db_path) as conn:
        actual = aggregate._enriched_usage(conn, pricing_engine, start, end, "all", "all")
    raw_ids = [event["raw_id"] for event in actual[0]]
    assert len(raw_ids) == len(set(raw_ids)), "a moved row was counted twice"
    assert actual == expected


def test_a_rolled_back_write_never_reaches_other_readers(
    tmp_path: Path, pricing_engine: PricingEngine
) -> None:
    # A caller reads usage inside its own write transaction, then rolls back. A different write is
    # committed that leaves the same activity stamp. A fresh reader must see the committed value,
    # not the rolled-back one kept from the first read.
    db_path = tmp_path / "rollback.db"
    initialize(db_path)
    at = BASE_TIME + timedelta(minutes=20)
    start, end = BASE_TIME, BASE_TIME + timedelta(hours=2)
    with connect(db_path) as conn:
        _insert_priced_row(
            conn, raw_id="rb-1", tool_key="codex", model_key="gpt-5.6-sol",
            occurred_at=iso_utc(at), occurred_epoch_us=epoch_micros(at), cost_usd=1.0,
        )
    aggregate.reset_memo()

    writer = sqlite3.connect(db_path, isolation_level=None)
    writer.row_factory = sqlite3.Row
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE usage_events SET cost_usd=2.0 WHERE raw_id='rb-1'")
        inside = aggregate.usage_projection(writer, pricing_engine, start, end)
        assert writer.in_transaction, "the caller's transaction must stay open"
        assert [event["cost_usd"] for event in inside] == [2.0]
        writer.execute("ROLLBACK")
    finally:
        writer.close()
    with connect(db_path) as conn:
        conn.execute("UPDATE usage_events SET cost_usd=3.0 WHERE raw_id='rb-1'")

    with connect_readonly(db_path) as conn:
        stored = conn.execute("SELECT cost_usd FROM usage_events WHERE raw_id='rb-1'").fetchone()[0]
        seen = aggregate.usage_projection(conn, pricing_engine, start, end)
    assert stored == 3.0
    assert [event["cost_usd"] for event in seen] == [3.0]
