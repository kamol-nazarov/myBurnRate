"""Shared OpenCode schema selection and metadata reduction.

Format evidence: junhoyeo/tokscale a3209ff, sessions/opencode_schema.rs
and opencode.rs (MIT, Junho Yeo). See NOTICE. No fingerprint-based dedup:
distinct message identities must survive equal timestamps/token counts.
"""
import json
import math
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace

from spend_app.adapters.common import UsageRow, stable_id
from spend_app.adapters.local_common import count, parse_millis, positive_cost, project_name
from spend_app.opencode_providers import GO_PROVIDER, tool_key_for_provider

PARSER_VERSION = "opencode-message-providers-v3"
# OpenCode Go is its own subscription (not the Z.AI plan the "opencode" tool
# stands for). It bills reasoning on top of the reported output tokens: the
# recorded cost reproduces exactly from published rates only that way.
# Providers whose reasoning tokens OpenCode stores apart from output and bills
# on top of it:
# - opencode-go & deepseek: verified against recorded per-step costs.
# - openrouter: verified against recorded session_message costs for
#   qwen/qwen4-35b-a3b, xiaomi/mimo-v2.6-flash, deepseek/deepseek-v4.1-flash-1017,
#   and z-ai/glm-5.3-flash where OpenRouter bills output + reasoning together.
SEPARATE_REASONING_PROVIDERS = frozenset({GO_PROVIDER, "deepseek", "openrouter"})
LEGACY_COLUMNS = frozenset(("id", "project_id", "directory", "path", "model", "cost", "tokens_input", "tokens_output", "tokens_reasoning", "tokens_cache_read", "tokens_cache_write", "time_updated"))


class UnsupportedSchema(ValueError):
    pass


def recognize(columns):
    formats = []
    v2 = set(columns.get("session_message", ()))
    if {"id", "session_id", "data"} <= v2 and {"type", "role"} & v2:
        formats.append("v2")
    if {"id", "session_id", "data"} <= set(columns.get("message", ())):
        formats.append("v1")
    if formats:
        if LEGACY_COLUMNS <= set(columns.get("session", ())):
            formats.append("cumulative")
        return tuple(formats)
    if LEGACY_COLUMNS <= set(columns.get("session", ())):
        return ("cumulative",)
    raise UnsupportedSchema("Unsupported OpenCode database schema: incompatible message/session columns; usage was not read.")


def schema_columns(connection):
    return {name: {row[1] for row in connection.execute(f'PRAGMA table_info("{name}")')}
            for name in ("session_message", "message", "session", "session_v2")}


@dataclass(frozen=True)
class Message:
    row: UsageRow
    provider: str
    message_id: str
    revision: float
    format: str
    started_at: object = None


def parse_message(data, *, row_id=None, session_id=None, role=None, format="json", updated_at=None, fallback_project=None):
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, TypeError):
            return None
    if not isinstance(data, dict):
        return None
    selected_role = role if format == "v2" else data.get("role")
    if selected_role != "assistant":
        return None
    tokens = data.get("tokens")
    time = data.get("time")
    if not isinstance(tokens, dict) or not isinstance(time, dict):
        return None
    message_id = data.get("id") or row_id
    session = data.get("sessionID") or session_id
    if not isinstance(message_id, str) or not message_id or not isinstance(session, str) or not session:
        return None
    model = data.get("model") if isinstance(data.get("model"), dict) else {}
    model_id = data.get("modelID") or model.get("id") or "unknown"
    provider = data.get("providerID") or model.get("providerID") or "unknown"
    if not isinstance(model_id, str) or not isinstance(provider, str):
        return None
    if provider == "traycer-openrouter":
        return None
    when = parse_millis(time.get("completed") or time.get("created"))
    if when is None:
        return None
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    values = [count(tokens.get("input")), count(cache.get("read")), count(cache.get("write")), count(tokens.get("output"))]
    total = count(tokens.get("total"))
    if not any(value is not None for value in values) and total is None:
        return None
    fresh, read, write, output = (value or 0 for value in values)
    complete = all(value is not None for value in values)
    # Other providers' output already includes reasoning; retain it as detail.
    reasoning = count(tokens.get("reasoning"))
    go = provider == GO_PROVIDER
    if provider in SEPARATE_REASONING_PROVIDERS and reasoning:
        output += reasoning
    unknown = max(0, (total or 0) - fresh - read - write - output) if not complete else 0
    path = data.get("path")
    project = project_name(path["root"]) if isinstance(path, dict) and isinstance(path.get("root"), str) else fallback_project
    tool = tool_key_for_provider(provider)
    model_namespace = GO_PROVIDER if go else "opencode"
    row = UsageRow(source="opencode_local", tool_key=tool, model_key=model_namespace + ":" + model_id.strip().lower(), occurred_at=when,
                   session_id=session, project=project, input_tokens=fresh + read, cached_input_tokens=read,
                   cache_write_tokens=write, cache_write_1h_tokens=0, output_tokens=output, reasoning_tokens=reasoning,
                   cost_usd=positive_cost(data.get("cost")), raw_id=stable_id("opencode-message", provider, message_id),
                   unclassified_tokens=unknown, telemetry_complete=complete)
    updated = updated_at or time.get("updated") or time.get("completed") or time.get("created")
    revision = float(updated) if isinstance(updated, (int, float)) and math.isfinite(updated) else when.timestamp() * 1000
    return Message(row, provider, message_id, revision, format, parse_millis(time.get("created")))


def merge_messages(messages):
    chosen = {}
    ambiguous = 0
    for message in messages:
        key = message.row.raw_id
        previous = chosen.get(key)
        rank = (message.revision, message.row.telemetry_complete, message.format == "v2")
        old_rank = (previous.revision, previous.row.telemetry_complete, previous.format == "v2") if previous else None
        if not previous or rank > old_rank:
            chosen[key] = message
        elif rank == old_rank and replace(message.row, project=None, session_id=None) != replace(previous.row, project=None, session_id=None):
            # Equal-authority conflicting copies cannot be resolved by max(tokens).
            ambiguous += 1
    return sorted(chosen.values(), key=lambda m: (m.row.occurred_at, m.row.raw_id)), ambiguous


def read_session_watermarks(connection, columns):
    """Lightweight per-session change markers without touching the multi-GB ``data`` column.

    Returns ``(watermarks, total_rows, force_full_sessions)`` or ``None`` if any
    detected granular table lacks ``time_updated`` (so callers fall back cleanly).
    """
    formats = [fmt for fmt in recognize(columns) if fmt != "cumulative"]
    if not formats:
        return None
    for fmt in formats:
        table = "session_message" if fmt == "v2" else "message"
        if "time_updated" not in columns.get(table, ()):
            return None
    watermarks: dict[str, dict[str, tuple[int, object, object]]] = {}
    force_full: set[str] = set()
    total_rows = 0
    for fmt in formats:
        table = "session_message" if fmt == "v2" else "message"
        for session_id, row_count, max_updated, max_id, null_updated in connection.execute(
            f'SELECT session_id, COUNT(*), MAX(time_updated), MAX(id), '
            f'MAX(CASE WHEN time_updated IS NULL THEN 1 ELSE 0 END) '
            f'FROM "{table}" GROUP BY +session_id'
        ):
            total_rows += int(row_count or 0)
            if not isinstance(session_id, str) or not session_id:
                return None
            if null_updated:
                force_full.add(session_id)
            watermarks.setdefault(session_id, {})[fmt] = (int(row_count), max_updated, max_id)
    return watermarks, total_rows, force_full


def _read_session_projects(connection, columns, session_ids=None) -> dict[str, str]:
    """Load session_id -> project name from session_v2 and session (including subagents)."""
    raw_meta: dict[str, tuple[str | None, str | None]] = {}
    for table in ("session", "session_v2"):
        cols = set(columns.get(table, ()))
        if "id" not in cols:
            continue
        dir_expr = '"directory"' if "directory" in cols else "NULL"
        path_expr = '"path"' if "path" in cols else "NULL"
        parent_expr = '"parent_id"' if "parent_id" in cols else "NULL"
        if dir_expr == "NULL" and path_expr == "NULL":
            continue
        try:
            for sid, directory, path_val, parent_id in connection.execute(
                f'SELECT "id", {dir_expr}, {path_expr}, {parent_expr} FROM "{table}"'
            ):
                if not isinstance(sid, str) or not sid:
                    continue
                chosen_path = (
                    directory
                    if isinstance(directory, str) and directory.strip()
                    else (path_val if isinstance(path_val, str) and path_val.strip() else None)
                )
                parent = parent_id if isinstance(parent_id, str) and parent_id.strip() else None
                if table == "session_v2" or sid not in raw_meta:
                    raw_meta[sid] = (chosen_path, parent)
        except sqlite3.Error:
            continue

    if not raw_meta:
        return {}

    target_ids = session_ids if session_ids is not None else raw_meta.keys()
    projects: dict[str, str] = {}
    for sid in target_ids:
        cur = sid
        visited: set[str] = set()
        while cur and cur not in visited and len(visited) < 16:
            visited.add(cur)
            entry = raw_meta.get(cur)
            if entry is None:
                break
            path_str, parent_id = entry
            if path_str:
                name = project_name(path_str)
                if name:
                    projects[sid] = name
                    break
            cur = parent_id
    return projects


def read_messages(connection, columns, limit=None, session_ids=None):
    formats = recognize(columns)
    messages, malformed = [], 0
    session_list = sorted(set(session_ids)) if session_ids is not None else None
    if session_list is not None and not session_list:
        return messages, malformed
    session_projects = _read_session_projects(connection, columns, session_list)
    for format in formats:
        if format == "cumulative":
            continue
        table = "session_message" if format == "v2" else "message"
        role = ('"type"' if "type" in columns[table] else '"role"') if format == "v2" else "NULL"
        # Project only usage metadata, never prompts, message parts or source text.
        projection = "CASE WHEN json_valid(data) THEN json_object(" + ",".join(
            "'" + field + "',json_extract(data,'$." + field + "')" for field in ("id", "sessionID", "role", "modelID", "providerID", "model", "tokens", "time", "cost", "path")) + ") ELSE NULL END"
        updated = "time_updated" if "time_updated" in columns[table] else "NULL"
        base_sql = f'SELECT id,session_id,{role},{updated},{projection} FROM "{table}"'
        if session_list is not None:
            batches = [session_list[i : i + 500] for i in range(0, len(session_list), 500)]
        else:
            batches = [None]
        for batch in batches:
            sql = base_sql
            params: tuple = ()
            if batch is not None:
                placeholders = ",".join("?" for _ in batch)
                sql += f" WHERE session_id IN ({placeholders})"
                params = tuple(batch)
            if limit is not None:
                sql += " LIMIT ?"
                params = (*params, limit)
            for row_id, session, role_value, updated_at, payload in connection.execute(sql, params):
                message = parse_message(
                    payload,
                    row_id=row_id,
                    session_id=session,
                    role=role_value,
                    format=format,
                    updated_at=updated_at,
                    fallback_project=session_projects.get(session),
                )
                if message:
                    messages.append(message)
                elif payload is None:
                    malformed += 1
                else:
                    decoded = json.loads(payload)
                    model = decoded.get("model") if isinstance(decoded.get("model"), dict) else {}
                    provider = decoded.get("providerID") or model.get("providerID")
                    effective_role = role_value if format == "v2" else decoded.get("role")
                    if effective_role == "assistant" and decoded.get("tokens") is not None and provider != "traycer-openrouter":
                        malformed += 1
    return messages, malformed


def inspect_source(path):
    from spend_app.connection_paths import LocationError, SampleLimit, opencode_files
    usable, formats, seen = False, set(), 0
    try:
        for file in opencode_files(path, budget=256):
            seen += 1
            if file.suffix.lower() == ".json":
                with file.open("rb") as stream:
                    data = stream.read(131073)
                if len(data) > 131072:
                    raise SampleLimit()
                try:
                    payload = json.loads(data)
                except ValueError:
                    raise LocationError("Malformed OpenCode message JSON.") from None
                if not isinstance(payload, dict) or payload.get("role") not in {"assistant", "user"}:
                    raise LocationError("Unsupported OpenCode message JSON shape.")
                formats.add("json")
                usable |= parse_message(payload, row_id=file.stem, session_id=file.parent.name) is not None
            else:
                with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                    db.execute("PRAGMA query_only=ON")
                    db.set_progress_handler(lambda: 1, 10000)
                    columns = schema_columns(db)
                    selected = recognize(columns)
                    formats.update(selected)
                    if "cumulative" in selected:
                        usable |= db.execute("SELECT id FROM session WHERE COALESCE(tokens_input,0)+COALESCE(tokens_output,0)>0 LIMIT 1").fetchone() is not None
                    if selected != ("cumulative",):
                        messages, _bad = read_messages(db, columns, limit=3)
                        usable |= bool(messages)
            if seen >= 3:
                break
        return {"state": "readable", "usableSample": usable, "formats": sorted(formats), "detail": "OpenCode schema verified; usage metadata found." if usable else "Readable OpenCode location; no usable history in the bounded sample. Collection has not run yet."}
    except SampleLimit:
        return {"state": "readable", "usableSample": None, "sampleLimited": True, "formats": sorted(formats), "detail": "OpenCode inspection budget reached; history remains unverified, not empty or incompatible."}
    except UnsupportedSchema as exc:
        raise LocationError(str(exc)) from None
    except PermissionError:
        raise LocationError("Permission denied reading OpenCode metadata.") from None
    except sqlite3.OperationalError as exc:
        if "interrupted" in str(exc).lower():
            return {"state": "readable", "usableSample": None, "sampleLimited": True, "detail": "OpenCode schema inspection budget reached; history remains unverified."}
        raise LocationError("OpenCode metadata is locked or unavailable. Recheck after the writer completes.") from None
    except (OSError, sqlite3.Error):
        raise LocationError("OpenCode metadata could not be read.") from None
