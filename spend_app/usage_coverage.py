"""Read-only local collection evidence. Counts never imply a provider invoice."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from spend_app import ingest_standing
from spend_app.adapters.common import stable_id
from spend_app.diagnostics import LOCAL_PATHS, _public_model_name
from spend_app.source_health import PARSER_REASONS
from spend_app.timeutil import epoch_micros, from_epoch_micros, iso_utc, parse_utc

CLAUDE_REASONS_KEY = "coverage.claude.reasons.v1"
READ_KEY = "coverage.read.v1:"
READ_FIELDS = (
    "observations",
    "calls",
    "merged",
    "unresolved",
    "newCalls",
    "correctedCalls",
    "duplicateRows",
    "ignoredFiles",
    "readIssues",
)
COUNTS = (
    "events",
    "tokens",
    "pricedEvents",
    "pendingRateEvents",
    "pendingRateTokens",
    "incompleteEvents",
)


def _reasons(connection):
    row = connection.execute(
        "SELECT value FROM app_meta WHERE key=?", (CLAUDE_REASONS_KEY,)
    ).fetchone()
    try:
        obj = json.loads(row[0]) if row else {}
    except (ValueError, TypeError):
        return {}
    return obj if isinstance(obj, dict) else {}


def remember_read(connection, source, **counts):
    """Last non-empty read, not a lifetime total. Never persist file names or raw IDs."""
    from spend_app.db import TOOL_KEY_OVERRIDES, utc_now

    if TOOL_KEY_OVERRIDES.get() or not any(counts.values()):
        return
    safe = {key: counts[key] for key in READ_FIELDS if key in counts}
    safe["at"] = utc_now()
    connection.execute(
        "INSERT INTO app_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (READ_KEY + source, json.dumps(safe, separators=(",", ":"))),
    )


def _last_read(connection, source):
    row = connection.execute(
        "SELECT value FROM app_meta WHERE key=?", (READ_KEY + source,)
    ).fetchone()
    if not row:
        return None
    try:
        obj = json.loads(row[0])
        if not isinstance(obj, dict) or not isinstance(obj.get("at"), str):
            return None
        at = parse_utc(obj["at"])
    except (ValueError, TypeError):
        return None
    if at is None:
        return None
    return {
        "at": iso_utc(at),
        **{k: obj[k] for k in READ_FIELDS if type(obj.get(k)) is int and obj[k] >= 0},
    }


def _safe_counts(counts):
    if not isinstance(counts, dict):
        return {}
    return {
        k: v
        for k, v in counts.items()
        if k in PARSER_REASONS and type(v) is int and v > 0
    }


def update_claude_reasons(connection, standing, changes):
    """Track only files with standing issues, by opaque cache-key hash.

    Prior builds kept one count per file. Classify those counts on the next
    normal parse rather than reopening every unchanged transcript at startup.
    """
    previous = _reasons(connection)
    current = {}
    for key, count in standing.items():
        hashed = stable_id("claude-coverage", key)
        reasons = _safe_counts(changes.get(key, previous.get(hashed)))
        current[hashed] = (
            reasons if sum(reasons.values()) == count else {"other": count}
        )
    if current == previous:
        return
    if not current:
        connection.execute("DELETE FROM app_meta WHERE key=?", (CLAUDE_REASONS_KEY,))
        return
    connection.execute(
        "INSERT INTO app_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (
            CLAUDE_REASONS_KEY,
            json.dumps(current, sort_keys=True, separators=(",", ":")),
        ),
    )


def _recording(connection, source):
    row = connection.execute(
        "SELECT status,finished_at,error FROM ingest_runs WHERE source=? ORDER BY id DESC LIMIT 1",
        (source,),
    ).fetchone()
    if not row:
        return {"lastRead": None, "lastSuccessfulRead": None, "collection": "never"}
    status, finished, reason = row
    # A successful parse with no effective card has a separate pricing signal.
    if (
        status == "partial"
        and (reason or "").startswith("Unpriced models: ")
        and ";" not in reason
    ):
        status = "recorded"
    if status not in {"running", "success", "partial", "recorded", "skipped", "failed"}:
        status = "unknown"
    stamp = parse_utc(finished) if finished else None
    success = stamp if status in {"success", "recorded"} else None
    if not success:
        last = connection.execute(
            "SELECT finished_at FROM ingest_runs WHERE source=? AND (status='success' "
            "OR (status='partial' AND error GLOB 'Unpriced models: *' AND instr(error,';')=0)) "
            "AND finished_at IS NOT NULL ORDER BY id DESC LIMIT 1",
            (source,),
        ).fetchone()
        success = parse_utc(last[0]) if last else None
    return {
        "lastRead": iso_utc(stamp) if stamp else None,
        "lastSuccessfulRead": iso_utc(success) if success else None,
        "collection": status,
    }


def _sync_state(connection, now):
    """Only export the timestamp and pending flag, never connection details."""
    from spend_app.setup_wizard import read_setup_state

    state = read_setup_state(connection)
    config = state["spokeConfig"]
    if state.get("role") != "spoke" or not config.get("enabled"):
        return None
    last = parse_utc(config.get("lastSyncAt"))
    return {
        "lastSyncAt": iso_utc(last) if last else None,
        "ageSeconds": max(0, int((now - last).total_seconds())) if last else None,
        "pending": bool(config.get("usageChangesPending")),
    }


def _changed_batches(connection):
    """Most recent retained batch with source-local changes, across profiles.

    Older databases know only the legacy insert count. It may include
    other sources' repricing, so it cannot substantiate a changed batch.
    """
    if not any(
        col[1] == "usage_rows_changed"
        for col in connection.execute("PRAGMA table_info(ingest_runs)")
    ):
        return {}
    rows = connection.execute(
        "SELECT source,finished_at,usage_rows_changed FROM ingest_runs "
        "WHERE id IN (SELECT MAX(id) FROM ingest_runs "
        "WHERE usage_rows_changed>0 AND status IN ('success','partial') GROUP BY source)"
    )
    return {
        source: {"at": iso_utc(at), "rows": n}
        for source, stamp, n in rows
        if type(n) is int and (at := parse_utc(stamp)) is not None
    }


def local_coverage(
    connection: sqlite3.Connection, *, now: datetime, days: int = 7
) -> dict:
    """Use half-open time bounds. Synced computers and organization feeds are separate."""
    if type(days) is not int or not 1 <= days <= 366:
        raise ValueError("Choose a coverage window between 1 and 366 days.")
    end = now.astimezone(UTC)
    start = end - timedelta(days=days)
    bounds = (epoch_micros(start), epoch_micros(end))
    groups = defaultdict(Counter)
    models = defaultdict(list)
    newest = {}
    filters = "occurred_epoch_us>=? AND occurred_epoch_us<? AND raw_id NOT GLOB 'm:*'"
    for table, complete, unclassified in (
        ("usage_events", "1", "0"),
        (
            "unpriced_usage_events",
            "telemetry_complete AND unclassified_tokens=0",
            "unclassified_tokens",
        ),
    ):
        staged = table == "unpriced_usage_events"
        model_expr = "model_key" if staged else "NULL"
        # Older databases can still have a staged copy of a priced row.
        # Use the same precedence as the primary usage projection.
        unique = (
            " AND NOT EXISTS (SELECT 1 FROM usage_events p WHERE p.raw_id = e.raw_id)"
            if staged
            else ""
        )
        rows = connection.execute(
            f"SELECT source,{model_expr},{complete},COUNT(*),"
            f"SUM(MAX(input_tokens,cached_input_tokens)+cache_write_tokens+output_tokens+{unclassified}),MAX(occurred_epoch_us) "
            f"FROM {table} e WHERE {filters}{unique} GROUP BY 1,2,3",
            bounds,
        )
        for source, model, ok, events, tokens, stamp in rows:
            if source not in LOCAL_PATHS:
                continue
            counts = groups[source]
            counts["events"] += events
            counts["tokens"] += tokens
            newest[source] = max(stamp, newest.get(source, stamp))
            if not staged:
                counts["pricedEvents"] += events
            elif not ok:
                counts["incompleteEvents"] += events
            else:
                counts["pendingRateEvents"] += events
                counts["pendingRateTokens"] += tokens
                models[source].append(
                    {
                        "model": _public_model_name(model),
                        "events": events,
                        "tokens": tokens,
                    }
                )

    standing = ingest_standing.read_all(connection)
    changed = _changed_batches(connection)
    sources = []
    total = Counter()
    for source in sorted(LOCAL_PATHS):
        counts = groups[source]
        total.update(counts)
        report = {
            "source": source,
            **{k: counts[k] for k in COUNTS},
            **_recording(connection, source),
            "lastEvent": iso_utc(from_epoch_micros(newest[source]))
            if source in newest
            else None,
            "missingRates": sorted(
                models[source], key=lambda x: (-x["tokens"], x["model"])
            )[:10],
        }
        facts = standing.get(source, [])
        last = _last_read(connection, source)
        if last is not None:
            report["lastChangedRead"] = last
        if source in changed:
            report["lastChangedBatch"] = changed[source]
        if facts:
            report["standing"] = [
                {"kind": item["kind"], "count": item["count"]}
                for item in facts
                if item.get("kind")
                in {
                    ingest_standing.QUARANTINED_LINES,
                    ingest_standing.AMBIGUOUS_SESSIONS,
                    ingest_standing.UNVERIFIED_SWITCHES,
                }
                and type(item.get("count")) is int
            ]
        if source == "claude_local":
            tally = Counter()
            for reasons in _reasons(connection).values():
                tally.update(_safe_counts(reasons))
            if tally:
                report["reasons"] = dict(tally)
        sources.append(report)
    return {
        "scope": "local",
        "sync": _sync_state(connection, end),
        "days": days,
        "from": iso_utc(start),
        "to": iso_utc(end),
        "total": {key: total[key] for key in COUNTS},
        "sources": sources,
    }


def pricing_preview(connection, pricing, *, start: datetime, end: datetime):
    """Quote only complete staged local tokens covered by an effective rate."""
    from spend_app.pricing import UnpricedModelError

    amount = Decimal(0)
    events = tokens = 0
    for row in connection.execute(
        "SELECT source,model_key,occurred_at,input_tokens,cached_input_tokens,cache_write_tokens,"
        "cache_write_1h_tokens,output_tokens FROM unpriced_usage_events e "
        "WHERE occurred_epoch_us>=? AND occurred_epoch_us<? AND raw_id NOT GLOB 'm:*' "
        "AND telemetry_complete=1 AND unclassified_tokens=0 "
        "AND NOT EXISTS (SELECT 1 FROM usage_events p WHERE p.raw_id=e.raw_id)",
        (epoch_micros(start), epoch_micros(end)),
    ):
        source, model, stamp, inp, cached, writes, hour, out = row
        when = parse_utc(stamp)
        if source not in LOCAL_PATHS or when is None or not (inp + writes + out):
            continue
        try:
            value = pricing.compute(
                model_key=model,
                occurred_at=when,
                input_tokens=inp,
                cached_input_tokens=cached,
                cache_write_tokens=writes,
                cache_write_1h_tokens=hour,
                output_tokens=out,
            )
        except (ValueError, UnpricedModelError):
            continue
        events += 1
        tokens += inp + writes + out
        amount += value
    return {
        "events": events,
        "tokens": tokens,
        "apiEquivalentUsd": str(amount) if events else None,
    }


def preview_calls(connection, source: str, location: str) -> dict:
    """Explicit local selection only. No cache mutation, sync, secret lookup or collection."""
    from spend_app.adapters import copilot_local, qoder_local
    from spend_app.adapters.call_reconcile import reconcile_calls
    from spend_app.connection_paths import (
        Inspector,
        SampleLimit,
        approved,
        source_files,
    )
    from spend_app.providers import REGISTRY

    meta = REGISTRY.get(source).connection
    root = Path(Inspector().normalize(location, meta))
    if source in ("claude_local", "codex_local"):
        return _preview_transcripts(connection, source, root)
    adapter = {"copilot_local": copilot_local, "qoder_local": qoder_local}[source]
    result = {
        "source": source,
        "files": 0,
        "observations": 0,
        "unreadableFiles": 0,
        "unusable": 0,
        "limited": False,
        "newCalls": 0,
        "correctedCalls": 0,
        "duplicateRows": 0,
    }
    issues = []
    observations = []
    with approved(root):
        try:
            for path in source_files(root, meta.suffix, budget=20000):
                if len(observations) >= 100000:
                    result["limited"] = True
                    break
                try:
                    _, calls, health = adapter._read_calls(path)
                except OSError:
                    result["unreadableFiles"] += 1
                    continue
                result["files"] += 1
                result["unusable"] += health.quarantined + health.skipped
                issues.extend(health.issues)
                if len(observations) + len(calls) > 100000:
                    result["limited"] = True
                    break
                observations.extend(calls)
        except SampleLimit:
            result["limited"] = True
    result["observations"] = len(observations)
    merged = reconcile_calls(observations, issues, connection, preview=result)
    result["calls"] = len(merged)
    result["issues"] = sorted(set(issues))
    return result


def _preview_transcripts(connection, source, root):
    """Count projected identities only. Never treat a missing match as confirmed loss."""
    from spend_app.adapters import claude_local, codex_local
    from spend_app.adapters.event_identity import (
        _alias_key,
        _identity_key,
        stored_event,
    )
    from spend_app.adapters.usage_repair import read_meta
    from spend_app.connection_paths import (
        SampleLimit,
        approved,
        source_file_entries,
        transcript_patterns,
    )

    patterns = transcript_patterns(source, root)
    claude = source == "claude_local"
    skip = claude_local._CLAUDE_SKIP_DIRS if claude else frozenset()
    tally = Counter()
    seen = set()
    reasons = Counter()
    limited = False
    with approved(root, patterns=patterns):
        try:
            for path, stat in source_file_entries(
                root, patterns, budget=20000, skip_dirs=skip
            ):
                if stat is None:
                    tally["unreadableFiles"] += 1
                    continue
                if claude and claude_local._is_workflow_journal(path):
                    tally["excludedFiles"] += 1
                    continue
                if len(seen) >= 100000:
                    limited = True
                    break
                try:
                    if claude:
                        codes = Counter()
                        _, rows, *_ = claude_local._parse_for_ingest(
                            path, stat, None, reasons=codes
                        )
                        reasons.update(codes)
                    else:
                        session, rows, health = codex_local.parse_file_with_health(path)
                        reasons.update(health.reason_counts)
                        if not session.get("supported_origin"):
                            tally["excludedFiles"] += 1
                            continue
                except OSError:
                    tally["unreadableFiles"] += 1
                    continue
                tally["files"] += 1
                for event in rows:
                    key = event.row.raw_id
                    canonical = (
                        read_meta(connection, _alias_key(source, key), None) or key
                    )
                    meta = read_meta(connection, _identity_key(source, canonical), {})
                    target = meta.get("raw_id", canonical)
                    if target in seen:
                        tally["repeatedObservations"] += 1
                        continue
                    seen.add(target)
                    saved = stored_event(connection, target)
                    tally[
                        "matched"
                        if saved and saved["source"] == source
                        else "unmatched"
                    ] += 1
        except SampleLimit:
            limited = True
    keys = (
        "files",
        "matched",
        "unmatched",
        "repeatedObservations",
        "excludedFiles",
        "unreadableFiles",
    )
    return {
        "source": source,
        "limited": limited,
        "reasons": dict(reasons),
        **{key: tally[key] for key in keys},
    }
