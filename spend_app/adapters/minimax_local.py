"""MiniMax Agent local runtime-state SQLite ingest.

Files read (read-only):
  - ``~/.minimax/v2/sqlite/runtime-state.sqlite`` — table
    ``local_runtime_token_usage`` joined to ``local_runtime_sessions`` for
    workspace project attribution, opened with SQLite ``mode=ro`` +
    ``PRAGMA query_only=ON``.

Not stored:
  Prompts, responses, message text, credentials, or full filesystem paths.
  Project is the directory name of ``project_workspace_dir`` /
  ``workspace_dir`` only.

Official vs observed:
  Observed local MiniMax Agent runtime telemetry. ``cost_usd`` in
  ``local_runtime_token_usage`` is recorded as 0.0 locally, so positive
  provider charges are kept only when > 0 and normal calls price via
  ``PricingEngine`` from published MiniMax API list rates.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from spend_app.adapters.common import (
    UsageRow,
    failed_result,
    persist_rows,
    public_error,
    skipped_result,
    stable_id,
)
from spend_app.adapters.local_common import (
    number,
    optional_number,
    parse_millis,
    positive_cost,
    project_name,
    sqlite_read_only,
)
from spend_app.pricing import PricingEngine

SOURCE = "minimax_local"
TOOL_KEY = "minimax"
MODEL_PREFIX = "minimax:"
PARSER_VERSION = "minimax-local-v1"


def canonical_model(value: object) -> str:
    text = str(value or "unknown").strip().lower()
    if not text:
        return MODEL_PREFIX + "unknown"
    if text.startswith("minimax/"):
        text = text.split("/", 1)[1].strip()
    if text.startswith(MODEL_PREFIX):
        return text
    return MODEL_PREFIX + (text or "unknown")


def _reasoning_tokens(value: object, raw_payload: object) -> int | None:
    count = optional_number(value)
    if count is None:
        return None
    if count > 0:
        return count
    if isinstance(raw_payload, str) and raw_payload.strip():
        try:
            decoded = json.loads(raw_payload)
        except ValueError:
            decoded = None
        if isinstance(decoded, dict) and any(
            k in decoded for k in ("reasoningTokens", "reasoning_tokens", "thinkingTokens")
        ):
            return 0
    return None


def parse_database(path: Path, issues: list[str] | None = None) -> list[UsageRow]:
    """Read per-call token usage rows from MiniMax Agent's runtime-state.sqlite."""
    issues = issues if issues is not None else []
    connection = sqlite_read_only(path)
    try:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "local_runtime_token_usage" not in tables:
            raise ValueError("Unsupported MiniMax Agent database schema: missing local_runtime_token_usage.")

        usage_cols = {
            row[1]
            for row in connection.execute('PRAGMA table_info("local_runtime_token_usage")')
        }
        required = {"id", "session_id", "model", "ts", "input_tokens", "output_tokens"}
        if not required <= usage_cols:
            raise ValueError("Unsupported MiniMax Agent database schema: missing required token columns.")

        session_projects: dict[str, str] = {}
        if "local_runtime_sessions" in tables:
            sess_cols = {
                row[1]
                for row in connection.execute('PRAGMA table_info("local_runtime_sessions")')
            }
            if "session_id" in sess_cols:
                proj_expr = "project_workspace_dir" if "project_workspace_dir" in sess_cols else "NULL"
                work_expr = "workspace_dir" if "workspace_dir" in sess_cols else "NULL"
                for sid, proj_dir, work_dir in connection.execute(
                    f"SELECT session_id, {proj_expr}, {work_expr} FROM local_runtime_sessions"
                ):
                    if not isinstance(sid, str) or not sid:
                        continue
                    candidate = proj_dir or work_dir
                    if isinstance(candidate, str) and candidate.strip():
                        name = project_name(candidate)
                        if name:
                            session_projects[sid] = name

        select_reasoning = "reasoning_tokens" if "reasoning_tokens" in usage_cols else "NULL"
        select_cache_read = "cache_read_tokens" if "cache_read_tokens" in usage_cols else "0"
        select_cache_write = "cache_write_tokens" if "cache_write_tokens" in usage_cols else "0"
        select_cost = "cost_usd" if "cost_usd" in usage_cols else "NULL"
        select_raw = "raw" if "raw" in usage_cols else "NULL"

        rows: list[UsageRow] = []
        seen_ids: set[str] = set()
        query = (
            f"SELECT id, session_id, model, ts, input_tokens, output_tokens, "
            f"{select_reasoning}, {select_cache_read}, {select_cache_write}, {select_cost}, {select_raw} "
            f"FROM local_runtime_token_usage ORDER BY ts, id"
        )
        for rec in connection.execute(query):
            (
                row_id,
                session_id,
                model,
                ts_val,
                in_val,
                out_val,
                reas_val,
                cache_read_val,
                cache_write_val,
                cost_val,
                raw_val,
            ) = rec
            if not row_id:
                issues.append("minimax_missing_identity")
                continue
            occurred_at = parse_millis(ts_val)
            if occurred_at is None:
                issues.append("minimax_missing_timestamp")
                continue

            fresh_input = number(in_val)
            cache_read = number(cache_read_val)
            cache_write = number(cache_write_val)
            output = number(out_val)
            if fresh_input + cache_read + cache_write + output <= 0:
                continue

            raw_id = stable_id("minimax-local", str(row_id))
            if raw_id in seen_ids:
                continue
            seen_ids.add(raw_id)

            sid = str(session_id) if session_id else None
            rows.append(
                UsageRow(
                    source=SOURCE,
                    tool_key=TOOL_KEY,
                    model_key=canonical_model(model),
                    occurred_at=occurred_at,
                    session_id=sid,
                    project=session_projects.get(sid) if sid else None,
                    # Normalized storage: input includes fresh + cached reads
                    # (verified raw.totalTokens == input + output + cacheRead + cacheWrite).
                    input_tokens=fresh_input + cache_read,
                    cached_input_tokens=cache_read,
                    cache_write_tokens=cache_write,
                    cache_write_1h_tokens=0,
                    output_tokens=output,
                    reasoning_tokens=_reasoning_tokens(reas_val, raw_val),
                    cost_usd=positive_cost(cost_val),
                    raw_id=raw_id,
                )
            )
        return rows
    finally:
        connection.close()


def ingest(*, database_path: Path, pricing: PricingEngine, source_database: Path) -> dict:
    from spend_app.adapters import unchanged

    path = Path(source_database)
    if path.is_dir():
        for candidate in (
            path / "v2" / "sqlite" / "runtime-state.sqlite",
            path / "sqlite" / "runtime-state.sqlite",
            path / "runtime-state.sqlite",
        ):
            if candidate.is_file():
                path = candidate
                break
    if not path.is_file():
        return skipped_result(
            database_path=database_path,
            source=SOURCE,
            reason="MiniMax Agent local runtime database was not found.",
        )

    try:
        cache_key, current, replayed = unchanged.check(
            database_path, SOURCE, path, lambda: [path], pricing
        )
        if replayed is not None:
            return replayed
        issues: list[str] = []
        rows = parse_database(path, issues)
        result = persist_rows(
            database_path=database_path,
            pricing=pricing,
            source=SOURCE,
            usage_rows=rows,
            issues=issues,
        )
        result = {**result, "files": 1}
        unchanged.remember(database_path, SOURCE, cache_key, current, result)
        return result
    except (OSError, ValueError, sqlite3.Error) as exc:
        return failed_result(
            database_path=database_path, source=SOURCE, reason=public_error(exc)
        )
