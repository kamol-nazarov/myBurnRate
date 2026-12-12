"""Ingest failure lifecycle (Release A contract, task A03).

Record-level parsing problems are isolated: one malformed line quarantines
itself and lets neighboring valid records through, reports sanitized counts
and locations (opaque file reference + line number; never raw payloads,
prompts or secret-shaped text), and never marks a source healthy merely
because exceptions were swallowed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from spend_app.source_evidence import sanitize_reason as sanitize_reason

# Only these codes can appear in a persisted diagnostic. No input fragments,
# paths, request identifiers or free-form parser messages.
PARSER_REASONS = frozenset({
    "claude_request_identity_missing", "claude_usage_time_missing", "claude_older_usage_revision",
    "claude_optional_cache_metadata_invalid", "claude_equal_authority_field_conflict",
    "claude_cache_duration_conflict", "claude_cache_duration_unknown",
    "unfinished_tail", "invalid_json", "invalid_shape", "other",
})

@dataclass
class RecordOutcome:
    status: str  # "ok" | "quarantined" | "skipped"
    reason: str | None = None
    location: str | None = None

    @property
    def failed(self) -> bool:
        return self.status != "ok"


@dataclass
class SourceHealth:
    """Per-run tallies reported honestly: nothing is silently dropped."""

    parsed: int = 0
    quarantined: int = 0
    skipped: int = 0
    reasons: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    reason_counts: dict[str, int] = field(default_factory=dict)

    def count_reason(self, code: str) -> None:
        self.reason_counts[code] = self.reason_counts.get(code, 0) + 1

    def note(self, outcome: RecordOutcome) -> None:
        if outcome.status == "ok":
            self.parsed += 1
            return
        if outcome.status == "quarantined":
            self.quarantined += 1
        else:
            self.skipped += 1
        code = outcome.reason if outcome.reason in PARSER_REASONS else "other"
        self.count_reason(code)
        detail = " · ".join(part for part in (outcome.reason, outcome.location) if part)
        if detail and detail not in self.reasons and len(self.reasons) < 8:
            self.reasons.append(detail)

    def note_ok(self) -> None:
        self.parsed += 1

    @property
    def partial(self) -> bool:
        return self.quarantined > 0 or self.skipped > 0


def quarantine(reason: object, location: str | None = None) -> RecordOutcome:
    return RecordOutcome(
        status="quarantined", reason=sanitize_reason(reason), location=location
    )


def skipped(reason: object, location: str | None = None) -> RecordOutcome:
    return RecordOutcome(
        status="skipped", reason=sanitize_reason(reason), location=location
    )


def ok() -> RecordOutcome:
    return RecordOutcome(status="ok")


def parse_jsonl_record(
    raw: bytes | str,
    *,
    line_number: int,
    location: str,
    health: SourceHealth,
) -> tuple[dict | None, RecordOutcome]:
    """Isolate one JSONL line: syntax errors quarantine, never abort.

    An invalid line without a newline is counted as quarantined and separately
    labelled as a possible unfinished tail. The next file change retries it.
    """
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    where = f"{location}:{line_number}"
    try:
        record = json.loads(text)
    except (ValueError, RecursionError) as exc:
        pending = isinstance(exc, json.JSONDecodeError) and not text.endswith("\n")
        health.note(quarantine("unfinished_tail" if pending else "invalid_json", where))
        return None, RecordOutcome(status="quarantined")
    if not isinstance(record, dict):
        health.note(quarantine("invalid_shape", where))
        return None, RecordOutcome(status="quarantined")
    health.note(ok())
    return record, ok()

