from __future__ import annotations

import math
import os
import sqlite3
import threading
import time as time_module
from array import array
from bisect import bisect_right
from collections import OrderedDict, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
from itertools import chain, islice
from pathlib import Path
from zoneinfo import ZoneInfo

from spend_app.db import EXACT_USAGE_SOURCES, connect_readonly, has_usage_cache_revisions, usage_cache_revision
from spend_app.organization import (
    ORGANIZATION_SOURCES,
    PROVIDER_COST_ID_SQL,
    admin_row_pricing_args,
    verified_bucket_id,
)
from spend_app.source_reconcile import _CURSOR_EVENT_SOURCE_SET, reconcile_events
from spend_app.sync import list_machines, machines_fingerprint, row_machine_id
from spend_app.timeutil import (
    epoch_micros,
    from_epoch_micros,
    iso_utc as _iso,
    local_day,
    month_start as _month_start_utc,
    next_month_start as _next_month_start_utc,
    parse_utc,
    previous_calendar_period,
)
from spend_app.pricing import (
    MILLION,
    PricingEngine,
    UnpricedModelError,
    pricing_digest,
    snapshot_pricing as _snapshot_pricing,
)
from spend_app.capacity_forecast import (
    BALANCE_PROVIDERS,
    active_provider_keys,
    alert_fingerprint,
    apply_balance_runway,
    apply_forecasts,
    load_pace_samples,
    pace_fingerprint,
    read_forecast_view,
)
from spend_app.quotas import REQUIRED_LIMITS, split_quota_label
from spend_app.plan_service import effective_terms, monthly_equivalent as _monthly_equivalent, plan_has_ended
from spend_app.plans_value_groups import canonical_tool_key as _subscription_tool_key
from spend_app.plans_value_periods import accrue_term_cost
from spend_app.opencode_providers import provider_tool_color, provider_tool_name
from spend_app import reading_age
from spend_app.usage_rollup import HOUR_US, CacheReadings, segments


CENTS = Decimal("0.01")
IDLE_PEAK_PCT = Decimal("1")
_MEMO: dict[str, OrderedDict[tuple, object]] = {}
_MEMO_LOCK = threading.Lock()
_MEMO_INFLIGHT: dict[tuple[str, tuple], threading.Event] = {}
_MEMO_ENTRIES_PER_NAME = 6
# One "enriched_hour" entry per hour of valued events, shared by every window that covers it:
# enough for a two-day window plus its edges, and no more than one copy of each hour.
_MEMO_ENTRY_LIMITS = {
    "enriched_hour": 50, "usage_slice": 2048, "detail_slice": 2048,
    "native_slice": 2048, "inventory_slice": 2048,
    "hud_slice": 96, "hud_lane_slice": 512, "pace_slice": 256,
}
# Cap both entries and retained contents. Dense hours and high-cardinality
# histories must not be able to turn the small-window cache into an event log.
_MEMO_BUDGETS = {
    "enriched_hour": 24000,
    "usage_slice": 1250000,
    "detail_slice": 150000,
    "native_slice": 1800000,
    "inventory_slice": 75000,
    "hud_slice": 24000,
    "hud_lane_slice": 48000,
    "pace_slice": 256,
}
_MEMO_WEIGHTS: dict[str, dict[tuple, int]] = {}
_MEMO_TOTAL: dict[str, int] = {}


def _forget_weight(name, key):
    if name in _MEMO_WEIGHTS:
        _MEMO_TOTAL[name] -= _MEMO_WEIGHTS[name].pop(key, 0)


def _memo_snapshot(name, keys):
    """Keep references to hits this request will need before admitting any misses.

    A sequential scan larger than the LRU can otherwise evict each later
    hit just before visiting it. Only retain exact keys from this snapshot.
    No database read or waiting on an in-flight key happens under the lock.
    """
    with _MEMO_LOCK:
        bucket = _MEMO.get(name)
        return {k: bucket[k] for k in keys if k in bucket} if bucket else {}


def _memo(name: str, key: tuple, compute, *, weight=None):
    """Reuse a derived value while its data fingerprint is unchanged.

    The fingerprint (row counts, ids, ingest stamps and token/cost sums over the
    exact range) is recomputed on every request, so a value is only reused when
    the underlying rows are identical. A few entries per name are kept so two
    viewers on different windows (whose heatmap ranges differ) do not evict
    each other every refresh; memory stays bounded.
    """
    inflight_key = (name, key)
    while True:
        with _MEMO_LOCK:
            bucket = _MEMO.get(name)
            if bucket is not None and key in bucket:
                bucket.move_to_end(key)
                return bucket[key]
            waiter = _MEMO_INFLIGHT.get(inflight_key)
            if waiter is None:
                waiter = threading.Event()
                _MEMO_INFLIGHT[inflight_key] = waiter
                is_leader = True
            else:
                is_leader = False
        if is_leader:
            break
        # A slow leader still owns this key. Only the leader can publish
        # or signal completion, even when a report takes over 30 seconds.
        waiter.wait(timeout=30.0)

    try:
        value = compute()
        cost = weight(value) if weight is not None else 0
        budget = _MEMO_BUDGETS.get(name)
        if budget is not None and cost > budget:
            return value
        with _MEMO_LOCK:
            bucket = _MEMO.setdefault(name, OrderedDict())
            if budget is not None:
                _forget_weight(name, key)
                _MEMO_WEIGHTS.setdefault(name, {})[key] = cost
                _MEMO_TOTAL[name] = _MEMO_TOTAL.get(name, 0) + cost
            bucket[key] = value
            bucket.move_to_end(key)
            while len(bucket) > _MEMO_ENTRY_LIMITS.get(name, _MEMO_ENTRIES_PER_NAME) or (
                budget is not None and _MEMO_TOTAL[name] > budget
            ):
                dropped, _ = bucket.popitem(last=False)
                _forget_weight(name, dropped)
        return value
    finally:
        with _MEMO_LOCK:
            done = _MEMO_INFLIGHT.pop(inflight_key, None)
        if done is not None:
            done.set()


def reset_memo() -> None:
    with _MEMO_LOCK:
        _MEMO.clear()
        _MEMO_TOTAL.clear()
        _MEMO_WEIGHTS.clear()
    with _SUMMARY_REQUESTS_LOCK:
        _SUMMARY_REQUESTS.clear()


def evict_database_memo(database_path: Path | str) -> int:
    """Drop all cached entries belonging to a specific SQLite database path."""
    targets = {str(database_path), str(Path(database_path).resolve())}
    removed = 0
    with _MEMO_LOCK:
        for name, bucket in _MEMO.items():
            dead = [k for k in bucket if k and str(k[0]) in targets]
            for k in dead:
                bucket.pop(k, None)
                _forget_weight(name, k)
                removed += 1
    return removed


_SUMMARY_REQUESTS: dict[tuple[str, str], list[float]] = {}
_SUMMARY_REQUESTS_LOCK = threading.Lock()
SUMMARY_WARM_WINDOW_SECONDS = 120
SUMMARY_WARM_MIN_REQUESTS = 2


def data_clock(database_path: Path, cadence_seconds: int, now: datetime | None = None) -> datetime:
    """The instant the local data describes: the latest completed ingest cycle.

    Rows only enter the database through ingest cycles and every row's
    ``occurred_at`` precedes the cycle that wrote it, so a window ending at the
    last cycle's finish time contains every ingested row and nothing can be
    missing from it. Every request between two cycles therefore shares one
    clock, which lets viewers and the pre-warm job reuse a single computation.
    When no cycle has completed recently (fresh database, or ingest has
    stalled) the real clock is used so windows keep advancing and the stale
    status is computed against the present.
    """
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    try:
        with connect_readonly(database_path) as connection:
            latest = connection.execute(
                "SELECT MAX(finished_at) FROM ingest_runs WHERE status IN ('success', 'partial')"
            ).fetchone()[0]
    except Exception:
        return moment
    finished = _parse(latest) if latest else None
    if now is None:
        # A pass finishes every cadence whatever its sources wrote, and every row is committed
        # by then, so the last finished pass is as good a clock as the last run that wrote one.
        from spend_app import freshness

        alive = freshness.last_pass(database_path)
        if alive is not None and (finished is None or alive > finished):
            finished = alive
    if finished is None:
        return moment
    fresh_within = timedelta(seconds=max(60, cadence_seconds * 4))
    if finished > moment or moment - finished > fresh_within:
        if now is None and os.getenv("BURNRATE_CENTRAL_SERVER", "").strip().lower() in {"1", "true", "yes"}:
            step = max(1, int(cadence_seconds or 15))
            quantized_ts = (int(moment.timestamp()) // step) * step
            return datetime.fromtimestamp(quantized_ts, tz=UTC)
        return moment
    return finished


def record_summary_request(window_key: str, tool: str) -> None:
    with _SUMMARY_REQUESTS_LOCK:
        now = time_module.monotonic()
        key = (canonicalize_window(window_key), tool)
        seen = _SUMMARY_REQUESTS.pop(key, [])
        while _SUMMARY_REQUESTS:
            oldest = next(iter(_SUMMARY_REQUESTS))
            if len(_SUMMARY_REQUESTS) < 128 and _SUMMARY_REQUESTS[oldest][-1] >= now - SUMMARY_WARM_WINDOW_SECONDS:
                break
            del _SUMMARY_REQUESTS[oldest]
        _SUMMARY_REQUESTS[key] = seen
        seen.append(now)
        del seen[:-SUMMARY_WARM_MIN_REQUESTS]


def recently_requested_summaries(within_seconds: int = SUMMARY_WARM_WINDOW_SECONDS) -> list[tuple[str, str]]:
    """Windows a viewer is actually watching.

    A viewer polls every cadence, so it asks for the same window at least twice
    inside the warm window; a single one-off request (a probe, a script) must
    not make every following ingest cycle pre-compute that window.
    """
    cutoff = time_module.monotonic() - within_seconds
    with _SUMMARY_REQUESTS_LOCK:
        return sorted(
            key
            for key, seen in _SUMMARY_REQUESTS.items()
            if sum(1 for stamp in seen if stamp >= cutoff) >= SUMMARY_WARM_MIN_REQUESTS
        )


def _summary_state_fingerprint(connection, window: ResolvedWindow, tool: str) -> tuple:
    """Everything a summary depends on besides the rate card and the clock."""
    return (
        _range_fingerprint(connection, window.start, window.end, tool),
        # The navigation, plan comparison and fallback heatmap also read
        # days outside the selected window. A backfill can change any of them.
        _table_activity_stamp(connection),
        tuple(
            connection.execute(
                "SELECT (SELECT COUNT(*) FROM quotas), "
                "(SELECT MAX(id) FROM quotas), "
                "(SELECT MAX(polled_at) FROM quotas)"
            ).fetchone()
        ),
        tuple(
            tuple(row)
            for row in connection.execute(
                "SELECT id, name, model_key, state, started_at, last_seen_at FROM agent_runs ORDER BY id"
            )
        ),
        tuple(
            connection.execute(
                "SELECT (SELECT MAX(id) FROM ingest_runs), "
                "(SELECT MAX(finished_at) FROM ingest_runs)"
            ).fetchone()
        ),
        pace_fingerprint(connection),
        alert_fingerprint(connection),
        machines_fingerprint(connection),
    )


def aggregate_summary_cached(
    *,
    database_path: Path,
    pricing: PricingEngine,
    window_key: str,
    tool: str,
    timezone: str,
    cache_threshold: float,
    cadence_seconds: int = 900,
    now: datetime | None = None,
    machine: str = "all",
) -> dict:
    """``aggregate_summary`` shared across requests with the same clock and data.

    The key holds the quantised ``now`` and a fingerprint of every table the
    payload reads, so a reused payload is byte-identical to what a fresh
    computation would produce for that instant.
    """
    now = (now or datetime.now(UTC)).astimezone(UTC)
    pricing = _snapshot_pricing(pricing)
    window = resolve_window(window_key, now=now, timezone=timezone)
    with connect_readonly(database_path) as connection:
        window = _actualize_all_window(connection, window, timezone)
        fingerprint = _summary_state_fingerprint(connection, window, tool)
        machines = list_machines(connection, now=now)
    key = (
        str(database_path),
        pricing_digest(pricing),
        window.key,
        tool,
        machine,
        timezone,
        float(cache_threshold),
        int(cadence_seconds),
        _iso(now),
        fingerprint,
    )
    # _memo already coalesces identical reads. A viewer of another range
    # need not wait for a background computation on a different key.
    payload = _memo(
        "summary",
        key,
        lambda: aggregate_summary(
            database_path=database_path,
            pricing=pricing,
            window_key=window_key,
            tool=tool,
            timezone=timezone,
            cache_threshold=cache_threshold,
            cadence_seconds=cadence_seconds,
            now=now,
            machine=machine,
        ),
    )
    return {**payload, "machines": machines} if isinstance(payload, dict) else payload


def _range_fingerprint(connection, start: datetime, end: datetime, tool: str) -> tuple:
    buckets = tuple(
        connection.execute(
            "SELECT COUNT(*), MAX(id), MAX(ingested_at), SUM(cost_usd) FROM provider_cost_buckets "
            "WHERE starting_at < ? AND ending_at > ?",
            (_iso(end), _iso(start)),
        ).fetchone()
    )
    subscriptions = tuple(
        tuple(row) for row in connection.execute("SELECT * FROM subscriptions ORDER BY id")
    )
    plans = tuple(tuple(row) for row in connection.execute("SELECT * FROM subscription_plans ORDER BY id"))
    revisions = usage_cache_revision(connection, start, end)
    if has_usage_cache_revisions(connection):
        return ("rev", revisions), buckets, subscriptions, plans
    tool_sql = "" if tool == "all" else " AND tool_key = ?"
    params = _epoch_params(start, end, tool)
    usage = tuple(
        connection.execute(
            "SELECT COUNT(*), MAX(id), MAX(ingested_at), SUM(input_tokens), SUM(cached_input_tokens), "
            "SUM(cache_write_tokens), SUM(cache_write_1h_tokens), SUM(output_tokens), SUM(cost_usd), "
            "SUM(computed_cost_usd), SUM(is_exact) FROM usage_events "
            "WHERE occurred_epoch_us IS NOT NULL AND occurred_epoch_us >= ? AND occurred_epoch_us < ?" + tool_sql,
            params,
        ).fetchone()
    )
    unpriced = tuple(
        connection.execute(
            "SELECT COUNT(*), MAX(id), MAX(ingested_at), SUM(input_tokens), SUM(cached_input_tokens), "
            "SUM(cache_write_tokens), SUM(output_tokens), SUM(cost_usd), SUM(unclassified_tokens), "
            "SUM(telemetry_complete) FROM unpriced_usage_events "
            "WHERE occurred_epoch_us IS NOT NULL AND occurred_epoch_us >= ? AND occurred_epoch_us < ?" + tool_sql,
            params,
        ).fetchone()
    )
    return usage, unpriced, buckets, subscriptions, plans, revisions
WINDOW_ALIASES = {
    "7d": "1w",
    "30d": "1mo",
    "MTD": "mtd",
    "YTD": "ytd",
    "All": "all",
}
WINDOW_SPECS: dict[str, tuple[timedelta | None, int, str, str]] = {
    "15m": (timedelta(minutes=15), 15, "min", "15m"),
    "30m": (timedelta(minutes=30), 15, "min", "30m"),
    "1h": (timedelta(hours=1), 20, "min", "1h"),
    "3h": (timedelta(hours=3), 18, "hour", "3h"),
    "6h": (timedelta(hours=6), 24, "hour", "6h"),
    "12h": (timedelta(hours=12), 24, "hour", "12h"),
    "1d": (timedelta(days=1), 24, "hour", "1d"),
    "1w": (timedelta(days=7), 28, "day", "1w"),
    "1mo": (timedelta(days=30), 30, "day", "1mo"),
    "mtd": (None, 28, "day", "MTD"),
    "ytd": (None, 32, "week", "YTD"),
    "all": (None, 32, "week", "All"),
}
TOOL_NAMES = {
    "claude-code": "Claude Code",
    "codex": "Codex",
    "cursor": "Cursor",
    "grok": "SuperGrok",
    "openrouter": "OpenRouter",
    "deepseek": "DeepSeek",
    "opencode": "OpenCode",
    "opencode-go": "OpenCode Go",
    "zcode": "ZCode",
    "xai": "Direct xAI",
    "antigravity": "Antigravity",
    "muse": "Muse Code",
    "copilot": "GitHub Copilot",
    "qoder": "Qoder",
    "minimax": "MiniMax Agent",
}
TOOL_COLORS = {
    "claude-code": "#9b7bff",
    "codex": "#78a8f8",
    "cursor": "#d9a441",
    "grok": "#5cd6e8",
    "opencode": "#63c689",
    "opencode-go": "#3fb4a0",
    "zcode": "#f28c45",
    "openrouter": "#565d69",
    "deepseek": "#4d6bfe",
    "xai": "#5cd6e8",
    "antigravity": "#4aa5ff",
    "muse": "#6c8cff",
    "copilot": "#3b4354",
    "qoder": "#0d9488",
    "minimax": "#e11d48",
}
PROVIDER_META = {
    "claude-code": {
        "providerKey": "claude-code",
        "providerName": "Claude Code",
        "plan": "Claude Max",
        "isPayg": False,
    },
    "grok": {
        "providerKey": "grok",
        "providerName": "Grok Build",
        "plan": "SuperGrok Heavy",
        "isPayg": False,
    },
    "codex": {
        "providerKey": "codex",
        "providerName": "Codex",
        "plan": "ChatGPT Pro",
        "isPayg": False,
    },
    "opencode": {
        "providerKey": "opencode",
        "providerName": "Z.AI Coding Plan",
        "plan": "Max",
        "isPayg": False,
    },
    "openrouter": {
        "providerKey": "openrouter",
        "providerName": "OpenRouter",
        "plan": "Pay as you go",
        "isPayg": True,
    },
    "deepseek": {
        "providerKey": "deepseek",
        "providerName": "DeepSeek",
        "plan": "Pay as you go",
        "isPayg": True,
    },
    "xai": {
        "providerKey": "xai",
        "providerName": "Direct xAI",
        "plan": "Pay as you go",
        "isPayg": True,
    },
    "muse": {
        "providerKey": "muse",
        "providerName": "Muse Code",
        "plan": "Power Usage",
        "isPayg": False,
    },
    "opencode-go": {
        "providerKey": "opencode-go",
        "providerName": "OpenCode Go",
        "plan": "Go",
        "isPayg": False,
    },
    "antigravity": {
        "providerKey": "antigravity",
        "providerName": "Antigravity",
        "plan": "Google AI",
        "isPayg": False,
    },
}
SUMMARY_CAPACITY_PROVIDERS = (
    "claude-code",
    "grok",
    "codex",
    "antigravity",
    "opencode",
    "muse",
    "openrouter",
)
# Account-balance lanes (BALANCE_PROVIDERS imported from capacity_forecast).
UNAVAILABLE_QUOTA_REASON = "no persisted quota snapshot"
MODEL_NAMES = {
    "gpt-6.3-astra": "GPT-6.3 Astra",
    "gpt-6.2-astra": "GPT-6.2 Astra",
    "gpt-6.2-sol": "GPT-6.2 Sol",
    "gpt-6-astra": "GPT-6 Astra",
    "gpt-6.1-sol": "GPT-6.1 Sol",
    "gpt-6.1-terra": "GPT-6.1 Terra",
    "gpt-6-sol": "GPT-6 Sol",
    "gpt-6-luna": "GPT-6 Luna",
    "gpt-5.6-sol": "GPT-5.6 Sol",
    "gpt-5.6-terra": "GPT-5.6 Terra",
    "gpt-5.6-luna": "GPT-5.6 Luna",
    "codex-auto-review": "Codex Auto Review",
    "claude-fable-5-2": "Claude Fable 5.2",
    "claude-fable-5-1": "Claude Fable 5.1",
    "claude-fable-5": "Claude Fable 5",
    "claude-mythos-5-2": "Claude Mythos 5.2",
    "claude-mythos-5-1": "Claude Mythos 5.1",
    "claude-mythos-5": "Claude Mythos 5",
    "claude-opus-5-5": "Claude Opus 5.5",
    "claude-sonnet-5-5": "Claude Sonnet 5.5",
    "claude-haiku-5-5": "Claude Haiku 5.5",
    "claude-opus-5": "Claude Opus 5",
    "claude-sonnet-5": "Claude Sonnet 5",
    "claude-opus-4-8": "Claude Opus 4.8",
    "claude-haiku-4-5": "Claude Haiku 4.5",
    "claude-haiku-4-5-20251001": "Claude Haiku 4.5",
    "gemini-4-neon": "Gemini 4 Neon",
    "gemini-4-hydrogen": "Gemini 4 Hydrogen",
    "gemini-4-carbon": "Gemini 4 Carbon",
    "gemini-4-argon": "Gemini 4 Argon",
    "antigravity:gemini-4-neon": "Antigravity Gemini 4 Neon",
    "antigravity:gemini-4-hydrogen": "Antigravity Gemini 4 Hydrogen",
    "antigravity:gemini-4-carbon": "Antigravity Gemini 4 Carbon",
    "antigravity:gemini-4-argon": "Antigravity Gemini 4 Argon",
    "opencode:glm-5.4": "OpenCode GLM 5.4",
    "opencode-go:glm-5.4": "OpenCode Go GLM 5.4",
    "openrouter:z-ai/glm-5.4": "OpenRouter GLM 5.4",
    "openrouter:glm-5.4": "OpenRouter GLM 5.4",
    "zcode:glm-5.4": "ZCode GLM 5.4",
    "opencode:glm-5.3": "OpenCode GLM 5.3",
    "zcode:glm-5.3": "ZCode GLM 5.3",
    "supergrok:grok-4.6": "SuperGrok Grok 4.6",
    "supergrok:grok-4.7": "SuperGrok Grok 4.7",
    "supergrok:grok-4.7-build": "SuperGrok Grok 4.7 Build",
    "cursor:grok-4.6": "Cursor Grok 4.6",
    "cursor:gemini-3.7-flash": "Cursor Gemini 3.7 Flash",
    "cursor:gemini-3.8-flash": "Cursor Gemini 3.8 Flash",
    "opencode:glm-5.3-flash": "OpenCode GLM 5.3 Flash",
    "openrouter:glm-5.3-flash": "OpenRouter GLM 5.3 Flash",
    "zcode:glm-5.3-flash": "ZCode GLM 5.3 Flash",
    "antigravity:gemini-3.8-flash": "Antigravity Gemini 3.8 Flash",
    "muse:muse-spark-1.3": "Muse Spark 1.3",
    "muse:muse-spark-1.2": "Muse Spark 1.2",
    "muse:muse-spark-1.1": "Muse Spark 1.1",
    "muse:muse-wonder": "Muse Wonder",
    "muse:muse-wonder-full": "Muse Wonder Full",
    "muse:muse-glimmer": "Muse Glimmer",
    "muse:muse-ember-1.1": "Muse Ember 1.1",
    "muse:muse-ember-1.0": "Muse Ember 1.0",
    "copilot:mai-code-2-flash": "Copilot MAI Code 2 Flash",
    "openrouter:qwen/qwen4-35b-a3b": "OpenRouter Qwen4 35B A3B",
    "openrouter:qwen/qwen4-max": "OpenRouter Qwen4 Max",
    "openrouter:minimax/minimax-m4": "OpenRouter MiniMax M4",
    "minimax:minimax-m4": "MiniMax M4",
    "minimax:minimax-m3.1-flash": "MiniMax M3.1 Flash",
    "qoder:qwen4-max": "Qoder Qwen4 Max",
    "qoder:minimax-m4": "Qoder MiniMax M4",
    "qoder:mimo-v2.6-pro": "Qoder MiMo V2.6 Pro",
    "openrouter:xiaomi/mimo-v2.6-pro": "OpenRouter MiMo V2.6 Pro",
    "openrouter:xiaomi/mimo-v2.6-flash": "OpenRouter MiMo V2.6 Flash",
    "openrouter:deepseek/deepseek-v4.1-flash-1017": "OpenRouter DeepSeek V4.1 Flash",
}
MODEL_REPORTING_ALIASES = {
    # Flash vs Flash High is a thinking/effort label on the same model.
    # Combine them for reporting while the raw events keep their original key.
    "antigravity:gemini-3.8-flash-high": "antigravity:gemini-3.8-flash",
    "cursor:gemini-3.8-flash-high": "cursor:gemini-3.8-flash",
}
COVERAGE_TARGETS = (
    ("codex", "gpt-6-astra", "GPT-6 Astra"),
    ("claude-code", "claude-opus-5", "Claude Opus 5"),
    ("codex", "gpt-5.6-sol", "Codex Sol"),
    ("codex", "gpt-5.6-terra", "Codex Terra"),
    ("codex", "gpt-5.6-luna", "Codex Luna"),
    ("grok", "supergrok:grok-4.6", "SuperGrok Grok 4.6"),
    ("xai", "xai:grok-4.6", "Direct xAI Grok 4.6"),
    ("cursor", "cursor:grok-4.6", "Cursor Grok 4.6"),
    ("cursor", "cursor:gemini-3.7-flash", "Cursor Gemini 3.7 Flash"),
    ("cursor", "cursor:gemini-3.8-flash", "Cursor Gemini 3.8 Flash"),
    ("cursor", "cursor:composer-2.5", "Cursor Composer 2.5"),
    ("opencode", "opencode:glm-5.3-flash", "OpenCode GLM 5.3 Flash"),
    ("zcode", "zcode:glm-5.3-flash", "ZCode GLM 5.3 Flash"),
    ("zcode", "zcode:glm-5.3", "ZCode GLM 5.3"),
    ("openrouter", "openrouter:glm-5.3-flash", "OpenRouter GLM 5.3 Flash"),
    ("antigravity", "antigravity:gemini-3.8-flash", "Antigravity Gemini 3.8 Flash"),
    ("antigravity", "antigravity:gemini-3.7-flash", "Antigravity Gemini 3.7 Flash"),
    ("antigravity", "antigravity:gemini-3.6-flash", "Antigravity Gemini 3.6 Flash"),
    ("antigravity", "antigravity:gemini-3.1-pro", "Antigravity Gemini 3.1 Pro"),
    ("antigravity", "antigravity:claude-4.6", "Antigravity Claude 4.6"),
    ("antigravity", "antigravity:gpt-oss-120b", "Antigravity GPT-OSS 120B"),
)
CAPACITY_LIMIT_ORDER = {
    "claude-code": ("5h", "weekly", "weekly-fable"),
    "antigravity": ("gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly"),
    "opencode": ("5h", "weekly"),
    "muse": ("5h", "weekly"),
    "opencode-go": ("5h", "weekly", "monthly"),
    "openrouter": ("balance",),
    "deepseek": ("balance",),
}
MIX_KEYS = (
    ("cached_input", "Cached input"),
    ("fresh_input", "Fresh input"),
    ("output", "Output"),
)


def display_model(model_key: str) -> str:
    if model_key in MODEL_NAMES:
        return MODEL_NAMES[model_key]
    if model_key.startswith("cursor:"):
        return "Cursor " + model_key.split(":", 1)[1].replace("-", " ").title()
    if model_key.startswith("opencode:"):
        return "OpenCode " + model_key.split(":", 1)[1].replace("-", " ").upper()
    if model_key.startswith("opencode-go:"):
        return "OpenCode Go " + model_key.split(":", 1)[1].replace("-", " ").upper()
    if model_key.startswith("openrouter:"):
        return "OpenRouter " + model_key.split(":", 1)[1].replace("-", " ").upper()
    if model_key.startswith("zcode:"):
        return "ZCode " + model_key.split(":", 1)[1].replace("-", " ").upper()
    if model_key.startswith("supergrok:"):
        return "SuperGrok " + model_key.split(":", 1)[1].replace("-", " ").title()
    if model_key.startswith("antigravity:"):
        return "Antigravity " + model_key.split(":", 1)[1].replace("-", " ").title()
    if model_key.startswith("muse:"):
        slug = model_key.split(":", 1)[1].replace("-", " ").title()
        return slug if slug.startswith("Muse ") else "Muse " + slug
    if model_key.startswith("copilot:"):
        return "Copilot " + model_key.split(":", 1)[1].replace("-", " ").title()
    if model_key.startswith("qoder:"):
        return "Qoder " + model_key.split(":", 1)[1].replace("-", " ").title()
    if model_key.startswith("minimax:"):
        slug = model_key.split(":", 1)[1].replace("-", " ").title()
        return slug if slug.startswith("Minimax ") else "MiniMax " + slug
    return model_key


def reporting_model_key(model_key: str) -> str:
    return MODEL_REPORTING_ALIASES.get(model_key, model_key)


def reporting_model_keys(model_key: str) -> set[str]:
    canonical = reporting_model_key(model_key)
    return {
        raw_key
        for raw_key in {canonical, *MODEL_REPORTING_ALIASES}
        if reporting_model_key(raw_key) == canonical
    }


def canonicalize_window(key: str) -> str:
    return WINDOW_ALIASES.get(key, key)


@dataclass(frozen=True)
class ResolvedWindow:
    key: str
    label: str
    start: datetime
    end: datetime
    bucket_count: int
    unit: str
    previous_start: datetime
    previous_end: datetime
    previous_label: str


@dataclass(slots=True)
class TokenMix:
    cached: int = 0
    fresh: int = 0
    writes: int = 0
    output: int = 0
    unclassified: int = 0
    telemetry_complete: bool = True

    @property
    def measured(self) -> int:
        return self.cached + self.fresh + self.writes + self.output + self.unclassified

    def add_event(self, event: dict) -> None:
        self.cached += int(event.get("cached_input_tokens") or 0)
        self.fresh += _fresh(event)
        self.writes += int(event.get("cache_write_tokens") or 0)
        self.output += int(event.get("output_tokens") or 0)
        self.unclassified += int(event.get("unclassified_tokens") or 0)
        if not event.get("telemetry_complete", True):
            self.telemetry_complete = False


@dataclass(slots=True)
class TrackedParts:
    """Three separate economic quantities over one window/scope (contract 4.1).

    ``priced`` + ``published`` form the API-equivalent reference usage value.
    ``subscriptions`` is configured calendar accrual and is NEVER part of the
    usage value; ``reported_charges`` are provider-reported amounts treated as
    authoritative at their reported scope, kept separate from both.
    """

    priced: Decimal = Decimal(0)
    published: Decimal = Decimal(0)
    subscriptions: Decimal = Decimal(0)
    complete: bool = True
    tokens: int = 0
    records: int = 0
    valued_records: int = 0
    session_ids: set[str] = field(default_factory=set)
    # model_key -> rows lacking a price or enough telemetry to value. Non-empty implies
    # complete is False; surfaced so the UI can name what is missing instead
    # of hiding the known total.
    unpriced_models: dict[str, int] = field(default_factory=dict)
    unpriced_tokens: int = 0

    @property
    def known(self) -> Decimal | None:
        return self.usage_value

    @property
    def usage_value(self) -> Decimal | None:
        if self.records and not self.valued_records:
            return None
        return self.priced + self.published

    def note_unpriced(self, tokens: int, model: str | None) -> None:
        self.unpriced_tokens += max(0, int(tokens))
        if model:
            self.unpriced_models[model] = self.unpriced_models.get(model, 0) + 1

    @property
    def sessions(self) -> int:
        return len(self.session_ids)


def resolve_window(key: str, *, now: datetime, timezone: str) -> ResolvedWindow:
    canonical = canonicalize_window(key)
    if canonical not in WINDOW_SPECS:
        raise ValueError(f"unsupported spend window: {key}")
    duration, bucket_count, unit, label = WINDOW_SPECS[canonical]
    zone = ZoneInfo(timezone)
    local_now = now.astimezone(zone)
    if duration is not None:
        # Fixed-duration controls are elapsed UTC durations: 1d is exactly 24
        # hours, even across a DST transition.
        start_local = (now.astimezone(UTC) - duration).astimezone(zone)
        previous_label = f"vs prior {label}"
    elif canonical == "mtd":
        start_local = _month_start_utc(now, zone)
        previous_label = "vs last month"
    elif canonical == "ytd":
        start_local = datetime(local_now.year, 1, 1, tzinfo=zone)
        previous_label = f"vs {local_now.year - 1}"
    else:
        start_local = datetime(1970, 1, 1, tzinfo=zone)
        previous_label = "all recorded time"
    if canonical in {"mtd", "ytd"}:
        # The previous period is the immediately preceding comparable
        # calendar span (the whole prior month / prior calendar year), not an
        # equal count of wall days.
        prior = previous_calendar_period(canonical, now, zone)
        previous_start, previous_end = prior.start, prior.end
        previous_label = f"{previous_label} (prior full period)"
    else:
        span = local_now.astimezone(UTC) - start_local.astimezone(UTC)
        previous_end = start_local.astimezone(UTC)
        previous_start = previous_end - span
    return ResolvedWindow(
        key=canonical,
        label=label,
        start=start_local.astimezone(UTC),
        end=local_now.astimezone(UTC),
        bucket_count=bucket_count,
        unit=unit,
        previous_start=previous_start.astimezone(UTC),
        previous_end=previous_end.astimezone(UTC),
        previous_label=previous_label,
    )


def _parse(value: str) -> datetime:
    parsed = parse_utc(value)
    if parsed is None:
        raise ValueError(f"unparseable timestamp: {value!r}")
    return parsed


def _round_cents(value: Decimal) -> Decimal:
    return value.quantize(CENTS, rounding=ROUND_HALF_UP)


def _money(value: Decimal | None) -> float | None:
    if value is None:
        return None
    return float(value)


def _fresh(event: dict) -> int:
    inp = event.get("input_tokens") or 0
    cached = event.get("cached_input_tokens") or 0
    if type(inp) is not int:
        inp = int(inp)
    if type(cached) is not int:
        cached = int(cached)
    diff = inp - cached
    return diff if diff > 0 else 0


def _measured(event: dict) -> int:
    inp = event.get("input_tokens") or 0
    cached = event.get("cached_input_tokens") or 0
    writes = event.get("cache_write_tokens") or 0
    out = event.get("output_tokens") or 0
    unclass = event.get("unclassified_tokens") or 0
    if (
        type(inp) is not int
        or type(cached) is not int
        or type(writes) is not int
        or type(out) is not int
        or type(unclass) is not int
    ):
        inp = int(inp)
        cached = int(cached)
        writes = int(writes)
        out = int(out)
        unclass = int(unclass)
    base = inp if inp >= cached else cached
    return base + writes + out + unclass


def _event_is_exact(event: dict) -> bool:
    """Invoice-exact only when the source and the price card both are.

    Tool-family membership is not enough: owner-asserted Codex cards
    (auto-review, Daybreak) must render ≈ even though tool_key is codex.
    """
    if event.get("source") in ORGANIZATION_SOURCES and "computed_total" in event:
        if event.get("computed_total") is None and event.get("cost_usd") is None:
            return False
    price = event.get("price")
    if price is None:
        model_key = event.get("model_key")
        when = event.get("when")
        pricing = event.get("_pricing")
        if model_key and when is not None and pricing is not None:
            try:
                price = pricing.resolve(model_key, when)
            except Exception:
                return False
        else:
            return False
    if getattr(price, "owner_asserted", False) or not getattr(price, "is_exact", False):
        return False
    return event.get("source") in EXACT_USAGE_SOURCES


def _earliest_usage_at(connection) -> str | None:
    # A fractional ISO timestamp sorts before the whole second ending
    # in Z. Match the integer range queries and their visible rows.
    first = connection.execute(
        """
        SELECT MIN(value) FROM (
            SELECT MIN(occurred_epoch_us) AS value FROM usage_events
            UNION ALL
            SELECT MIN(occurred_epoch_us) FROM unpriced_usage_events e
            WHERE NOT EXISTS (SELECT 1 FROM usage_events p WHERE p.raw_id=e.raw_id)
        )
        """
    ).fetchone()[0]
    return _iso(from_epoch_micros(first)) if first is not None else None


def _actualize_all_window(connection, window: ResolvedWindow, timezone: str) -> ResolvedWindow:
    if window.key != "all":
        return window
    earliest = _earliest_usage_at(connection)
    subscription = connection.execute("SELECT MIN(start_date) FROM subscriptions").fetchone()[0]
    starts: list[datetime] = []
    if earliest:
        starts.append(_parse(earliest))
    if subscription:
        starts.append(
            datetime.combine(date.fromisoformat(subscription), time.min, ZoneInfo(timezone)).astimezone(UTC)
        )
    start = min(starts) if starts else window.end
    span = window.end - start
    return ResolvedWindow(
        key=window.key,
        label=window.label,
        start=start,
        end=window.end,
        bucket_count=window.bucket_count,
        unit=window.unit,
        previous_start=start - span,
        previous_end=start,
        previous_label=window.previous_label,
    )


def _subscription_cost(
    connection,
    start: datetime,
    end: datetime,
    timezone: str,
    *,
    cap_date: date | None = None,
) -> tuple[Decimal, dict[str, Decimal]]:
    zone = ZoneInfo(timezone)
    effective_end = min(end, local_day(cap_date, zone).end) if cap_date is not None else end
    if effective_end <= start:
        return Decimal(0), {}
    by_tool: dict[str, Decimal] = defaultdict(Decimal)
    for row in effective_terms(connection):
        if Decimal(str(row["amount_usd"])) <= 0:
            continue
        accrued = accrue_term_cost(
            row["amount_usd"],
            row["cadence"],
            date.fromisoformat(row["start_date"]),
            date.fromisoformat(row["end_date"]) if row["end_date"] else None,
            start,
            effective_end,
            zone,
        )
        if accrued:
            by_tool[_subscription_tool_key(row["tool_key"])] += accrued
    return sum(by_tool.values(), Decimal(0)), dict(by_tool)


def _load_cost_buckets(connection, start: datetime, end: datetime, machine: str = "all") -> list[dict]:
    chosen: dict[str, dict] = {}
    for result in connection.execute(
        "SELECT source, raw_id, organization_scope, project_id, starting_at, ending_at, "
        "cost_usd, line_item, model_key, ingested_at "
        "FROM provider_cost_buckets "
        "WHERE (starting_at < ? AND ending_at > ?) "
        f"OR (organization_scope IS NOT NULL AND ({PROVIDER_COST_ID_SQL}) IN ("
        f"SELECT ({PROVIDER_COST_ID_SQL}) FROM provider_cost_buckets "
        "WHERE organization_scope IS NOT NULL AND starting_at < ? AND ending_at > ?"
        ")) ORDER BY id",
        (_iso(end), _iso(start), _iso(end), _iso(start)),
    ):
        row = dict(result)
        if machine != "all" and row_machine_id(row["raw_id"]) != machine:
            continue
        if _stored_cost(row["cost_usd"]) is None:
            continue
        key = verified_bucket_id(row) or row["raw_id"]
        if key not in chosen:
            chosen[key] = row
        elif any(
            row[field] != chosen[key][field]
            for field in ("cost_usd", "starting_at", "ending_at", "project_id", "line_item", "model_key")
        ):
            # A provider bucket's first reporter stays authoritative. Its own
            # corrections update its row without changing its original id.
            chosen[key]["conflicting"] = True
    return [
        row for row in chosen.values()
        if _parse(row["starting_at"]) < end and _parse(row["ending_at"]) > start
    ]


def _cost_buckets(
    connection, start: datetime, end: datetime, machine: str = "all", *, conflicts: list[str] | None = None,
) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = defaultdict(Decimal)
    for row in _load_cost_buckets(connection, start, end, machine):
        bucket_start = _parse(row["starting_at"])
        bucket_end = _parse(row["ending_at"])
        span = (bucket_end - bucket_start).total_seconds()
        if span <= 0:
            continue
        overlap = (min(end, bucket_end) - max(start, bucket_start)).total_seconds()
        if overlap <= 0:
            continue
        if conflicts is not None and row.get("conflicting"):
            conflicts.append(row["source"])
        totals[row["source"]] += Decimal(str(row["cost_usd"])) * Decimal(str(overlap / span))
    return dict(totals)


def _reported_charges_for_tool(authority: dict[str, Decimal], tool: str) -> float | None:
    if not authority:
        return None
    if tool == "all":
        return float(sum(authority.values(), Decimal(0)))
    if tool in authority:
        return float(authority[tool])
    from spend_app.providers import REGISTRY

    matched = [
        amount
        for source, amount in authority.items()
        if (spec := REGISTRY.get(source)) is not None and tool in spec.tool_keys
    ]
    return float(sum(matched, Decimal(0))) if matched else None


_DETAIL_SEEK_LIMIT = 256


def _iter_usage_table(
    connection, start, end, tool, machine, *, staged=False, projection=None, model=None, row_ids=None,
):
    """Yield ordered rows directly from SQLite, discarding other machines before allocation."""
    table = "unpriced_usage_events" if staged else "usage_events"
    fields = "*"
    if projection:
        # History folds need neither the original timestamps nor arbitrary
        # source metadata. Keep full rows for the shared-identity fallback.
        fields = (
            "source,tool_key,model_key,occurred_epoch_us,organization_scope,admin_request_count,"
            "input_tokens,cached_input_tokens,cache_write_tokens,cache_write_1h_tokens,output_tokens,cost_usd"
        )
        if projection in ("native", "native_credits"):
            fields += ",reasoning_tokens"
            if projection == "native_credits":
                fields += ",credit_usage"
        else:
            if projection != "pace":
                fields += ",session_id"
            if projection == "detail":
                fields += ",project"
            elif projection == "summary":
                fields += ",id"
            if not staged:
                fields += ",computed_cost_usd"
        if staged:
            fields += ",telemetry_complete,unclassified_tokens"
        if machine != "all":
            fields += ",raw_id"
    params = _epoch_params(start, end, tool)
    # The tool/model index omits time. Even an empty live edge can scan
    # a tool's entire history if SQLite chooses it over the range index.
    narrow = projection or end - start <= _SETTLED_WINDOW_MAX
    index = " INDEXED BY idx_usage_events_epoch" if narrow and not staged and tool != "all" else ""
    filters = ""
    if model is not None:
        aliases = sorted(reporting_model_keys(model))
        filters = f" AND model_key IN ({','.join('?' for _ in aliases)})"
        params.extend(aliases)
    if row_ids:
        # Keep the range and scope filters on this revision's primary-key
        # seeks. Padding IN with its last ID bounds the number of SQL shapes
        # to nine and never duplicates a result. Explicitly order time ties.
        index = " NOT INDEXED"
        slots = 1 << (len(row_ids) - 1).bit_length()
        params.extend(row_ids)
        params.extend([row_ids[-1]] * (slots - len(row_ids)))
        filters += f" AND event.id IN ({','.join('?' for _ in range(slots))})"
    cursor = connection.cursor()
    cursor.row_factory = None
    try:
        cursor.execute(
            f"SELECT {fields} FROM {table} AS event{index} "
            "WHERE occurred_epoch_us IS NOT NULL AND occurred_epoch_us >= ? AND occurred_epoch_us < ?"
            + (" AND tool_key = ?" if tool != "all" else "")
            + filters
            # Current upserts keep the tables mutually exclusive. The priced
            # copy takes precedence if a historical database still has both.
            + (" AND NOT EXISTS (SELECT 1 FROM usage_events AS priced WHERE priced.raw_id = event.raw_id)"
               if staged else "")
            + (" ORDER BY occurred_epoch_us, id" if row_ids else " ORDER BY occurred_epoch_us"),
            params,
        )
        columns = [d[0] for d in cursor.description]
        raw_id = columns.index("raw_id") if machine != "all" else None
        for values in cursor:
            if machine != "all" and row_machine_id(values[raw_id]) != machine:
                continue
            row = dict(zip(columns, values))
            if staged:
                row["when"] = from_epoch_micros(row["occurred_epoch_us"])
                cost = _stored_cost(row["cost_usd"])
                valid_cost = row["cost_usd"] is None or cost is not None
                row["cost_usd"] = cost
                row["telemetry_complete"] = (
                    valid_cost and bool(row.get("telemetry_complete", 1)) and not row["unclassified_tokens"]
                )
            yield row
    finally:
        cursor.close()


def _load_events(connection, start: datetime, end: datetime, tool: str, machine: str = "all") -> list[dict]:
    """Canonical usage events for the half-open window, in event order.

    Filtering and ordering use the canonical integer epoch column so mixed
    source precision never drops a within-second event, and cross-source
    duplicates of one verified provider event collapse into one measured
    event (account-scoped; suppressed copies reported, never summed).
    """
    rows = list(_iter_usage_table(connection, start, end, tool, machine))
    # usage_events.raw_id is UNIQUE; cross-source collapsing only applies when
    # organization buckets or Cursor dual-feed rows are present.
    if not any(_shared_candidate(row) for row in rows):
        return rows
    reconciled, _report = reconcile_events(rows)
    return [event.row for event in reconciled]


def _load_unpriced_events(connection, start: datetime, end: datetime, tool: str, machine: str = "all") -> list[dict]:
    return list(_iter_usage_table(connection, start, end, tool, machine, staged=True))


def _load_usage_events(connection, start: datetime, end: datetime, tool: str, machine: str = "all") -> tuple[list[dict], list[dict]]:
    """Resolve verified shared identities across priced and staged rows."""
    events = _load_events(connection, start, end, tool, machine)
    staged = _load_unpriced_events(connection, start, end, tool, machine)
    candidates = [event for event in chain(events, staged) if _shared_candidate(event)]
    if not candidates:
        return events, staged
    canonical, _ = reconcile_events(candidates)
    kept = {id(event.row) for event in canonical}
    return (
        [event for event in events if not _shared_candidate(event) or id(event) in kept],
        [event for event in staged if not _shared_candidate(event) or id(event) in kept],
    )


def _shared_candidate(event):
    return bool(event.get("organization_scope")) or event.get("source") in _CURSOR_EVENT_SOURCE_SET


def _epoch_params(start: datetime, end: datetime, tool: str) -> list[object]:
    params: list[object] = [epoch_micros(start), epoch_micros(end)]
    if tool != "all":
        params.append(tool)
    return params


def _coverage_inventory(connection, observations=None) -> list[dict]:
    observed_rows = (
        {
            "model_key": r.model, "tool_key": r.tool, "events": r.events,
            "incomplete": r.events if not r.complete else 0,
            "missingCost": r.missing_cost, "lastSeen": r.last_seen,
        }
        for r in observations
    ) if observations is not None else [
        dict(row)
        for row in connection.execute(
            """
            SELECT model_key,tool_key,SUM(events) AS events,
                   SUM(incomplete) AS incomplete,
                   SUM(missing_cost) AS missingCost,
                   MAX(last_seen) AS lastSeen
            FROM (
                SELECT model_key,tool_key,COUNT(*) AS events,0 AS incomplete,
                       0 AS missing_cost,MAX(occurred_at) AS last_seen
                FROM usage_events GROUP BY model_key,tool_key
                UNION ALL
                SELECT model_key,tool_key,COUNT(*) AS events,
                       SUM(CASE WHEN telemetry_complete=0 OR unclassified_tokens>0 THEN 1 ELSE 0 END) AS incomplete,
                       SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS missing_cost,
                       MAX(occurred_at) AS last_seen
                FROM unpriced_usage_events e
                WHERE NOT EXISTS (SELECT 1 FROM usage_events p WHERE p.raw_id=e.raw_id)
                GROUP BY model_key,tool_key
            )
            GROUP BY model_key,tool_key
            """
        )
    ]
    observed: dict[tuple[str, str], dict] = {}
    for row in observed_rows:
        model_key = reporting_model_key(row["model_key"])
        identity = (row["tool_key"], model_key)
        current = observed.get(identity)
        if current is None:
            observed[identity] = {**row, "model_key": model_key}
            continue
        current["events"] += row["events"]
        current["incomplete"] += row["incomplete"]
        current["missingCost"] += row["missingCost"]
        current["lastSeen"] = max(filter(None, (current["lastSeen"], row["lastSeen"])), default=None)
    output = []
    for tool_key, model_key, name in COVERAGE_TARGETS:
        row = observed.get((tool_key, model_key))
        output.append(
            {
                "tool": tool_key,
                "model": model_key,
                "name": name,
                "events": int(row["events"]) if row else 0,
                "lastSeen": row["lastSeen"] if row else None,
                "tokenStatus": (
                    "unavailable" if not row else "partial" if row["incomplete"] else "exact"
                ),
                "spendStatus": "unavailable" if not row or row["missingCost"] else "priced",
            }
        )
    return output


def _bucket_label(value: datetime, unit: str, zone: ZoneInfo) -> str:
    local = value.astimezone(zone)
    if unit in {"min", "hour"}:
        return local.strftime("%H:%M")
    return local.strftime("%b %d")


def _calendar_day_buckets(
    window: ResolvedWindow, zone: ZoneInfo
) -> list[tuple[datetime, datetime, str, str]]:
    start_local = window.start.astimezone(zone)
    end_local = window.end.astimezone(zone)
    current = datetime.combine(start_local.date(), time.min, zone)
    last = datetime.combine(end_local.date(), time.min, zone)
    output: list[tuple[datetime, datetime, str, str]] = []
    while current <= last:
        nxt = current + timedelta(days=1)
        bucket_start = max(current.astimezone(UTC), window.start)
        bucket_end = min(nxt.astimezone(UTC), window.end)
        if bucket_end > bucket_start:
            output.append(
                (
                    bucket_start,
                    bucket_end,
                    _iso(bucket_start),
                    current.strftime("%b %d"),
                )
            )
        current = nxt
    return output


_MIN_ALIGNED_SPLIT_SECONDS = 300


def _aligned_split_point(start: datetime, end: datetime, zone: ZoneInfo | None) -> datetime:
    """Split a calendar-day slice on a fixed binary subdivision of that local day.

    Splitting at the plain midpoint moves every interior boundary whenever the
    rolling window edge moves, so bars change without any new record. Snapping
    the split to 12:00, then 06:00/18:00, then 03:00/09:00/... keeps interior
    boundaries fixed while only the outermost partial edges roll.
    """
    span = end - start
    midpoint = start + span / 2
    if zone is None or span.total_seconds() <= 0:
        return midpoint
    local_start = start.astimezone(zone)
    day_start = datetime.combine(local_start.date(), time.min, zone)
    day_end = day_start + timedelta(days=1)
    level = timedelta(hours=12)
    while level.total_seconds() >= _MIN_ALIGNED_SPLIT_SECONDS:
        candidates: list[datetime] = []
        point = day_start + level
        while point < day_end:
            point_utc = point.astimezone(UTC)
            if start < point_utc < end:
                candidates.append(point_utc)
            point += level
        if candidates:
            return min(candidates, key=lambda item: abs((item - midpoint).total_seconds()))
        level /= 2
    return midpoint


def _resample_buckets(
    buckets: list[tuple[datetime, datetime, str, str]],
    count: int,
    zone: ZoneInfo | None = None,
) -> list[tuple[datetime, datetime, str, str]]:
    if not buckets or count <= 0:
        return buckets
    output = list(buckets)
    while len(output) < count:
        idx = max(range(len(output)), key=lambda i: (output[i][1] - output[i][0]).total_seconds())
        start, end, _iso_start, label = output[idx]
        span = end - start
        if span.total_seconds() <= 0:
            break
        mid = _aligned_split_point(start, end, zone)
        if mid <= start or mid >= end:
            break
        output[idx : idx + 1] = [
            (start, mid, _iso(start), label),
            (mid, end, _iso(mid), label),
        ]
    while len(output) > count:
        idx = min(
            range(len(output) - 1),
            key=lambda i: (output[i][1] - output[i][0] + output[i + 1][1] - output[i + 1][0]).total_seconds(),
        )
        left, right = output[idx], output[idx + 1]
        output[idx : idx + 2] = [(left[0], right[1], left[2], left[3])]
    return output


def _equal_slices(
    window: ResolvedWindow, zone: ZoneInfo, count: int
) -> list[tuple[datetime, datetime, str, str]]:
    span = window.end - window.start
    step = span / count if span.total_seconds() > 0 else timedelta(0)
    output: list[tuple[datetime, datetime, str, str]] = []
    current = window.start
    for index in range(count):
        nxt = window.start + step * (index + 1) if step else window.end
        if index == count - 1:
            nxt = window.end
        output.append((current, nxt, _iso(current), _bucket_label(current, window.unit, zone)))
        current = nxt
    return output


BucketSpec = tuple[datetime, datetime, str, str, str]
"""(start, end, start ISO, axis label, stable bucket key)."""


def _with_ordinal_keys(
    buckets: list[tuple[datetime, datetime, str, str]],
) -> list[BucketSpec]:
    """Key buckets by axis label plus ordinal so repeated labels stay distinct.

    Calendar-day windows split one day into several bars that share a label;
    the ordinal keeps each bar's identity stable across refreshes while the
    split structure is unchanged.
    """
    seen: dict[str, int] = defaultdict(int)
    output: list[BucketSpec] = []
    for start, end, start_iso, label in buckets:
        ordinal = seen[label]
        seen[label] += 1
        output.append((start, end, start_iso, label, f"{label}#{ordinal}"))
    return output


def _stable_equal_slices(
    window: ResolvedWindow,
    zone: ZoneInfo,
    count: int,
) -> list[BucketSpec]:
    """Keep interior bucket boundaries fixed while the rolling edge buckets change.

    Boundaries sit on a fixed grid (multiples of the bucket step since the
    epoch). The oldest slice absorbs the partial grid cell at the window start
    so the payload keeps exactly ``count`` buckets. Each bucket's key is the
    grid cell it ends in, so the merged oldest bucket inherits the key of the
    cell it grows into and the newest cell appears once per step; every other
    bucket keeps its DOM identity between refreshes.
    """
    span = window.end - window.start
    step = span / count if count > 0 and span.total_seconds() > 0 else timedelta(0)
    if not step:
        return _with_ordinal_keys(_equal_slices(window, zone, count))
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    elapsed = (window.start - epoch).total_seconds()
    step_seconds = step.total_seconds()
    tick = int(elapsed // step_seconds)
    boundary = epoch + step * tick
    if boundary < window.start:
        boundary += step

    output: list[BucketSpec] = []
    current = window.start
    if boundary > current:
        first_end = min(boundary, window.end)
        output.append(
            (
                current,
                first_end,
                _iso(current),
                _bucket_label(current, window.unit, zone),
                _iso(boundary - step),
            )
        )
        current = first_end
    while current < window.end:
        nxt = min(current + step, window.end)
        output.append((current, nxt, _iso(current), _bucket_label(current, window.unit, zone), _iso(current)))
        current = nxt
    while len(output) > count:
        first, second = output[0], output[1]
        output[0:2] = [(first[0], second[1], first[2], first[3], second[4])]
    return output


def _bucket_plan(window: ResolvedWindow, zone: ZoneInfo) -> list[BucketSpec]:
    count = max(1, window.bucket_count)
    if window.unit == "day":
        calendar = _calendar_day_buckets(window, zone)
        if calendar:
            return _with_ordinal_keys(_resample_buckets(calendar, count, zone))
    duration = WINDOW_SPECS.get(window.key, (None, 0, "", ""))[0]
    if duration is not None:
        return _stable_equal_slices(window, zone, count)
    return _with_ordinal_keys(_equal_slices(window, zone, count))


def _bucket_index(
    when: datetime,
    buckets: list[BucketSpec],
    bucket_starts: list[datetime] | None = None,
) -> int:
    if not buckets:
        return 0
    when_utc = when if when.tzinfo is UTC else when.astimezone(UTC)
    if bucket_starts is not None:
        idx = bisect_right(bucket_starts, when_utc) - 1
        if idx < 0:
            return 0
        if idx >= len(buckets):
            return len(buckets) - 1
        return idx
    for index, bucket in enumerate(buckets):
        start, end = bucket[0], bucket[1]
        if start <= when_utc < end:
            return index
    if when_utc < buckets[0][0]:
        return 0
    return len(buckets) - 1


# Sources whose cost_usd is the tool's own estimate, not a provider's charge.
# OpenCode prices each step from its local model table, which ignores
# published peak hours, so the card wins and the estimate is only a fallback
# for a model with no card. Grok Build's costUsdTicks and the providers' admin
# and Traycer figures are charges and keep precedence.
ESTIMATED_COST_SOURCES = frozenset({"opencode_local"})


def _stored_cost(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        cost = Decimal(str(value))
    except InvalidOperation:
        return None
    return cost if cost.is_finite() else None


def _uses_reported(event: dict, computed: Decimal | None) -> bool:
    """True when the event's own cost_usd is its value instead of the card's."""
    if _stored_cost(event.get("cost_usd")) is None:
        return False
    if event.get("source") in ESTIMATED_COST_SOURCES and not event.get("telemetry_complete", True):
        return False
    return not (event.get("source") in ESTIMATED_COST_SOURCES and computed is not None)


def _reported_value(event: dict, computed: Decimal | None) -> Decimal | None:
    """The amount an event is worth: see docs/pricing.md, "Methodology"."""
    return _stored_cost(event["cost_usd"]) if _uses_reported(event, computed) else computed


def _try_price_event(pricing: PricingEngine, event: dict) -> Decimal | None:
    # Older incomplete rows store unavailable components as zero. Their
    # availability cannot be reconstructed, so pricing the other fields can
    # charge unknown cached input as fresh input and invent a lower bound.
    if not event.get("telemetry_complete", True) or event.get("unclassified_tokens"):
        return None
    try:
        when = event["when"] if isinstance(event.get("when"), datetime) else _parse(event["occurred_at"])
        amount = pricing.compute(
            model_key=event["model_key"],
            occurred_at=when,
            input_tokens=event["input_tokens"],
            cached_input_tokens=event["cached_input_tokens"],
            cache_write_tokens=event["cache_write_tokens"],
            cache_write_1h_tokens=event.get("cache_write_1h_tokens", 0),
            output_tokens=event["output_tokens"],
            **admin_row_pricing_args(event),
        )
        return amount if amount.is_finite() else None
    except (UnpricedModelError, ValueError, ArithmeticError):
        return None


_ENRICH_CACHE: OrderedDict[tuple[tuple, str], dict] = OrderedDict()
_ENRICH_CACHE_LOCK = threading.Lock()
_ENRICH_CACHE_MAX = 16384


def _clear_enrich_cache() -> None:
    with _ENRICH_CACHE_LOCK:
        _ENRICH_CACHE.clear()


def _enrich_one(items: tuple, pricing: PricingEngine, pricing_key: str | None = None) -> dict:
    # Include every persisted field and the pricing content digest: edits and
    # in-place pricing refreshes automatically invalidate this event without
    # stale cache hits or concurrent re-insertions.
    engine = _snapshot_pricing(pricing)
    digest = pricing_key if pricing_key is not None else pricing_digest(engine)
    cache_key = (items, digest)
    with _ENRICH_CACHE_LOCK:
        hit = _ENRICH_CACHE.get(cache_key)
        if hit is not None:
            _ENRICH_CACHE.move_to_end(cache_key)
            return hit
    event = dict(items)
    enriched = _enrich([event], engine, _cache=False)[0]
    with _ENRICH_CACHE_LOCK:
        _ENRICH_CACHE[cache_key] = enriched
        _ENRICH_CACHE.move_to_end(cache_key)
        while len(_ENRICH_CACHE) > _ENRICH_CACHE_MAX:
            _ENRICH_CACHE.popitem(last=False)
    return enriched


_enrich_one.cache_clear = _clear_enrich_cache  # type: ignore[attr-defined]


def _event_when(event: dict) -> datetime:
    existing = event.get("when")
    if isinstance(existing, datetime):
        return existing
    epoch_us = event.get("occurred_epoch_us")
    if epoch_us is not None:
        return from_epoch_micros(epoch_us)
    return _parse(event["occurred_at"])


def _enrich(events: list[dict], pricing: PricingEngine, _authority=None, *, _cache=True, _consume=False) -> list[dict]:
    """Reference-value enrichment with graceful unpriced handling.

    Every event's ``spend`` is its own authoritative amount: a provider-
    reported charge when the source carried one, otherwise the computed
    reference value at the documented rate. A tool's own estimate
    (ESTIMATED_COST_SOURCES) counts only when no card prices the event. Provider bucket totals are a
    separate reported-charge metric and never rescale individual events —
    a daily bucket is authoritative at daily scope, not for each minute.
    A stored event whose model no longer resolves is priced as unknown
    (partial coverage) instead of failing the whole summary.
    """
    del _authority  # retained in the signature for caller compatibility
    pricing = _snapshot_pricing(pricing)
    if _cache and len(events) <= 4096:
        digest = pricing_digest(pricing)
        return [_enrich_one(tuple(event.items()), pricing, digest) for event in events]
    output = []
    price_and_components = pricing.price_and_components
    resolve = pricing.resolve
    append = output.append
    for event in events:
        when = _event_when(event)
        raw_cost = event.get("cost_usd")
        raw_comp = event.get("computed_cost_usd")
        corrupt_cost = (
            (raw_cost is not None and _stored_cost(raw_cost) is None)
            or (raw_comp is not None and (
                not math.isfinite(raw_comp) if type(raw_comp) is float else _stored_cost(raw_comp) is None
            ))
        )
        complete = bool(event.get("telemetry_complete", True)) and not corrupt_cost
        price = None
        computed_total: Decimal | None = None
        components: dict[str, Decimal] | None = None
        input_multiplier: Decimal | None = None
        if complete and not event.get("unclassified_tokens"):
            try:
                price, components, input_multiplier = price_and_components(
                    model_key=event["model_key"],
                    occurred_at=when,
                    input_tokens=event["input_tokens"],
                    cached_input_tokens=event["cached_input_tokens"],
                    cache_write_tokens=event["cache_write_tokens"],
                    cache_write_1h_tokens=event.get("cache_write_1h_tokens", 0),
                    output_tokens=event["output_tokens"],
                    **admin_row_pricing_args(event),
                )
                computed_total = (
                    components["fresh_input"]
                    + components["cached_input"]
                    + components["cache_write"]
                    + components["output"]
                )
                if not computed_total.is_finite():
                    computed_total = None
                    components = None
                    complete = False
            except UnpricedModelError:
                pass
            except ArithmeticError:
                complete = False
            except ValueError:
                try:
                    price = resolve(event["model_key"], when)
                except UnpricedModelError:
                    pass
        else:
            try:
                price = resolve(event["model_key"], when)
            except UnpricedModelError:
                pass
        # Only disposable cursor batches may be consumed in place. A cached
        # or externally supplied row is always copied and retains components.
        spend = None if corrupt_cost else _reported_value(event, computed_total)
        result = event if _consume else event.copy()
        result["cost_usd"] = None if corrupt_cost else raw_cost
        result["computed_cost_usd"] = None if corrupt_cost else raw_comp
        result["when"] = when
        result["computed_total"] = computed_total
        result["spend"] = spend
        if not _consume:
            result["components"] = components or {}
        result["price"] = price
        result["_input_multiplier"] = input_multiplier
        result["telemetry_complete"] = complete
        append(result)
    return output


def _add_value(parts: TrackedParts, event: dict, amount: Decimal) -> None:
    parts.valued_records += 1
    if _event_is_exact(event):
        parts.priced += amount
    else:
        parts.published += amount


def _tracked_from_loaded(
    *,
    unpriced: list[dict] = (),
    enriched: list[dict],
    subscriptions: Decimal,
    pricing: PricingEngine,
    enriched_unpriced: list[dict] | None = None,
) -> TrackedParts:
    parts = TrackedParts(subscriptions=subscriptions)
    # Storage placement is historical: a once-unpriced row may now have a
    # rate, or still lack complete token metadata. Both use one valuation.
    unpriced_list = enriched_unpriced if enriched_unpriced is not None else _enrich(unpriced, pricing)
    for event in chain(enriched, unpriced_list):
        if event["spend"] is None:
            parts.complete = False
            parts.note_unpriced(_measured(event), event["model_key"])
        else:
            _add_value(parts, event, event["spend"])
        parts.tokens += _measured(event)
        parts.records += 1
        if event.get("session_id"):
            parts.session_ids.add(event["session_id"])
    return parts


_SETTLED_WINDOW_MAX = timedelta(hours=48)
_REPORT_DB: ContextVar[sqlite3.Connection | None] = ContextVar("usage_report_snapshot", default=None)


@contextmanager
def _report_snapshot(connection):
    """One snapshot for a report's cached hours, edges and related totals.

    Only a transaction opened here is safe to publish to the shared cache.
    Never adopt a caller's existing transaction or roll its changes back.
    """
    if connection.in_transaction:
        yield
        return
    connection.execute("BEGIN")
    token = _REPORT_DB.set(connection)
    try:
        yield
    finally:
        _REPORT_DB.reset(token)
        connection.rollback()


def _load_enriched(connection, pricing: PricingEngine, start: datetime, end: datetime,
                   tool: str, machine: str) -> tuple[list[dict], list[dict]]:
    events, staged = _load_usage_events(connection, start, end, tool, machine)
    return _enrich(events, pricing), _enrich(staged, pricing)


def _enriched_usage(connection, pricing: PricingEngine, start: datetime, end: datetime,
                    tool: str = "all", machine: str = "all") -> tuple[list[dict], list[dict]]:
    """Valued priced and staged events for ``[start, end)``, equal to loading the range in one read.

    The HUD, nav and summary re-read the same day on every poll. Each whole hour inside a range of
    up to two days is kept once, for every tool and machine, behind its own UTC hour revision.
    Inserts, moves, corrections and deletes invalidate affected hours in both tables. Filters
    apply to a kept hour exactly as in SQL. Only the partial hours at the edges are read again.
    Organization and Cursor rows are reconciled across the loaded set, so a range holding any is
    read in one piece.

    Everything is read in one SQLite read transaction, so the stamp and every slice come from one
    snapshot: a write committed elsewhere meanwhile is seen whole or not at all, never as a row
    counted in two hours or in none. Inside a caller's own open transaction the range is read in one
    piece and the kept hours are neither used nor filled: that transaction may hold writes that are
    later rolled back, and must not reach other readers.
    """
    if connection.in_transaction and _REPORT_DB.get() is not connection:
        return _load_enriched(connection, _snapshot_pricing(pricing), start, end, tool, machine)
    with _report_snapshot(connection):
        return _enriched_usage_in_snapshot(connection, pricing, start, end, tool, machine)


def _enriched_usage_in_snapshot(connection, pricing: PricingEngine, start: datetime, end: datetime,
                                tool: str, machine: str) -> tuple[list[dict], list[dict]]:
    pricing = _snapshot_pricing(pricing)
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    first = start.replace(minute=0, second=0, microsecond=0)
    first = first if first == start else first + timedelta(hours=1)
    last = end.replace(minute=0, second=0, microsecond=0)
    if end - start > _SETTLED_WINDOW_MAX or last <= first:
        return _load_enriched(connection, pricing, start, end, tool, machine)
    identity = _connection_identity(connection)
    if not identity or not has_usage_cache_revisions(connection):
        return _load_enriched(connection, pricing, start, end, tool, machine)
    revisions = dict(usage_cache_revision(connection, first, last))
    base_key = (identity, pricing_digest(pricing))

    def hour(at: datetime) -> tuple[list[dict], list[dict]]:
        stop = at + timedelta(hours=1)
        bucket = epoch_micros(at) // HOUR_US
        return _memo("enriched_hour", (*base_key, bucket, revisions.get(bucket, 0)),
                     lambda: _load_enriched(connection, pricing, at, stop, "all", "all"),
                     weight=lambda rows: len(rows[0]) + len(rows[1]))

    def keep(event: dict) -> bool:
        return (tool == "all" or event["tool_key"] == tool) and (
            machine == "all" or row_machine_id(event["raw_id"]) == machine)

    hours = int((last - first) / timedelta(hours=1))
    parts = [
        _load_enriched(connection, pricing, start, first, tool, machine),
        *(hour(first + timedelta(hours=index)) for index in range(hours)),
        _load_enriched(connection, pricing, last, end, tool, machine),
    ]
    # Checked before filtering: a kept hour is loaded for every tool and machine, so its own
    # reconciliation could differ from a filtered read's.
    if any(_shared_candidate(row)
           for part in parts for rows in part for row in rows):
        return _load_enriched(connection, pricing, start, end, tool, machine)
    return ([event for part in parts for event in part[0] if keep(event)],
            [event for part in parts for event in part[1] if keep(event)])


def _record(parts, event, measured, *, exact, sessions=True):
    amount = event["spend"]
    if amount is None:
        parts.complete = False
        parts.note_unpriced(measured, event["model_key"])
    else:
        parts.valued_records += 1
        if exact:
            parts.priced += amount
        else:
            parts.published += amount
    parts.tokens += measured
    parts.records += 1
    if sessions and event.get("session_id"):
        parts.session_ids.add(event["session_id"])


def _combine_parts(target, source, *, sessions=True):
    target.priced += source.priced
    target.published += source.published
    target.complete &= source.complete
    target.tokens += source.tokens
    target.records += source.records
    target.valued_records += source.valued_records
    if sessions:
        target.session_ids.update(source.session_ids)
    target.unpriced_tokens += source.unpriced_tokens
    for model, count in source.unpriced_models.items():
        target.unpriced_models[model] = target.unpriced_models.get(model, 0) + count


def _combine_mix(target, source):
    target.cached += source.cached
    target.fresh += source.fresh
    target.writes += source.writes
    target.output += source.output
    target.unclassified += source.unclassified
    target.telemetry_complete &= source.telemetry_complete


@dataclass(slots=True)
class _UsageGroup:
    """One reporting model and tool in a slice. No event dictionaries are retained."""

    parts: TrackedParts = field(default_factory=TrackedParts)
    mix: TokenMix = field(default_factory=TokenMix)
    cache: CacheReadings = field(default_factory=CacheReadings)
    heat: dict = field(default_factory=dict)
    # A model opened from the summary can seek straight to sparse matches.
    # Dense groups go back to the existing time index.
    row_ids: array | None = field(default_factory=lambda: array("q"))
    exact_events: int = 0
    api_value: Decimal = Decimal(0)
    api_tokens: int = 0
    api_complete: bool = True

    def add(self, event, zone):
        if self.row_ids is not None:
            if len(self.row_ids) >= _DETAIL_SEEK_LIMIT:
                self.row_ids = None
            else:
                self.row_ids.append(event["id"])
        measured = _measured(event)
        spend = event["spend"]
        exact = spend is not None and _event_is_exact(event)
        _record(self.parts, event, measured, exact=exact)
        self.mix.add_event(event)
        self.cache.add(event, _fresh(event))
        self.exact_events += exact
        computed = event["computed_total"]
        if computed is not None:
            self.api_value += computed
            self.api_tokens += measured
        if computed is None or not event["telemetry_complete"]:
            self.api_complete = False
        if spend is not None:
            local = event["when"].astimezone(zone)
            cell = (local.weekday(), local.hour)
            self.heat[cell] = self.heat.get(cell, 0) + spend


class _SharedIdentity(Exception):
    """An organization or Cursor event needs reconciliation over the entire range."""


def _plain_batches(connection, pricing, start, end, machine, *, staged, projection="summary", selection=None, row_ids=None):
    """Bound temporary row allocations even when a single hour contains a large import."""
    tool, model = selection or ("all", None)
    rows = _iter_usage_table(
        connection, start, end, tool, machine, staged=staged, projection=projection, model=model, row_ids=row_ids
    )
    try:
        while batch := list(islice(rows, 512)):
            if any(_shared_candidate(row) for row in batch):
                raise _SharedIdentity
            yield _enrich(batch, pricing, _cache=False, _consume=True)
    finally:
        rows.close()


def _group_slice(connection, pricing, start, end, machine, zone, sessions):
    # Keep table order separate. Stable tie ordering and proportional cache
    # allocation must see all priced events before the staged events.
    tables = ({}, {})
    try:
        for staged, groups in enumerate(tables):
            for batch in _plain_batches(connection, pricing, start, end, machine, staged=staged):
                for event in batch:
                    # A session can span dozens of hours and model groups. Share its
                    # string within a report without a permanent intern table.
                    sid = event.get("session_id")
                    if sid:
                        if len(sessions) >= 8192:
                            sessions.clear()
                        event["session_id"] = sessions.setdefault(sid, sid)
                    key = reporting_model_key(event["model_key"]), event["tool_key"]
                    group = groups.get(key)
                    if group is None:
                        group = groups[key] = _UsageGroup()
                    group.add(event, zone)
    except _SharedIdentity:
        return None
    return tables


def _slice_weight(tables):
    if tables is None:
        return 1
    # Eight signed 64-bit rowids occupy one 64-byte unit in the cache budget.
    return sum(16 + len(g.parts.session_ids) + len(g.cache.runs) + len(g.heat) + (len(g.row_ids or ()) + 7) // 8
               for groups in tables for g in groups.values())


def _usage_slices(connection, pricing, start, end, machine, zone, *, cuts=(), detail=None, day=False):
    if not day and end - start <= _SETTLED_WINDOW_MAX:
        return None
    scope = (pricing_digest(pricing), machine, str(zone))
    if detail:
        def compute(a, b, key):
            # Opening a model immediately after its summary needs only
            # that model's sessions. Reuse the exact account denominator
            # when every part of the key (including revisions) matches.
            with _MEMO_LOCK:
                summary = _MEMO.get("usage_slice", {}).get(key)
            return _detail_slice(connection, pricing, a, b, machine, detail, summary)
        name, weight = "detail_slice", _detail_weight
    else:
        sessions = {}

        def compute(a, b, key):
            return _group_slice(connection, pricing, a, b, machine, zone, sessions)

        name, weight = "usage_slice", _slice_weight
    return _cached_slices(connection, start, end, name=name, weight=weight, compute=compute, cuts=cuts,
                          scope=scope, detail=detail, analytics=True)


def _cached_slices(connection, start, end, *, name, weight, compute, scope, cuts=(), analytics=False, detail=None):
    """Snapshot the revisions and rows together, or take the reconciled whole-range path.

    Only full, independent measurements may be combined across time. Any
    verified cross-source candidate forces reconciliation before filtering.
    No provisional writes in the caller's transaction can enter the cache.
    """
    if connection.in_transaction and _REPORT_DB.get() is not connection:
        return None
    identity = _connection_identity(connection)
    if not identity or not has_usage_cache_revisions(connection):
        return None
    prefix = (identity, *scope)
    with _report_snapshot(connection):
        revisions = usage_cache_revision(connection, start, end)
        priced, staged = [], []
        plan = []
        for a, b, stamps in segments(start, end, revisions, cuts, analytics=analytics):
            key = (*prefix, a, b, stamps)
            plan.append((a, b, key, (*key, detail) if detail else key))
        available = _memo_snapshot(name, (entry[3] for entry in plan))
        for a, b, key, lookup in plan:
            # Visit in chronological order even when the scan exceeds the
            # budget, leaving recent data at the hot end for smaller ranges.
            tables = _memo(
                name, lookup,
                lambda lookup=lookup, a=a, b=b, key=key: (
                    available[lookup] if lookup in available else compute(a, b, key)
                ),
                weight=weight,
            )
            if tables is None:
                return None
            if tables[0]:
                priced.append((a, tables[0]))
            if tables[1]:
                staged.append((a, tables[1]))
        return priced + staged


def _merge_group_stat(stat, group):
    parts = group.parts
    stat["value"] += parts.priced + parts.published
    stat["tokens"] += parts.tokens
    stat["cached"] += group.mix.cached
    stat["fresh"] += group.mix.fresh
    stat["writes"] += group.mix.writes
    stat["telemetry"] &= group.mix.telemetry_complete
    stat["complete"] &= parts.complete
    stat["exactEvents"] += group.exact_events
    stat["derivedEvents"] += parts.records - group.exact_events


def usage_projection(connection, pricing: PricingEngine, start: datetime, end: datetime,
                     tool: str = "all", machine: str = "all") -> list[dict]:
    """Every recorded observation, valued identically regardless of storage table."""
    events, staged = _enriched_usage(connection, pricing, start, end, tool, machine)
    return [*events, *staged]


def _tracked_value(
    connection,
    pricing: PricingEngine,
    start: datetime,
    end: datetime,
    tool: str,
    timezone: str,
    *,
    cap_date: date | None = None,
    machine: str = "all",
) -> TrackedParts:
    enriched, enriched_unpriced = _enriched_usage(connection, pricing, start, end, tool, machine)
    subscriptions, by_tool = _subscription_cost(
        connection, start, end, timezone, cap_date=cap_date
    )
    if tool != "all":
        subscription_tool = _subscription_tool_key(tool)
        subscriptions = by_tool.get(subscription_tool, Decimal(0))
    return _tracked_from_loaded(
        enriched=enriched,
        subscriptions=subscriptions,
        pricing=pricing,
        enriched_unpriced=enriched_unpriced,
    )


def _cache_reuse(mix: TokenMix) -> float | None:
    return _cache_hit_pct(mix.cached, mix.fresh, mix.writes, complete=mix.telemetry_complete)


def _prompt_tokens(cached: int, fresh: int, writes: int) -> int:
    """Prompt tokens the provider processed: cache reads plus everything not read.

    Cache writes are prompt tokens that were processed fresh (and stored), so
    every provider counts them as misses. Excluding them inflated the hit rate
    and disagreed with the token-mix card, which already folds writes into
    fresh input.
    """
    return cached + fresh + writes


def _cache_hit_pct(cached: int, fresh: int, writes: int, *, complete: bool = True) -> float | None:
    denom = _prompt_tokens(cached, fresh, writes)
    if not complete or denom <= 0:
        return None
    return cached / denom * 100


def _mix_payload(mix: TokenMix) -> list[dict]:
    measured = mix.measured
    cards = {
        "cached_input": mix.cached,
        "fresh_input": mix.fresh + mix.writes,
        "output": mix.output,
        "unclassified": mix.unclassified,
    }
    output = []
    keys = (*MIX_KEYS, ("unclassified", "Unclassified")) if mix.unclassified else MIX_KEYS
    for key, label in keys:
        tokens = cards[key]
        output.append(
            {
                "key": key,
                "label": label,
                "tokens": tokens,
                "share": (tokens / measured * 100) if measured else None,
            }
        )
    return output


def _cache_savings(*, events: list[dict], pricing: PricingEngine) -> float | None:
    """Exact price-card counterfactual for the selected rows.

    Reprice each event with the same total input and output but zero cache
    reads. The difference from its actual cached-input price is what that
    event would have cost without cache hits. Return None unless every
    cached row in the window has complete telemetry and a reliable price;
    a mixed unpriced or incomplete window must not look like a complete
    savings figure.
    """
    saved = Decimal(0)
    cached_rows = 0
    priced_cached_rows = 0
    for event in events:
        if not event.get("telemetry_complete", True):
            return None
        cached = int(event.get("cached_input_tokens") or 0)
        if cached <= 0:
            continue
        cached_rows += 1
        price = event.get("price")
        mult = event.get("_input_multiplier")
        if price is not None and mult is not None and event.get("computed_total") is not None:
            inp = event["input_tokens"]
            without_fresh = Decimal(inp) / MILLION * price.input_per_mtok * mult
            actual_fresh = Decimal(inp - cached) / MILLION * price.input_per_mtok * mult
            actual_cached = Decimal(cached) / MILLION * price.cached_input_per_mtok * mult
            priced_cached_rows += 1
            diff = without_fresh - actual_fresh - actual_cached
            if diff > 0:
                saved += diff
            continue
        when = _event_when(event)
        try:
            actual = pricing.compute(
                model_key=event["model_key"],
                occurred_at=when,
                input_tokens=event["input_tokens"],
                cached_input_tokens=cached,
                cache_write_tokens=event.get("cache_write_tokens", 0),
                cache_write_1h_tokens=event.get("cache_write_1h_tokens", 0),
                output_tokens=event["output_tokens"],
                **admin_row_pricing_args(event),
            )
            without_cache = pricing.compute(
                model_key=event["model_key"],
                occurred_at=when,
                input_tokens=event["input_tokens"],
                cached_input_tokens=0,
                cache_write_tokens=event.get("cache_write_tokens", 0),
                cache_write_1h_tokens=event.get("cache_write_1h_tokens", 0),
                output_tokens=event["output_tokens"],
                **admin_row_pricing_args(event),
            )
        except (UnpricedModelError, ValueError):
            continue
        priced_cached_rows += 1
        saved += max(Decimal(0), without_cache - actual)
    if cached_rows != priced_cached_rows:
        return None
    return float(saved)


def _cache_target_savings(
    events: list[dict], pricing: PricingEngine, threshold: float
) -> Decimal | None:
    """Reprice the fresh input needed to reach a scope's cache-hit target."""
    target = Decimal(str(threshold))
    if not target.is_finite() or any(not row.get("telemetry_complete", True) for row in events):
        return None
    cached = sum(int(row.get("cached_input_tokens") or 0) for row in events)
    fresh = sum(_fresh(row) for row in events)
    writes = sum(int(row.get("cache_write_tokens") or 0) for row in events)
    prompt = _prompt_tokens(cached, fresh, writes)
    if prompt <= 0:
        return None
    target_tokens = int((prompt * target).to_integral_value(rounding=ROUND_CEILING))
    additional_reads = min(fresh, max(0, target_tokens - cached))
    if not additional_reads:
        return Decimal(0)

    savings = Decimal(0)
    seen_fresh = allocated = 0
    for row in events:
        fresh_input = _fresh(row)
        if not fresh_input:
            continue
        # Allocate proportionally to fresh input. Cumulative integer division
        # puts exactly the target number of reads across whole-token events.
        seen_fresh += fresh_input
        next_allocated = seen_fresh * additional_reads // fresh
        delta = next_allocated - allocated
        allocated = next_allocated
        actual = (
            row["computed_total"] if "computed_total" in row else _try_price_event(pricing, row)
        )
        if actual is None:
            return None
        if not delta:
            continue
        hypothetical = _try_price_event(
            pricing, {**row, "cached_input_tokens": int(row.get("cached_input_tokens") or 0) + delta}
        )
        if hypothetical is None:
            return None
        savings += actual - hypothetical
    return max(Decimal(0), savings)


def _cache_opportunities(
    events, pricing: PricingEngine, threshold: float
) -> list[tuple[str, Decimal]]:
    """What reaching the cache target would save, per model and tool.

    Events group the way the model table does: by reporting model and tool. A
    group holding an event with no value is left out, as is one already at
    the target.
    """
    groups: dict[tuple[str, str], list[dict]] = {}
    for event in events:
        key = (reporting_model_key(event["model_key"]), event["tool_key"])
        groups.setdefault(key, []).append(event)
    found: list[tuple[str, Decimal]] = []
    for (model_key, _tool_key), rows in groups.items():
        if any(row["spend"] is None for row in rows):
            continue
        saving = _cache_target_savings(rows, pricing, threshold)
        if saving is not None and saving > 0:
            found.append((display_model(model_key), saving))
    return found


def _since_midnight(
    events: list[dict], pricing: PricingEngine, start: datetime, end: datetime, zone: ZoneInfo
) -> dict:
    """One tool's usage since local midnight, for the Today headline.

    The ``1d`` window is the last 24 hours, so its totals hold yesterday
    evening too. The unfiltered Today headline comes from the usage report,
    which starts at local midnight; this gives a tool-filtered summary that
    same span. Like the usage report's Today timeline, it has one bar per
    started hour and at least four.
    """
    parts = _tracked_from_loaded(
        enriched=events, subscriptions=Decimal(0), pricing=pricing, enriched_unpriced=[]
    )
    count = min(24, max(4, int((end - start).total_seconds() // 3600) + 1))
    step = (end - start) / count
    starts = [start + step * index for index in range(count)]
    tokens = [0] * count
    usd = [Decimal(0)] * count
    has_value = [False] * count
    complete = [True] * count
    mix = TokenMix()
    for event in events:
        index = max(0, min(count - 1, bisect_right(starts, event["when"]) - 1))
        tokens[index] += _measured(event)
        if event["spend"] is None:
            complete[index] = False
        else:
            usd[index] += event["spend"]
            has_value[index] = True
        mix.add_event(event)
    return {
        "window": {
            "key": "today",
            "label": "Today",
            "from": _iso(start),
            "to": _iso(end),
            "buckets": count,
        },
        "totals": {
            "trackedValue": _money(parts.known if parts.complete else None),
            "knownValue": _money(parts.known) if parts.records else None,
            "tokens": parts.tokens,
            "records": parts.records,
            "cacheReusePct": _cache_reuse(mix),
        },
        "series": [
            {
                "bucketStart": _iso(starts[index]),
                "label": _bucket_label(starts[index], "hour", zone),
                "total": float(tokens[index]),
                "bucketUsd": (
                    float(usd[index]) if complete[index] or has_value[index] else None
                ),
                "bucketUsdComplete": complete[index],
            }
            for index in range(count)
        ],
    }


def _finalize_series(series: list[dict]) -> None:
    for bucket in series:
        bucket["total"] = float(sum(Decimal(str(value)) for value in bucket["byTool"].values()))


def _heatmap_window(window: ResolvedWindow, now: datetime, timezone: str) -> tuple[datetime, datetime, bool]:
    zone = ZoneInfo(timezone)
    local_now = now.astimezone(zone)
    fallback = (window.end - window.start) < timedelta(days=7)
    if not fallback:
        return window.start, window.end, False
    end_local = datetime.combine(local_now.date(), time.min, zone)
    start_local = end_local - timedelta(days=7)
    return start_local.astimezone(UTC), local_now.astimezone(UTC), True


def plan_value_comparison(
    usage_month: Decimal,
    *,
    complete: bool,
    accrual_to_date: Decimal,
) -> tuple[Decimal | None, str, float | None]:
    """Month-to-date usage versus accrued plan cost.

    A complete month is a ratio, including a measured zero. Priced usage with
    some unpriced rows is still a lower bound, not a blank. An incomplete month
    with no priced usage stays unknown rather than a fake zero.
    """
    if accrual_to_date > 0 and complete:
        basis = "ratio"
        shown: Decimal | None = usage_month
    elif accrual_to_date > 0 and usage_month > 0:
        basis = "lower_bound"
        shown = usage_month
    else:
        basis = "unavailable"
        shown = usage_month if complete else None
    multiple = (
        float(shown / accrual_to_date)
        if shown is not None and accrual_to_date > 0 and basis != "unavailable"
        else None
    )
    return shown, basis, multiple


def _eta_label(resets_at: str | None, now: datetime) -> str | None:
    if not resets_at:
        return None
    remaining = _parse(resets_at) - now
    seconds = remaining.total_seconds()
    if seconds <= 0:
        return "due"
    hours = seconds / 3600
    if hours < 24:
        return f"{max(1, int(round(hours)))}h"
    return f"{max(1, int(round(hours / 24)))}d"


def _quota_row(
    row: dict, now: datetime, *, month_to_date: Decimal | None = None, tool_active: bool = False
) -> dict:
    is_payg = bool(row.get("is_payg"))
    used = None if row["used"] is None else float(row["used"])
    allowance = None if row["allowance"] is None else float(row["allowance"])
    pct = None if row["pct"] is None else float(row["pct"])
    if is_payg:
        pct = None
        # Month-to-date spend can stand in for a PAYG figure, never for a balance left.
        if used is None and month_to_date is not None and row["limit_key"] != "balance":
            used = float(month_to_date)
        eta_label = "this month"
    else:
        if pct is None and used is not None and allowance not in (None, 0):
            pct = used / allowance * 100
        eta_label = _eta_label(row["resets_at"], now)
    # A lane whose source says when a reading was taken tells the card how old it
    # is. Other lanes send nothing here and their cards are unchanged.
    shows_age = pct is not None and row["unit"] != "unavailable" and reading_age.tracked(row.get("provider_key"))
    return {
        **({"observedAt": row.get("observed_at")} if row.get("provider_key") == "codex" else {}),
        **({"readingAge": reading_age.describe(row, now, in_use=tool_active)} if shows_age else {}),
        "polledAt": row.get("polled_at"),
        "limitKey": row["limit_key"],
        "label": row["label"],
        "pct": pct,
        "used": used,
        "allowance": allowance,
        "unit": row["unit"],
        "resetsAt": None if is_payg else row["resets_at"],
        "etaLabel": eta_label,
        "source": row["source"],
        "isPayg": is_payg,
    }


def _unavailable_limit_row(provider_key: str, limit_key: str, label: str) -> dict:
    is_payg = bool(PROVIDER_META.get(provider_key, {}).get("isPayg")) or limit_key == "payg"
    return {
        "polledAt": None,
        "limitKey": limit_key,
        "label": label,
        "pct": None,
        "used": None,
        "allowance": None,
        "unit": "usd" if is_payg else "percent",
        "resetsAt": None,
        "etaLabel": "this month" if is_payg else None,
        "source": f"unavailable — {UNAVAILABLE_QUOTA_REASON}",
        "isPayg": is_payg,
    }


def _table_activity_stamp(connection) -> tuple:
    revs = tuple(
        connection.execute(
            "SELECT COUNT(*), COALESCE(SUM(revision), 0) FROM usage_cache_revisions"
        ).fetchone()
    )
    if not has_usage_cache_revisions(connection):
        return tuple(
            tuple(connection.execute(f"SELECT COUNT(*), MAX(id), MAX(occurred_at) FROM {table}").fetchone())
            for table in ("usage_events", "unpriced_usage_events")
        ) + (revs,)
    # The revision triggers bump `revs` on every insert, update or delete of a row with an epoch, so a
    # whole-table COUNT(*) only adds the rows without one; it read every index entry on each request.
    # The stamp changes exactly when the old one did. One MAX() per query keeps SQLite's O(1) path.
    return tuple(
        tuple(
            connection.execute(sql.format(table)).fetchone()[0]
            for sql in (
                "SELECT COUNT(*) FROM {} WHERE occurred_epoch_us IS NULL",
                "SELECT MAX(id) FROM {}",
                "SELECT MAX(occurred_at) FROM {}",
            )
        )
        for table in ("usage_events", "unpriced_usage_events")
    ) + (revs,)


def _attach_observed_grok_routes(capacity: list[dict], connection) -> None:
    """Expose OpenCode Grok activity without treating it as a Build quota.

    OpenCode records token activity but no Grok Build allowance or account
    linkage. This is intentionally an explanatory route marker, never an
    input to the Grok Build percentage.
    """
    if not any(provider["providerKey"] == "grok" for provider in capacity):
        return

    def compute() -> str | None:
        row_u = connection.execute(
            "SELECT occurred_at FROM usage_events "
            "WHERE source='opencode_local' AND lower(model_key) LIKE 'opencode:grok%' "
            "ORDER BY occurred_at DESC LIMIT 1"
        ).fetchone()
        row_p = connection.execute(
            "SELECT occurred_at FROM unpriced_usage_events "
            "WHERE source='opencode_local' AND lower(model_key) LIKE 'opencode:grok%' "
            "ORDER BY occurred_at DESC LIMIT 1"
        ).fetchone()
        candidates = [r[0] for r in (row_u, row_p) if r and r[0]]
        return max(candidates) if candidates else None

    key = (_connection_identity(connection), _table_activity_stamp(connection))
    observed_at = _memo("observed_grok_routes", key, compute)
    if not observed_at:
        return
    for provider in capacity:
        if provider["providerKey"] == "grok":
            provider["activityNote"] = (
                "OpenCode Grok activity is observed separately; it cannot determine the Grok Build percentage."
            )
            provider["activityObservedAt"] = observed_at
            return


def tool_name(key: str) -> str:
    """A tool's display name, including an extra profile's ("Claude Code · Work")."""
    if key in TOOL_NAMES:
        return TOOL_NAMES[key]
    opencode_name = provider_tool_name(key)
    if opencode_name:
        return opencode_name
    return (provider_meta(key) or {}).get("providerName") or key


def tool_color(key: str) -> str:
    opencode_color = provider_tool_color(key)
    if opencode_color:
        return opencode_color
    base = next((name for name in ("claude-code", "opencode-go") if key.startswith(name + "-")), key)
    return TOOL_COLORS.get(key) or TOOL_COLORS.get(base) or "#78a8f8"


def provider_meta(provider_key: str) -> dict | None:
    """Card metadata: the fixed providers, then any extra Claude account or OpenCode profile lane."""
    from spend_app.claude_accounts import provider_meta as claude_account_meta
    from spend_app.opencode_profiles import provider_meta as opencode_profile_meta

    return PROVIDER_META.get(provider_key) or claude_account_meta(provider_key) or opencode_profile_meta(provider_key)


def _capacity_limit_rank(provider_key: str, limit_key: str) -> int:
    order = CAPACITY_LIMIT_ORDER.get(provider_key) or (
        CAPACITY_LIMIT_ORDER["claude-code"] if provider_key.startswith("claude-code-")
        else CAPACITY_LIMIT_ORDER["opencode-go"] if provider_key.startswith("opencode-go-")
        else ()
    )
    try:
        return order.index(limit_key)
    except ValueError:
        return len(order) + 100


# A tool with no real meter reading ever, no usage in this many days and no
# active plan gets no capacity card: it is almost certainly not installed.
IN_USE_DAYS = 30


def providers_in_use(connection, now: datetime) -> set[str]:
    """Capacity providers this person uses (see IN_USE_DAYS).

    A used tool whose meter has never worked still counts through its usage or
    plan, so its card shows with the missing meter blank; a tool that is not
    installed shows no card at all.
    """
    if isinstance(connection, sqlite3.Connection) and has_usage_cache_revisions(connection):
        quota_stamp = tuple(
            connection.execute("SELECT COUNT(*), MAX(id), MAX(polled_at) FROM quotas").fetchone()
        )
        rev_stamp = tuple(
            connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(revision), 0) FROM usage_cache_revisions"
            ).fetchone()
        )
        sub_stamp = tuple(
            connection.execute(
                "SELECT COUNT(*), MAX(id), MAX(end_date) FROM subscriptions"
            ).fetchone()
        )
        plan_stamp = tuple(
            connection.execute(
                "SELECT COUNT(*), MAX(id), MAX(end_date) FROM subscription_plans"
            ).fetchone()
        )
        # Bucket `now` to 1-minute resolution so repeated HUD polls hit memo while
        # still letting 30-day rolling inactivity windows expire promptly.
        now_minute = int(now.timestamp()) // 60
        key = (_connection_identity(connection), quota_stamp, rev_stamp, sub_stamp, plan_stamp, now_minute)
        cached = _memo("providers_in_use", key, lambda: frozenset(_compute_providers_in_use(connection, now)))
        return set(cached)
    return _compute_providers_in_use(connection, now)


def _compute_providers_in_use(connection, now: datetime) -> set[str]:
    keys = {row[0] for row in connection.execute(
        "SELECT provider_key FROM quotas WHERE unit != 'unavailable' GROUP BY provider_key")}
    candidates = set(SUMMARY_CAPACITY_PROVIDERS) | {
        row[0] for row in connection.execute("SELECT provider_key FROM quotas GROUP BY provider_key")}
    plans = set()
    today = now.date().isoformat()
    for term in effective_terms(connection):
        end = term.get("plan_end") or term.get("end_date")
        if not end or str(end) >= today:
            plans.add(_subscription_tool_key(str(term["tool_key"])))
    since = epoch_micros(now - timedelta(days=IN_USE_DAYS))
    for provider in sorted(candidates - keys):
        if provider in plans:
            keys.add(provider)
            continue
        tools = [provider, *(tool for tool in ("zcode", "cursor") if _subscription_tool_key(tool) == provider)]
        for table in ("usage_events", "unpriced_usage_events"):
            if any(connection.execute(
                f"SELECT 1 FROM {table} WHERE tool_key=? AND occurred_epoch_us >= ? "
                "AND source NOT IN (?, ?) LIMIT 1",
                (tool, since, *sorted(ORGANIZATION_SOURCES)),
            ).fetchone() for tool in tools):
                keys.add(provider)
                break
            # Grok used through OpenCode keeps the Grok Build card for its
            # route note (_attach_observed_grok_routes).
            if provider == "grok" and connection.execute(
                f"SELECT 1 FROM {table} WHERE source='opencode_local' "
                "AND lower(model_key) LIKE 'opencode:grok%' AND occurred_epoch_us >= ? LIMIT 1", (since,)
            ).fetchone():
                keys.add(provider)
                break
    return keys


def _capacity_from_rows(
    rows: list[dict],
    *,
    now: datetime,
    month_to_date: dict[str, Decimal],
    in_use: set[str] | None = None,
    active: set[str] | None = None,
) -> list[dict]:
    """Capacity cards from quota rows; ``in_use`` (providers_in_use) hides the rest.

    ``active`` (active_provider_keys: tools with usage in the last five minutes)
    marks an old reading as flagged; without it an old reading is only old.
    """
    latest_by_origin: dict[tuple[str, str, str], dict] = {}
    oldest = datetime.min.replace(tzinfo=UTC)
    for row in rows:
        if row["provider_key"] == "cursor":
            continue
        if in_use is not None and row["provider_key"] not in in_use:
            continue
        source = str(row.get("source") or "")
        independent = source.startswith("sync:") or row["limit_key"] == "balance"
        key = (row["provider_key"], row["limit_key"], source if independent else "")
        previous = latest_by_origin.get(key)
        if previous is None or (parse_utc(row["polled_at"]) or oldest) >= (
            parse_utc(previous["polled_at"]) or oldest
        ):
            latest_by_origin[key] = row

    by_limit: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for (provider_key, limit_key, _source), row in latest_by_origin.items():
        by_limit[(provider_key, limit_key)].append(row)
    latest: dict[tuple[str, str], dict] = {}
    for key, candidates in by_limit.items():
        if key[1] != "balance":
            # Between computers the reading observed last wins when every one of
            # them says when its reading was taken; otherwise the row polled last,
            # as before (reading_age.newest).
            latest[key] = reading_age.newest(candidates, now)
            continue
        chosen = candidates[0]
        for row in candidates[1:]:
            # An unavailable reading supersedes the earlier balance from its
            # own origin. It does not invalidate a different machine's balance.
            if (row["unit"] != "unavailable", parse_utc(row["polled_at"]) or oldest) >= (
                chosen["unit"] != "unavailable",
                parse_utc(chosen["polled_at"]) or oldest,
            ):
                chosen = row
        latest[key] = chosen
    grouped: dict[str, list[dict]] = defaultdict(list)
    payg: dict[str, bool] = {}
    for (provider_key, _limit_key), row in latest.items():
        mtd = month_to_date.get(provider_key)
        public = _quota_row(row, now, month_to_date=mtd, tool_active=provider_key in (active or ()))
        public["order"] = _capacity_limit_rank(provider_key, public["limitKey"])
        public["isPrimary"] = public["order"] == 0
        grouped[provider_key].append(public)
        if row["is_payg"]:
            payg[provider_key] = True
    for provider_key in SUMMARY_CAPACITY_PROVIDERS:
        if in_use is not None and provider_key not in in_use:
            continue
        required = REQUIRED_LIMITS.get(provider_key, ())
        have = {row["limitKey"] for row in grouped[provider_key]}
        for limit_key, label in required:
            if limit_key not in have:
                public = _unavailable_limit_row(provider_key, limit_key, label)
                public["order"] = _capacity_limit_rank(provider_key, limit_key)
                public["isPrimary"] = public["order"] == 0
                grouped[provider_key].append(public)
    for provider_key in BALANCE_PROVIDERS:
        if provider_key not in grouped:
            continue
        payg[provider_key] = True
        grouped[provider_key] = [
            row for row in grouped[provider_key] if row["limitKey"] == "balance"
        ]
        for row in grouped[provider_key]:
            row["etaLabel"] = "unavailable" if row["unit"] == "unavailable" else "available"
            row["pct"] = None
            row["resetsAt"] = None
            row["isPayg"] = True
    cards = []
    extra_keys = [key for key in grouped if key not in SUMMARY_CAPACITY_PROVIDERS]
    for provider_key in [*SUMMARY_CAPACITY_PROVIDERS, *extra_keys]:
        provider_rows = grouped[provider_key]
        if not provider_rows:
            continue
        meta = provider_meta(provider_key) or {
            "providerKey": provider_key,
            "providerName": TOOL_NAMES.get(provider_key, provider_key),
            "plan": None,
            "isPayg": bool(payg.get(provider_key)),
        }
        is_payg = bool(meta.get("isPayg") or payg.get(provider_key))
        provider_rows.sort(
            key=lambda row: (
                int(row.get("order", _capacity_limit_rank(provider_key, row["limitKey"]))),
                row["pct"] is None,
            )
        )
        for index, row in enumerate(provider_rows):
            row["isPrimary"] = index == 0
        primary = provider_rows[0] if provider_rows else None
        primary_pct = primary["pct"] if primary else None
        funds_remaining = next(
            (row["used"] for row in provider_rows if row["limitKey"] == "balance"),
            None,
        )
        mtd = month_to_date.get(provider_key)
        card_extras = {name: meta[name] for name in ("shortName", "accountLabel", "toolKey") if meta.get(name)}
        cards.append(
            {
                **card_extras,
                "providerKey": meta["providerKey"],
                "providerName": meta["providerName"],
                "plan": meta.get("plan"),
                "isPayg": is_payg,
                "peakPct": None if is_payg else primary_pct,
                "primaryPct": None if is_payg else primary_pct,
                "monthToDateUsd": _money(mtd) if is_payg else None,
                "fundsRemainingUsd": _money(Decimal(str(funds_remaining))) if funds_remaining is not None else None,
                "polledAt": max((str(r["polledAt"]) for r in provider_rows if r.get("polledAt")), default=None),
                "rows": provider_rows,
            }
        )
    cards.sort(
        key=lambda card: (
            2 if card["providerKey"] in BALANCE_PROVIDERS else 1 if card["isPayg"] else 0,
            -(card["peakPct"] if card["peakPct"] is not None else -1),
        )
    )
    return cards


def _activity_from_rows(
    rows: list[dict], machines_by_id: dict[str, str] | None = None
) -> list[dict]:
    ordered = sorted(rows, key=lambda row: row["last_seen_at"], reverse=True)
    result: list[dict] = []
    for row in ordered:
        mid = row_machine_id(row["id"])
        mname = (machines_by_id or {}).get(mid, mid)
        result.append(
            {
                "id": row["id"],
                "name": row["name"],
                "modelKey": row["model_key"],
                "state": row["state"],
                "startedAt": row["started_at"],
                "lastSeenAt": row["last_seen_at"],
                "machineId": mid,
                "machineName": mname,
            }
        )
    return result


def _load_quota_rows(connection, *, now=None) -> list[dict]:
    from spend_app.codex_quota import latest_raw_rows, read_rows

    if not isinstance(connection, sqlite3.Connection):
        return read_rows(connection, now=now)
    stamp = tuple(
        connection.execute("SELECT COUNT(*), MAX(id), MAX(polled_at) FROM quotas").fetchone()
    )
    key = (_connection_identity(connection), stamp)
    raw = _memo("latest_quota_raw_rows", key, lambda: tuple(latest_raw_rows(connection)))
    return read_rows(connection, now=now, rows=raw)


def _load_activity_rows(connection, machine: str = "all") -> list[dict]:
    rows = [dict(row) for row in connection.execute("SELECT * FROM agent_runs")]
    if machine != "all":
        rows = [row for row in rows if row_machine_id(row["id"]) == machine]
    return rows


def _ingest_status(connection, now: datetime, cadence_seconds: int) -> tuple[str, str | None, str | None, int | None]:
    latest_success_value = connection.execute(
        "SELECT MAX(finished_at) FROM ingest_runs WHERE status IN ('success', 'partial')"
    ).fetchone()[0]
    failing = connection.execute(
        """
        SELECT source,error,finished_at
        FROM ingest_runs
        WHERE id IN (SELECT MAX(id) FROM ingest_runs GROUP BY source)
          AND status='failed'
          AND (error IS NULL OR error NOT LIKE 'Unpriced models:%')
        ORDER BY finished_at DESC
        LIMIT 1
        """
    ).fetchone()
    last_refresh = _parse(latest_success_value) if latest_success_value else None
    machines = list_machines(connection, now=now)
    has_remote = False
    for machine in machines:
        if not machine.get("isLocal", True):
            has_remote = True
            seen_iso = machine.get("lastSeenAt")
            if seen_iso:
                try:
                    seen_dt = _parse(str(seen_iso))
                    effective_dt = min(seen_dt, now)
                    if last_refresh is None or effective_dt > last_refresh:
                        last_refresh = effective_dt
                except Exception:
                    pass
    # What keeps figures current is the loop finishing its passes. A pass that wrote nothing
    # still committed every row, and a quiet source now goes minutes between successful runs.
    from spend_app import freshness

    alive = freshness.last_pass(_connection_identity(connection), now)
    if alive is not None and (last_refresh is None or alive > last_refresh):
        last_refresh = alive
    stale_minutes = max(0, int((now - last_refresh).total_seconds() // 60)) if last_refresh else None
    stale_after_seconds = max(60, cadence_seconds * 4)
    if has_remote:
        stale_after_seconds = max(stale_after_seconds, 90)
    if failing:
        status = "error"
    elif last_refresh is None or (now - last_refresh) > timedelta(seconds=stale_after_seconds):
        status = "stale"
    else:
        status = "live"
    return status, failing["source"] if failing else None, _iso(last_refresh) if last_refresh else None, stale_minutes


def _seven_day_pace(
    connection, pricing: PricingEngine, now: datetime, timezone: str, machine: str = "all"
) -> tuple[Decimal | None, float | None]:
    """Average reference value per day and average measured tokens per day.

    Both averages share the same denominator: complete local days with at
    least one record in the last seven (today is excluded).
    """
    pricing = _snapshot_pricing(pricing)
    zone = ZoneInfo(timezone)
    local_now = now.astimezone(zone)
    today_start = datetime.combine(local_now.date(), time.min, zone)
    range_start = (today_start - timedelta(days=7)).astimezone(UTC)
    with _report_snapshot(connection):
        identity = _connection_identity(connection)
        if not identity or _REPORT_DB.get() is not connection:
            return _seven_day_pace_uncached(connection, pricing, today_start, timezone, machine)
        key = (
            identity,
            pricing_digest(pricing),
            timezone,
            local_now.date().isoformat(),
            machine,
            _range_fingerprint(connection, range_start, today_start.astimezone(UTC), "all"),
        )
        return _memo(
            "seven_day_pace",
            key,
            lambda: _seven_day_pace_uncached(connection, pricing, today_start, timezone, machine),
        )


def _connection_identity(connection) -> str:
    row = connection.execute("PRAGMA database_list").fetchone()
    return str(row[2]) if row is not None else ""


def _pace_counts(connection, pricing, a, b, machine, key):
    """Retain only confirmed spend and measured tokens for a closed time range."""
    with _MEMO_LOCK:
        summary = _MEMO.get("usage_slice", {}).get(key)
    if summary is not None:
        totals = TrackedParts()
        for groups in summary:
            for group in groups.values():
                _combine_parts(totals, group.parts, sessions=False)
        return (totals if totals.records else None), None

    parts = TrackedParts()
    # Inspect staged items first. Once any value is unavailable, the
    # complete daily average cannot be quoted. Continue to count every
    # measured token and check for identities requiring reconciliation.
    for staged in (True, False):
        events = _iter_usage_table(connection, a, b, "all", machine, staged=staged, projection="pace")
        try:
            while rows := list(islice(events, 256)):
                if any(_shared_candidate(row) for row in rows):
                    return None
                parts.records += len(rows)
                parts.tokens += sum(map(_measured, rows))
                if parts.complete:
                    for row in _enrich(rows, pricing, _cache=False, _consume=True):
                        if row["spend"] is None:
                            parts.complete = False
                            break
                        _add_value(parts, row, row["spend"])
        finally:
            events.close()
    return (parts if parts.records else None), None


def _seven_day_pace_uncached(
    connection, pricing: PricingEngine, today_start: datetime, timezone: str, machine: str = "all"
) -> tuple[Decimal | None, float | None]:
    zone = ZoneInfo(timezone)
    range_start = (today_start - timedelta(days=7)).astimezone(UTC)
    range_end = today_start.astimezone(UTC)
    cuts = [(today_start - timedelta(days=n)).astimezone(UTC) for n in range(1, 7)]
    slices = _cached_slices(
        connection, range_start, range_end, name="pace_slice", weight=lambda _: 1,
        compute=lambda a, b, key: _pace_counts(connection, pricing, a, b, machine, key),
        scope=(pricing_digest(pricing), machine, str(zone)), cuts=cuts, analytics=True,
    )
    if slices is not None:
        days = defaultdict(TrackedParts)
        for begin, segment in slices:
            day = days[begin.astimezone(zone).date()]
            _combine_parts(day, segment, sessions=False)
        if not days:
            return None, None
        complete = all(d.complete for d in days.values())
        return (
            sum((d.priced + d.published for d in days.values()), Decimal(0)) / len(days) if complete else None,
            sum(d.tokens for d in days.values()) / len(days),
        )
    events, unpriced = _load_usage_events(connection, range_start, range_end, "all", machine)
    enriched = _enrich(events, pricing)
    enriched_unpriced = _enrich(unpriced, pricing)
    by_day: dict[date, list[dict]] = defaultdict(list)
    for event in (*enriched, *enriched_unpriced):
        by_day[event["when"].astimezone(zone).date()].append(event)
    values: list[Decimal | None] = []
    token_counts: list[int] = []
    for offset in range(7, 0, -1):
        day_date = (today_start - timedelta(days=offset)).date()
        day_events = by_day.get(day_date)
        if not day_events:
            continue
        day_tokens = 0
        day_priced = Decimal(0)
        day_published = Decimal(0)
        day_complete = True
        for event in day_events:
            if event["spend"] is None:
                day_complete = False
            elif _event_is_exact(event):
                day_priced += event["spend"]
            else:
                day_published += event["spend"]
            day_tokens += _measured(event)
        values.append((day_priced + day_published) if day_complete else None)
        token_counts.append(day_tokens)
    if not values:
        return None, None
    return (
        None if any(value is None for value in values) else sum(values, Decimal(0)) / Decimal(len(values)),
        sum(token_counts) / len(token_counts),
    )


def _day_coverage(connection, timezone: str, now: datetime) -> list[dict]:
    zone = ZoneInfo(timezone)
    local_today = now.astimezone(zone).date()

    def compute() -> tuple[dict, ...]:
        earliest = _earliest_usage_at(connection)
        if not earliest:
            return ()
        current = _parse(earliest).astimezone(zone).date()
        output = []
        while current < local_today:
            day_start = datetime.combine(current, time.min, zone).astimezone(UTC)
            day_end = datetime.combine(current + timedelta(days=1), time.min, zone).astimezone(UTC)
            bounds = (epoch_micros(day_start), epoch_micros(day_end))
            priced = connection.execute(
                "SELECT 1 FROM usage_events WHERE occurred_epoch_us >= ? AND occurred_epoch_us < ? LIMIT 1",
                bounds,
            ).fetchone() is not None
            unpriced = connection.execute(
                "SELECT 1 FROM unpriced_usage_events e WHERE occurred_epoch_us >= ? AND occurred_epoch_us < ? "
                "AND NOT EXISTS (SELECT 1 FROM usage_events p WHERE p.raw_id=e.raw_id) LIMIT 1",
                bounds,
            ).fetchone() is not None
            if not priced and not unpriced:
                status = "unavailable"
            elif unpriced and priced:
                status = "partial"
            elif unpriced:
                status = "unpriced"
            else:
                status = "priced"
            output.append({"date": current.isoformat(), "status": status})
            current += timedelta(days=1)
        return tuple(output)

    key = (
        _connection_identity(connection),
        timezone,
        local_today.isoformat(),
        _table_activity_stamp(connection),
    )
    return [dict(item) for item in _memo("day_coverage", key, compute)]


def _value_marker(is_exact: bool, value: float | None) -> str | None:
    if value is None or is_exact:
        return None
    return "≈"


def _new_stat(key: str, name: str, **extra) -> dict:
    """Running totals shared by a summary's model rows and tool rows."""
    return {
        "key": key,
        "name": name,
        "value": Decimal(0),
        "tokens": 0,
        "cached": 0,
        "fresh": 0,
        "writes": 0,
        "complete": True,
        "telemetry": True,
        "exactEvents": 0,
        "derivedEvents": 0,
        **extra,
    }


def _bump_stat(
    stat: dict, event: dict, *, measured: int, fresh: int, writes: int, spend: Decimal | None, exact: bool
) -> None:
    if spend is None:
        stat["complete"] = False
    else:
        stat["value"] += spend
    stat["tokens"] += measured
    stat["cached"] += event["cached_input_tokens"]
    stat["fresh"] += fresh
    stat["writes"] += writes
    stat["telemetry"] = stat["telemetry"] and event["telemetry_complete"]
    if exact:
        stat["exactEvents"] += 1
    else:
        stat["derivedEvents"] += 1


def _stat_figures(stat: dict) -> tuple[float | None, float | None, bool]:
    """The value, cache hit rate and exactness a summary row reports."""
    cache_pct = _cache_hit_pct(stat["cached"], stat["fresh"], stat["writes"], complete=stat["telemetry"])
    value = _money(stat["value"]) if stat["complete"] else None
    exact = stat["exactEvents"] > 0 and stat["derivedEvents"] == 0
    return value, cache_pct, exact


def _window_payload(window: ResolvedWindow, bucket_count: int | None = None) -> dict:
    return {
        "key": window.key,
        "label": window.label,
        "from": _iso(window.start),
        "to": _iso(window.end),
        "buckets": window.bucket_count if bucket_count is None else bucket_count,
    }


def _session_subset(session_rows: list[dict], entity_value: Decimal | None, runs: int) -> dict:
    take = min(6, runs, len(session_rows))
    ordered = sorted(
        session_rows,
        key=lambda row: (
            not row["complete"],
            -row["value"] if row["complete"] else Decimal(0),
            -row["tokens"],
        ),
    )
    chosen = ordered[:take]
    if not chosen:
        return {"shownShare": None, "shownTotal": 0.0, "rows": []}
    display: list[Decimal | None] = [row["value"] if row["complete"] else None for row in chosen]
    # Real session values only: presentation never rescales money (contract
    # 4.1/N02). When the shown sessions cover the whole entity KPI the footer
    # legitimately reads $X of $X — 100% coverage is a valid state.
    money = [None if value is None else float(value) for value in display]
    rows = [
        {
            "id": row["id"],
            "project": row["project"],
            "startedAt": _iso(row["startedAt"]),
            "durationMin": max(0, round((row["endedAt"] - row["startedAt"]).total_seconds() / 60)),
            "tokens": row["tokens"],
            "cachePct": row["cachePct"],
            "value": value,
        }
        for row, value in zip(chosen, money)
    ]
    if not any(value is not None for value in display):
        return {"shownShare": None, "shownTotal": None, "rows": rows}
    shown_money = sum((Decimal(str(value)) for value in money if value is not None), Decimal(0))
    shown_share = (
        float(shown_money / entity_value * 100)
        if entity_value and entity_value > 0
        else None
    )
    return {
        "shownShare": shown_share,
        "shownTotal": float(shown_money),
        "rows": rows,
    }


def _accumulate_session(store: dict[str, dict], event: dict, *, value: Decimal | None, complete: bool) -> None:
    session_id = event.get("session_id")
    if not session_id:
        return
    when = event["when"] if isinstance(event.get("when"), datetime) else _parse(event["occurred_at"])
    row = store.setdefault(
        session_id,
        {
            "id": session_id,
            "project": event.get("project"),
            "startedAt": when,
            "endedAt": when,
            "tokens": 0,
            "cached": 0,
            "fresh": 0,
            "writes": 0,
            "value": Decimal(0),
            "complete": True,
        },
    )
    row["startedAt"] = min(row["startedAt"], when)
    row["endedAt"] = max(row["endedAt"], when)
    row["tokens"] += _measured(event)
    row["cached"] += int(event.get("cached_input_tokens") or 0)
    row["fresh"] += _fresh(event)
    row["writes"] += int(event.get("cache_write_tokens") or 0)
    if not complete or value is None:
        row["complete"] = False
    else:
        row["value"] += value
    row["cachePct"] = _cache_hit_pct(row["cached"], row["fresh"], row["writes"])


def aggregate_nav(
    *,
    database_path: Path,
    pricing: PricingEngine,
    timezone: str,
    cadence_seconds: int = 900,
    cadence_minutes: float | None = None,
    now: datetime | None = None,
) -> dict:
    pricing = _snapshot_pricing(pricing)
    now = (now or datetime.now(UTC)).astimezone(UTC)
    if cadence_minutes is not None:
        cadence_seconds = int(cadence_minutes * 60)
    zone = ZoneInfo(timezone)
    local_now = now.astimezone(zone)
    today_start = datetime.combine(local_now.date(), time.min, zone).astimezone(UTC)
    with connect_readonly(database_path) as connection, _report_snapshot(connection):
        today = _tracked_value(
            connection,
            pricing,
            today_start,
            now,
            "all",
            timezone,
            cap_date=local_now.date(),
        )
        burn, tokens_per_day = _seven_day_pace(connection, pricing, now, timezone)
        status, failing_source, last_refresh, stale_minutes = _ingest_status(
            connection, now, cadence_seconds
        )
        day_coverage = _day_coverage(connection, timezone, now)
    return {
        "burnRatePerDay": float(burn) if burn is not None else None,
        "todayUsd": float(today.usage_value) if today.records and today.usage_value is not None else None,
        "todayTokens": int(today.tokens) if today.records else 0,
        "tokensAvgPerDay": tokens_per_day,
        "todayKnown": bool(today.records) and today.usage_value is not None,
        "todayComplete": today.complete if today.records else False,
        "lastRefreshAt": last_refresh,
        "cadenceSeconds": cadence_seconds,
        "cadenceMinutes": cadence_seconds / 60,
        "status": status,
        "failingSource": failing_source,
        "staleMinutes": stale_minutes,
        "generatedAt": _iso(now),
        "dayCoverage": day_coverage,
    }


def _merge_tracked_parts(a: TrackedParts, b: TrackedParts) -> TrackedParts:
    merged_unpriced = dict(a.unpriced_models)
    for model_key, count in b.unpriced_models.items():
        merged_unpriced[model_key] = merged_unpriced.get(model_key, 0) + count
    return TrackedParts(
        priced=a.priced + b.priced,
        published=a.published + b.published,
        subscriptions=a.subscriptions + b.subscriptions,
        complete=a.complete and b.complete,
        tokens=a.tokens + b.tokens,
        records=a.records + b.records,
        valued_records=a.valued_records + b.valued_records,
        session_ids=a.session_ids | b.session_ids,
        unpriced_models=merged_unpriced,
        unpriced_tokens=a.unpriced_tokens + b.unpriced_tokens,
    )


def _compute_month_usage_slice(
    connection,
    pricing: PricingEngine,
    start: datetime,
    end: datetime,
    tool: str,
    machine: str,
    zone: ZoneInfo,
    *,
    independent: bool = False,
) -> tuple[TrackedParts, dict[str, Decimal], dict[str, bool]]:
    slices = _usage_slices(connection, pricing, start, end, machine, zone)
    if slices is not None:
        parts = TrackedParts()
        totals = defaultdict(Decimal)
        flags = {}
        for _, groups in slices:
            for (_, key), group in groups.items():
                if tool != "all" and key != tool:
                    continue
                _combine_parts(parts, group.parts)
                if group.parts.valued_records:
                    totals[key] += group.parts.priced + group.parts.published
                if not group.parts.complete or not group.mix.telemetry_complete:
                    flags[key] = False
        return parts, dict(totals), flags
    events, unpriced = _load_usage_events(connection, start, end, tool, machine)
    if independent and any(
        _shared_candidate(r) for r in chain(events, unpriced)
    ):
        raise _SharedIdentity
    enriched = _enrich(events, pricing)
    enriched_unpriced = _enrich(unpriced, pricing)
    parts = _tracked_from_loaded(
        enriched=enriched,
        subscriptions=Decimal(0),
        pricing=pricing,
        enriched_unpriced=enriched_unpriced,
    )
    usage: dict[str, Decimal] = defaultdict(Decimal)
    complete: dict[str, bool] = defaultdict(lambda: True)
    for event in enriched:
        if event["spend"] is not None:
            usage[event["tool_key"]] += event["spend"]
        else:
            complete[event["tool_key"]] = False
    for event in enriched_unpriced:
        value = event["spend"]
        if value is not None:
            usage[event["tool_key"]] += value
        else:
            complete[event["tool_key"]] = False
        if not event.get("telemetry_complete", True):
            complete[event["tool_key"]] = False
    return parts, dict(usage), dict(complete)


def _month_usage(
    connection, pricing: PricingEngine, start: datetime, end: datetime, tool: str,
    machine: str = "all", *, zone: ZoneInfo | None = None,
) -> tuple[TrackedParts, dict[str, Decimal], dict[str, bool]]:
    """Month-to-date usage value per tool plus completeness, loaded once.

    Splits settled full hours ``[start, settled_end)`` from the current partial
    hour ``[settled_end, end)`` so 15-second ticks only enrich the live hour.
    """
    if zone is None:
        zone = ZoneInfo("UTC")
    pricing = _snapshot_pricing(pricing)
    conn_id = _connection_identity(connection)
    p_digest = pricing_digest(pricing)
    settled_end = end.replace(minute=0, second=0, microsecond=0)
    if settled_end > start:
        settled_key = (
            conn_id,
            p_digest,
            tool,
            machine,
            _iso(start),
            _iso(settled_end),
            _range_fingerprint(connection, start, settled_end, tool),
        )
        try:
            settled_parts, settled_usage, settled_complete = _memo(
                "month_usage_settled",
                settled_key,
                lambda: _compute_month_usage_slice(
                    connection, pricing, start, settled_end, tool, machine, zone, independent=True
                ),
            )
            if end <= settled_end:
                return settled_parts, dict(settled_usage), dict(settled_complete)
            live_parts, live_usage, live_complete = _compute_month_usage_slice(
                connection, pricing, settled_end, end, tool, machine, zone, independent=True
            )
        except _SharedIdentity:
            return _compute_month_usage_slice(connection, pricing, start, end, tool, machine, zone)
        merged_usage = dict(settled_usage)
        for tk, val in live_usage.items():
            merged_usage[tk] = merged_usage.get(tk, Decimal(0)) + val
        merged_complete = dict(settled_complete)
        for tk, ok in live_complete.items():
            merged_complete[tk] = merged_complete.get(tk, True) and ok
        return _merge_tracked_parts(settled_parts, live_parts), merged_usage, merged_complete

    key = (
        conn_id,
        p_digest,
        tool,
        machine,
        _iso(start),
        _iso(end),
        _range_fingerprint(connection, start, end, tool),
    )
    parts, usage, complete = _memo(
        "month_usage",
        key,
        lambda: _compute_month_usage_slice(connection, pricing, start, end, tool, machine, zone),
    )
    return parts, dict(usage), dict(complete)


def _accumulate_heatmap(events, zone: ZoneInfo) -> dict[tuple[int, int], Decimal]:
    heat: dict[tuple[int, int], Decimal] = defaultdict(Decimal)
    for event in events:
        spend = event["spend"]
        if spend is None:
            continue
        local = event["when"].astimezone(zone)
        heat[(local.weekday(), local.hour)] += spend
    return dict(heat)


def _heatmap_cells(
    connection,
    pricing: PricingEngine,
    start: datetime,
    end: datetime,
    tool: str,
    zone: ZoneInfo,
    machine: str = "all",
) -> dict[tuple[int, int], Decimal]:
    pricing = _snapshot_pricing(pricing)
    conn_id = _connection_identity(connection)
    p_digest = pricing_digest(pricing)
    zone_key = str(zone)

    def _compute_slice(s: datetime, e: datetime, *, independent=False) -> dict[tuple[int, int], Decimal]:
        slices = _usage_slices(connection, pricing, s, e, machine, zone)
        if slices is not None:
            result = defaultdict(Decimal)
            for _, groups in slices:
                for (_, key), group in groups.items():
                    if tool == "all" or tool == key:
                        for cell, amount in group.heat.items():
                            result[cell] += amount
            return dict(result)
        events, unpriced = _load_usage_events(connection, s, e, tool, machine)
        if independent and any(
            _shared_candidate(r) for r in chain(events, unpriced)
        ):
            raise _SharedIdentity
        return _accumulate_heatmap(chain(_enrich(events, pricing), _enrich(unpriced, pricing)), zone)

    # Split rolling [start, end) into settled full hours [settled_start, settled_end)
    # plus at most two partial-hour edges so 4-week heatmap stays warm all hour.
    settled_end = end.replace(minute=0, second=0, microsecond=0)
    settled_start = start.replace(minute=0, second=0, microsecond=0)
    if settled_start < start:
        settled_start += timedelta(hours=1)
    if settled_end > settled_start:
        settled_key = (
            conn_id,
            p_digest,
            tool,
            machine,
            zone_key,
            _iso(settled_start),
            _iso(settled_end),
            _range_fingerprint(connection, settled_start, settled_end, tool),
        )
        try:
            merged = dict(
                _memo(
                    "heatmap_settled",
                    settled_key,
                    lambda: _compute_slice(settled_start, settled_end, independent=True),
                )
            )
            for edge_start, edge_end in ((start, settled_start), (settled_end, end)):
                if edge_end > edge_start:
                    for cell, amount in _compute_slice(edge_start, edge_end, independent=True).items():
                        merged[cell] = merged.get(cell, Decimal(0)) + amount
        except _SharedIdentity:
            return _compute_slice(start, end)
        return merged

    key = (
        conn_id,
        p_digest,
        tool,
        machine,
        zone_key,
        _iso(start),
        _iso(end),
        _range_fingerprint(connection, start, end, tool),
    )
    return dict(_memo("heatmap", key, lambda: _compute_slice(start, end)))


def _waste_bundle(
    *,
    cache_opportunities: list[tuple[str, Decimal]],
    cache_threshold: float,
    month_usage: dict[str, Decimal],
    monthly_plans: dict[str, tuple[str, Decimal]],
    capacity: list[dict],
    window_days: Decimal,
    month_accrual: dict[str, Decimal] | None = None,
    month_usage_complete: dict[str, bool] | None = None,
) -> dict:
    """Descriptive improvement items, never fabricated cash claims.

    The cache item is a hypothetical reference-value counterfactual against
    the configured target, not recoverable money. The plan item compares
    month-to-date reference usage with configured accrual over the SAME
    interval and is withheld when coverage does not support a verdict; it
    never advises downgrades or manufacturing usage.
    """
    items: list[dict] = []
    gap = sum((savings for _, savings in cache_opportunities), Decimal(0))
    if gap > 0:
        titles = list(dict.fromkeys(name for name, _ in cache_opportunities))
        daily_gap = gap / window_days if window_days > 0 else gap
        items.append(
            {
                "key": "cache_gap",
                "title": "Cache reuse below target",
                "detail": f"{', '.join(titles)} below the {cache_threshold * 100:.0f}% cache target",
                "fix": "Hypothetical reference-value difference if the target were met; enable context reuse where practical. Not recoverable money.",
                "perDay": float(_round_cents(daily_gap)),
            }
        )
    idle_keys = {
        card["providerKey"]
        for card in capacity
        if not card["isPayg"] and card["peakPct"] is not None and Decimal(str(card["peakPct"])) <= IDLE_PEAK_PCT
    }
    unread_keys = {
        card["providerKey"]
        for card in capacity
        if not card["isPayg"] and card["peakPct"] is None
    }
    underuse_candidate = None
    idle_candidate = None
    for tool_key, (name, monthly) in monthly_plans.items():
        if monthly <= 0:
            continue
        daily = monthly / Decimal(30)
        if tool_key in idle_keys:
            if idle_candidate is None or monthly > idle_candidate[1]:
                idle_candidate = (tool_key, monthly, daily, name)
            continue
        if tool_key in unread_keys:
            continue
        # Same-period comparison: MTD reference usage against MTD configured
        # accrual, not against the full month (C02). A verdict needs complete
        # priced coverage of the elapsed period.
        usage = month_usage.get(tool_key, Decimal(0))
        accrued = (month_accrual or {}).get(tool_key)
        # Absent from the completeness map means complete: only explicitly
        # unpriced tools are marked False.
        complete = (month_usage_complete or {}).get(tool_key, True)
        if accrued is None or accrued <= 0 or not complete:
            continue
        ratio = usage / accrued
        if ratio < 1 and (underuse_candidate is None or ratio < underuse_candidate[0]):
            underuse_candidate = (ratio, tool_key, monthly, daily, name, usage, accrued)
    if underuse_candidate:
        _ratio, tool_key, monthly, daily, name, usage, accrued = underuse_candidate
        items.append(
            {
                "key": "plan_underuse",
                "title": f"{name} usage is below its accrual pace",
                "detail": (
                    f"${float(usage):.2f} of reference usage this month versus "
                    f"${float(accrued):.2f} configured accrual over the same days. "
                    "A comparison, not a cash saving."
                ),
                "fix": f"Review whether {name} still fits how you work",
                "perDay": float(_round_cents(daily)),
            }
        )
    if idle_candidate:
        tool_key, monthly, daily, name = idle_candidate
        items.append(
            {
                "key": "idle_plan",
                "title": f"{name} sits idle",
                "detail": f"Quota consumption is ~0 while the plan still bills ${float(monthly):.2f}/month.",
                "fix": f"Review whether {name} is still needed",
                "perDay": float(_round_cents(daily)),
            }
        )
    per_day = _round_cents(sum((Decimal(str(item["perDay"])) for item in items), Decimal(0)))
    return {
        "perDay": float(per_day),
        "perMonth": float(per_day * Decimal(30)),
        "items": items,
    }


def aggregate_summary(
    *,
    database_path: Path,
    pricing: PricingEngine,
    window_key: str,
    tool: str,
    timezone: str,
    cache_threshold: float,
    cadence_seconds: int = 900,
    now: datetime | None = None,
    quotas: list[dict] | None = None,
    activity: list[dict] | None = None,
    machine: str = "all",
) -> dict:
    pricing = _snapshot_pricing(pricing)
    now = (now or datetime.now(UTC)).astimezone(UTC)
    window = resolve_window(window_key, now=now, timezone=timezone)
    zone = ZoneInfo(timezone)
    with connect_readonly(database_path) as connection, _report_snapshot(connection):
        window = _actualize_all_window(connection, window, timezone)
        buckets = _bucket_plan(window, zone)
        bucket_starts = [b[0] for b in buckets]
        local_now = now.astimezone(zone)
        today_start = datetime.combine(local_now.date(), time.min, zone).astimezone(UTC)
        slices = _usage_slices(
            connection, pricing, window.start, window.end, machine, zone, cuts=[*bucket_starts, today_start],
            day=window.key == "1d",
        )
        enriched, enriched_unpriced = (
            _enriched_usage(connection, pricing, window.start, window.end, tool, machine)
            if slices is None else ([], [])
        )
        loaded_events = (*enriched, *enriched_unpriced)
        charge_conflicts: list[str] = []
        authority = _cost_buckets(connection, window.start, window.end, machine, conflicts=charge_conflicts)
        account_view = machine == "all"
        subscription_total, subscription_by_tool = (
            _subscription_cost(connection, window.start, window.end, timezone, cap_date=local_now.date())
            if account_view else (Decimal(0), {})
        )
        if tool != "all":
            subscription_tool = _subscription_tool_key(tool)
            subscription_total = subscription_by_tool.get(subscription_tool, Decimal(0))
            subscription_by_tool = {tool: subscription_total} if subscription_total else {}
        parts = _tracked_from_loaded(
            enriched=enriched,
            subscriptions=subscription_total,
            pricing=pricing,
            enriched_unpriced=enriched_unpriced,
        )
        bucket_usd = [Decimal(0) for _ in buckets]
        bucket_has_value = [False] * len(buckets)
        bucket_complete = [True] * len(buckets)
        model_stats: dict[tuple[str, str], dict] = {}
        tool_stats: dict[str, dict] = {}
        mix = TokenMix()
        api_equivalent_value = Decimal(0)
        api_equivalent_tokens = 0
        api_equivalent_complete = True

        def add_bucket_value(index: int, value: Decimal | None) -> None:
            if value is None:
                bucket_complete[index] = False
            else:
                bucket_usd[index] += value
                bucket_has_value[index] = True

        def ensure_model(model_key: str, tool_key: str) -> dict:
            model_key = reporting_model_key(model_key)
            key = (model_key, tool_key)
            stat = model_stats.get(key)
            if stat is None:
                stat = _new_stat(model_key, display_model(model_key), toolKey=tool_key, runs=set())
                model_stats[key] = stat
            return stat

        def ensure_tool(tool_key: str) -> dict:
            stat = tool_stats.get(tool_key)
            if stat is None:
                stat = _new_stat(tool_key, tool_name(tool_key), series=[0] * len(buckets))
                tool_stats[tool_key] = stat
            return stat

        # Fold whole segments into the same model/tool counters as the
        # event path. Account-wide opportunities are independent of the
        # selected tool. The selected window's spend and heat are scoped.
        slice_heat = defaultdict(Decimal)
        slice_today = TrackedParts()
        savings = Decimal(0)
        cache_groups = {}
        unavailable = set()
        for begin, groups in slices or ():
            index = _bucket_index(begin, buckets, bucket_starts=bucket_starts)
            for pair, group in groups.items():
                model_key, tool_key = pair
                if not group.parts.complete or not group.mix.telemetry_complete:
                    unavailable.add(pair)
                if pair not in unavailable:
                    if pair not in cache_groups:
                        cache_groups[pair] = CacheReadings()
                    cache_groups[pair].merge(group.cache)
                if begin >= today_start:
                    _combine_parts(slice_today, group.parts)
                if tool != "all" and tool_key != tool:
                    continue
                model = ensure_model(model_key, tool_key)
                tool_stat = ensure_tool(tool_key)
                _merge_group_stat(model, group)
                _merge_group_stat(tool_stat, group)
                model["runs"].update(group.parts.session_ids)
                tool_stat["series"][index] += group.parts.tokens
                if tool != "all":
                    bucket_complete[index] &= group.parts.complete
                    if group.parts.valued_records:
                        add_bucket_value(index, group.parts.priced + group.parts.published)
                _combine_parts(parts, group.parts)
                _combine_mix(mix, group.mix)
                api_equivalent_value += group.api_value
                api_equivalent_tokens += group.api_tokens
                api_equivalent_complete &= group.api_complete
                for cell, amount in group.heat.items():
                    slice_heat[cell] += amount
                if group.cache.saved is None:
                    savings = None
                elif savings is not None:
                    savings += group.cache.saved

        for event in loaded_events:
            model = ensure_model(event["model_key"], event["tool_key"])
            tool_stat = ensure_tool(event["tool_key"])
            measured = _measured(event)
            computed = event["computed_total"]
            if computed is None:
                # A stored row whose model no longer prices must not blank the window.
                api_equivalent_complete = False
            else:
                api_equivalent_value += computed
                api_equivalent_tokens += measured
            if not event["telemetry_complete"]:
                api_equivalent_complete = False
            spend = event["spend"]
            fresh = _fresh(event)
            writes = int(event.get("cache_write_tokens") or 0)
            if event.get("session_id"):
                model["runs"].add(event["session_id"])
            index = _bucket_index(event["when"], buckets, bucket_starts=bucket_starts)
            tool_stat["series"][index] += measured
            if tool != "all":
                add_bucket_value(index, spend)
            mix.add_event(event)
            exact = spend is not None and _event_is_exact(event)
            for stat in (model, tool_stat):
                _bump_stat(stat, event, measured=measured, fresh=fresh, writes=writes, spend=spend, exact=exact)

        for tool_key, amount in subscription_by_tool.items():
            ensure_tool(tool_key)

        month_start = _month_start_utc(now, zone)
        month_parts, month_usage, month_usage_complete = _month_usage(
            connection, pricing, month_start, now, tool, machine, zone=zone
        )
        account_events: tuple[dict, ...] = loaded_events
        if tool != "all":
            # Waste and the capacity cards describe the account. The plans and
            # accrual they compare against cover every tool, so their usage
            # does too: a tool the filter hides is not a tool with no usage.
            # month_parts stays filtered for the selected tool's own plan
            # comparison.
            _all_parts, month_usage, month_usage_complete = _month_usage(
                connection, pricing, month_start, now, "all", machine, zone=zone
            )
            if slices is None:
                account_events = tuple(usage_projection(connection, pricing, window.start, window.end, "all", machine))
        # OpenCode and ZCode use different plan keys but the provider returns
        # identical quota counters: they consume one shared Z.AI subscription.
        # Attribute both harnesses' published-rate value to that single plan.
        month_usage = dict(month_usage)
        month_usage["opencode"] = month_usage.get("opencode", Decimal(0)) + month_usage.get(
            "zcode", Decimal(0)
        )
        month_usage_complete = dict(month_usage_complete)
        month_usage_complete["opencode"] = month_usage_complete.get(
            "opencode", True
        ) and month_usage_complete.get("zcode", True)
        monthly_plans: dict[str, tuple[str, Decimal]] = {}
        subscription_rows = []
        plan_terms = effective_terms(connection, include_plan_end=True) if account_view else ()
        for row in plan_terms:
            if row["start_date"] > local_now.date().isoformat() or (row["end_date"] and row["end_date"] < local_now.date().isoformat()):
                continue
            amount = Decimal(str(row["amount_usd"]))
            monthly = _monthly_equivalent(amount, row["cadence"])
            note = None
            if row["cadence"] in ("quarterly", "annual"):
                note = f"${float(amount):.2f} {row['cadence']}; ${float(monthly):.2f}/mo equivalent"
            zero = amount <= 0
            if not plan_has_ended(row["plan_end"], local_now.date()):
                subscription_rows.append(
                    {
                        "name": row["name"],
                        "toolKey": row["tool_key"],
                        "amountUsd": None if zero else float(amount),
                        "cadence": row["cadence"],
                        "note": None if zero else note,
                        "monthlyEquivalent": None if zero else float(monthly),
                        "planState": "no paid plan" if zero else "paid",
                    }
                )
            if zero:
                continue
            sub_tool = _subscription_tool_key(row["tool_key"])
            old_name, old_monthly = monthly_plans.get(sub_tool, (row["name"], Decimal(0)))
            plan_name = TOOL_NAMES.get(sub_tool, sub_tool) + " configured plans" if old_monthly else old_name
            monthly_plans[sub_tool] = (plan_name, old_monthly + monthly)

        machines_list = list_machines(connection, now=now)
        machines_by_id = {m["id"]: m["name"] for m in machines_list}
        quota_rows = quotas if quotas is not None else _load_quota_rows(connection, now=now)
        activity_rows = activity if activity is not None else _load_activity_rows(connection, machine)
        active_tools = active_provider_keys(connection, now)
        capacity = _capacity_from_rows(quota_rows, now=now, month_to_date=month_usage,
                                       in_use=providers_in_use(connection, now), active=active_tools)
        _attach_observed_grok_routes(capacity, connection)
        apply_forecasts(
            capacity,
            load_pace_samples(connection, now),
            now=now,
            active=active_tools,
        )
        apply_balance_runway(capacity, connection, now=now)
        capacity_forecast = read_forecast_view(connection)
        activity_payload = _activity_from_rows(activity_rows, machines_by_id)
        status, failing_source, _last_refresh, _stale = _ingest_status(
            connection, now, cadence_seconds
        )
        if slices is not None and window.start <= today_start and window.end == now:
            today = slice_today
        elif tool == "all" and window.start <= today_start and window.end == now:
            today_enriched = [e for e in enriched if today_start <= e["when"] < now]
            today_unpriced = [e for e in enriched_unpriced if today_start <= e["when"] < now]
            today = _tracked_from_loaded(
                enriched=today_enriched,
                subscriptions=Decimal(0),
                pricing=pricing,
                enriched_unpriced=today_unpriced,
            )
        else:
            today = _tracked_value(
                connection,
                pricing,
                today_start,
                now,
                "all",
                timezone,
                cap_date=local_now.date(),
                machine=machine,
            )
        selected_today = None
        if tool != "all" and window.key == "1d":
            if slices is not None:
                # The Today bars start at local midnight and shift with
                # the clock. Read only that tool and span for the bars.
                # Reuse the full summary for all account-level figures.
                selected = _load_enriched(connection, pricing, today_start, now, tool, machine)
                today_events = [*selected[0], *selected[1]]
            elif window.start <= today_start:
                today_events = [e for e in loaded_events if e["when"] >= today_start]
            else:
                # Local midnight is outside the last 24 hours only in the final
                # hour of a 25-hour day.
                today_events = usage_projection(connection, pricing, today_start, now, tool, machine)
            selected_today = _since_midnight(today_events, pricing, today_start, now, zone)
        day_coverage = _day_coverage(connection, timezone, now)
        heat_start, heat_end, heat_fallback = _heatmap_window(window, now, timezone)
        if heat_start == window.start and heat_end == window.end:
            heat = slice_heat if slices is not None else _accumulate_heatmap(loaded_events, zone)
        else:
            heat = _heatmap_cells(connection, pricing, heat_start, heat_end, tool, zone, machine)
        # The heatmap can supply complete days to the pace reader. A HUD
        # request on its own never has to build these analytical groups.
        burn, tokens_per_day = _seven_day_pace(connection, pricing, now, timezone, machine)
        heatmap = [
            {"weekday": weekday, "hour": hour, "value": float(value), "unit": "reference_usd"}
            for (weekday, hour), value in sorted(heat.items())
        ]

        series = [
            {"bucketStart": start_iso, "bucketKey": key, "label": label, "total": 0.0, "byTool": {}}
            for _start, _end, start_iso, label, key in buckets
        ]
        for tool_key, stat in tool_stats.items():
            for index, tokens in enumerate(stat["series"]):
                series[index]["byTool"][tool_key] = float(tokens)
        _finalize_series(series)
        if tool != "all":
            for index, bucket in enumerate(series):
                complete = bucket_complete[index]
                bucket["bucketUsd"] = float(bucket_usd[index]) if complete or bucket_has_value[index] else None
                bucket["bucketUsdComplete"] = complete

        tracked_value = parts.known if parts.complete else None
        effective_cost_per_million = (
            api_equivalent_value / Decimal(api_equivalent_tokens) * Decimal(1_000_000)
            if api_equivalent_tokens
            else None
        )
        effective_cost_coverage = (
            Decimal(api_equivalent_tokens) / Decimal(parts.tokens) * Decimal(100)
            if parts.tokens
            else None
        )
        models = []
        for stat in model_stats.values():
            value, cache_pct, exact = _stat_figures(stat)
            public = {
                "key": stat["key"],
                "name": stat["name"],
                "toolKey": stat["toolKey"],
                "value": value,
                "tokens": stat["tokens"],
                "cachePct": cache_pct,
                "runs": len(stat["runs"]),
                "isExact": exact,
                "valueMarker": _value_marker(exact, value),
            }
            models.append(public)
        if slices is None:
            cache_opportunities = _cache_opportunities(account_events, pricing, cache_threshold)
            saved = _cache_savings(events=loaded_events, pricing=pricing)
        else:
            saved = float(savings) if savings is not None else None
            cache_opportunities = []
            for pair, readings in cache_groups.items():
                if pair not in unavailable:
                    amount = readings.target(cache_threshold)
                    if amount is not None and amount > 0:
                        cache_opportunities.append((display_model(pair[0]), amount))
        models.sort(key=lambda row: (row["value"] is None, -(row["value"] or 0), -row["tokens"]))
        tools = []
        for stat in tool_stats.values():
            value, cache_pct, exact = _stat_figures(stat)
            tools.append(
                {
                    "key": stat["key"],
                    "name": stat["name"],
                    "tokens": stat["tokens"],
                    "value": value,
                    "cachePct": cache_pct,
                    "isExact": exact,
                    "valueMarker": _value_marker(exact, value),
                    "share": (
                        float(Decimal(str(value)) / tracked_value * 100)
                        if value is not None and tracked_value
                        else None
                    ),
                }
            )
        tools.sort(key=lambda row: (row["value"] is None, -(row["value"] or 0), -row["tokens"]))
        window_days = Decimal(str(max((window.end - window.start).total_seconds() / 86400, 1 / 24)))
        # Configured accrual month-to-date per tool over the SAME interval as
        # month_usage — the plan-underuse comparison never mixes periods.
        month_accrual_total, month_accrual = (
            _subscription_cost(connection, month_start, now, timezone, cap_date=local_now.date())
            if account_view else (Decimal(0), {})
        )
        waste = _waste_bundle(
            cache_opportunities=cache_opportunities,
            cache_threshold=cache_threshold,
            month_usage=month_usage,
            monthly_plans=monthly_plans,
            capacity=capacity,
            window_days=window_days,
            month_accrual=month_accrual,
            month_usage_complete=month_usage_complete,
        )
        next_month = _next_month_start_utc(now, zone)
        all_plan_cost, plan_costs = (
            _subscription_cost(connection, month_start, next_month.astimezone(UTC), timezone)
            if account_view else (Decimal(0), {})
        )
        plan_cost = all_plan_cost if tool == "all" else plan_costs.get(_subscription_tool_key(tool), Decimal(0))
        # Same-period comparison (C02): month-to-date reference usage versus
        # configured accrual for the identical elapsed interval. The full
        # month's configured cost travels separately as context, never as the
        # denominator of an MTD ratio.
        accrual_to_date = (
            month_accrual_total
            if tool == "all"
            else month_accrual.get(_subscription_tool_key(tool), Decimal(0))
        )
        usage_month = month_parts.priced + month_parts.published
        projected_value, multiple_basis, multiple = plan_value_comparison(
            usage_month,
            complete=month_parts.complete,
            accrual_to_date=accrual_to_date,
        )
        projected = {
            "value": _money(projected_value),
            "valueBasis": "reference usage, month to date",
            "planCost": float(accrual_to_date) if account_view else None,
            "fullMonthPlanCost": float(plan_cost) if account_view else None,
            "multiple": multiple,
            "multipleBasis": multiple_basis,
            "method": (
                "Month-to-date reference usage versus configured accrual over the same elapsed days. "
                "A comparison at published rates, not a bill."
                if account_view else "Month-to-date reference usage on this computer. Plans are account-wide."
            ),
        }
        mean_session = (
            float(tracked_value / Decimal(parts.sessions))
            if tracked_value is not None and parts.sessions
            else None
        )
        return {
            "window": _window_payload(window, len(buckets)),
            "generatedAt": _iso(now),
            "displayTimezone": timezone,
            "cadenceSeconds": cadence_seconds,
            "cadenceMinutes": cadence_seconds / 60,
            "status": status,
            "failingSource": failing_source,
            "machines": machines_list,
            "selectedMachine": machine,
            "navigation": {
                "burnRatePerDay": float(burn) if burn is not None else None,
                "todayUsd": _money(today.usage_value) if today.records else None,
                "todayTokens": int(today.tokens) if today.records else 0,
                "tokensAvgPerDay": tokens_per_day,
                "todayKnown": bool(today.records) and today.usage_value is not None,
                "todayComplete": today.complete if today.records else False,
                "todayBasis": "reference usage value (configured cost reported separately)",
                "dayCoverage": day_coverage,
            },
            "coverage": {
                "exactProviders": ["Codex / OpenAI", "Claude Code / Anthropic"],
                "derivedProviders": [
                    "Z.AI Coding Plan / OpenCode / ZCode",
                    "SuperGrok / Grok Build",
                    "OpenRouter",
                    "Muse Code (Meta)",
                ],
                "note": "Exact providers use invoice or native cost; derived providers use official published rates and render ≈.",
            },
            "totals": {
                "trackedValue": _money(tracked_value),
                "trackedValueMarker": (
                    "≈" if tracked_value is not None and parts.published > 0 else None
                ),
                "priced": float(parts.priced),
                # Token-card published-rate equivalent only. Subscription
                # proration is subscriptionUsd, never this field.
                "publishedRate": float(parts.published),
                "subscriptionUsd": float(parts.subscriptions) if account_view else None,
                "reportedChargesUsd": _reported_charges_for_tool(authority, tool),
                "reportedChargeConflictBuckets": len(charge_conflicts),
                "unpricedTokens": parts.unpriced_tokens,
                "effectiveCostPerMillionTokens": (
                    _money(effective_cost_per_million)
                    if api_equivalent_complete
                    else None
                ),
                "knownEffectiveCostPerMillionTokens": _money(effective_cost_per_million),
                "effectiveCostPricedTokens": api_equivalent_tokens,
                "effectiveCostCoveragePct": _money(effective_cost_coverage),
                "effectiveCostComplete": api_equivalent_complete,
                # Sum of every row that could be valued, even when trackedValue
                # is withheld because some rows are unpriced. Null only when
                # the window has no reliably valued rows at all.
                "knownValue": _money(parts.known) if parts.records else None,
                "unpricedModels": [
                    {
                        "modelKey": model_key,
                        "name": display_model(model_key),
                        "records": count,
                    }
                    for model_key, count in sorted(parts.unpriced_models.items())
                ],
                "tokens": parts.tokens,
                "records": parts.records,
                "sessions": parts.sessions,
                "meanSessionValue": mean_session,
                "cacheReusePct": _cache_reuse(mix),
            },
            "capacity": capacity,
            "capacityForecast": capacity_forecast,
            "activity": activity_payload,
            "waste": waste,
            "cacheSavings": saved,
            "projected": projected,
            "mix": _mix_payload(mix),
            "series": series,
            # Only on a tool-filtered 1d summary: that tool since local midnight.
            **({"today": selected_today} if selected_today else {}),
            "tools": tools,
            "models": models,
            "subscriptions": subscription_rows,
            "heatmap": heatmap,
            "heatmapUnit": "reference usage (USD at documented rates)",
            "heatmapFallback": heat_fallback,
        }


@dataclass(slots=True)
class _DetailSlice:
    """Selected sessions and the all-tool denominator built during the same read."""

    scope: TrackedParts = field(default_factory=TrackedParts)
    selected: TrackedParts = field(default_factory=TrackedParts)
    sessions: dict = field(default_factory=dict)
    mix: TokenMix = field(default_factory=TokenMix)
    cache: CacheReadings = field(default_factory=CacheReadings)
    by_tool: dict = field(default_factory=dict)
    first_tool: str | None = None
    exact: bool = True

    def add(self, row, selection, *, track_scope=True):
        tool, model = selection
        key = row["tool_key"]
        measured = _measured(row)
        amount = row["spend"]
        exact = amount is not None and _event_is_exact(row)
        if track_scope:
            _record(self.scope, row, measured, exact=exact, sessions=False)
            if amount is not None:
                self.by_tool[key] = self.by_tool.get(key, 0) + amount
        if tool != "all" and tool != key:
            return
        if model is not None and reporting_model_key(row["model_key"]) != model:
            return
        self.first_tool = self.first_tool or key
        self.exact &= exact
        _record(self.selected, row, measured, exact=exact, sessions=False)
        self.mix.add_event(row)
        self.cache.add(row, _fresh(row))
        _accumulate_session(self.sessions, row, value=amount, complete=amount is not None)

    def merge(self, other):
        _combine_parts(self.scope, other.scope)
        _combine_parts(self.selected, other.selected)
        _combine_mix(self.mix, other.mix)
        self.first_tool = self.first_tool or other.first_tool
        self.exact &= other.exact
        self.cache.merge(other.cache)
        for sid, origin in other.sessions.items():
            target = self.sessions.get(sid)
            if target is None:
                self.sessions[sid] = dict(origin)
                continue
            target["startedAt"] = min(target["startedAt"], origin["startedAt"])
            target["endedAt"] = max(target["endedAt"], origin["endedAt"])
            for key in ("tokens", "cached", "fresh", "writes", "value"):
                target[key] += origin[key]
            target["complete"] &= origin["complete"]
            target["cachePct"] = _cache_hit_pct(target["cached"], target["fresh"], target["writes"])


def _detail_weight(tables):
    if tables is None:
        return 1
    return sum(8 + len(s.sessions) + len(s.cache.runs) + len(s.by_tool) for s in tables if s)


def _detail_slice(connection, pricing, start, end, machine, selection, summary):
    tables = []
    try:
        for staged in (False, True):
            detail = _DetailSlice()
            row_ids = None
            if summary is not None:
                selected_tool, selected_model = selection
                matched = False
                row_ids = []
                for (model, tool), group in summary[staged].items():
                    _combine_parts(detail.scope, group.parts, sessions=False)
                    if group.parts.valued_records:
                        detail.by_tool[tool] = detail.by_tool.get(tool, 0) + group.parts.priced + group.parts.published
                    if (selected_tool == "all" or selected_tool == tool) and (
                        selected_model is None or selected_model == model
                    ):
                        matched = True
                        if row_ids is not None:
                            if group.row_ids is None or len(row_ids) + len(group.row_ids) > _DETAIL_SEEK_LIMIT:
                                row_ids = None
                            else:
                                row_ids.extend(group.row_ids)
                if not matched:
                    tables.append(detail if detail.scope.records else None)
                    continue
            for batch in _plain_batches(
                connection, pricing, start, end, machine, staged=staged, projection="detail",
                selection=selection if summary is not None else None, row_ids=row_ids,
            ):
                for row in batch:
                    detail.add(row, selection, track_scope=summary is None)
            tables.append(detail if detail.scope.records else None)
    except _SharedIdentity:
        return None
    return tables


def _entity_measurements(connection, pricing, window, machine, zone, buckets, selection, month_start):
    starts = [b[0] for b in buckets]
    token_series = [0] * len(buckets)
    detail = _DetailSlice()
    slices = _usage_slices(
        connection, pricing, window.start, window.end, machine, zone,
        cuts=[*starts, month_start], detail=selection, day=window.key == "1d",
    )
    if slices is not None:
        month = defaultdict(Decimal) if window.start <= month_start else None
        for begin, segment in slices:
            token_series[_bucket_index(begin, buckets, starts)] += segment.selected.tokens
            detail.merge(segment)
            if month is not None and begin >= month_start:
                for key, amount in segment.by_tool.items():
                    month[key] += amount
        return detail, token_series, month

    # Preserve whole-range cross-source reconciliation. An unfiltered
    # model needs just one read even on the fallback path. A tool filter
    # must keep the full account denominator distinct from the selection.
    tool, _ = selection
    rows = _enriched_usage(connection, pricing, window.start, window.end, tool, machine)
    for row in chain(*rows):
        before = detail.selected.tokens
        detail.add(row, selection, track_scope=tool == "all")
        if detail.selected.tokens != before:
            token_series[_bucket_index(row["when"], buckets, starts)] += detail.selected.tokens - before
    if tool != "all":
        scope = _enriched_usage(connection, pricing, window.start, window.end, "all", machine)
        detail.scope = _tracked_from_loaded(
            enriched=scope[0], subscriptions=Decimal(0), pricing=pricing, enriched_unpriced=scope[1]
        )
    return detail, token_series, None


def aggregate_entity(
    *,
    database_path: Path,
    pricing: PricingEngine,
    kind: str,
    key: str,
    window_key: str,
    timezone: str,
    cache_threshold: float,
    now: datetime | None = None,
    quotas: list[dict] | None = None,
    machine: str = "all",
    tool: str | None = None,
) -> dict:
    if kind not in {"model", "tool"}:
        raise ValueError("kind must be model or tool")
    pricing = _snapshot_pricing(pricing)
    now = (now or datetime.now(UTC)).astimezone(UTC)
    window = resolve_window(window_key, now=now, timezone=timezone)
    zone = ZoneInfo(timezone)
    with connect_readonly(database_path) as connection, _report_snapshot(connection):
        window = _actualize_all_window(connection, window, timezone)
        selected_tool = tool if kind == "model" and tool and tool != "all" else None
        tool_filter = key if kind == "tool" else selected_tool or "all"
        buckets = _bucket_plan(window, zone)
        month_start = _month_start_utc(now, zone)
        selection = (tool_filter, reporting_model_key(key) if kind == "model" else None)
        detail, token_series, entity_month_usage = _entity_measurements(
            connection, pricing, window, machine, zone, buckets, selection, month_start
        )
        parts, scope_parts = detail.selected, detail.scope
        mix, session_store = detail.mix, detail.sessions
        entity_tool = key if kind == "tool" else selected_tool or detail.first_tool
        entity_value = parts.usage_value if parts.complete else None
        scope_value = scope_parts.usage_value if scope_parts.complete else None
        already_saved = float(detail.cache.saved) if detail.cache.saved is not None else None
        cache_pct = _cache_reuse(mix)
        opportunity_amount = None
        opportunity_kind = None
        opportunity_detail = "Cost optimization is unavailable until this usage has complete priced token components."
        opportunity_fix = "Wait for priced telemetry before acting on cache opportunity."
        target_savings = detail.cache.target(cache_threshold)
        if entity_value is not None and cache_pct is not None and target_savings is not None:
            actual = Decimal(str(cache_pct)) / Decimal(100)
            target = Decimal(str(cache_threshold))
            if actual < target:
                opportunity_kind = "cache_gap"
                opportunity_amount = float(target_savings)
                opportunity_detail = (
                    f"Cache reuse is {cache_pct:.1f}% versus the {cache_threshold * 100:.0f}% target."
                )
                opportunity_fix = f"Raise cache reuse toward {cache_threshold * 100:.0f}% for this {kind}."
            else:
                opportunity_kind = "healthy"
                opportunity_amount = 0.0
                opportunity_detail = "Cache reuse is at or above the target."
                opportunity_fix = "Review output length and model routing."
        runs = len(session_store)
        series = [
            {
                "bucketStart": start_iso,
                "bucketKey": key,
                "label": label,
                "tokens": float(token_series[index]),
            }
            for index, (_start, _end, start_iso, label, key) in enumerate(buckets)
        ]
        quota_rows = quotas if quotas is not None else _load_quota_rows(connection, now=now)
        if entity_month_usage is None:
            _, entity_month_usage, _ = _month_usage(
                connection, pricing, month_start, now, entity_tool or "all", machine, zone=zone
            )
        capacity = _capacity_from_rows(
            quota_rows,
            now=now,
            month_to_date={
                entity_tool or "": entity_month_usage.get(entity_tool or "", Decimal(0))
            },
        )
        provider_key = entity_tool or key
        provider_card = next((card for card in capacity if card["providerKey"] == provider_key), None)
        if provider_card is None:
            meta = provider_meta(provider_key) or {
                "providerName": tool_name(provider_key),
                "plan": None,
                "isPayg": False,
            }
            provider_limits = []
            plan = meta.get("plan")
            provider_name = meta["providerName"]
            is_payg = bool(meta.get("isPayg"))
        else:
            provider_limits = provider_card["rows"]
            plan = provider_card["plan"]
            provider_name = provider_card["providerName"]
            is_payg = provider_card["isPayg"]
        name = display_model(reporting_model_key(key)) if kind == "model" else tool_name(key)
        value_float = _money(entity_value)
        share_of_tracked = (
            float(entity_value / scope_value * 100)
            if entity_value is not None and scope_value
            else None
        )
        share_of_tokens = (
            parts.tokens / scope_parts.tokens * 100 if scope_parts.tokens else None
        )
        entity_exact = bool(parts.records) and detail.exact
        return {
            "window": _window_payload(window, len(buckets)),
            "generatedAt": _iso(now),
            "name": name,
            "kind": kind,
            **({"selectedTool": selected_tool} if selected_tool else {}),
            "providerKey": provider_key,
            "providerName": provider_name,
            "plan": plan,
            "isExact": entity_exact,
            "valueMarker": _value_marker(entity_exact, value_float),
            "color": tool_color(provider_key),
            "value": value_float,
            "shareOfTrackedValue": share_of_tracked,
            "tokens": parts.tokens,
            "shareOfTokens": share_of_tokens,
            "cachePct": cache_pct,
            "outputTokens": mix.output,
            "runs": runs,
            "valuePerRun": (
                float(entity_value / Decimal(runs)) if entity_value is not None and runs else None
            ),
            "tokensPerRun": (parts.tokens / runs) if runs else None,
            "series": series,
            "mix": _mix_payload(mix),
            "opportunity": {
                "kind": opportunity_kind,
                "amount": opportunity_amount,
                "detail": opportunity_detail,
                "fix": opportunity_fix,
                "alreadySaved": already_saved,
            },
            "providerLimits": provider_limits,
            "sessions": _session_subset(list(session_store.values()), entity_value, runs),
            "isPayg": is_payg,
        }


def _health_state_fingerprint(connection) -> tuple:
    """Everything /health reads: ingest runs, events, quotas, gaps, buckets."""
    return (
        _table_activity_stamp(connection),
        # A run that changed nothing only moves its row's finished_at.
        tuple(connection.execute("SELECT COUNT(*), MAX(id), MAX(finished_at) FROM ingest_runs").fetchone()),
        tuple(connection.execute("SELECT COUNT(*), MAX(id), MAX(polled_at) FROM quotas").fetchone()),
        tuple(tuple(row) for row in connection.execute("SELECT model_key, occurrences FROM pricing_gaps ORDER BY model_key")),
        tuple(connection.execute("SELECT COUNT(*), MAX(id), COALESCE(SUM(cost_usd), 0) FROM provider_cost_buckets").fetchone()),
    )


def aggregate_health_cached(
    *,
    database_path: Path,
    now: datetime | None = None,
    timezone: str = "UTC",
    pricing: PricingEngine | None = None,
) -> dict:
    """``aggregate_health`` shared across requests with the same clock and data.

    /health is polled alongside every summary and cost ~50 ms (day coverage
    walks every day since the first event); between two ingest cycles nothing
    it reads can change, so the payload is reused per (clock, fingerprint).
    """
    now = (now or datetime.now(UTC)).astimezone(UTC)
    engine = _snapshot_pricing(pricing)
    with connect_readonly(database_path) as connection:
        fingerprint = _health_state_fingerprint(connection)
    key = (
        str(database_path),
        timezone,
        _iso(now),
        pricing_digest(engine) if engine is not None else None,
        fingerprint,
    )
    return _memo(
        "health",
        key,
        lambda: aggregate_health(database_path=database_path, now=now, timezone=timezone, pricing=engine),
    )


def _provider_charge_variance(connection, pricing: PricingEngine | None) -> float | None:
    bounds = connection.execute(
        "SELECT MIN(starting_at), MAX(ending_at) FROM provider_cost_buckets "
        "WHERE source IN ('openai_admin','anthropic_admin')"
    ).fetchone()
    if pricing is None or not bounds[0] or not bounds[1]:
        return None
    start, end = _parse(bounds[0]), _parse(bounds[1])
    billed_ranges = defaultdict(set)
    provider_total = Decimal(0)
    for bucket in _load_cost_buckets(connection, start, end):
        if bucket["source"] not in ORGANIZATION_SOURCES:
            continue
        if verified_bucket_id(bucket) is None:
            return None
        key = (bucket["source"], bucket["organization_scope"], bucket["project_id"])
        billed_ranges[key].add((epoch_micros(_parse(bucket["starting_at"])), epoch_micros(_parse(bucket["ending_at"]))))
        provider_total += Decimal(str(bucket["cost_usd"]))
    if not provider_total:
        return None
    billed_sources = tuple(sorted({key[0] for key in billed_ranges}))
    placeholders = ",".join("?" for _ in billed_sources)
    rows = [
        dict(row)
        for table in ("usage_events", "unpriced_usage_events")
        for row in connection.execute(
            f"SELECT * FROM {table} WHERE source IN ({placeholders}) "
            "AND occurred_epoch_us >= ? AND occurred_epoch_us < ?",
            (*billed_sources, epoch_micros(start), epoch_micros(end)),
        )
    ]
    reconciled, _ = reconcile_events(rows)
    computed = Decimal(0)
    matched = set()
    for event in reconciled:
        row = event.row
        if verified_bucket_id(row) is None:
            return None
        key = (row["source"], row["organization_scope"], row["project"])
        epoch = row["occurred_epoch_us"]
        covered = {(lo, hi) for lo, hi in billed_ranges.get(key, ()) if lo <= epoch < hi}
        if not covered:
            continue
        value = _try_price_event(pricing, row)
        if value is None:
            return None
        matched.update((key, window) for window in covered)
        computed += value
    if matched != {(key, window) for key, ranges in billed_ranges.items() for window in ranges}:
        return None
    return float((provider_total - computed) / provider_total * 100)


def aggregate_health(
    *,
    database_path: Path,
    now: datetime | None = None,
    timezone: str = "UTC",
    pricing: PricingEngine | None = None,
) -> dict:
    pricing = _snapshot_pricing(pricing)
    now = (now or datetime.now(UTC)).astimezone(UTC)
    from spend_app.usage_inventory import observations
    since = now - timedelta(hours=24)
    with connect_readonly(database_path) as connection:
        sources = [row[0] for row in connection.execute("SELECT DISTINCT source FROM ingest_runs")]
        history = observations(connection, cuts=(since, now))
        recent = defaultdict(int)
        if history is not None:
            lo, hi = epoch_micros(since), epoch_micros(now)
            for item in history:
                if lo <= item.start_us < hi:
                    recent[item.source] += item.events
        else:
            for table in ("usage_events", "unpriced_usage_events"):
                visible = (" AND NOT EXISTS (SELECT 1 FROM usage_events p WHERE p.raw_id=e.raw_id)"
                           if table == "unpriced_usage_events" else "")
                for name, n in connection.execute(
                    f"SELECT source,COUNT(*) FROM {table} e WHERE occurred_at>=? AND occurred_at<?{visible} GROUP BY source",
                    (_iso(since), _iso(now)),
                ):
                    recent[name] += n
        ingest = []
        for source in sorted(sources):
            latest = connection.execute(
                "SELECT finished_at,status,error FROM ingest_runs WHERE source=? ORDER BY id DESC LIMIT 1",
                (source,),
            ).fetchone()
            count = recent[source]
            status = latest["status"] if latest else "never"
            from spend_app.diagnostics import safe_reason
            error = safe_reason(latest["error"], source) if latest else None
            last_success = connection.execute(
                "SELECT MAX(finished_at) FROM ingest_runs WHERE source=? AND status IN ('success','partial')",
                (source,),
            ).fetchone()[0]
            if status == "skipped" and latest and "not configured" in (latest["error"] or ""):
                status = "unavailable"
                error = "unavailable — credential missing"
            ingest.append(
                {
                    "source": source,
                    "lastSuccess": last_success,
                    "status": status,
                    "eventsLast24h": count,
                    "error": error,
                }
            )
        gaps = [row[0] for row in connection.execute("SELECT model_key FROM pricing_gaps ORDER BY model_key")]
        quota_rows = _load_quota_rows(connection, now=now)
        latest_quota: dict[str, dict] = {}
        for row in quota_rows:
            if row["provider_key"] == "cursor":
                continue
            previous = latest_quota.get(row["provider_key"])
            if previous is None or row["polled_at"] >= previous["polled_at"]:
                latest_quota[row["provider_key"]] = row
        quotas = []
        seen_providers = set(latest_quota)
        for provider_key, row in sorted(latest_quota.items()):
            unavailable = row.get("unit") == "unavailable" or (
                row["used"] is None and row["pct"] is None and not row["is_payg"]
            )
            _name, label_reason = split_quota_label(str(row["label"] or ""))
            quotas.append(
                {
                    "providerKey": provider_key,
                    "lastPoll": row["polled_at"],
                    "status": "unavailable" if unavailable else "success",
                    "reason": (label_reason or "quota fields unread") if unavailable else None,
                }
            )
        for provider_key, meta in PROVIDER_META.items():
            if provider_key in seen_providers:
                continue
            quotas.append(
                {
                    "providerKey": provider_key,
                    "lastPoll": None,
                    "status": "payg" if meta.get("isPayg") else "unavailable",
                    "reason": None if meta.get("isPayg") else "no persisted quota snapshot",
                }
            )
        variance = _provider_charge_variance(connection, pricing)
        coverage_inventory = _coverage_inventory(connection, history)
        day_coverage = _day_coverage(connection, timezone, now)
    return {
        "generatedAt": _iso(now),
        "ingest": ingest,
        "quotas": quotas,
        "pricingGaps": gaps,
        "providerVsComputedVariancePct": variance,
        "coverageInventory": coverage_inventory,
        "dayCoverage": day_coverage,
    }
