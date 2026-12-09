"""Qoder CLI / Desktop local session-log ingest.

Files read (read-only):
  - ``~/.qoder/projects/<encoded-cwd>/<session_uuid>.jsonl`` — append-only
    session JSONL logs containing assistant records with ``message.model`` and
    ``message.usage``.

Not stored:
  Prompts, assistant text, tool arguments, or full filesystem paths. Project is
  the directory name of ``cwd`` only.

Official vs observed:
  Observed local Qoder session logs.
  - Token-bearing calls (direct / non-proxied models) store measured token
    classes and value them via ``PricingEngine`` from published rate cards.
  - Credit-only calls on Qoder-proxied models (``qmodel_latest`` -> Qwen4 Max,
    ``mmodel_latest`` -> MiniMax M4, ``xmodel`` -> MiMo-V2.6-Pro) report zero
    tokens alongside ``credits``, ``original_credits``, and ``billable``.
    These rows are accepted without quarantine and valued transparently at
    Qoder's published credit-pack list rate ($20 / 1,500 credits =
    $0.013333.../credit) using ``original_credits`` (falling back to
    ``credits``) as a derived (``≈``) list-value equivalent. The distinction
    between ``billable`` / discounted ``credits`` and ``original_credits`` list
    value is preserved separately in parser provenance metadata.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from spend_app.adapters.common import UsageRow, failed_result, public_error, stable_id
from spend_app.adapters.local_common import (
    number,
    parse_iso_time,
    project_name,
    read_jsonl_records,
)
from spend_app.pricing import PricingEngine

SOURCE = "qoder_local"
TOOL_KEY = "qoder"
MODEL_PREFIX = "qoder:"
PARSER_VERSION = "qoder-local-v1"

QODER_PACK_USD = Decimal(20)
QODER_PACK_CREDITS = Decimal(1500)
QODER_USD_PER_CREDIT = QODER_PACK_USD / QODER_PACK_CREDITS

MODEL_ALIASES: dict[str, str] = {
    "qmodel_latest": "qoder:qwen4-max",
    "mmodel_latest": "qoder:minimax-m4",
    "xmodel": "qoder:mimo-v2.6-pro",
}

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
    if text in MODEL_ALIASES:
        return MODEL_ALIASES[text]
    if text.startswith(MODEL_PREFIX):
        return text
    return MODEL_PREFIX + text


def _nonneg_decimal(value: object) -> Decimal:
    if value is None or isinstance(value, bool):
        return Decimal(0)
    try:
        dec = Decimal(str(value))
    except InvalidOperation:
        return Decimal(0)
    return dec if dec.is_finite() and dec > 0 else Decimal(0)


@dataclass(frozen=True)
class CreditProvenance:
    """Distinguishes Qoder list-value credits from billed/promo credits."""

    billable: bool
    credits: Decimal
    original_credits: Decimal

    @property
    def list_credits(self) -> Decimal:
        return self.original_credits if self.original_credits > 0 else self.credits

    @property
    def billed_credits(self) -> Decimal:
        return self.credits if self.billable else Decimal(0)

    @property
    def list_value_usd(self) -> Decimal:
        return self.list_credits * QODER_USD_PER_CREDIT

    @property
    def billed_value_usd(self) -> Decimal:
        return self.billed_credits * QODER_USD_PER_CREDIT


def credit_provenance(usage: dict) -> CreditProvenance:
    billable_raw = usage.get("billable")
    billable = True if billable_raw is None else bool(billable_raw)
    credits = _nonneg_decimal(usage.get("credits"))
    original_credits = _nonneg_decimal(usage.get("original_credits"))
    return CreditProvenance(
        billable=billable,
        credits=credits,
        original_credits=original_credits,
    )


def parse_file_with_health(path: Path) -> tuple[dict, list[UsageRow], object]:
    from spend_app.source_health import SourceHealth

    health = SourceHealth()
    records = read_jsonl_records(path, "qoder", health)
    session_id = path.stem
    project: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    last_model: str | None = None

    # Streaming / repeated assistant entries share (sessionId, request_id) or
    # (sessionId, message.id); keep the richest completion record per identity.
    chosen: dict[str, tuple[tuple, UsageRow]] = {}
    usage_records_seen = 0

    for rec in records:
        sid_raw = rec.get("sessionId")
        if isinstance(sid_raw, str) and sid_raw.strip():
            session_id = sid_raw.strip()
        cwd_raw = rec.get("cwd")
        if isinstance(cwd_raw, str) and cwd_raw.strip() and project is None:
            project = project_name(cwd_raw)

        if rec.get("type") != "assistant":
            continue
        message = rec.get("message") if isinstance(rec.get("message"), dict) else None
        if not message:
            continue
        usage = message.get("usage") if isinstance(message.get("usage"), dict) else None
        if not usage:
            continue

        when = parse_iso_time(rec.get("timestamp"))
        if when is None:
            health.quarantined += 1
            continue

        fresh = number(usage.get("input_tokens"))
        cache_read = number(usage.get("cache_read_input_tokens"))
        cache_write = number(usage.get("cache_creation_input_tokens"))
        output = number(usage.get("output_tokens"))
        cache_creation = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
        cache_write_1h = min(cache_write, number(cache_creation.get("ephemeral_1h_input_tokens")))
        total_tokens = fresh + cache_read + cache_write + output

        prov = credit_provenance(usage)
        if total_tokens <= 0 and prov.list_credits <= 0:
            # Skip empty intermediate streaming frames without quarantining.
            continue

        request_id = str(usage.get("request_id") or "").strip()
        message_id = str(message.get("id") or "").strip()
        entry_uuid = str(rec.get("uuid") or "").strip()
        identity_part = request_id or message_id or entry_uuid
        if not identity_part:
            health.quarantined += 1
            continue

        usage_records_seen += 1
        row_session = sid_raw.strip() if isinstance(sid_raw, str) and sid_raw.strip() else session_id
        raw_id = stable_id("qoder-local", row_session, identity_part)
        model_key = canonical_model(message.get("model"))
        row_project = project_name(cwd_raw) if isinstance(cwd_raw, str) and cwd_raw.strip() else project
        when_utc = when.astimezone(UTC)

        # Token-bearing rows price via YAML cards; credit-only rows preserve
        # Qoder's published credit-pack list value ($20 / 1,500 credits).
        cost_usd: float | None = None if total_tokens > 0 else float(prov.list_value_usd)

        row = UsageRow(
            source=SOURCE,
            tool_key=TOOL_KEY,
            model_key=model_key,
            occurred_at=when_utc,
            session_id=row_session,
            project=row_project,
            input_tokens=fresh + cache_read,
            cached_input_tokens=cache_read,
            cache_write_tokens=cache_write,
            cache_write_1h_tokens=cache_write_1h,
            output_tokens=output,
            reasoning_tokens=None,
            cost_usd=cost_usd,
            raw_id=raw_id,
        )
        rank = (total_tokens, prov.list_credits, prov.billed_credits, when_utc)
        previous = chosen.get(raw_id)
        if previous is not None and rank <= previous[0]:
            continue
        chosen[raw_id] = (rank, row)

    rows = sorted((item[1] for item in chosen.values()), key=lambda r: (r.occurred_at, r.raw_id))
    for row in rows:
        if started_at is None or row.occurred_at < started_at:
            started_at = row.occurred_at
        if ended_at is None or row.occurred_at > ended_at:
            ended_at = row.occurred_at
        last_model = row.model_key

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
        issue_prefix="qoder",
        parser_version=PARSER_VERSION,
        session_glob=session_glob,
        signatures=_FILE_SIGNATURES,
        counts=_FILE_COUNTS,
        parse_file=parse_file_with_health,
        track_duplicates=True,
    )
