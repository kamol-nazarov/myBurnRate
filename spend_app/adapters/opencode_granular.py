"""Granular OpenCode ingestion with scoped 0.3.0 coarse-history compatibility."""
import json
import sqlite3
from dataclasses import fields, replace
from pathlib import Path

from spend_app.adapters.common import UsageRow, persist_rows, stable_id
from spend_app.adapters.local_common import parse_iso_time, sqlite_read_only
from spend_app.adapters.opencode_schema import merge_messages, parse_message, read_messages, read_session_watermarks, recognize, schema_columns
from spend_app.adapters.usage_repair import COUNTS, coarse_remainder, delete_event, read_meta, write_meta
from spend_app.connection_paths import confined, opencode_files
from spend_app.db import TOOL_KEY_OVERRIDES, connect
from spend_app.ingest_runner import usage_writes
from spend_app.opencode_providers import GO_PROVIDER, UNSCOPED_GO_TOOL, tool_key_for_provider


CUMULATIVE_PROVIDER_RETAG = "opencode.providers.retag:v1"
COARSE_SCOPE_ISSUE = "opencode_coarse_provider_scope_ambiguous"
START_EVIDENCE_ISSUE = "opencode_start_evidence_missing_overlap_unresolved"
_CACHE_UPSERT_SQL = (
    "INSERT OR REPLACE INTO ingest_file_cache(source, cache_key, signature, events, quarantined) VALUES(?,?,?,?,0)"
)


def row_from_record(record):
    values = {field.name: record[field.name] for field in fields(UsageRow) if field.name in record}
    values["occurred_at"] = parse_iso_time(values["occurred_at"])
    values.setdefault("unclassified_tokens", 0)
    values.setdefault("telemetry_complete", True)
    return UsageRow(**values)


def read_source(path):
    messages, cumulative, issues = [], [], []
    formats, files = set(), 0
    for file in opencode_files(path):
        files += 1
        try:
            if file.suffix.lower() == ".json":
                with confined(file).open("r", encoding="utf-8") as stream:
                    data = json.load(stream)
                parsed = parse_message(data, row_id=file.stem, session_id=file.parent.name)
                if parsed:
                    messages.append(parsed)
                elif not isinstance(data, dict) or data.get("role") not in {"user", "assistant"}:
                    issues.append("opencode_malformed_message")
                formats.add("json")
            else:
                db = sqlite_read_only(file)
                try:
                    columns = schema_columns(db)
                    chosen = recognize(columns)
                    formats.update(chosen)
                    if "cumulative" in chosen:
                        cumulative.append(file)
                    if chosen != ("cumulative",):
                        rows, bad = read_messages(db, columns)
                        messages.extend(rows)
                        if bad:
                            issues.append("opencode_malformed_message")
                finally:
                    db.close()
        except (OSError, ValueError, sqlite3.Error):
            issues.append("opencode_source_unavailable")
    if files and not formats:
        raise ValueError("OpenCode source has no supported readable schema.")
    chosen, ambiguous = merge_messages(messages)
    if ambiguous:
        issues.append("opencode_equal_revision_conflict")
    return chosen, cumulative, issues, sorted(formats)


def reconcile_messages(connection, messages, issues, *, new_issues=None, known=()):
    """Executed inside persist_rows' existing transaction.

    ``issues`` receives every problem this reconciliation can see, which is
    what the session's saved record keeps. ``new_issues`` (the pass's status)
    receives only the codes this session had not already raised: a condition a
    session has carried for weeks is a standing fact, not this pass's finding.
    """
    from spend_app.adapters.opencode_local import BASELINE_ISSUE, DELTA_ISSUE

    def flag(code):
        if code not in issues:
            issues.append(code)
        if new_issues is not None and code not in known and code not in new_issues:
            new_issues.append(code)

    grouped = {}
    for message in messages:
        grouped.setdefault((message.row.session_id, message.provider), []).append(message)
    outputs = []
    for (session, provider), group in grouped.items():
        tool = tool_key_for_provider(provider)
        # These messages belong to the currently collected profile. Apply its
        # lane here too: metadata-only repairs bypass persist_rows' override.
        tool = (TOOL_KEY_OVERRIDES.get() or {}).get(tool, tool)
        key = "opencode.granular.v1:" + stable_id(session, provider)
        state = read_meta(connection, key, {"revisions": {}, "allocations": {}})
        providers = [row[0] for row in connection.execute("SELECT provider_id FROM opencode_session_progress WHERE session_id=?", (session,))]
        legacy_id = stable_id("opencode-local", session, provider)
        records = []
        for table in ("usage_events", "unpriced_usage_events"):
            records.extend(dict(row) for row in connection.execute(f"SELECT e.* FROM {table} e LEFT JOIN coverage_gap_events g ON g.raw_id=e.raw_id WHERE e.source='opencode_local' AND e.session_id=? AND (e.raw_id=? OR g.issue IN (?,?))", (session, legacy_id, BASELINE_ISSUE, DELTA_ISSUE)))
        records = [row for row in records if not row["raw_id"].startswith("opencode-source-") or row["tool_key"] == tool]
        if records and providers != [provider] and any(row["raw_id"] != legacy_id for row in records):
            flag(COARSE_SCOPE_ISSUE)
            # Preserve the existing coarse history; only clearly later usage
            # is independent of its historical observation interval.
            cutoff = max(parse_iso_time(row["occurred_at"]) for row in records)
            group = [message for message in group if message.started_at and message.started_at > cutoff]
            records = []
        accepted = []
        for message in group:
            rank = [message.revision, int(message.row.telemetry_complete), int(message.format == "v2")]
            previous = state["revisions"].get(message.row.raw_id)
            if previous and rank < previous:
                continue
            started = message.started_at or parse_iso_time(state.get("starts", {}).get(message.row.raw_id))
            if started is None and any(message.row.occurred_at > parse_iso_time(record["occurred_at"]) for record in records):
                flag(START_EVIDENCE_ISSUE)
                continue
            message = replace(message, started_at=started)
            accepted.append(message)
            state["revisions"][message.row.raw_id] = rank
            if message.started_at is not None:
                state.setdefault("starts", {})[message.row.raw_id] = message.started_at.isoformat()
            outputs.append(message.row)
        for record in sorted(records, key=lambda row: (row["occurred_at"], row["raw_id"])):
            original = row_from_record(record)
            coarse = replace(original, tool_key=tool)
            residual, allocations = coarse_remainder(coarse, accepted, state["allocations"])
            state["allocations"] = allocations
            if residual != coarse:
                delete_event(connection, coarse.raw_id)
                if any(getattr(residual, name) for name in COUNTS) or residual.cost_usd:
                    outputs.append(residual)
                    # Keep its coarse provenance after replacement.
                    connection.execute("INSERT OR REPLACE INTO coverage_gap_events(raw_id,source,tool_key,model_key,occurred_at,issue) VALUES(?,?,?,?,?,?)", (residual.raw_id, residual.source, residual.tool_key, residual.model_key, residual.occurred_at.isoformat(), BASELINE_ISSUE))
            elif coarse.tool_key != original.tool_key:
                _reattribute_event(connection, coarse.raw_id, coarse.tool_key)
        write_meta(connection, key, state)
    return outputs


def _reattribute_event(connection, raw_id, tool):
    for table in ("usage_events", "unpriced_usage_events"):
        connection.execute(f"UPDATE {table} SET tool_key=? WHERE raw_id=?", (tool, raw_id))
    connection.execute("UPDATE coverage_gap_events SET tool_key=? WHERE raw_id=?", (tool, raw_id))


def reattribute_cumulative(connection, snapshots):
    """Reassign legacy coarse history once, in the ingestion transaction.

    A legacy per-session watermark can prove a single provider. With multiple
    historical providers, only a provider-specific legacy event ID is proof;
    leave the rest explicitly unattributed. Already attributed history stays
    with its provider when the session later switches. Read each table once,
    rather than scanning unpriced history separately for every session.
    Legacy Go history has no profile proof at this stage, so it stays outside
    quota lanes; matching message records can refine it onto a profile later.
    """
    from spend_app.adapters.opencode_local import BASELINE_ISSUE, DELTA_ISSUE
    if not snapshots or read_meta(connection, CUMULATIVE_PROVIDER_RETAG, False):
        return
    providers = {}
    for session, provider in connection.execute(
        "SELECT session_id,provider_id FROM opencode_session_progress"
    ):
        providers.setdefault(session, set()).add(provider)
    candidates = {session: set(known) for session, known in providers.items()}
    for snapshot in snapshots:
        candidates.setdefault(snapshot.session_id, set()).add(snapshot.provider_id)
    legacy_ids = {
        stable_id("opencode-local", session, provider): provider
        for session, known in candidates.items() for provider in known
    }
    for table in ("usage_events", "unpriced_usage_events"):
        rows = connection.execute(
            f"SELECT e.raw_id,e.session_id,g.issue FROM {table} e "
            "LEFT JOIN coverage_gap_events g ON g.raw_id=e.raw_id "
            "WHERE e.source='opencode_local' AND e.tool_key='opencode'"
        ).fetchall()
        for raw_id, session, issue in rows:
            known = providers.get(session)
            explicit = legacy_ids.get(raw_id)
            if not explicit and (not known or issue not in {BASELINE_ISSUE, DELTA_ISSUE}):
                continue
            provider = explicit or (next(iter(known)) if len(known) == 1 else "unknown")
            # This scan spans all stores. The active profile's override cannot
            # prove which account owns another store's legacy Go history.
            tool = UNSCOPED_GO_TOOL if provider == GO_PROVIDER else tool_key_for_provider(provider)
            if tool != "opencode":
                _reattribute_event(connection, raw_id, tool)
    write_meta(connection, CUMULATIVE_PROVIDER_RETAG, True)


def reconcile_cumulative(connection, rows, snapshots, issues=None, deferred=None):
    """Reverse import order: granular history can precede a legacy store."""
    from types import SimpleNamespace
    from spend_app.adapters.event_identity import stored_event
    issues = issues if issues is not None else []
    deferred = deferred if deferred is not None else set()
    providers = {snapshot.session_id: snapshot.provider_id for snapshot in snapshots}
    outputs = []
    for coarse in rows:
        provider = providers.get(coarse.session_id)
        profile_tool = (TOOL_KEY_OVERRIDES.get() or {}).get(coarse.tool_key)
        key = "opencode.granular.v1:" + stable_id(coarse.session_id, provider)
        state = read_meta(connection, key, {"revisions": {}, "allocations": {}})
        messages = []
        unknown_overlap = False
        for raw_id in state["revisions"]:
            record = stored_event(connection, raw_id)
            if (record and record["source"] == "opencode_local" and record["session_id"] == coarse.session_id
                    and (profile_tool is None or record["tool_key"] == profile_tool)):
                row = row_from_record(record)
                started = parse_iso_time(state.get("starts", {}).get(raw_id))
                if started is None and row.occurred_at > coarse.occurred_at:
                    unknown_overlap = True
                messages.append(SimpleNamespace(row=row, started_at=started))
        if unknown_overlap:
            issues.append("opencode_start_evidence_missing_overlap_unresolved")
            deferred.add((coarse.session_id, provider))
            continue
        residual, state["allocations"] = coarse_remainder(coarse, messages, state["allocations"])
        if any(getattr(residual, name) for name in COUNTS) or residual.cost_usd:
            outputs.append(residual)
        write_meta(connection, key, state)
    return outputs


def combine_results(results, *, issues=(), formats=()):
    """Aggregate attempt counters, not a new count of unique measured events."""
    result = dict(results[0]) if len(results) == 1 else {"source": "opencode_local"}
    result.setdefault("source", "opencode_local")
    counters = ("eventsSeen", "eventsAccepted", "eventsWritten", "unpricedEventsWritten", "coverageGapsWritten",
                "costBucketsSeen", "costBucketsWritten", "quarantined", "files", "repricedEvents",
                "historicalCorrections", "historicalUnresolved")
    if len(results) != 1:
        if any("usageRowsChanged" in child for child in results):
            result["usageRowsChanged"] = sum(map(usage_writes, results))
        for name in counters:
            if any(name in child for child in results):
                result[name] = sum(child.get(name, 0) for child in results)
    for name in ("unpricedModels", "issues"):
        result[name] = sorted(set(item for child in results for item in child.get(name, [])) | (set(issues) if name == "issues" else set()))
    retained = max((child.get("retainedHistoricalUnresolved", 0) for child in results), default=0)
    if retained:
        result["retainedHistoricalUnresolved"] = retained
    if any(child.get("historicalRepairPending") for child in results):
        result["historicalRepairPending"] = True
    statuses = {child.get("status", "failed") for child in results}
    if statuses & {"success", "partial"}:
        result["status"] = "partial" if statuses - {"success"} or result["issues"] or result["unpricedModels"] else "success"
    else:
        result["status"] = "failed" if "failed" in statuses or result["issues"] else "skipped"
    result["formats"] = sorted(set(formats))
    return result


# Each session's messages are fingerprinted; a pass reconciles and saves only
# the sessions whose messages changed (OpenCode rewrites its database on every
# turn, so the whole-store shortcut rarely applies and a pass used to redo all
# ~40,000 messages in one long transaction). Fingerprints and the issues each
# session produced persist with the collector's file record, so a restart does
# not redo them either.
SESSION_RECORD = "opencode_local:sessions:v1"
SESSION_WATERMARK_RECORD = "opencode_local:session-wm:v1"
WATERMARK_MIN_ROWS = 2000


def _pricing_digest(pricing) -> str:
    from spend_app.pricing import pricing_digest

    return pricing_digest(pricing)


def _session_scope(database_path, path) -> str:
    import hashlib
    from spend_app.connection_paths import cache_identity

    identity = str(cache_identity(database_path, Path(path), "opencode-session-v1"))
    return hashlib.blake2b(identity.encode("utf-8"), digest_size=12).hexdigest()


def _scoped_session_key(scope: str, sid: str) -> str:
    return f"{scope}:{sid}" if scope else sid


def _ambiguous_session_count(connection) -> int:
    """Sessions whose saved record names the coarse-provider ambiguity.

    One indexed read of the session records (a few thousand small rows), never
    a history scan. The same session key is used by both record kinds, so the
    union counts it once; only rows that already carry the code are returned.
    """
    keys = set()
    for source in (SESSION_RECORD, SESSION_WATERMARK_RECORD):
        keys.update(
            str(row[0])
            for row in connection.execute(
                "SELECT cache_key FROM ingest_file_cache WHERE source=? AND signature LIKE ?",
                (source, f"%{COARSE_SCOPE_ISSUE}%"),
            )
        )
    return len(keys)


def _watermark_digest(file_identity: str, table_marks: dict, pricing, snapshots_for_session=()) -> str:
    import hashlib
    from spend_app.adapters.opencode_schema import PARSER_VERSION

    overrides = sorted((TOOL_KEY_OVERRIDES.get() or {}).items())
    payload = [
        file_identity,
        _pricing_digest(pricing),
        PARSER_VERSION,
        overrides,
        sorted((fmt, list(vals)) for fmt, vals in table_marks.items()),
        [repr(s) for s in sorted(snapshots_for_session, key=lambda item: (item.provider_id, item.model_id))],
    ]
    return hashlib.blake2b(json.dumps(payload, separators=(",", ":")).encode("utf-8"), digest_size=16).hexdigest()


def _load_cache_records(database_path, source: str, *, include_events: bool = False) -> dict:
    db_path = Path(database_path)
    if not db_path.is_file():
        return {}
    cols = "cache_key, signature, events" if include_events else "cache_key, signature"
    try:
        with connect(db_path) as connection:
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ingest_file_cache'"
            ).fetchone():
                return {}
            rows = connection.execute(
                f"SELECT {cols} FROM ingest_file_cache WHERE source=?", (source,)
            ).fetchall()
    except sqlite3.Error:
        return {}
    records = {}
    for row in rows:
        try:
            digest, issues = json.loads(row["signature"])
        except (ValueError, TypeError):
            continue
        records[row["cache_key"]] = (
            (digest, list(issues), int(row["events"] or 0))
            if include_events
            else (digest, list(issues))
        )
    return records


def _legacy_wrote(legacy_results: list[dict]) -> bool:
    return any(map(usage_writes, legacy_results))


def apply_retained_repairs(connection, pricing, issues: list[str], repaired_sessions: set, history: dict) -> None:
    from spend_app import ingest_standing
    from spend_app.adapters.opencode_cumulative_repair import repair_retained_provider_switches

    corrected, repaired, unresolved, pending = repair_retained_provider_switches(connection, pricing)
    repaired_sessions.update(repaired)
    history["historicalCorrections"] = history.get("historicalCorrections", 0) + corrected
    if unresolved:
        history["retainedHistoricalUnresolved"] = unresolved
        # Unverifiable history is a standing fact: report the pass that finds
        # more of it, not every later pass that still knows about it.
        known = next(
            (
                int(item.get("count") or 0)
                for item in ingest_standing.read(connection, "opencode_local")
                if item["kind"] == ingest_standing.UNVERIFIED_SWITCHES
            ),
            0,
        )
        if unresolved > known:
            issues.append("opencode_retained_provider_switches_could_not_be_verified")
    ingest_standing.note(
        connection, "opencode_local", ingest_standing.UNVERIFIED_SWITCHES, unresolved
    )
    if pending:
        history["historicalRepairPending"] = True


def _collect_cumulative(*, database_path, pricing, cumulative, issues: list[str]) -> tuple[list[dict], dict | None]:
    from spend_app.adapters.common import failed_result
    from spend_app.adapters.opencode_local import _ingest_cumulative, read_session_snapshots

    legacy_results = []
    # One read of the cumulative totals serves both the cumulative step and
    # the session fingerprints, so the two never see different totals.
    snapshots: dict | None = {}
    for legacy in cumulative:
        try:
            legacy_snapshots = read_session_snapshots(legacy) if legacy.is_file() else []
        except (OSError, ValueError, sqlite3.Error):
            legacy_snapshots = None
            snapshots = None
        if snapshots is not None:
            for snapshot in legacy_snapshots:
                snapshots.setdefault(snapshot.session_id, []).append(snapshot)
        try:
            res = _ingest_cumulative(
                database_path=database_path, pricing=pricing, source_database=legacy, snapshots=legacy_snapshots
            )
            legacy_results.append(res)
            issues.extend(res.get("issues", []))
        except (OSError, ValueError, sqlite3.Error):
            issues.append("opencode_cumulative_source_unavailable")
            legacy_results.append(
                failed_result(
                    database_path=database_path,
                    source="opencode_local",
                    reason="OpenCode cumulative source could not be read.",
                )
            )
    return legacy_results, snapshots


def _persist_granular_sessions(
    *,
    database_path,
    pricing,
    scope: str,
    messages,
    cumulative,
    snapshots: dict | None,
    legacy_results: list[dict],
    issues: list[str],
    formats: list[str],
    extra_skipped_messages: int = 0,
    extra_skipped_sessions: int = 0,
    invalidate_on_unknown_cumulative: bool = False,
    on_finalize=None,
) -> dict:
    fingerprints = _session_fingerprints(messages, pricing, snapshots, scope=scope) if messages else {}
    records = _load_cache_records(database_path, SESSION_RECORD) if fingerprints else {}
    if invalidate_on_unknown_cumulative and snapshots is None and _legacy_wrote(legacy_results):
        records = {}
    unchanged_fp = {
        sid
        for sid, (fp, _cnt) in fingerprints.items()
        if records.get(_scoped_session_key(scope, sid), (None,))[0] == fp
    }
    skipped_messages = extra_skipped_messages + sum(fingerprints[sid][1] for sid in unchanged_fp)
    # A session's saved issues are standing facts: they were found when the
    # session was first read and are re-shown in diagnostics, not re-reported
    # as this pass's status.
    known_issues = {}
    for sid in fingerprints:
        saved = records.get(_scoped_session_key(scope, sid))
        if saved:
            known_issues[sid] = set(saved[1])
    changed = [m for m in messages if m.row.session_id not in unchanged_fp]
    session_issues: dict = {}
    historical: dict = {}
    repaired_sessions: set = set()

    def prepare(connection, rows):
        # A source can now be granular-only even though this database still
        # has pre-upgrade cumulative history recorded for closed sessions.
        if not cumulative:
            apply_retained_repairs(connection, pricing, issues, repaired_sessions, historical)
        outputs = []
        by_session = {}
        for message in changed:
            by_session.setdefault(message.row.session_id, []).append(message)
        for session, group in by_session.items():
            found = session_issues.setdefault(session, [])
            outputs.extend(
                reconcile_messages(
                    connection,
                    group,
                    found,
                    new_issues=issues,
                    known=known_issues.get(session, ()),
                )
            )
        return outputs

    def finalize(connection):
        from spend_app.adapters import file_cache
        from spend_app.adapters.traycer_local import reconcile_opencode_mirrors

        connection.execute(file_cache.TABLE_SQL)
        sessions_written = {m.row.session_id for m in changed}
        if sessions_written:
            connection.executemany(
                _CACHE_UPSERT_SQL,
                [
                    (
                        SESSION_RECORD,
                        _scoped_session_key(scope, sid),
                        json.dumps([fingerprints[sid][0], sorted(set(session_issues.get(sid, [])))]),
                        fingerprints[sid][1],
                    )
                    for sid in sessions_written
                ],
            )
        if on_finalize is not None:
            on_finalize(connection, unchanged_fp, records, session_issues)
        if sessions_written or repaired_sessions:
            reconcile_opencode_mirrors(connection, sessions_written | repaired_sessions)
        from spend_app import ingest_standing

        ingest_standing.note(
            connection,
            "opencode_local",
            ingest_standing.AMBIGUOUS_SESSIONS,
            _ambiguous_session_count(connection),
        )

    result = persist_rows(
        database_path=database_path,
        pricing=pricing,
        source="opencode_local",
        usage_rows=[m.row for m in changed],
        prepare=prepare,
        finalize=finalize,
        issues=issues,
    )
    result.update(historical)
    if skipped_messages:
        result = {
            **result,
            "eventsSeen": result.get("eventsSeen", 0) + skipped_messages,
            "eventsAccepted": result.get("eventsAccepted", 0) + skipped_messages,
            "sessionsSkippedUnchanged": extra_skipped_sessions + len(unchanged_fp),
        }
    return combine_results([*legacy_results, result], issues=issues, formats=formats)


def _try_collect_watermarked(*, database_path, pricing, path, min_rows: int | None = None):
    """Fast path for large SQLite OpenCode stores: scan lightweight per-session
    (COUNT, MAX(time_updated), MAX(id)) first without touching the multi-GB
    ``data`` column, and only read/parse messages for sessions whose watermark
    actually changed. Returns None whenever a full scan is safer."""
    from spend_app.connection_paths import cache_identity

    threshold = WATERMARK_MIN_ROWS if min_rows is None else min_rows
    source_files = list(opencode_files(path))
    if len(source_files) != 1 or source_files[0].suffix.lower() == ".json":
        return None
    db_file = source_files[0]
    try:
        db = sqlite_read_only(db_file)
    except (OSError, ValueError, sqlite3.Error):
        return None
    try:
        columns = schema_columns(db)
        chosen_formats = recognize(columns)
        if chosen_formats == ("cumulative",):
            return None
        wm_info = read_session_watermarks(db, columns)
        if wm_info is None:
            return None
        watermarks, total_rows, force_full = wm_info
        if total_rows < threshold:
            return None
        cumulative = [db_file] if "cumulative" in chosen_formats else []
        formats = sorted(chosen_formats)
        issues: list[str] = []
        legacy_results, snapshots = _collect_cumulative(
            database_path=database_path, pricing=pricing, cumulative=cumulative, issues=issues
        )
        if snapshots is None and _legacy_wrote(legacy_results):
            return None
        file_ident = str(cache_identity(database_path, db_file, "opencode-wm-v1"))
        scope = _session_scope(database_path, path)
        prior_wms = _load_cache_records(database_path, SESSION_WATERMARK_RECORD, include_events=True)
        current_wms = {
            sid: _watermark_digest(file_ident, marks, pricing, (snapshots or {}).get(sid, ()))
            for sid, marks in watermarks.items()
        }
        unchanged_wm = {
            sid
            for sid, digest in current_wms.items()
            if sid not in force_full and prior_wms.get(_scoped_session_key(scope, sid), (None,))[0] == digest
        }
        dirty_sessions = sorted(sid for sid in watermarks if sid not in unchanged_wm)
        raw_messages, bad = read_messages(db, columns, session_ids=dirty_sessions) if dirty_sessions else ([], 0)
    except (OSError, ValueError, sqlite3.Error):
        return None
    finally:
        db.close()

    if bad:
        issues.append("opencode_malformed_message")
    chosen, ambiguous = merge_messages(raw_messages)
    if ambiguous:
        issues.append("opencode_equal_revision_conflict")

    wm_skipped_messages = sum(prior_wms[_scoped_session_key(scope, sid)][2] for sid in unchanged_wm)

    def write_watermarks(connection, unchanged_fp, records, session_issues):
        # Only cache watermarks for clean dirty sessions (no malformed/ambiguous issues in batch).
        if not dirty_sessions or bad or ambiguous:
            return
        counts_by_sid: dict[str, int] = {}
        for m in chosen:
            counts_by_sid[m.row.session_id] = counts_by_sid.get(m.row.session_id, 0) + 1
        wm_rows = [
            (
                SESSION_WATERMARK_RECORD,
                _scoped_session_key(scope, sid),
                json.dumps([
                    current_wms[sid],
                    sorted(set(
                        records[_scoped_session_key(scope, sid)][1]
                        if sid in unchanged_fp
                        else session_issues.get(sid, [])
                    )),
                ]),
                counts_by_sid.get(sid, 0),
            )
            for sid in dirty_sessions
            if sid not in force_full
        ]
        if wm_rows:
            connection.executemany(_CACHE_UPSERT_SQL, wm_rows)

    return _persist_granular_sessions(
        database_path=database_path,
        pricing=pricing,
        scope=scope,
        messages=chosen,
        cumulative=cumulative,
        snapshots=snapshots,
        legacy_results=legacy_results,
        issues=issues,
        formats=formats,
        extra_skipped_messages=wm_skipped_messages,
        extra_skipped_sessions=len(unchanged_wm),
        on_finalize=write_watermarks,
    )


def _session_fingerprints(messages, pricing, snapshots: dict | None = None, *, scope: str = "") -> dict:
    """Per session: its messages, the prices, and its cumulative totals.

    A session's messages reconcile against the coarse rows the cumulative
    step writes from its totals, so a change in those totals changes its
    fingerprint and only that session is read again.
    """
    import hashlib

    grouped = {}
    for message in messages:
        grouped.setdefault(message.row.session_id, []).append(message)
    from spend_app.adapters.opencode_schema import PARSER_VERSION
    overrides = json.dumps(sorted((TOOL_KEY_OVERRIDES.get() or {}).items()), separators=(",", ":"))
    prices = _pricing_digest(pricing) + ":" + PARSER_VERSION + ":" + scope + ":" + overrides
    fingerprints = {}
    for session, group in grouped.items():
        digest = hashlib.blake2b(prices.encode("utf-8"), digest_size=16)
        for message in sorted(group, key=lambda item: item.row.raw_id):
            digest.update(repr(message).encode("utf-8"))
        for snapshot in sorted((snapshots or {}).get(session, ()), key=lambda item: (item.provider_id, item.model_id)):
            digest.update(repr(snapshot).encode("utf-8"))
        fingerprints[session] = (digest.hexdigest(), len(group))
    return fingerprints


def ingest(*, database_path, pricing, source_database):
    from spend_app.adapters import unchanged
    path = Path(source_database)
    if not path.exists():
        raise ValueError("OpenCode location is missing or moved.")
    cache_key, current, replayed = unchanged.check(
        database_path, "opencode_local", path, lambda: list(opencode_files(path)), pricing)
    if replayed is not None:
        if "historicalCorrections" in replayed:
            replayed["historicalCorrections"] = 0
        return replayed
    result = _collect(database_path=database_path, pricing=pricing, path=path)
    if not result.get("historicalRepairPending"):
        unchanged.remember(database_path, "opencode_local", cache_key, current, result)
    return result


def _collect(*, database_path, pricing, path):
    fast = _try_collect_watermarked(database_path=database_path, pricing=pricing, path=path)
    if fast is not None:
        return fast
    messages, cumulative, issues, formats = read_source(path)
    legacy_results, snapshots = _collect_cumulative(
        database_path=database_path, pricing=pricing, cumulative=cumulative, issues=issues
    )
    if cumulative and not legacy_results and not messages:
        raise ValueError("OpenCode cumulative source could not be read.")
    if not messages and cumulative:
        return combine_results(legacy_results, issues=issues, formats=formats)
    return _persist_granular_sessions(
        database_path=database_path,
        pricing=pricing,
        scope=_session_scope(database_path, path),
        messages=messages,
        cumulative=cumulative,
        snapshots=snapshots,
        legacy_results=legacy_results,
        issues=issues,
        formats=formats,
        invalidate_on_unknown_cumulative=True,
    )
