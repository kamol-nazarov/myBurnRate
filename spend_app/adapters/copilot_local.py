"""GitHub Copilot CLI local session-state ingest.

Files read (read-only):
  - ``~/.copilot/session-state/<session_uuid>/events.jsonl`` — append-only
    session event logs. Only ``session.start`` context metadata and per-call
    ``session.usage_record`` rows are read; ``session.shutdown`` summaries are
    ignored so active sessions appear immediately and resumed sessions never
    double-count.

Not stored:
  Prompts, responses, tool arguments, or full filesystem paths. Project is the
  directory name of ``gitRoot`` or ``cwd`` only.

Official vs observed:
  Observed local Copilot CLI session logs. Embedded ``totalNanoAiu`` values
  (1 USD = ``1e11`` nano-AIU) and ``tokenDetails`` are preserved when present;
  token classes also price against ``pricing/copilot.yaml``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from spend_app.adapters.common import UsageRow, failed_result, public_error, stable_id
from spend_app.adapters.local_common import (
    number,
    optional_number,
    parse_iso_time,
    project_name,
    read_jsonl_records,
)
from spend_app.pricing import PricingEngine

SOURCE = "copilot_local"
TOOL_KEY = "copilot"
MODEL_PREFIX = "copilot:"
PARSER_VERSION = "copilot-local-v1"
NANO_AIU_PER_USD = Decimal(100000000000)

_FILE_COUNTS: dict[tuple, int] = {}
_FILE_SIGNATURES: dict[tuple, tuple] = {}


def clear_cache(db_path: Path | str | None = None) -> None:
    """Clear in-memory file signature/count caches without opening SQLite."""
    from spend_app.adapters import file_cache

    file_cache.evict_memory_caches(db_path, (_FILE_SIGNATURES, _FILE_COUNTS))


def reset_file_cache() -> None:
    from spend_app.adapters import file_cache

    file_cache.forget(SOURCE)
    clear_cache()


def canonical_model(value: object) -> str:
    text = str(value or "unknown").strip().lower()
    if not text:
        return MODEL_PREFIX + "unknown"
    if text.startswith(MODEL_PREFIX):
        return text
    return MODEL_PREFIX + text


def _decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except InvalidOperation:
        return None
    return dec if dec.is_finite() and dec >= 0 else None


def _tokens_and_cost(usage: dict) -> tuple[int, int, int, int, float | None]:
    copilot_usage = usage.get("copilotUsage") if isinstance(usage.get("copilotUsage"), dict) else {}
    details = copilot_usage.get("tokenDetails") if isinstance(copilot_usage.get("tokenDetails"), list) else []

    fresh = cache_read = cache_write = output = 0
    derived_nano = Decimal(0)
    has_detail_tokens = False
    has_detail_rates = bool(details)

    for item in details:
        if not isinstance(item, dict):
            has_detail_rates = False
            continue
        kind = str(item.get("tokenType") or "").strip().lower()
        count = number(item.get("tokenCount"))
        if kind == "input":
            fresh += count
            has_detail_tokens = True
        elif kind == "cache_read":
            cache_read += count
            has_detail_tokens = True
        elif kind == "cache_write":
            cache_write += count
            has_detail_tokens = True
        elif kind == "output":
            output += count
            has_detail_tokens = True
        else:
            has_detail_rates = False
            continue

        cost_per_batch = _decimal(item.get("costPerBatch"))
        batch_size = _decimal(item.get("batchSize"))
        if cost_per_batch is not None and batch_size is not None and batch_size > 0:
            derived_nano += Decimal(count) * cost_per_batch / batch_size
        else:
            has_detail_rates = False

    if not has_detail_tokens:
        raw_input = number(usage.get("inputTokens"))
        cache_read = number(usage.get("cacheReadTokens"))
        cache_write = number(usage.get("cacheWriteTokens"))
        output = number(usage.get("outputTokens"))
        # Fallback when tokenDetails is absent: Copilot's usage.inputTokens is
        # non-cached input tokens (separate from cacheReadTokens).
        fresh = raw_input

    total_nano = _decimal(copilot_usage.get("totalNanoAiu"))
    if total_nano is not None:
        cost_usd: float | None = float(total_nano / NANO_AIU_PER_USD)
    elif has_detail_rates:
        cost_usd = float(derived_nano / NANO_AIU_PER_USD)
    else:
        cost_usd = None

    return fresh, cache_read, cache_write, output, cost_usd


def parse_file_with_health(path: Path) -> tuple[dict, list[UsageRow], object]:
    from spend_app.source_health import SourceHealth

    health = SourceHealth()
    records = read_jsonl_records(path, "copilot", health)
    session_id = path.parent.name or path.stem
    project: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    last_model: str | None = None

    rows: list[UsageRow] = []
    seen_ids: set[str] = set()
    usage_records_seen = 0

    for rec in records:
        kind = rec.get("type")
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        if kind == "session.start":
            sid = data.get("sessionId")
            if isinstance(sid, str) and sid.strip():
                session_id = sid.strip()
            context = data.get("context") if isinstance(data.get("context"), dict) else {}
            root = context.get("gitRoot") or context.get("cwd")
            if isinstance(root, str) and root.strip():
                project = project_name(root)
            start_ts = parse_iso_time(data.get("startTime") or rec.get("timestamp"))
            if start_ts is not None and (started_at is None or start_ts < started_at):
                started_at = start_ts
            continue

        if kind != "session.usage_record":
            continue

        usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
        if not usage:
            continue

        when = parse_iso_time(rec.get("timestamp") or data.get("timestamp"))
        if when is None:
            health.quarantined += 1
            continue

        accounting = usage.get("accounting") if isinstance(usage.get("accounting"), dict) else {}
        source_session = str(accounting.get("sourceSessionId") or session_id or path.parent.name)
        sequence = accounting.get("sequence")
        usage_id = accounting.get("usageId") or rec.get("id")
        if sequence is not None and not isinstance(sequence, bool):
            raw_id = stable_id("copilot-local", source_session, sequence)
        elif usage_id:
            raw_id = stable_id("copilot-local", source_session, str(usage_id))
        else:
            health.quarantined += 1
            continue

        fresh, cache_read, cache_write, output, cost_usd = _tokens_and_cost(usage)
        if fresh + cache_read + cache_write + output <= 0 and (cost_usd is None or cost_usd <= 0):
            continue

        usage_records_seen += 1
        if raw_id in seen_ids:
            continue
        seen_ids.add(raw_id)

        model_key = canonical_model(usage.get("model"))
        reasoning = optional_number(usage.get("reasoningTokens"))
        when_utc = when.astimezone(UTC)
        if started_at is None or when_utc < started_at:
            started_at = when_utc
        if ended_at is None or when_utc > ended_at:
            ended_at = when_utc
        last_model = model_key

        rows.append(
            UsageRow(
                source=SOURCE,
                tool_key=TOOL_KEY,
                model_key=model_key,
                occurred_at=when_utc,
                session_id=source_session,
                project=project,
                # Normalized storage: input includes fresh + cached reads.
                input_tokens=fresh + cache_read,
                cached_input_tokens=cache_read,
                cache_write_tokens=cache_write,
                cache_write_1h_tokens=0,
                output_tokens=output,
                # Copilot reasoningTokens is already included inside outputTokens.
                reasoning_tokens=reasoning,
                cost_usd=cost_usd,
                raw_id=raw_id,
            )
        )

    health.parsed = usage_records_seen
    session = (
        {
            "id": session_id,
            "project": project,
            "started_at": started_at,
            "ended_at": ended_at,
            "model_key": last_model,
        }
        if rows and started_at is not None
        else {}
    )
    return session, rows, health


def ingest(*, database_path: Path, pricing: PricingEngine, session_glob: str) -> dict:
    try:
        return _ingest(database_path=database_path, pricing=pricing, session_glob=session_glob)
    except Exception as exc:  # noqa: BLE001 - top-level adapter boundary maps unexpected errors to failed source health
        return failed_result(
            database_path=database_path, source=SOURCE, reason=public_error(exc)
        )


def _ingest(*, database_path: Path, pricing: PricingEngine, session_glob: str) -> dict:
    from spend_app.adapters import file_cache

    return file_cache.ingest_jsonl(
        database_path=database_path,
        pricing=pricing,
        source=SOURCE,
        tool_key=TOOL_KEY,
        issue_prefix="copilot",
        parser_version=PARSER_VERSION,
        session_glob=session_glob,
        signatures=_FILE_SIGNATURES,
        counts=_FILE_COUNTS,
        parse_file=parse_file_with_health,
        track_duplicates=True,
    )
