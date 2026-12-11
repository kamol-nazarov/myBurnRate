"""Is this computer's usage current? One local, read-only answer.

The dashboard on a spoke shows the hub's figures, so the hub's status cannot
say that a source on *this* computer stopped collecting, that a quota meter is
holding an old reading, or that this computer stopped syncing. This report
answers those questions from local state only and is never proxied to the hub.

It also carries the ingest heartbeat the watchdog uses to restart a service
whose collection loop has stalled while its web server still answers.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import UTC, datetime

from spend_app import __version__
from spend_app.config import LOCAL_INGEST_INTERVAL_SECONDS
from spend_app.timeutil import iso_utc as _iso, parse_utc as _parse

LOG = logging.getLogger("burnrate.ingest")

# A quota reading older than this is "held": the meter shows a value that the
# lane has not confirmed recently (429 back-off, endpoint answering without
# usage, collector failing). The slowest healthy idle cadence is 5 minutes.
LANE_HELD_AFTER_SECONDS = 15 * 60
# Said of a meter whose polls succeed but keep returning the same reading, over
# a day old, while its tool is in use (reading_age.OLD_AFTER_SECONDS): the
# source itself has to take a new one.
OLD_READING_DETAIL = ("Polls keep confirming this reading, but its source took it more than a day ago and has not "
                      "refreshed it since. It updates the next time the tool fetches its usage.")
# Steady-pass runtime limit and the idle deadline at the default cadence.
INGEST_STALLED_AFTER_SECONDS = 10 * 60
# The first pass after a start re-reads every store (about 5 minutes on a busy
# machine); it gets longer so the watchdog never restarts a slow cold start.
FIRST_PASS_STALLED_AFTER_SECONDS = 30 * 60
# A spoke that has not reached its hub for this long is out of sync.
SYNC_STALE_AFTER_SECONDS = 10 * 60
# Sources not attempted for this long were removed or disabled; not an alarm.
RETIRED_AFTER_SECONDS = 24 * 3600
HUB_VERSION_TTL_SECONDS = 600

SOURCE_NAMES = {
    "codex_local": "Codex",
    "claude_local": "Claude Code",
    "opencode_local": "OpenCode",
    "zcode_local": "ZCode",
    "grok_local": "Grok",
    "traycer_local": "Traycer",
    "antigravity_local": "Antigravity",
    "muse_local": "Muse",
    "copilot_local": "GitHub Copilot",
    "qoder_local": "Qoder",
    "minimax_local": "MiniMax Agent",
    "openai_admin": "OpenAI admin",
    "anthropic_admin": "Anthropic admin",
    "openrouter": "OpenRouter",
    "deepseek": "DeepSeek",
}

# Quota lanes by provider, as the HUD names them.
LANE_NAMES = {
    "claude-code": "Claude",
    "codex": "Codex",
    "antigravity": "Antigravity",
    "grok": "Grok",
    "muse": "Muse",
    "opencode": "Z.ai",
    "opencode-go": "OpenCode Go",
    "openrouter": "OpenRouter",
    "deepseek": "DeepSeek",
}

_STARTED_MONO = time.monotonic()
_COLLECTION_RESUMED_MONO: float | None = None
_LOCK = threading.Lock()
# "database" (a local path) and "startedAt" (only meaningful while a pass runs) stay internal.
_INTERNAL = ("database", "startedAt")
_HEARTBEAT: dict = {
    "startedMono": None, "startedAt": None, "finishedAt": None, "seconds": None, "slowest": [], "failed": [],
    "passes": 0, "database": None,
}
# One summary line every so often, however quiet the passes are.
SUMMARY_INTERVAL_SECONDS = 15 * 60
# A pass slower than this is worth a line of its own even when it wrote nothing.
SLOW_PASS_SECONDS = 5.0
_SUMMARY: dict = {"since": None, "passes": 0, "written": 0, "seconds": [], "deferred": {}, "tiers": {}}
_HUB_VERSION: dict = {"checkedMono": None, "version": None, "build": None, "refreshing": False}


def reset_state() -> None:
    global _STARTED_MONO, _COLLECTION_RESUMED_MONO
    with _LOCK:
        _STARTED_MONO = time.monotonic()
        _COLLECTION_RESUMED_MONO = None
        _HEARTBEAT.update(startedMono=None, startedAt=None, finishedAt=None, seconds=None, slowest=[], failed=[],
                          passes=0, database=None)
        _SUMMARY.update(since=None, passes=0, written=0, seconds=[], deferred={}, tiers={})
        _HUB_VERSION.update(checkedMono=None, version=None, build=None, refreshing=False)


def _database_key(database) -> str | None:
    """One computer has one identity per database file; an in-memory database has none."""
    text = os.fspath(database) if database is not None else ""
    return os.path.normcase(os.path.abspath(text)) if text and text != ":memory:" else None


def pass_started(database_path=None) -> None:
    with _LOCK:
        _HEARTBEAT["startedMono"] = time.monotonic()
        _HEARTBEAT["startedAt"] = _iso(datetime.now(UTC))
        if database_path is not None:
            _HEARTBEAT["database"] = _database_key(database_path)


def collection_resumed() -> None:
    """Start the watchdog grace period when a viewer resumes idle collection."""
    global _COLLECTION_RESUMED_MONO
    with _LOCK:
        # Renewed demand must never excuse a pass that is already stuck.
        if _HEARTBEAT["startedMono"] is not None:
            return
        _COLLECTION_RESUMED_MONO = time.monotonic()


def pass_finished(timings: dict[str, float], failed: list[str], seconds: float, now: datetime | None = None, *,
                  database_path=None, written: int = 0, planned=None, errored: bool = False) -> None:
    """Record a finished local ingest pass and log it.

    The pass gets a line of its own only when it wrote rows, took longer than
    ``SLOW_PASS_SECONDS``, or a source it ran failed. Otherwise it is DEBUG, and
    one INFO summary every ``SUMMARY_INTERVAL_SECONDS`` still shows the loop alive.
    """
    global _COLLECTION_RESUMED_MONO
    slowest = sorted(((key, round(value, 1)) for key, value in timings.items() if value >= 0.5), key=lambda item: -item[1])[:4]
    with _LOCK:
        _COLLECTION_RESUMED_MONO = None
        _HEARTBEAT.update(startedMono=None, startedAt=None, finishedAt=_iso(now or datetime.now(UTC)),
                          seconds=round(seconds, 1), slowest=[list(item) for item in slowest],
                          failed=sorted(failed), passes=_HEARTBEAT["passes"] + 1)
        if database_path is not None:
            _HEARTBEAT["database"] = _database_key(database_path)
    _log_pass(seconds, slowest, failed, written, planned, errored)


def _log_pass(seconds: float, slowest: list, failed: list[str], written: int, planned, errored: bool) -> None:
    detail = ", ".join(f"{key} {value}s" for key, value in slowest) or "all sources under 0.5s"
    if failed:
        detail += "; failed: " + ", ".join(sorted(failed))
    deferred = len(planned.deferred) if planned is not None else 0
    detail += f"; {written} rows written, {deferred} deferred by cadence"
    # A source that was deferred did not fail in this pass; its last failure was logged when it ran.
    failed_now = planned is None or any(key in planned.due for key in failed)
    if written or seconds > SLOW_PASS_SECONDS or errored or failed_now:
        LOG.info("local ingest pass %.1fs (%s)", seconds, detail)
    else:
        LOG.debug("local ingest pass %.1fs (%s)", seconds, detail)
    window = _close_summary(seconds, written, planned)
    if window is not None:
        ordered = sorted(window["seconds"])
        skipped = ", ".join(
            f"{key} x{count}" for key, count in sorted(window["deferred"].items(), key=lambda item: (-item[1], item[0]))
        ) or "none"
        tiers = window["tiers"]
        LOG.info(
            "local ingest %d min: %d passes, %d rows written, pass p50 %.2fs p95 %.2fs; "
            "sources active %d, recent %d, idle %d; skipped by cadence: %s",
            SUMMARY_INTERVAL_SECONDS // 60, window["passes"], window["written"],
            ordered[len(ordered) // 2], ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))],
            tiers.get("active", 0), tiers.get("recent", 0), tiers.get("idle", 0), skipped,
        )


def _close_summary(seconds: float, written: int, planned) -> dict | None:
    """Fold the pass into the running window; return the window once SUMMARY_INTERVAL_SECONDS passed."""
    clock = time.monotonic()
    with _LOCK:
        window = _SUMMARY
        if window["since"] is None:
            window["since"] = clock
        window["passes"] += 1
        window["written"] += int(written)
        window["seconds"].append(float(seconds))
        if planned is not None:
            for key in planned.deferred:
                window["deferred"][key] = window["deferred"].get(key, 0) + 1
            window["tiers"] = planned.tier_counts()
        if clock - window["since"] < SUMMARY_INTERVAL_SECONDS:
            return None
        closed = {
            "passes": window["passes"], "written": window["written"], "seconds": window["seconds"],
            "deferred": dict(window["deferred"]), "tiers": dict(window["tiers"]),
        }
        window.update(since=clock, passes=0, written=0, seconds=[], deferred={}, tiers={})
        return closed


def last_pass(database, now: datetime | None = None) -> datetime | None:
    """When this process's collection loop last showed life for ``database``, if that was by ``now``.

    A finished pass counts, and so does the start of one that is still running.
    None before the first pass, for another database, or when ``now`` is not the
    clock the pass ran on (an injected test time).
    """
    with _LOCK:
        if _HEARTBEAT["database"] is None or _HEARTBEAT["database"] != _database_key(database):
            return None
        instants = [_HEARTBEAT["finishedAt"]]
        if _HEARTBEAT["startedMono"] is not None:
            instants.append(_HEARTBEAT["startedAt"])
    moments = [
        moment for moment in (_parse(value) for value in instants)
        if moment is not None and (now is None or moment <= now)
    ]
    return max(moments) if moments else None


def heartbeat(
    now: datetime | None = None, *, cadence_seconds: int = LOCAL_INGEST_INTERVAL_SECONDS
) -> dict:
    now = now or datetime.now(UTC)
    with _LOCK:
        beat = {key: value for key, value in _HEARTBEAT.items() if key not in _INTERNAL}
        clock = time.monotonic()
        uptime = clock - _STARTED_MONO
        resumed = _COLLECTION_RESUMED_MONO
    finished = _parse(beat["finishedAt"])
    age = (now - finished).total_seconds() if finished is not None else None
    started = beat["startedMono"]
    running_for = clock - started if started is not None else None
    limit = INGEST_STALLED_AFTER_SECONDS if beat["passes"] else FIRST_PASS_STALLED_AFTER_SECONDS
    if running_for is not None:
        stalled = running_for > limit
    else:
        idle_for = age if age is not None else uptime
        if resumed is not None:
            idle_for = min(idle_for, clock - resumed)
        if beat["passes"] and resumed is None:
            # Keep the default grace and wait longer when the next scheduled
            # pass is farther away. Startup and an explicit resume run promptly.
            limit += max(0, cadence_seconds - LOCAL_INGEST_INTERVAL_SECONDS)
        stalled = idle_for > limit
    return {
        "lastPassAt": beat["finishedAt"],
        "lastPassAgeSeconds": None if age is None else max(0, int(age)),
        "lastPassSeconds": beat["seconds"],
        "running": running_for is not None,
        "runningSeconds": int(running_for) if running_for is not None else None,
        "slowest": beat["slowest"],
        "failed": beat["failed"],
        "uptimeSeconds": int(uptime),
        "passes": beat["passes"],
        "stalled": stalled,
    }


def _source_issues(connection, now: datetime) -> list[dict]:
    from spend_app.diagnostics import is_stale, safe_reason

    issues = []
    from spend_app.providers import RETIRED_SOURCES

    sources = [row[0] for row in connection.execute(
        "SELECT DISTINCT source FROM ingest_runs WHERE source NOT LIKE 'sync:%'") if row[0] not in RETIRED_SOURCES]
    for source in sorted(sources):
        latest = connection.execute(
            "SELECT status, finished_at, started_at, error FROM ingest_runs WHERE source=? ORDER BY id DESC LIMIT 1",
            (source,),
        ).fetchone()
        if latest is None or latest[0] in {"skipped", "running"}:
            continue
        attempted = _parse(latest[1] or latest[2])
        if attempted is None or (now - attempted).total_seconds() > RETIRED_AFTER_SECONDS:
            continue
        success = _parse(connection.execute(
            "SELECT MAX(finished_at) FROM ingest_runs WHERE source=? AND status IN ('success','partial')",
            (source,),
        ).fetchone()[0])
        age = None if success is None else max(0, int((now - success).total_seconds()))
        name = SOURCE_NAMES.get(source, source)
        if latest[0] == "failed":
            issues.append({"kind": "source", "key": source, "name": name, "short": name, "state": "failed", "severity": "warn",
                           "ageSeconds": age, "detail": safe_reason(latest[3], source) or "The latest collection failed."})
        elif is_stale(source, age, connection):
            issues.append({"kind": "source", "key": source, "name": name, "short": name, "state": "stale", "severity": "warn",
                           "ageSeconds": age, "detail": "No successful collection since the last pass."})
    return issues


def _lane_issues(connection, now: datetime) -> list[dict]:
    from spend_app import reading_age

    issues = []
    rows = connection.execute(
        "SELECT q.provider_key, q.limit_key, q.label, q.unit, q.resets_at, q.polled_at, q.observed_at FROM quotas q "
        "JOIN (SELECT provider_key, limit_key, MAX(polled_at) AS polled FROM quotas "
        "      WHERE source NOT LIKE 'sync:%' GROUP BY provider_key, limit_key) latest "
        "ON latest.provider_key=q.provider_key AND latest.limit_key=q.limit_key AND latest.polled=q.polled_at "
        "WHERE q.source NOT LIKE 'sync:%'"
    ).fetchall()
    seen = set()
    used_here: set[str] | None = None
    for provider, limit, label, unit, resets_at, polled_at, observed_at in rows:
        # Cursor is no longer polled; an old reading is not a held lane.
        if (provider, limit) in seen or unit == "unavailable" or provider == "cursor":
            continue
        seen.add((provider, limit))
        polled = _parse(polled_at)
        reset = _parse(resets_at)
        if polled is None or (reset is not None and reset <= now):
            continue  # a reset window is masked on the meter, not held
        age = int((now - polled).total_seconds())
        old_reading = False
        if age <= LANE_HELD_AFTER_SECONDS:
            # Polls still confirm the value, but the value itself can be old: a
            # cached reading is re-read unchanged for days. Over a day old it is
            # a held meter while the tool is in use on this computer. Less than
            # that is the cache's ordinary state, an idle tool's last reading is
            # expected to age, and a reading of unknown age is not judged.
            taken = reading_age.observed_time(
                {"provider_key": provider, "unit": unit, "observed_at": observed_at, "polled_at": polled_at}, now)
            taken_age = None if taken is None else int((now - taken).total_seconds())
            if taken_age is None or taken_age <= reading_age.OLD_AFTER_SECONDS:
                continue
            if used_here is None:
                from spend_app.capacity_forecast import active_provider_keys

                used_here = active_provider_keys(connection, now, local_only=True)
            if provider not in used_here:
                continue
            age, old_reading = taken_age, True
        name = str(label or limit).split(" — ", 1)[0]
        if old_reading:
            reason = OLD_READING_DETAIL
        else:
            # The lane's newest unavailable sample says why polls stopped confirming it.
            why = connection.execute(
                "SELECT label FROM quotas WHERE provider_key=? AND unit='unavailable' AND polled_at>? "
                "AND source NOT LIKE 'sync:%' ORDER BY polled_at DESC LIMIT 1",
                (provider, polled_at),
            ).fetchone()
            reason = str(why[0]).split(" — ", 1)[1] if why and " — " in str(why[0]) else None
        from spend_app.aggregate import provider_meta
        from spend_app.limits import MUSE_IDLE_DETAIL

        severity = "warn"
        if provider == "muse" and reason == MUSE_IDLE_DETAIL:
            used_since = connection.execute(
                "SELECT 1 FROM usage_events WHERE tool_key='muse' AND raw_id NOT LIKE 'm:%' AND occurred_at>? "
                "UNION ALL "
                "SELECT 1 FROM unpriced_usage_events WHERE tool_key='muse' AND raw_id NOT LIKE 'm:%' AND occurred_at>? "
                "LIMIT 1",
                (polled_at, polled_at),
            ).fetchone()
            if not used_since:
                severity = "info"

        lane_name = LANE_NAMES.get(provider) or (provider_meta(provider) or {}).get("shortName") or provider
        short = f"{lane_name} {str(limit).replace('-', ' ')}"
        issues.append({"kind": "lane", "key": f"{provider}:{limit}", "name": name, "short": short, "state": "held", "severity": severity,
                       "ageSeconds": age, "detail": reason or "The meter shows the last confirmed reading; newer polls returned no value."})
    return sorted(issues, key=lambda item: -item["ageSeconds"])


def _machines(connection, now: datetime) -> list[dict]:
    machines = []
    for source, finished in connection.execute(
        "SELECT source, MAX(finished_at) FROM ingest_runs WHERE source LIKE 'sync:%' AND status IN ('success','partial') GROUP BY source"
    ):
        seen = _parse(finished)
        age = None if seen is None else max(0, int((now - seen).total_seconds()))
        machines.append({"key": source[5:], "lastSeenAt": finished, "ageSeconds": age,
                         "state": "online" if age is not None and age <= SYNC_STALE_AFTER_SECONDS else "quiet"})
    return sorted(machines, key=lambda item: item["key"])


def _sync_state(
    state: dict,
    now: datetime,
    heartbeat_state: dict,
    *,
    connection=None,
    database_path=None,
) -> tuple[dict | None, list[dict]]:
    if state.get("role") != "spoke":
        return None, []
    spoke = state.get("spokeConfig") or {}
    if not spoke.get("enabled"):
        return None, []
    from spend_app.setup_wizard import _safe_resolve_hub_url, normalize_spoke_sync_error

    last = _parse(spoke.get("lastSyncAt"))
    age = None if last is None else max(0, int((now - last).total_seconds()))
    last_error = normalize_spoke_sync_error(spoke.get("lastSyncError"))
    backoff = {
        "consecutiveFailures": 0,
        "circuitOpen": False,
        "nextRetryAt": None,
        "nextRetrySeconds": None,
        "lastError": None,
    }
    resolved_hub = ""
    if database_path is not None:
        from spend_app.connection_secrets import MACHINE_TOKEN_VAULT_REF, read_vault_secret
        from spend_app.hub_origin import hub_origin
        from spend_app.sync_backoff import spoke_sync_backoff_status, token_fingerprint

        raw_hub = (
            str(spoke.get("credentialOrigin") or spoke.get("hubUrl") or "").strip()
            or _safe_resolve_hub_url()
        )
        if raw_hub:
            try:
                resolved_hub = hub_origin(raw_hub)
            except ValueError:
                resolved_hub = raw_hub.rstrip("/")
        tok = ""
        if spoke.get("enabled") and not spoke.get("requiresHubSignIn"):
            tok = str(spoke.get("token") or "").strip()
            if not tok:
                tok = read_vault_secret(database_path, MACHINE_TOKEN_VAULT_REF) or ""
        if tok:
            backoff = spoke_sync_backoff_status(
                database_path,
                hub_url=resolved_hub or None,
                token_fingerprint=token_fingerprint(tok),
                now=now,
            )
    if last_error is None and backoff["lastError"] is not None:
        last_error = normalize_spoke_sync_error(backoff["lastError"])
    circuit_open = bool(backoff["circuitOpen"])
    error = bool(last_error) or circuit_open

    pending_events = 0
    if connection is not None:
        from spend_app.sync import pending_sync_summary

        pending_events = int(
            pending_sync_summary(connection, hub_url=resolved_hub or None).get("pendingEvents") or 0
        )

    sync = {
        "role": "spoke",
        "lastSyncAt": spoke.get("lastSyncAt"),
        "ageSeconds": age,
        "failing": error,
        "usageChangesPending": bool(spoke.get("usageChangesPending")),
    }
    if error or backoff["nextRetryAt"] is not None or circuit_open:
        sync["lastError"] = last_error
        sync["pendingEvents"] = pending_events
        sync["nextRetryAt"] = backoff["nextRetryAt"]
        sync["nextRetrySeconds"] = backoff["nextRetrySeconds"]
        sync["circuitOpen"] = circuit_open
    elif pending_events > 0:
        sync["pendingEvents"] = pending_events

    issues = []
    # The hub answered the last cycle but took nothing from it. That is
    # reported below as a failed sync, not as a hub that needs an update.
    refused = bool(spoke.get("usageRefused")) and error
    if refused:
        sync["usageRefused"] = True
    conflicts = spoke.get("usageLegacyConflicts")
    if type(conflicts) is int and conflicts > 0:
        sync["usageLegacyConflicts"] = conflicts
        issues.append({"kind": "sync", "key": "hub-recovery", "name": "Usage recovery", "short": "Usage recovery",
                       "state": "stale", "severity": "warn", "ageSeconds": age,
                       "detail": "The hub kept its accepted usage and retained conflicting legacy changes for recovery."})
    elif sync["usageChangesPending"] and not refused:
        issues.append({"kind": "sync", "key": "hub-upgrade", "name": "Hub update", "short": "Hub update",
                       "state": "stale", "severity": "warn", "ageSeconds": age,
                       "detail": "Update the hub to receive usage corrections and deletions. They remain queued on this computer."})
    # Sync runs after each ingest pass; judge its age only once a pass could have run.
    settled = heartbeat_state["uptimeSeconds"] > SYNC_STALE_AFTER_SECONDS
    if error or (settled and (age is None or age > SYNC_STALE_AFTER_SECONDS)):
        if last_error == "hub_rejected":
            detail = "This computer's sync session was rejected by its hub. Sign in again to reconnect."
        elif refused:
            detail = ("The hub did not accept this computer's usage: its record of this computer is out of step, "
                      "for example after the hub was restored from a backup. Figures from here are not reaching "
                      "the dashboard. If this stays, sign out of the hub on this computer, then sign back in.")
        elif error:
            detail = "This computer could not reach its hub; figures from here are not reaching the dashboard."
        else:
            detail = "This computer has not synced with its hub recently."
        issues.append({
            "kind": "sync",
            "key": "hub",
            "name": "Hub sync",
            "short": "Hub sync",
            "state": "failed" if error else "stale",
            "severity": "alarm" if (last_error == "hub_rejected" or age is None or age > SYNC_STALE_AFTER_SECONDS) else "warn",
            "ageSeconds": age,
            "detail": detail,
        })
    return sync, issues


def _refresh_hub_version(settings) -> None:
    version = build = None
    try:
        from spend_app.sync import fetch_from_configured_hub

        payload = fetch_from_configured_hub(settings, "/api/spend", ttl_seconds=HUB_VERSION_TTL_SECONDS)
        if isinstance(payload, dict) and isinstance(payload.get("version"), str):
            version = payload["version"][:40]
            build = payload["build"][:60] if isinstance(payload.get("build"), str) else None
    except Exception:
        version = None
    with _LOCK:
        _HUB_VERSION.update(checkedMono=time.monotonic(), version=version, build=build, refreshing=False)


def hub_version(settings, *, background: bool = True) -> str | None:
    """Cached hub version; refreshed off the request path at most every 10 minutes."""
    with _LOCK:
        checked = _HUB_VERSION["checkedMono"]
        due = checked is None or time.monotonic() - checked >= HUB_VERSION_TTL_SECONDS
        start = due and not _HUB_VERSION["refreshing"]
        if start:
            _HUB_VERSION["refreshing"] = True
        version = _HUB_VERSION["version"]
    if start:
        if background:
            threading.Thread(target=_refresh_hub_version, args=(settings,), name="burnrate-hub-version", daemon=True).start()
        else:
            _refresh_hub_version(settings)
            with _LOCK:
                version = _HUB_VERSION["version"]
    return version


def report(settings, now: datetime | None = None, *, background: bool = True,
           history_active: bool = True, include_history: bool = True) -> dict:
    """This computer's collection, quota and sync state.

    Collection is unconditional, so a stalled heartbeat is always reported as
    an alarm — nothing masks it any more. ``history_active`` is accepted for
    compatibility and ignored.
    """
    from spend_app.db import connect_readonly, initialize
    from spend_app.setup_wizard import read_setup_state

    now = now or datetime.now(UTC)
    beat = heartbeat(now, cadence_seconds=settings.local_ingest_interval_seconds)
    initialize(settings.database_path)
    with connect_readonly(settings.database_path) as connection:
        sources = _source_issues(connection, now) if include_history else []
        lanes = _lane_issues(connection, now)
        machines = _machines(connection, now)
        state = read_setup_state(connection)
        sync, sync_issues = _sync_state(
            state,
            now,
            beat,
            connection=connection,
            database_path=settings.database_path,
        )
    issues: list[dict] = []
    if include_history and beat["stalled"]:
        age = beat["lastPassAgeSeconds"]
        issues.append({"kind": "ingest", "key": "local-ingest", "name": "Collection", "short": "Collection", "state": "stalled",
                       "severity": "alarm", "ageSeconds": age,
                       "detail": "No local collection pass has finished recently; the watchdog restarts the service."})
    if include_history and beat["passes"] < 2 and not beat["stalled"]:
        # The first pass after a start re-reads every store and can take
        # minutes, so sources it reached early, or has not reached yet, look
        # old until the next (normal-length) pass. A pass that never finishes
        # is caught by the stalled check above.
        sources = [item for item in sources if item["state"] != "stale"]
        issues.append({"kind": "ingest", "key": "local-ingest", "name": "Collection", "short": "Collection",
                       "state": "warming", "severity": "info", "ageSeconds": beat["uptimeSeconds"],
                       "detail": "Collection is catching up after the service started."})
    issues += sync_issues + sources + lanes
    hub = None
    if sync is not None:
        from spend_app.build import build_id

        remote = hub_version(settings, background=background)
        with _LOCK:
            remote_build = _HUB_VERSION.get("build")
        local_build = build_id()
        # Same version numbers can hide different code, so builds decide; a Hub
        # that reports no build predates this check and is older.
        matches = None if remote is None else (remote_build == local_build if remote_build else False)
        hub = {"version": remote, "build": remote_build, "matches": matches}
        if matches is False:
            # Informational: figures stay current, but the hub lacks this build's fixes.
            issues.append({"kind": "version", "key": "hub", "name": "Hub version", "short": "Hub version", "state": "mismatch", "severity": "info",
                           "ageSeconds": None, "detail": f"Hub runs {remote_build or remote + ' (an older build)'}; this computer runs {local_build}. "
                                                         "Update it with: burnrate hub update"})
    from spend_app.connection_secrets import has_revoke_retention_warning, pending_revoke_count

    retention_warning = has_revoke_retention_warning()
    if retention_warning:
        issues.append({
            "kind": "sync",
            "key": "pending-revoke-retention",
            "name": "Credential cleanup",
            "short": "Credential cleanup",
            "state": "warn",
            "severity": "warn",
            "ageSeconds": None,
            "detail": "Revoked credential cleanup could not be saved to the keychain and remains queued in memory until the hub is reached (APP-903).",
        })
    severities = {item["severity"] for item in issues}
    severity = "alarm" if "alarm" in severities else "warn" if "warn" in severities else "ok"
    return {
        "generatedAt": _iso(now),
        "version": __version__,
        "status": severity,
        "issues": issues,
        "ingest": beat,
        "sync": sync,
        "hub": hub,
        "machines": machines,
        "pendingRevokeCount": pending_revoke_count(settings.database_path),
        "pendingRevokeRetentionWarning": retention_warning,
    }
