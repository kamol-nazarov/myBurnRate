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

from spend_app.adapters.call_reconcile import Call, identifiers, reconcile_calls
from spend_app.adapters.common import UsageRow, failed_result, public_error
from spend_app.adapters.local_common import (
    count,
    optional_number,
    parse_iso_time,
    project_name,
    iter_jsonl_records,
)
from spend_app.pricing import PricingEngine

SOURCE = "copilot_local"
TOOL_KEY = "copilot"
MODEL_PREFIX = "copilot:"
PARSER_VERSION = "copilot-local-v2"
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
    return (
        dec
        if dec.is_finite() and 0 <= dec <= 10**24 and dec.as_tuple().exponent >= -24
        else None
    )


def _components(usage: dict, issues: list[str]):
    """Use itemized counts per class, falling back only for classes not itemized."""
    data = usage.get("copilotUsage")
    data = data if isinstance(data, dict) else {}
    details = data.get("tokenDetails")
    details = details if isinstance(details, list) else []
    fields = {
        "input": "inputTokens",
        "cache_read": "cacheReadTokens",
        "cache_write": "cacheWriteTokens",
        "output": "outputTokens",
    }
    amounts: dict[str, int] = {}
    rates_complete = bool(details)
    derived_nano = Decimal(0)
    for item in details:
        if not isinstance(item, dict):
            rates_complete = False
            continue
        kind = str(item.get("tokenType") or "").strip().lower()
        n = count(item.get("tokenCount"))
        if kind not in fields or n is None:
            rates_complete = False
            issues.append("copilot_unrecognized_token_detail")
            continue
        amounts[kind] = amounts.get(kind, 0) + n
        rate = _decimal(item.get("costPerBatch"))
        size = _decimal(item.get("batchSize"))
        if rate is None or size is None or not size:
            rates_complete = False
        else:
            derived_nano += Decimal(n) * rate / size

    for kind, field in fields.items():
        top = count(usage.get(field))
        if top is None:
            continue
        if kind in amounts:
            if amounts[kind] != top:
                issues.append("copilot_conflicting_token_counts")
        else:
            amounts[kind] = top
            if top:
                rates_complete = False

    measured = sum(1 << i for i, name in enumerate(fields) if name in amounts)
    nano = _decimal(data.get("totalNanoAiu"))
    authority = 2 if nano is not None else 1 if rates_complete else 0
    if authority == 1:
        nano = derived_nano
    cost = float(nano / NANO_AIU_PER_USD) if nano is not None else None
    return (*(amounts.get(k, 0) for k in fields), cost, measured, authority)


def _tokens_and_cost(usage: dict) -> tuple[int, int, int, int, float | None]:
    return _components(usage, [])[:5]


def _read_calls(path: Path):
    from spend_app.source_health import SourceHealth

    health = SourceHealth()
    records = iter_jsonl_records(path, "copilot", health)
    session_id = path.parent.name or path.stem
    project: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    last_model: str | None = None

    rows: list[Call] = []
    issues = []
    usage_records_seen = 0

    for rec in records:
        kind = rec.get("type")
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        if kind == "session.start":
            sid = data.get("sessionId")
            if isinstance(sid, str) and sid.strip():
                session_id = sid.strip()
            context = (
                data.get("context") if isinstance(data.get("context"), dict) else {}
            )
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

        accounting = (
            usage.get("accounting") if isinstance(usage.get("accounting"), dict) else {}
        )
        source_session = str(
            accounting.get("sourceSessionId") or session_id or path.parent.name
        )
        sequence = accounting.get("sequence")
        keys, legacy = identifiers(
            TOOL_KEY,
            source_session,
            (sequence, accounting.get("usageId"), rec.get("id")),
        )
        if not keys:
            health.quarantined += 1
            continue

        fresh, cache_read, cache_write, output, cost_usd, measured, authority = (
            _components(usage, issues)
        )
        if fresh + cache_read + cache_write + output <= 0 and (
            cost_usd is None or cost_usd <= 0
        ):
            continue
        usage_records_seen += 1
        model_key = canonical_model(usage.get("model"))
        reasoning = optional_number(usage.get("reasoningTokens"))
        when_utc = when.astimezone(UTC)
        if started_at is None or when_utc < started_at:
            started_at = when_utc
        if ended_at is None or when_utc > ended_at:
            ended_at = when_utc
        last_model = model_key

        row = UsageRow(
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
            raw_id=keys[0][1],
        )
        rows.append(Call(row, keys, legacy, measured, authority))

    health.issues = sorted(set(issues))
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


def parse_file_with_health(path: Path) -> tuple[dict, list[UsageRow], object]:
    session, calls, health = _read_calls(path)
    return session, reconcile_calls(calls, health.issues), health


def ingest(*, database_path: Path, pricing: PricingEngine, session_glob: str) -> dict:
    try:
        return _ingest(
            database_path=database_path, pricing=pricing, session_glob=session_glob
        )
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
        parse_file=_read_calls,
        prepare_calls=reconcile_calls,
        track_duplicates=True,
    )
