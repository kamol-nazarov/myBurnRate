"""Claude Code local transcript ingest.

Files read (read-only):
  - ``%USERPROFILE%\\.claude\\projects\\**\\*.jsonl`` — assistant ``usage``
    envelopes. JSONL is opened ``O_RDONLY``.
  - Live cards (activity poll, not this ingest): tail (~1 MiB) of those same
    project JSONL files.

Official vs observed:
  Official local Claude Code transcripts. Usage fields (including 5m/1h cache
  writes) are taken from the ``message.usage`` object. This module does not
  implement Claude OAuth refresh or write ``~/.claude/.credentials.json``.

Not stored:
  Prompts, responses, tool input/output, or attachments. Full JSONL lines are
  parsed in memory for usage extraction only. Project is the directory name of
  ``cwd`` (else the parent folder name).

Live-session rule:
  Live only while the trailing turn is non-terminal. A user event without a
  later assistant ``stop_reason`` in ``{end_turn, stop_sequence, max_tokens,
  refusal}`` counts as in-flight. An idle editor with no in-progress turn is
  not live. Message text is not stored.
"""

from __future__ import annotations

from collections import Counter, OrderedDict
import hashlib
import os
import stat as _stat_module
import threading
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from spend_app.adapters.common import failed_result, persist_rows, public_error, stable_id
from spend_app.adapters.event_identity import Observation
from spend_app.adapters.local_common import open_binary_read_only, read_jsonl_records
from spend_app.connection_paths import (
    APPROVED_REVISION,
    APPROVED_ROOT,
    _entry_kind,
    _extended_path,
    _long_path_error,
    _open_scandir,
    _plain_path,
    adapter_files,
    is_junction,
)
from spend_app.db import initialize, upsert_session
from spend_app.pricing import PricingEngine
from spend_app.source_health import SourceHealth, parse_jsonl_record
from spend_app.timeutil import iso_utc as _iso, parse_utc


SOURCE = "claude_local"
from spend_app.adapters.claude_records import PARSER_VERSION
_CACHE_LOCK = threading.Lock()
_FILE_COUNTS = {}
_FILE_SIGNATURES: dict[str, tuple[int, int]] = {}
# Quarantined-record count of a cached file whose content has permanently
# unusable records (older revisions, conflicting cache durations). Re-reading
# identical bytes cannot change that, so the file is cached like a clean one.
# The count is replayed for the source's standing tally, never as this pass's
# issue: only a file that gained unusable records makes a pass partial.
_FILE_QUARANTINED: dict = {}
# Bounded in-memory tail state for large active append-only transcripts (>= 256 KiB).
# Lets a 15-second pass read and reconcile only newly appended turns instead of
# re-parsing 100–300 MB files from byte 0.
_TAIL_MIN_BYTES = 256 * 1024
_TAIL_MAX_ENTRIES = 12
_TAIL_MAX_OBS_PER_FILE = 512
_TAIL_STATE: OrderedDict[tuple, dict] = OrderedDict()
# Folders the scan never enters. A name is matched bare, at any depth, so it may
# only be listed if it can appear nowhere on the path of a transcript:
#   <project>/<session>.jsonl
#   <project>/<session>/subagents/agent-*.jsonl
#   <project>/<session>/subagents/workflows/<run>/agent-*.jsonl
# ``workflows`` was listed in 0.6.20 and hid every workflow sub-agent's usage.
_CLAUDE_SKIP_DIRS = frozenset(
    {
        # Inside the projects tree: saved tool output, and a project's memory notes.
        "tool-results",
        "memory",
        # Siblings of ``projects`` in the Claude folder, for a scan that starts there.
        "session-env",
        "todos",
        "file-history",
        "debug",
        "shell-snapshots",
        "paste-cache",
        "cache",
    }
)


def _is_workflow_journal(path: Path) -> bool:
    """``<session>/subagents/workflows/<run>/journal.jsonl``: the run's own log, not a transcript."""
    run = path.parent
    return path.name == "journal.jsonl" and run.parent.name == "workflows" and run.parent.parent.name == "subagents"


# A cached folder listing is trusted only while its marker is unchanged, and
# never longer than this: on volumes or sync clients whose directory mtime
# does not move reliably, a created file can be missed only until this relist.
_SCAN_FULL_RELIST_SECONDS = 300.0
# A folder whose mtime is this close to the listing time can still gain an
# entry with the same mtime tick; it is listed once more on the next pass.
_SCAN_HOT_NS = 2_000_000_000
_SCAN_LOCK = threading.Lock()
# Per (glob, database, skip set) state: a directory listing cache and the
# path -> ingest_file_cache key map that lets an unchanged pass skip the
# per-file path resolution. Only this process holds it; nothing is persisted.
_SCAN_BUCKETS: dict[tuple, dict] = {}


def _scan_pattern(session_glob) -> tuple[str, str] | None:
    """``(base directory, file suffix)`` for the ``<base>/**/*<suffix>`` globs Claude uses."""
    text = str(session_glob).replace("\\", "/")
    marker = text.rfind("/**/")
    if marker <= 0 or not os.path.isabs(text[:marker]):
        return None
    tail = text[marker + 4 :]
    if not tail.startswith("*") or any(ch in tail[1:] for ch in "*?["):
        return None
    suffix = tail[1:]
    if not suffix or "/" in suffix:
        return None
    return os.fspath(Path(text[:marker])), suffix


def _scan_bucket(database_path, session_glob, lanes, session_id_fn) -> dict:
    """This pass's directory cache and key index, rebuilt when lanes or the root change."""
    from spend_app.connection_paths import _database_identity

    db_id = _database_identity(database_path)
    revision = APPROVED_REVISION.get()
    key = (str(session_glob), db_id, frozenset(_CLAUDE_SKIP_DIRS), bool(APPROVED_ROOT.get()), PARSER_VERSION)
    with _SCAN_LOCK:
        bucket = _SCAN_BUCKETS.get(key)
        if bucket is None:
            bucket = {
                "db_id": db_id,
                "lanes": dict(lanes),
                "revision": revision,
                "session_id_for_path": session_id_fn,
                "dirs": {},
                "index": {},
            }
            _SCAN_BUCKETS[key] = bucket
            return bucket
        if bucket["revision"] != revision:
            bucket["revision"] = revision
            bucket["index"] = {}
        if bucket["lanes"] != lanes or bucket["session_id_for_path"] is not session_id_fn:
            # A file can move lanes: its cache key (and rows) must be rebuilt.
            bucket["lanes"] = dict(lanes)
            bucket["session_id_for_path"] = session_id_fn
            bucket["index"] = {}
    return bucket


def _scan_file_stat(name: str):
    """A fresh stat of ``name``, with the same long-path retry as ``connection_paths.stat_path``.

    Never use the size or mtime of a directory entry: on Windows both can lag
    while another process holds the file open, even after it appended.
    """
    try:
        return os.stat(name)
    except OSError as exc:
        if not _long_path_error(exc, name):
            raise
        return os.stat(_extended_path(name))


def _directory_marker(directory: str, *, root: bool):
    """Identity of a directory, or None when it is a link/reparse point to skip."""
    try:
        info = os.lstat(directory)
    except OSError as exc:
        if not _long_path_error(exc, directory):
            raise
        info = os.lstat(_extended_path(directory))
    attrs = getattr(info, "st_file_attributes", None)
    if not root:
        if attrs is not None:
            if attrs & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
                return None
        elif os.name == "nt" and is_junction(directory):
            return None
        if os.name != "nt" and _stat_module.S_ISLNK(info.st_mode):
            return None
    return (info.st_mtime_ns, getattr(info, "st_ino", 0), getattr(info, "st_ctime_ns", 0), info.st_size)


def _list_scan_dir(directory: str, suffix: str):
    """Child (kind, path) pairs of ``directory``, or None when it cannot be listed."""
    children = []
    try:
        with _open_scandir(directory) as entries:
            for entry in entries:
                try:
                    kind = _entry_kind(entry)
                except OSError:
                    continue
                if kind == "dir":
                    if entry.name not in _CLAUDE_SKIP_DIRS:
                        children.append(("d", _plain_path(entry.path)))
                elif kind == "file" and entry.name.endswith(suffix):
                    children.append(("f", _plain_path(entry.path)))
    except OSError:
        return None
    return children


def _scan_hot(mtime_ns: int, now_ns: int) -> bool:
    """True when a folder changed close enough to list it once more on the next pass."""
    return abs(now_ns - mtime_ns) < _SCAN_HOT_NS


def _walk_scan_dirs(bucket: dict, base: str, suffix: str) -> list[str]:
    """Every transcript under ``base``, reusing folder listings that provably did not change."""
    directories = bucket["dirs"]
    stack = [base]
    seen: set[str] = set()
    found: list[str] = []
    while stack:
        directory = stack.pop()
        if directory in seen:
            continue
        seen.add(directory)
        try:
            marker = _directory_marker(directory, root=directory == base)
        except OSError:
            directories.pop(directory, None)
            continue
        now = time.monotonic()
        cached = directories.get(directory) if marker is not None else None
        if (
            cached is None
            or cached[0] != marker
            or cached[2]
            or now - cached[3] >= _SCAN_FULL_RELIST_SECONDS
        ):
            children = _list_scan_dir(directory, suffix) if marker is not None else None
            if children is None:
                directories.pop(directory, None)
                continue
            hot = _scan_hot(marker[0], time.time_ns())
            cached = (marker, children, hot, now)
            directories[directory] = cached
        for kind, child in cached[1]:
            if kind == "d":
                stack.append(child)
            else:
                found.append(child)
    return found


def _scan_files(database_path, session_glob, lanes, session_id_fn, unreadable: list[str]):
    """``(path, fresh stat)`` for every transcript this pass can read, plus its scan bucket."""
    bucket = _scan_bucket(database_path, session_glob, lanes, session_id_fn)
    pattern = _scan_pattern(session_glob)
    if pattern is None or APPROVED_ROOT.get():
        names = sorted(adapter_files(session_glob, skip_dirs=_CLAUDE_SKIP_DIRS, unreadable=unreadable))
    else:
        names = sorted(_walk_scan_dirs(bucket, *pattern))
    scanned = []
    for name in names:
        try:
            scanned.append((name, _scan_file_stat(name)))
        except OSError:
            continue
    return scanned, bucket


def _drop_scan_buckets(db_path: Path | str | None = None) -> None:
    """Forget scan state for one database, or every database when ``db_path`` is None."""
    from spend_app.connection_paths import _database_identity

    with _SCAN_LOCK:
        if db_path is None:
            _SCAN_BUCKETS.clear()
            return
        db_id = _database_identity(db_path)
        for key in [key for key, bucket in _SCAN_BUCKETS.items() if bucket["db_id"] == db_id]:
            _SCAN_BUCKETS.pop(key, None)


def clear_cache(db_path: Path | str | None = None) -> None:
    """Clear in-memory file signature, count, quarantine, tail and scan caches without opening SQLite."""
    from spend_app.adapters import file_cache

    file_cache.evict_memory_caches(
        db_path, (_FILE_SIGNATURES, _FILE_COUNTS, _FILE_QUARANTINED, _TAIL_STATE), lock=_CACHE_LOCK
    )
    _drop_scan_buckets(db_path)


def reset_file_cache() -> None:
    from spend_app.adapters import file_cache

    clear_cache()
    file_cache.forget(SOURCE)


def parse_file(path: Path) -> tuple[dict, list[Observation]]:
    session, events, _health = parse_file_with_health(path)
    return session, events


def parse_file_with_health(path: Path) -> tuple[dict, list[Observation], SourceHealth]:
    from spend_app.adapters.claude_records import reduce_records
    health = SourceHealth()
    records = read_jsonl_records(path, "claude", health)
    parsed_lines = health.parsed
    session, observations = reduce_records(records, health, path.stem)
    # The reducer's accepted-observation accounting is separate from JSON lines.
    health.parsed = parsed_lines
    return session, observations, health


_DEFAULT_PARSE_FILE_WITH_HEALTH = parse_file_with_health


def _note_standing(connection, files: dict) -> None:
    """Record this source's standing quarantine tally for diagnostics.

    ``files`` holds the files this pass saw whose records it could not read,
    with their counts, so a transcript that disappears stops being counted and
    nothing here needs a scan of history. 25 files with 7,110 unreadable lines
    are one small ``app_meta`` row, not a status.
    """
    from spend_app import ingest_standing

    ingest_standing.note(
        connection,
        SOURCE,
        ingest_standing.QUARANTINED_LINES,
        sum(files.values()),
        files=len(files),
    )


def _build_tail_state(
    *,
    ino: int,
    ctime_ns: int,
    offset: int,
    prefix_hash: str,
    line_number: int,
    session: dict,
    observations: dict,
    known_scope: dict,
    unusable: int,
    partial: bool,
    parsed_lines: int,
    latest_time: datetime | None,
    retired_events: int = 0,
) -> dict:
    # Bound retained observations/scope per active transcript so 500 MB sessions
    # (20,000+ turns) don't pin ~80 MB in RAM. Any older turn that somehow sees
    # a late revision still merges against its persisted usage_keys record.
    if len(observations) > _TAIL_MAX_OBS_PER_FILE:
        excess = len(observations) - _TAIL_MAX_OBS_PER_FILE
        retired_events += excess
        keys_to_drop = list(observations.keys())[:excess]
        for k in keys_to_drop:
            observations.pop(k, None)
    if len(known_scope) > _TAIL_MAX_OBS_PER_FILE:
        excess_scope = len(known_scope) - _TAIL_MAX_OBS_PER_FILE
        for k in list(known_scope.keys())[:excess_scope]:
            known_scope.pop(k, None)
    return {
        "ino": ino,
        "ctime_ns": ctime_ns,
        "offset": offset,
        "prefix_hash": prefix_hash,
        "line_number": line_number,
        "session": session,
        "observations": observations,
        "known_scope": known_scope,
        "unusable": unusable,
        "partial": partial,
        "parsed_lines": parsed_lines,
        "latest_time": latest_time,
        "retired_events": retired_events,
    }


def _stream_jsonl_into(raw_handle, stem: str, health: SourceHealth, tail: dict | None = None) -> SimpleNamespace:
    from spend_app.adapters.claude_records import reduce_records_into

    observations = dict(tail["observations"]) if tail is not None else {}
    known_scope = dict(tail["known_scope"]) if tail is not None else {}
    session = dict(tail["session"]) if tail is not None else {}
    offset = tail["offset"] if tail is not None else 0
    line_num = tail["line_number"] if tail is not None else 0
    prefix_buf = None if tail is not None else bytearray()
    touched: set[str] | None = set() if tail is not None else None
    parsed_lines = 0
    last_ended_nl = True
    saw_bytes = False
    for raw_line in raw_handle:
        saw_bytes = True
        if prefix_buf is not None and len(prefix_buf) < 4096:
            prefix_buf.extend(raw_line[: 4096 - len(prefix_buf)])
        offset += len(raw_line)
        last_ended_nl = raw_line.endswith(b"\n")
        line_num += 1
        record, _ = parse_jsonl_record(
            raw_line.decode("utf-8", errors="replace"),
            line_number=line_num,
            location="claude",
            health=health,
        )
        if record is not None:
            parsed_lines += 1
            keys = reduce_records_into(
                (record,),
                health,
                stem,
                observations=observations,
                known_scope=known_scope,
                session=session,
            )
            if touched is not None:
                touched.update(keys)
    return SimpleNamespace(
        observations=observations,
        known_scope=known_scope,
        session=session,
        offset=offset,
        line_num=line_num,
        parsed_lines=parsed_lines,
        last_ended_nl=last_ended_nl,
        saw_bytes=saw_bytes,
        prefix_buf=prefix_buf,
        touched=touched,
    )


def _parse_for_ingest(path: Path, stat, tail: dict | None, *, reasons=None) -> tuple[dict, list[Observation], int, int, bool, int, dict | None]:
    """Parse a transcript, reading only newly appended bytes when safe.

    Returns ``(session, changed_events, total_events, total_unusable, is_partial, raw_usage_lines, next_tail)``.
    """
    # Respect tests that monkeypatch parse_file_with_health, and keep small files
    # on the simple path so we never retain tail state for tiny transcripts.
    if parse_file_with_health is not _DEFAULT_PARSE_FILE_WITH_HEALTH or (
        tail is None and stat.st_size < _TAIL_MIN_BYTES
    ):
        session, events, health = parse_file_with_health(path)
        unusable = health.quarantined + health.skipped
        if reasons is not None:
            reasons.update(health.reason_counts)
        return session, events, len(events), unusable, health.partial, health.parsed, None

    ino = getattr(stat, "st_ino", 0)
    ctime_ns = getattr(stat, "st_ctime_ns", 0)

    # Incremental tail fast path: file grew in place with matching identity and prefix.
    if (
        tail is not None
        and stat.st_size > tail["offset"]
        and ino == tail["ino"]
        and ctime_ns == tail["ctime_ns"]
    ):
        try:
            with open_binary_read_only(path) as raw_handle:
                first = raw_handle.read(4096)
                if hashlib.blake2b(first, digest_size=16).hexdigest() == tail["prefix_hash"]:
                    raw_handle.seek(tail["offset"])
                    delta_health = SourceHealth()
                    stream = _stream_jsonl_into(raw_handle, path.stem, delta_health, tail)
                    if stream.saw_bytes and stream.last_ended_nl:
                        delta_health.parsed = stream.parsed_lines
                        changed_events = [stream.observations[k] for k in stream.touched]
                        latest_time = tail["latest_time"]
                        for ev in changed_events:
                            if latest_time is None or ev.occurred_at > latest_time:
                                latest_time = ev.occurred_at
                        total_unusable = tail["unusable"] + delta_health.quarantined + delta_health.skipped
                        total_partial = tail["partial"] or delta_health.partial
                        total_parsed_lines = tail["parsed_lines"] + stream.parsed_lines
                        retired_events = int(tail.get("retired_events", 0))
                        total_events = retired_events + len(stream.observations)
                        next_tail = _build_tail_state(
                            ino=ino,
                            ctime_ns=ctime_ns,
                            offset=stream.offset,
                            prefix_hash=tail["prefix_hash"],
                            line_number=stream.line_num,
                            session=stream.session,
                            observations=stream.observations,
                            known_scope=stream.known_scope,
                            unusable=total_unusable,
                            partial=total_partial,
                            parsed_lines=total_parsed_lines,
                            latest_time=latest_time,
                            retired_events=retired_events,
                        )
                        if reasons is not None:
                            reasons.update(tail.get("reason_counts", {}))
                            reasons.update(delta_health.reason_counts)
                            next_tail["reason_counts"] = dict(reasons)
                        return (
                            stream.session,
                            changed_events,
                            total_events,
                            total_unusable,
                            total_partial,
                            stream.parsed_lines,
                            next_tail,
                        )
        except OSError:
            raise
        except Exception:
            pass

    # Full parse path: stream one JSONL record at a time into the reducer so
    # 100–600 MB transcripts never accumulate full prompt/tool dicts in RAM.
    health = SourceHealth()
    with open_binary_read_only(path) as raw_handle:
        stream = _stream_jsonl_into(raw_handle, path.stem, health)
    health.parsed = stream.parsed_lines
    events = list(stream.observations.values())
    unusable = health.quarantined + health.skipped
    latest_time = max((ev.occurred_at for ev in events), default=None)
    next_tail = (
        _build_tail_state(
            ino=ino,
            ctime_ns=ctime_ns,
            offset=stream.offset,
            prefix_hash=hashlib.blake2b(bytes(stream.prefix_buf), digest_size=16).hexdigest(),
            line_number=stream.line_num,
            session=stream.session,
            observations=stream.observations,
            known_scope=stream.known_scope,
            unusable=unusable,
            partial=health.partial,
            parsed_lines=stream.parsed_lines,
            latest_time=latest_time,
        )
        if stream.offset >= _TAIL_MIN_BYTES and stream.last_ended_nl
        else None
    )
    if reasons is not None:
        reasons.update(health.reason_counts)
        if next_tail is not None:
            next_tail["reason_counts"] = dict(reasons)
    return stream.session, events, len(events), unusable, health.partial, stream.parsed_lines, next_tail


def ingest(*, database_path: Path, pricing: PricingEngine, session_glob: str) -> dict:
    try:
        return _ingest(database_path=database_path, pricing=pricing, session_glob=session_glob)
    except Exception as exc:
        return failed_result(
            database_path=database_path, source=SOURCE, reason=public_error(exc)
        )


def _ingest(*, database_path: Path, pricing: PricingEngine, session_glob: str) -> dict:
    from spend_app.adapters import file_cache
    from spend_app.adapters.event_identity import reconcile
    from spend_app.adapters.usage_repair import read_meta, write_meta
    from spend_app.claude_session_lanes import PRIMARY_KEY, remember, session_id_for_path, session_lanes
    from spend_app.connection_paths import cache_identity, file_signature
    from spend_app.db import TOOL_KEY_OVERRIDES

    initialize(database_path)
    # The default run splits sessions that ran under another account's lane out of
    # ~/.claude/projects; a profile run reads its own folder and keeps its override.
    lanes = {} if TOOL_KEY_OVERRIDES.get() else session_lanes(database_path)
    warm_signatures: dict = {}
    warm_counts: dict = {}
    warm_quarantined: dict = {}
    file_cache.warm(database_path, SOURCE, warm_signatures, warm_counts, warm_quarantined)
    if warm_signatures or warm_counts or warm_quarantined:
        with _CACHE_LOCK:
            for k, v in warm_signatures.items():
                _FILE_SIGNATURES.setdefault(k, v)
            for k, v in warm_counts.items():
                _FILE_COUNTS.setdefault(k, v)
            for k, v in warm_quarantined.items():
                _FILE_QUARANTINED.setdefault(k, v)
    parsed_files = 0
    parsed_events = 0
    confirmed_events = 0
    issues = []
    duplicates_removed = 0
    skipped_files = 0
    quarantined = 0
    # Files this pass saw with records it could never read, for the standing
    # tally in diagnostics. Only the default lane writes it: profile runs read
    # other accounts' folders and would replace the main store's count.
    standing: dict = {}
    reason_updates: dict = {}
    write_standing = not TOOL_KEY_OVERRIDES.get()
    batch: dict[str, list] = {"usage_rows": [], "observations": [], "session_rows": [], "pending": [], "tails": []}
    attributed: dict[str, str] = {}
    results: list[dict] = []

    def flush(final: bool = False) -> None:
        usage_rows, observations, session_rows = batch["usage_rows"], batch["observations"], batch["session_rows"]
        pending, tails = batch["pending"], batch["tails"]
        moved = dict(attributed)
        attributed.clear()
        for name in batch:
            batch[name] = []

        models = {}

        def prepare(connection, _rows):
            return reconcile(connection, observations, issues, claude_models=models)

        def finalize(connection):
            for session in session_rows:
                sid = session["session_id"]
                model_key = "unknown"
                key = "usage.identity.v1:" + stable_id(SOURCE, "session-model", sid)
                stored = read_meta(connection, key, None)
                if stored:
                    old_rank = tuple(stored[0])
                    model_key = stored[1]
                else:
                    old_rank = (0, 0)
                    old_session = connection.execute(
                        "SELECT model_key, ended_at FROM sessions WHERE session_id=?", (sid,)
                    ).fetchone()
                    if old_session and old_session["model_key"] != "unknown":
                        old_time = parse_utc(old_session["ended_at"] or "")
                        old_rank = (old_time.timestamp(), 0) if old_time is not None else old_rank
                        model_key = old_session["model_key"]
                candidate = models.get(sid)
                if candidate and candidate[0] >= old_rank:
                    model_key = candidate[1]
                    ranked_model = [list(candidate[0]), model_key]
                    if ranked_model != stored:
                        write_meta(connection, key, ranked_model)
                upsert_session(
                    connection,
                    session_id=sid,
                    tool_key=session["tool_key"],
                    project=session["project"],
                    started_at=session["started_at"],
                    ended_at=session["ended_at"],
                    model_key=model_key,
                )
            remember(connection, moved)
            file_cache.save(connection, SOURCE, pending)
            if write_standing and final:
                # Only the pass's last flush knows every file it saw: a
                # mid-batch flush would record a partial count (or zero) and
                # restart the standing fact's first-seen time.
                _note_standing(connection, standing)
                from spend_app.usage_coverage import update_claude_reasons

                update_claude_reasons(connection, standing, reason_updates)

        results.append(persist_rows(
            database_path=database_path, pricing=pricing, source=SOURCE, usage_rows=usage_rows,
            prepare=prepare if observations else None,
            finalize=finalize, issues=issues))
        # The rows were persisted (a failure raises before this point), so every
        # parsed file is cached: an unchanged signature means identical bytes and
        # an identical parse, whatever records it had to quarantine.
        with _CACHE_LOCK:
            for cache_key, signature, count, unusable in pending:
                _FILE_SIGNATURES[cache_key] = signature
                _FILE_COUNTS[cache_key] = count
                if unusable:
                    _FILE_QUARANTINED[cache_key] = unusable
                else:
                    _FILE_QUARANTINED.pop(cache_key, None)
            for cache_key, next_tail in tails:
                if next_tail is None:
                    _TAIL_STATE.pop(cache_key, None)
                else:
                    _TAIL_STATE[cache_key] = next_tail
                    _TAIL_STATE.move_to_end(cache_key)
                    while len(_TAIL_STATE) > _TAIL_MAX_ENTRIES:
                        _TAIL_STATE.popitem(last=False)

    paths_resolved = bool(APPROVED_ROOT.get())
    resolved_parents: dict[Path, Path] = {}
    from spend_app.connection_paths import _resolve

    unreadable: list[str] = []
    scanned, scan_bucket = _scan_files(database_path, session_glob, lanes, session_id_for_path, unreadable)
    # A folder the scan had to skip makes the pass partial, in every batch it saves.
    issues.extend(f"claude_folder_{kind}" for kind in unreadable)
    for file_name, stat in scanned:
        session_id = None
        path = None
        if file_name.endswith("journal.jsonl"):
            path = Path(file_name)
            if _is_workflow_journal(path):
                continue
            path = None
        entry = scan_bucket["index"].get(file_name)
        if entry is None:
            path = Path(file_name)
            session_id = session_id_for_path(path)
            tool_key = lanes.get(session_id, PRIMARY_KEY)
            # Only a non-default lane enters the cache identity: a file that moves lanes is
            # re-parsed once (its rows are updated in place), every other file keeps its cache.
            if paths_resolved:
                key_path = path
                key_resolved = True
            else:
                parent = path.parent
                resolved_parent = resolved_parents.get(parent)
                if resolved_parent is None:
                    resolved_parent = _resolve(parent, strict=False)
                    resolved_parents[parent] = resolved_parent
                key_path = resolved_parent / path.name
                key_resolved = True
            cache_key = cache_identity(
                database_path,
                key_path,
                PARSER_VERSION if tool_key == PRIMARY_KEY else f"{PARSER_VERSION}+{tool_key}",
                resolved=key_resolved,
            )
            scan_bucket["index"][file_name] = (cache_key, tool_key)
        else:
            cache_key, tool_key = entry
        with _CACHE_LOCK:
            cached = _FILE_SIGNATURES.get(cache_key)
            cached_count = _FILE_COUNTS.get(cache_key, 0)
            cached_quarantined = _FILE_QUARANTINED.get(cache_key, 0)
            cached_tail = _TAIL_STATE.get(cache_key)
        try:
            signature = cached if file_cache.unchanged(cached, stat) else file_signature(path or Path(file_name), stat)
        except OSError:
            issues.append("claude_file_unavailable")
            continue
        if cached == signature:
            skipped_files += 1
            confirmed_events += cached_count
            if cached_quarantined:
                quarantined += cached_quarantined
                standing[cache_key] = cached_quarantined
            continue
        path = path or Path(file_name)
        try:
            reasons = Counter()
            session, events, total_events, unusable, _partial_history, raw_usage_lines, next_tail = _parse_for_ingest(
                path, stat, cached_tail, reasons=reasons
            )
        except OSError:
            issues.append("claude_file_unavailable")
            continue
        if unusable > cached_quarantined:
            # Only records this file never had before are this pass's problem.
            # Records it always had stay in the standing tally (diagnostics).
            issues.append("claude_partial_source_metadata")
        quarantined += unusable
        if unusable:
            standing[cache_key] = unusable
            reason_updates[cache_key] = dict(reasons)
        else:
            standing.pop(cache_key, None)
        if not session:
            batch["pending"].append((cache_key, signature, 0, unusable))
            batch["tails"].append((cache_key, next_tail))
            continue
        parsed_files += 1
        if tool_key != PRIMARY_KEY:
            if session_id is None:
                session_id = session_id_for_path(path)
            attributed[session_id] = tool_key
        duplicates_removed += max(0, raw_usage_lines - len(events))
        parsed_events += len(events)
        confirmed_events += max(0, total_events - len(events))
        latest_time: datetime | None = next_tail["latest_time"] if next_tail is not None else None
        for obs in events:
            row = replace(obs.row, tool_key=tool_key)
            batch["observations"].append(replace(obs, row=row))
            batch["usage_rows"].append(row)
            if latest_time is None or row.occurred_at > latest_time:
                latest_time = row.occurred_at
        if latest_time is not None:
            batch["session_rows"].append(
                {
                    "tool_key": tool_key,
                    "session_id": session["id"],
                    "project": session["project"],
                    "started_at": _iso(session["started_at"]),
                    "ended_at": _iso(latest_time),
                }
            )
        batch["pending"].append((cache_key, signature, total_events, unusable))
        batch["tails"].append((cache_key, next_tail))
        if len(batch["usage_rows"]) >= file_cache.BATCH_EVENTS:
            flush()
    # Always once more: records this pass's run, sessions, remaining files and
    # the standing tally (only this flush has seen every file).
    flush(final=True)
    result = file_cache.merge_results(results)
    result["files"] = parsed_files
    result["filesSkippedUnchanged"] = skipped_files
    result["eventsSeen"] = parsed_events + confirmed_events
    result["eventsAccepted"] = result.get("eventsAccepted", 0) + confirmed_events
    result["issues"] = sorted(set(issues))
    result["duplicatesRemoved"] = duplicates_removed
    result["quarantined"] = result.get("quarantined", 0) + quarantined
    return result
