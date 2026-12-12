"""Cheap usage-evidence probes and the shared stall/store-gone evaluator.

One evaluator drives the attention facts, the desktop notification and the
diagnostics state, so the three surfaces never disagree. Everything here is
fail-closed: any database, filesystem or schema problem yields "unknown",
which can never raise an alert. Probes are stat-only walks (never file
contents) or read-only table-max queries on the source's own store, bounded
and cached; they never write to the source store.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

STALL_AFTER = timedelta(minutes=45)
SKEW_ALLOWANCE = timedelta(seconds=120)
ACTIVE_WINDOW = timedelta(days=14)
ACTIVE_MIN_DAYS = 3
WALK_BUDGET = 20_000
WALK_TTL_SECONDS = 600
DB_TTL_SECONDS = 120
DB_QUERY_DEADLINE_MS = 750

_LOCK = threading.Lock()
_CACHE: dict[tuple, tuple[float, dict]] = {}

# Only this computer's own collection counts as recording evidence. The hub stores
# another computer's rows as ``m:<machine-id>:<raw_id>`` (sync.prefix_machine_id), and
# they keep the other computer's source name, so a synced row can otherwise pass for a
# local one and hide a local stall. The evidence indexes in
# ``db.ensure_local_usage_history_indexes`` are partial on this exact predicate, so
# repeating it here both counts local rows only and lets the planner seek them instead
# of scanning the whole table once per source on every attention pass.
LOCAL_EVIDENCE_SQL = "raw_id NOT LIKE 'm:%'"

# Newest local row per source across both event tables, for one source name.
_LAST_RECORDED_SQL = (
    "SELECT MAX(t) FROM (SELECT MAX(ingested_at) AS t FROM usage_events "
    f"WHERE source=? AND {LOCAL_EVIDENCE_SQL} "
    "UNION ALL SELECT MAX(ingested_at) AS t FROM unpriced_usage_events "
    f"WHERE source=? AND {LOCAL_EVIDENCE_SQL})"
)

# Read-only newest-row probes for SQLite-backed sources:
# source -> (table, time column). Values are epoch milliseconds unless the
# column holds ISO text, which the parser also accepts.
_TABLE_MAX = {
    "opencode_local": ("session", "time_updated"),
    "zcode_local": ("model_usage", "completed_at"),
    "minimax_local": ("local_runtime_token_usage", "ts"),
    "traycer_local": ("usage_analytics_facts", "occurred_at"),
}


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()


def display_label(source: str) -> str:
    from spend_app.providers import REGISTRY

    spec = REGISTRY.get(source)
    name = getattr(getattr(spec, "connection", None), "name", None) if spec else None
    if name:
        return name.removesuffix(" populated cache")
    return source.removesuffix("_local").replace("_", " ").title()


def _stamp(value) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))  # noqa: FURB162 -- stored stamps may use Z
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _numeric_stamp(value) -> datetime | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return _stamp(value)
    if number > 1e12:  # epoch milliseconds
        number /= 1000
    if number <= 0:
        return None
    try:
        return datetime.fromtimestamp(number, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _table_max(path: Path, table: str, column: str) -> datetime | None:
    """Newest usage-row time in a source store, read-only with a short deadline."""
    connection = sqlite3.connect(
        f"file:{path.as_posix()}?mode=ro", uri=True, timeout=0.1
    )
    try:
        connection.execute("PRAGMA busy_timeout=100")
        deadline = time.monotonic() + DB_QUERY_DEADLINE_MS / 1000

        def abort_when_slow():
            return 1 if time.monotonic() > deadline else 0

        connection.set_progress_handler(abort_when_slow, 1000)
        row = connection.execute(f'SELECT MAX("{column}") FROM "{table}"').fetchone()
    finally:
        connection.close()
    return _numeric_stamp(row[0]) if row else None


def _home() -> Path:
    return Path.home()


def _binding_root(source: str, binding: dict | None) -> Path | None:
    location = (binding or {}).get("location")
    if not location:
        return None
    return Path(str(location)).expanduser()


def _registry_root(source: str) -> Path:
    """Probe root derived from the registry's canonical default, never a second home path.

    ``connections.default_location`` strips the connection suffix from
    ``spec.connection.default()``, so the result is the folder (or database
    file) the collector itself reads by default. Antigravity's default lane
    reads T3 ACP conversation databases instead of its manual cache, so its
    root comes from the registry's ACP glob.
    """
    from spend_app.providers import REGISTRY

    if source == "antigravity_local":
        from spend_app.providers import default_t3_antigravity_acp_glob

        parts = Path(default_t3_antigravity_acp_glob()).parts
        keep = []
        for part in parts:
            if any(ch in part for ch in "*?["):
                break
            keep.append(part)
        return Path(*keep) if keep else _home()
    from spend_app.connections import codex_collection_root, default_location

    spec = REGISTRY.get(source)
    if spec is None:
        return _home()
    location = default_location(spec, None)
    return codex_collection_root(location) if source == "codex_local" else Path(location).expanduser()


def _walk_spec(source: str, root: Path, *, bound: bool):
    """(root, patterns, skip_dirs, newest_first, exclude_workflow_journals)."""
    from spend_app.connection_paths import transcript_patterns

    if source in {"codex_local", "claude_local"}:
        patterns = tuple(transcript_patterns(source, root, "**/*.jsonl"))
        if source == "claude_local":
            from spend_app.adapters.claude_local import _CLAUDE_SKIP_DIRS

            return root, patterns, _CLAUDE_SKIP_DIRS, False, True
        # Codex trees are dated (sessions/YYYY/MM/DD): newest-first is a safe
        # partial order if the budget ever cuts a walk short.
        return root, patterns, frozenset(), True, False
    if source == "muse_local":
        patterns = (
            ("sessions/**/*.jsonl",)
            if (root / "sessions").is_dir()
            else ("**/*.jsonl",)
        )
        return root, patterns, frozenset(), True, False
    if source == "copilot_local":
        if root.name != "session-state" and (
            root.name == ".copilot" or (root / "session-state").is_dir()
        ):
            root = root / "session-state"
        return root, ("**/events.jsonl",), frozenset(), False, False
    if source == "qoder_local":
        if root.name != "projects" and (
            root.name == ".qoder" or (root / "projects").is_dir()
        ):
            root = root / "projects"
        return root, ("**/*.jsonl",), frozenset(), False, False
    if source == "grok_local":
        if root.name == ".grok" or (root / "logs").is_dir():
            patterns = (
                "logs/unified.jsonl",
                "sessions/*/*/updates.jsonl",
                "sessions/*/*/signals.json",
            )
        else:
            patterns = ("**/updates.jsonl", "**/signals.json", "unified.jsonl")
        return root, patterns, frozenset(), False, False
    if source == "antigravity_local":
        if bound:
            # A configured location is the manual Tokscale cache the adapter
            # reads through antigravity_cache.files().
            broader = root.name == "antigravity-cache" or (root / "sessions").is_dir()
            patterns = ("sessions/*.jsonl",) if broader else ("*.jsonl",)
        else:
            patterns = (
                "*/antigravity-acp/conversations/*.db",
                "*/antigravity-acp/conversations/*.db-wal",
            )
        return root, patterns, frozenset(), False, False
    return root, ("**/*.jsonl",), frozenset(), False, False


def _is_workflow_journal(path: Path) -> bool:
    run = path.parent
    return (
        path.name == "journal.jsonl"
        and run.parent.name == "workflows"
        and run.parent.parent.name == "subagents"
    )


def _walk_probe(
    root: Path, patterns, skip_dirs, newest_first: bool, exclude_journals: bool
) -> dict:
    from spend_app.connection_paths import SampleLimit, source_file_entries

    if not root.exists():
        return {"exists": False, "newest_input_at": None, "complete": True}
    newest = None
    complete = True
    try:
        entries = source_file_entries(
            root,
            patterns,
            budget=WALK_BUDGET,
            skip_dirs=skip_dirs,
            newest_first=newest_first,
        )
        for path, info in entries:
            if info is None or (exclude_journals and _is_workflow_journal(path)):
                continue
            if newest is None or info.st_mtime > newest:
                newest = info.st_mtime
    except SampleLimit:
        complete = False
    return {
        "exists": True,
        "newest_input_at": datetime.fromtimestamp(newest, UTC) if newest else None,
        "complete": complete,
    }


def _db_candidates(source: str, root: Path) -> list[Path]:
    if root.is_file():
        return [root]
    if source == "opencode_local":
        return [root / "opencode.db", root / "opencode" / "opencode.db"]
    if source == "zcode_local":
        return [root / "cli" / "db" / "db.sqlite", root / "db.sqlite"]
    if source == "minimax_local":
        return [
            root / "v2" / "sqlite" / "runtime-state.sqlite",
            root / "sqlite" / "runtime-state.sqlite",
            root / "runtime-state.sqlite",
        ]
    if source == "traycer_local":
        return [root / "app-assets" / "app-assets.db"]
    return [root]


def _db_probe(source: str, root: Path) -> dict:
    table, column = _TABLE_MAX[source]
    candidates = _db_candidates(source, root)
    found = next((path for path in candidates if path.is_file()), None)
    if found is None:
        if source == "traycer_local":
            fallbacks = (
                sorted(root.glob("host/epic-state/*/chat/chat.db"))
                if root.is_dir()
                else []
            )
            if fallbacks:
                newest = max(path.stat().st_mtime for path in fallbacks)
                return {
                    "exists": True,
                    "newest_input_at": datetime.fromtimestamp(newest, UTC),
                    "complete": True,
                }
        return {"exists": False, "newest_input_at": None, "complete": True}
    newest = _table_max(found, table, column)
    if source == "zcode_local":
        # The adapter also reads transcript JSONL under projects/ when present.
        projects = (
            root / "projects"
            if root.is_dir()
            else found.parent.parent.parent / "projects"
        )
        if projects.is_dir():
            walked = _walk_probe(projects, ("**/*.jsonl",), frozenset(), False, False)
            if walked["newest_input_at"] and (
                newest is None or walked["newest_input_at"] > newest
            ):
                newest = walked["newest_input_at"]
    return {"exists": True, "newest_input_at": newest, "complete": True}


def probe_source(source: str, binding: dict | None = None) -> dict:
    """Cached evidence probe: {exists, newest_input_at, complete, probe_ms, root}."""
    started = time.perf_counter()
    bound = _binding_root(source, binding)
    root = bound if bound is not None else _registry_root(source)
    is_db = source in _TABLE_MAX
    if bound is not None and bound.is_file() and not is_db:
        root = bound.parent
    ttl = DB_TTL_SECONDS if is_db else WALK_TTL_SECONDS
    key = (source, str(root), bound is not None)
    with _LOCK:
        cached = _CACHE.get(key)
        if cached and time.monotonic() < cached[0]:
            result = dict(cached[1])
            result["probe_ms"] = 0.0
            result["cached"] = True
            return result
    if is_db:
        result = _db_probe(source, root)
        result["root"] = str(root)
    else:
        walk_root, patterns, skip_dirs, newest_first, exclude = _walk_spec(
            source, root, bound=bound is not None
        )
        result = _walk_probe(walk_root, patterns, skip_dirs, newest_first, exclude)
        result["root"] = str(walk_root)
    result["probe_ms"] = (time.perf_counter() - started) * 1000
    result["cached"] = False
    with _LOCK:
        _CACHE[key] = (time.monotonic() + ttl, dict(result))
    return result


def _first(row, index=0):
    if row is None:
        return None
    try:
        return row[index]
    except (KeyError, IndexError, TypeError):
        return None


def _active_day_query(table: str) -> str:
    """Recorded usage buckets for one local source, newest 14 days.

    Local rows only, and the predicate matches the partial index exactly so the
    window is an index range instead of a table scan.
    """
    return (
        f"SELECT DISTINCT substr(ingested_at, 1, 13) FROM {table} "
        f"WHERE source=? AND ingested_at>=? AND {LOCAL_EVIDENCE_SQL}"
    )


def _active_days(connection, source: str, now: datetime, tz_name: str) -> int:
    """Distinct service-timezone dates with recorded usage in the last 14 days."""
    try:
        zone = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001 -- an unknown timezone falls back to UTC dates
        zone = UTC
    since = (now - ACTIVE_WINDOW - timedelta(days=1)).isoformat()
    days = set()
    for table in ("usage_events", "unpriced_usage_events"):
        rows = connection.execute(_active_day_query(table), (source, since))
        for row in rows:
            bucket = _first(row)
            moment = _stamp(f"{bucket}:00:00+00:00") if bucket else None
            if moment is not None and moment + timedelta(hours=1) > now - ACTIVE_WINDOW:
                days.add(moment.astimezone(zone).date())
    return len(days)


def evaluate_source(
    connection,
    source: str,
    *,
    now: datetime,
    binding: dict | None = None,
    timezone_name: str = "UTC",
    probe=None,
    latest=None,
) -> dict:
    """Evaluate one source. Fail-closed: any error returns known=False, state=None."""
    result = {
        "source": source,
        "label": display_label(source),
        "known": False,
        "state": None,
        "exists": None,
        "newest_input_at": None,
        "complete": False,
        "probe_ms": None,
        "last_recorded_at": None,
        "last_attempt_at": None,
        "latest_status": None,
        "latest_events_written": None,
        "active_days": 0,
        "gone_since": None,
    }
    try:
        if binding is not None and not binding.get("enabled"):
            result["known"] = True
            result["disabled"] = True
            return result
        status = attempt = None
        events_written = 0
        error = None
        if latest is None:
            row = connection.execute(
                "SELECT status, finished_at, started_at, COALESCE(usage_rows_changed,events_written), error FROM ingest_runs "
                "WHERE source=? ORDER BY id DESC LIMIT 1",
                (source,),
            ).fetchone()
            if row is not None:
                status, attempt, events_written, error = (
                    _first(row, 0),
                    _stamp(_first(row, 1) or _first(row, 2)),
                    _first(row, 3) or 0,
                    _first(row, 4),
                )
        else:
            status = latest.get("status")
            attempt = _stamp(latest.get("lastAttemptAt") or latest.get("finished_at"))
            events_written = (
                latest.get("usageRowsChanged", latest.get("eventsWritten", latest.get("events_written", 0))) or 0
            )
            error = latest.get("reason") or latest.get("error")
        result.update(
            latest_status=status,
            last_attempt_at=attempt,
            latest_events_written=events_written,
        )
        row = connection.execute(_LAST_RECORDED_SQL, (source, source)).fetchone()
        last_recorded = _stamp(_first(row))
        result["last_recorded_at"] = last_recorded
        if last_recorded is None:
            result["known"] = True
            return result
        result["active_days"] = _active_days(connection, source, now, timezone_name)
        if status == "skipped" and attempt is not None:
            # WS1a coalesces repeated identical no-op runs into one row whose
            # finished_at advances; started_at keeps when the state was first
            # seen, so it is the stable disappearance time on both branches.
            row = connection.execute(
                "SELECT MIN(started_at) FROM ingest_runs WHERE source=? AND status='skipped' "
                "AND started_at>? AND (error LIKE '%not detected%' OR error LIKE '%not found%' "
                "OR error LIKE '%missing%')",
                (source, last_recorded.isoformat()),
            ).fetchone()
            gone = _stamp(_first(row)) or attempt
            result["gone_since"] = gone
        evidence = (probe or probe_source)(source, binding)
    except Exception:  # noqa: BLE001 -- fail-closed: any error is "unknown", never a breach
        return result
    result["known"] = True
    result["exists"] = evidence.get("exists")
    result["complete"] = bool(evidence.get("complete"))
    result["probe_ms"] = evidence.get("probe_ms")
    newest = evidence.get("newest_input_at")
    newest = _stamp(newest) if newest is not None else None
    if newest is not None and newest > now + SKEW_ALLOWANCE:
        result["complete"] = False
        newest = None
    result["newest_input_at"] = newest
    error_text = str(error or "").lower()
    not_detected = status == "skipped" and (
        "not detected" in error_text
        or "not found" in error_text
        or "missing" in error_text
    )
    if (
        evidence.get("exists") is False
        and (not_detected or status == "skipped")
        and result["active_days"] >= ACTIVE_MIN_DAYS
    ):
        result["state"] = "store_gone"
    elif (
        result["complete"]
        and evidence.get("exists")
        and newest is not None
        and attempt is not None
        # 'partial' included so a stall cannot hide behind WS4a's status redefinition.
        and status in {"success", "partial", "skipped"}
        and not events_written
        and last_recorded is not None
        and attempt > newest
        and now - last_recorded > STALL_AFTER
        and newest - last_recorded > STALL_AFTER
    ):
        result["state"] = "stalled"
    return result


def evaluate_all(
    connection, *, now: datetime, timezone_name: str = "UTC", sources=None
) -> list[dict]:
    """Evaluate every local ingest source; disabled bindings are skipped."""
    from spend_app.providers import REGISTRY

    try:
        from spend_app.profile_store import load_bindings_map

        bindings = load_bindings_map(connection)
    except Exception:  # noqa: BLE001 -- unreadable bindings fall back to default locations
        bindings = {}
    wanted = sources or [spec.key for spec in REGISTRY.local_ingest()]
    out = []
    for source in wanted:
        binding = bindings.get(source)
        if binding is not None and not binding.get("enabled"):
            continue
        out.append(
            evaluate_source(
                connection,
                source,
                now=now,
                binding=binding,
                timezone_name=timezone_name,
            )
        )
    return out
