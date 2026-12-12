"""Safe source guidance from persisted attempts and bounded metadata presence."""

import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

LOCAL_PATHS = {
    "codex_local": (".codex", "sessions"),
    "claude_local": (".claude", "projects"),
    "opencode_local": (".local", "share", "opencode", "opencode.db"),
    "zcode_local": (".zcode", "cli", "db", "db.sqlite"),
    "grok_local": (".grok", "logs"),
    "traycer_local": (".traycer", "host"),
    "antigravity_local": ("AppData", "Roaming", "Antigravity"),
    "muse_local": (".local", "share", "muse"),
    "copilot_local": (".copilot", "session-state"),
    "qoder_local": (".qoder", "projects"),
    "minimax_local": (".minimax", "v2", "sqlite", "runtime-state.sqlite"),
}
SETTINGS = {
    "openai_admin": "OPENAI_ADMIN_KEY",
    "anthropic_admin": "ANTHROPIC_ADMIN_KEY",
    "openrouter": "OPENROUTER_MANAGEMENT_KEY",
    "deepseek": "DEEPSEEK_BALANCE_KEY",
}
EXPERIMENTAL = {
    "grok_local",
    "traycer_local",
    "antigravity_local",
    "muse_local",
    "copilot_local",
    "qoder_local",
    "minimax_local",
}
HELP_URL = "https://github.com/kamol-nazarov/myBurnRate/blob/main/docs/providers.md"


def source_path_hint(source):
    """Known-location hint only: never reveal the process user's absolute home."""
    parts = LOCAL_PATHS.get(source)
    return "~/" + "/".join(parts) if parts else None


def integration_reports(settings, *, environ=None, bindings=None):
    """Configuration presence only. No credential reads, probes or writes."""
    from spend_app.connection_secrets import POLICY_LANES
    from spend_app.integration_policy import LANES

    env = os.environ if environ is None else environ
    bindings = bindings or {}
    reports = []
    for source, setting in SETTINGS.items():
        lane = LANES[POLICY_LANES.get(source, source)]
        binding = bindings.get(source, {})
        managed = bool(binding.get("enabled") and binding.get("credentialRef"))
        external = bool(env.get(setting) or getattr(settings, setting.lower(), None))
        reports.append(
            {
                "setting": setting,
                "configured": external or managed,
                "host": lane.allowed_hosts[0],
                "experimental": False,
                "managed": managed,
                "external": external,
            }
        )
    for key in ("zai_quota_endpoint",):
        lane = LANES[key]
        reports.append(
            {
                "setting": lane.consent_env,
                "configured": str(env.get(lane.consent_env, "")).strip().lower()
                in {"1", "true", "yes", "on"},
                "host": lane.allowed_hosts[0],
                "experimental": True,
                "managed": False,
                "external": True,
            }
        )
    return reports


def detect_local_sources(home: Path):
    found = {}
    for source, parts in LOCAL_PATHS.items():
        try:
            found[source] = home.joinpath(*parts).exists()
        except OSError:
            found[source] = None
    return found


def safe_reason(raw, source=""):
    text = str(raw or "").lower()
    if not text:
        return None
    if "not configured" in text or "disabled" in text or "credential missing" in text:
        return (
            SETTINGS.get(source, "Optional integration configuration")
            + " is missing or disabled."
        )
    if "permission" in text or "access denied" in text or "permissionerror" in text:
        return "Access to local usage metadata was denied."
    if "schema" in text:
        return "The source schema is incompatible with the supported format."
    if "authentication" in text or "unauthorized" in text or "401" in text:
        return "Source authentication failed."
    if "429" in text or "throttl" in text:
        return "The provider limited usage-status requests. Wait for the existing retry cadence."
    if "unpriced" in text or "pricing" in text:
        return "Some model pricing is unavailable; measured usage remains available."
    return "The latest source attempt reported a problem; other sources continue independently."


def collection_stale_after(source, interval=None):
    """Existing ingest-health freshness threshold, shared by read-only reports.

    ``interval`` is how often the local pass currently runs this source (``spend_app.cadence``).
    A source it reads every five minutes is judged against that, not against the 15-second pass.
    """
    base = 3600 if source in SETTINGS else 180
    return max(base, 2 * interval + 15) if interval else base


def is_stale(source, age_seconds, connection) -> bool:
    """Whether going ``age_seconds`` without a successful run leaves ``source`` stale.

    A source's interval is read only inside the band where it can change the answer, between the
    ordinary threshold and the longest one any cadence gives, so a healthy report adds no query.
    """
    from spend_app import cadence

    if age_seconds is None:
        return True
    if age_seconds <= collection_stale_after(source):
        return False
    if age_seconds > collection_stale_after(source, cadence.IDLE_INTERVAL_SECONDS):
        return True
    interval = cadence.intervals(connection).get(source)
    return age_seconds > collection_stale_after(source, interval)


def _when_text(moment, now, timezone_name):
    """Clock time today, "9:30 PM yesterday", or "Dec 9 at 9:30 PM" in the service timezone."""
    if moment is None:
        return "unknown"
    try:
        from zoneinfo import ZoneInfo

        zone = ZoneInfo(timezone_name)
    except Exception:  # noqa: BLE001 -- an unknown timezone falls back to UTC
        from datetime import UTC

        zone = UTC
    local = moment.astimezone(zone)
    local_now = now.astimezone(zone)
    clock = local.strftime("%I:%M %p").lstrip("0")
    if local.date() == local_now.date():
        return clock
    if (local_now.date() - local.date()).days == 1:
        return f"{clock} yesterday"
    return f"{local.strftime('%b')} {local.day} at {clock}"


def _stall_override(connection, source, now, timezone_name, binding, status, total):
    """(state, reason, action) while a stall/store-gone condition holds, else None.

    One small seam so diagnostics stays a thin display layer over the shared
    usage-evidence evaluator (the same one behind attention and toasts).
    """
    if not total or status not in {"success", "partial", "skipped"}:
        return None
    if binding is not None and not binding.get("enabled"):
        return None
    if binding is None and isinstance(connection, sqlite3.Connection):
        try:
            from spend_app.profile_store import load_bindings_map

            binding = load_bindings_map(connection).get(source)
            if binding is not None and not binding.get("enabled"):
                return None
        except Exception:  # noqa: BLE001 -- unreadable bindings mean no override, never a wrong one
            binding = None
    try:
        from spend_app.usage_evidence import evaluate_source

        evaluation = evaluate_source(
            connection, source, now=now, binding=binding, timezone_name=timezone_name
        )
    except Exception:  # noqa: BLE001 -- diagnostics never fails because of the stall check
        return None
    if evaluation.get("state") == "stalled":
        last = _when_text(evaluation.get("last_recorded_at"), now, timezone_name)
        newest = _when_text(evaluation.get("newest_input_at"), now, timezone_name)
        return (
            "stalled",
            f"Its files changed at {newest}, but BURNRATE recorded nothing from it since {last}.",
            (
                "Complete a supported turn and recheck. If it keeps happening, "
                "the tool may have changed where it stores usage."
            ),
        )
    if evaluation.get("state") == "store_gone":
        gone = evaluation.get("gone_since") or evaluation.get("last_attempt_at")
        since = _when_text(gone, now, timezone_name)
        return (
            "store_gone",
            f"Its local data folder has been missing since {since}.",
            "Use the supported harness so its local usage store is recreated, then recheck.",
        )
    return None


def _public_model_name(model):
    if (
        re.fullmatch(r"[A-Za-z0-9_./:\[\]-]{1,100}", model or "")
        and not model.startswith("/")
        and not re.match(r"^[A-Za-z]:[/\\]", model)
    ):
        return model
    return "unidentified model"


def _standing_reports(items) -> list[dict]:
    """Standing facts (what a source could never read) for one source.

    A pass reports ``partial`` only for a problem it met itself, so these are
    the ones the status no longer carries: shown here with their first-seen
    time instead, so a permanently unreadable transcript stays visible.
    """
    if not items:
        return []
    from spend_app.ingest_standing import describe

    reports = []
    for item in items:
        report = {
            "kind": item.get("kind"),
            "count": int(item.get("count") or 0),
            "firstSeenAt": item.get("firstSeenAt"),
            "summary": describe(item),
        }
        if isinstance(item.get("files"), int):
            report["files"] = item["files"]
        reports.append(report)
    return reports


def source_reports(connection, now, detected=None, settings=None, *, pricing=None):
    detected = detected or {}
    bindings = {}
    if settings is not None:
        from spend_app.connections import Store

        bindings = Store(settings.database_path).read()["bindings"]
        if pricing is None:
            from spend_app.pricing import PricingEngine

            pricing = PricingEngine.load(settings.pricing_path)
    coverage = {}
    stored_sources = set()
    totals = {}
    if pricing is not None:
        from spend_app.pricing_audit import coverage_by_source

        coverage = coverage_by_source(
            connection, pricing, now=now, stored_sources=stored_sources
        )
        totals = {source: data["records"] for source, data in coverage.items()}
    else:
        for table in ("usage_events", "unpriced_usage_events"):
            visible = (
                " e WHERE NOT EXISTS (SELECT 1 FROM usage_events p WHERE p.raw_id=e.raw_id)"
                if table == "unpriced_usage_events"
                else ""
            )
            for source, n in connection.execute(
                f"SELECT source,COUNT(*) FROM {table}{visible} GROUP BY source"
            ):
                if table == "usage_events":
                    stored_sources.add(source)
                totals[source] = totals.get(source, 0) + n
    try:
        from spend_app.ingest_standing import read_all

        standing = read_all(connection)
    except Exception:  # noqa: BLE001 -- guidance must survive an unavailable tally
        standing = {}
    from spend_app.providers import RETIRED_SOURCES

    attempts = {
        row["source"]: row
        for row in connection.execute(
            "SELECT source,started_at,finished_at,status,error FROM ingest_runs "
            "WHERE id IN (SELECT MAX(id) FROM ingest_runs GROUP BY source)"
        )
    }
    successes = dict(
        connection.execute(
            "SELECT source,MAX(finished_at) FROM ingest_runs WHERE status IN ('success','partial') GROUP BY source"
        )
    )
    gaps = {}
    if pricing is None:
        for name, model in connection.execute(
            "SELECT source,model_key FROM pricing_gaps"
        ):
            gaps.setdefault(name, []).append(model)
    sources = set(LOCAL_PATHS) | set(SETTINGS)
    sources.update(source for source in attempts if source not in RETIRED_SOURCES)
    sources.update(source for source in coverage if source not in RETIRED_SOURCES)
    reports = []
    for source in sorted(sources):
        latest = attempts.get(source)
        success = successes.get(source)
        total = totals.get(source, 0)
        age = None
        if success:
            age = max(0, (now - datetime.fromisoformat(success)).total_seconds())
        status = latest["status"] if latest else "never"
        reason = safe_reason(latest["error"], source) if latest else None
        if status == "failed":
            state = "failed"
        elif status == "skipped":
            state = "configuration_missing"
        elif status == "partial":
            state = "partial"
        elif total == 0 and detected.get(source) is False:
            state = "not_detected"
        elif total == 0 and detected.get(source) is True:
            state = "detected_without_history"
        elif not latest:
            state = "not_checked"
        elif is_stale(source, age, connection):
            state = "stale"
        else:
            state = "healthy"
        action = "Complete a supported turn and recheck."
        if state == "not_detected":
            action = "Use the supported harness so its local usage store is created, then recheck."
        elif state == "configuration_missing":
            action = (
                "If you want this optional integration, configure "
                + SETTINGS.get(source, "its documented opt-in setting")
                + ". No credential is required for the dashboard."
            )
        elif reason and "denied" in reason:
            action = "Run BURNRATE as the user who owns the usage store and grant that user read access."
        elif state == "failed":
            action = "Check the integration documentation and retry after resolving the source issue. Other sources remain independent."
        elif state == "stale":
            action = "Check that the harness has completed a turn and the existing local ingestion process is running."
        elif state == "healthy" and total:
            action = "No action needed for usage. Quota availability and pricing are reported separately."
        binding = bindings.get(source)
        if binding:
            state = binding["state"]
            reason = binding["detail"]
            success = binding.get("lastImport")
            age = None
            action = "Open Connect harness to recheck, change location or disconnect."
        override = _stall_override(
            connection,
            source,
            now,
            getattr(settings, "timezone", "UTC") or "UTC",
            binding,
            status,
            total,
        )
        if override is not None:
            state, reason, action = override
        models = gaps.get(source, [])
        pricing_coverage = coverage.get(source)
        if pricing is not None and pricing_coverage is None:
            pricing_coverage = {
                "records": 0,
                "pricedRecords": 0,
                "missingRateRecords": 0,
                "missingRateTokens": 0,
                "incompleteRecords": 0,
                "invalidTimestampRecords": 0,
                "models": [],
                "reasons": [],
            }
        if pricing_coverage is not None:
            # This view follows the effective rate cards, rather than old
            # ingest-time gap rows which survive a later pricing update.
            models = [
                m["model"]
                for m in pricing_coverage["models"]
                if m["missingRateRecords"]
            ]
            pricing_coverage = {
                **pricing_coverage,
                "models": [
                    {**model, "model": _public_model_name(model["model"])}
                    for model in pricing_coverage["models"]
                ],
            }
        models = [_public_model_name(model) for model in models]
        report = {
            "source": source,
            "path": source_path_hint(source),
            "state": state,
            "lastAttempt": (latest["finished_at"] or latest["started_at"])
            if latest
            else None,
            "lastSuccess": success,
            "freshnessSeconds": age,
            "measurements": (
                ["input/output tokens", "cache components"]
                if source in stored_sources
                else ["partial token totals"]
                if total
                else []
            ),
            "reason": reason,
            "nextAction": action,
            "pricingMissing": models,
            **({"pricingCoverage": pricing_coverage} if pricing is not None else {}),
            "experimental": source in EXPERIMENTAL,
            "documentation": HELP_URL,
        }
        standing_reports = _standing_reports(standing.get(source))
        if standing_reports:
            # Present only when there is something standing, so the usual
            # report is byte-identical to earlier releases.
            report["standing"] = standing_reports
        reports.append(report)
    return reports
