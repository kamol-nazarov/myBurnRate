"""Experimental: Antigravity usage from undocumented localhost gRPC-Web.

The desktop client's language-server RPC
(``exa.language_server_pb.LanguageServerService`` on ``https://127.0.0.1:<port>``)
is undocumented and may change without notice. The reader requests the same
PROD_UI trajectory shape used by the app, immediately reduces it to metadata,
and never persists prompt, response, tool, or file content.
"""

from __future__ import annotations

import json
import struct
import sys
from collections import OrderedDict
from datetime import UTC
from pathlib import Path

from spend_app.adapters.common import UsageRow, failed_result, persist_rows, skipped_result, stable_id
from spend_app.adapters.local_common import parse_iso_time, project_name
from spend_app.platform_paths import app_support_dir
from spend_app.pricing import PricingEngine


SOURCE = "antigravity_local"
TOOL_KEY = "antigravity"
MODEL_PREFIX = "antigravity:"
PROD_UI_VERBOSITY = 2
REPORTING_TIMEOUT_SECONDS = 20
MAX_TRAJECTORIES_PER_PASS = 100
MAX_TRAJECTORY_SIGNATURES = 4096
_TRAJECTORY_SIGNATURES: OrderedDict[tuple[str, str, str], tuple[object, ...]] = OrderedDict()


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


def reset_state() -> None:
    _TRAJECTORY_SIGNATURES.clear()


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


def _project_name(summary: dict) -> str | None:
    metadata = summary.get("trajectoryMetadata")
    workspaces = summary.get("workspaces") or (
        metadata.get("workspaces") if isinstance(metadata, dict) else []
    ) or []
    if not workspaces or not isinstance(workspaces[0], dict):
        return None
    uri = workspaces[0].get("workspaceFolderAbsoluteUri") or workspaces[0].get("gitRootAbsoluteUri")
    if not isinstance(uri, str) or not uri.strip():
        return None
    # A file:// workspace URI names the folder; the project is its repository.
    from urllib.parse import unquote, urlparse

    parsed = urlparse(uri)
    path = unquote(parsed.path) if parsed.scheme == "file" else uri
    if len(path) > 2 and path[0] == "/" and path[2] == ":":
        path = path[1:]  # file:///C:/Dev/app
    return project_name(path)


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


def ingest(*, database_path: Path, pricing: PricingEngine, import_path: Path | None = None) -> dict:
    if import_path is not None:
        from spend_app.adapters.antigravity_cache import ingest as ingest_cache
        return ingest_cache(database_path=database_path, pricing=pricing, import_path=import_path)
    try:
        base_url, csrf_token = _antigravity_local_connection()
    except RuntimeError:
        return skipped_result(
            database_path=database_path,
            source=SOURCE,
            reason="Experimental Antigravity localhost gRPC-Web: desktop is not running or the RPC is unavailable.",
        )
    httpx_mod = globals().get("httpx") or __getattr__("httpx")
    import time
    deadline = time.monotonic() + REPORTING_TIMEOUT_SECONDS
    usage_rows: list[UsageRow] = []
    pending_signatures: list[tuple[tuple[str, str, str], tuple[object, ...]]] = []
    issues: list[str] = []
    seen = fetched = 0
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
        if not pending_signatures:
            return failed_result(database_path=database_path, source=SOURCE, reason=reason)
        issues.append(reason)

    result = persist_rows(
        database_path=database_path,
        pricing=pricing,
        source=SOURCE,
        usage_rows=usage_rows,
        issues=issues,
    )
    for state_key, signature in pending_signatures:
        _TRAJECTORY_SIGNATURES.pop(state_key, None)
        _TRAJECTORY_SIGNATURES[state_key] = signature
        while len(_TRAJECTORY_SIGNATURES) > MAX_TRAJECTORY_SIGNATURES:
            _TRAJECTORY_SIGNATURES.pop(next(iter(_TRAJECTORY_SIGNATURES)), None)
    return {**result, "trajectoriesSeen": seen, "trajectoriesFetched": fetched}
