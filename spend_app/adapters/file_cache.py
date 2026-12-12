"""Which source files a collector already read, remembered across restarts.

Transcript collectors skip a file whose signature (size, modified time, file
id, creation time and a head/tail hash) matches the one recorded when its rows
were saved. That record used to live only in memory, so every restart reread
every transcript (passes of 12 to 20 minutes) while the HUD waited. It is now
also kept in ``ingest_file_cache``, written in the same transaction as the
rows it describes, and loaded once per process.

``unchanged`` lets a pass skip a file from its directory entry alone: when
size, modified time, file id and creation time all match, the file is not
opened to hash its head and tail.
"""

from __future__ import annotations

from contextlib import nullcontext
import json
import threading
from pathlib import Path

from spend_app.db import connect
from spend_app.ingest_runner import usage_writes

TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ingest_file_cache (
    source TEXT NOT NULL,
    cache_key TEXT NOT NULL,
    signature TEXT NOT NULL,
    events INTEGER NOT NULL DEFAULT 0,
    quarantined INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (source, cache_key)
) WITHOUT ROWID;
"""
# A pass saves its rows in batches of about this many events, so a first read
# of a large history never holds the database's write lock for minutes.
BATCH_EVENTS = 5000

_LOADED: set[tuple[str, str]] = set()
_DATABASES: dict[str, set[str]] = {}
_LOCK = threading.Lock()


def _text(value) -> str:
    return json.dumps(list(value), separators=(",", ":"))


def warm(database_path, source: str, signatures: dict, counts: dict, quarantined: dict | None = None) -> None:
    """Load the persisted record for ``source`` into the collector's dicts, once per process."""
    from spend_app.connection_paths import _database_identity

    marker = (_database_identity(database_path), source)
    with _LOCK:
        if marker in _LOADED:
            return
        with connect(Path(database_path)) as connection:
            connection.executescript(TABLE_SQL)
            rows = connection.execute(
                "SELECT cache_key, signature, events, quarantined FROM ingest_file_cache WHERE source=?", (source,)
            ).fetchall()
        for row in rows:
            try:
                key = tuple(json.loads(row["cache_key"]))
                signature = tuple(json.loads(row["signature"]))
            except (ValueError, TypeError):
                continue
            if key[0] != marker[0]:
                continue  # recorded for this database under another path spelling
            signatures.setdefault(key, signature)
            counts.setdefault(key, int(row["events"] or 0))
            if quarantined is not None and row["quarantined"]:
                quarantined.setdefault(key, int(row["quarantined"]))
        _LOADED.add(marker)
        _DATABASES.setdefault(source, set()).add(str(database_path))


def ingest_jsonl(
    *,
    database_path: Path,
    pricing,
    source: str,
    tool_key: str,
    issue_prefix: str,
    parser_version: str,
    session_glob: str,
    signatures: dict,
    counts: dict,
    parse_file,
    batched: bool = False,
    resolve_parents: bool = False,
    use_reconcile: bool = False,
    prepare_calls=None,
    missing_session_issue: str | None = None,
    reject_session=None,
    track_duplicates: bool = False,
    codex_archives: bool = False,
    codex_append: bool = False,
    extra_result=None,
) -> dict:
    """Shared file-cache ingest loop for local JSONL transcript collectors."""
    from spend_app.adapters.common import persist_rows
    from spend_app.adapters.event_identity import reconcile
    from spend_app.connection_paths import APPROVED_ROOT, _resolve, adapter_files, cache_identity, file_signature, stat_path
    from spend_app.db import initialize, upsert_session
    from spend_app.timeutil import iso_utc as _iso

    initialize(database_path)
    warm(database_path, source, signatures, counts)
    reader = None
    if codex_append:
        from spend_app.adapters.codex_append import AppendReader

        reader = AppendReader(database_path, parse_file)
    parsed_files = parsed_events = confirmed_events = skipped_files = quarantined = duplicates_removed = 0
    issues: list[str] = []
    batch: dict[str, list] = {"usage_rows": [], "observations": [], "session_rows": [], "pending": [], "empty": []}
    results: list[dict] = []

    def flush() -> None:
        usage_rows, observations, session_rows = batch["usage_rows"], batch["observations"], batch["session_rows"]
        pending, empty = batch["pending"], batch["empty"]
        call_counts = {}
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
                    tool_key=tool_key,
                    project=session["project"],
                    started_at=session["started_at"],
                    ended_at=session["ended_at"],
                    model_key=session["model_key"],
                )
            save(connection, source, [*cacheable(), *((key, signature, 0, 0) for key, signature in empty)])
            if call_counts or (prepare_calls and quarantined):
                from spend_app.usage_coverage import remember_read
                remember_read(connection, source, **call_counts, readIssues=quarantined)

        def prepare(connection, rows):
            nonlocal duplicates_removed
            if prepare_calls is not None:
                merged = prepare_calls(observations, issues, connection, counts=call_counts)
                duplicates_removed += call_counts["merged"]
                return merged
            return reconcile(connection, observations, issues)

        results.append(persist_rows(
            database_path=database_path, pricing=pricing, source=source, usage_rows=usage_rows,
            prepare=prepare if observations else None, finalize=finalize, issues=issues,
        ))
        if reader is not None:
            reader.committed(issues)
        for cache_key, signature, count, _unusable in cacheable():
            signatures[cache_key] = signature
            counts[cache_key] = count

    paths_resolved = bool(APPROVED_ROOT.get())
    resolved_parents: dict[Path, Path] = {}
    unreadable: list[str] = []
    file_names = sorted(adapter_files(session_glob, unreadable=unreadable, codex_archives=codex_archives))
    # A folder the scan had to skip makes the pass partial, in every batch it saves.
    issues.extend(f"{issue_prefix}_folder_{kind}" for kind in unreadable)
    for file_name in file_names:
        path = Path(file_name)
        try:
            stat = stat_path(path)
        except OSError:
            continue
        if not resolve_parents:
            cache_key = cache_identity(database_path, path, parser_version)
        elif paths_resolved:
            cache_key = cache_identity(database_path, path, parser_version, resolved=True)
        else:
            parent = path.parent
            resolved_parent = resolved_parents.get(parent)
            if resolved_parent is None:
                resolved_parent = _resolve(parent, strict=False)
                resolved_parents[parent] = resolved_parent
            cache_key = cache_identity(database_path, resolved_parent / path.name, parser_version, resolved=True)
        cached = signatures.get(cache_key)
        try:
            signature = cached if unchanged(cached, stat) else file_signature(path, stat)
        except OSError:
            issues.append(f"{issue_prefix}_file_unavailable")
            continue
        if cached == signature:
            skipped_files += 1
            confirmed_events += counts.get(cache_key, 0)
            continue
        try:
            retained = 0
            if reader is not None:
                session, events, health, retained = reader.read(path, cache_key, signature)
            else:
                session, events, health = parse_file(path)
        except OSError as exc:
            from spend_app.adapters.codex_archives import ArchiveError

            issues.append(str(exc) if isinstance(exc, ArchiveError) else f"{issue_prefix}_file_unavailable")
            continue
        raw_usage_lines = health.parsed
        issues.extend(health.issues)
        quarantined += health.quarantined + health.skipped
        if health.partial:
            issues.append(f"{issue_prefix}_partial_source_metadata")
        if not session or (reject_session is not None and reject_session(session, issues)):
            if not session and missing_session_issue:
                issues.append(missing_session_issue)
            signatures[cache_key] = signature
            batch["empty"].append((cache_key, signature))
            continue
        parsed_files += 1
        if track_duplicates:
            duplicates_removed += max(0, raw_usage_lines - len(events))
        parsed_events += len(events)
        confirmed_events += retained
        latest_time = latest_model = None
        for item in events:
            if use_reconcile or prepare_calls is not None:
                batch["observations"].append(item)
                row = item.row
            else:
                row = item
            batch["usage_rows"].append(row)
            latest_time = row.occurred_at
            latest_model = row.model_key
        if latest_time and latest_model:
            batch["session_rows"].append({
                "session_id": session["id"],
                "project": session.get("project"),
                "started_at": _iso(session["started_at"]),
                "ended_at": _iso(latest_time),
                "model_key": latest_model,
            })
        batch["pending"].append((cache_key, signature, len(events) + retained, not (health.partial or health.quarantined or health.skipped)))
        if batched and len(batch["usage_rows"]) >= BATCH_EVENTS:
            flush()
    # Always once more: records this pass's run, sessions and remaining files.
    flush()
    result = merge_results(results)
    if reader is not None:
        result.update(filesResumed=reader.resumed, bytesDecoded=reader.decoded, prefixBytesVerified=reader.verified)
    result["files"] = parsed_files
    result["filesSkippedUnchanged"] = skipped_files
    result["quarantined"] = result.get("quarantined", 0) + quarantined
    result["eventsSeen"] = parsed_events + confirmed_events
    result["eventsAccepted"] = result.get("eventsAccepted", 0) + confirmed_events
    result["issues"] = sorted(set(issues))
    if track_duplicates:
        result["duplicatesRemoved"] = duplicates_removed
    if extra_result is not None:
        result.update(extra_result())
    return result


def unchanged(cached, stat) -> bool:
    """True when the directory entry alone proves the file is the one already read."""
    return (
        cached is not None
        and len(cached) >= 4
        and cached[0] == stat.st_size
        and cached[1] == stat.st_mtime_ns
        and cached[2] == getattr(stat, "st_ino", 0)
        and cached[3] == getattr(stat, "st_ctime_ns", 0)
    )


def save(connection, source: str, entries) -> None:
    """Record read files inside the transaction that saved their rows."""
    rows = [(source, _text(key), _text(signature), int(events or 0), int(unusable or 0))
            for key, signature, events, unusable in entries]
    if rows:
        connection.executemany(
            "INSERT OR REPLACE INTO ingest_file_cache(source, cache_key, signature, events, quarantined) "
            "VALUES(?,?,?,?,?)", rows)


def forget(source: str) -> None:
    """Drop the persisted record for ``source`` (a collector's cache reset)."""
    with _LOCK:
        _LOADED.difference_update({marker for marker in _LOADED if marker[1] == source})
        databases = _DATABASES.pop(source, set())
    for database in databases:
        try:
            with connect(Path(database)) as connection:
                connection.execute("DELETE FROM ingest_file_cache WHERE source=?", (source,))
        except Exception:
            continue


def evict_memory_caches(db_path: Path | str | None, mappings, *, lock: threading.Lock | None = None) -> None:
    """Clear adapter in-memory cache dicts for ``db_path`` (or all when None) without opening SQLite."""
    ctx = lock if lock is not None else nullcontext()
    if db_path is None:
        with ctx:
            for mapping in mappings:
                mapping.clear()
        return
    from spend_app.connection_paths import _database_identity

    db_id = _database_identity(db_path)
    with ctx:
        for mapping in mappings:
            for cache_key in list(mapping):
                if isinstance(cache_key, tuple) and cache_key and cache_key[0] == db_id:
                    mapping.pop(cache_key, None)


def clear_cache(db_path: Path | str | None = None) -> None:
    """Clear in-memory warm markers without opening SQLite (e.g. after DB recovery)."""
    if db_path is None:
        with _LOCK:
            _LOADED.clear()
            _DATABASES.clear()
        return
    from spend_app.connection_paths import _database_identity

    db_id = _database_identity(db_path)
    targets = {str(db_path)}
    try:
        targets.add(str(Path(db_path).resolve()))
    except OSError:
        pass
    with _LOCK:
        _LOADED.difference_update({marker for marker in _LOADED if marker[0] == db_id})
        for source, databases in list(_DATABASES.items()):
            remaining = {
                entry
                for entry in databases
                if entry not in targets and _database_identity(entry) != db_id
            }
            if remaining:
                _DATABASES[source] = remaining
            else:
                _DATABASES.pop(source, None)


def merge_results(results: list[dict]) -> dict:
    """Combine the results of a pass saved in several batches."""
    if len(results) == 1:
        return dict(results[0])
    merged: dict = {}
    order = {"success": 0, "partial": 1, "failed": 2}
    for result in results:
        for key, value in result.items():
            if key == "status":
                current = merged.get("status", "success")
                merged["status"] = value if order.get(value, 0) > order.get(current, 0) else current
            elif isinstance(value, bool) or not isinstance(value, (int, float, list)):
                merged.setdefault(key, value)
            elif isinstance(value, list):
                merged[key] = sorted(set(merged.get(key, [])) | set(value))
            else:
                merged[key] = merged.get(key, 0) + value
    if "usageRowsChanged" in merged:
        merged["usageRowsChanged"] = sum(map(usage_writes, results))
    return merged
