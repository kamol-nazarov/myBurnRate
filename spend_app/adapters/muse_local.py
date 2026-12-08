"""Muse Code local session-log ingest.

Files read (read-only):
  - ``~/.local/share/muse/sessions/YYYY/MM/DD/*.jsonl`` — append-only session
    event logs. Files are opened ``O_RDONLY``; only records carrying an
    explicit usage object are kept (see ``muse_records``).

Not stored:
  Prompts, responses, tool input/output, or attachments. Records without a
  usage object are other event kinds and are ignored without error.

Official vs observed:
  Observed local Muse Code session logs. The record schema is undocumented;
  a sample that carries no recognizable usage records does not verify. This
  module never reads ``~/.config/muse/auth.json``.
"""

from __future__ import annotations

from pathlib import Path

from spend_app.adapters.common import UsageRow, failed_result, public_error
from spend_app.adapters.local_common import read_jsonl_records
from spend_app.adapters.muse_records import PARSER_VERSION, reduce_records
from spend_app.pricing import PricingEngine

SOURCE = "muse_local"
_FILE_COUNTS = {}
_FILE_SIGNATURES: dict[str, tuple[int, int]] = {}


def clear_cache(db_path: Path | str | None = None) -> None:
    """Clear in-memory file signature/count caches without opening SQLite."""
    from spend_app.adapters import file_cache

    file_cache.evict_memory_caches(db_path, (_FILE_SIGNATURES, _FILE_COUNTS))


def reset_file_cache() -> None:
    from spend_app.adapters import file_cache

    file_cache.forget(SOURCE)
    clear_cache()


def parse_file_with_health(path: Path) -> tuple[dict, list[UsageRow], object]:
    from spend_app.source_health import SourceHealth

    health = SourceHealth()
    records = read_jsonl_records(path, "muse", health)
    parsed_lines = health.parsed
    rows, session = reduce_records(records, file_key=path.stem, health=health)
    # Accepted-observation accounting is separate from JSON line counts.
    health.parsed = parsed_lines
    return session, rows, health


def ingest(*, database_path: Path, pricing: PricingEngine, session_glob: str) -> dict:
    try:
        return _ingest(database_path=database_path, pricing=pricing, session_glob=session_glob)
    except Exception as exc:
        return failed_result(
            database_path=database_path, source=SOURCE, reason=public_error(exc)
        )


def _ingest(*, database_path: Path, pricing: PricingEngine, session_glob: str) -> dict:
    from spend_app.adapters import file_cache

    return file_cache.ingest_jsonl(
        database_path=database_path,
        pricing=pricing,
        source=SOURCE,
        tool_key="muse",
        issue_prefix="muse",
        parser_version=PARSER_VERSION,
        session_glob=session_glob,
        signatures=_FILE_SIGNATURES,
        counts=_FILE_COUNTS,
        parse_file=parse_file_with_health,
        track_duplicates=True,
    )
