"""Equivalence tests for Wave-3 adapter deduplications vs baseline (7c90b0d).

Proves exact behavioral and SQLite-state equivalence between the verbatim
7c90b0d baseline implementations (embedded below) and the refactored working-tree
implementations across all five Wave-3 candidates:

1. Candidate #4  - ``file_cache.ingest_jsonl`` (``codex_local._ingest``, ``muse_local._ingest``)
2. Candidate #11 - ``report_pages`` helpers & ``collect_and_persist_admin`` (``anthropic_admin``, ``openai_admin``)
3. Candidate #22 - ``opencode_granular`` (``_persist_granular_sessions``, ``_try_collect_watermarked``, ``_collect``)
4. Candidate #26 - ``opencode_local`` (``plan_rows``, ``_ingest_cumulative``)
5. Candidate #28 - ``claude_local`` (``_parse_for_ingest`` / ``_stream_jsonl_into``)
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import random
import sqlite3

import httpx
import pytest

from spend_app import __version__, connection_paths, db, organization_store
from spend_app.adapters import (
    anthropic_admin,
    claude_local,
    codex_local,
    file_cache,
    muse_local,
    openai_admin,
    opencode_granular,
    opencode_local,
    report_pages,
    unchanged,
)
from spend_app.adapters.common import (
    CostRow,
    UsageRow,
    failed_result,
    persist_rows,
    public_error,
    skipped_result,
    stable_id,
)
from spend_app.adapters.event_identity import Observation
from spend_app.adapters.local_common import open_binary_read_only, parse_iso_time, sqlite_read_only
from spend_app.adapters.opencode_schema import (
    merge_messages,
    read_messages,
    read_session_watermarks,
    recognize,
    schema_columns,
)
from spend_app.connection_paths import APPROVED_ROOT, _resolve, adapter_files, opencode_files, stat_path
from spend_app.db import (
    TOOL_KEY_OVERRIDES,
    backup_database,
    connect,
    initialize,
    record_coverage_gap,
    upsert_session,
    write_opencode_progress,
)
from spend_app.organization import (
    clean_context_window,
    clean_request_count,
    organization_scope,
    scoped_raw_id,
)
from spend_app.organization_store import (
    UNCONFIRMED_SCOPE_REASON,
    confirm_for_run,
    confirmed_this_run,
    remember_scope,
    remove_unscoped_twins,
    unconfirmed_scope,
)
from spend_app.pricing import Price, PricingEngine
from spend_app.source_health import SourceHealth, parse_jsonl_record
from spend_app.timeutil import iso_utc as _iso


# ---------------------------------------------------------------------------
# Shared harness: pricing, DB reset/snapshot, cache isolation, stat preservation
# ---------------------------------------------------------------------------

_WALL_CLOCK_COLUMNS: dict[str, frozenset[str]] = {
    "usage_events": frozenset({"ingested_at"}),
    "unpriced_usage_events": frozenset({"ingested_at"}),
    "provider_cost_buckets": frozenset({"ingested_at"}),
    "ingest_runs": frozenset({"started_at", "finished_at"}),
    "coverage_gap_events": frozenset(),
    "pricing_gap_events": frozenset(),
    "pricing_gaps": frozenset(),
    "sessions": frozenset(),
    "opencode_session_progress": frozenset(),
    "usage_keys": frozenset(),
    "app_meta": frozenset(),
    "ingest_file_cache": frozenset(),
}

_TABLE_ORDER_BY: dict[str, str] = {
    "usage_events": "id",
    "unpriced_usage_events": "id",
    "provider_cost_buckets": "id",
    "ingest_runs": "id",
    "coverage_gap_events": "rowid",
    "pricing_gap_events": "rowid",
    "pricing_gaps": "rowid",
    "sessions": "rowid",
    "opencode_session_progress": "rowid",
    "usage_keys": "kind, source, digest",
    "app_meta": "key",
    "ingest_file_cache": "source, cache_key",
}


def _build_test_pricing() -> PricingEngine:
    t0 = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)

    def _p(
        model_key: str,
        *,
        provider: str,
        inp: str = "2.5",
        cached: str = "0.25",
        write: str = "3.0",
        write_1h: str = "5.0",
        out: str = "10.0",
        aliases: tuple[str, ...] = (),
        long_thresh: int | None = None,
    ) -> Price:
        return Price(
            model_key=model_key,
            input_per_mtok=Decimal(inp),
            cached_input_per_mtok=Decimal(cached),
            cache_write_per_mtok=Decimal(write),
            cache_write_1h_per_mtok=Decimal(write_1h),
            output_per_mtok=Decimal(out),
            long_context_threshold=long_thresh,
            long_input_multiplier=Decimal("2"),
            long_output_multiplier=Decimal("1.5"),
            effective_from=t0,
            effective_to=None,
            source_url=f"https://example.invalid/{model_key}",
            aliases=aliases,
            provider=provider,
            is_exact=True,
        )

    return PricingEngine(
        [
            _p("gpt-5", provider="openai", aliases=("gpt-5.6-sol",)),
            _p("gpt-5-mini", provider="openai", inp="0.5", out="2.0"),
            _p("claude-sonnet-4-5", provider="anthropic", aliases=("claude-sonnet-5",), long_thresh=200_000),
            _p("claude-opus-4-5", provider="anthropic", inp="5.0", out="25.0"),
            _p("muse:muse-ember-1.0", provider="muse"),
            _p("muse:alpha", provider="muse", inp="1.0", out="4.0"),
            _p("opencode:glm-5", provider="opencode"),
            _p("opencode:alpha", provider="opencode"),
            _p("opencode-go:glm-5", provider="opencode-go"),
        ]
    )


def _reset_all_caches(db_path: Path) -> None:
    file_cache.clear_cache(db_path)
    codex_local.clear_cache()
    muse_local.clear_cache()
    claude_local.clear_cache()
    unchanged.reset_state()
    organization_store._CONFIRMED_THIS_RUN.clear()
    db._clear_database_caches(db_path)


def _unlink_db_and_sidecars(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)


def _restore_work_db(seed_db: Path, work_db: Path) -> None:
    _reset_all_caches(work_db)
    _unlink_db_and_sidecars(work_db)
    backup_database(seed_db, work_db)


def _normalise_standing_clock(row: dict) -> dict:
    """The standing tally's first-seen stamp is wall clock, not compared state."""
    key = str(row.get("key", ""))
    if not key.startswith("ingest.standing.v1:"):
        return row
    try:
        items = json.loads(row["value"])
    except (TypeError, ValueError):
        return row
    for item in items:
        if isinstance(item, dict) and "firstSeenAt" in item:
            item["firstSeenAt"] = "<clock>"
    return {**row, "value": json.dumps(items, sort_keys=True)}


def _snapshot_tables(db_path: Path) -> dict[str, list[dict] | None]:
    snap: dict[str, list[dict] | None] = {}
    with connect(db_path) as conn:
        existing = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        for table, ignored in _WALL_CLOCK_COLUMNS.items():
            if table not in existing:
                snap[table] = None
                continue
            order_by = _TABLE_ORDER_BY[table]
            rows = [
                {k: v for k, v in dict(row).items() if k not in ignored}
                for row in conn.execute(f"SELECT * FROM {table} ORDER BY {order_by}").fetchall()
            ]
            if table == "app_meta":
                rows = [_normalise_standing_clock(row) for row in rows]
            snap[table] = rows
    return snap


def _assert_snapshots_equal(base_snap: dict, curr_snap: dict) -> None:
    assert set(base_snap) == set(curr_snap)
    for table in _WALL_CLOCK_COLUMNS:
        assert curr_snap[table] == base_snap[table], f"DB mismatch in table {table}"


def _write_preserving_stat(path: Path, data: bytes, orig_stat: os.stat_result | None = None) -> os.stat_result:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if orig_stat is not None:
        os.utime(path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
    return path.stat()


# ---------------------------------------------------------------------------
# Candidate #4: file_cache.ingest_jsonl vs 7c90b0d codex_local & muse_local
# ---------------------------------------------------------------------------


def _baseline_codex_ingest(*, database_path: Path, pricing: PricingEngine, session_glob: str) -> dict:
    """Exact baseline from git show 7c90b0d:spend_app/adapters/codex_local.py:_ingest."""
    from spend_app.adapters.codex_records import PARSER_VERSION
    from spend_app.adapters.event_identity import reconcile
    from spend_app.connection_paths import cache_identity, file_signature

    initialize(database_path)
    file_cache.warm(database_path, codex_local.SOURCE, codex_local._FILE_SIGNATURES, codex_local._FILE_COUNTS)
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
            file_cache.save(connection, codex_local.SOURCE, [*cacheable(), *((key, signature, 0, 0) for key, signature in empty)])

        results.append(
            persist_rows(
                database_path=database_path,
                pricing=pricing,
                source=codex_local.SOURCE,
                usage_rows=usage_rows,
                prepare=(lambda connection, rows: reconcile(connection, observations, issues)) if observations else None,
                finalize=finalize,
                issues=issues,
            )
        )
        for cache_key, signature, count, _unusable in cacheable():
            codex_local._FILE_SIGNATURES[cache_key] = signature
            codex_local._FILE_COUNTS[cache_key] = count

    paths_resolved = bool(APPROVED_ROOT.get())
    resolved_parents: dict[Path, Path] = {}
    unreadable: list[str] = []
    file_names = sorted(connection_paths.adapter_files(session_glob, unreadable=unreadable))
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
        cached = codex_local._FILE_SIGNATURES.get(cache_key)
        try:
            signature = cached if file_cache.unchanged(cached, stat) else file_signature(path, stat)
        except OSError:
            issues.append("codex_file_unavailable")
            continue
        if cached == signature:
            skipped_files += 1
            confirmed_events += codex_local._FILE_COUNTS.get(cache_key, 0)
            continue
        try:
            session, events, health = codex_local.parse_file_with_health(path)
        except OSError:
            issues.append("codex_file_unavailable")
            continue
        quarantined += health.quarantined + health.skipped
        if health.partial:
            issues.append("codex_partial_source_metadata")
        if not session:
            issues.append("codex_session_metadata_missing")
            codex_local._FILE_SIGNATURES[cache_key] = signature
            batch["empty"].append((cache_key, signature))
            continue
        if not session.get("supported_origin", session.get("originator") in codex_local.SUPPORTED_ORIGINATORS):
            skipped_originator += 1
            issues.append("codex_unsupported_originator")
            key = "unsupported_originator"
            originator_files[key] = originator_files.get(key, 0) + 1
            codex_local._FILE_SIGNATURES[cache_key] = signature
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
    flush()
    result = file_cache.merge_results(results)
    result["files"] = parsed_files
    result["filesSkippedUnchanged"] = skipped_files
    result["filesSkippedOriginator"] = skipped_originator
    result["filesByOriginator"] = originator_files
    result["unsupportedOriginators"] = sorted(
        key for key in originator_files if key not in codex_local.SUPPORTED_ORIGINATORS
    )
    result["quarantined"] = result.get("quarantined", 0) + quarantined
    result["eventsSeen"] = parsed_events + confirmed_events
    result["eventsAccepted"] = result.get("eventsAccepted", 0) + confirmed_events
    result["issues"] = sorted(set(issues))
    return result


def _baseline_muse_ingest(*, database_path: Path, pricing: PricingEngine, session_glob: str) -> dict:
    """Exact baseline from git show 7c90b0d:spend_app/adapters/muse_local.py:_ingest."""
    from spend_app.adapters.muse_records import PARSER_VERSION
    from spend_app.connection_paths import cache_identity, file_signature

    initialize(database_path)
    file_cache.warm(database_path, muse_local.SOURCE, muse_local._FILE_SIGNATURES, muse_local._FILE_COUNTS)
    empty_files: list = []
    parsed_files = 0
    parsed_events = 0
    confirmed_events = 0
    issues = []
    duplicates_removed = 0
    skipped_files = 0
    quarantined = 0
    usage_rows: list[UsageRow] = []
    session_rows: list[dict] = []
    pending_signatures: list[tuple[str, tuple[int, int], int, bool]] = []
    unreadable: list[str] = []
    file_names = sorted(connection_paths.adapter_files(session_glob, unreadable=unreadable))
    issues.extend(f"muse_folder_{kind}" for kind in unreadable)
    for file_name in file_names:
        path = Path(file_name)
        try:
            stat = stat_path(path)
        except OSError:
            continue
        cache_key = cache_identity(database_path, path, PARSER_VERSION)
        cached = muse_local._FILE_SIGNATURES.get(cache_key)
        try:
            signature = cached if file_cache.unchanged(cached, stat) else file_signature(path, stat)
        except OSError:
            issues.append("muse_file_unavailable")
            continue
        if muse_local._FILE_SIGNATURES.get(cache_key) == signature:
            skipped_files += 1
            confirmed_events += muse_local._FILE_COUNTS.get(cache_key, 0)
            continue
        try:
            session, events, health = muse_local.parse_file_with_health(path)
        except OSError:
            issues.append("muse_file_unavailable")
            continue
        raw_usage_lines = health.parsed
        if health.partial:
            issues.append("muse_partial_source_metadata")
        quarantined += health.quarantined + health.skipped
        if not session:
            muse_local._FILE_SIGNATURES[cache_key] = signature
            empty_files.append((cache_key, signature))
            continue
        parsed_files += 1
        duplicates_removed += max(0, raw_usage_lines - len(events))
        parsed_events += len(events)
        latest_time: datetime | None = None
        latest_model: str | None = None
        for row in events:
            usage_rows.append(row)
            latest_time = row.occurred_at
            latest_model = row.model_key
        if latest_time and latest_model:
            session_rows.append(
                {
                    "session_id": session["id"],
                    "project": session["project"],
                    "started_at": _iso(session["started_at"]),
                    "ended_at": _iso(latest_time),
                    "model_key": latest_model,
                }
            )
        pending_signatures.append((cache_key, signature, len(events), not (health.partial or health.quarantined or health.skipped)))

    def cacheable():
        return [(key, signature, count, 0) for key, signature, count, file_clean in pending_signatures if not issues or file_clean]

    def finalize(connection):
        for session in session_rows:
            upsert_session(
                connection,
                session_id=session["session_id"],
                tool_key="muse",
                project=session["project"],
                started_at=session["started_at"],
                ended_at=session["ended_at"],
                model_key=session["model_key"],
            )
        file_cache.save(connection, muse_local.SOURCE, [*cacheable(), *((key, signature, 0, 0) for key, signature in empty_files)])

    result = persist_rows(
        database_path=database_path,
        pricing=pricing,
        source=muse_local.SOURCE,
        usage_rows=usage_rows,
        finalize=finalize,
        issues=issues,
    )
    for cache_key, signature, count, _unusable in cacheable():
        muse_local._FILE_SIGNATURES[cache_key] = signature
        muse_local._FILE_COUNTS[cache_key] = count
    result["files"] = parsed_files
    result["filesSkippedUnchanged"] = skipped_files
    result["eventsSeen"] = parsed_events + confirmed_events
    result["eventsAccepted"] = result.get("eventsAccepted", 0) + confirmed_events
    result["issues"] = sorted(set(issues))
    result["duplicatesRemoved"] = duplicates_removed
    result["quarantined"] = result.get("quarantined", 0) + quarantined
    return result


def _codex_jsonl(
    session_id: str,
    *,
    originator: str = "codex_cli_rs",
    model: str = "gpt-5.6-sol",
    cwd: str = "/work/proj-a",
    events: list[tuple[str, int, int, int, int]],
    include_meta: bool = True,
    malformed_lines: int = 0,
    bad_token_lines: int = 0,
) -> str:
    lines: list[str] = []
    if include_meta:
        lines.append(
            json.dumps(
                {
                    "type": "session_meta",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "payload": {
                        "id": session_id,
                        "originator": originator,
                        "cwd": cwd,
                        "model": model,
                    },
                }
            )
        )
    if events:
        lines.append(
            json.dumps(
                {
                    "type": "turn_context",
                    "timestamp": "2026-06-01T10:00:01Z",
                    "payload": {"turn_id": f"{session_id}-t1", "model": model},
                }
            )
        )
    for idx, (ts, inp, cached, write, out) in enumerate(events):
        lines.append(
            json.dumps(
                {
                    "type": "event_msg",
                    "timestamp": ts,
                    "payload": {
                        "type": "token_count",
                        "request_id": f"{session_id}-req-{idx}",
                        "info": {
                            "last_token_usage": {
                                "input_tokens": inp,
                                "cached_input_tokens": cached,
                                "cache_write_input_tokens": write,
                                "output_tokens": out,
                                "total_tokens": inp + write + out,
                            }
                        },
                    },
                }
            )
        )
    for m in range(malformed_lines):
        lines.append(f"{{bad-json-{m}")
    for b in range(bad_token_lines):
        lines.append(
            json.dumps(
                {
                    "type": "event_msg",
                    "timestamp": f"2026-06-01T10:59:0{b}Z",
                    "payload": {"type": "token_count", "info": "not-a-dict"},
                }
            )
        )
    return "\n".join(lines) + ("\n" if lines else "")


def _muse_jsonl(
    session_id: str,
    *,
    model: str = "muse-ember-1.0",
    cwd: str = "/work/muse-proj",
    events: list[tuple[str, int, int, int, int, str | None]],
    duplicate_lines: int = 0,
    malformed_lines: int = 0,
    missing_time_lines: int = 0,
    non_turn_lines: int = 0,
) -> str:
    lines: list[str] = []
    for idx, (ts, inp, cached, write, out, ev_id) in enumerate(events):
        rec = {
            "event_id": ev_id or f"{session_id}-ev-{idx}",
            "session_id": session_id,
            "timestamp": ts,
            "model": model,
            "cwd": cwd,
            "usage": {
                "input_tokens": inp,
                "cached_tokens": cached,
                "cache_write_tokens": write,
                "output_tokens": out,
            },
        }
        lines.append(json.dumps(rec))
    for d in range(duplicate_lines):
        lines.append(
            json.dumps(
                {
                    "event_id": f"{session_id}-dup-{d}",
                    "session_id": session_id,
                    "timestamp": "2026-06-02T12:00:00Z",
                    "model": model,
                    "kind": "tool_output",
                }
            )
        )
    for n in range(non_turn_lines):
        lines.append(
            json.dumps(
                {
                    "event_id": f"{session_id}-nonturn-{n}",
                    "session_id": session_id,
                    "timestamp": "2026-06-02T12:00:01Z",
                    "kind": "context_projection_checkpoint",
                    "usage": {"input_tokens": 9999, "output_tokens": 99},
                }
            )
        )
    for mt in range(missing_time_lines):
        lines.append(
            json.dumps(
                {
                    "event_id": f"{session_id}-notime-{mt}",
                    "session_id": session_id,
                    "model": model,
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                }
            )
        )
    for m in range(malformed_lines):
        lines.append(f"{{corrupt-muse-{m}")
    return "\n".join(lines) + ("\n" if lines else "")


def _run_codex_sequence_equivalence(
    tmp_path: Path,
    monkeypatch,
    sessions_dir: Path,
    session_glob: str,
    *,
    batch_events: int = 5000,
    unreadable_dirs: list[str] | None = None,
    unreadable_file_names: set[str] | None = None,
) -> tuple[list[dict], dict]:
    pricing = _build_test_pricing()
    seed_db = tmp_path / "seed.db"
    work_db = tmp_path / "work.db"
    initialize(seed_db)

    monkeypatch.setattr(file_cache, "BATCH_EVENTS", batch_events)

    if unreadable_dirs is not None:
        real_adapter_files = adapter_files

        def _fake_adapter_files(pattern: str, **kwargs):
            unreadable_out = kwargs.get("unreadable")
            if unreadable_out is not None:
                unreadable_out.extend(unreadable_dirs)
            return real_adapter_files(pattern, **{k: v for k, v in kwargs.items() if k != "unreadable"})

        monkeypatch.setattr(connection_paths, "adapter_files", _fake_adapter_files)

    if unreadable_file_names:
        real_parse = codex_local.parse_file_with_health

        def _failing_parse(path: Path):
            if path.name in unreadable_file_names:
                raise OSError(f"simulated unreadable {path.name}")
            return real_parse(path)

        monkeypatch.setattr(codex_local, "parse_file_with_health", _failing_parse)

    def _run_passes(ingest_fn):
        _restore_work_db(seed_db, work_db)
        try:
            r1 = ingest_fn(database_path=work_db, pricing=pricing, session_glob=session_glob)
            sig1 = dict(codex_local._FILE_SIGNATURES)
            cnt1 = dict(codex_local._FILE_COUNTS)
            snap1 = _snapshot_tables(work_db)

            # Repeat run: hits in-memory cache
            r2 = ingest_fn(database_path=work_db, pricing=pricing, session_glob=session_glob)
            sig2 = dict(codex_local._FILE_SIGNATURES)
            cnt2 = dict(codex_local._FILE_COUNTS)
            snap2 = _snapshot_tables(work_db)

            # Third run after clearing in-memory cache: hits SQLite ingest_file_cache warm()
            file_cache.clear_cache(work_db)
            codex_local.clear_cache()
            r3 = ingest_fn(database_path=work_db, pricing=pricing, session_glob=session_glob)
            sig3 = dict(codex_local._FILE_SIGNATURES)
            cnt3 = dict(codex_local._FILE_COUNTS)
            snap3 = _snapshot_tables(work_db)
            return [r1, r2, r3], [sig1, sig2, sig3], [cnt1, cnt2, cnt3], [snap1, snap2, snap3]
        finally:
            _reset_all_caches(work_db)

    base_res, base_sigs, base_cnts, base_snaps = _run_passes(_baseline_codex_ingest)
    curr_res, curr_sigs, curr_cnts, curr_snaps = _run_passes(codex_local._ingest)

    assert curr_res == base_res
    assert curr_sigs == base_sigs
    assert curr_cnts == base_cnts
    for bs, cs in zip(base_snaps, curr_snaps):
        _assert_snapshots_equal(bs, cs)
    return curr_res, curr_snaps[-1]


def test_codex_ingest_named_edge_cases_equivalence(tmp_path: Path, monkeypatch) -> None:
    sessions_dir = tmp_path / "codex_sessions"
    sessions_dir.mkdir()
    token = APPROVED_ROOT.set(sessions_dir.resolve())
    try:
        # 1. Valid multi-event transcript -> forces multi-batch flush with BATCH_EVENTS=2
        (sessions_dir / "a_valid.jsonl").write_text(
            _codex_jsonl(
                "sess-codex-1",
                events=[
                    ("2026-06-01T10:01:00Z", 1000, 200, 50, 300),
                    ("2026-06-01T10:02:00Z", 1200, 100, 0, 400),
                    ("2026-06-01T10:03:00Z", 800, 0, 25, 150),
                ],
            ),
            encoding="utf-8",
        )
        # 2. Empty file (missing session metadata)
        (sessions_dir / "b_empty.jsonl").write_text("", encoding="utf-8")
        # 3. Unsupported originator (traycer-agents)
        (sessions_dir / "c_traycer.jsonl").write_text(
            _codex_jsonl(
                "sess-codex-traycer",
                originator="traycer-agents",
                events=[("2026-06-01T11:00:00Z", 500, 0, 0, 100)],
            ),
            encoding="utf-8",
        )
        # 4. Partial metadata + malformed line + unpriced model
        (sessions_dir / "d_partial.jsonl").write_text(
            _codex_jsonl(
                "sess-codex-partial",
                model="unpriced-codex-x",
                events=[("2026-06-01T12:00:00Z", 300, 50, 0, 80)],
                malformed_lines=1,
                bad_token_lines=1,
            ),
            encoding="utf-8",
        )
        # 5. Unreadable file (simulated OSError on parse)
        (sessions_dir / "e_unreadable.jsonl").write_text(
            _codex_jsonl("sess-codex-unread", events=[("2026-06-01T13:00:00Z", 100, 0, 0, 50)]),
            encoding="utf-8",
        )

        results, snap = _run_codex_sequence_equivalence(
            tmp_path,
            monkeypatch,
            sessions_dir,
            str(sessions_dir / "*.jsonl"),
            batch_events=2,
            unreadable_dirs=["denied"],
            unreadable_file_names={"e_unreadable.jsonl"},
        )
        assert results[0]["files"] == 2
        assert results[0]["filesSkippedOriginator"] == 1
        assert results[0]["unsupportedOriginators"] == ["unsupported_originator"]
        assert "codex_folder_denied" in results[0]["issues"]
        assert "codex_session_metadata_missing" in results[0]["issues"]
        assert "codex_unsupported_originator" in results[0]["issues"]
        assert "codex_partial_source_metadata" in results[0]["issues"]
        assert "codex_file_unavailable" in results[0]["issues"]
        assert results[1]["filesSkippedUnchanged"] >= 2
        assert len(snap["usage_events"]) == 3
        assert len(snap["unpriced_usage_events"]) == 1
        assert len(snap["ingest_runs"]) > 3  # Multi-batch flush created >1 run on first pass
    finally:
        APPROVED_ROOT.reset(token)


@pytest.mark.parametrize("seed", [1, 7, 42, 99])
def test_codex_ingest_randomized_equivalence(tmp_path: Path, monkeypatch, seed: int) -> None:
    rng = random.Random(seed)
    sessions_dir = tmp_path / "codex_rand"
    sessions_dir.mkdir()
    # Leave APPROVED_ROOT unset on odd seeds to cover _resolve(parent) path caching too.
    token = APPROVED_ROOT.set(sessions_dir.resolve()) if seed % 2 == 0 else None
    try:
        unreadable: set[str] = set()
        for idx in range(12):
            kind = rng.choice(["valid", "valid", "empty", "unsupported", "partial", "unreadable"])
            fname = f"file_{idx:02d}.jsonl"
            path = sessions_dir / fname
            if kind == "empty":
                path.write_text("", encoding="utf-8")
            elif kind == "unsupported":
                path.write_text(
                    _codex_jsonl(
                        f"s-{seed}-{idx}",
                        originator="traycer-agents",
                        events=[("2026-06-05T10:00:00Z", 100, 10, 0, 20)],
                    ),
                    encoding="utf-8",
                )
            elif kind == "unreadable":
                path.write_text("{}", encoding="utf-8")
                unreadable.add(fname)
            else:
                n_ev = rng.randint(1, 4)
                ev = [
                    (
                        f"2026-06-05T10:{idx:02d}:{k:02d}Z",
                        rng.randint(100, 2000),
                        rng.randint(0, 100),
                        rng.choice([0, 25]),
                        rng.randint(20, 500),
                    )
                    for k in range(n_ev)
                ]
                model = rng.choice(["gpt-5.6-sol", "gpt-5-mini", "unpriced-z"])
                path.write_text(
                    _codex_jsonl(
                        f"s-{seed}-{idx}",
                        model=model,
                        events=ev,
                        malformed_lines=1 if kind == "partial" else 0,
                        bad_token_lines=1 if kind == "partial" and rng.random() < 0.5 else 0,
                    ),
                    encoding="utf-8",
                )
        _run_codex_sequence_equivalence(
            tmp_path,
            monkeypatch,
            sessions_dir,
            str(sessions_dir / "*.jsonl"),
            batch_events=2,
            unreadable_file_names=unreadable,
        )
    finally:
        if token is not None:
            APPROVED_ROOT.reset(token)


def _run_muse_sequence_equivalence(
    tmp_path: Path,
    monkeypatch,
    session_glob: str,
    *,
    batch_events: int = 2,
    unreadable_dirs: list[str] | None = None,
    unreadable_file_names: set[str] | None = None,
) -> tuple[list[dict], dict]:
    pricing = _build_test_pricing()
    seed_db = tmp_path / "seed.db"
    work_db = tmp_path / "work.db"
    initialize(seed_db)

    # Specifically verify Muse remains unbatched (batched=False) even when BATCH_EVENTS=2
    monkeypatch.setattr(file_cache, "BATCH_EVENTS", batch_events)

    if unreadable_dirs is not None:
        real_adapter_files = adapter_files

        def _fake_adapter_files(pattern: str, **kwargs):
            unreadable_out = kwargs.get("unreadable")
            if unreadable_out is not None:
                unreadable_out.extend(unreadable_dirs)
            return real_adapter_files(pattern, **{k: v for k, v in kwargs.items() if k != "unreadable"})

        monkeypatch.setattr(connection_paths, "adapter_files", _fake_adapter_files)

    if unreadable_file_names:
        real_parse = muse_local.parse_file_with_health

        def _failing_parse(path: Path):
            if path.name in unreadable_file_names:
                raise OSError(f"simulated unreadable {path.name}")
            return real_parse(path)

        monkeypatch.setattr(muse_local, "parse_file_with_health", _failing_parse)

    def _run_passes(ingest_fn):
        _restore_work_db(seed_db, work_db)
        try:
            r1 = ingest_fn(database_path=work_db, pricing=pricing, session_glob=session_glob)
            sig1 = dict(muse_local._FILE_SIGNATURES)
            cnt1 = dict(muse_local._FILE_COUNTS)
            snap1 = _snapshot_tables(work_db)

            r2 = ingest_fn(database_path=work_db, pricing=pricing, session_glob=session_glob)
            sig2 = dict(muse_local._FILE_SIGNATURES)
            cnt2 = dict(muse_local._FILE_COUNTS)
            snap2 = _snapshot_tables(work_db)

            file_cache.clear_cache(work_db)
            muse_local.clear_cache()
            r3 = ingest_fn(database_path=work_db, pricing=pricing, session_glob=session_glob)
            sig3 = dict(muse_local._FILE_SIGNATURES)
            cnt3 = dict(muse_local._FILE_COUNTS)
            snap3 = _snapshot_tables(work_db)
            return [r1, r2, r3], [sig1, sig2, sig3], [cnt1, cnt2, cnt3], [snap1, snap2, snap3]
        finally:
            _reset_all_caches(work_db)

    base_res, base_sigs, base_cnts, base_snaps = _run_passes(_baseline_muse_ingest)
    curr_res, curr_sigs, curr_cnts, curr_snaps = _run_passes(muse_local._ingest)

    assert curr_res == base_res
    assert curr_sigs == base_sigs
    assert curr_cnts == base_cnts
    for bs, cs in zip(base_snaps, curr_snaps):
        _assert_snapshots_equal(bs, cs)
    return curr_res, curr_snaps[-1]


def test_muse_ingest_named_edge_cases_equivalence(tmp_path: Path, monkeypatch) -> None:
    sessions_dir = tmp_path / "muse_sessions"
    sessions_dir.mkdir()
    # 1. Multi-event session (exceeds BATCH_EVENTS=2, proves single-batch commit behavior)
    #    Also contains non-usage lines -> duplicatesRemoved / parsed counting
    (sessions_dir / "m1.jsonl").write_text(
        _muse_jsonl(
            "muse-s1",
            model="muse-ember-1.0",
            events=[
                ("2026-06-02T10:00:00Z", 500, 100, 0, 200, "e1"),
                ("2026-06-02T10:01:00Z", 600, 50, 25, 250, "e2"),
                ("2026-06-02T10:02:00Z", 700, 0, 0, 300, "e3"),
            ],
            duplicate_lines=2,
            non_turn_lines=1,
        ),
        encoding="utf-8",
    )
    # 2. Empty session (only non-usage lines)
    (sessions_dir / "m2_empty.jsonl").write_text(
        _muse_jsonl("muse-s2", events=[], duplicate_lines=2),
        encoding="utf-8",
    )
    # 3. Malformed / missing-time quarantined lines + unpriced model
    (sessions_dir / "m3_partial.jsonl").write_text(
        _muse_jsonl(
            "muse-s3",
            model="unpriced-muse-x",
            events=[("2026-06-02T11:00:00Z", 100, 0, 0, 50, "e4")],
            malformed_lines=1,
            missing_time_lines=1,
        ),
        encoding="utf-8",
    )
    # 4. Unreadable file
    (sessions_dir / "m4_unreadable.jsonl").write_text("{}", encoding="utf-8")

    results, snap = _run_muse_sequence_equivalence(
        tmp_path,
        monkeypatch,
        str(sessions_dir / "*.jsonl"),
        batch_events=2,
        unreadable_dirs=["permission"],
        unreadable_file_names={"m4_unreadable.jsonl"},
    )
    assert results[0]["files"] == 2
    assert results[0]["duplicatesRemoved"] >= 3
    assert results[0]["quarantined"] >= 2
    assert "muse_folder_permission" in results[0]["issues"]
    assert "muse_partial_source_metadata" in results[0]["issues"]
    assert "muse_file_unavailable" in results[0]["issues"]
    assert len(snap["ingest_runs"]) == 3  # Strictly 1 run per pass because batched=False
    assert len(snap["usage_events"]) == 3
    assert len(snap["unpriced_usage_events"]) == 1


@pytest.mark.parametrize("seed", [1, 7, 42, 99])
def test_muse_ingest_randomized_equivalence(tmp_path: Path, monkeypatch, seed: int) -> None:
    rng = random.Random(seed)
    sessions_dir = tmp_path / "muse_rand"
    sessions_dir.mkdir()
    unreadable: set[str] = set()
    for idx in range(10):
        kind = rng.choice(["valid", "valid", "empty", "partial", "unreadable"])
        fname = f"m_{idx:02d}.jsonl"
        path = sessions_dir / fname
        if kind == "empty":
            path.write_text("", encoding="utf-8")
        elif kind == "unreadable":
            path.write_text("{}", encoding="utf-8")
            unreadable.add(fname)
        else:
            ev = [
                (
                    f"2026-06-06T12:{idx:02d}:{k:02d}Z",
                    rng.randint(100, 1500),
                    rng.randint(0, 80),
                    rng.choice([0, 20]),
                    rng.randint(10, 400),
                    f"ev-{seed}-{idx}-{k}",
                )
                for k in range(rng.randint(1, 3))
            ]
            path.write_text(
                _muse_jsonl(
                    f"ms-{seed}-{idx}",
                    model=rng.choice(["muse-ember-1.0", "alpha", "unknown-muse"]),
                    events=ev,
                    duplicate_lines=rng.randint(0, 2),
                    malformed_lines=1 if kind == "partial" else 0,
                    missing_time_lines=1 if kind == "partial" and rng.random() < 0.5 else 0,
                    non_turn_lines=rng.randint(0, 1),
                ),
                encoding="utf-8",
            )
    _run_muse_sequence_equivalence(
        tmp_path,
        monkeypatch,
        str(sessions_dir / "*.jsonl"),
        batch_events=2,
        unreadable_file_names=unreadable,
    )


# ---------------------------------------------------------------------------
# Candidate #11: report_pages / anthropic_admin / openai_admin vs 7c90b0d
# ---------------------------------------------------------------------------


def _baseline_collect_and_persist_admin(
    *,
    database_path,
    pricing,
    source: str,
    client,
    make_client,
    admin_key: str,
    run_collect,
    credential_ref: str | None = None,
) -> dict:
    """Exact baseline from git show 7c90b0d:spend_app/adapters/report_pages.py."""
    try:
        if client is not None:
            usage_rows, cost_rows, scope = run_collect(client)
        else:
            with make_client(admin_key) as owned:
                usage_rows, cost_rows, scope = run_collect(owned)
    except Exception as exc:
        return failed_result(
            database_path=database_path,
            source=source,
            reason=public_error(exc),
        )
    finalize = None
    if scope:
        confirm_for_run(database_path, source, admin_key, scope)
    else:
        scope = confirmed_this_run(database_path, source, admin_key)
        if not scope:
            initialize(database_path)
            with connect(database_path) as connection:
                scope, store = unconfirmed_scope(connection, source, credential_ref)
            if not store:
                return failed_result(
                    database_path=database_path,
                    source=source,
                    reason=UNCONFIRMED_SCOPE_REASON,
                )
    if scope:
        def _fin(connection) -> None:
            if remember_scope(connection, source, scope, credential_ref):
                remove_unscoped_twins(connection, source=source, local_only=True)

        finalize = _fin
        usage_rows = [
            replace(row, raw_id=scoped_raw_id(row.raw_id, scope), organization_scope=scope)
            for row in usage_rows
        ]
        cost_rows = [
            replace(row, raw_id=scoped_raw_id(row.raw_id, scope), organization_scope=scope)
            for row in cost_rows
        ]
    return persist_rows(
        database_path=database_path,
        pricing=pricing,
        source=source,
        usage_rows=usage_rows,
        cost_rows=cost_rows,
        finalize=finalize,
    )


def _baseline_anthropic_cents_to_usd(value: object) -> float | None:
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        return float(value) / 100
    except (TypeError, ValueError):
        return None


def _baseline_anthropic_parse_usage(payload: dict) -> list[UsageRow]:
    """Exact baseline from git show 7c90b0d:spend_app/adapters/anthropic_admin.py:parse_usage."""
    rows: list[UsageRow] = []
    for bucket in payload.get("data", []):
        if not isinstance(bucket, dict):
            continue
        occurred_at = anthropic_admin._time(bucket["starting_at"])
        for result in report_pages.bucket_results(bucket):
            model = result.get("model")
            if not model:
                continue
            cache_creation = result.get("cache_creation") or {}
            if not isinstance(cache_creation, dict):
                cache_creation = {}
            write_5m = report_pages.nonneg_int(cache_creation.get("ephemeral_5m_input_tokens"))
            write_1h = report_pages.nonneg_int(cache_creation.get("ephemeral_1h_input_tokens"))
            cached = report_pages.nonneg_int(result.get("cache_read_input_tokens"))
            uncached = report_pages.nonneg_int(result.get("uncached_input_tokens"))
            raw_id = stable_id(
                "anthropic-usage",
                bucket.get("starting_at"),
                bucket.get("ending_at"),
                model,
                result.get("workspace_id"),
                result.get("api_key_id"),
                result.get("service_tier"),
                result.get("context_window"),
            )
            rows.append(
                UsageRow(
                    source=anthropic_admin.SOURCE,
                    tool_key="claude-code",
                    model_key=str(model),
                    occurred_at=occurred_at,
                    session_id=None,
                    project=result.get("workspace_id"),
                    input_tokens=uncached + cached,
                    cached_input_tokens=cached,
                    cache_write_tokens=write_5m + write_1h,
                    cache_write_1h_tokens=write_1h,
                    output_tokens=report_pages.nonneg_int(result.get("output_tokens")),
                    reasoning_tokens=None,
                    cost_usd=None,
                    raw_id=raw_id,
                    admin_request_count=clean_request_count(result.get("num_model_requests")),
                    admin_context_window=clean_context_window(anthropic_admin.SOURCE, result.get("context_window")),
                )
            )
    return rows


def _baseline_anthropic_parse_costs(payload: dict) -> list[CostRow]:
    """Exact baseline from git show 7c90b0d:spend_app/adapters/anthropic_admin.py:parse_costs."""
    rows: list[CostRow] = []
    for bucket in payload.get("data", []):
        if not isinstance(bucket, dict):
            continue
        start = anthropic_admin._time(bucket["starting_at"])
        end = anthropic_admin._time(bucket["ending_at"])
        for result in report_pages.bucket_results(bucket):
            if str(result.get("currency", "USD")).upper() != "USD":
                continue
            cost_usd = _baseline_anthropic_cents_to_usd(result.get("amount"))
            if cost_usd is None:
                continue
            raw_id = stable_id(
                "anthropic-cost",
                bucket.get("starting_at"),
                bucket.get("ending_at"),
                result.get("workspace_id"),
                result.get("description"),
                result.get("model"),
                result.get("cost_type"),
                result.get("token_type"),
            )
            rows.append(
                CostRow(
                    source=anthropic_admin.SOURCE,
                    starting_at=start,
                    ending_at=end,
                    project_id=result.get("workspace_id"),
                    line_item=result.get("description") or result.get("cost_type"),
                    model_key=result.get("model"),
                    cost_usd=cost_usd,
                    raw_id=raw_id,
                )
            )
    return rows


def _baseline_anthropic_make_client(admin_key: str) -> httpx.Client:
    return httpx.Client(
        headers={
            "x-api-key": admin_key,
            "anthropic-version": "2023-06-01",
            "User-Agent": f"BURNRATE/{__version__}",
        },
        timeout=30,
        trust_env=False,
        follow_redirects=False,
    )


def _baseline_anthropic_ingest(
    *,
    database_path: Path,
    pricing: PricingEngine,
    admin_key: str | None,
    start: datetime,
    end: datetime,
    client: httpx.Client | None = None,
    credential_ref: str | None = None,
) -> dict:
    """Exact baseline from git show 7c90b0d:spend_app/adapters/anthropic_admin.py:ingest."""
    if not admin_key:
        return skipped_result(
            database_path=database_path,
            source=anthropic_admin.SOURCE,
            reason="ANTHROPIC_ADMIN_KEY is not configured",
        )
    usage_rows: list[UsageRow] = []
    cost_rows: list[CostRow] = []

    def collect(http_client: httpx.Client) -> None:
        for payload in anthropic_admin.fetch_pages(
            http_client,
            path="/v1/organizations/usage_report/messages",
            params={
                "starting_at": start.isoformat().replace("+00:00", "Z"),
                "ending_at": end.isoformat().replace("+00:00", "Z"),
                "bucket_width": "1h",
                "group_by[]": ["model", "workspace_id", "service_tier", "context_window"],
                "limit": 168,
            },
        ):
            usage_rows.extend(_baseline_anthropic_parse_usage(payload))
        if end.replace(hour=0, minute=0, second=0, microsecond=0) <= start.replace(hour=0, minute=0, second=0, microsecond=0):
            return
        for payload in anthropic_admin.fetch_pages(
            http_client,
            path="/v1/organizations/cost_report",
            params={
                "starting_at": start.replace(hour=0, minute=0, second=0, microsecond=0).isoformat().replace("+00:00", "Z"),
                "ending_at": end.replace(hour=0, minute=0, second=0, microsecond=0).isoformat().replace("+00:00", "Z"),
                "bucket_width": "1d",
                "group_by[]": ["workspace_id", "description"],
                "limit": 31,
            },
        ):
            cost_rows.extend(_baseline_anthropic_parse_costs(payload))

    def run_collect(active: httpx.Client):
        scope = anthropic_admin._fetch_organization_scope(active)
        collect(active)
        return usage_rows, cost_rows, scope

    return _baseline_collect_and_persist_admin(
        database_path=database_path,
        pricing=pricing,
        source=anthropic_admin.SOURCE,
        client=client,
        make_client=anthropic_admin.make_client,
        admin_key=admin_key,
        run_collect=run_collect,
        credential_ref=credential_ref,
    )


def _baseline_openai_parse_usage(payload: dict) -> list[UsageRow]:
    """Exact baseline from git show 7c90b0d:spend_app/adapters/openai_admin.py:parse_usage."""
    rows: list[UsageRow] = []
    for bucket in payload.get("data", []):
        if not isinstance(bucket, dict):
            continue
        occurred_at = openai_admin._time(bucket["start_time"])
        for result in report_pages.bucket_results(bucket):
            model = result.get("model")
            if not model:
                continue
            raw_id = stable_id(
                "openai-usage",
                bucket.get("start_time"),
                bucket.get("end_time"),
                model,
                result.get("project_id"),
                result.get("api_key_id"),
                result.get("service_tier"),
                result.get("batch"),
            )
            rows.append(
                UsageRow(
                    source=openai_admin.SOURCE,
                    tool_key="codex",
                    model_key=str(model),
                    occurred_at=occurred_at,
                    session_id=None,
                    project=result.get("project_id"),
                    input_tokens=report_pages.nonneg_int(result.get("input_tokens")),
                    cached_input_tokens=report_pages.nonneg_int(result.get("input_cached_tokens")),
                    cache_write_tokens=report_pages.nonneg_int(result.get("input_cache_write_tokens")),
                    cache_write_1h_tokens=0,
                    output_tokens=report_pages.nonneg_int(result.get("output_tokens")),
                    reasoning_tokens=None,
                    cost_usd=None,
                    raw_id=raw_id,
                    admin_request_count=clean_request_count(result.get("num_model_requests")),
                )
            )
    return rows


def _baseline_openai_parse_costs(payload: dict) -> list[CostRow]:
    """Exact baseline from git show 7c90b0d:spend_app/adapters/openai_admin.py:parse_costs."""
    rows: list[CostRow] = []
    for bucket in payload.get("data", []):
        if not isinstance(bucket, dict):
            continue
        start = openai_admin._time(bucket["start_time"])
        end = openai_admin._time(bucket["end_time"])
        for result in report_pages.bucket_results(bucket):
            amount = result.get("amount") or {}
            if not isinstance(amount, dict):
                continue
            if str(amount.get("currency", "usd")).lower() != "usd":
                continue
            value = amount.get("value")
            if isinstance(value, bool) or value is None or value == "":
                continue
            try:
                cost_usd = float(value)
            except (TypeError, ValueError):
                continue
            raw_id = stable_id(
                "openai-cost",
                bucket.get("start_time"),
                bucket.get("end_time"),
                result.get("project_id"),
                result.get("line_item"),
            )
            rows.append(
                CostRow(
                    source=openai_admin.SOURCE,
                    starting_at=start,
                    ending_at=end,
                    project_id=result.get("project_id"),
                    line_item=result.get("line_item"),
                    model_key=None,
                    cost_usd=cost_usd,
                    raw_id=raw_id,
                )
            )
    return rows


def _baseline_openai_make_client(admin_key: str) -> httpx.Client:
    return httpx.Client(
        headers={"Authorization": f"Bearer {admin_key}", "Content-Type": "application/json"},
        timeout=30,
        trust_env=False,
        follow_redirects=False,
    )


def _baseline_openai_ingest(
    *,
    database_path: Path,
    pricing: PricingEngine,
    admin_key: str | None,
    start: datetime,
    end: datetime,
    client: httpx.Client | None = None,
    credential_ref: str | None = None,
) -> dict:
    """Exact baseline from git show 7c90b0d:spend_app/adapters/openai_admin.py:ingest."""
    if not admin_key:
        return skipped_result(
            database_path=database_path,
            source=openai_admin.SOURCE,
            reason="OPENAI_ADMIN_KEY is not configured",
        )
    usage_rows: list[UsageRow] = []
    cost_rows: list[CostRow] = []
    observed_scopes: set[str] = set()

    def observe_response(response: httpx.Response) -> None:
        scope = organization_scope(openai_admin.SOURCE, response.headers.get("openai-organization"))
        if scope is not None:
            observed_scopes.add(scope)
        if len(observed_scopes) > 1:
            raise ValueError("OpenAI reported different organizations within one ingest run.")

    def collect(http_client: httpx.Client) -> None:
        for payload in openai_admin.fetch_pages(
            http_client,
            path="/organization/usage/completions",
            params={
                "start_time": int(start.timestamp()),
                "end_time": int(end.timestamp()),
                "bucket_width": "1h",
                "group_by": ["model", "project_id", "service_tier", "batch"],
                "limit": 168,
            },
            observe_response=observe_response,
        ):
            usage_rows.extend(_baseline_openai_parse_usage(payload))
        if end.replace(hour=0, minute=0, second=0, microsecond=0) <= start.replace(hour=0, minute=0, second=0, microsecond=0):
            return
        for payload in openai_admin.fetch_pages(
            http_client,
            path="/organization/costs",
            params={
                "start_time": int(start.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()),
                "end_time": int(end.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()),
                "bucket_width": "1d",
                "group_by": ["project_id", "line_item"],
                "limit": 180,
            },
            observe_response=observe_response,
        ):
            cost_rows.extend(_baseline_openai_parse_costs(payload))

    def run_collect(active: httpx.Client):
        collect(active)
        return usage_rows, cost_rows, next(iter(observed_scopes), None)

    return _baseline_collect_and_persist_admin(
        database_path=database_path,
        pricing=pricing,
        source=openai_admin.SOURCE,
        client=client,
        make_client=openai_admin.make_client,
        admin_key=admin_key,
        run_collect=run_collect,
        credential_ref=credential_ref,
    )


def _make_admin_mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_admin_make_client_equivalence() -> None:
    c_anth_base = _baseline_anthropic_make_client("sk-ant-test")
    c_anth_curr = anthropic_admin.make_client("sk-ant-test")
    try:
        assert dict(c_anth_curr.headers) == dict(c_anth_base.headers)
        assert c_anth_curr.timeout == c_anth_base.timeout
        assert c_anth_curr.follow_redirects == c_anth_base.follow_redirects
        assert c_anth_curr.trust_env == c_anth_base.trust_env
    finally:
        c_anth_base.close()
        c_anth_curr.close()

    c_oai_base = _baseline_openai_make_client("sk-oai-test")
    c_oai_curr = openai_admin.make_client("sk-oai-test")
    try:
        assert dict(c_oai_curr.headers) == dict(c_oai_base.headers)
        assert c_oai_curr.timeout == c_oai_base.timeout
        assert c_oai_curr.follow_redirects == c_oai_base.follow_redirects
        assert c_oai_curr.trust_env == c_oai_base.trust_env
    finally:
        c_oai_base.close()
        c_oai_curr.close()


def test_admin_parse_usage_and_costs_named_edge_cases_equivalence() -> None:
    anth_usage_payload = {
        "data": [
            "not-a-dict",
            {
                "starting_at": "2026-06-10T01:00:00Z",
                "ending_at": "2026-06-10T02:00:00Z",
                "result": {
                    "model": "claude-sonnet-5",
                    "workspace_id": "ws-1",
                    "api_key_id": "key-1",
                    "service_tier": "standard",
                    "context_window": "1m",
                    "uncached_input_tokens": 1000,
                    "cache_read_input_tokens": 250,
                    "output_tokens": 300,
                    "num_model_requests": 2,
                    "cache_creation": {"ephemeral_5m_input_tokens": 40, "ephemeral_1h_input_tokens": 60},
                },
            },
            {
                "starting_at": "2026-06-10T02:00:00Z",
                "ending_at": "2026-06-10T03:00:00Z",
                "results": [
                    "bad-item",
                    {"model": ""},
                    {
                        "model": "claude-opus-4-5",
                        "uncached_input_tokens": True,
                        "cache_read_input_tokens": -5,
                        "output_tokens": "bad",
                        "cache_creation": "not-a-dict",
                    },
                ],
            },
        ]
    }
    assert anthropic_admin.parse_usage(anth_usage_payload) == _baseline_anthropic_parse_usage(anth_usage_payload)

    anth_cost_payload = {
        "data": [
            None,
            {
                "starting_at": "2026-06-10T00:00:00Z",
                "ending_at": "2026-06-11T00:00:00Z",
                "results": [
                    {"currency": "EUR", "amount": "500"},
                    {"currency": "USD", "amount": True},
                    {"currency": "USD", "amount": ""},
                    {"currency": "USD", "amount": "not-float"},
                    {
                        "currency": "usd",
                        "amount": "123.75",
                        "workspace_id": "ws-1",
                        "description": "Compute",
                        "model": "claude-sonnet-5",
                        "cost_type": "tokens",
                        "token_type": "input",
                    },
                ],
            },
        ]
    }
    assert anthropic_admin.parse_costs(anth_cost_payload) == _baseline_anthropic_parse_costs(anth_cost_payload)

    oai_usage_payload = {
        "data": [
            123,
            {
                "start_time": 1781053200,
                "end_time": 1781056800,
                "result": {
                    "model": "gpt-5",
                    "project_id": "proj-1",
                    "api_key_id": "key-a",
                    "service_tier": "priority",
                    "batch": False,
                    "input_tokens": 500,
                    "input_cached_tokens": 100,
                    "input_cache_write_tokens": 50,
                    "output_tokens": 200,
                    "num_model_requests": 3,
                },
            },
            {
                "start_time": 1781056800,
                "end_time": 1781060400,
                "results": [
                    {"model": None},
                    {"model": "gpt-5-mini", "input_tokens": False, "output_tokens": -2, "input_cached_tokens": "NaN"},
                ],
            },
        ]
    }
    assert openai_admin.parse_usage(oai_usage_payload) == _baseline_openai_parse_usage(oai_usage_payload)

    oai_cost_payload = {
        "data": [
            "skip",
            {
                "start_time": 1781049600,
                "end_time": 1781136000,
                "results": [
                    {"amount": "bad"},
                    {"amount": {"currency": "gbp", "value": "10.0"}},
                    {"amount": {"currency": "USD", "value": True}},
                    {"amount": {"currency": "USD", "value": ""}},
                    {"amount": {"currency": "USD", "value": "abc"}},
                    {"amount": {"value": "19.95"}, "project_id": "proj-1", "line_item": "gpt-5"},
                ],
            },
        ]
    }
    assert openai_admin.parse_costs(oai_cost_payload) == _baseline_openai_parse_costs(oai_cost_payload)


def _compare_admin_runs(tmp_path: Path, steps) -> list[dict]:
    pricing = _build_test_pricing()
    seed_db = tmp_path / "admin_seed.db"
    work_db = tmp_path / "admin_work.db"
    initialize(seed_db)

    def _run_all(use_baseline: bool):
        _restore_work_db(seed_db, work_db)
        results = []
        try:
            for step in steps:
                results.append(step(use_baseline, work_db, pricing))
            snap = _snapshot_tables(work_db)
            return results, snap
        finally:
            _reset_all_caches(work_db)

    base_res, base_snap = _run_all(True)
    curr_res, curr_snap = _run_all(False)
    assert curr_res == base_res
    _assert_snapshots_equal(base_snap, curr_snap)
    return curr_res


def test_admin_ingest_named_edge_cases_equivalence(tmp_path: Path, monkeypatch) -> None:
    t_start = datetime(2026, 6, 10, 0, 0, tzinfo=UTC)
    t_same_day = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    t_next_day = datetime(2026, 6, 12, 0, 0, tzinfo=UTC)

    # 1. Missing admin keys (both None and "")
    res_skip = _compare_admin_runs(
        tmp_path / "skip",
        [
            lambda base, dbp, pr: (_baseline_anthropic_ingest if base else anthropic_admin.ingest)(
                database_path=dbp, pricing=pr, admin_key=None, start=t_start, end=t_next_day
            ),
            lambda base, dbp, pr: (_baseline_openai_ingest if base else openai_admin.ingest)(
                database_path=dbp, pricing=pr, admin_key="", start=t_start, end=t_next_day
            ),
        ],
    )
    assert res_skip[0]["reason"] == "ANTHROPIC_ADMIN_KEY is not configured"
    assert res_skip[1]["reason"] == "OPENAI_ADMIN_KEY is not configured"

    # 2. Owned client (client=None via monkeypatched make_client), single-day vs multi-day,
    #    confirmed org -> second pass without org uses confirmed_this_run, then HTTP error.
    def _anth_handler(org_id: str | None, *, fail_usage: bool = False):
        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/organizations/me":
                if org_id is None:
                    return httpx.Response(500)
                return httpx.Response(200, json={"type": "organization", "id": org_id})
            if request.url.path == "/v1/organizations/usage_report/messages":
                if fail_usage:
                    return httpx.Response(502)
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "starting_at": "2026-06-10T01:00:00Z",
                                "ending_at": "2026-06-10T02:00:00Z",
                                "results": [
                                    {
                                        "model": "claude-sonnet-5",
                                        "workspace_id": "ws-a",
                                        "uncached_input_tokens": 1000,
                                        "cache_read_input_tokens": 100,
                                        "output_tokens": 200,
                                    }
                                ],
                            }
                        ],
                        "has_more": False,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "starting_at": "2026-06-10T00:00:00Z",
                            "ending_at": "2026-06-11T00:00:00Z",
                            "results": [{"currency": "USD", "amount": "250.5", "workspace_id": "ws-a", "model": "claude-sonnet-5"}],
                        }
                    ],
                    "has_more": False,
                },
            )
        return handle

    anth_mode = {"org": None, "fail": False}
    monkeypatch.setattr(anthropic_admin, "make_client", lambda key: _make_admin_mock_client(_anth_handler(anth_mode["org"], fail_usage=anth_mode["fail"])))

    def _run_anth(org, fail, end_dt, use_passed_client, cred_ref=None):
        def _step(base, dbp, pr):
            anth_mode["org"] = org
            anth_mode["fail"] = fail
            fn = _baseline_anthropic_ingest if base else anthropic_admin.ingest
            if use_passed_client:
                with _make_admin_mock_client(_anth_handler(org, fail_usage=fail)) as cli:
                    return fn(database_path=dbp, pricing=pr, admin_key="k-anth-1", start=t_start, end=end_dt, client=cli, credential_ref=cred_ref)
            return fn(database_path=dbp, pricing=pr, admin_key="k-anth-1", start=t_start, end=end_dt, client=None, credential_ref=cred_ref)
        return _step

    # 2a. First pass unconfirmed on blank DB (still allows initial unscoped storage -> store=True)
    # 2b. Second pass confirms org -> remembers scope and removes unscoped twins
    # 2c. Third pass fails org lookup -> falls back to confirmed_this_run (single-day -> skips costs)
    # 2d. Fourth pass fails HTTP -> failed_result
    res_anth = _compare_admin_runs(
        tmp_path / "anth_flow",
        [
            _run_anth(None, False, t_next_day, use_passed_client=False, cred_ref="burnrate-anth-1"),
            _run_anth("org-anth-1", False, t_next_day, use_passed_client=True, cred_ref="burnrate-anth-1"),
            _run_anth(None, False, t_same_day, use_passed_client=False, cred_ref="burnrate-anth-1"),
            _run_anth("org-anth-1", True, t_next_day, use_passed_client=False, cred_ref="burnrate-anth-1"),
        ],
    )
    assert res_anth[0]["status"] == "success"
    assert res_anth[1]["status"] == "success"
    assert res_anth[2]["costBucketsSeen"] == 0
    assert res_anth[3]["status"] == "failed"

    # 3. Changed credential_ref with unconfirmed scope -> UNCONFIRMED_SCOPE_REASON failure
    _compare_admin_runs(
        tmp_path / "unconfirmed_ref",
        [
            _run_anth("org-anth-1", False, t_same_day, use_passed_client=True, cred_ref="burnrate-ref-A"),
            lambda base, dbp, pr: (
                organization_store._CONFIRMED_THIS_RUN.clear(),
                (_baseline_anthropic_ingest if base else anthropic_admin.ingest)(
                    database_path=dbp,
                    pricing=pr,
                    admin_key="k-anth-replaced",
                    start=t_start,
                    end=t_same_day,
                    client=_make_admin_mock_client(_anth_handler(None)),
                    credential_ref="burnrate-ref-B",
                ),
            )[1],
        ],
    )

    # 4. OpenAI admin: multi-org header mismatch failure vs valid org + unpriced model
    def _oai_handler(headers_seq: list[str | None]):
        idx = {"i": 0}

        def handle(request: httpx.Request) -> httpx.Response:
            org = headers_seq[min(idx["i"], len(headers_seq) - 1)]
            idx["i"] += 1
            hdrs = {"openai-organization": org} if org else {}
            if request.url.path.endswith("/usage/completions"):
                return httpx.Response(
                    200,
                    headers=hdrs,
                    json={
                        "data": [
                            {
                                "start_time": int(t_start.timestamp()),
                                "end_time": int((t_start + timedelta(hours=1)).timestamp()),
                                "results": [
                                    {"model": "gpt-5", "project_id": "p1", "input_tokens": 500, "output_tokens": 100},
                                    {"model": "unpriced-oai-model", "project_id": "p1", "input_tokens": 100, "output_tokens": 20},
                                ],
                            }
                        ],
                        "has_more": False,
                    },
                )
            return httpx.Response(
                200,
                headers=hdrs,
                json={
                    "data": [
                        {
                            "start_time": int(t_start.timestamp()),
                            "end_time": int((t_start + timedelta(days=1)).timestamp()),
                            "results": [{"amount": {"currency": "usd", "value": "3.25"}, "project_id": "p1", "line_item": "gpt-5"}],
                        }
                    ],
                    "has_more": False,
                },
            )
        return handle

    res_oai = _compare_admin_runs(
        tmp_path / "oai_flow",
        [
            lambda base, dbp, pr: (_baseline_openai_ingest if base else openai_admin.ingest)(
                database_path=dbp,
                pricing=pr,
                admin_key="k-oai-1",
                start=t_start,
                end=t_next_day,
                client=_make_admin_mock_client(_oai_handler(["org-one", "org-one"])),
                credential_ref="burnrate-oai-1",
            ),
            lambda base, dbp, pr: (_baseline_openai_ingest if base else openai_admin.ingest)(
                database_path=dbp,
                pricing=pr,
                admin_key="k-oai-1",
                start=t_start,
                end=t_next_day,
                client=_make_admin_mock_client(_oai_handler(["org-one", "org-two"])),
                credential_ref="burnrate-oai-1",
            ),
        ],
    )
    assert res_oai[0]["status"] == "partial"  # unpriced-oai-model
    assert res_oai[1]["status"] == "failed"
    assert res_oai[1]["reason"] == public_error(ValueError("OpenAI reported different organizations within one ingest run."))


@pytest.mark.parametrize("seed", [1, 7, 42, 99])
def test_admin_randomized_equivalence(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    base_ts = 1781049600

    # Randomized parse_usage & parse_costs
    anth_u = {"data": []}
    anth_c = {"data": []}
    oai_u = {"data": []}
    oai_c = {"data": []}
    for i in range(12):
        ts_iso = datetime.fromtimestamp(base_ts + i * 3600, UTC).isoformat().replace("+00:00", "Z")
        end_iso = datetime.fromtimestamp(base_ts + (i + 1) * 3600, UTC).isoformat().replace("+00:00", "Z")
        res_anth_u = [
            {
                "model": rng.choice(["claude-sonnet-5", "claude-opus-4-5", "", None]),
                "workspace_id": rng.choice([None, "ws-1", "ws-2"]),
                "uncached_input_tokens": rng.choice([0, 200, True, -3, "bad"]),
                "cache_read_input_tokens": rng.choice([0, 50, None]),
                "output_tokens": rng.choice([10, 80, False]),
                "num_model_requests": rng.choice([None, 1, 2, "x"]),
                "context_window": rng.choice([None, "200k", "1m"]),
                "cache_creation": rng.choice([None, "bad", {"ephemeral_5m_input_tokens": 5, "ephemeral_1h_input_tokens": 10}]),
            }
            for _ in range(rng.randint(1, 3))
        ]
        anth_u["data"].append(
            {"starting_at": ts_iso, "ending_at": end_iso, **({"result": res_anth_u[0]} if rng.random() < 0.4 else {"results": res_anth_u})}
        )
        anth_c["data"].append(
            {
                "starting_at": ts_iso,
                "ending_at": end_iso,
                "results": [
                    {
                        "currency": rng.choice(["USD", "usd", "EUR"]),
                        "amount": rng.choice(["12.5", "", None, True, "bad", "0"]),
                        "workspace_id": "ws-1",
                        "description": f"d-{i}",
                    }
                ],
            }
        )
        res_oai_u = [
            {
                "model": rng.choice(["gpt-5", "gpt-5-mini", None, ""]),
                "project_id": rng.choice([None, "proj-a"]),
                "input_tokens": rng.choice([100, 0, True, "bad"]),
                "input_cached_tokens": rng.choice([0, 20, None]),
                "input_cache_write_tokens": rng.choice([0, 10]),
                "output_tokens": rng.choice([50, -1, False]),
                "num_model_requests": rng.choice([None, 1, 3]),
            }
            for _ in range(rng.randint(1, 3))
        ]
        oai_u["data"].append(
            {"start_time": base_ts + i * 3600, "end_time": base_ts + (i + 1) * 3600, **({"result": res_oai_u[0]} if rng.random() < 0.4 else {"results": res_oai_u})}
        )
        oai_c["data"].append(
            {
                "start_time": base_ts + i * 3600,
                "end_time": base_ts + (i + 1) * 3600,
                "results": [
                    {
                        "amount": rng.choice([None, {"currency": "usd", "value": "1.25"}, {"currency": "eur", "value": "1.0"}, {"currency": "USD", "value": "bad"}]),
                        "project_id": "proj-a",
                        "line_item": f"li-{i}",
                    }
                ],
            }
        )

    assert anthropic_admin.parse_usage(anth_u) == _baseline_anthropic_parse_usage(anth_u)
    assert anthropic_admin.parse_costs(anth_c) == _baseline_anthropic_parse_costs(anth_c)
    assert openai_admin.parse_usage(oai_u) == _baseline_openai_parse_usage(oai_u)
    assert openai_admin.parse_costs(oai_c) == _baseline_openai_parse_costs(oai_c)

    # Randomized ingest sequence over DB
    start = datetime.fromtimestamp(base_ts, UTC)
    end_same = start + timedelta(hours=6)
    end_multi = start + timedelta(days=2)

    sampled_org = rng.choice([None, "org-r1"])
    sampled_fail = rng.random() < 0.2
    sampled_end_dt = rng.choice([end_same, end_multi])

    def _anth_step(base, dbp, pr):
        def h(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/v1/organizations/me":
                return httpx.Response(500) if sampled_org is None else httpx.Response(200, json={"type": "organization", "id": sampled_org})
            if sampled_fail:
                return httpx.Response(500)
            if "usage_report" in req.url.path:
                return httpx.Response(200, json={**anth_u, "has_more": False})
            return httpx.Response(200, json={**anth_c, "has_more": False})

        with _make_admin_mock_client(h) as cli:
            return (_baseline_anthropic_ingest if base else anthropic_admin.ingest)(
                database_path=dbp, pricing=pr, admin_key="k-r", start=start, end=sampled_end_dt, client=cli, credential_ref="burnrate-r"
            )

    _compare_admin_runs(tmp_path / "rand_anth", [_anth_step])


# ---------------------------------------------------------------------------
# Candidate #22: opencode_granular vs 7c90b0d
# ---------------------------------------------------------------------------


def _baseline_opencode_persist_granular_sessions(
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
    """Exact baseline from git show 7c90b0d:spend_app/adapters/opencode_granular.py."""
    fingerprints = opencode_granular._session_fingerprints(messages, pricing, snapshots, scope=scope) if messages else {}
    records = opencode_granular._load_cache_records(database_path, opencode_granular.SESSION_RECORD) if fingerprints else {}
    if invalidate_on_unknown_cumulative and snapshots is None:
        legacy_wrote = any(
            (r.get("eventsWritten") or 0) + (r.get("unpricedEventsWritten") or 0) for r in legacy_results
        )
        if legacy_wrote:
            records = {}
    unchanged_fp = {
        sid
        for sid, (fp, _cnt) in fingerprints.items()
        if records.get(opencode_granular._scoped_session_key(scope, sid), (None,))[0] == fp
    }
    skipped_messages = extra_skipped_messages + sum(fingerprints[sid][1] for sid in unchanged_fp)
    for sid in unchanged_fp:
        issues.extend(records[opencode_granular._scoped_session_key(scope, sid)][1])
    changed = [m for m in messages if m.row.session_id not in unchanged_fp]
    session_issues: dict = {}
    historical: dict = {}
    repaired_sessions: set = set()

    def prepare(connection, rows):
        from spend_app import ingest_standing
        from spend_app.adapters.opencode_cumulative_repair import repair_retained_provider_switches

        if not cumulative:
            corrected, repaired, unresolved, pending = repair_retained_provider_switches(connection, pricing)
            repaired_sessions.update(repaired)
            historical["historicalCorrections"] = corrected
            if unresolved:
                historical["retainedHistoricalUnresolved"] = unresolved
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
                historical["historicalRepairPending"] = True
        outputs = []
        by_session = {}
        for message in changed:
            by_session.setdefault(message.row.session_id, []).append(message)
        for session, group in by_session.items():
            found = session_issues.setdefault(session, [])
            outputs.extend(opencode_granular.reconcile_messages(connection, group, found))
            issues.extend(found)
        return outputs

    def finalize(connection):
        from spend_app.adapters.traycer_local import reconcile_opencode_mirrors

        connection.execute(file_cache.TABLE_SQL)
        sessions_written = {m.row.session_id for m in changed}
        if sessions_written:
            connection.executemany(
                "INSERT OR REPLACE INTO ingest_file_cache(source, cache_key, signature, events, quarantined) VALUES(?,?,?,?,0)",
                [
                    (
                        opencode_granular.SESSION_RECORD,
                        opencode_granular._scoped_session_key(scope, sid),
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
    return opencode_granular.combine_results([*legacy_results, result], issues=issues, formats=formats)


def _baseline_opencode_try_collect_watermarked(*, database_path, pricing, path, min_rows: int | None = None):
    """Exact baseline from git show 7c90b0d:spend_app/adapters/opencode_granular.py."""
    from spend_app.connection_paths import cache_identity

    threshold = opencode_granular.WATERMARK_MIN_ROWS if min_rows is None else min_rows
    source_files = list(opencode_files(path))
    if len(source_files) != 1 or source_files[0].suffix.lower() == ".json":
        return None
    db_file = source_files[0]
    try:
        db_conn = sqlite_read_only(db_file)
    except (OSError, ValueError, sqlite3.Error):
        return None
    try:
        columns = schema_columns(db_conn)
        chosen_formats = recognize(columns)
        if chosen_formats == ("cumulative",):
            return None
        wm_info = read_session_watermarks(db_conn, columns)
        if wm_info is None:
            return None
        watermarks, total_rows, force_full = wm_info
        if total_rows < threshold:
            return None
        cumulative = [db_file] if "cumulative" in chosen_formats else []
        formats = sorted(chosen_formats)
        issues: list[str] = []
        legacy_results, snapshots = opencode_granular._collect_cumulative(
            database_path=database_path, pricing=pricing, cumulative=cumulative, issues=issues
        )
        legacy_wrote = any(
            (r.get("eventsWritten") or 0) + (r.get("unpricedEventsWritten") or 0) for r in legacy_results
        )
        if snapshots is None and legacy_wrote:
            return None
        file_ident = str(cache_identity(database_path, db_file, "opencode-wm-v1"))
        scope = opencode_granular._session_scope(database_path, path)
        prior_wms = opencode_granular._load_cache_records(
            database_path, opencode_granular.SESSION_WATERMARK_RECORD, include_events=True
        )
        current_wms = {
            sid: opencode_granular._watermark_digest(file_ident, marks, pricing, (snapshots or {}).get(sid, ()))
            for sid, marks in watermarks.items()
        }
        unchanged_wm = {
            sid
            for sid, digest in current_wms.items()
            if sid not in force_full and prior_wms.get(opencode_granular._scoped_session_key(scope, sid), (None,))[0] == digest
        }
        dirty_sessions = sorted(sid for sid in watermarks if sid not in unchanged_wm)
        raw_messages, bad = read_messages(db_conn, columns, session_ids=dirty_sessions) if dirty_sessions else ([], 0)
    except (OSError, ValueError, sqlite3.Error):
        return None
    finally:
        db_conn.close()

    if bad:
        issues.append("opencode_malformed_message")
    chosen, ambiguous = merge_messages(raw_messages)
    if ambiguous:
        issues.append("opencode_equal_revision_conflict")

    wm_skipped_messages = sum(prior_wms[opencode_granular._scoped_session_key(scope, sid)][2] for sid in unchanged_wm)
    for sid in unchanged_wm:
        issues.extend(prior_wms[opencode_granular._scoped_session_key(scope, sid)][1])

    def write_watermarks(connection, unchanged_fp, records, session_issues):
        if not dirty_sessions or bad or ambiguous:
            return
        counts_by_sid: dict[str, int] = {}
        for m in chosen:
            counts_by_sid[m.row.session_id] = counts_by_sid.get(m.row.session_id, 0) + 1
        wm_rows = [
            (
                opencode_granular.SESSION_WATERMARK_RECORD,
                opencode_granular._scoped_session_key(scope, sid),
                json.dumps([
                    current_wms[sid],
                    sorted(set(
                        records[opencode_granular._scoped_session_key(scope, sid)][1]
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
            connection.executemany(
                "INSERT OR REPLACE INTO ingest_file_cache(source, cache_key, signature, events, quarantined) VALUES(?,?,?,?,0)",
                wm_rows,
            )

    return _baseline_opencode_persist_granular_sessions(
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


def _baseline_opencode_collect(*, database_path, pricing, path):
    """Exact baseline from git show 7c90b0d:spend_app/adapters/opencode_granular.py:_collect."""
    fast = _baseline_opencode_try_collect_watermarked(database_path=database_path, pricing=pricing, path=path)
    if fast is not None:
        return fast
    messages, cumulative, issues, formats = opencode_granular.read_source(path)
    legacy_results, snapshots = opencode_granular._collect_cumulative(
        database_path=database_path, pricing=pricing, cumulative=cumulative, issues=issues
    )
    if cumulative and not legacy_results and not messages:
        raise ValueError("OpenCode cumulative source could not be read.")
    if not messages and cumulative:
        return opencode_granular.combine_results(legacy_results, issues=issues, formats=formats)
    return _baseline_opencode_persist_granular_sessions(
        database_path=database_path,
        pricing=pricing,
        scope=opencode_granular._session_scope(database_path, path),
        messages=messages,
        cumulative=cumulative,
        snapshots=snapshots,
        legacy_results=legacy_results,
        issues=issues,
        formats=formats,
        invalidate_on_unknown_cumulative=True,
    )


def _create_opencode_sqlite(
    db_path: Path,
    *,
    sessions: list[tuple] = (),
    v1_messages: list[tuple] = (),
    v2_messages: list[tuple] = (),
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        if sessions or v1_messages == [] and not v2_messages:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS session (
                    id TEXT PRIMARY KEY,
                    project_id TEXT,
                    directory TEXT,
                    path TEXT,
                    model TEXT,
                    cost REAL,
                    tokens_input INTEGER,
                    tokens_output INTEGER,
                    tokens_reasoning INTEGER,
                    tokens_cache_read INTEGER,
                    tokens_cache_write INTEGER,
                    time_updated INTEGER
                )
                """
            )
        if v1_messages:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS message (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    time_updated INTEGER,
                    data TEXT
                )
                """
            )
            conn.executemany(
                "INSERT INTO message(id, session_id, time_updated, data) VALUES (?, ?, ?, ?)",
                v1_messages,
            )
        if v2_messages:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS session_message (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    role TEXT,
                    time_updated INTEGER,
                    data TEXT
                )
                """
            )
            conn.executemany(
                "INSERT INTO session_message(id, session_id, role, time_updated, data) VALUES (?, ?, ?, ?, ?)",
                v2_messages,
            )
        if sessions:
            conn.executemany(
                """
                INSERT INTO session(
                    id, project_id, directory, path, model, cost,
                    tokens_input, tokens_output, tokens_reasoning,
                    tokens_cache_read, tokens_cache_write, time_updated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                sessions,
            )
        conn.commit()


def _opencode_msg_json(
    msg_id: str,
    session_id: str,
    *,
    provider: str = "opencode",
    model_id: str = "glm-5",
    created_ms: int = 1_780_000_000_000,
    completed_ms: int | None = None,
    inp: int = 100,
    read: int = 20,
    write: int = 0,
    out: int = 40,
    reasoning: int | None = None,
    cost: float | None = None,
) -> str:
    tokens: dict = {"input": inp, "output": out, "cache": {"read": read, "write": write}}
    if reasoning is not None:
        tokens["reasoning"] = reasoning
    return json.dumps(
        {
            "id": msg_id,
            "sessionID": session_id,
            "role": "assistant",
            "providerID": provider,
            "modelID": model_id,
            "tokens": tokens,
            "time": {"created": created_ms, "completed": completed_ms or (created_ms + 500)},
            **({"cost": cost} if cost is not None else {}),
        }
    )


def _seed_retained_provider_switch(conn: sqlite3.Connection, session_id: str = "ret-sess-1") -> None:
    """Seed valid historical cumulative events + checkpoints proving a provider switch."""
    t1_ms = 1_780_000_000_000
    t2_ms = 1_780_000_060_000
    t1_iso = datetime.fromtimestamp(t1_ms / 1000, UTC).isoformat().replace("+00:00", "Z")
    t2_iso = datetime.fromtimestamp(t2_ms / 1000, UTC).isoformat().replace("+00:00", "Z")
    scope = "a" * 24

    raw_1 = stable_id("opencode-baseline", session_id, "opencode", t1_ms, (100, 0, 0, 50))
    # Prior release bug stored cumulative counter under new provider without subtracting earlier provider's counters
    raw_2 = stable_id("opencode-baseline", session_id, "anthropic", t2_ms, (250, 0, 0, 120))
    for rid, prov, tool, ts, inp, out, issue in (
        (raw_1, "opencode", "opencode", t1_iso, 100, 50, opencode_local.BASELINE_ISSUE),
        (raw_2, "anthropic", "claude-code", t2_iso, 250, 120, opencode_local.BASELINE_ISSUE),
    ):
        conn.execute(
            """
            INSERT INTO usage_events(
                source, tool_key, model_key, occurred_at, session_id, project,
                input_tokens, cached_input_tokens, cache_write_tokens, cache_write_1h_tokens,
                output_tokens, reasoning_tokens, cost_usd, computed_cost_usd, is_exact,
                raw_id, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, NULL, NULL, 0.001, 0, ?, ?)
            """,
            ("opencode_local", tool, "opencode:glm-5", ts, session_id, "proj", inp, out, rid, ts),
        )
        conn.execute(
            "INSERT INTO coverage_gap_events(raw_id, source, tool_key, model_key, occurred_at, issue) VALUES (?, ?, ?, ?, ?, ?)",
            (rid, "opencode_local", tool, "opencode:glm-5", ts, issue),
        )

    for target_sid in (session_id, f"{scope}:{session_id}"):
        write_opencode_progress(
            conn,
            session_id=target_sid,
            provider_id="opencode",
            input_tokens=100,
            cached_input_tokens=0,
            cache_write_tokens=0,
            output_tokens=50,
            reasoning_tokens=None,
            cost_usd=None,
            model_id="glm-5",
            observed_at=t1_iso,
        )
        write_opencode_progress(
            conn,
            session_id=target_sid,
            provider_id="anthropic",
            input_tokens=250,
            cached_input_tokens=0,
            cache_write_tokens=0,
            output_tokens=120,
            reasoning_tokens=None,
            cost_usd=None,
            model_id="glm-5",
            observed_at=t2_iso,
        )


def test_opencode_granular_edge_cases_and_watermarks_equivalence(tmp_path: Path, monkeypatch) -> None:
    pricing = _build_test_pricing()
    seed_db = tmp_path / "oc_seed.db"
    work_db = tmp_path / "oc_work.db"
    initialize(seed_db)
    with connect(seed_db) as conn:
        _seed_retained_provider_switch(conn, "ret-sess-ok")
        # Also seed an unresolved historical switch (missing scoped corroboration)
        write_opencode_progress(
            conn,
            session_id="ret-sess-unres",
            provider_id="p1",
            input_tokens=10,
            cached_input_tokens=0,
            cache_write_tokens=0,
            output_tokens=5,
            reasoning_tokens=None,
            cost_usd=None,
            model_id="glm-5",
            observed_at="2026-06-01T00:00:00Z",
        )
        write_opencode_progress(
            conn,
            session_id="ret-sess-unres",
            provider_id="p2",
            input_tokens=20,
            cached_input_tokens=0,
            cache_write_tokens=0,
            output_tokens=10,
            reasoning_tokens=None,
            cost_usd=None,
            model_id="glm-5",
            observed_at="2026-06-01T00:01:00Z",
        )

    # 1. Granular SQLite + cumulative table -> watermarked fast path (min_rows=2), repeat update, JSON store
    src_sqlite = tmp_path / "opencode.db"
    _create_opencode_sqlite(
        src_sqlite,
        sessions=[
            ("oc-s1", None, "/work/p", None, json.dumps({"providerID": "opencode", "id": "glm-5"}), None, 100, 40, None, 20, 0, 1_780_000_005_000),
            ("oc-s2", None, "/work/p", None, json.dumps({"providerID": "opencode-go", "id": "glm-5"}), None, 200, 80, 10, 0, 0, 1_780_000_010_000),
        ],
        v1_messages=[
            ("msg-1", "oc-s1", 1_780_000_005_000, _opencode_msg_json("msg-1", "oc-s1")),
            ("msg-2", "oc-s2", 1_780_000_010_000, _opencode_msg_json("msg-2", "oc-s2", provider="opencode-go", inp=200, read=0, out=70, reasoning=10)),
            ("msg-3", "oc-s3", None, _opencode_msg_json("msg-3", "oc-s3", inp=50, read=0, out=25)),  # NULL time_updated -> force_full!
        ],
    )

    def _run_wm_cycle(try_wm_fn, persist_fn):
        _restore_work_db(seed_db, work_db)
        try:
            r1 = try_wm_fn(database_path=work_db, pricing=pricing, path=src_sqlite, min_rows=2)
            # Second call hits unchanged_wm & unchanged_fp
            r2 = try_wm_fn(database_path=work_db, pricing=pricing, path=src_sqlite, min_rows=2)
            # Granular-only JSON store (empty cumulative -> triggers apply_retained_repairs)
            json_dir = tmp_path / "json_msgs" / "storage" / "message" / "ret-json-sess"
            json_dir.mkdir(parents=True, exist_ok=True)
            (json_dir / "jm1.json").write_text(_opencode_msg_json("jm1", "ret-json-sess"), encoding="utf-8")
            r3 = _baseline_opencode_collect(database_path=work_db, pricing=pricing, path=tmp_path / "json_msgs") if persist_fn is _baseline_opencode_persist_granular_sessions else opencode_granular._collect(database_path=work_db, pricing=pricing, path=tmp_path / "json_msgs")
            snap3 = _snapshot_tables(work_db)
            # Fresh restore to test granular-only repair directly on seed_db (cumulative empty -> historicalCorrections == 1)
            _restore_work_db(seed_db, work_db)
            r4 = _baseline_opencode_collect(database_path=work_db, pricing=pricing, path=tmp_path / "json_msgs") if persist_fn is _baseline_opencode_persist_granular_sessions else opencode_granular._collect(database_path=work_db, pricing=pricing, path=tmp_path / "json_msgs")
            snap4 = _snapshot_tables(work_db)
            return [r1, r2, r3, r4], (snap3, snap4)
        finally:
            _reset_all_caches(work_db)

    res_wm_base, snaps_wm_base = _run_wm_cycle(_baseline_opencode_try_collect_watermarked, _baseline_opencode_persist_granular_sessions)
    res_wm_curr, snaps_wm_curr = _run_wm_cycle(opencode_granular._try_collect_watermarked, opencode_granular._persist_granular_sessions)
    assert res_wm_curr == res_wm_base
    for bs, cs in zip(snaps_wm_base, snaps_wm_curr):
        _assert_snapshots_equal(bs, cs)
    assert res_wm_curr[0] is not None
    assert res_wm_curr[1]["eventsSeen"] == 5
    assert res_wm_curr[1]["eventsWritten"] == 0
    wm_rows = [
        r for r in (snaps_wm_curr[0]["ingest_file_cache"] or [])
        if r["source"] == opencode_granular.SESSION_WATERMARK_RECORD
    ]
    assert len(wm_rows) == 2  # oc-s1 & oc-s2 cached by wm; oc-s3 has force_full
    assert res_wm_curr[0]["historicalCorrections"] == 1
    assert res_wm_curr[2]["formats"] == ["json"]
    assert res_wm_curr[2]["retainedHistoricalUnresolved"] == 1
    assert res_wm_curr[3]["historicalCorrections"] == 1
    assert res_wm_curr[3]["retainedHistoricalUnresolved"] == 1

    # 2. Failed cumulative read while cumulative wrote in _persist_granular_sessions & _try_collect_watermarked
    #    (_legacy_wrote path when snapshots is None)
    def _fake_collect_cumulative(*, database_path, pricing, cumulative, issues):
        issues.append("opencode_cumulative_source_unavailable")
        return [{"status": "partial", "eventsWritten": 1, "unpricedEventsWritten": 0, "issues": []}], None

    monkeypatch.setattr(opencode_granular, "_collect_cumulative", _fake_collect_cumulative)

    def _run_failed_cum(is_baseline: bool):
        _restore_work_db(seed_db, work_db)
        try:
            wm_fn = _baseline_opencode_try_collect_watermarked if is_baseline else opencode_granular._try_collect_watermarked
            persist_fn = _baseline_opencode_persist_granular_sessions if is_baseline else opencode_granular._persist_granular_sessions
            r_wm = wm_fn(database_path=work_db, pricing=pricing, path=src_sqlite, min_rows=2)
            assert r_wm is None  # Must return None when snapshots is None and legacy_wrote is truthy
            msgs, cum, iss, fmts = opencode_granular.read_source(src_sqlite)
            legacy_results, snapshots = opencode_granular._collect_cumulative(
                database_path=work_db, pricing=pricing, cumulative=cum, issues=iss
            )
            r_full = persist_fn(
                database_path=work_db,
                pricing=pricing,
                scope=opencode_granular._session_scope(work_db, src_sqlite),
                messages=msgs,
                cumulative=cum,
                snapshots=snapshots,
                legacy_results=legacy_results,
                issues=iss,
                formats=fmts,
                invalidate_on_unknown_cumulative=True,
            )
            return r_full, _snapshot_tables(work_db)
        finally:
            _reset_all_caches(work_db)

    r_fc_base, s_fc_base = _run_failed_cum(True)
    r_fc_curr, s_fc_curr = _run_failed_cum(False)
    assert r_fc_curr == r_fc_base
    _assert_snapshots_equal(s_fc_base, s_fc_curr)


def test_opencode_collect_real_watermark_threshold_equivalence(tmp_path: Path) -> None:
    """Trigger default WATERMARK_MIN_ROWS=2000 threshold inside _collect directly."""
    pricing = _build_test_pricing()
    seed_db = tmp_path / "seed2k.db"
    work_db = tmp_path / "work2k.db"
    initialize(seed_db)

    src_sqlite = tmp_path / "large_oc.db"
    msgs = [
        (
            f"m-{i:04d}",
            f"s-{i % 10}",
            1_780_000_000_000 + i,
            _opencode_msg_json(f"m-{i:04d}", f"s-{i % 10}", created_ms=1_780_000_000_000 + i, inp=10, read=0, out=5),
        )
        for i in range(2005)
    ]
    _create_opencode_sqlite(src_sqlite, v1_messages=msgs)

    def _run(fn):
        _restore_work_db(seed_db, work_db)
        try:
            r1 = fn(database_path=work_db, pricing=pricing, path=src_sqlite)
            r2 = fn(database_path=work_db, pricing=pricing, path=src_sqlite)
            return [r1, r2], _snapshot_tables(work_db)
        finally:
            _reset_all_caches(work_db)

    rb, sb = _run(_baseline_opencode_collect)
    rc, sc = _run(opencode_granular._collect)
    assert rc == rb
    assert rc[1]["sessionsSkippedUnchanged"] == 10
    _assert_snapshots_equal(sb, sc)


@pytest.mark.parametrize("seed", [1, 7, 42, 99])
def test_opencode_granular_randomized_equivalence(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    pricing = _build_test_pricing()
    seed_db = tmp_path / "seed_r.db"
    work_db = tmp_path / "work_r.db"
    initialize(seed_db)

    use_json = rng.random() < 0.35
    if use_json:
        src_path = tmp_path / "oc_json"
        for i in range(8):
            sid = f"js-{seed}-{i % 3}"
            sdir = src_path / sid
            sdir.mkdir(parents=True, exist_ok=True)
            if rng.random() < 0.15:
                (sdir / f"bad_{i}.json").write_text(json.dumps({"role": "unknown"}), encoding="utf-8")
            else:
                (sdir / f"m_{i}.json").write_text(
                    _opencode_msg_json(
                        f"jm-{seed}-{i}",
                        sid,
                        provider=rng.choice(["opencode", "opencode-go", "anthropic"]),
                        model_id=rng.choice(["glm-5", "alpha", "unpriced-m"]),
                        created_ms=1_780_000_000_000 + i * 1000,
                        inp=rng.randint(50, 500),
                        read=rng.randint(0, 50),
                        out=rng.randint(10, 200),
                    ),
                    encoding="utf-8",
                )
    else:
        src_path = tmp_path / f"oc_rand_{seed}.db"
        v1 = []
        v2 = []
        cum = []
        for i in range(10):
            sid = f"sqls-{seed}-{i % 3}"
            prov = rng.choice(["opencode", "opencode-go", "openai"])
            mod = rng.choice(["glm-5", "alpha", "unknown-x"])
            ts = 1_780_000_000_000 + i * 2000
            if rng.random() < 0.1:
                v1.append((f"bad-{i}", sid, ts, "{invalid-json"))
            elif i % 2 == 0:
                v1.append((f"m-{i}", sid, ts, _opencode_msg_json(f"m-{i}", sid, provider=prov, model_id=mod, created_ms=ts)))
            else:
                v2.append((f"m2-{i}", sid, "assistant", ts, _opencode_msg_json(f"m2-{i}", sid, provider=prov, model_id=mod, created_ms=ts)))
        if rng.random() < 0.6:
            for k in range(3):
                cum.append(
                    (
                        f"sqls-{seed}-{k}",
                        None,
                        "/w/p",
                        None,
                        json.dumps({"providerID": "opencode", "id": "glm-5"}),
                        None,
                        100 * (k + 1),
                        40 * (k + 1),
                        None,
                        10,
                        0,
                        1_780_000_000_000 + k * 5000,
                    )
                )
        _create_opencode_sqlite(src_path, sessions=cum, v1_messages=v1, v2_messages=v2)

    def _run(collect_fn):
        _restore_work_db(seed_db, work_db)
        try:
            r1 = collect_fn(database_path=work_db, pricing=pricing, path=src_path)
            r2 = collect_fn(database_path=work_db, pricing=pricing, path=src_path)
            return [r1, r2], _snapshot_tables(work_db)
        finally:
            _reset_all_caches(work_db)

    rb, sb = _run(_baseline_opencode_collect)
    rc, sc = _run(opencode_granular._collect)
    assert rc == rb
    _assert_snapshots_equal(sb, sc)


# ---------------------------------------------------------------------------
# Candidate #26: opencode_local.plan_rows & _ingest_cumulative vs 7c90b0d
# ---------------------------------------------------------------------------


def _baseline_opencode_plan_rows(
    snapshots: list[opencode_local.SessionSnapshot],
    previous: dict[str, dict | None],
    *,
    scope: str | None = None,
) -> tuple[list[UsageRow], dict[str, dict], list[tuple[str, str]]]:
    """Exact baseline from git show 7c90b0d:spend_app/adapters/opencode_local.py:plan_rows."""
    rows: list[UsageRow] = []
    next_state: dict[str, dict] = {}
    labels: list[tuple[str, str]] = []
    planned = {}
    for snapshot in sorted(snapshots, key=lambda item: item.observed_at):
        key = f"{snapshot.session_id}\x1f{snapshot.provider_id}"
        prev = planned.get(snapshot.session_id, previous.get(key))
        totals = opencode_local._counts(snapshot)
        if prev and prev.get("ambiguous"):
            labels.append(("", "opencode_ambiguous_cumulative_checkpoint"))
            continue
        if prev and parse_iso_time(prev.get("observed_at")) and snapshot.observed_at < parse_iso_time(prev["observed_at"]):
            labels.append(("", "opencode_stale_cumulative_snapshot"))
            continue
        if prev is None:
            rows.append(
                UsageRow(
                    source=opencode_local.SOURCE,
                    tool_key=opencode_local.tool_key_for_provider(snapshot.provider_id),
                    model_key=opencode_local.canonical_model(snapshot.model_id),
                    occurred_at=snapshot.observed_at,
                    session_id=snapshot.session_id,
                    project=snapshot.project,
                    input_tokens=snapshot.input_tokens + snapshot.cached_input_tokens,
                    cached_input_tokens=snapshot.cached_input_tokens,
                    cache_write_tokens=snapshot.cache_write_tokens,
                    cache_write_1h_tokens=0,
                    output_tokens=snapshot.output_tokens,
                    reasoning_tokens=snapshot.reasoning_tokens,
                    cost_usd=snapshot.cost_usd,
                    raw_id=opencode_local.cumulative_id("baseline", snapshot, totals, scope),
                )
            )
            labels.append((rows[-1].raw_id, opencode_local.BASELINE_ISSUE))
        else:
            prev_totals = tuple(prev[column] for column in opencode_local.COUNTER_COLUMNS)
            if any(now < was for now, was in zip(totals, prev_totals)):
                labels.append(("", "opencode_cumulative_decrease_requires_granular_evidence"))
                continue
            elif totals != prev_totals:
                delta_input = max(0, snapshot.input_tokens - prev["input_tokens"])
                delta_cached = max(0, snapshot.cached_input_tokens - prev["cached_input_tokens"])
                delta_write = max(0, snapshot.cache_write_tokens - prev["cache_write_tokens"])
                delta_output = max(0, snapshot.output_tokens - prev["output_tokens"])
                if delta_input + delta_cached + delta_write + delta_output > 0:
                    rows.append(
                        UsageRow(
                            source=opencode_local.SOURCE,
                            tool_key=opencode_local.tool_key_for_provider(snapshot.provider_id),
                            model_key=opencode_local.canonical_model(snapshot.model_id),
                            occurred_at=snapshot.observed_at,
                            session_id=snapshot.session_id,
                            project=snapshot.project,
                            input_tokens=delta_input + delta_cached,
                            cached_input_tokens=delta_cached,
                            cache_write_tokens=delta_write,
                            cache_write_1h_tokens=0,
                            output_tokens=delta_output,
                            reasoning_tokens=opencode_local.optional_delta(
                                snapshot.reasoning_tokens, prev.get("reasoning_tokens")
                            ) if delta_output else None,
                            cost_usd=opencode_local.cost_delta(snapshot.cost_usd, prev.get("cost_usd")),
                            raw_id=opencode_local.cumulative_id("delta", snapshot, totals, scope),
                        )
                    )
                    labels.append((rows[-1].raw_id, opencode_local.DELTA_ISSUE))
        planned[snapshot.session_id] = next_state[key] = {
            "input_tokens": snapshot.input_tokens,
            "cached_input_tokens": snapshot.cached_input_tokens,
            "cache_write_tokens": snapshot.cache_write_tokens,
            "output_tokens": snapshot.output_tokens,
            "reasoning_tokens": snapshot.reasoning_tokens,
            "cost_usd": snapshot.cost_usd,
            "model_id": snapshot.model_id,
            "observed_at": snapshot.observed_at.isoformat().replace("+00:00", "Z"),
        }
    return rows, next_state, labels


def _baseline_opencode_ingest_cumulative(
    *,
    database_path: Path,
    pricing: PricingEngine,
    source_database: Path,
    snapshots: list[opencode_local.SessionSnapshot] | None = None,
) -> dict:
    """Exact baseline from git show 7c90b0d:spend_app/adapters/opencode_local.py:_ingest_cumulative."""
    location, physical = opencode_local.source_identifiers(source_database)
    files = int(source_database.is_file())
    if snapshots is None:
        snapshots = opencode_local.read_session_snapshots(source_database) if files else []
    rows_by_id = {}
    next_state = {}
    labels = []
    issues = []
    deferred = set()
    repaired_sessions = set()
    history = {"historicalCorrections": 0, "historicalUnresolved": 0}
    scope = location

    def prepare(connection, _):
        from spend_app.adapters.opencode_granular import reconcile_cumulative, reattribute_cumulative
        from spend_app.adapters.opencode_cumulative_repair import (
            history_key,
            repair_provider_switch,
            repair_retained_provider_switches,
        )
        from spend_app.adapters.usage_repair import read_meta, write_meta

        nonlocal scope
        scope = opencode_local.source_scope(connection, location, physical)
        previous = {}
        for snapshot in snapshots:
            session = snapshot.session_id
            latest, logical = opencode_local.progress_for_location(connection, scope, session, snapshot)
            previous[f"{session}\x1f{snapshot.provider_id}"] = latest
            if logical and (len(logical) > 1 or snapshot.provider_id not in logical):
                key = history_key(session)
                status = read_meta(connection, key, None)
                if status is None:
                    if len(logical) > 1:
                        corrected = repair_provider_switch(connection, pricing, session, logical)
                        status = "unresolved" if corrected is None else "repaired"
                        history["historicalCorrections"] += corrected or 0
                        if corrected:
                            repaired_sessions.add(session)
                    else:
                        status = "current"
                    write_meta(connection, key, status)
                if status == "unresolved":
                    issues.append("opencode_prior_provider_switch_could_not_be_verified")
                    history["historicalUnresolved"] += 1
        corrected, repaired, unresolved, pending = repair_retained_provider_switches(connection, pricing)
        repaired_sessions.update(repaired)
        history["historicalCorrections"] += corrected
        if unresolved:
            issues.append("opencode_retained_provider_switches_could_not_be_verified")
            history["retainedHistoricalUnresolved"] = unresolved
        if pending:
            history["historicalRepairPending"] = True
        reattribute_cumulative(connection, snapshots)
        rows, planned, found = _baseline_opencode_plan_rows(snapshots, previous, scope=scope)
        next_state.update(planned)
        labels.extend(found)
        issues.extend(issue for raw_id, issue in found if not raw_id)
        result = reconcile_cumulative(connection, rows, snapshots, issues, deferred)
        rows_by_id.update((row.raw_id, row) for row in result)
        return result

    def finalize(connection: sqlite3.Connection) -> None:
        overrides = TOOL_KEY_OVERRIDES.get() or {}
        for key, state in next_state.items():
            session_id, provider_id = key.split("\x1f", 1)
            if (session_id, provider_id) in deferred:
                continue
            write_opencode_progress(
                connection,
                session_id=session_id,
                provider_id=provider_id,
                input_tokens=state["input_tokens"],
                cached_input_tokens=state["cached_input_tokens"],
                cache_write_tokens=state["cache_write_tokens"],
                output_tokens=state["output_tokens"],
                reasoning_tokens=state["reasoning_tokens"],
                cost_usd=state["cost_usd"],
                model_id=state["model_id"],
                observed_at=state["observed_at"],
            )
            write_opencode_progress(
                connection,
                session_id=scope + ":" + session_id,
                provider_id=provider_id,
                input_tokens=state["input_tokens"],
                cached_input_tokens=state["cached_input_tokens"],
                cache_write_tokens=state["cache_write_tokens"],
                output_tokens=state["output_tokens"],
                reasoning_tokens=state["reasoning_tokens"],
                cost_usd=state["cost_usd"],
                model_id=state["model_id"],
                observed_at=state["observed_at"],
            )
        for raw_id, issue in labels:
            row = rows_by_id.get(raw_id)
            if row is None:
                continue
            record_coverage_gap(
                connection,
                raw_id=raw_id,
                source=opencode_local.SOURCE,
                tool_key=overrides.get(row.tool_key, row.tool_key),
                model_key=row.model_key,
                occurred_at=row.occurred_at.isoformat().replace("+00:00", "Z"),
                issue=issue,
            )
        sessions = repaired_sessions | {row.session_id for row in rows_by_id.values()}
        if sessions:
            from spend_app.adapters.traycer_local import reconcile_opencode_mirrors

            reconcile_opencode_mirrors(connection, sessions)

    result = persist_rows(
        database_path=database_path,
        pricing=pricing,
        source=opencode_local.SOURCE,
        usage_rows=(),
        prepare=prepare,
        finalize=finalize,
        issues=issues,
    )
    return {
        **result,
        **history,
        "files": files,
        "eventsSeen": len(snapshots),
        "eventsAccepted": len(snapshots) if not issues else result["eventsAccepted"],
        "issues": sorted(set(issues)),
    }


def _snap(
    sid: str,
    prov: str,
    model: str,
    ts_sec: int,
    *,
    inp: int,
    cached: int = 0,
    write: int = 0,
    out: int,
    reasoning: int | None = None,
    cost: float | None = None,
) -> opencode_local.SessionSnapshot:
    return opencode_local.SessionSnapshot(
        session_id=sid,
        provider_id=prov,
        model_id=model,
        project="proj-oc",
        input_tokens=inp,
        cached_input_tokens=cached,
        cache_write_tokens=write,
        output_tokens=out,
        reasoning_tokens=reasoning,
        cost_usd=cost,
        observed_at=datetime.fromtimestamp(1_780_000_000 + ts_sec, UTC),
    )


def test_opencode_plan_rows_edge_cases_equivalence() -> None:
    snapshots = [
        # Baseline + monotonic delta (with output increase -> keeps reasoning delta)
        _snap("s1", "opencode", "glm-5", 10, inp=100, cached=20, write=5, out=40, reasoning=10, cost=0.1),
        _snap("s1", "opencode", "glm-5", 20, inp=180, cached=30, write=5, out=60, reasoning=15, cost=0.3),
        # Zero delta (same totals, different ts)
        _snap("s1", "opencode", "glm-5", 30, inp=180, cached=30, write=5, out=60, reasoning=15, cost=0.3),
        # Input-only delta (delta_output == 0 -> reasoning_tokens must be None)
        _snap("s1", "opencode", "glm-5", 40, inp=200, cached=30, write=5, out=60, reasoning=20, cost=0.35),
        # Multi-provider switch inside batch
        _snap("s1", "anthropic", "claude-sonnet-4-5", 50, inp=250, cached=30, write=5, out=90, reasoning=None, cost=None),
        # Counter decrease against previous
        _snap("s2", "opencode", "glm-5", 60, inp=90, cached=0, write=0, out=50, reasoning=0, cost=0.2),
        # Stale timestamp against previous
        _snap("s3", "opencode", "glm-5", 5, inp=500, cached=0, write=0, out=100),
        # Ambiguous checkpoint in previous
        _snap("s4", "opencode", "glm-5", 10, inp=100, cached=0, write=0, out=50),
    ]
    previous = {
        "s2\x1fopencode": {
            "input_tokens": 100, "cached_input_tokens": 0, "cache_write_tokens": 0,
            "output_tokens": 50, "reasoning_tokens": 0, "cost_usd": 0.2,
            "model_id": "glm-5", "observed_at": "2026-06-01T00:00:10Z",
        },
        "s3\x1fopencode": {
            "input_tokens": 100, "cached_input_tokens": 0, "cache_write_tokens": 0,
            "output_tokens": 50, "reasoning_tokens": None, "cost_usd": None,
            "model_id": "glm-5", "observed_at": datetime.fromtimestamp(1_780_000_020, UTC).isoformat().replace("+00:00", "Z"),
        },
        "s4\x1fopencode": {"ambiguous": True},
    }
    for scope in (None, "a" * 24):
        assert opencode_local.plan_rows(snapshots, previous, scope=scope) == _baseline_opencode_plan_rows(snapshots, previous, scope=scope)


@pytest.mark.parametrize("seed", [1, 7, 42, 99, 2026])
def test_opencode_plan_rows_randomized_equivalence(seed: int) -> None:
    rng = random.Random(seed)
    previous: dict[str, dict | None] = {}
    snapshots: list[opencode_local.SessionSnapshot] = []
    for i in range(60):
        sid = f"rs-{i % 8}"
        prov = rng.choice(["opencode", "anthropic", "openai", "opencode-go"])
        key = f"{sid}\x1f{prov}"
        if key not in previous and rng.random() < 0.45:
            r = rng.random()
            if r < 0.15:
                previous[key] = {"ambiguous": True}
            else:
                previous[key] = {
                    "input_tokens": rng.randint(50, 300),
                    "cached_input_tokens": rng.randint(0, 40),
                    "cache_write_tokens": rng.randint(0, 20),
                    "output_tokens": rng.randint(20, 100),
                    "reasoning_tokens": rng.choice([None, 0, 10]),
                    "cost_usd": rng.choice([None, 0.05, 0.1]),
                    "model_id": "glm-5",
                    "observed_at": datetime.fromtimestamp(1_780_000_000 + rng.randint(0, 40), UTC).isoformat().replace("+00:00", "Z"),
                }
        snapshots.append(
            _snap(
                sid,
                prov,
                rng.choice(["glm-5", "alpha", "unknown"]),
                rng.randint(1, 100),
                inp=rng.randint(40, 600),
                cached=rng.randint(0, 60),
                write=rng.randint(0, 30),
                out=rng.randint(10, 200),
                reasoning=rng.choice([None, 0, 5, 25]),
                cost=rng.choice([None, 0.01, 0.25, 0.5]),
            )
        )
    scope = None if seed % 2 else ("b" * 24)
    assert opencode_local.plan_rows(snapshots, previous, scope=scope) == _baseline_opencode_plan_rows(snapshots, previous, scope=scope)


def test_opencode_ingest_cumulative_multi_step_equivalence(tmp_path: Path, monkeypatch) -> None:
    pricing = _build_test_pricing()
    seed_db = tmp_path / "cum_seed.db"
    work_db = tmp_path / "cum_work.db"
    src_db = tmp_path / "source_oc.db"
    src_db.write_bytes(b"placeholder")
    initialize(seed_db)

    with connect(seed_db) as conn:
        _seed_retained_provider_switch(conn, "ret-cum-1")
        # Legacy unscoped checkpoint for s-legacy (to test exact match attachment vs ambiguity)
        write_opencode_progress(
            conn,
            session_id="s-legacy-match",
            provider_id="opencode",
            input_tokens=100,
            cached_input_tokens=10,
            cache_write_tokens=0,
            output_tokens=50,
            reasoning_tokens=None,
            cost_usd=None,
            model_id="glm-5",
            observed_at=datetime.fromtimestamp(1_780_000_010, UTC).isoformat().replace("+00:00", "Z"),
        )
        write_opencode_progress(
            conn,
            session_id="s-legacy-ambig",
            provider_id="opencode",
            input_tokens=100,
            cached_input_tokens=10,
            cache_write_tokens=0,
            output_tokens=50,
            reasoning_tokens=None,
            cost_usd=None,
            model_id="glm-5",
            observed_at=datetime.fromtimestamp(1_780_000_010, UTC).isoformat().replace("+00:00", "Z"),
        )

    pass1 = [
        _snap("s1", "opencode", "glm-5", 10, inp=200, cached=20, out=80, reasoning=10, cost=0.15),
        _snap("s-legacy-match", "opencode", "glm-5", 10, inp=100, cached=10, out=50),
        _snap("s-legacy-ambig", "opencode", "glm-5", 20, inp=150, cached=10, out=70),  # mismatch -> ambiguous
    ]
    pass2 = [
        _snap("s1", "anthropic", "glm-5", 30, inp=350, cached=20, out=130, reasoning=20, cost=0.40),
        _snap("s2", "opencode", "alpha", 35, inp=120, cached=0, out=40),
    ]

    def _run_seq(fn):
        _restore_work_db(seed_db, work_db)
        try:
            r1 = fn(database_path=work_db, pricing=pricing, source_database=src_db, snapshots=pass1)
            r2 = fn(database_path=work_db, pricing=pricing, source_database=src_db, snapshots=pass2)
            return [r1, r2], _snapshot_tables(work_db)
        finally:
            _reset_all_caches(work_db)

    rb, sb = _run_seq(_baseline_opencode_ingest_cumulative)
    rc, sc = _run_seq(opencode_local._ingest_cumulative)
    assert rc == rb
    _assert_snapshots_equal(sb, sc)
    assert rc[0]["historicalCorrections"] >= 1
    assert "opencode_ambiguous_cumulative_checkpoint" in rc[0]["issues"]


@pytest.mark.parametrize("seed", [1, 7, 42])
def test_opencode_ingest_cumulative_randomized_equivalence(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    pricing = _build_test_pricing()
    seed_db = tmp_path / "cum_rseed.db"
    work_db = tmp_path / "cum_rwork.db"
    src_db = tmp_path / "src_rand.db"
    src_db.write_bytes(b"rand")
    initialize(seed_db)

    batches = []
    for step in range(3):
        batch = []
        for s_idx in range(5):
            sid = f"cs-{s_idx}"
            prov = rng.choice(["opencode", "anthropic", "openai"])
            batch.append(
                _snap(
                    sid,
                    prov,
                    rng.choice(["glm-5", "alpha", "unknown-m"]),
                    step * 30 + rng.randint(1, 20),
                    inp=100 * (step + 1) + rng.randint(0, 50),
                    cached=rng.randint(0, 20),
                    write=rng.randint(0, 10),
                    out=40 * (step + 1) + rng.randint(0, 20),
                    reasoning=rng.choice([None, 5 * (step + 1)]),
                    cost=rng.choice([None, round(0.1 * (step + 1), 2)]),
                )
            )
        batches.append(batch)

    def _run_seq(fn):
        _restore_work_db(seed_db, work_db)
        try:
            res = [fn(database_path=work_db, pricing=pricing, source_database=src_db, snapshots=b) for b in batches]
            return res, _snapshot_tables(work_db)
        finally:
            _reset_all_caches(work_db)

    rb, sb = _run_seq(_baseline_opencode_ingest_cumulative)
    rc, sc = _run_seq(opencode_local._ingest_cumulative)
    assert rc == rb
    _assert_snapshots_equal(sb, sc)


# ---------------------------------------------------------------------------
# Candidate #28: claude_local._parse_for_ingest vs 7c90b0d
# ---------------------------------------------------------------------------


def _baseline_claude_parse_for_ingest(
    path: Path, stat, tail: dict | None
) -> tuple[dict, list[Observation], int, int, bool, int, dict | None]:
    """Exact baseline from git show 7c90b0d:spend_app/adapters/claude_local.py:_parse_for_ingest."""
    from spend_app.adapters.claude_records import reduce_records_into

    if claude_local.parse_file_with_health is not claude_local._DEFAULT_PARSE_FILE_WITH_HEALTH or (
        tail is None and stat.st_size < claude_local._TAIL_MIN_BYTES
    ):
        session, events, health = claude_local.parse_file_with_health(path)
        unusable = health.quarantined + health.skipped
        return session, events, len(events), unusable, health.partial, health.parsed, None

    ino = getattr(stat, "st_ino", 0)
    ctime_ns = getattr(stat, "st_ctime_ns", 0)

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
                    offset = tail["offset"]
                    line_num = tail["line_number"]
                    last_ended_nl = True
                    saw_bytes = False
                    observations = dict(tail["observations"])
                    known_scope = dict(tail["known_scope"])
                    session = dict(tail["session"])
                    touched: set[str] = set()
                    delta_parsed_lines = 0
                    for raw_line in raw_handle:
                        saw_bytes = True
                        offset += len(raw_line)
                        last_ended_nl = raw_line.endswith(b"\n")
                        line_num += 1
                        record, _ = parse_jsonl_record(
                            raw_line.decode("utf-8", errors="replace"),
                            line_number=line_num,
                            location="claude",
                            health=delta_health,
                        )
                        if record is not None:
                            delta_parsed_lines += 1
                            touched.update(
                                reduce_records_into(
                                    (record,),
                                    delta_health,
                                    path.stem,
                                    observations=observations,
                                    known_scope=known_scope,
                                    session=session,
                                )
                            )
                    if saw_bytes and last_ended_nl:
                        delta_health.parsed = delta_parsed_lines
                        changed_events = [observations[k] for k in touched]
                        latest_time = tail["latest_time"]
                        for ev in changed_events:
                            if latest_time is None or ev.occurred_at > latest_time:
                                latest_time = ev.occurred_at
                        total_unusable = tail["unusable"] + delta_health.quarantined + delta_health.skipped
                        total_partial = tail["partial"] or delta_health.partial
                        total_parsed_lines = tail["parsed_lines"] + delta_parsed_lines
                        retired_events = int(tail.get("retired_events", 0))
                        total_events = retired_events + len(observations)
                        next_tail = claude_local._build_tail_state(
                            ino=ino,
                            ctime_ns=ctime_ns,
                            offset=offset,
                            prefix_hash=tail["prefix_hash"],
                            line_number=line_num,
                            session=session,
                            observations=observations,
                            known_scope=known_scope,
                            unusable=total_unusable,
                            partial=total_partial,
                            parsed_lines=total_parsed_lines,
                            latest_time=latest_time,
                            retired_events=retired_events,
                        )
                        return (
                            session,
                            changed_events,
                            total_events,
                            total_unusable,
                            total_partial,
                            delta_parsed_lines,
                            next_tail,
                        )
        except OSError:
            raise
        except Exception:
            pass

    health = SourceHealth()
    observations: dict = {}
    known_scope: dict = {}
    session: dict = {}
    prefix_buf = bytearray()
    offset = 0
    line_num = 0
    parsed_lines = 0
    last_ended_nl = True
    with open_binary_read_only(path) as raw_handle:
        for raw_line in raw_handle:
            if len(prefix_buf) < 4096:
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
                reduce_records_into(
                    (record,),
                    health,
                    path.stem,
                    observations=observations,
                    known_scope=known_scope,
                    session=session,
                )
    health.parsed = parsed_lines
    events = list(observations.values())
    unusable = health.quarantined + health.skipped
    latest_time = max((ev.occurred_at for ev in events), default=None)
    next_tail = (
        claude_local._build_tail_state(
            ino=ino,
            ctime_ns=ctime_ns,
            offset=offset,
            prefix_hash=hashlib.blake2b(bytes(prefix_buf), digest_size=16).hexdigest(),
            line_number=line_num,
            session=session,
            observations=observations,
            known_scope=known_scope,
            unusable=unusable,
            partial=health.partial,
            parsed_lines=parsed_lines,
            latest_time=latest_time,
        )
        if offset >= claude_local._TAIL_MIN_BYTES and last_ended_nl
        else None
    )
    return session, events, len(events), unusable, health.partial, parsed_lines, next_tail


def _claude_line(
    session_id: str,
    msg_id: str,
    req_id: str,
    ts: str,
    *,
    model: str = "claude-sonnet-5",
    inp: int = 100,
    cached: int = 20,
    write: int = 0,
    out: int = 40,
    pad: str = "",
    stop_reason: str | None = "end_turn",
) -> bytes:
    obj = {
        "type": "assistant",
        "sessionId": session_id,
        "requestId": req_id,
        "uuid": f"u-{req_id}",
        "timestamp": ts,
        "cwd": "/work/claude-proj",
        "message": {
            "id": msg_id,
            "model": model,
            "stop_reason": stop_reason,
            "usage": {
                "input_tokens": inp,
                "cache_read_input_tokens": cached,
                "cache_creation_input_tokens": write,
                "output_tokens": out,
            },
        },
    }
    if pad:
        obj["pad"] = pad
    return (json.dumps(obj) + "\n").encode("utf-8")


def _assert_claude_tuple_equal(actual: tuple, expected: tuple) -> None:
    s_a, ev_a, tot_a, unu_a, part_a, raw_a, tail_a = actual
    s_e, ev_e, tot_e, unu_e, part_e, raw_e, tail_e = expected
    assert s_a == s_e
    assert tot_a == tot_e
    assert unu_a == unu_e
    assert part_a == part_e
    assert raw_a == raw_e
    assert ev_a == ev_e
    assert [e.row.raw_id for e in ev_a] == [e.row.raw_id for e in ev_e]
    if tail_e is None:
        assert tail_a is None
    else:
        assert tail_a == tail_e
        assert list(tail_a["observations"].keys()) == list(tail_e["observations"].keys())


def test_claude_parse_for_ingest_edge_cases_and_tail_equivalence(tmp_path: Path) -> None:
    p = tmp_path / "claude-sess.jsonl"

    # 1. Small file (< _TAIL_MIN_BYTES): no tail retained
    small_bytes = (
        _claude_line("cs-1", "m1", "r1", "2026-06-10T01:00:00Z")
        + _claude_line("cs-1", "m2", "r2", "2026-06-10T01:01:00Z")
    )
    p.write_bytes(small_bytes)
    st_small = p.stat()
    curr_small = claude_local._parse_for_ingest(p, st_small, None)
    base_small = _baseline_claude_parse_for_ingest(p, st_small, None)
    _assert_claude_tuple_equal(curr_small, base_small)
    assert curr_small[6] is None

    # 2. Large file (>= _TAIL_MIN_BYTES = 256 KiB): full parse builds next_tail
    pad = "x" * 600
    large_chunks = [
        _claude_line("cs-big", f"m{i}", f"r{i}", f"2026-06-10T02:{i // 60:02d}:{i % 60:02d}Z", pad=pad)
        for i in range(460)
    ]
    p.write_bytes(b"".join(large_chunks))
    st_large = p.stat()
    assert st_large.st_size >= claude_local._TAIL_MIN_BYTES
    curr_large = claude_local._parse_for_ingest(p, st_large, None)
    base_large = _baseline_claude_parse_for_ingest(p, st_large, None)
    _assert_claude_tuple_equal(curr_large, base_large)
    assert curr_large[6] is not None

    # 3. Incremental tail append: valid new lines + duplicate revision + malformed line
    #    + exceeding _TAIL_MAX_OBS_PER_FILE (512) so retired_events increments
    append_chunks = [
        # Duplicate older revision on r1 (quarantined)
        _claude_line("cs-big", "m1", "r1", "2026-06-10T01:59:00Z", out=99),
        b"{malformed-line-in-append\n",
    ] + [
        _claude_line("cs-big", f"m{i}", f"r{i}", f"2026-06-10T03:{(i - 460) // 60:02d}:{(i - 460) % 60:02d}Z")
        for i in range(460, 530)  # pushes total observations from 460 -> 530 (> 512)
    ]
    with p.open("ab") as fh:
        fh.write(b"".join(append_chunks))
    st_app = p.stat()
    curr_app = claude_local._parse_for_ingest(p, st_app, curr_large[6])
    base_app = _baseline_claude_parse_for_ingest(p, st_app, base_large[6])
    _assert_claude_tuple_equal(curr_app, base_app)
    assert curr_app[2] == 530
    assert curr_app[6]["retired_events"] == 530 - claude_local._TAIL_MAX_OBS_PER_FILE

    # 4. Another valid append on retired tail preserves retired_events count
    with p.open("ab") as fh:
        fh.write(_claude_line("cs-big", "m530", "r530", "2026-06-10T04:00:00Z"))
    st_app2 = p.stat()
    curr_app2 = claude_local._parse_for_ingest(p, st_app2, curr_app[6])
    base_app2 = _baseline_claude_parse_for_ingest(p, st_app2, base_app[6])
    _assert_claude_tuple_equal(curr_app2, base_app2)
    assert curr_app2[2] == 531

    # 5. Incomplete trailing newline -> falls back to full parse & next_tail is None
    with p.open("ab") as fh:
        fh.write(_claude_line("cs-big", "m531", "r531", "2026-06-10T04:01:00Z").rstrip(b"\n"))
    st_incomp = p.stat()
    curr_incomp = claude_local._parse_for_ingest(p, st_incomp, curr_app2[6])
    base_incomp = _baseline_claude_parse_for_ingest(p, st_incomp, base_app2[6])
    _assert_claude_tuple_equal(curr_incomp, base_incomp)
    assert curr_incomp[6] is None

    # 6. Prefix change fallback: overwrite first byte while keeping larger size -> falls back to full parse
    old_bytes = p.read_bytes()
    newline_first = old_bytes.index(b"\n")
    tampered = b" " + old_bytes[1:newline_first] + b"\n" + old_bytes[newline_first + 1 :] + _claude_line("cs-big", "m532", "r532", "2026-06-10T04:02:00Z")
    p.write_bytes(tampered)
    st_pref = p.stat()
    curr_pref = claude_local._parse_for_ingest(p, st_pref, curr_app2[6])
    base_pref = _baseline_claude_parse_for_ingest(p, st_pref, base_app2[6])
    _assert_claude_tuple_equal(curr_pref, base_pref)
    assert curr_pref[6] is not None


@pytest.mark.parametrize("seed", [1, 7, 42])
def test_claude_parse_for_ingest_randomized_equivalence(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    p = tmp_path / f"claude_rand_{seed}.jsonl"
    pad = "p" * 600
    initial_n = 450 if seed % 2 else 15
    init_lines = [
        _claude_line(
            f"crs-{seed}",
            f"m{i}",
            f"r{i}",
            f"2026-06-11T00:{i // 60:02d}:{i % 60:02d}Z",
            pad=pad if initial_n > 100 else "",
            out=rng.randint(10, 200),
        )
        for i in range(initial_n)
    ]
    p.write_bytes(b"".join(init_lines))
    st = p.stat()
    curr_res = claude_local._parse_for_ingest(p, st, None)
    base_res = _baseline_claude_parse_for_ingest(p, st, None)
    _assert_claude_tuple_equal(curr_res, base_res)

    for step in range(3):
        extra = []
        for k in range(rng.randint(2, 6)):
            r = rng.random()
            if r < 0.15:
                extra.append(f"{{bad-rand-{step}-{k}\n".encode("utf-8"))
            elif r < 0.35:
                # Revision of earlier request
                idx = rng.randint(0, initial_n - 1)
                extra.append(
                    _claude_line(
                        f"crs-{seed}",
                        f"m{idx}",
                        f"r{idx}",
                        f"2026-06-11T01:{step:02d}:{k:02d}Z",
                        out=rng.randint(50, 300),
                    )
                )
            else:
                new_id = initial_n + step * 10 + k
                extra.append(
                    _claude_line(
                        f"crs-{seed}",
                        f"m{new_id}",
                        f"r{new_id}",
                        f"2026-06-11T02:{step:02d}:{k:02d}Z",
                        out=rng.randint(20, 400),
                    )
                )
        payload = b"".join(extra)
        if step == 2 and rng.random() < 0.5:
            payload = payload.rstrip(b"\n")
        with p.open("ab") as fh:
            fh.write(payload)
        st = p.stat()
        curr_res = claude_local._parse_for_ingest(p, st, curr_res[6])
        base_res = _baseline_claude_parse_for_ingest(p, st, base_res[6])
        _assert_claude_tuple_equal(curr_res, base_res)
