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

from datetime import datetime
from pathlib import Path

from spend_app.adapters.common import failed_result, persist_rows, public_error
from spend_app.adapters.event_identity import Observation
from spend_app.adapters.local_common import read_jsonl_records
from spend_app.connection_paths import APPROVED_ROOT, _resolve, adapter_files
from spend_app.db import initialize, upsert_session
from spend_app.pricing import PricingEngine
from spend_app.source_health import SourceHealth
from spend_app.timeutil import iso_utc as _iso


SOURCE = "codex_local"
from spend_app.adapters.codex_records import ORIGINATORS, PARSER_VERSION
SUPPORTED_ORIGINATORS = set(ORIGINATORS)
_FILE_COUNTS = {}
_FILE_SIGNATURES: dict[str, tuple[int, int]] = {}


def clear_cache(db_path: Path | str | None = None) -> None:
    """Clear in-memory file signature/count caches without opening SQLite."""
    from spend_app.adapters import file_cache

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
    records = read_jsonl_records(path, "codex", health)
    session, observations = reduce_records(records, health, path.stem)
    return session, observations, health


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
    from spend_app.adapters.event_identity import reconcile
    from spend_app.connection_paths import cache_identity, file_signature, stat_path

    initialize(database_path)
    file_cache.warm(database_path, SOURCE, _FILE_SIGNATURES, _FILE_COUNTS)
    parsed_files = 0
    parsed_events = 0
    confirmed_events = 0
    issues = []
    skipped_files = 0
    skipped_originator = 0
    quarantined = 0
    originator_files: dict[str, int] = {}
    batch: dict[str, list] = {"usage_rows": [], "observations": [], "session_rows": [], "pending": [], "empty": []}
    results: list[dict] = []

    def flush() -> None:
        usage_rows, observations, session_rows = batch["usage_rows"], batch["observations"], batch["session_rows"]
        pending, empty = batch["pending"], batch["empty"]
        for name in batch:
            batch[name] = []

        def cacheable():
            # A file with unusable records is cached only when the pass had no
            # issue at all; reconcile's issues are known by the time this runs.
            return [(key, signature, count, 0) for key, signature, count, file_clean in pending if not issues or file_clean]

        def finalize(connection):
            for session in session_rows:
                upsert_session(
                    connection,
                    session_id=session["session_id"],
                    tool_key="codex",
                    project=session["project"],
                    started_at=session["started_at"],
                    ended_at=session["ended_at"],
                    model_key=session["model_key"],
                )
            file_cache.save(connection, SOURCE, [*cacheable(), *((key, signature, 0, 0) for key, signature in empty)])

        results.append(persist_rows(
            database_path=database_path, pricing=pricing, source=SOURCE, usage_rows=usage_rows,
            prepare=(lambda connection, rows: reconcile(connection, observations, issues)) if observations else None,
            finalize=finalize, issues=issues))
        for cache_key, signature, count, _unusable in cacheable():
            _FILE_SIGNATURES[cache_key] = signature
            _FILE_COUNTS[cache_key] = count

    paths_resolved = bool(APPROVED_ROOT.get())
    resolved_parents: dict[Path, Path] = {}
    unreadable: list[str] = []
    file_names = sorted(adapter_files(session_glob, unreadable=unreadable))
    # A folder the scan had to skip makes the pass partial, in every batch it saves.
    issues.extend(f"codex_folder_{kind}" for kind in unreadable)
    for file_name in file_names:
        path = Path(file_name)
        try:
            stat = stat_path(path)
        except OSError:
            continue
        if paths_resolved:
            key_path = path
        else:
            parent = path.parent
            resolved_parent = resolved_parents.get(parent)
            if resolved_parent is None:
                resolved_parent = _resolve(parent, strict=False)
                resolved_parents[parent] = resolved_parent
            key_path = resolved_parent / path.name
        cache_key = cache_identity(database_path, key_path, PARSER_VERSION, resolved=True)
        cached = _FILE_SIGNATURES.get(cache_key)
        try:
            signature = cached if file_cache.unchanged(cached, stat) else file_signature(path, stat)
        except OSError:
            issues.append("codex_file_unavailable")
            continue
        if cached == signature:
            skipped_files += 1
            confirmed_events += _FILE_COUNTS.get(cache_key, 0)
            continue
        try:
            session, events, health = parse_file_with_health(path)
        except OSError:
            issues.append("codex_file_unavailable")
            continue
        quarantined += health.quarantined + health.skipped
        if health.partial:
            issues.append("codex_partial_source_metadata")
        if not session:
            issues.append("codex_session_metadata_missing")
            _FILE_SIGNATURES[cache_key] = signature
            batch["empty"].append((cache_key, signature))
            continue
        if not session.get("supported_origin", session.get("originator") in SUPPORTED_ORIGINATORS):
            skipped_originator += 1
            issues.append("codex_unsupported_originator")
            key = "unsupported_originator"
            originator_files[key] = originator_files.get(key, 0) + 1
            _FILE_SIGNATURES[cache_key] = signature
            batch["empty"].append((cache_key, signature))
            continue
        parsed_files += 1
        parsed_events += len(events)
        latest_time: datetime | None = None
        latest_model: str | None = None
        for obs in events:
            batch["observations"].append(obs)
            batch["usage_rows"].append(obs.row)
            latest_time = obs.row.occurred_at
            latest_model = obs.row.model_key
        if latest_time and latest_model:
            batch["session_rows"].append(
                {
                    "session_id": session["id"],
                    "project": session.get("project"),
                    "started_at": _iso(session["started_at"]),
                    "ended_at": _iso(latest_time),
                    "model_key": latest_model,
                }
            )
        batch["pending"].append((cache_key, signature, len(events), not (health.partial or health.quarantined or health.skipped)))
        if len(batch["usage_rows"]) >= file_cache.BATCH_EVENTS:
            flush()
    # Always once more: records this pass's run, sessions and remaining files.
    flush()
    result = file_cache.merge_results(results)
    result["files"] = parsed_files
    result["filesSkippedUnchanged"] = skipped_files
    result["filesSkippedOriginator"] = skipped_originator
    result["filesByOriginator"] = originator_files
    result["unsupportedOriginators"] = sorted(
        key for key in originator_files if key not in SUPPORTED_ORIGINATORS
    )
    result["quarantined"] = result.get("quarantined", 0) + quarantined
    result["eventsSeen"] = parsed_events + confirmed_events
    result["eventsAccepted"] = result.get("eventsAccepted", 0) + confirmed_events
    result["issues"] = sorted(set(issues))
    return result
