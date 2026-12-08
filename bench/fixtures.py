"""Deterministic synthetic history and new-event batch generators (seed 20261208).

All fixture generation is deterministic under ``SEED = 20261208``. History DBs
(H = 100,000 and 10H = 1,000,000 events) are built once through the app's own
ingest path and cached under ``CACHE_DIR``. Timed benchmark runs only copy those
cached databases and write the fixed 5,000-event batch as real source files.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

SEED = 20261208
HISTORY_EVENTS = 100_000
LARGE_HISTORY_EVENTS = 1_000_000
BATCH_EVENTS = 5_000
DAYS_SPAN = 400
ANCHOR_UTC = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)

# Recorded timestamp distribution for historical fixtures (400-day span):
#   83% recent 19d (2026-11-19 .. 2026-12-08) - all 56 priced models active
#   11% autumn     (2026-09-10 .. 2026-11-19) - earlier cards active where available
#    4% earlier 26 (2026-01-01 .. 2026-09-10) - early 2026 cards (e.g. Claude, Codex, ZCode)
#    2% pre-2026   (2025-11-03 .. 2026-01-01) - oldest tail; pre-card dates land unpriced
# Plus 5% explicit unpriced models across all bands -> ~10% unpriced overall.
HISTORY_TIME_BANDS = (
    ("recent_19d", 0.83),
    ("autumn_70d", 0.11),
    ("early_2026_252d", 0.04),
    ("pre_2026_59d", 0.02),
)

def default_cache_dir() -> Path:
    """Return the benchmark fixture cache directory (env BURNRATE_BENCH_CACHE or <tempdir>/burnrate-bench)."""
    env_dir = (os.environ.get("BURNRATE_BENCH_CACHE") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path(tempfile.gettempdir()) / "burnrate-bench"


CACHE_DIR = default_cache_dir()
AG_STAGE_DIR = CACHE_DIR / "ag_stage"
HISTORY_100K_PATH = CACHE_DIR / "history_100k.db"
HISTORY_1M_PATH = CACHE_DIR / "history_1m.db"
MANIFEST_PATH = CACHE_DIR / "manifest.json"

COMPUTERS = ("local", "macbook-pro", "linux-workstation")
SPOKES = (
    ("macbook-pro", "Darwin"),
    ("linux-workstation", "Linux"),
)

# 56 priced models across all 8 local providers + 1 unpriced model per provider.
PROVIDER_MODELS: dict[str, dict[str, tuple[str, ...]]] = {
    "claude_local": {
        "priced": (
            "claude-sonnet-4-6",
            "claude-opus-4-6",
            "claude-opus-4-7",
            "claude-opus-4-8",
            "claude-haiku-4-5",
            "claude-haiku-5-5",
            "claude-sonnet-5-5",
            "claude-opus-5-5",
            "claude-mythos-5",
            "claude-fable-5",
        ),
        "unpriced": ("claude-bench-unpriced",),
    },
    "codex_local": {
        "priced": (
            "gpt-5.6-sol",
            "gpt-5.6-luna",
            "gpt-5.6-terra",
            "gpt-5.4",
            "gpt-5.4-mini",
            "gpt-5.3-codex",
            "gpt-5.2-codex",
            "gpt-5.1-codex",
            "gpt-5.1-codex-mini",
            "gpt-4.1",
            "gpt-4.1-mini",
            "o3",
        ),
        "unpriced": ("gpt-5-codex",),
    },
    "opencode_local": {
        "priced": (
            "zai-coding-plan|glm-5.3-flash",
            "opencode-go|glm-5.2",
            "opencode-go|glm-5.3",
            "opencode-go|glm-5.4",
            "opencode-go|kimi-k3",
            "opencode-go|kimi-k3.1-pro",
            "opencode-go|deepseek-v4-pro",
            "opencode-go|deepseek-v4.1-flash",
            "opencode-go|beam-free",
        ),
        "unpriced": ("opencode-go|opencode-bench-unpriced",),
    },
    "grok_local": {
        "priced": (
            "grok-4.6",
            "grok-4.7",
            "grok-4.3",
            "grok-4.5",
        ),
        "unpriced": ("grok-4.20-0309-reasoning",),
    },
    "zcode_local": {
        "priced": (
            "glm-5.3",
            "glm-4.5",
            "glm-4.6",
            "glm-4.7",
            "glm-5",
            "glm-5.1",
            "glm-5.2",
            "glm-5.4",
        ),
        "unpriced": ("zcode-bench-unpriced",),
    },
    "traycer_local": {
        "priced": (
            "glm-5.3-flash",
            "deepseek/deepseek-v4.1-flash",
            "anthropic/claude-sonnet-4.6",
            "openai/gpt-5.4",
            "qwen/qwen4-max",
        ),
        "unpriced": ("openrouter/bench-unpriced",),
    },
    "antigravity_local": {
        "priced": (
            "gemini-3.8-flash",
            "gemini-4-argon",
            "gemini-3.6-flash",
            "gemini-4-carbon",
            "gemini-4-hydrogen",
            "gemini-4-neon",
        ),
        "unpriced": ("gemini-bench-unpriced",),
    },
    "muse_local": {
        "priced": (
            "muse-ember-1.0",
            "muse-spark-1.3",
            "muse-wonder-1.0",
        ),
        "unpriced": ("muse-bench-unpriced",),
    },
}

LOCAL_PROVIDER_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("claude_local", 0.20),
    ("codex_local", 0.20),
    ("opencode_local", 0.15),
    ("grok_local", 0.12),
    ("zcode_local", 0.12),
    ("traycer_local", 0.09),
    ("antigravity_local", 0.07),
    ("muse_local", 0.05),
)

BATCH_PROVIDER_COUNTS: dict[str, int] = {
    "claude_local": 1000,
    "codex_local": 1000,
    "opencode_local": 750,
    "grok_local": 600,
    "zcode_local": 550,
    "traycer_local": 450,
    "antigravity_local": 400,
    "muse_local": 250,
}

# Earliest date each model has an effective rate card in pricing/*.yaml (when earlier than 2026-11-19).
_EARLY_MODEL_DATES: dict[str, datetime] = {
    "claude-sonnet-4-6": datetime(2026, 1, 1, tzinfo=UTC),
    "claude-opus-4-6": datetime(2026, 1, 1, tzinfo=UTC),
    "claude-opus-4-7": datetime(2026, 1, 1, tzinfo=UTC),
    "claude-haiku-4-5": datetime(2026, 1, 1, tzinfo=UTC),
    "claude-opus-4-8": datetime(2026, 5, 28, tzinfo=UTC),
    "claude-fable-5": datetime(2026, 6, 9, tzinfo=UTC),
    "claude-mythos-5": datetime(2026, 6, 9, tzinfo=UTC),
    "gpt-5.6-sol": datetime(2026, 8, 30, tzinfo=UTC),
    "gpt-5.6-luna": datetime(2026, 8, 30, tzinfo=UTC),
    "gpt-5.6-terra": datetime(2026, 8, 30, tzinfo=UTC),
    "zai-coding-plan|glm-5.3-flash": datetime(2026, 8, 26, tzinfo=UTC),
    "opencode-go|glm-5.2": datetime(2026, 10, 22, tzinfo=UTC),
    "opencode-go|glm-5.3": datetime(2026, 10, 22, tzinfo=UTC),
    "opencode-go|glm-5.4": datetime(2026, 10, 22, tzinfo=UTC),
    "opencode-go|kimi-k3": datetime(2026, 10, 22, tzinfo=UTC),
    "opencode-go|kimi-k3.1-pro": datetime(2026, 10, 22, tzinfo=UTC),
    "opencode-go|deepseek-v4-pro": datetime(2026, 10, 22, tzinfo=UTC),
    "opencode-go|deepseek-v4.1-flash": datetime(2026, 10, 22, tzinfo=UTC),
    "opencode-go|beam-free": datetime(2026, 10, 22, tzinfo=UTC),
    "grok-4.6": datetime(2026, 8, 12, tzinfo=UTC),
    "grok-4.7": datetime(2026, 9, 21, tzinfo=UTC),
    "glm-5.3": datetime(2026, 9, 10, tzinfo=UTC),
    "glm-5.3-flash": datetime(2026, 11, 9, tzinfo=UTC),
    "deepseek/deepseek-v4.1-flash": datetime(2026, 11, 9, tzinfo=UTC),
    "gemini-3.8-flash": datetime(2026, 9, 2, tzinfo=UTC),
    "gemini-4-argon": datetime(2026, 10, 13, tzinfo=UTC),
    "gemini-4-carbon": datetime(2026, 11, 10, tzinfo=UTC),
    "gemini-4-hydrogen": datetime(2026, 11, 12, tzinfo=UTC),
    "gemini-4-neon": datetime(2026, 11, 18, tzinfo=UTC),
    "muse-ember-1.0": datetime(2026, 11, 9, tzinfo=UTC),
    "muse-spark-1.3": datetime(2026, 11, 9, tzinfo=UTC),
    "muse-wonder-1.0": datetime(2026, 11, 9, tzinfo=UTC),
}
_DEFAULT_CARD_START = datetime(2026, 11, 19, tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _allocate_counts(total: int, weights: tuple[tuple[str, float], ...]) -> dict[str, int]:
    counts: dict[str, int] = {}
    used = 0
    for idx, (key, weight) in enumerate(weights):
        if idx == len(weights) - 1:
            counts[key] = total - used
        else:
            n = int(round(total * weight))
            counts[key] = n
            used += n
    return counts


def _pick_model(
    provider: str,
    index: int,
    total_for_provider: int,
    when: datetime,
    rng: random.Random,
) -> tuple[str, bool]:
    spec = PROVIDER_MODELS[provider]
    unpriced_list = spec["unpriced"]
    priced_list = spec["priced"]
    # Explicit 5% unpriced across all dates; remaining ~5% arises naturally from
    # events predating a provider's earliest pricing card over the 400-day span.
    if (index % 20) == 19:
        return unpriced_list[index % len(unpriced_list)], False
    tail_idx = total_for_provider - 1 - index
    if 0 <= tail_idx < len(priced_list):
        model = priced_list[tail_idx]
    else:
        eligible = [m for m in priced_list if _EARLY_MODEL_DATES.get(m, _DEFAULT_CARD_START) <= when]
        pool = eligible if eligible else priced_list
        model = rng.choice(pool)
    return model, _EARLY_MODEL_DATES.get(model, _DEFAULT_CARD_START) <= when


def _sample_tokens(rng: random.Random) -> tuple[int, int, int, int, int, int]:
    """Return (fresh_input, cache_read, cache_write_5m, cache_write_1h, output, reasoning)."""
    fresh = rng.randint(80, 2400)
    cache_read = rng.randint(100, 12000)
    cache_write_5m = rng.randint(20, 800)
    cache_write_1h = rng.randint(10, 400)
    output = rng.randint(25, 900)
    reasoning = min(output, rng.randint(5, max(5, output // 2)))
    return fresh, cache_read, cache_write_5m, cache_write_1h, output, reasoning


def _sample_timestamp(rng: random.Random, start_utc: datetime, end_utc: datetime, *, weighted_recent: bool) -> datetime:
    total_sec = max(1, int((end_utc - start_utc).total_seconds()))
    if not weighted_recent or total_sec <= 60 * 86400:
        return start_utc + timedelta(seconds=rng.randint(0, total_sec))
    jan1_sec = max(1, int((datetime(2026, 1, 1, tzinfo=UTC) - start_utc).total_seconds()))
    sep10_sec = max(jan1_sec + 1, int((datetime(2026, 9, 10, tzinfo=UTC) - start_utc).total_seconds()))
    nov19_sec = max(sep10_sec + 1, int((datetime(2026, 11, 19, tzinfo=UTC) - start_utc).total_seconds()))
    p = rng.random()
    if p < 0.83:
        off = rng.randint(nov19_sec, total_sec)
    elif p < 0.94:
        off = rng.randint(sep10_sec, nov19_sec - 1)
    elif p < 0.98:
        off = rng.randint(jan1_sec, sep10_sec - 1)
    else:
        off = rng.randint(0, jan1_sec - 1)
    return start_utc + timedelta(seconds=off)


def _sync_model_key(provider: str, raw_model: str) -> tuple[str, str]:
    """Return (tool_key, canonical_model_key) matching the app's adapters."""
    if provider == "claude_local":
        return "claude-code", raw_model.lower()
    if provider == "codex_local":
        return "codex", raw_model.lower()
    if provider == "opencode_local":
        prov_id, model_id = raw_model.split("|", 1)
        if prov_id == "opencode-go":
            return "opencode-go", f"opencode-go:{model_id.lower()}"
        return "opencode", f"opencode:{model_id.lower()}"
    if provider == "grok_local":
        return "grok", f"supergrok:{raw_model.lower()}"
    if provider == "zcode_local":
        return "zcode", f"zcode:{raw_model.lower()}"
    if provider == "traycer_local":
        return "openrouter", f"openrouter:{raw_model.lower()}"
    if provider == "antigravity_local":
        return "antigravity", f"antigravity:{raw_model.lower()}"
    if provider == "muse_local":
        return "muse", f"muse:{raw_model.lower()}"
    raise ValueError(f"Unknown provider: {provider}")


def write_local_sources(
    home_dir: Path,
    ag_dir: Path,
    provider_counts: dict[str, int],
    *,
    seed: int,
    start_utc: datetime,
    end_utc: datetime,
    tag: str,
    weighted_recent: bool = False,
) -> dict:
    """Write real collector source files/DBs for all 8 local providers."""
    rng = random.Random(seed)

    def make_timestamps(count: int) -> list[datetime]:
        if count <= 0:
            return []
        stamps = [_sample_timestamp(rng, start_utc, end_utc, weighted_recent=weighted_recent) for _ in range(count)]
        # Guarantee endpoints cover full span when large enough.
        if weighted_recent and count >= 2:
            stamps[0] = start_utc
            stamps[-1] = end_utc
        stamps.sort()
        return stamps

    summary: dict[str, dict] = {}
    models_seen: set[str] = set()
    priced_target = 0
    unpriced_target = 0

    # 1. Claude Code (.claude/projects/...)
    n_claude = provider_counts.get("claude_local", 0)
    if n_claude:
        c_dir = home_dir / ".claude" / "projects" / f"bench-{tag}"
        c_dir.mkdir(parents=True, exist_ok=True)
        times = make_timestamps(n_claude)
        per_file = max(1, min(2000, (n_claude + 19) // 20))
        files_written = 0
        for start_i in range(0, n_claude, per_file):
            chunk_end = min(n_claude, start_i + per_file)
            fpath = c_dir / f"claude_{tag}_{files_written:04d}.jsonl"
            files_written += 1
            with fpath.open("w", encoding="utf-8") as f:
                for i in range(start_i, chunk_end):
                    model, is_priced = _pick_model("claude_local", i, n_claude, times[i], rng)
                    fresh, cr, cw5, cw1, out, _ = _sample_tokens(rng)
                    models_seen.add(model)
                    priced_target += int(is_priced)
                    unpriced_target += int(not is_priced)
                    rec = {
                        "type": "assistant",
                        "timestamp": _iso(times[i]),
                        "sessionId": f"cl-{tag}-{i // 25}",
                        "cwd": f"C:/work/proj-{i % 8}",
                        "uuid": f"cl-u-{tag}-{i}",
                        "message": {
                            "id": f"cl-m-{tag}-{i}",
                            "model": model,
                            "usage": {
                                "input_tokens": fresh,
                                "cache_read_input_tokens": cr,
                                "cache_creation_input_tokens": cw5 + cw1,
                                "cache_creation": {
                                    "ephemeral_5m_input_tokens": cw5,
                                    "ephemeral_1h_input_tokens": cw1,
                                },
                                "output_tokens": out,
                            },
                        },
                    }
                    f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        summary["claude_local"] = {"events": n_claude, "files": files_written, "sessions": (n_claude + 24) // 25}

    # 2. Codex (.codex/sessions/YYYY/MM/DD/*.jsonl)
    n_codex = provider_counts.get("codex_local", 0)
    if n_codex:
        times = make_timestamps(n_codex)
        per_file = max(1, min(1000, (n_codex + 29) // 30))
        files_written = 0
        for start_i in range(0, n_codex, per_file):
            chunk_end = min(n_codex, start_i + per_file)
            day = times[start_i]
            fpath = (
                home_dir
                / ".codex"
                / "sessions"
                / f"{day.year:04d}"
                / f"{day.month:02d}"
                / f"{day.day:02d}"
                / f"rollout_{tag}_{files_written:04d}.jsonl"
            )
            fpath.parent.mkdir(parents=True, exist_ok=True)
            sid = f"cx-{tag}-{files_written:04d}"
            files_written += 1
            cum_in = cum_cr = cum_cw = cum_out = cum_reas = cum_tot = 0
            with fpath.open("w", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "type": "session_meta",
                            "timestamp": _iso(times[start_i]),
                            "payload": {
                                "id": sid,
                                "originator": "codex_cli_rs",
                                "cwd": f"C:/work/codex-{files_written % 6}",
                            },
                        },
                        separators=(",", ":"),
                    )
                    + "\n"
                )
                prev_model = None
                for i in range(start_i, chunk_end):
                    model, is_priced = _pick_model("codex_local", i, n_codex, times[i], rng)
                    fresh, cr, cw5, _, out, reas = _sample_tokens(rng)
                    inp = fresh + cr
                    tot = inp + cw5 + out
                    models_seen.add(model)
                    priced_target += int(is_priced)
                    unpriced_target += int(not is_priced)
                    if model != prev_model:
                        f.write(
                            json.dumps(
                                {
                                    "type": "turn_context",
                                    "timestamp": _iso(times[i]),
                                    "payload": {"turn_id": f"turn-{tag}-{i}", "model": model},
                                },
                                separators=(",", ":"),
                            )
                            + "\n"
                        )
                        prev_model = model
                    cum_in += inp
                    cum_cr += cr
                    cum_cw += cw5
                    cum_out += out
                    cum_reas += reas
                    cum_tot += tot
                    f.write(
                        json.dumps(
                            {
                                "type": "event_msg",
                                "timestamp": _iso(times[i]),
                                "payload": {
                                    "type": "token_count",
                                    "info": {
                                        "last_token_usage": {
                                            "input_tokens": inp,
                                            "cached_input_tokens": cr,
                                            "cache_write_input_tokens": cw5,
                                            "output_tokens": out,
                                            "reasoning_output_tokens": reas,
                                            "total_tokens": tot,
                                        },
                                        "total_token_usage": {
                                            "input_tokens": cum_in,
                                            "cached_input_tokens": cum_cr,
                                            "cache_write_input_tokens": cum_cw,
                                            "output_tokens": cum_out,
                                            "reasoning_output_tokens": cum_reas,
                                            "total_tokens": cum_tot,
                                        },
                                    },
                                },
                            },
                            separators=(",", ":"),
                        )
                        + "\n"
                    )
        summary["codex_local"] = {"events": n_codex, "files": files_written, "sessions": files_written}

    # 3. OpenCode (.local/share/opencode/opencode.db)
    n_oc = provider_counts.get("opencode_local", 0)
    if n_oc:
        oc_db = home_dir / ".local" / "share" / "opencode" / "opencode.db"
        oc_db.parent.mkdir(parents=True, exist_ok=True)
        times = make_timestamps(n_oc)
        with closing(sqlite3.connect(oc_db)) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS session_message ("
                "id TEXT PRIMARY KEY, session_id TEXT NOT NULL, role TEXT, time_updated INTEGER, data TEXT NOT NULL)"
            )
            rows = []
            for i in range(n_oc):
                raw_model, is_priced = _pick_model("opencode_local", i, n_oc, times[i], rng)
                prov_id, model_id = raw_model.split("|", 1)
                fresh, cr, cw5, _, out, reas = _sample_tokens(rng)
                models_seen.add(raw_model)
                priced_target += int(is_priced)
                unpriced_target += int(not is_priced)
                ts_ms = int(times[i].timestamp() * 1000)
                msg_id = f"oc-m-{tag}-{i}"
                sess_id = f"oc-s-{tag}-{i // 25}"
                msg = {
                    "id": msg_id,
                    "sessionID": sess_id,
                    "role": "assistant",
                    "providerID": prov_id,
                    "modelID": model_id,
                    "time": {"created": ts_ms - 400, "completed": ts_ms},
                    "tokens": {
                        "input": fresh,
                        "output": out,
                        "reasoning": reas,
                        "cache": {"read": cr, "write": cw5},
                    },
                    "path": {"root": f"C:/work/oc-{i % 5}"},
                }
                rows.append((msg_id, sess_id, "assistant", ts_ms, json.dumps(msg, separators=(",", ":"))))
            conn.executemany("INSERT INTO session_message VALUES(?,?,?,?,?)", rows)
            conn.commit()
        summary["opencode_local"] = {"events": n_oc, "files": 1, "sessions": (n_oc + 24) // 25}

    # 4. Grok (.grok/sessions/proj/*/updates.jsonl)
    n_grok = provider_counts.get("grok_local", 0)
    if n_grok:
        times = make_timestamps(n_grok)
        per_file = max(1, min(2000, (n_grok + 9) // 10))
        files_written = 0
        for start_i in range(0, n_grok, per_file):
            chunk_end = min(n_grok, start_i + per_file)
            fpath = home_dir / ".grok" / "sessions" / f"proj-{tag}" / f"sess-{files_written:04d}" / "updates.jsonl"
            fpath.parent.mkdir(parents=True, exist_ok=True)
            files_written += 1
            with fpath.open("w", encoding="utf-8") as f:
                for i in range(start_i, chunk_end):
                    model, is_priced = _pick_model("grok_local", i, n_grok, times[i], rng)
                    fresh, cr, cw5, _, out, reas = _sample_tokens(rng)
                    models_seen.add(model)
                    priced_target += int(is_priced)
                    unpriced_target += int(not is_priced)
                    ts_ms = int(times[i].timestamp() * 1000)
                    rec = {
                        "params": {
                            "sessionId": f"gr-{tag}-{i // 25}",
                            "_meta": {"agentTimestampMs": ts_ms, "eventId": f"gr-e-{tag}-{i}"},
                            "update": {
                                "_meta": {"modelId": model},
                                "usage": {
                                    "inputTokens": fresh + cr,
                                    "outputTokens": out,
                                    "cachedReadTokens": cr,
                                    "cachedWriteTokens": cw5,
                                    "reasoningTokens": reas,
                                    "modelUsage": {model: {}},
                                },
                            },
                        }
                    }
                    f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        summary["grok_local"] = {"events": n_grok, "files": files_written, "sessions": (n_grok + 24) // 25}

    # 5. ZCode (.zcode/cli/db/db.sqlite)
    # In ZCode modern schema (total == inp + out), inp includes cached + writes so (inp - writes) == fresh + cr.
    n_zcode = provider_counts.get("zcode_local", 0)
    if n_zcode:
        zc_db = home_dir / ".zcode" / "cli" / "db" / "db.sqlite"
        zc_db.parent.mkdir(parents=True, exist_ok=True)
        times = make_timestamps(n_zcode)
        with closing(sqlite3.connect(zc_db)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS session (id TEXT PRIMARY KEY, directory TEXT)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS model_usage ("
                "id TEXT PRIMARY KEY, session_id TEXT, provider_id TEXT, model_id TEXT, completed_at INTEGER, "
                "input_tokens INTEGER, output_tokens INTEGER, reasoning_tokens INTEGER, "
                "cache_creation_input_tokens INTEGER, cache_read_input_tokens INTEGER, "
                "computed_total_tokens INTEGER, raw_usage_json TEXT, status TEXT)"
            )
            sessions = [(f"zc-s-{tag}-{s}", f"C:/work/zc-{s % 5}") for s in range((n_zcode + 24) // 25)]
            conn.executemany("INSERT OR IGNORE INTO session VALUES(?,?)", sessions)
            rows = []
            for i in range(n_zcode):
                model, is_priced = _pick_model("zcode_local", i, n_zcode, times[i], rng)
                fresh, cr, cw5, _, out, reas = _sample_tokens(rng)
                models_seen.add(model)
                priced_target += int(is_priced)
                unpriced_target += int(not is_priced)
                ts_ms = int(times[i].timestamp() * 1000)
                zc_inp = fresh + cr + cw5
                rows.append(
                    (
                        f"zc-u-{tag}-{i}",
                        f"zc-s-{tag}-{i // 25}",
                        "builtin:zai-coding-plan",
                        model,
                        ts_ms,
                        zc_inp,
                        out,
                        reas,
                        cw5,
                        cr,
                        zc_inp + out,
                        "{}",
                        "completed",
                    )
                )
            conn.executemany("INSERT INTO model_usage VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            conn.commit()
        summary["zcode_local"] = {"events": n_zcode, "files": 1, "sessions": (n_zcode + 24) // 25}

    # 6. Traycer (.traycer/app-assets/app-assets.db)
    n_traycer = provider_counts.get("traycer_local", 0)
    if n_traycer:
        tr_db = home_dir / ".traycer" / "app-assets" / "app-assets.db"
        tr_db.parent.mkdir(parents=True, exist_ok=True)
        times = make_timestamps(n_traycer)
        with closing(sqlite3.connect(tr_db)) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS usage_analytics_facts ("
                "fact_id TEXT PRIMARY KEY, occurred_at INTEGER, chat_id TEXT, harness_id TEXT, model TEXT, "
                "usage_completeness TEXT, uncached_input_tokens INTEGER, cache_read_input_tokens INTEGER, "
                "cache_creation_tokens INTEGER, output_tokens INTEGER, reasoning_tokens INTEGER, "
                "cost_usd REAL, cost_provenance TEXT, tui_session_id TEXT)"
            )
            rows = []
            for i in range(n_traycer):
                model, is_priced = _pick_model("traycer_local", i, n_traycer, times[i], rng)
                fresh, cr, cw5, _, out, reas = _sample_tokens(rng)
                models_seen.add(model)
                priced_target += int(is_priced)
                unpriced_target += int(not is_priced)
                ts_ms = int(times[i].timestamp() * 1000)
                rows.append(
                    (
                        f"tr-f-{tag}-{i}",
                        ts_ms,
                        f"chat-{tag}-{i // 25}",
                        "openrouter",
                        model,
                        "measured",
                        fresh,
                        cr,
                        cw5,
                        out,
                        reas,
                        None,
                        None,
                        None,
                    )
                )
            conn.executemany("INSERT INTO usage_analytics_facts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            conn.commit()
        summary["traycer_local"] = {"events": n_traycer, "files": 1, "sessions": (n_traycer + 24) // 25}

    # 7. Antigravity cache (ag_dir/sessions/*.jsonl)
    n_ag = provider_counts.get("antigravity_local", 0)
    if n_ag:
        ag_sessions = ag_dir / "sessions"
        ag_sessions.mkdir(parents=True, exist_ok=True)
        times = make_timestamps(n_ag)
        per_file = max(1, min(2000, (n_ag + 9) // 10))
        files_written = 0
        for start_i in range(0, n_ag, per_file):
            chunk_end = min(n_ag, start_i + per_file)
            fpath = ag_sessions / f"ag_{tag}_{files_written:04d}.jsonl"
            sid = f"ag-s-{tag}-{files_written:04d}"
            files_written += 1
            with fpath.open("w", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {"type": "session_meta", "sessionId": sid, "modelId": "gemini-4-argon"},
                        separators=(",", ":"),
                    )
                    + "\n"
                )
                for i in range(start_i, chunk_end):
                    model, is_priced = _pick_model("antigravity_local", i, n_ag, times[i], rng)
                    fresh, cr, cw5, _, out, reas = _sample_tokens(rng)
                    models_seen.add(model)
                    priced_target += int(is_priced)
                    unpriced_target += int(not is_priced)
                    ts_ms = int(times[i].timestamp() * 1000)
                    f.write(
                        json.dumps(
                            {
                                "type": "usage",
                                "sessionId": sid,
                                "responseId": f"ag-r-{tag}-{i}",
                                "timestamp": ts_ms,
                                "modelId": model,
                                "input": fresh,
                                "output": out,
                                "cacheRead": cr,
                                "cacheWrite": cw5,
                                "reasoning": reas,
                            },
                            separators=(",", ":"),
                        )
                        + "\n"
                    )
        summary["antigravity_local"] = {"events": n_ag, "files": files_written, "sessions": files_written}

    # 8. Muse (.local/share/muse/YYYY/MM/DD/*.jsonl)
    n_muse = provider_counts.get("muse_local", 0)
    if n_muse:
        times = make_timestamps(n_muse)
        per_file = max(1, min(2000, (n_muse + 9) // 10))
        files_written = 0
        for start_i in range(0, n_muse, per_file):
            chunk_end = min(n_muse, start_i + per_file)
            day = times[start_i]
            fpath = (
                home_dir
                / ".local"
                / "share"
                / "muse"
                / f"{day.year:04d}"
                / f"{day.month:02d}"
                / f"{day.day:02d}"
                / f"muse_{tag}_{files_written:04d}.jsonl"
            )
            fpath.parent.mkdir(parents=True, exist_ok=True)
            files_written += 1
            with fpath.open("w", encoding="utf-8") as f:
                for i in range(start_i, chunk_end):
                    model, is_priced = _pick_model("muse_local", i, n_muse, times[i], rng)
                    fresh, cr, _, _, out, _ = _sample_tokens(rng)
                    models_seen.add(model)
                    priced_target += int(is_priced)
                    unpriced_target += int(not is_priced)
                    rec = {
                        "recorded_at": _iso(times[i]),
                        "session_id": f"mu-{tag}-{i // 25}",
                        "event_id": f"mu-e-{tag}-{i}",
                        "model": model,
                        "cwd": f"C:/work/muse-{i % 4}",
                        "usage": {
                            "input_tokens": fresh,
                            "cached_tokens": cr,
                            "output_tokens": out,
                        },
                    }
                    f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        summary["muse_local"] = {"events": n_muse, "files": files_written, "sessions": (n_muse + 24) // 25}

    return {
        "totalEvents": sum(provider_counts.values()),
        "pricedExpected": priced_target,
        "unpricedExpected": unpriced_target,
        "distinctModels": len(models_seen),
        "providers": summary,
    }


def write_new_batch(home_dir: Path, ag_dir: Path) -> dict:
    """Write the fixed 5,000-event batch cleanly into ``home_dir`` and ``ag_dir``."""
    return write_local_sources(
        home_dir,
        ag_dir,
        BATCH_PROVIDER_COUNTS,
        seed=SEED + 1,
        start_utc=ANCHOR_UTC + timedelta(seconds=1),
        end_utc=ANCHOR_UTC + timedelta(minutes=83, seconds=20),
        tag="batch",
        weighted_recent=False,
    )


def write_empty_sources(home_dir: Path, ag_dir: Path) -> None:
    """Create empty isolated local source stubs so 15s ingest ticks succeed cleanly."""
    (home_dir / ".claude" / "projects").mkdir(parents=True, exist_ok=True)
    (home_dir / ".codex" / "sessions").mkdir(parents=True, exist_ok=True)
    oc_db = home_dir / ".local" / "share" / "opencode" / "opencode.db"
    oc_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(oc_db)) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS session_message ("
            "id TEXT PRIMARY KEY, session_id TEXT NOT NULL, role TEXT, time_updated INTEGER, data TEXT NOT NULL)"
        )
        conn.commit()
    write_ag_keepalive(ag_dir)


def write_ag_keepalive(ag_dir: Path) -> None:
    """Keep antigravity_local connected cleanly during dashboard benchmarks."""
    clear_dir(ag_dir)
    sessions = ag_dir / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / "keepalive.jsonl").write_text(
        json.dumps({"type": "session_meta", "sessionId": "ag-keep", "modelId": "gemini-4-argon"}) + "\n",
        encoding="utf-8",
    )


def clear_dir(path: Path) -> None:
    if path.exists():
        for child in list(path.iterdir()):
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
    path.mkdir(parents=True, exist_ok=True)


def build_isolated_env(home_dir: Path, data_dir: Path) -> dict[str, str]:
    """Environment dict keeping all paths isolated from live BURNRATE."""
    env = os.environ.copy()
    for drop in (
        "GROK_HOME",
        "OPENCODE_DB",
        "XDG_CONFIG_HOME",
        "BURNRATE_DEMO",
        "SPEND_PRICING_PATH",
        "BURNRATE_HUB_URL",
        "BURNRATE_CENTRAL_SERVER",
        "BURNRATE_CLOUD_SERVER",
        "BURNRATE_DEV",
    ):
        env.pop(drop, None)
    env.update(
        {
            "USERPROFILE": str(home_dir),
            "HOME": str(home_dir),
            "APPDATA": str(home_dir / "AppData" / "Roaming"),
            "LOCALAPPDATA": str(home_dir / "AppData" / "Local"),
            "XDG_DATA_HOME": str(home_dir / ".local" / "share"),
            "CODEX_HOME": str(home_dir / ".codex"),
            "CLAUDE_CONFIG_DIR": str(home_dir / ".claude"),
            "BURNRATE_DATA_ROOT": str(data_dir),
            "SPEND_DATABASE_PATH": str(data_dir / "spend.db"),
            "BURNRATE_ENABLE_ZAI_QUOTA": "0",
            "BURNRATE_ENABLE_OPENCODE_GO_QUOTA": "0",
            "BURNRATE_ENABLE_MUSE_QUOTA": "0",
            "SPEND_TIMEZONE": "UTC",
        }
    )
    return env


def prepare_data_dir_markers(data_dir: Path) -> None:
    """Create .env and fresh backup marker so serve does not copy 10H on startup."""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / ".env").write_text(
        "BURNRATE_ENABLE_ZAI_QUOTA=0\n"
        "BURNRATE_ENABLE_OPENCODE_GO_QUOTA=0\n"
        "BURNRATE_ENABLE_MUSE_QUOTA=0\n",
        encoding="utf-8",
    )
    backups = data_dir / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    marker = backups / "auto-verified-20261208T120000Z-bench000.db"
    marker.write_bytes(b"")
    now_ts = time.time()
    os.utime(marker, (now_ts, now_ts))


@contextmanager
def _temp_env(env: dict[str, str]):
    prev = os.environ.copy()
    os.environ.clear()
    os.environ.update(env)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(prev)


def _push_spoke_history(
    *,
    database_path: Path,
    pricing,
    machine_id: str,
    count: int,
    seed: int,
    start_utc: datetime,
    end_utc: datetime,
) -> dict:
    from spend_app.sync import apply_sync_push

    rng = random.Random(seed)
    providers = [p for p, _ in LOCAL_PROVIDER_WEIGHTS]
    batch_size = 2000
    priced_total = 0
    unpriced_total = 0

    for offset in range(0, count, batch_size):
        limit = min(count, offset + batch_size)
        usage_items: list[dict] = []
        unpriced_items: list[dict] = []
        for i in range(offset, limit):
            provider = providers[i % len(providers)]
            occurred = _sample_timestamp(rng, start_utc, end_utc, weighted_recent=True)
            raw_model, is_priced = _pick_model(provider, i, count, occurred, rng)
            tool_key, model_key = _sync_model_key(provider, raw_model)
            fresh, cr, cw5, cw1, out, reas = _sample_tokens(rng)
            cw1_used = cw1 if provider == "claude_local" else 0
            ev = {
                "raw_id": f"{machine_id}-ev-{i}",
                "source": provider,
                "tool_key": tool_key,
                "model_key": model_key,
                "occurred_at": _iso(occurred),
                "session_id": f"{machine_id}-s-{i // 25}",
                "project": f"proj-{i % 10}",
                "input_tokens": fresh + cr,
                "cached_input_tokens": cr,
                "cache_write_tokens": cw5 + cw1_used,
                "cache_write_1h_tokens": cw1_used,
                "output_tokens": out,
                "reasoning_tokens": reas if provider != "claude_local" else None,
                "telemetry_complete": True,
            }
            if is_priced:
                usage_items.append(ev)
                priced_total += 1
            else:
                unpriced_items.append(ev)
                unpriced_total += 1
        apply_sync_push(
            database_path,
            pricing,
            machine_id=machine_id,
            body={"usageEvents": usage_items, "unpricedEvents": unpriced_items},
            now=ANCHOR_UTC,
        )
    return {"events": count, "pricedExpected": priced_total, "unpricedExpected": unpriced_total}


def _collect_db_distribution(database_path: Path) -> dict:
    uri = f"file:{database_path.resolve().as_posix()}?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=30.0)) as conn:
        priced_cnt = conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0]
        unpriced_cnt = conn.execute("SELECT COUNT(*) FROM unpriced_usage_events").fetchone()[0]
        models_cnt = conn.execute(
            "SELECT COUNT(DISTINCT model_key) FROM ("
            "SELECT model_key FROM usage_events UNION ALL SELECT model_key FROM unpriced_usage_events)"
        ).fetchone()[0]
        priced_models_cnt = conn.execute("SELECT COUNT(DISTINCT model_key) FROM usage_events").fetchone()[0]
        computers_cnt = conn.execute(
            "SELECT COUNT(DISTINCT CASE WHEN raw_id LIKE 'm:%' "
            "THEN substr(raw_id, 3, instr(substr(raw_id, 3), ':') - 1) ELSE 'local' END) "
            "FROM usage_events"
        ).fetchone()[0]
        band_row = conn.execute(
            """
            SELECT
                SUM(CASE WHEN occurred_at >= '2026-11-19T00:00:00Z' THEN 1 ELSE 0 END),
                SUM(CASE WHEN occurred_at >= '2026-09-10T00:00:00Z' AND occurred_at < '2026-11-19T00:00:00Z' THEN 1 ELSE 0 END),
                SUM(CASE WHEN occurred_at >= '2026-01-01T00:00:00Z' AND occurred_at < '2026-09-10T00:00:00Z' THEN 1 ELSE 0 END),
                SUM(CASE WHEN occurred_at < '2026-01-01T00:00:00Z' THEN 1 ELSE 0 END),
                MIN(occurred_at),
                MAX(occurred_at)
            FROM (
                SELECT occurred_at FROM usage_events
                UNION ALL
                SELECT occurred_at FROM unpriced_usage_events
            )
            """
        ).fetchone()
    total = int(priced_cnt + unpriced_cnt)
    return {
        "storedPriced": int(priced_cnt),
        "storedUnpriced": int(unpriced_cnt),
        "storedTotal": total,
        "unpricedPct": round(100.0 * unpriced_cnt / total, 2) if total else 0.0,
        "distinctModels": int(models_cnt),
        "distinctPricedModels": int(priced_models_cnt),
        "computers": int(computers_cnt),
        "spanMinUtc": band_row[4],
        "spanMaxUtc": band_row[5],
        "timeBands": {
            "recent_19d_ge_2026_11_19": int(band_row[0] or 0),
            "autumn_2026_09_10_to_11_19": int(band_row[1] or 0),
            "early_2026_01_01_to_09_10": int(band_row[2] or 0),
            "pre_2026_lt_2026_01_01": int(band_row[3] or 0),
        },
    }


def build_history_db(target_db: Path, total_events: int, *, ag_stage_dir: Path | None = None) -> dict:
    """Build a synthetic history DB using the app's own ingest & sync paths."""
    local_total = total_events // 2
    spoke1_total = total_events // 4
    spoke2_total = total_events - local_total - spoke1_total
    local_counts = _allocate_counts(local_total, LOCAL_PROVIDER_WEIGHTS)
    start_utc = ANCHOR_UTC - timedelta(days=DAYS_SPAN)

    # Resolve all working directories so 8.3 short paths (Windows CI) and symlinked
    # temp roots (/var -> /private/var on macOS) match Path.resolve() inside confined().
    tmp = Path(tempfile.mkdtemp(prefix=f"mbr_hist_{total_events}_")).resolve()
    home_dir = (tmp / "home")
    home_dir.mkdir(parents=True, exist_ok=True)
    home_dir = home_dir.resolve()
    data_dir = (tmp / "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    data_dir = data_dir.resolve()
    ag_dir = Path(ag_stage_dir).expanduser() if ag_stage_dir is not None else (default_cache_dir() / "ag_stage")
    ag_dir.mkdir(parents=True, exist_ok=True)
    ag_dir = ag_dir.resolve()
    prepare_data_dir_markers(data_dir)
    clear_dir(ag_dir)

    began = time.perf_counter()
    env = build_isolated_env(home_dir, data_dir)
    with _temp_env(env):
        from spend_app.collector import run_local_pass
        from spend_app.config import load_settings
        from spend_app.connections import Service
        from spend_app.db import connect, initialize
        from spend_app.pricing import PricingEngine
        from spend_app.sync import register_machine

        settings = load_settings()
        initialize(settings.database_path)
        pricing = PricingEngine.load(settings.pricing_path)

        local_meta = write_local_sources(
            home_dir,
            ag_dir,
            local_counts,
            seed=SEED + total_events,
            start_utc=start_utc,
            end_utc=ANCHOR_UTC,
            tag=f"h{total_events}",
            weighted_recent=True,
        )
        Service(settings).mutate(
            {
                "source": "antigravity_local",
                "operation": "connect",
                "location": str(ag_dir),
                "revision": 0,
                "requestId": str(uuid.uuid4()),
            }
        )
        local_res = run_local_pass(settings, pricing)
        if local_res["errors"]:
            with connect(settings.database_path) as conn:
                failed_rows = conn.execute(
                    "SELECT source, status, error FROM ingest_runs WHERE status = 'failed' ORDER BY id"
                ).fetchall()
            failed_details = [
                f"{source}: {error or status}" for source, status, error in failed_rows
            ]
            for source, row in (local_res.get("results") or {}).items():
                if isinstance(row, dict) and row.get("status") == "failed":
                    msg = f"{source}: {row.get('error') or 'failed'}"
                    if not any(d.startswith(f"{source}:") for d in failed_details):
                        failed_details.append(msg)
            raise RuntimeError(
                f"Local ingest errors while building {total_events}: {local_res['errors']}; "
                f"failed sources={failed_details}"
            )

        spoke_meta = {}
        for idx, ((spoke_name, os_name), count) in enumerate(zip(SPOKES, (spoke1_total, spoke2_total)), start=1):
            mid = register_machine(
                settings.database_path, name=spoke_name, os_name=os_name, now=ANCHOR_UTC
            )["machine"]["id"]
            spoke_meta[spoke_name] = _push_spoke_history(
                database_path=settings.database_path,
                pricing=pricing,
                machine_id=mid,
                count=count,
                seed=SEED + total_events + idx * 100,
                start_utc=start_utc,
                end_utc=ANCHOR_UTC,
            )

        with connect(settings.database_path) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        dist = _collect_db_distribution(settings.database_path)

    target_db.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(data_dir / "spend.db", target_db)
    clear_dir(ag_dir)
    shutil.rmtree(tmp, ignore_errors=True)

    return {
        "totalRequested": total_events,
        **dist,
        "buildSeconds": round(time.perf_counter() - began, 3),
        "local": local_meta,
        "spokes": spoke_meta,
    }


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_cached_histories(*, rebuild: bool = False, cache_dir: Path | None = None) -> dict:
    """Build (if missing) and return metadata for cached H and 10H databases."""
    resolved_cache = (Path(cache_dir).expanduser() if cache_dir is not None else default_cache_dir())
    resolved_cache.mkdir(parents=True, exist_ok=True)
    resolved_cache = resolved_cache.resolve()
    ag_stage_dir = resolved_cache / "ag_stage"
    h100_path = resolved_cache / "history_100k.db"
    h1m_path = resolved_cache / "history_1m.db"
    manifest_path = resolved_cache / "manifest.json"

    if not rebuild and h100_path.is_file() and h1m_path.is_file() and manifest_path.is_file():
        return json.loads(manifest_path.read_text(encoding="utf-8"))

    if not rebuild and h100_path.is_file():
        existing = json.loads(manifest_path.read_text(encoding="utf-8")).get("history_100k") if manifest_path.is_file() else None
        meta_100k = existing or {"totalRequested": HISTORY_EVENTS, **_collect_db_distribution(h100_path)}
    else:
        meta_100k = build_history_db(h100_path, HISTORY_EVENTS, ag_stage_dir=ag_stage_dir)

    if not rebuild and h1m_path.is_file():
        existing = json.loads(manifest_path.read_text(encoding="utf-8")).get("history_1m") if manifest_path.is_file() else None
        meta_1m = existing or {"totalRequested": LARGE_HISTORY_EVENTS, **_collect_db_distribution(h1m_path)}
    else:
        meta_1m = build_history_db(h1m_path, LARGE_HISTORY_EVENTS, ag_stage_dir=ag_stage_dir)

    with tempfile.TemporaryDirectory(prefix="mbr_batch_meta_") as tmp_s:
        tmp_p = Path(tmp_s)
        batch_meta = write_new_batch(tmp_p / "home", tmp_p / "ag")

    manifest = {
        "seed": SEED,
        "anchorUtc": _iso(ANCHOR_UTC),
        "daysSpan": DAYS_SPAN,
        "timeBands": [{"name": name, "weight": weight} for name, weight in HISTORY_TIME_BANDS],
        "agStageDir": str(ag_stage_dir),
        "history_100k": {**meta_100k, "path": str(h100_path), "sha256": file_sha256(h100_path)},
        "history_1m": {**meta_1m, "path": str(h1m_path), "sha256": file_sha256(h1m_path)},
        "batch": batch_meta,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    info = ensure_cached_histories()
    print(json.dumps(info, indent=2))
