"""Byte-for-byte JSON equivalence tests for the spend_app.aggregate refactor.

Compares full payloads of aggregate_summary, aggregate_entity, and aggregate_nav
(including _day_coverage and _actualize_all_window) against a read-only 7c90b0d
checkout in a subprocess, using json.dumps(..., sort_keys=False) so key order,
float values, and None/flags all match identically.
"""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spend_app import aggregate
from spend_app.db import connect, initialize, upsert_agent_run, upsert_quota
from spend_app.pricing import PricingEngine
from spend_app.timeutil import epoch_micros, iso_utc
from tests_spend.test_enriched_usage_equivalence import (
    BASE_TIME,
    MACHINES,
    MODELS_BY_TOOL,
    SOURCE_BY_TOOL,
    TOOLS,
    _insert_priced_row,
    _insert_unpriced_row,
    _make_raw_id,
    _seed_three_day_db,
)

# A checkout of 7c90b0d (the milestone baseline): BURNRATE_BASELINE_ROOT, or a sibling worktree
# named simplify-baseline. Without one these comparisons are skipped, never run against the current
# code by mistake.
BASELINE_ROOT = Path(
    os.environ.get("BURNRATE_BASELINE_ROOT") or Path(__file__).resolve().parents[2] / "simplify-baseline"
)
pytestmark = pytest.mark.skipif(
    not (BASELINE_ROOT / "spend_app" / "aggregate.py").is_file(),
    reason="needs a 7c90b0d checkout; set BURNRATE_BASELINE_ROOT",
)


@pytest.fixture(scope="module")
def baseline_worker():
    worker_code = """
import json, os, sys
from datetime import datetime
from pathlib import Path

baseline = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(baseline))
os.environ.pop("CLAUDE_CONFIG_DIR", None)

from spend_app import aggregate, claude_accounts, config, opencode_profiles
from spend_app.pricing import PricingEngine

# Refuse to compare against anything but the baseline: the import must come from that checkout,
# and it must predate both #78 (_enriched_usage) and this change (_new_stat).
assert Path(aggregate.__file__).resolve().is_relative_to(baseline), aggregate.__file__
assert not hasattr(aggregate, "_enriched_usage"), "baseline checkout already has _enriched_usage"
assert not hasattr(aggregate, "_new_stat"), "baseline checkout already has _new_stat"

config.load_user_env = lambda: None
opencode_profiles.extra_profiles = lambda: ()
claude_accounts.extra_accounts = lambda: ()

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
            cadence_seconds=req.get("cadence_seconds", 900),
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
            tool=req.get("tool"),
        )
    elif op == "nav":
        res = aggregate.aggregate_nav(
            database_path=db_path,
            pricing=pricing,
            timezone=req["timezone"],
            cadence_seconds=req.get("cadence_seconds", 900),
            now=now,
        )
    else:
        raise ValueError(f"unknown op: {op}")
    sys.stdout.write(json.dumps(res, sort_keys=False) + "\\n")
    sys.stdout.flush()
"""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("CLAUDE_CONFIG_DIR", None)
    proc = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(BASELINE_ROOT)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        yield proc
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
        proc.wait(timeout=10)


def _call_baseline(proc: subprocess.Popen, req: dict) -> str:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(json.dumps(req) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    if not line:
        err = proc.stderr.read() if proc.stderr is not None else ""
        raise RuntimeError(f"baseline worker exited unexpectedly: {err}")
    return line.rstrip("\r\n")


def _assert_json_identical(cur: dict, base_json: str, context: str) -> None:
    cur_json = json.dumps(cur, sort_keys=False)
    if cur_json != base_json:
        cur_obj = json.loads(cur_json)
        base_obj = json.loads(base_json)
        cur_keys = list(cur_obj.keys())
        base_keys = list(base_obj.keys())
        if cur_keys != base_keys:
            raise AssertionError(
                f"{context}: top-level keys/order differ: cur={cur_keys} base={base_keys}"
            )
        for k in cur_keys:
            if json.dumps(cur_obj[k], sort_keys=False) != json.dumps(base_obj[k], sort_keys=False):
                raise AssertionError(
                    f"{context}: mismatch at key {k!r}\n"
                    f"  cur : {json.dumps(cur_obj[k], sort_keys=False)[:600]}\n"
                    f"  base: {json.dumps(base_obj[k], sort_keys=False)[:600]}"
                )
        raise AssertionError(f"{context}: JSON mismatch\n  cur={cur_json[:400]}\n  base={base_json[:400]}")


def _assert_summary_equiv(
    proc: subprocess.Popen,
    db_path: Path,
    pricing: PricingEngine,
    *,
    window_key: str,
    tool: str,
    timezone: str,
    now: datetime,
    machine: str = "all",
    cache_threshold: float = 0.75,
) -> dict:
    cur = aggregate.aggregate_summary(
        database_path=db_path,
        pricing=pricing,
        window_key=window_key,
        tool=tool,
        timezone=timezone,
        cache_threshold=cache_threshold,
        now=now,
        machine=machine,
    )
    base_json = _call_baseline(
        proc,
        {
            "op": "summary",
            "db_path": str(db_path),
            "window_key": window_key,
            "tool": tool,
            "timezone": timezone,
            "cache_threshold": cache_threshold,
            "now": now.isoformat(),
            "machine": machine,
        },
    )
    _assert_json_identical(
        cur,
        base_json,
        f"summary(window={window_key}, tool={tool}, tz={timezone}, machine={machine}, now={iso_utc(now)})",
    )
    return cur


def _assert_entity_equiv(
    proc: subprocess.Popen,
    db_path: Path,
    pricing: PricingEngine,
    *,
    kind: str,
    key: str,
    window_key: str,
    timezone: str,
    now: datetime,
    machine: str = "all",
    tool: str | None = None,
    cache_threshold: float = 0.75,
) -> dict:
    cur = aggregate.aggregate_entity(
        database_path=db_path,
        pricing=pricing,
        kind=kind,
        key=key,
        window_key=window_key,
        timezone=timezone,
        cache_threshold=cache_threshold,
        now=now,
        machine=machine,
        tool=tool,
    )
    base_json = _call_baseline(
        proc,
        {
            "op": "entity",
            "db_path": str(db_path),
            "kind": kind,
            "key": key,
            "window_key": window_key,
            "timezone": timezone,
            "cache_threshold": cache_threshold,
            "now": now.isoformat(),
            "machine": machine,
            "tool": tool,
        },
    )
    _assert_json_identical(
        cur,
        base_json,
        f"entity(kind={kind}, key={key}, tool={tool}, window={window_key}, tz={timezone}, machine={machine}, now={iso_utc(now)})",
    )
    return cur


def _assert_nav_equiv(
    proc: subprocess.Popen,
    db_path: Path,
    pricing: PricingEngine,
    *,
    timezone: str,
    now: datetime,
) -> dict:
    cur = aggregate.aggregate_nav(
        database_path=db_path,
        pricing=pricing,
        timezone=timezone,
        now=now,
    )
    base_json = _call_baseline(
        proc,
        {
            "op": "nav",
            "db_path": str(db_path),
            "timezone": timezone,
            "now": now.isoformat(),
        },
    )
    _assert_json_identical(
        cur,
        base_json,
        f"nav(tz={timezone}, now={iso_utc(now)})",
    )
    return cur


def test_empty_database_equivalence(
    tmp_path: Path,
    pricing_engine: PricingEngine,
    baseline_worker: subprocess.Popen,
) -> None:
    db_path = tmp_path / "empty.db"
    initialize(db_path)

    clocks = [
        ("America/New_York", datetime(2026, 11, 15, 18, 30, 0, tzinfo=UTC)),  # mid-month
        ("America/New_York", datetime(2026, 11, 2, 4, 30, 0, tzinfo=UTC)),   # DST fall-back 25h day
        ("UTC", datetime(2026, 11, 16, 12, 0, 0, tzinfo=UTC)),
    ]
    for tz, now in clocks:
        _assert_nav_equiv(baseline_worker, db_path, pricing_engine, timezone=tz, now=now)
        for window_key in ("1d", "7d", "30d", "all"):
            for tool in ("all", "codex", "claude-code", "opencode", "grok"):
                for machine in ("all", "ws-a"):
                    _assert_summary_equiv(
                        baseline_worker,
                        db_path,
                        pricing_engine,
                        window_key=window_key,
                        tool=tool,
                        timezone=tz,
                        now=now,
                        machine=machine,
                    )
        for window_key in ("1d", "7d", "all"):
            _assert_entity_equiv(
                baseline_worker,
                db_path,
                pricing_engine,
                kind="model",
                key="gpt-5.6-sol",
                window_key=window_key,
                timezone=tz,
                now=now,
                tool=None,
            )
            _assert_entity_equiv(
                baseline_worker,
                db_path,
                pricing_engine,
                kind="model",
                key="gpt-5.6-sol",
                window_key=window_key,
                timezone=tz,
                now=now,
                tool="codex",
            )
            _assert_entity_equiv(
                baseline_worker,
                db_path,
                pricing_engine,
                kind="tool",
                key="codex",
                window_key=window_key,
                timezone=tz,
                now=now,
            )


def test_only_unpriced_usage_events_equivalence(
    tmp_path: Path,
    pricing_engine: PricingEngine,
    baseline_worker: subprocess.Popen,
) -> None:
    """DB with rows ONLY in unpriced_usage_events (0 usage_events, 0 subscriptions).

    Exercises _earliest_usage_at's unpriced_usage_events UNION branch in both
    _actualize_all_window and _day_coverage, plus aggregate_entity's entity_exact
    when enriched is empty and only enriched_unpriced has rows.
    """
    db_path = tmp_path / "only-unpriced.db"
    initialize(db_path)

    anchor = datetime(2026, 11, 10, 14, 0, 0, tzinfo=UTC)
    with connect(db_path) as conn:
        rows = [
            # Earliest row: 4 days before anchor, unpriced model, no session
            ("u-earliest", "codex", "unpriced-codex-early", anchor - timedelta(days=4), "local", 1200, 300, 0, 140, 0, 1, None, None),
            # Exact-priced model stored in unpriced_usage_events with complete telemetry
            ("u-codex-priced", "codex", "gpt-5.6-sol", anchor - timedelta(days=2, hours=3), "ws-a", 2000, 500, 0, 250, 0, 1, None, "sess-shared-u"),
            # Exact-priced model in unpriced_usage_events with telemetry_complete=0
            ("u-codex-incomp", "codex", "gpt-5.6-sol", anchor - timedelta(hours=18), "local", 1500, 200, 0, 180, 0, 0, None, "sess-shared-u"),
            # Claude with cache_write_tokens in unpriced_usage_events
            ("u-claude-cw", "claude-code", "claude-sonnet-4-6", anchor - timedelta(hours=10), "ws-a", 3000, 900, 400, 300, 0, 1, None, "sess-claude-u"),
            # Derived opencode unpriced model with explicit cost_usd fallback
            ("u-opencode-cost", "opencode", "opencode:unlisted-model", anchor - timedelta(hours=6), "local", 800, 100, 0, 90, 0, 1, 0.04, "sess-shared-u"),
            # Grok derived unpriced model with unclassified tokens
            ("u-grok-unclass", "grok", "supergrok:unpriced-grok", anchor - timedelta(hours=2), "ws-a", 600, 50, 0, 60, 25, 1, None, None),
        ]
        for (
            rid,
            tool_key,
            model_key,
            when,
            machine,
            inp,
            cached,
            writes,
            out,
            unclass,
            complete,
            cost,
            sess,
        ) in rows:
            _insert_unpriced_row(
                conn,
                raw_id=_make_raw_id(machine, rid),
                tool_key=tool_key,
                model_key=model_key,
                occurred_at=iso_utc(when),
                occurred_epoch_us=epoch_micros(when),
                input_tokens=inp,
                cached_input_tokens=cached,
                cache_write_tokens=writes,
                output_tokens=out,
                unclassified_tokens=unclass,
                telemetry_complete=complete,
                cost_usd=cost,
                session_id=sess,
            )

    clocks = [
        ("America/New_York", anchor + timedelta(hours=4)),
        ("UTC", anchor + timedelta(days=1, hours=2)),
    ]
    for tz, now in clocks:
        nav = _assert_nav_equiv(baseline_worker, db_path, pricing_engine, timezone=tz, now=now)
        assert nav["dayCoverage"], "expected non-empty dayCoverage from unpriced_usage_events"
        for window_key in ("1d", "7d", "30d", "all"):
            for tool in ("all", "codex", "claude-code", "opencode", "grok"):
                for machine in ("all", "ws-a"):
                    _assert_summary_equiv(
                        baseline_worker,
                        db_path,
                        pricing_engine,
                        window_key=window_key,
                        tool=tool,
                        timezone=tz,
                        now=now,
                        machine=machine,
                    )
        for window_key in ("1d", "7d", "all"):
            for model_key, tool_arg in (
                ("gpt-5.6-sol", None),
                ("gpt-5.6-sol", "codex"),
                ("unpriced-codex-early", "codex"),
                ("opencode:unlisted-model", None),
            ):
                _assert_entity_equiv(
                    baseline_worker,
                    db_path,
                    pricing_engine,
                    kind="model",
                    key=model_key,
                    window_key=window_key,
                    timezone=tz,
                    now=now,
                    tool=tool_arg,
                )
            for tool_key in ("codex", "claude-code", "opencode", "grok"):
                _assert_entity_equiv(
                    baseline_worker,
                    db_path,
                    pricing_engine,
                    kind="tool",
                    key=tool_key,
                    window_key=window_key,
                    timezone=tz,
                    now=now,
                )


def test_subscriptions_cadences_and_all_window_clipping_equivalence(
    tmp_path: Path,
    pricing_engine: PricingEngine,
    baseline_worker: subprocess.Popen,
) -> None:
    """Monthly, quarterly, and annual subscriptions, starting before any usage."""
    db_path = tmp_path / "subs-cadences.db"
    initialize(db_path)

    # First usage is 2026-11-12, while earliest subscription starts 2026-09-10.
    usage_time = datetime(2026, 11, 12, 16, 0, 0, tzinfo=UTC)
    with connect(db_path) as conn:
        conn.execute(
            "INSERT INTO subscriptions(tool_key, name, amount_usd, cadence, start_date, end_date) VALUES (?,?,?,?,?,?)",
            ("claude-code", "Claude Max Annual", 1200.0, "annual", "2026-09-10", None),
        )
        conn.execute(
            "INSERT INTO subscriptions(tool_key, name, amount_usd, cadence, start_date, end_date) VALUES (?,?,?,?,?,?)",
            ("opencode", "Z.AI Coding Plan", 400.0, "quarterly", "2026-10-01", None),
        )
        conn.execute(
            "INSERT INTO subscriptions(tool_key, name, amount_usd, cadence, start_date, end_date) VALUES (?,?,?,?,?,?)",
            ("codex", "ChatGPT Pro", 200.0, "monthly", "2026-10-15", None),
        )
        conn.execute(
            "INSERT INTO subscriptions(tool_key, name, amount_usd, cadence, start_date, end_date) VALUES (?,?,?,?,?,?)",
            ("grok", "SuperGrok Free", 0.0, "monthly", "2026-10-01", None),
        )
        _insert_priced_row(
            conn,
            raw_id="sub-c1",
            tool_key="claude-code",
            model_key="claude-sonnet-4-6",
            occurred_at=iso_utc(usage_time),
            occurred_epoch_us=epoch_micros(usage_time),
            input_tokens=5000,
            cached_input_tokens=1500,
            cache_write_tokens=600,
            output_tokens=450,
            is_exact=1,
            session_id="sub-sess-1",
        )
        _insert_priced_row(
            conn,
            raw_id=_make_raw_id("ws-a", "sub-o1"),
            tool_key="opencode",
            model_key="opencode:glm-5.3-flash",
            occurred_at=iso_utc(usage_time + timedelta(minutes=30)),
            occurred_epoch_us=epoch_micros(usage_time + timedelta(minutes=30)),
            input_tokens=3200,
            cached_input_tokens=800,
            cache_write_tokens=0,
            output_tokens=300,
            is_exact=0,
            session_id="sub-sess-2",
        )
        _insert_priced_row(
            conn,
            raw_id="sub-g1",
            tool_key="grok",
            model_key="supergrok:grok-4.6",
            occurred_at=iso_utc(usage_time + timedelta(hours=1)),
            occurred_epoch_us=epoch_micros(usage_time + timedelta(hours=1)),
            input_tokens=2100,
            cached_input_tokens=400,
            cache_write_tokens=0,
            output_tokens=220,
            cost_usd=0.08,
            is_exact=0,
            session_id=None,
        )

    for tz, now in (
        ("America/New_York", datetime(2026, 11, 15, 19, 0, 0, tzinfo=UTC)),
        ("UTC", datetime(2026, 11, 15, 19, 0, 0, tzinfo=UTC)),
    ):
        _assert_nav_equiv(baseline_worker, db_path, pricing_engine, timezone=tz, now=now)
        for window_key in ("1d", "7d", "30d", "all"):
            for tool in ("all", "codex", "claude-code", "opencode", "grok"):
                for machine in ("all", "ws-a"):
                    summary = _assert_summary_equiv(
                        baseline_worker,
                        db_path,
                        pricing_engine,
                        window_key=window_key,
                        tool=tool,
                        timezone=tz,
                        now=now,
                        machine=machine,
                    )
                    if window_key == "all" and tool == "all" and machine == "all":
                        # Verify 'all' clipped to 2026-09-10 local midnight (earlier than 2026-11-12 usage).
                        assert summary["window"]["from"].startswith("2026-09-10")
                        notes = {s["cadence"]: s["note"] for s in summary["subscriptions"]}
                        assert notes["annual"] == "$1200.00 annual; $100.00/mo equivalent"
                        assert notes["quarterly"] == "$400.00 quarterly; $133.33/mo equivalent"
                        assert notes["monthly"] is None
        for window_key in ("1d", "7d", "all"):
            _assert_entity_equiv(
                baseline_worker,
                db_path,
                pricing_engine,
                kind="model",
                key="claude-sonnet-4-6",
                window_key=window_key,
                timezone=tz,
                now=now,
                tool="claude-code",
            )
            _assert_entity_equiv(
                baseline_worker,
                db_path,
                pricing_engine,
                kind="tool",
                key="opencode",
                window_key=window_key,
                timezone=tz,
                now=now,
            )


def test_named_edge_cases_mixed_sources_sessions_cache_and_dst_equivalence(
    tmp_path: Path,
    pricing_engine: PricingEngine,
    baseline_worker: subprocess.Popen,
) -> None:
    """Comprehensive named edge cases across DST transitions, mid-month, and UTC."""
    db_path = tmp_path / "named-edges.db"
    initialize(db_path)

    # Span from 2026-10-30 through 2026-11-16 (covers Nov 1 2026 DST fall-back in America/New_York
    # and mid-month Nov 15, 2026).
    t_oct = datetime(2026, 10, 30, 15, 0, 0, tzinfo=UTC)
    t_dst_before = datetime(2026, 11, 1, 4, 30, 0, tzinfo=UTC)   # 00:30 EDT on DST fall-back day
    t_dst_ambig = datetime(2026, 11, 1, 6, 30, 0, tzinfo=UTC)    # 01:30 EST (post fall-back)
    t_dst_late = datetime(2026, 11, 2, 3, 15, 0, tzinfo=UTC)     # 22:15 EST on Nov 1 (25h local day)
    t_mid = datetime(2026, 11, 15, 16, 45, 0, tzinfo=UTC)

    with connect(db_path) as conn:
        # 1. Exact source (codex_local) + exact card, across shared sessions and None session
        for idx, (when, machine, sess, inp, cached, out) in enumerate(
            [
                (t_oct, "local", "shared-sess-1", 4000, 1200, 400),
                (t_dst_before, "ws-a", "shared-sess-1", 6500, 3500, 550),
                (t_dst_ambig, "local", None, 2200, 400, 200),
                (t_dst_late, "ws-a", "shared-sess-2", 9000, 6000, 800),
                (t_mid - timedelta(hours=3), "local", "shared-sess-1", 5100, 1700, 420),
                (t_mid - timedelta(minutes=20), "ws-a", None, 3100, 900, 260),
            ]
        ):
            _insert_priced_row(
                conn,
                raw_id=_make_raw_id(machine, f"codex-exact-{idx}"),
                tool_key="codex",
                model_key="gpt-5.6-sol",
                occurred_at=iso_utc(when),
                occurred_epoch_us=epoch_micros(when),
                input_tokens=inp,
                cached_input_tokens=cached,
                cache_write_tokens=0,
                output_tokens=out,
                is_exact=1,
                session_id=sess,
            )

        # 2. Incomplete unpriced row on the SAME exact model/tool ("gpt-5.6-sol" / "codex")
        #    so aggregate_entity MUST see unpriced_events in entity_exact!
        _insert_unpriced_row(
            conn,
            raw_id=_make_raw_id("ws-a", "codex-unpriced-incomplete"),
            tool_key="codex",
            model_key="gpt-5.6-sol",
            occurred_at=iso_utc(t_dst_late + timedelta(minutes=10)),
            occurred_epoch_us=epoch_micros(t_dst_late + timedelta(minutes=10)),
            input_tokens=700,
            cached_input_tokens=100,
            output_tokens=70,
            telemetry_complete=0,
            cost_usd=None,
            session_id="shared-sess-2",
        )
        _insert_unpriced_row(
            conn,
            raw_id="codex-unpriced-incomplete-mid",
            tool_key="codex",
            model_key="gpt-5.6-sol",
            occurred_at=iso_utc(t_mid - timedelta(hours=1)),
            occurred_epoch_us=epoch_micros(t_mid - timedelta(hours=1)),
            input_tokens=750,
            cached_input_tokens=120,
            output_tokens=75,
            telemetry_complete=0,
            cost_usd=None,
            session_id="shared-sess-1",
        )

        # 3. Claude Code exact rows with cache_write_tokens (plus 1h cache writes) and shared session
        for idx, (when, machine, sess, writes) in enumerate(
            [
                (t_dst_before + timedelta(minutes=15), "local", "shared-sess-1", 500),
                (t_mid - timedelta(hours=4), "ws-a", "claude-sess-a", 1200),
                (t_mid - timedelta(minutes=45), "local", None, 350),
            ]
        ):
            _insert_priced_row(
                conn,
                raw_id=_make_raw_id(machine, f"claude-exact-{idx}"),
                tool_key="claude-code",
                model_key="claude-sonnet-4-6",
                occurred_at=iso_utc(when),
                occurred_epoch_us=epoch_micros(when),
                input_tokens=8000 + idx * 500,
                cached_input_tokens=2000 + idx * 200,
                cache_write_tokens=writes,
                output_tokens=600 + idx * 50,
                is_exact=1,
                session_id=sess,
            )

        # 4. Derived sources (opencode_local, grok_local, antigravity_local) + reporting alias
        _insert_priced_row(
            conn,
            raw_id="opencode-derived-1",
            tool_key="opencode",
            model_key="opencode:glm-5.3-flash",
            occurred_at=iso_utc(t_dst_ambig + timedelta(minutes=20)),
            occurred_epoch_us=epoch_micros(t_dst_ambig + timedelta(minutes=20)),
            input_tokens=4200,
            cached_input_tokens=1000,
            output_tokens=310,
            cost_usd=0.05,
            is_exact=0,
            session_id="shared-sess-1",
        )
        _insert_priced_row(
            conn,
            raw_id=_make_raw_id("ws-a", "opencode-derived-2"),
            tool_key="opencode",
            model_key="opencode:glm-5.3-flash",
            occurred_at=iso_utc(t_mid - timedelta(hours=2)),
            occurred_epoch_us=epoch_micros(t_mid - timedelta(hours=2)),
            input_tokens=3800,
            cached_input_tokens=1400,
            output_tokens=280,
            cost_usd=0.04,
            is_exact=0,
            session_id="opencode-sess-1",
        )
        # Unpriced model under opencode -> spend None -> complete=False, valueMarker=None
        _insert_unpriced_row(
            conn,
            raw_id="opencode-unpriced-1",
            tool_key="opencode",
            model_key="opencode:unlisted-model",
            occurred_at=iso_utc(t_mid - timedelta(minutes=30)),
            occurred_epoch_us=epoch_micros(t_mid - timedelta(minutes=30)),
            input_tokens=950,
            cached_input_tokens=250,
            output_tokens=95,
            cost_usd=None,
            session_id="opencode-sess-1",
        )
        # Grok derived
        _insert_priced_row(
            conn,
            raw_id="grok-derived-1",
            tool_key="grok",
            model_key="supergrok:grok-4.6",
            occurred_at=iso_utc(t_mid - timedelta(hours=5)),
            occurred_epoch_us=epoch_micros(t_mid - timedelta(hours=5)),
            input_tokens=2600,
            cached_input_tokens=600,
            output_tokens=210,
            cost_usd=0.09,
            is_exact=0,
            session_id="grok-sess-1",
        )
        # Antigravity reporting alias
        _insert_priced_row(
            conn,
            raw_id="ag-alias-high",
            tool_key="antigravity",
            model_key="antigravity:gemini-3.8-flash-high",
            occurred_at=iso_utc(t_mid - timedelta(hours=6)),
            occurred_epoch_us=epoch_micros(t_mid - timedelta(hours=6)),
            input_tokens=1800,
            cached_input_tokens=400,
            output_tokens=170,
            is_exact=0,
            session_id="ag-sess-1",
        )
        # Tool with ONLY unpriced_usage_events ("deepseek")
        _insert_unpriced_row(
            conn,
            raw_id="deepseek-unpriced-only",
            tool_key="deepseek",
            model_key="deepseek:unlisted-v9",
            occurred_at=iso_utc(t_mid - timedelta(minutes=50)),
            occurred_epoch_us=epoch_micros(t_mid - timedelta(minutes=50)),
            input_tokens=1100,
            cached_input_tokens=300,
            output_tokens=120,
            cost_usd=None,
            session_id=None,
        )

        # Subscriptions (monthly, quarterly, annual) + quotas + ingest_runs + agent_runs + pricing_gaps
        conn.execute(
            "INSERT INTO subscriptions(tool_key, name, amount_usd, cadence, start_date, end_date) VALUES (?,?,?,?,?,?)",
            ("claude-code", "Claude Max", 1200.0, "annual", "2026-01-01", None),
        )
        conn.execute(
            "INSERT INTO subscriptions(tool_key, name, amount_usd, cadence, start_date, end_date) VALUES (?,?,?,?,?,?)",
            ("opencode", "Z.AI Coding Plan", 300.0, "quarterly", "2026-10-01", None),
        )
        conn.execute(
            "INSERT INTO subscriptions(tool_key, name, amount_usd, cadence, start_date, end_date) VALUES (?,?,?,?,?,?)",
            ("codex", "ChatGPT Pro", 200.0, "monthly", "2026-10-15", None),
        )
        upsert_quota(
            conn,
            provider_key="codex",
            limit_key="5h",
            label="Codex 5h",
            unit="pct",
            pct=42.0,
            resets_at=iso_utc(t_mid + timedelta(hours=2)),
            source="codex_local",
            polled_at=iso_utc(t_mid - timedelta(minutes=5)),
        )
        upsert_quota(
            conn,
            provider_key="claude-code",
            limit_key="weekly",
            label="Claude weekly",
            unit="pct",
            pct=18.0,
            resets_at=iso_utc(t_mid + timedelta(days=3)),
            source="claude_local",
            polled_at=iso_utc(t_mid - timedelta(minutes=5)),
        )
        upsert_agent_run(
            conn,
            id="run-live-1",
            name="Equivalence run",
            model_key="claude-sonnet-4-6",
            state="LIVE",
            started_at=iso_utc(t_mid - timedelta(hours=2)),
            last_seen_at=iso_utc(t_mid - timedelta(minutes=1)),
        )
        conn.execute(
            "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written) VALUES (?,?,?,?,?)",
            ("codex_local", iso_utc(t_mid - timedelta(minutes=4)), iso_utc(t_mid - timedelta(minutes=1)), "success", 12),
        )

    clocks = [
        ("America/New_York", datetime(2026, 11, 2, 4, 30, 0, tzinfo=UTC)),   # DST fall-back 25h day
        ("America/New_York", datetime(2026, 11, 15, 18, 30, 0, tzinfo=UTC)), # mid-month EDT/EST
        ("UTC", datetime(2026, 11, 16, 0, 15, 0, tzinfo=UTC)),               # UTC
    ]
    for tz, now in clocks:
        _assert_nav_equiv(baseline_worker, db_path, pricing_engine, timezone=tz, now=now)
        for window_key in ("1d", "7d", "30d", "all"):
            for tool in ("all", "codex", "claude-code", "opencode", "grok"):
                for machine in ("all", "ws-a"):
                    _assert_summary_equiv(
                        baseline_worker,
                        db_path,
                        pricing_engine,
                        window_key=window_key,
                        tool=tool,
                        timezone=tz,
                        now=now,
                        machine=machine,
                    )
        for window_key in ("1d", "7d", "all"):
            for model_key, tool_arg in (
                ("gpt-5.6-sol", None),
                ("gpt-5.6-sol", "codex"),
                ("claude-sonnet-4-6", "claude-code"),
                ("opencode:unlisted-model", None),
                ("antigravity:gemini-3.8-flash", None),
                ("antigravity:gemini-3.8-flash-high", "antigravity"),
            ):
                _assert_entity_equiv(
                    baseline_worker,
                    db_path,
                    pricing_engine,
                    kind="model",
                    key=model_key,
                    window_key=window_key,
                    timezone=tz,
                    now=now,
                    tool=tool_arg,
                )
            for tool_key in ("codex", "claude-code", "opencode", "grok", "deepseek"):
                _assert_entity_equiv(
                    baseline_worker,
                    db_path,
                    pricing_engine,
                    kind="tool",
                    key=tool_key,
                    window_key=window_key,
                    timezone=tz,
                    now=now,
                )


def test_spring_forward_dst_equivalence(
    tmp_path: Path,
    pricing_engine: PricingEngine,
    baseline_worker: subprocess.Popen,
) -> None:
    """23-hour spring-forward DST day (2026-03-08) in America/New_York."""
    db_path = tmp_path / "dst-spring.db"
    initialize(db_path)

    now = datetime(2026, 3, 9, 3, 30, 0, tzinfo=UTC)  # 23:30 EDT on 2026-03-08
    with connect(db_path) as conn:
        for idx, offset_h in enumerate((2, 6, 12, 20, 26, 36)):
            when = now - timedelta(hours=offset_h)
            _insert_priced_row(
                conn,
                raw_id=_make_raw_id("local" if idx % 2 == 0 else "ws-a", f"spring-{idx}"),
                tool_key="claude-code",
                model_key="claude-sonnet-4-6" if idx % 2 == 0 else "claude-opus-4-6",
                occurred_at=iso_utc(when),
                occurred_epoch_us=epoch_micros(when),
                input_tokens=1500 + idx * 200,
                cached_input_tokens=400 + idx * 50,
                cache_write_tokens=120,
                output_tokens=150 + idx * 20,
                is_exact=1,
                session_id=f"spring-sess-{idx % 2}",
            )
        _insert_unpriced_row(
            conn,
            raw_id="spring-unpriced",
            tool_key="codex",
            model_key="unpriced-spring-model",
            occurred_at=iso_utc(now - timedelta(hours=4)),
            occurred_epoch_us=epoch_micros(now - timedelta(hours=4)),
            telemetry_complete=0,
            cost_usd=None,
            session_id=None,
        )

    _assert_nav_equiv(baseline_worker, db_path, pricing_engine, timezone="America/New_York", now=now)
    for window_key in ("1d", "7d", "30d", "all"):
        for tool in ("all", "claude-code", "codex"):
            _assert_summary_equiv(
                baseline_worker,
                db_path,
                pricing_engine,
                window_key=window_key,
                tool=tool,
                timezone="America/New_York",
                now=now,
            )


@pytest.mark.parametrize("seed", [17, 42, 2026])
def test_random_seeded_equivalence(
    tmp_path: Path,
    pricing_engine: PricingEngine,
    baseline_worker: subprocess.Popen,
    seed: int,
) -> None:
    """Random seeded DB (reusing _seed_three_day_db + random events, subs, quotas)."""
    db_path = tmp_path / f"random-{seed}.db"
    _seed_three_day_db(db_path)

    rng = random.Random(seed)
    # Use models whose effective_from <= BASE_TIME (2026-11-10) plus one unpriced model per tool.
    random_models = {
        "codex": ("gpt-5.6-sol", "gpt-5.6-terra", "unpriced-codex-model"),
        "claude-code": ("claude-sonnet-4-6", "claude-opus-5-5", "unpriced-claude-model"),
        "opencode": ("opencode:glm-5.3-flash", "opencode:unlisted-model"),
        "grok": ("supergrok:grok-4.6", "supergrok:unpriced-grok"),
        "antigravity": ("antigravity:gemini-3.8-flash", "antigravity:gemini-3.8-flash-high"),
    }

    with connect(db_path) as conn:
        for i in range(60):
            tool = rng.choice(TOOLS)
            model = rng.choice(random_models[tool])
            machine = rng.choice(MACHINES)
            when = BASE_TIME + timedelta(
                days=rng.randint(-4, 6),
                hours=rng.randint(0, 23),
                minutes=rng.randint(0, 59),
                seconds=rng.randint(0, 59),
                microseconds=i * 17 + 1,
            )
            inp = rng.randint(200, 12000)
            cached = rng.randint(0, inp)
            writes = rng.randint(0, 800) if tool == "claude-code" else 0
            out = rng.randint(20, 1500)
            sess = rng.choice((None, f"rand-sess-{rng.randint(1, 5)}"))
            raw_id = _make_raw_id(machine, f"rand-{seed}-{i}")
            if i % 4 == 0:
                _insert_unpriced_row(
                    conn,
                    raw_id=raw_id,
                    tool_key=tool,
                    model_key=model,
                    occurred_at=iso_utc(when),
                    occurred_epoch_us=epoch_micros(when),
                    input_tokens=inp,
                    cached_input_tokens=cached,
                    cache_write_tokens=writes,
                    output_tokens=out,
                    telemetry_complete=0 if rng.random() < 0.3 else 1,
                    cost_usd=round(rng.uniform(0.01, 0.25), 4) if rng.random() < 0.3 else None,
                    session_id=sess,
                    source=SOURCE_BY_TOOL[tool],
                )
            else:
                _insert_priced_row(
                    conn,
                    raw_id=raw_id,
                    tool_key=tool,
                    model_key=model,
                    occurred_at=iso_utc(when),
                    occurred_epoch_us=epoch_micros(when),
                    input_tokens=inp,
                    cached_input_tokens=cached,
                    cache_write_tokens=writes,
                    output_tokens=out,
                    cost_usd=round(rng.uniform(0.01, 0.3), 4) if tool in {"opencode", "grok"} else None,
                    is_exact=1 if tool in {"codex", "claude-code"} else 0,
                    session_id=sess,
                    source=SOURCE_BY_TOOL[tool],
                )

        conn.execute(
            "INSERT INTO subscriptions(tool_key, name, amount_usd, cadence, start_date, end_date) VALUES (?,?,?,?,?,?)",
            ("claude-code", "Claude Max", 1200.0, "annual", "2026-10-01", None),
        )
        conn.execute(
            "INSERT INTO subscriptions(tool_key, name, amount_usd, cadence, start_date, end_date) VALUES (?,?,?,?,?,?)",
            ("opencode", "Z.AI Coding Plan", 360.0, "quarterly", "2026-10-15", None),
        )
        conn.execute(
            "INSERT INTO subscriptions(tool_key, name, amount_usd, cadence, start_date, end_date) VALUES (?,?,?,?,?,?)",
            ("codex", "ChatGPT Pro", 200.0, "monthly", "2026-11-01", None),
        )
        upsert_quota(
            conn,
            provider_key="codex",
            limit_key="5h",
            label="Codex 5h",
            unit="pct",
            pct=float(rng.randint(5, 85)),
            resets_at=iso_utc(BASE_TIME + timedelta(days=5, hours=3)),
            source="codex_local",
            polled_at=iso_utc(BASE_TIME + timedelta(days=5)),
        )
        conn.execute(
            "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written) VALUES (?,?,?,?,?)",
            ("codex_local", iso_utc(BASE_TIME + timedelta(days=5)), iso_utc(BASE_TIME + timedelta(days=5, minutes=2)), "success", 25),
        )

    clocks = [
        ("America/New_York", BASE_TIME + timedelta(days=5, hours=14, minutes=20)),
        ("UTC", BASE_TIME + timedelta(days=6, hours=1, minutes=5)),
    ]
    for tz, now in clocks:
        _assert_nav_equiv(baseline_worker, db_path, pricing_engine, timezone=tz, now=now)
        for window_key in ("1d", "7d", "30d", "all"):
            for tool in ("all", "codex", "claude-code", "opencode", "grok"):
                for machine in ("all", "ws-a"):
                    _assert_summary_equiv(
                        baseline_worker,
                        db_path,
                        pricing_engine,
                        window_key=window_key,
                        tool=tool,
                        timezone=tz,
                        now=now,
                        machine=machine,
                    )
        for window_key in ("1d", "7d", "all"):
            _assert_entity_equiv(
                baseline_worker,
                db_path,
                pricing_engine,
                kind="model",
                key="gpt-5.6-sol",
                window_key=window_key,
                timezone=tz,
                now=now,
                tool=None,
            )
            _assert_entity_equiv(
                baseline_worker,
                db_path,
                pricing_engine,
                kind="model",
                key="gpt-5.6-sol",
                window_key=window_key,
                timezone=tz,
                now=now,
                tool="codex",
            )
            _assert_entity_equiv(
                baseline_worker,
                db_path,
                pricing_engine,
                kind="tool",
                key="claude-code",
                window_key=window_key,
                timezone=tz,
                now=now,
            )
