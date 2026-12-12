"""Codex Desktop local usage ingest.

Files read (read-only):
  - ``%USERPROFILE%\\.codex\\sessions\\**\\*.jsonl`` — ``token_count`` telemetry
  - Live cards (activity poll, not this ingest): ``state_5.sqlite`` and
    ``thread_history_1.sqlite``, opened with SQLite ``mode=ro`` +
    ``PRAGMA query_only=ON``

Official vs observed:
  Official local Codex session logs. JSONL fields are observed from Codex.
  Known originators are ingested. ``traycer-agents`` stays out so Traycer's
  own ledger is the authority for those sessions.

Not stored:
  Prompts, responses, tool calls, or full filesystem paths. Project is the
  directory name of ``cwd`` only. Persisted fields are tokens, model, session
  id, timestamps, and ``raw_id``.

Live-session rule:
  A thread is live only while a turn is ``inprogress``/``running``,
  ``completed_at`` is NULL, the thread is not archived, and ``updated_at`` is
  within 6 hours. An idle Codex window is not live.
"""

from __future__ import annotations

from pathlib import Path

from spend_app.adapters.common import failed_result, public_error
from spend_app.adapters.event_identity import Observation
from spend_app.adapters.local_common import iter_jsonl_records
from spend_app.pricing import PricingEngine
from spend_app.source_health import SourceHealth


SOURCE = "codex_local"
from spend_app.adapters.codex_records import ORIGINATORS, PARSER_VERSION
SUPPORTED_ORIGINATORS = set(ORIGINATORS)
_FILE_COUNTS = {}
_FILE_SIGNATURES: dict[str, tuple[int, int]] = {}


def clear_cache(db_path: Path | str | None = None) -> None:
    """Clear in-memory file signature/count caches without opening SQLite."""
    from spend_app.adapters import codex_append, file_cache

    codex_append.clear(db_path)
    file_cache.evict_memory_caches(db_path, (_FILE_SIGNATURES, _FILE_COUNTS))


def reset_file_cache() -> None:
    from spend_app.adapters import file_cache

    clear_cache()
    file_cache.forget(SOURCE)


def parse_file(path: Path) -> tuple[dict, list[Observation]]:
    session, events, _health = parse_file_with_health(path)
    return session, events


def parse_file_with_health(path: Path) -> tuple[dict, list[Observation], SourceHealth]:
    from spend_app.adapters.codex_records import reduce_records
    health = SourceHealth()
    if path.name.lower().endswith(".jsonl.zst"):
        from spend_app.adapters.codex_archives import records as archived_records

        records = archived_records(path, health)
        fallback = path.with_suffix("").stem
    else:
        records = iter_jsonl_records(path, "codex", health)
        fallback = path.stem
    session, observations = reduce_records(records, health, fallback)
    return session, observations, health


_DEFAULT_PARSE = parse_file_with_health


def ingest(
    *,
    database_path: Path,
    pricing: PricingEngine,
    session_glob: str,
) -> dict:
    try:
        return _ingest(database_path=database_path, pricing=pricing, session_glob=session_glob)
    except Exception as exc:
        # A crash must be visible per source (A03): record a failed run
        # instead of letting the exception escape without a health record.
        return failed_result(
            database_path=database_path, source=SOURCE, reason=public_error(exc)
        )


def _ingest(*, database_path: Path, pricing: PricingEngine, session_glob: str) -> dict:
    from spend_app.adapters import file_cache

    skipped_originator = 0
    originator_files: dict[str, int] = {}

    def reject_session(session: dict, issues: list[str]) -> bool:
        nonlocal skipped_originator
        if session.get("supported_origin", session.get("originator") in SUPPORTED_ORIGINATORS):
            return False
        skipped_originator += 1
        issues.append("codex_unsupported_originator")
        originator_files["unsupported_originator"] = originator_files.get("unsupported_originator", 0) + 1
        return True

    return file_cache.ingest_jsonl(
        database_path=database_path,
        pricing=pricing,
        source=SOURCE,
        tool_key="codex",
        issue_prefix="codex",
        parser_version=PARSER_VERSION,
        session_glob=session_glob,
        signatures=_FILE_SIGNATURES,
        counts=_FILE_COUNTS,
        parse_file=parse_file_with_health,
        codex_archives=True,
        codex_append=parse_file_with_health is _DEFAULT_PARSE,
        batched=True,
        resolve_parents=True,
        use_reconcile=True,
        missing_session_issue="codex_session_metadata_missing",
        reject_session=reject_session,
        extra_result=lambda: {
            "filesSkippedOriginator": skipped_originator,
            "filesByOriginator": originator_files,
            "unsupportedOriginators": sorted(key for key in originator_files if key not in SUPPORTED_ORIGINATORS),
        },
    )
