"""Experimental: Antigravity usage from undocumented localhost gRPC-Web.

The desktop client's language-server RPC
(``exa.language_server_pb.LanguageServerService`` on ``https://127.0.0.1:<port>``)
is undocumented and may change without notice. The reader requests the same
PROD_UI trajectory shape used by the app, immediately reduces it to metadata,
and never persists prompt, response, tool, or file content.
"""

from __future__ import annotations

import glob
import json
import sqlite3
import struct
import sys
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path

from spend_app.adapters.common import UsageRow, failed_result, persist_rows, skipped_result, stable_id
from spend_app.adapters.local_common import parse_iso_time, project_name, sqlite_read_only
from spend_app.platform_paths import app_support_dir
from spend_app.pricing import PricingEngine


SOURCE = "antigravity_local"
TOOL_KEY = "antigravity"
MODEL_PREFIX = "antigravity:"
PROD_UI_VERBOSITY = 2
REPORTING_TIMEOUT_SECONDS = 20
MAX_TRAJECTORIES_PER_PASS = 100
MAX_TRAJECTORY_SIGNATURES = 4096
ACP_PARSER_VERSION = "antigravity-acp-v1"
_TRAJECTORY_SIGNATURES: OrderedDict[tuple[str, str, str], tuple[object, ...]] = OrderedDict()
_ACP_SIGNATURES: dict[tuple, tuple] = {}
_ACP_COUNTS: dict[tuple, int] = {}


def __getattr__(name: str):
    if name == "httpx":
        import httpx as _httpx

        globals()["httpx"] = _httpx
        return _httpx
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _antigravity_local_connection(log_path: Path | None = None) -> tuple[str, str]:
    """Resolve Antigravity's local RPC endpoint without importing httpx when absent."""
    limits_mod = sys.modules.get("spend_app.limits")
    if limits_mod is not None:
        return limits_mod._antigravity_local_connection(log_path)
    path = log_path or (app_support_dir() / "Antigravity" / "logs" / "main.log")
    if not path.is_file():
        raise RuntimeError("Antigravity local runtime log is unavailable")
    from spend_app.limits import _antigravity_local_connection as limits_connection

    return limits_connection(log_path)


def _antigravity_loopback_client(base_url: str, *, timeout: float = 15):
    from spend_app.limits import _antigravity_loopback_client as limits_client

    return limits_client(base_url, timeout=timeout)


def _grpc_web_json_payload(content: bytes) -> dict:
    from spend_app.limits import _grpc_web_json_payload as decode_payload

    return decode_payload(content)


def clear_cache(db_path: Path | str | None = None) -> None:
    """Clear in-memory T3 Antigravity ACP file caches without opening SQLite."""
    from spend_app.adapters import file_cache

    file_cache.evict_memory_caches(db_path, (_ACP_SIGNATURES, _ACP_COUNTS))


def reset_state() -> None:
    from spend_app.adapters import file_cache

    _TRAJECTORY_SIGNATURES.clear()
    file_cache.forget("antigravity_acp")
    clear_cache()


def _count(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def canonical_model(value: object) -> str:
    model = str(value or "unknown").strip().lower().replace("_", "-")
    return MODEL_PREFIX + (model or "unknown")


def _rpc_json(
    client,
    *,
    base_url: str,
    csrf_token: str,
    method: str,
    payload: dict,
) -> dict:
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    frame = b"\x00" + struct.pack(">I", len(encoded)) + encoded
    response = client.post(
        base_url + "/exa.language_server_pb.LanguageServerService/" + method,
        content=frame,
        headers={
            "x-codeium-csrf-token": csrf_token,
            "content-type": "application/grpc-web+json",
            "x-grpc-web": "1",
        },
    )
    response.raise_for_status()
    return _grpc_web_json_payload(response.content)


def _project_from_uri(uri: str | None) -> str | None:
    if not isinstance(uri, str) or not uri.strip():
        return None
    # A file:// workspace URI names the folder; the project is its repository.
    from urllib.parse import unquote, urlparse

    parsed = urlparse(uri.strip())
    path = unquote(parsed.path) if parsed.scheme == "file" else uri.strip()
    if len(path) > 2 and path[0] == "/" and path[2] == ":":
        path = path[1:]  # file:///C:/Dev/app
    return project_name(path)


def _project_name(summary: dict) -> str | None:
    metadata = summary.get("trajectoryMetadata")
    workspaces = summary.get("workspaces") or (
        metadata.get("workspaces") if isinstance(metadata, dict) else []
    ) or []
    if not workspaces or not isinstance(workspaces[0], dict):
        return None
    uri = workspaces[0].get("workspaceFolderAbsoluteUri") or workspaces[0].get("gitRootAbsoluteUri")
    return _project_from_uri(uri)


# ---------------------------------------------------------------------------
# T3 Code — Antigravity ACP conversation SQLite reader (protobuf metadata)
# ---------------------------------------------------------------------------


def _parse_pb(data: bytes) -> dict[int, list[int | bytes]]:
    """Decode raw protobuf wire fields without external dependencies."""
    pos = 0
    end = len(data)
    fields: dict[int, list[int | bytes]] = {}
    while pos < end:
        key = 0
        shift = 0
        while pos < end and shift < 64:
            byte = data[pos]
            pos += 1
            key |= (byte & 0x7F) << shift
            if not (byte & 0x80):
                break
            shift += 7
        else:
            break
        field_num = key >> 3
        wire_type = key & 7
        if field_num <= 0:
            break
        if wire_type == 0:
            val = 0
            shift = 0
            while pos < end and shift < 70:
                byte = data[pos]
                pos += 1
                val |= (byte & 0x7F) << shift
                if not (byte & 0x80):
                    break
                shift += 7
            else:
                break
        elif wire_type == 1:
            if pos + 8 > end:
                break
            val = data[pos : pos + 8]
            pos += 8
        elif wire_type == 2:
            length = 0
            shift = 0
            while pos < end and shift < 35:
                byte = data[pos]
                pos += 1
                length |= (byte & 0x7F) << shift
                if not (byte & 0x80):
                    break
                shift += 7
            else:
                break
            if length < 0 or pos + length > end:
                break
            val = data[pos : pos + length]
            pos += length
        elif wire_type == 5:
            if pos + 4 > end:
                break
            val = data[pos : pos + 4]
            pos += 4
        else:
            break
        fields.setdefault(field_num, []).append(val)
    return fields


def _pb_msg(fields: dict[int, list[int | bytes]], num: int) -> dict[int, list[int | bytes]]:
    vals = fields.get(num)
    if vals and isinstance(vals[0], bytes):
        return _parse_pb(vals[0])
    return {}


def _pb_int(fields: dict[int, list[int | bytes]], num: int) -> int | None:
    vals = fields.get(num)
    if vals and isinstance(vals[0], int) and not isinstance(vals[0], bool):
        return max(0, vals[0])
    return None


def _pb_str(fields: dict[int, list[int | bytes]], num: int) -> str | None:
    vals = fields.get(num)
    if vals and isinstance(vals[0], bytes):
        text = vals[0].decode("utf-8", errors="ignore").strip()
        return text or None
    return None


def _pb_timestamp(fields: dict[int, list[int | bytes]], *nums: int) -> datetime | None:
    for num in nums:
        vals = fields.get(num)
        if not vals or not isinstance(vals[0], bytes):
            continue
        ts_msg = _parse_pb(vals[0])
        seconds = _pb_int(ts_msg, 1)
        if seconds is None or seconds < 1_577_836_800 or seconds > 4_102_444_800:
            continue
        nanos = _pb_int(ts_msg, 2) or 0
        micros = min(999_999, nanos // 1000)
        return datetime.fromtimestamp(seconds, tz=UTC).replace(microsecond=micros)
    return None


def _t3_acp_project_from_statev2(db_path: Path, cascade_id: str) -> str | None:
    """Optional read-only fallback into ~/.t3/userdata/statev2.sqlite for workspace name."""
    try:
        # <userdata>/providers/antigravity/<hash>/antigravity-acp/conversations/<id>.db
        userdata = db_path.parents[4]
    except IndexError:
        return None
    state_db = userdata / "statev2.sqlite"
    if not state_db.is_file():
        return None
    connection = None
    try:
        connection = sqlite3.connect(state_db.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.5)
        connection.execute("PRAGMA query_only=ON")
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "orchestration_v2_projection_threads" not in tables:
            return None
        cols = {
            row[1]
            for row in connection.execute('PRAGMA table_info("orchestration_v2_projection_threads")')
        }
        path_col = next((c for c in ("workspace_path", "cwd", "project_path", "repo_path") if c in cols), None)
        id_col = next((c for c in ("thread_id", "id", "session_id") if c in cols), None)
        if not path_col or not id_col:
            return None
        row = connection.execute(
            f'SELECT "{path_col}" FROM orchestration_v2_projection_threads WHERE "{id_col}" = ? LIMIT 1',
            (cascade_id,),
        ).fetchone()
        if row and isinstance(row[0], str) and row[0].strip():
            return project_name(row[0])
    except (OSError, sqlite3.Error):
        return None
    finally:
        if connection is not None:
            connection.close()
    return None


def parse_acp_database(db_path: Path) -> list[UsageRow]:
    """Read per-call token metadata from one T3 Code Antigravity ACP conversation DB."""
    connection = sqlite_read_only(db_path)
    try:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "gen_metadata" not in tables:
            return []

        cascade_id = db_path.stem
        if "trajectory_meta" in tables:
            meta_row = connection.execute(
                "SELECT cascade_id, trajectory_id FROM trajectory_meta LIMIT 1"
            ).fetchone()
            if meta_row:
                cascade_id = str(meta_row[0] or meta_row[1] or cascade_id)

        project: str | None = None
        trajectory_started: datetime | None = None
        if "trajectory_metadata_blob" in tables:
            blob_row = connection.execute(
                "SELECT data FROM trajectory_metadata_blob WHERE id = 'main' LIMIT 1"
            ).fetchone()
            if blob_row is None:
                blob_row = connection.execute(
                    "SELECT data FROM trajectory_metadata_blob LIMIT 1"
                ).fetchone()
            if blob_row and isinstance(blob_row[0], (bytes, bytearray)):
                meta_pb = _parse_pb(bytes(blob_row[0]))
                ws_msg = _pb_msg(meta_pb, 1)
                uri = _pb_str(ws_msg, 1) or _pb_str(meta_pb, 7)
                project = _project_from_uri(uri)
                trajectory_started = _pb_timestamp(meta_pb, 2)

        if project is None:
            project = _t3_acp_project_from_statev2(db_path, cascade_id)

        step_timestamps: dict[str, datetime] = {}
        if "steps" in tables:
            step_cols = {row[1] for row in connection.execute('PRAGMA table_info("steps")')}
            if "metadata" in step_cols:
                for (raw_meta,) in connection.execute("SELECT metadata FROM steps WHERE metadata IS NOT NULL"):
                    if not isinstance(raw_meta, (bytes, bytearray)):
                        continue
                    step_pb = _parse_pb(bytes(raw_meta))
                    when = _pb_timestamp(step_pb, 7, 8, 6, 1)
                    if when is None:
                        continue
                    for sub in step_pb.get(9, ()):
                        if not isinstance(sub, bytes):
                            continue
                        rid = _pb_str(_parse_pb(sub), 7)
                        if rid:
                            step_timestamps[rid] = when

        try:
            file_mtime = datetime.fromtimestamp(db_path.stat().st_mtime, tz=UTC)
        except OSError:
            file_mtime = None

        rows: list[UsageRow] = []
        seen_ids: set[str] = set()
        for idx, raw_blob in connection.execute("SELECT idx, data FROM gen_metadata ORDER BY idx"):
            if not isinstance(raw_blob, (bytes, bytearray)):
                continue
            pb = _parse_pb(bytes(raw_blob))
            f1 = _pb_msg(pb, 1)
            f4 = _pb_msg(f1, 4)
            if not f4:
                continue
            fresh_input = _pb_int(f4, 2) or 0
            cache_read = _pb_int(f4, 5) or 0
            output = _pb_int(f4, 3) or 0
            if fresh_input + cache_read + output <= 0:
                continue

            thinking = _pb_int(f4, 9)
            response_id = _pb_str(f4, 7)
            model_raw = _pb_str(f1, 19) or _pb_str(f4, 19) or "unknown"

            # Optional key/value map in f1.f20 carries cascade_id / request_id.
            entry_cascade = cascade_id
            request_id: str | None = None
            for pair in f1.get(20, ()):
                if not isinstance(pair, bytes):
                    continue
                kv = _parse_pb(pair)
                key_name = _pb_str(kv, 1)
                val_text = _pb_str(kv, 2)
                if key_name == "cascade_id" and val_text:
                    entry_cascade = val_text
                elif key_name == "request_id" and val_text:
                    request_id = val_text

            occurred_at = (
                (step_timestamps.get(response_id) if response_id else None)
                or trajectory_started
                or file_mtime
            )
            if occurred_at is None:
                continue

            identity_part = response_id or request_id or f"idx:{idx}"
            raw_id = stable_id("antigravity-acp", entry_cascade, identity_part)
            if raw_id in seen_ids:
                continue
            seen_ids.add(raw_id)

            rows.append(
                UsageRow(
                    source=SOURCE,
                    tool_key=TOOL_KEY,
                    model_key=canonical_model(model_raw),
                    occurred_at=occurred_at.astimezone(UTC),
                    session_id=f"acp:{entry_cascade}",
                    project=project,
                    # Normalized storage: input includes fresh + cached reads.
                    input_tokens=fresh_input + cache_read,
                    cached_input_tokens=cache_read,
                    cache_write_tokens=0,
                    cache_write_1h_tokens=0,
                    output_tokens=output,
                    # thinking (f9) + visible (f10) == total output (f3).
                    reasoning_tokens=thinking,
                    cost_usd=None,
                    raw_id=raw_id,
                )
            )
        return rows
    finally:
        connection.close()


def _acp_db_signature(path: Path) -> tuple[int, ...]:
    info = path.stat()
    wal = Path(str(path) + "-wal")
    try:
        wal_info = wal.stat()
        wal_size, wal_mtime_ns = wal_info.st_size, wal_info.st_mtime_ns
    except OSError:
        wal_size, wal_mtime_ns = 0, 0
    return (info.st_size, info.st_mtime_ns, getattr(info, "st_ino", 0), wal_size, wal_mtime_ns)


def _acp_files(acp_glob: str | None) -> list[Path]:
    from spend_app.providers import default_t3_antigravity_acp_glob

    pattern = acp_glob if acp_glob is not None else default_t3_antigravity_acp_glob()
    if not pattern:
        return []
    found: list[Path] = []
    for raw in sorted(glob.glob(pattern, recursive=True)):
        candidate = Path(raw)
        try:
            if candidate.is_file() and not candidate.is_symlink():
                found.append(candidate)
        except OSError:
            continue
    return found


def _collect_acp_databases(
    database_path: Path, acp_glob: str | None
) -> tuple[list[UsageRow], list[tuple[tuple, tuple, int, int]], list[str], int, int, int]:
    """Read changed T3 Antigravity ACP conversation DBs, skipping unchanged ones."""
    from spend_app.adapters import file_cache
    from spend_app.connection_paths import cache_identity

    files = _acp_files(acp_glob)
    if not files:
        return [], [], [], 0, 0, 0

    file_cache.warm(database_path, "antigravity_acp", _ACP_SIGNATURES, _ACP_COUNTS)
    rows: list[UsageRow] = []
    pending_cache: list[tuple[tuple, tuple, int, int]] = []
    issues: list[str] = []
    skipped_files = 0
    confirmed_events = 0
    for db_file in files:
        cache_key = cache_identity(database_path, db_file, ACP_PARSER_VERSION)
        try:
            signature = _acp_db_signature(db_file)
        except OSError:
            issues.append("antigravity_acp_file_unavailable")
            continue
        if _ACP_SIGNATURES.get(cache_key) == signature:
            skipped_files += 1
            confirmed_events += _ACP_COUNTS.get(cache_key, 0)
            continue
        try:
            parsed = parse_acp_database(db_file)
        except (OSError, sqlite3.Error, ValueError):
            issues.append("antigravity_acp_database_unavailable")
            continue
        rows.extend(parsed)
        pending_cache.append((cache_key, signature, len(parsed), 0))
    return rows, pending_cache, issues, len(files), skipped_files, confirmed_events


def parse_trajectory(payload: dict, *, summary: dict | None = None) -> list[UsageRow]:
    trajectory = payload.get("trajectory") if isinstance(payload.get("trajectory"), dict) else payload
    if not isinstance(trajectory, dict):
        return []
    cascade_id = str(trajectory.get("cascadeId") or trajectory.get("trajectoryId") or "")
    if not cascade_id:
        return []
    steps = trajectory.get("steps") if isinstance(trajectory.get("steps"), list) else []
    project = _project_name(summary or {})
    fallback_time = parse_iso_time((summary or {}).get("lastModifiedTime"))

    execution_models: dict[str, str] = {}
    for executor in trajectory.get("executorMetadatas") or []:
        if not isinstance(executor, dict) or not executor.get("executionId"):
            continue
        cascade_config = executor.get("cascadeConfig")
        planner = cascade_config.get("plannerConfig") if isinstance(cascade_config, dict) else None
        model = planner.get("modelName") if isinstance(planner, dict) else None
        if model:
            execution_models[str(executor["executionId"])] = str(model)

    rows: list[UsageRow] = []
    for index, generator in enumerate(trajectory.get("generatorMetadata") or []):
        if not isinstance(generator, dict):
            continue
        chat = generator.get("chatModel")
        usage = chat.get("usage") if isinstance(chat, dict) else None
        if not isinstance(usage, dict):
            continue
        fresh_input = _count(usage.get("inputTokens"))
        cache_read = _count(usage.get("cacheReadTokens"))
        output = _count(usage.get("outputTokens"))
        if fresh_input + cache_read + output <= 0:
            continue

        occurred_at = None
        step_indices = generator.get("stepIndices") if isinstance(generator.get("stepIndices"), list) else []
        for step_index in step_indices:
            try:
                step = steps[int(step_index)]
            except (ValueError, TypeError, IndexError):
                continue
            metadata = step.get("metadata") if isinstance(step, dict) else None
            if isinstance(metadata, dict):
                occurred_at = (
                    parse_iso_time(metadata.get("completedAt"))
                    or parse_iso_time(metadata.get("finishedGeneratingAt"))
                    or parse_iso_time(metadata.get("createdAt"))
                )
            if occurred_at is not None:
                break
        occurred_at = occurred_at or fallback_time
        if occurred_at is None:
            continue

        execution_id = str(generator.get("executionId") or "")
        model = execution_models.get(execution_id) or chat.get("responseModel") or usage.get("model")
        response_id = usage.get("responseId") or usage.get("messageId")
        raw_id = (
            stable_id("antigravity-local", response_id)
            if response_id
            else stable_id("antigravity-local", cascade_id, execution_id, index, step_indices)
        )
        rows.append(
            UsageRow(
                source=SOURCE,
                tool_key=TOOL_KEY,
                model_key=canonical_model(model),
                occurred_at=occurred_at.astimezone(UTC),
                session_id=cascade_id,
                project=project,
                # These are separate additive fields: cacheReadTokens can be
                # greater than inputTokens. Normalized input is total input.
                input_tokens=fresh_input + cache_read,
                cached_input_tokens=cache_read,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=output,
                # thinkingOutputTokens is a subset of outputTokens.
                reasoning_tokens=(
                    _count(usage.get("thinkingOutputTokens"))
                    if usage.get("thinkingOutputTokens") is not None
                    else None
                ),
                cost_usd=None,
                raw_id=raw_id,
            )
        )
    return rows


def ingest(
    *,
    database_path: Path,
    pricing: PricingEngine,
    import_path: Path | None = None,
    acp_glob: str | None = None,
) -> dict:
    if import_path is not None:
        from spend_app.adapters.antigravity_cache import ingest as ingest_cache
        return ingest_cache(database_path=database_path, pricing=pricing, import_path=import_path)

    acp_rows, acp_pending, acp_issues, acp_files_seen, acp_files_skipped, acp_confirmed = (
        _collect_acp_databases(database_path, acp_glob)
    )
    rpc_available = True
    try:
        base_url, csrf_token = _antigravity_local_connection()
    except RuntimeError:
        rpc_available = False
        base_url = csrf_token = ""
        if acp_files_seen == 0:
            return skipped_result(
                database_path=database_path,
                source=SOURCE,
                reason="Experimental Antigravity localhost gRPC-Web: desktop is not running or the RPC is unavailable.",
            )

    usage_rows: list[UsageRow] = list(acp_rows)
    pending_signatures: list[tuple[tuple[str, str, str], tuple[object, ...]]] = []
    issues: list[str] = list(acp_issues)
    seen = fetched = 0
    if rpc_available:
        httpx_mod = globals().get("httpx") or __getattr__("httpx")
        import time
        deadline = time.monotonic() + REPORTING_TIMEOUT_SECONDS
        try:
            with _antigravity_loopback_client(base_url, timeout=15) as client:
                summaries_payload = _rpc_json(
                    client,
                    base_url=base_url,
                    csrf_token=csrf_token,
                    method="GetAllCascadeTrajectories",
                    payload={},
                )
                raw_summaries = summaries_payload.get("trajectorySummaries") or {}
                summaries = raw_summaries.items() if isinstance(raw_summaries, dict) else (
                    (str(item.get("trajectoryId") or index), item)
                    for index, item in enumerate(raw_summaries)
                    if isinstance(item, dict)
                )
                for cascade_id, summary in summaries:
                    if not isinstance(summary, dict):
                        continue
                    seen += 1
                    cascade_id = str(cascade_id)
                    signature = (
                        summary.get("trajectoryId"),
                        summary.get("lastModifiedTime"),
                        summary.get("stepCount"),
                        summary.get("status"),
                    )
                    from spend_app.connection_paths import cache_identity
                    state_key = (cache_identity(database_path, database_path, "antigravity-response-v1"), base_url, cascade_id)
                    if _TRAJECTORY_SIGNATURES.get(state_key) == signature:
                        _TRAJECTORY_SIGNATURES.pop(state_key, None)
                        _TRAJECTORY_SIGNATURES[state_key] = signature
                        continue
                    # Count RPCs, not cached histories. Save each completed batch so
                    # the next pass can skip it and reach the remaining histories.
                    if time.monotonic() >= deadline or fetched >= MAX_TRAJECTORIES_PER_PASS:
                        issues.append("Antigravity history collection is incomplete; remaining trajectories will resume on the next pass.")
                        break
                    trajectory = _rpc_json(
                        client,
                        base_url=base_url,
                        csrf_token=csrf_token,
                        method="GetCascadeTrajectory",
                        payload={"cascadeId": cascade_id, "trajectoryVerbosity": PROD_UI_VERBOSITY},
                    )
                    fetched += 1
                    usage_rows.extend(parse_trajectory(trajectory, summary=summary))
                    pending_signatures.append((state_key, signature))
        except (httpx_mod.HTTPError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
            reason = f"Experimental Antigravity localhost gRPC-Web usage lookup failed ({type(exc).__name__})."
            if not pending_signatures and not acp_rows and not acp_confirmed:
                return failed_result(database_path=database_path, source=SOURCE, reason=reason)
            issues.append(reason)

    def _finalize_acp(connection) -> None:
        if not acp_pending:
            return
        from spend_app.adapters import file_cache

        file_cache.save(connection, "antigravity_acp", acp_pending)

    result = persist_rows(
        database_path=database_path,
        pricing=pricing,
        source=SOURCE,
        usage_rows=usage_rows,
        finalize=_finalize_acp if acp_pending else None,
        issues=issues,
    )
    for cache_key, sig, count, _q in acp_pending:
        _ACP_SIGNATURES[cache_key] = sig
        _ACP_COUNTS[cache_key] = count
    for state_key, signature in pending_signatures:
        _TRAJECTORY_SIGNATURES.pop(state_key, None)
        _TRAJECTORY_SIGNATURES[state_key] = signature
        while len(_TRAJECTORY_SIGNATURES) > MAX_TRAJECTORY_SIGNATURES:
            _TRAJECTORY_SIGNATURES.pop(next(iter(_TRAJECTORY_SIGNATURES)), None)
    return {
        **result,
        "eventsSeen": result.get("eventsSeen", 0) + acp_confirmed,
        "eventsAccepted": result.get("eventsAccepted", 0) + acp_confirmed,
        "trajectoriesSeen": seen,
        "trajectoriesFetched": fetched,
        "acpFilesSeen": acp_files_seen,
        "acpFilesSkippedUnchanged": acp_files_skipped,
    }
