"""Equivalence tests for wave-3 plans-pricing simplifications vs baseline (7c90b0d).

Proves that the simplified implementations in:
  - spend_app/plans_value.py (#10)
  - spend_app/plans_value_store.py (#20)
  - spend_app/plans_value_periods.py (#27)
  - spend_app/pricing.py (#32)
produce identical outputs, ordering, ids, coverage, explanations, and errors
compared to the 7c90b0d baseline across randomized seeded datasets, DST
transitions, multiple timezones, direct unit edge cases, and PricingEngine cards.
"""

from __future__ import annotations

import hashlib
import json
import random
import sqlite3
import threading
import uuid
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from itertools import chain
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml

from spend_app import plans_value_store as current_store
from spend_app.aggregate import _connection_identity
from spend_app.db import (
    UnpricedUsageEvent,
    UsageEvent,
    connect,
    initialize,
    upsert_quota,
    upsert_unpriced_event,
    upsert_usage_event,
)
from spend_app.plans_value import (
    SCHEMA_VERSION,
    STATUS_COMPLETE,
    STATUS_LOWER_BOUND,
    STATUS_MEASURED_ZERO,
    STATUS_NO_RECORDS,
    STATUS_UNAVAILABLE,
    ZERO,
    _collection_freshness,
    _collection_safe_text,
    _collection_source_id,
    _collection_source_label,
    _collection_tool_keys,
    _decimal,
    _iso,
    _model_key,
    _money_str,
    _multiple_payload,
    _pricing_coverage_payload,
    _tool_key,
    _usage_status,
    assemble_group_valuation,
    assemble_unassigned_summary,
    is_api_only_source,
    is_charge_only,
    is_noncomparable,
    measured_tokens,
    resolve_event_reference_usd,
)
from spend_app.plans_value_groups import (
    PlanGroup,
    assign_events_to_groups,
    build_groups,
    canonical_tool_key,
    profile_family_tool_key,
)
from spend_app.plans_value_periods import (
    _inclusive_local_end,
    cycle_window_for_limits,
    resolve_period_bounds,
)
from spend_app.plans_value_store import (
    _ADMIN_SQL,
    _annotate_cycle,
    _as_of_slot,
    _flatten_plans_for_groups,
    _normalize_event,
    _plan_revision,
    _quota_reset_fingerprint,
    _resets_for_canonical,
    _stored_resets_by_provider,
    _unavailable_cycle_row,
    _usage_fingerprint,
    fetch_plans_value_report,
    load_priced_usage_events,
    load_source_health,
    load_unpriced_usage_events,
)
from spend_app.pricing import (
    MILLION,
    Price,
    PricingEngine,
    UncertainAggregatePriceError,
    UnpricedModelError,
    _EXACTNESS_VALUES,
    _SOURCE_POLICY_VALUES,
    _parse_decimal,
    _parse_optional_time,
    _parse_peak,
    _parse_time,
    _require_source_url,
    _validate,
    pricing_digest,
    snapshot_pricing,
)
from spend_app.timeutil import ensure_utc, epoch_micros, iso_utc
from spend_app.value_summary import ValueSummary
from tests_spend.test_api import make_settings

ROOT = Path(__file__).resolve().parents[1]
PRICING_DIR = ROOT / "pricing"


# ---------------------------------------------------------------------------
# Baseline (7c90b0d) implementations embedded without shelling out to git
# ---------------------------------------------------------------------------


def _baseline_as_mapping(obj: Any) -> Mapping[str, Any]:
    if isinstance(obj, Mapping):
        return obj
    if hasattr(obj, "__dataclass_fields__"):
        return {key: getattr(obj, key) for key in obj.__dataclass_fields__}
    if hasattr(obj, "__dict__"):
        return {
            key: value
            for key, value in vars(obj).items()
            if not key.startswith("_") and not callable(value)
        }
    raise TypeError(f"expected mapping or object, got {type(obj)!r}")


def _baseline_get(obj: Any, *keys: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        for key in keys:
            if key in obj and obj[key] is not None:
                return obj[key]
        return default
    for key in keys:
        if hasattr(obj, key):
            value = getattr(obj, key)
            if value is not None:
                return value
    return default


def _baseline_interval_payload(intervals: Any) -> list[dict]:
    output: list[dict] = []
    for item in intervals or ():
        if isinstance(item, Mapping):
            start = item.get("startUtc") or item.get("start_utc") or item.get("start")
            end = item.get("endUtc") or item.get("end_utc") or item.get("end")
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            start, end = item[0], item[1]
        else:
            continue
        if isinstance(start, datetime):
            start = _iso(start)
        if isinstance(end, datetime):
            end = _iso(end)
        output.append({"startUtc": start, "endUtc": end})
    return output


def _baseline_plan_payload(plans: Any) -> list[dict]:
    rows: list[dict] = []
    for plan in plans or ():
        mapping = _baseline_as_mapping(plan) if not isinstance(plan, Mapping) else plan
        amount = _decimal(
            mapping.get("accrued_cost")
            if mapping.get("accrued_cost") is not None
            else mapping.get("accruedCostUsd")
            if mapping.get("accruedCostUsd") is not None
            else mapping.get("amount_usd")
            if mapping.get("amount_usd") is not None
            else mapping.get("configuredCostUsd")
        )
        raw_amount = (
            mapping.get("amount_usd")
            if mapping.get("amount_usd") is not None
            else mapping.get("amountUsd")
        )
        rows.append(
            {
                "planId": mapping.get("plan_id") or mapping.get("planId") or mapping.get("id"),
                "name": mapping.get("name"),
                "toolKey": mapping.get("tool_key") or mapping.get("toolKey"),
                "accruedCostUsd": _money_str(amount) if amount is not None else None,
                "cadence": mapping.get("cadence"),
                "amountUsd": (
                    _money_str(_decimal(raw_amount))
                    if raw_amount is not None
                    else None
                ),
            }
        )
    return rows


def _baseline_collection_evidence(
    source_health: Any,
    *,
    tool_keys: tuple[str, ...] | list[str],
) -> dict:
    wanted = {canonical_tool_key(str(key).strip().lower()) for key in tool_keys if key}
    sources: list[dict] = []
    for row in source_health or ():
        mapping = row if isinstance(row, Mapping) else _baseline_as_mapping(row)
        if mapping.get("relevant") is False:
            continue
        source = _collection_source_id(mapping.get("source"))
        row_tools = _collection_tool_keys(mapping)
        if not row_tools or not wanted:
            continue
        row_canonical = {canonical_tool_key(key) for key in row_tools}
        if not wanted.intersection(row_canonical):
            continue

        status = str(mapping.get("status") or "unknown").lower()
        configured = str(mapping.get("configuredState") or "unknown").lower()
        freshness = _collection_freshness(mapping)
        last_attempt = mapping.get("lastAttemptAt")
        last_success = mapping.get("lastSuccessAt")
        reason = _collection_safe_text(mapping.get("reason"))
        association = mapping.get("associationKey")
        if association not in row_canonical:
            association = next(iter(row_canonical)) if len(row_canonical) == 1 else None
        projected = {
            "source": source,
            "sourceLabel": _collection_source_label(mapping.get("sourceLabel"), source),
            "toolKeys": list(row_tools),
            "associationKey": association,
            "configuredState": configured,
            "status": status,
            "lastAttemptAt": last_attempt,
            "lastSuccessAt": last_success,
            "freshness": freshness,
            "coverage": mapping.get("coverage") or "unknown",
            "reason": reason,
            "eventsWritten": mapping.get("eventsWritten") or 0,
        }
        sources.append(projected)

    if any(
        row["status"] != "never" or row["configuredState"] in {"disabled", "missing"}
        for row in sources
    ):
        sources = [
            row
            for row in sources
            if row["status"] != "never" or row["configuredState"] in {"disabled", "missing"}
        ]
    if any(row["configuredState"] == "configured" for row in sources):
        sources = [
            row
            for row in sources
            if row["configuredState"] not in {"missing", "disabled", "unknown"}
        ]
    statuses = [row["status"] for row in sources]

    if not sources:
        overall = "unknown"
        label = "No collection evidence for this group"
    elif any(state == "disabled" for state in (row["configuredState"] for row in sources)):
        overall = "disabled"
        label = "Collection source disabled"
    elif any(state == "missing" for state in (row["configuredState"] for row in sources)):
        overall = "missing"
        label = "Collection source not configured"
    elif any(status in {"failed", "error"} for status in statuses):
        overall = "failed"
        label = "Collection failed for at least one source"
    elif any(status in {"partial", "incomplete"} for status in statuses):
        overall = "partial"
        label = "Partial collection evidence"
    elif any(row["freshness"]["state"] == "stale" for row in sources):
        overall = "stale"
        label = "Stale collection evidence"
    elif any(status == "never" for status in statuses):
        overall = "never"
        label = "No collection observed yet"
    elif all(
        (
            status == "success"
            or (
                status == "skipped"
                and row["reason"] == "Collection deferred to the established cadence."
            )
        )
        and row["freshness"]["state"] == "recent"
        for status, row in zip(statuses, sources)
    ):
        overall = "healthy"
        label = "Healthy recent collection"
    else:
        overall = "unknown"
        label = "Collection evidence incomplete"

    return {
        "status": overall,
        "complete": False,
        "label": label,
        "sources": sources,
        "note": (
            "Collection evidence describes the current poll and source freshness; "
            "it does not prove complete historical capture for this period, "
            "including Last month. It is separate from whether recorded usage was priced."
        ),
    }


def _baseline_accumulate_events(
    *,
    events: list[dict] | None,
    unpriced_events: list[dict] | None,
    pricing: Any = None,
) -> dict:
    summary = ValueSummary()
    excluded_api_only = 0
    excluded_charge_only = 0
    excluded_scope = 0
    exclusion_notes: list[dict] = []
    tool_tokens: dict[str, int] = {}
    unpriced_model_stats: dict[str, dict[str, int]] = {}

    def note_exclusion(event: Mapping[str, Any], code: str, detail: str) -> None:
        exclusion_notes.append(
            {
                "reasonCode": code,
                "detail": detail,
                "source": event.get("source"),
                "toolKey": _tool_key(event),
                "modelKey": _model_key(event),
            }
        )

    for raw in chain(events or (), unpriced_events or ()):
        event = raw if isinstance(raw, Mapping) else _baseline_as_mapping(raw)
        tokens = measured_tokens(event)
        tool_tokens[_tool_key(event)] = tool_tokens.get(_tool_key(event), 0) + tokens
        summary.measured_tokens += tokens
        summary.events += 1

        if is_api_only_source(event.get("source")):
            excluded_api_only += 1
            note_exclusion(
                event,
                "api_only_source",
                "API-only admin/invoice traffic is not subscription reference value",
            )
            reported = _decimal(event.get("cost_usd"))
            if reported is not None and reported >= ZERO:
                summary.add_reported_charge(reported)
            continue

        if is_noncomparable(event):
            excluded_scope += 1
            note_exclusion(
                event,
                "incompatible_scope",
                "Conflicting or mixed scope cannot safely join this plan comparison",
            )
            continue

        if is_charge_only(event):
            excluded_charge_only += 1
            note_exclusion(
                event,
                "charge_only",
                "Provider-reported charge without measured reference components",
            )
            reported = _decimal(event.get("cost_usd"))
            if reported is not None and reported >= ZERO:
                summary.add_reported_charge(reported)
            continue

        amount = resolve_event_reference_usd(event, pricing=pricing)
        incomplete = not event.get("telemetry_complete", True)
        if amount is None:
            summary.add_unpriced(tokens, model=_model_key(event), complete=not incomplete)
            stats = unpriced_model_stats.setdefault(
                _model_key(event), {"events": 0, "tokens": 0}
            )
            stats["events"] += 1
            stats["tokens"] += tokens
            continue

        summary.add_priced(amount, tokens, event=True)

    return {
        "summary": summary,
        "excluded_api_only": excluded_api_only,
        "excluded_charge_only": excluded_charge_only,
        "excluded_scope": excluded_scope,
        "exclusion_notes": exclusion_notes,
        "tool_tokens": tool_tokens,
        "unpriced_model_stats": unpriced_model_stats,
    }


def _baseline_assemble_group_valuation(
    group: Any,
    events: list[dict] | None,
    unpriced_events: list[dict] | None,
    source_health: list[dict] | None,
    *,
    pricing: Any = None,
    as_of: datetime | None = None,
) -> dict:
    """Exact baseline from git show 7c90b0d:spend_app/plans_value.py."""
    group_map = group if isinstance(group, Mapping) else _baseline_as_mapping(group)
    group_id = _baseline_get(group_map, "group_id", "groupId", default="unknown")
    name = _baseline_get(group_map, "name", default=str(group_id))
    tool_keys = tuple(
        _baseline_get(group_map, "tool_keys", "toolKeys", default=()) or ()
    )
    plan_ids = tuple(_baseline_get(group_map, "plan_ids", "planIds", default=()) or ())
    plans = _baseline_get(group_map, "plans", default=[]) or []
    active_intervals = _baseline_get(group_map, "active_intervals", "activeIntervals", default=[]) or []
    accrued = _decimal(_baseline_get(group_map, "accrued_cost", "accruedCostUsd", "configuredCostUsd"))
    if accrued is None:
        accrued = ZERO
    if accrued < ZERO:
        raise ValueError("configured accrued cost must be nonnegative")

    accumulated = _baseline_accumulate_events(
        events=list(events or []),
        unpriced_events=list(unpriced_events or []),
        pricing=pricing,
    )
    summary: ValueSummary = accumulated["summary"]
    excluded_total = (
        accumulated["excluded_api_only"]
        + accumulated["excluded_charge_only"]
        + accumulated["excluded_scope"]
    )
    usage_status, usage_value = _usage_status(summary, excluded_total=excluded_total)
    multiple = _multiple_payload(
        usage_value=usage_value,
        usage_status=usage_status,
        accrued_cost=accrued,
        summary=summary,
        excluded_scope=accumulated["excluded_scope"],
    )
    collection = _baseline_collection_evidence(source_health, tool_keys=tool_keys)
    coverage = _pricing_coverage_payload(
        summary=summary,
        usage_status=usage_status,
        unpriced_model_stats=accumulated["unpriced_model_stats"],
        excluded_api_only=accumulated["excluded_api_only"],
        excluded_charge_only=accumulated["excluded_charge_only"],
        excluded_scope=accumulated["excluded_scope"],
    )
    plan_rows = _baseline_plan_payload(plans)
    interval_rows = _baseline_interval_payload(active_intervals)

    if usage_status == STATUS_NO_RECORDS:
        usage_label = "No recorded usage"
    elif usage_status == STATUS_UNAVAILABLE:
        usage_label = "Unavailable"
    elif usage_status == STATUS_LOWER_BOUND:
        usage_label = f"≥ {_money_str(usage_value)}"
    elif usage_status == STATUS_MEASURED_ZERO:
        usage_label = "0"
    else:
        usage_label = _money_str(usage_value)

    association_basis = (
        _baseline_get(group_map, "association_basis", "associationBasis")
        or "configured_tool_association"
    )

    cost_formula_parts = []
    for plan in plan_rows:
        if plan.get("accruedCostUsd") is not None:
            cost_formula_parts.append(f"{plan.get('name') or plan.get('planId')}={plan['accruedCostUsd']}")
    cost_formula = (
        " + ".join(cost_formula_parts) + f" = {_money_str(accrued)}"
        if cost_formula_parts
        else f"group accrued cost = {_money_str(accrued)}"
    )

    if multiple["multiple"] is None:
        multiple_formula = multiple["multipleReason"]
    elif multiple["multipleBasis"] == "lower_bound":
        multiple_formula = (
            f"≥ {_money_str(usage_value)} / {_money_str(accrued)} "
            f"= ≥ {multiple['multiple']:.4g}× (qualified lower bound)"
        )
    else:
        multiple_formula = (
            f"{_money_str(usage_value)} / {_money_str(accrued)} "
            f"= {multiple['multiple']:.4g}× (Reference-value multiple)"
        )

    explanation = {
        "period": {
            "activeIntervals": interval_rows,
            "note": "Usage is matched to the union of applicable active intervals for this group.",
        },
        "configuredCost": {
            "amountUsd": _money_str(accrued),
            "plans": plan_rows,
            "formula": cost_formula,
            "note": (
                "Configured cost is calendar-prorated plan expense over the same "
                "interval as usage — not verified cash."
            ),
        },
        "tools": {
            "toolKeys": list(tool_keys),
            "associationBasis": association_basis,
            "label": "Configured tool association",
            "note": (
                "A configured tool association is a comparison assumption, not proof "
                "of provider account identity. Tool name alone is not account evidence."
            ),
        },
        "referenceValue": {
            "amountUsd": _money_str(usage_value),
            "status": usage_status,
            "basis": (
                "known-subtotal"
                if usage_status == STATUS_LOWER_BOUND
                else "complete"
                if usage_status in {STATUS_COMPLETE, STATUS_MEASURED_ZERO}
                else None
            ),
            "pricedEvents": summary.priced_events,
            "unpricedEvents": summary.unpriced_events,
            "unpricedModels": coverage["unpricedModels"],
            "excluded": accumulated["exclusion_notes"],
            "note": (
                "Reference value uses measured components at effective-dated published "
                "rates. Configured expense and provider-reported charges are not added. "
                "Observed charges are not fallback reference prices."
            ),
        },
        "collection": collection,
        "multiple": {
            "label": "Reference-value multiple",
            "formula": multiple_formula,
            "value": multiple["multiple"],
            "basis": multiple["multipleBasis"],
            "reasonCode": multiple["multipleReasonCode"],
            "reason": multiple["multipleReason"],
            "note": (
                "Compares reference consumption at API rates with configured cost — "
                "not ROI, money saved, productivity, or a cancellation verdict."
            ),
        },
        "limits": {
            "pricingVsCollection": (
                "Pricing coverage is about recorded rows; collection evidence is about "
                "whether history was captured. Healthy polls do not prove historical completeness."
            ),
            "freshness": collection.get("label"),
        },
    }

    return {
        "groupId": group_id,
        "name": name,
        "toolKeys": list(tool_keys),
        "planIds": list(plan_ids),
        "plans": plan_rows,
        "activeIntervals": interval_rows,
        "configuredCostUsd": _money_str(accrued),
        "usageValueUsd": _money_str(usage_value),
        "usageValueStatus": usage_status,
        "usageValueLabel": usage_label,
        "usageValueBasis": explanation["referenceValue"]["basis"],
        "multiple": multiple["multiple"],
        "multipleBasis": multiple["multipleBasis"],
        "multipleReasonCode": multiple["multipleReasonCode"],
        "multipleReason": multiple["multipleReason"],
        "pricingCoverage": coverage,
        "collectionEvidence": collection,
        "attribution": {
            "basis": association_basis,
            "label": "Configured tool association",
            "note": explanation["tools"]["note"],
        },
        "events": summary.events,
        "tokens": summary.measured_tokens,
        "pricedTokens": summary.priced_tokens,
        "unpricedTokens": summary.unpriced_tokens,
        "toolBreakdown": [
            {"toolKey": key, "tokens": tokens}
            for key, tokens in sorted(accumulated["tool_tokens"].items())
        ],
        "reportedChargesUsd": _money_str(summary.reported_charges)
        if summary.reported_charge_events
        else None,
        "explanation": explanation,
    }


def _baseline_assemble_unassigned_summary(
    unassigned_events: list[dict] | None,
    unassigned_unpriced: list[dict] | None,
    *,
    pricing: Any = None,
) -> dict:
    """Exact baseline from git show 7c90b0d:spend_app/plans_value.py."""
    accumulated = _baseline_accumulate_events(
        events=list(unassigned_events or []),
        unpriced_events=list(unassigned_unpriced or []),
        pricing=pricing,
    )
    summary: ValueSummary = accumulated["summary"]
    excluded_total = (
        accumulated["excluded_api_only"]
        + accumulated["excluded_charge_only"]
        + accumulated["excluded_scope"]
    )
    usage_status, usage_value = _usage_status(summary, excluded_total=excluded_total)
    coverage = _pricing_coverage_payload(
        summary=summary,
        usage_status=usage_status,
        unpriced_model_stats=accumulated["unpriced_model_stats"],
        excluded_api_only=accumulated["excluded_api_only"],
        excluded_charge_only=accumulated["excluded_charge_only"],
        excluded_scope=accumulated["excluded_scope"],
    )
    explanation = {
        "title": "Unassigned / no configured plan",
        "note": (
            "Usage without an applicable plan or safe association. "
            "No configured cost or Reference-value multiple is invented for this bucket."
        ),
        "referenceValue": {
            "amountUsd": _money_str(usage_value),
            "status": usage_status,
            "excluded": accumulated["exclusion_notes"],
        },
        "pricingCoverage": coverage,
        "tools": [
            {"toolKey": key, "tokens": tokens}
            for key, tokens in sorted(accumulated["tool_tokens"].items())
        ],
    }
    return {
        "usageValueUsd": _money_str(usage_value),
        "usageValueStatus": usage_status,
        "events": summary.events,
        "tokens": summary.measured_tokens,
        "pricedTokens": summary.priced_tokens,
        "unpricedTokens": summary.unpriced_tokens,
        "toolBreakdown": explanation["tools"],
        "pricingCoverage": coverage,
        "excludedApiOnlyEvents": accumulated["excluded_api_only"],
        "excludedChargeOnlyEvents": accumulated["excluded_charge_only"],
        "excludedScopeEvents": accumulated["excluded_scope"],
        "explanation": explanation,
    }


def _baseline_assemble_plans_value_report(
    period_key: str,
    as_of: datetime,
    zone: ZoneInfo,
    groups_data: list[dict],
    unassigned_data: dict,
    sources_data: list[dict],
    from_utc: datetime,
    to_utc: datetime,
) -> dict:
    """Exact baseline from git show 7c90b0d:spend_app/plans_value.py."""
    as_of = ensure_utc(as_of)
    from_utc = ensure_utc(from_utc)
    to_utc = ensure_utc(to_utc)

    local_from = from_utc.astimezone(zone).date()
    local_end = _inclusive_local_end(from_utc, to_utc, zone)

    return {
        "schemaVersion": SCHEMA_VERSION,
        "period": period_key,
        "asOf": _iso(as_of),
        "fromUtc": _iso(from_utc),
        "toUtc": _iso(to_utc),
        "localFrom": local_from.isoformat(),
        "localTo": local_end.isoformat(),
        "timezone": getattr(zone, "key", str(zone)),
        "generatedAt": _iso(datetime.now(UTC)),
        "groups": list(groups_data or []),
        "unassigned": unassigned_data or _baseline_assemble_unassigned_summary([], []),
        "sources": list(sources_data or []),
        "labels": {
            "multiple": "Reference-value multiple",
            "usageValue": "Recorded API-equivalent usage value",
            "configuredCost": "Configured cost accrued",
        },
        "notes": [
            "Reference value excludes configured expense and provider-reported charges.",
            "Pricing coverage is separate from collection evidence.",
            "Tool association is a comparison assumption, not account proof.",
        ],
    }


# ---------------------------------------------------------------------------
# Baseline (7c90b0d) plans_value_store loaders & report assembly
# ---------------------------------------------------------------------------

_BASELINE_CACHE: OrderedDict[tuple, dict] = OrderedDict()
_BASELINE_CACHE_LOCK = threading.Lock()


def _baseline_memo(key: tuple, compute) -> dict:
    with _BASELINE_CACHE_LOCK:
        if key in _BASELINE_CACHE:
            _BASELINE_CACHE.move_to_end(key)
            return _BASELINE_CACHE[key]
    value = compute()
    with _BASELINE_CACHE_LOCK:
        _BASELINE_CACHE[key] = value
        _BASELINE_CACHE.move_to_end(key)
        while len(_BASELINE_CACHE) > 16:
            _BASELINE_CACHE.popitem(last=False)
    return value


def _baseline_load_priced_usage_events(
    connection, start: datetime, end: datetime
) -> list[dict]:
    """Exact baseline from git show 7c90b0d:spend_app/plans_value_store.py."""
    rows = connection.execute(
        f"""
        SELECT * FROM usage_events
        WHERE occurred_epoch_us IS NOT NULL
          AND occurred_epoch_us >= ? AND occurred_epoch_us < ?
          AND source NOT IN {_ADMIN_SQL}
        ORDER BY occurred_epoch_us
        """,
        (epoch_micros(start), epoch_micros(end)),
    )
    return [_normalize_event(dict(row)) for row in rows]


def _baseline_load_unpriced_usage_events(
    connection, start: datetime, end: datetime
) -> list[dict]:
    """Exact baseline from git show 7c90b0d:spend_app/plans_value_store.py."""
    rows = connection.execute(
        f"""
        SELECT * FROM unpriced_usage_events
        WHERE occurred_epoch_us IS NOT NULL
          AND occurred_epoch_us >= ? AND occurred_epoch_us < ?
          AND source NOT IN {_ADMIN_SQL}
        ORDER BY occurred_epoch_us
        """,
        (epoch_micros(start), epoch_micros(end)),
    )
    events = []
    for row in rows:
        event = _normalize_event(dict(row))
        event["telemetry_complete"] = bool(event.get("telemetry_complete", 1))
        events.append(event)
    return events


def _baseline_assemble_cycle_report(
    *,
    connection,
    pricing: Any,
    as_of_utc: datetime,
    zone: ZoneInfo,
    plans: list[dict],
    sources_data: list[dict],
) -> dict:
    """Exact baseline from git show 7c90b0d:spend_app/plans_value_store.py."""
    identity = build_groups(
        plans,
        as_of_utc - timedelta(seconds=1),
        as_of_utc + timedelta(seconds=1),
        zone,
    )
    plans_by_tool: dict[str, list[dict]] = {}
    for plan in plans:
        tool_key = str(plan.get("tool_key") or "").strip().lower()
        if not tool_key:
            continue
        plans_by_tool.setdefault(canonical_tool_key(tool_key), []).append(plan)
    stored = _stored_resets_by_provider(connection)
    real_groups = []
    cycles = {}
    groups_data = []
    for shell in identity:
        canonical = shell.group_id.removeprefix("tool:")
        cycle = cycle_window_for_limits(_resets_for_canonical(stored, canonical), as_of_utc)
        built = (
            build_groups(plans_by_tool.get(canonical, []), cycle.start_utc, cycle.end_utc, zone)
            if cycle is not None
            else []
        )
        if cycle is None or not built:
            groups_data.append(_unavailable_cycle_row(shell))
            continue
        group = built[0]
        real_groups.append(group)
        cycles[group.group_id] = cycle
        groups_data.append(group)

    if cycles:
        start_utc = min(cycle.start_utc for cycle in cycles.values())
        end_utc = max(cycle.end_utc for cycle in cycles.values())
        priced = _baseline_load_priced_usage_events(connection, start_utc, end_utc)
        unpriced = _baseline_load_unpriced_usage_events(connection, start_utc, end_utc)
    else:
        start_utc = end_utc = as_of_utc
        priced = []
        unpriced = []
    group_priced, unassigned_priced = assign_events_to_groups(priced, real_groups)
    group_unpriced, unassigned_unpriced = assign_events_to_groups(unpriced, real_groups)
    covered = {tool for group in real_groups for tool in group.tool_keys}
    for row in groups_data:
        if isinstance(row, dict) and row.get("cycleAvailable") is False:
            covered.update(row.get("toolKeys") or [])

    def _drop_covered(events: list[dict]) -> list[dict]:
        return [
            event
            for event in events
            if (tool := str(event.get("tool_key") or "").strip().lower()) not in covered
            and profile_family_tool_key(tool) not in covered
        ]

    unassigned_priced = _drop_covered(unassigned_priced)
    unassigned_unpriced = _drop_covered(unassigned_unpriced)
    valued = []
    for row in groups_data:
        if not isinstance(row, dict):
            valued.append(
                _annotate_cycle(
                    _baseline_assemble_group_valuation(
                        row,
                        group_priced.get(row.group_id, []),
                        group_unpriced.get(row.group_id, []),
                        sources_data,
                        pricing=pricing,
                        as_of=as_of_utc,
                    ),
                    cycles[row.group_id],
                )
            )
        else:
            valued.append(row)
    report = _baseline_assemble_plans_value_report(
        "this_cycle",
        as_of_utc,
        zone,
        valued,
        _baseline_assemble_unassigned_summary(
            unassigned_priced, unassigned_unpriced, pricing=pricing
        ),
        sources_data,
        start_utc,
        end_utc,
    )
    report["periodLabel"] = "Each plan's current quota window"
    return report


def _baseline_assemble_report(
    *,
    connection,
    settings,
    pricing: Any,
    period: str,
    as_of: datetime,
) -> dict:
    """Exact baseline from git show 7c90b0d:spend_app/plans_value_store.py."""
    zone = ZoneInfo(settings.timezone)
    as_of_utc = ensure_utc(as_of)
    today = as_of_utc.astimezone(zone).date()
    plans = _flatten_plans_for_groups(connection, today)
    sources_data = load_source_health(connection, as_of=as_of_utc)
    if period == "this_cycle":
        return _baseline_assemble_cycle_report(
            connection=connection,
            pricing=pricing,
            as_of_utc=as_of_utc,
            zone=zone,
            plans=plans,
            sources_data=sources_data,
        )

    start_utc, end_utc, _local_start, _local_end = resolve_period_bounds(
        period, as_of_utc, zone
    )
    groups = build_groups(plans, start_utc, end_utc, zone)

    priced = _baseline_load_priced_usage_events(connection, start_utc, end_utc)
    unpriced = _baseline_load_unpriced_usage_events(connection, start_utc, end_utc)
    group_priced, unassigned_priced = assign_events_to_groups(priced, groups)
    group_unpriced, unassigned_unpriced = assign_events_to_groups(unpriced, groups)

    groups_data = [
        _baseline_assemble_group_valuation(
            group,
            group_priced.get(group.group_id, []),
            group_unpriced.get(group.group_id, []),
            sources_data,
            pricing=pricing,
            as_of=as_of_utc,
        )
        for group in groups
    ]
    unassigned_data = _baseline_assemble_unassigned_summary(
        unassigned_priced,
        unassigned_unpriced,
        pricing=pricing,
    )
    return _baseline_assemble_plans_value_report(
        period,
        as_of_utc,
        zone,
        groups_data,
        unassigned_data,
        sources_data,
        start_utc,
        end_utc,
    )


def _baseline_fetch_plans_value_report(
    connection,
    settings,
    pricing,
    period: str,
    as_of: datetime | None = None,
) -> dict:
    """Exact baseline from git show 7c90b0d:spend_app/plans_value_store.py."""
    if period not in ("this_month", "last_month", "this_cycle"):
        raise ValueError(f"unsupported period: {period}")
    pricing = _baseline_snapshot_pricing(pricing)
    as_of_utc = (as_of or datetime.now(UTC)).astimezone(UTC)
    zone = ZoneInfo(settings.timezone)
    if period == "this_cycle":
        fingerprint = (
            _usage_fingerprint(connection, as_of_utc - timedelta(days=7), as_of_utc),
            _quota_reset_fingerprint(connection),
        )
    else:
        start_utc, end_utc, _, _ = resolve_period_bounds(period, as_of_utc, zone)
        fingerprint = _usage_fingerprint(connection, start_utc, end_utc)

    key = (
        _connection_identity(connection),
        period,
        _as_of_slot(as_of_utc),
        settings.timezone,
        _baseline_pricing_digest(pricing),
        _plan_revision(connection),
        fingerprint,
    )
    return _baseline_memo(
        key,
        lambda: _baseline_assemble_report(
            connection=connection,
            settings=settings,
            pricing=pricing,
            period=period,
            as_of=as_of_utc,
        ),
    )


# ---------------------------------------------------------------------------
# Baseline (7c90b0d) PricingEngine
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _BaselinePricingSnapshot:
    prices: tuple[Price, ...]
    index: dict[str, tuple[Price, ...]]
    single_open: dict[str, Price]


class BaselinePricingEngine:
    """Exact baseline PricingEngine from git show 7c90b0d:spend_app/pricing.py."""

    def __init__(self, prices: list[Price]) -> None:
        price_tuple = tuple(prices)
        _validate(price_tuple)
        index: dict[str, list[Price]] = {}
        for price in price_tuple:
            index.setdefault(price.model_key, []).append(price)
            for alias in price.aliases:
                index.setdefault(alias, []).append(price)
        frozen_index = {key: tuple(value) for key, value in index.items()}
        single_open: dict[str, Price] = {
            key: entries[0]
            for key, entries in frozen_index.items()
            if len(entries) == 1 and entries[0].effective_to is None
        }
        self._snapshot = _BaselinePricingSnapshot(
            prices=price_tuple,
            index=frozen_index,
            single_open=single_open,
        )
        self._is_snapshot_view = False

    @property
    def prices(self) -> tuple[Price, ...]:
        return self._snapshot.prices

    @property
    def _index(self) -> dict[str, tuple[Price, ...]]:
        return self._snapshot.index

    @property
    def _single_open(self) -> dict[str, Price]:
        return self._snapshot.single_open

    def snapshot_engine(self) -> "BaselinePricingEngine":
        snap = self._snapshot
        cached = getattr(self, "_snapshot_view_cache", None)
        if cached is not None and cached._snapshot is snap:
            return cached
        view = BaselinePricingEngine.__new__(BaselinePricingEngine)
        view._snapshot = snap
        view._is_snapshot_view = True
        view._snapshot_view_cache = view
        self._snapshot_view_cache = view
        return view

    def replace_with(self, other: "BaselinePricingEngine") -> None:
        if getattr(self, "_is_snapshot_view", False):
            raise RuntimeError("Cannot mutate an immutable pricing snapshot view.")
        if not isinstance(other, BaselinePricingEngine):
            raise TypeError("other must be a PricingEngine")
        new_snapshot = other._snapshot
        if not new_snapshot.prices:
            raise ValueError("Refusing to replace pricing with empty rate table.")
        self._snapshot = new_snapshot

    @classmethod
    def load(cls, directory: Path) -> "BaselinePricingEngine":
        prices: list[Price] = []
        for path in sorted(Path(directory).glob("*.yaml")):
            document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            provider = str(document.get("provider") or "").strip()
            if not provider:
                raise ValueError(f"{path}: missing required top-level 'provider'")
            exactness = str(document.get("exactness") or "").strip()
            if exactness not in _EXACTNESS_VALUES:
                raise ValueError(
                    f"{path}: 'exactness' must be one of {_EXACTNESS_VALUES}, got {exactness!r}"
                )
            is_exact = exactness == "exact"
            source_policy = str(document.get("source_policy") or "official").strip()
            if source_policy not in _SOURCE_POLICY_VALUES:
                raise ValueError(
                    f"{path}: 'source_policy' must be one of {_SOURCE_POLICY_VALUES}, "
                    f"got {source_policy!r}"
                )
            owner_asserted = source_policy == "owner-asserted"
            if owner_asserted and is_exact:
                raise ValueError(
                    f"{path}: 'source_policy: owner-asserted' requires 'exactness: derived'; "
                    "owner-asserted figures are never exact"
                )
            for row in document.get("prices") or []:
                label = f"[{row.get('model_key', '?')}]"
                cache_write_1h = row.get("cache_write_1h_per_mtok")
                threshold = row.get("long_context_threshold")
                prices.append(
                    Price(
                        model_key=str(row["model_key"]),
                        input_per_mtok=_parse_decimal(
                            row["input_per_mtok"], field="input_per_mtok", label=label, path=path
                        ),
                        cached_input_per_mtok=_parse_decimal(
                            row["cached_input_per_mtok"],
                            field="cached_input_per_mtok",
                            label=label,
                            path=path,
                        ),
                        cache_write_per_mtok=_parse_decimal(
                            row["cache_write_per_mtok"],
                            field="cache_write_per_mtok",
                            label=label,
                            path=path,
                        ),
                        cache_write_1h_per_mtok=(
                            _parse_decimal(
                                cache_write_1h,
                                field="cache_write_1h_per_mtok",
                                label=label,
                                path=path,
                            )
                            if cache_write_1h is not None
                            else None
                        ),
                        output_per_mtok=_parse_decimal(
                            row["output_per_mtok"], field="output_per_mtok", label=label, path=path
                        ),
                        long_context_threshold=(
                            int(threshold) if threshold is not None else None
                        ),
                        long_input_multiplier=_parse_decimal(
                            row.get("long_input_multiplier", 1),
                            field="long_input_multiplier",
                            label=label,
                            path=path,
                        ),
                        long_output_multiplier=_parse_decimal(
                            row.get("long_output_multiplier", 1),
                            field="long_output_multiplier",
                            label=label,
                            path=path,
                        ),
                        effective_from=_parse_time(
                            row.get("effective_from"), field="effective_from", path=path
                        ),
                        effective_to=_parse_optional_time(
                            row.get("effective_to"), field="effective_to", path=path
                        ),
                        source_url=_require_source_url(
                            row, label=label, path=path, owner_asserted=owner_asserted
                        ),
                        aliases=tuple(str(alias) for alias in row.get("aliases", []) or []),
                        provider=provider,
                        is_exact=is_exact,
                        long_context_inclusive=bool(row.get("long_context_inclusive", False)),
                        long_context_includes_cache_writes=bool(
                            row.get("long_context_includes_cache_writes", False)
                        ),
                        owner_asserted=owner_asserted,
                        **_parse_peak(row, label=label, path=path),
                    )
                )
        return cls(prices)

    def resolve(self, model_key: str, occurred_at: datetime) -> Price:
        snap = self._snapshot
        when = occurred_at if occurred_at.tzinfo is UTC else occurred_at.astimezone(UTC)
        single = snap.single_open.get(model_key)
        if single is not None:
            if single.effective_from <= when:
                return single
            raise UnpricedModelError(f"No effective price for {model_key!r} at {when.isoformat()}")
        entries = snap.index.get(model_key)
        if not entries:
            raise UnpricedModelError(f"No effective price for {model_key!r} at {when.isoformat()}")
        best: Price | None = None
        for price in entries:
            if price.effective_from <= when and (price.effective_to is None or when < price.effective_to):
                if best is None or price.effective_from > best.effective_from:
                    best = price
        if best is None:
            raise UnpricedModelError(f"No effective price for {model_key!r} at {when.isoformat()}")
        return best

    def price_and_components(
        self,
        *,
        model_key: str,
        occurred_at: datetime,
        input_tokens: int,
        cached_input_tokens: int,
        cache_write_tokens: int,
        output_tokens: int,
        cache_write_1h_tokens: int = 0,
        request_bucket: bool = False,
        request_count: int | None = None,
    ) -> tuple[Price, dict[str, Decimal], Decimal]:
        if (
            type(input_tokens) is not int or input_tokens < 0
            or type(cached_input_tokens) is not int or cached_input_tokens < 0
            or type(cache_write_tokens) is not int or cache_write_tokens < 0
            or type(cache_write_1h_tokens) is not int or cache_write_1h_tokens < 0
            or type(output_tokens) is not int or output_tokens < 0
        ):
            for name, value in (
                ("input_tokens", input_tokens),
                ("cached_input_tokens", cached_input_tokens),
                ("cache_write_tokens", cache_write_tokens),
                ("cache_write_1h_tokens", cache_write_1h_tokens),
                ("output_tokens", output_tokens),
            ):
                if type(value) is not int or value < 0:
                    raise ValueError(f"{name} must be a nonnegative integer")
        if cached_input_tokens > input_tokens:
            raise ValueError("cached_input_tokens cannot exceed input_tokens")
        if cache_write_1h_tokens > cache_write_tokens:
            raise ValueError("cache_write_1h_tokens cannot exceed cache_write_tokens")
        price = self.resolve(model_key, occurred_at)
        fresh_input = input_tokens - cached_input_tokens
        prompt_tokens = input_tokens + (
            cache_write_tokens if price.long_context_includes_cache_writes else 0
        )
        first_long = price.long_context_threshold
        if first_long is not None and not price.long_context_inclusive:
            first_long += 1
        is_long = first_long is not None and prompt_tokens >= first_long
        if (
            is_long and request_bucket and request_count != 1
            and (price.long_input_multiplier != 1 or price.long_output_multiplier != 1)
        ):
            raise UncertainAggregatePriceError("Reporting bucket does not determine a request pricing tier.")
        input_multiplier = price.long_input_multiplier if is_long else Decimal(1)
        output_multiplier = price.long_output_multiplier if is_long else Decimal(1)
        if price.peak_hours_utc and price.is_peak(occurred_at):
            input_multiplier *= price.peak_multiplier
            output_multiplier *= price.peak_multiplier
        cache_write_5m_tokens = cache_write_tokens - cache_write_1h_tokens
        cache_write_1h_rate = (
            price.cache_write_per_mtok
            if price.cache_write_1h_per_mtok is None
            else price.cache_write_1h_per_mtok
        )
        return (
            price,
            {
                "fresh_input": Decimal(fresh_input) / MILLION * price.input_per_mtok * input_multiplier,
                "cached_input": Decimal(cached_input_tokens)
                / MILLION
                * price.cached_input_per_mtok
                * input_multiplier,
                "cache_write": (
                    Decimal(cache_write_5m_tokens) / MILLION * price.cache_write_per_mtok
                    + Decimal(cache_write_1h_tokens) / MILLION * cache_write_1h_rate
                )
                * input_multiplier,
                "output": Decimal(output_tokens) / MILLION * price.output_per_mtok * output_multiplier,
            },
            input_multiplier,
        )

    def compute(
        self,
        *,
        model_key: str,
        occurred_at: datetime,
        input_tokens: int,
        cached_input_tokens: int,
        cache_write_tokens: int,
        output_tokens: int,
        cache_write_1h_tokens: int = 0,
        request_bucket: bool = False,
        request_count: int | None = None,
    ) -> Decimal:
        _, comps, _ = self.price_and_components(
            model_key=model_key,
            occurred_at=occurred_at,
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            cache_write_tokens=cache_write_tokens,
            output_tokens=output_tokens,
            cache_write_1h_tokens=cache_write_1h_tokens,
            request_bucket=request_bucket,
            request_count=request_count,
        )
        return comps["fresh_input"] + comps["cached_input"] + comps["cache_write"] + comps["output"]

    def components(
        self,
        *,
        model_key: str,
        occurred_at: datetime,
        input_tokens: int,
        cached_input_tokens: int,
        cache_write_tokens: int,
        output_tokens: int,
        cache_write_1h_tokens: int = 0,
        request_bucket: bool = False,
        request_count: int | None = None,
    ) -> dict[str, Decimal]:
        _, comps, _ = self.price_and_components(
            model_key=model_key,
            occurred_at=occurred_at,
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            cache_write_tokens=cache_write_tokens,
            output_tokens=output_tokens,
            cache_write_1h_tokens=cache_write_1h_tokens,
            request_bucket=request_bucket,
            request_count=request_count,
        )
        return comps


def _baseline_snapshot_pricing(pricing: BaselinePricingEngine | None):
    snapshot_fn = getattr(pricing, "snapshot_engine", None)
    if callable(snapshot_fn):
        return snapshot_fn()
    return pricing


def _baseline_pricing_digest(pricing) -> str:
    prices = getattr(pricing, "prices", ())
    cached = getattr(pricing, "_content_digest_cache", None)
    if cached is not None and isinstance(prices, tuple) and cached[0] is prices:
        return cached[1]
    digest = hashlib.blake2b(repr(prices).encode("utf-8"), digest_size=8).hexdigest()
    if isinstance(prices, tuple):
        try:
            setattr(pricing, "_content_digest_cache", (prices, digest))
        except (AttributeError, TypeError):
            pass
    return digest


# ---------------------------------------------------------------------------
# Fixtures & Comparison Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_caches():
    current_store.clear_plans_value_cache()
    with _BASELINE_CACHE_LOCK:
        _BASELINE_CACHE.clear()
    yield
    current_store.clear_plans_value_cache()
    with _BASELINE_CACHE_LOCK:
        _BASELINE_CACHE.clear()


def _assert_json_equivalent(actual: Any, expected: Any, context: str = "") -> None:
    assert actual == expected, context
    assert json.dumps(actual, allow_nan=False) == json.dumps(expected, allow_nan=False), (
        f"JSON key-order or serialization mismatch ({context})"
        if context
        else "JSON key-order or serialization mismatch"
    )


def _normalize_report(report: dict) -> dict:
    """Validate generatedAt is an ISO UTC timestamp and remove it for payload diffing."""
    copy = dict(report)
    generated = copy.pop("generatedAt", None)
    assert isinstance(generated, str) and generated.endswith("Z")
    datetime.fromisoformat(generated.replace("Z", "+00:00"))
    return copy


def _assert_reports_equivalent(
    db_path: Path,
    tz_name: str,
    baseline_pricing: BaselinePricingEngine,
    current_pricing: PricingEngine,
    period: str,
    as_of: datetime,
) -> dict:
    settings = replace(make_settings(db_path), timezone=tz_name, logs_path=db_path.parent / "logs")
    with connect(db_path) as connection:
        base = _baseline_fetch_plans_value_report(
            connection, settings, baseline_pricing, period, as_of=as_of
        )
        current_store.clear_plans_value_cache()
        curr = fetch_plans_value_report(
            connection, settings, current_pricing, period, as_of=as_of
        )
    _assert_json_equivalent(
        _normalize_report(curr),
        _normalize_report(base),
        f"period={period}, tz={tz_name}, as_of={as_of.isoformat()}",
    )
    return curr


# ---------------------------------------------------------------------------
# Seeding helpers for randomized Plans & Value databases
# ---------------------------------------------------------------------------

_PLAN_TOOLS = (
    "codex",
    "claude-code",
    "opencode",
    "zcode",
    "grok",
    "cursor",
    "openrouter",
    "antigravity",
    "muse",
    "custom",
)
_CADENCES = ("monthly", "quarterly", "annual")
_SOURCE_FOR_TOOL = {
    "codex": "codex_local",
    "claude-code": "claude_local",
    "opencode": "opencode_local",
    "zcode": "opencode_local",
    "grok": "grok_local",
    "cursor": "cursor_local",
    "openrouter": "opencode_local",
    "antigravity": "antigravity_local",
    "muse": "muse_local",
    "custom": "codex_local",
}
_PROFILE_LANES = (
    "claude-code-work",
    "codex-alt",
    "grok-personal",
    "antigravity-work",
    "muse-team",
)
_KNOWN_MODELS = (
    "gpt-5.6-sol",
    "gpt-6-astra",
    "claude-opus-5",
    "claude-haiku-5-5",
    "supergrok:grok-4.6",
    "antigravity:gemini-3.8-flash",
    "muse:muse-ember-1.0",
    "opencode:glm-5.3-flash",
)
_UNKNOWN_MODELS = (
    "unknown/model-alpha",
    "custom-private-v1",
    "mystery-llm-9",
)


def _insert_plan_with_terms(
    conn: sqlite3.Connection,
    *,
    plan_end_date: str | None,
    terms: list[dict],
) -> int:
    plan_id = conn.execute(
        "INSERT INTO subscription_plans(version, end_date) VALUES(1, ?)",
        (plan_end_date,),
    ).lastrowid
    assert plan_id is not None
    for term in terms:
        conn.execute(
            "INSERT INTO subscriptions(plan_id, name, tool_key, amount_usd, cadence, start_date, end_date) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (
                plan_id,
                term["name"],
                term["tool_key"],
                float(term["amount_usd"]),
                term["cadence"],
                term["start_date"],
                term["end_date"],
            ),
        )
    return int(plan_id)


def _seed_random_plans_and_usage(
    conn: sqlite3.Connection,
    rng: random.Random,
    *,
    as_of_utc: datetime,
    zone: ZoneInfo,
) -> None:
    anchor_date = as_of_utc.astimezone(zone).date()
    prev_month_first = (anchor_date.replace(day=1) - timedelta(days=1)).replace(day=1)

    # Seed 5-8 diverse plans: monthly/quarterly/annual, mid-cycle starts/ends,
    # retired/ended plans, future-scheduled plans, and multi-term price changes.
    chosen_tools = rng.sample(_PLAN_TOOLS, k=rng.randint(5, len(_PLAN_TOOLS)))
    for idx, tool in enumerate(chosen_tools):
        scenario = idx % 5
        if scenario == 0:
            # Multi-term price & cadence change across previous/current month
            split = prev_month_first + timedelta(days=rng.randint(10, 22))
            plan_end = (
                (anchor_date + timedelta(days=rng.randint(2, 12))).isoformat()
                if rng.random() < 0.4
                else None
            )
            _insert_plan_with_terms(
                conn,
                plan_end_date=plan_end,
                terms=[
                    {
                        "name": f"{tool} Tier 1",
                        "tool_key": tool,
                        "amount_usd": rng.choice([20.0, 100.0, 200.0]),
                        "cadence": rng.choice(_CADENCES),
                        "start_date": (prev_month_first - timedelta(days=15)).isoformat(),
                        "end_date": (split - timedelta(days=1)).isoformat(),
                    },
                    {
                        "name": f"{tool} Tier 2",
                        "tool_key": rng.choice([tool, "opencode" if tool == "zcode" else tool]),
                        "amount_usd": rng.choice([45.0, 150.0, 300.0]),
                        "cadence": rng.choice(_CADENCES),
                        "start_date": split.isoformat(),
                        "end_date": None,
                    },
                ],
            )
        elif scenario == 1:
            # Retired / ended plan (ended mid-last-month or early this-month)
            start_d = prev_month_first + timedelta(days=rng.randint(0, 10))
            end_d = start_d + timedelta(days=rng.randint(5, 25))
            _insert_plan_with_terms(
                conn,
                plan_end_date=end_d.isoformat(),
                terms=[
                    {
                        "name": f"{tool} Retired",
                        "tool_key": tool,
                        "amount_usd": rng.choice([30.0, 90.0, 365.0]),
                        "cadence": rng.choice(_CADENCES),
                        "start_date": start_d.isoformat(),
                        "end_date": end_d.isoformat() if rng.random() < 0.5 else None,
                    }
                ],
            )
        elif scenario == 2:
            # Future-scheduled plan (after as_of)
            fut_start = anchor_date + timedelta(days=rng.randint(3, 35))
            _insert_plan_with_terms(
                conn,
                plan_end_date=None,
                terms=[
                    {
                        "name": f"{tool} Future",
                        "tool_key": tool,
                        "amount_usd": 120.0,
                        "cadence": rng.choice(_CADENCES),
                        "start_date": fut_start.isoformat(),
                        "end_date": None,
                    }
                ],
            )
        elif scenario == 3:
            # Mid-cycle start in current month
            mid_start = anchor_date.replace(day=1) + timedelta(days=rng.randint(0, max(0, anchor_date.day - 1)))
            _insert_plan_with_terms(
                conn,
                plan_end_date=None,
                terms=[
                    {
                        "name": f"{tool} MidStart",
                        "tool_key": tool,
                        "amount_usd": rng.choice([0.0, 25.0, 240.0]),
                        "cadence": rng.choice(_CADENCES),
                        "start_date": mid_start.isoformat(),
                        "end_date": None,
                    }
                ],
            )
        else:
            # Annual / quarterly spanning full window
            _insert_plan_with_terms(
                conn,
                plan_end_date=None,
                terms=[
                    {
                        "name": f"{tool} LongTerm",
                        "tool_key": tool,
                        "amount_usd": rng.choice([180.0, 600.0, 1200.0]),
                        "cadence": rng.choice(["quarterly", "annual"]),
                        "start_date": (prev_month_first - timedelta(days=40)).isoformat(),
                        "end_date": None,
                    }
                ],
            )

    # Seed usage events across ~70 days ending slightly after as_of_utc
    window_span_start = as_of_utc - timedelta(days=65)
    for i in range(90):
        offset_sec = rng.randint(0, 68 * 86400)
        occurred = window_span_start + timedelta(seconds=offset_sec)
        occurred_iso = iso_utc(occurred)

        tool_choice = rng.choice((*_PLAN_TOOLS, *_PROFILE_LANES))
        base_tool = profile_family_tool_key(tool_choice)
        kind = rng.random()

        if kind < 0.12:
            # API-only admin / invoice source
            src = rng.choice(["openai_admin", "anthropic_admin", "provider_cost_buckets"])
            is_priced = rng.random() < 0.7
            raw_id = f"ev-admin-{i}-{uuid.uuid4().hex[:6]}"
            in_tok = rng.choice([0, 5000])
            out_tok = rng.choice([0, 500])
            if is_priced:
                upsert_usage_event(
                    conn,
                    UsageEvent(
                        source=src,
                        tool_key=tool_choice,
                        model_key=rng.choice(_KNOWN_MODELS),
                        occurred_at=occurred_iso,
                        session_id=f"s-{i % 7}",
                        project="proj-a",
                        input_tokens=in_tok,
                        cached_input_tokens=0,
                        cache_write_tokens=0,
                        cache_write_1h_tokens=0,
                        output_tokens=out_tok,
                        reasoning_tokens=None,
                        cost_usd=round(rng.uniform(1.0, 40.0), 4),
                        computed_cost_usd=round(rng.uniform(1.0, 40.0), 4),
                        raw_id=raw_id,
                        ingested_at=occurred_iso,
                        is_exact=True,
                    ),
                )
            else:
                upsert_unpriced_event(
                    conn,
                    UnpricedUsageEvent(
                        source=src,
                        tool_key=tool_choice,
                        model_key=rng.choice(_UNKNOWN_MODELS),
                        occurred_at=occurred_iso,
                        session_id=f"s-{i % 7}",
                        project="proj-a",
                        input_tokens=in_tok,
                        cached_input_tokens=0,
                        cache_write_tokens=0,
                        cache_write_1h_tokens=0,
                        output_tokens=out_tok,
                        reasoning_tokens=None,
                        unclassified_tokens=0,
                        telemetry_complete=True,
                        cost_usd=round(rng.uniform(1.0, 40.0), 4),
                        raw_id=raw_id,
                        ingested_at=occurred_iso,
                    ),
                )
        elif kind < 0.22:
            # Charge-only event (0 tokens + cost_usd, computed_cost_usd=0 or unpriced)
            src = _SOURCE_FOR_TOOL.get(base_tool, "codex_local")
            raw_id = f"ev-charge-{i}-{uuid.uuid4().hex[:6]}"
            if rng.random() < 0.5:
                upsert_usage_event(
                    conn,
                    UsageEvent(
                        source=src,
                        tool_key=tool_choice,
                        model_key="invoice-line",
                        occurred_at=occurred_iso,
                        session_id=None,
                        project=None,
                        input_tokens=0,
                        cached_input_tokens=0,
                        cache_write_tokens=0,
                        cache_write_1h_tokens=0,
                        output_tokens=0,
                        reasoning_tokens=None,
                        cost_usd=round(rng.uniform(5.0, 50.0), 2),
                        computed_cost_usd=0.0,
                        raw_id=raw_id,
                        ingested_at=occurred_iso,
                        is_exact=False,
                    ),
                )
            else:
                upsert_unpriced_event(
                    conn,
                    UnpricedUsageEvent(
                        source=src,
                        tool_key=tool_choice,
                        model_key="invoice-line",
                        occurred_at=occurred_iso,
                        session_id=None,
                        project=None,
                        input_tokens=0,
                        cached_input_tokens=0,
                        cache_write_tokens=0,
                        cache_write_1h_tokens=0,
                        output_tokens=0,
                        reasoning_tokens=None,
                        unclassified_tokens=0,
                        telemetry_complete=True,
                        cost_usd=round(rng.uniform(5.0, 50.0), 2),
                        raw_id=raw_id,
                        ingested_at=occurred_iso,
                    ),
                )
        elif kind < 0.65:
            # Priced usage event (including some measured-zero rows)
            src = _SOURCE_FOR_TOOL.get(base_tool, "codex_local")
            is_zero = rng.random() < 0.1
            in_tok = 0 if is_zero else rng.randint(100, 120_000)
            cached_tok = 0 if is_zero else rng.randint(0, in_tok)
            cw_tok = 0 if is_zero else rng.choice([0, 200, 2000])
            cw1h_tok = 0 if is_zero else rng.randint(0, cw_tok)
            out_tok = 0 if is_zero else rng.randint(10, 5000)
            computed = 0.0 if is_zero else round(rng.uniform(0.01, 45.0), 6)
            upsert_usage_event(
                conn,
                UsageEvent(
                    source=src,
                    tool_key=tool_choice,
                    model_key=rng.choice(_KNOWN_MODELS),
                    occurred_at=occurred_iso,
                    session_id=f"s-{i % 11}",
                    project="proj-b",
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    cache_write_tokens=cw_tok,
                    cache_write_1h_tokens=cw1h_tok,
                    output_tokens=out_tok,
                    reasoning_tokens=None,
                    cost_usd=round(rng.uniform(0.5, 25.0), 2) if rng.random() < 0.2 else None,
                    computed_cost_usd=computed,
                    raw_id=f"ev-priced-{i}-{uuid.uuid4().hex[:6]}",
                    ingested_at=occurred_iso,
                    is_exact=rng.random() < 0.6,
                ),
            )
        else:
            # Unpriced usage event (mix of unknown models, known models, and telemetry_complete 0/1)
            src = _SOURCE_FOR_TOOL.get(base_tool, "codex_local")
            model = rng.choice(_UNKNOWN_MODELS if rng.random() < 0.65 else _KNOWN_MODELS)
            in_tok = rng.randint(200, 50_000)
            cached_tok = rng.randint(0, in_tok)
            cw_tok = rng.choice([0, 100, 1000])
            cw1h_tok = rng.randint(0, cw_tok)
            out_tok = rng.randint(0, 2000)
            telemetry_complete = rng.random() >= 0.25
            upsert_unpriced_event(
                conn,
                UnpricedUsageEvent(
                    source=src,
                    tool_key=tool_choice,
                    model_key=model,
                    occurred_at=occurred_iso,
                    session_id=f"s-{i % 9}",
                    project="proj-c",
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    cache_write_tokens=cw_tok,
                    cache_write_1h_tokens=cw1h_tok,
                    output_tokens=out_tok,
                    reasoning_tokens=None,
                    unclassified_tokens=rng.choice([0, 50]),
                    telemetry_complete=telemetry_complete,
                    cost_usd=round(rng.uniform(1.0, 15.0), 2) if rng.random() < 0.15 else None,
                    raw_id=f"ev-unpriced-{i}-{uuid.uuid4().hex[:6]}",
                    ingested_at=occurred_iso,
                ),
            )

    # Seed ingest_runs across local and admin sources
    ingest_sources = (
        "codex_local",
        "claude_local",
        "opencode_local",
        "grok_local",
        "antigravity_local",
        "muse_local",
        "openai_admin",
        "anthropic_admin",
    )
    for src in ingest_sources:
        if rng.random() < 0.85:
            ok_time = as_of_utc - timedelta(minutes=rng.randint(2, 5000))
            conn.execute(
                "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written, error) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (
                    src,
                    iso_utc(ok_time - timedelta(seconds=5)),
                    iso_utc(ok_time),
                    rng.choice(["success", "partial"]),
                    rng.randint(0, 50),
                    "2 skipped record(s)" if rng.random() < 0.3 else None,
                ),
            )
        if rng.random() < 0.45:
            err_time = as_of_utc - timedelta(minutes=rng.randint(1, 120))
            status = rng.choice(["failed", "skipped", "running"])
            err_msg = (
                "adaptive cadence"
                if status == "skipped" and rng.random() < 0.5
                else "OPENAI_ADMIN_KEY is not configured"
                if status == "skipped"
                else "429 throttled by upstream"
                if status == "failed"
                else None
            )
            conn.execute(
                "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written, error) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (
                    src,
                    iso_utc(err_time - timedelta(seconds=3)),
                    iso_utc(err_time) if status != "running" else None,
                    status,
                    0,
                    err_msg,
                ),
            )

    # Seed quotas (5h, weekly, expired, PAYG)
    for provider in ("codex", "claude-code", "opencode", "grok", "antigravity", "muse"):
        mode = rng.choice(["both", "5h_only", "weekly_only", "expired", "payg", "none"])
        polled = iso_utc(as_of_utc - timedelta(minutes=5))
        if mode in ("both", "5h_only"):
            upsert_quota(
                conn,
                provider_key=provider,
                limit_key=rng.choice(["5h", "five_hour"]),
                label="5-hour",
                unit="pct",
                source="local",
                polled_at=polled,
                pct=15.0,
                resets_at=iso_utc(as_of_utc + timedelta(hours=2)),
                is_payg=False,
            )
        if mode in ("both", "weekly_only"):
            upsert_quota(
                conn,
                provider_key=provider,
                limit_key=rng.choice(["weekly", "seven_day"]),
                label="Weekly",
                unit="pct",
                source="local",
                polled_at=polled,
                pct=25.0,
                resets_at=iso_utc(as_of_utc + timedelta(days=3)),
                is_payg=False,
            )
        if mode == "expired":
            upsert_quota(
                conn,
                provider_key=provider,
                limit_key="weekly",
                label="Weekly",
                unit="pct",
                source="local",
                polled_at=polled,
                pct=90.0,
                resets_at=iso_utc(as_of_utc - timedelta(hours=1)),
                is_payg=False,
            )
        if mode == "payg":
            upsert_quota(
                conn,
                provider_key=provider,
                limit_key="weekly",
                label="PAYG",
                unit="usd",
                source="local",
                polled_at=polled,
                pct=10.0,
                resets_at=iso_utc(as_of_utc + timedelta(days=2)),
                is_payg=True,
            )


# ---------------------------------------------------------------------------
# 1. Full-report equivalence: randomized, multi-TZ, DST, all 3 periods
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "seed,tz_name,as_of",
    [
        # Spring-forward DST transition in America/New_York (2026-03-08 02:00 EST -> 03:00 EDT = 07:00 UTC)
        (1, "America/New_York", datetime(2026, 3, 8, 6, 59, 59, tzinfo=UTC)),
        (7, "America/New_York", datetime(2026, 3, 8, 10, 30, 0, tzinfo=UTC)),
        # Fall-back DST transition in America/New_York (2026-11-01 02:00 EDT -> 01:00 EST = 06:00 UTC)
        (42, "America/New_York", datetime(2026, 11, 1, 5, 30, 0, tzinfo=UTC)),
        (99, "America/New_York", datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC)),
        # Europe/London spring-forward & fall-back
        (101, "Europe/London", datetime(2026, 3, 29, 2, 15, 0, tzinfo=UTC)),
        (202, "Europe/London", datetime(2026, 10, 25, 1, 30, 0, tzinfo=UTC)),
        # UTC and Asia/Tokyo
        (303, "UTC", datetime(2026, 9, 9, 4, 0, 0, tzinfo=UTC)),
        (404, "Asia/Tokyo", datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)),
    ],
)
def test_full_report_randomized_equivalence(
    tmp_path: Path, seed: int, tz_name: str, as_of: datetime
) -> None:
    rng = random.Random(seed)
    zone = ZoneInfo(tz_name)
    db_path = tmp_path / f"eq_{seed}.db"
    initialize(db_path)

    with connect(db_path) as conn:
        _seed_random_plans_and_usage(conn, rng, as_of_utc=as_of, zone=zone)

    baseline_pricing = BaselinePricingEngine.load(PRICING_DIR)
    current_pricing = PricingEngine.load(PRICING_DIR)

    for period in ("this_month", "last_month", "this_cycle"):
        _assert_reports_equivalent(
            db_path, tz_name, baseline_pricing, current_pricing, period, as_of
        )

    # Also verify direct event loader equivalence on a window covering all seeded data
    start = as_of - timedelta(days=70)
    end = as_of + timedelta(days=5)
    with connect(db_path) as conn:
        assert load_priced_usage_events(conn, start, end) == _baseline_load_priced_usage_events(
            conn, start, end
        )
        assert load_unpriced_usage_events(conn, start, end) == _baseline_load_unpriced_usage_events(
            conn, start, end
        )


def test_empty_db_and_no_active_cycles_equivalence(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.db"
    initialize(db_path)
    as_of = datetime(2026, 9, 15, 12, 0, 0, tzinfo=UTC)
    baseline_pricing = BaselinePricingEngine.load(PRICING_DIR)
    current_pricing = PricingEngine.load(PRICING_DIR)

    for tz_name in ("America/New_York", "UTC"):
        for period in ("this_month", "last_month", "this_cycle"):
            report = _assert_reports_equivalent(
                db_path, tz_name, baseline_pricing, current_pricing, period, as_of
            )
            assert report["groups"] == []

    # Add a plan with NO future quota reset, plus covered & uncovered unassigned usage
    with connect(db_path) as conn:
        _insert_plan_with_terms(
            conn,
            plan_end_date=None,
            terms=[
                {
                    "name": "Codex Pro",
                    "tool_key": "codex",
                    "amount_usd": 200.0,
                    "cadence": "monthly",
                    "start_date": "2026-09-01",
                    "end_date": None,
                }
            ],
        )
        upsert_usage_event(
            conn,
            UsageEvent(
                source="codex_local",
                tool_key="codex-work",
                model_key="gpt-5.6-sol",
                occurred_at="2026-09-14T12:00:00Z",
                session_id="s1",
                project="p1",
                input_tokens=1000,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=100,
                reasoning_tokens=None,
                cost_usd=None,
                computed_cost_usd=1.25,
                raw_id="codex-no-cycle",
                ingested_at="2026-09-14T12:00:00Z",
                is_exact=True,
            ),
        )
        upsert_usage_event(
            conn,
            UsageEvent(
                source="muse_local",
                tool_key="muse",
                model_key="muse:muse-ember-1.0",
                occurred_at="2026-09-14T12:00:00Z",
                session_id="s2",
                project="p2",
                input_tokens=1000,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=100,
                reasoning_tokens=None,
                cost_usd=None,
                computed_cost_usd=2.5,
                raw_id="muse-unassigned",
                ingested_at="2026-09-14T12:00:00Z",
                is_exact=False,
            ),
        )

    cycle_report = _assert_reports_equivalent(
        db_path, "America/New_York", baseline_pricing, current_pricing, "this_cycle", as_of
    )
    assert cycle_report["groups"][0]["cycleAvailable"] is False
    assert cycle_report["unassigned"]["usageValueStatus"] == "no_records"


def test_load_usage_events_ordering_bounds_and_telemetry_defaulting(tmp_path: Path) -> None:
    db_path = tmp_path / "loaders.db"
    initialize(db_path)

    t0 = datetime(2026, 9, 10, 0, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 9, 10, 0, 0, 1, tzinfo=UTC)
    t2 = datetime(2026, 9, 10, 0, 0, 2, tzinfo=UTC)

    with connect(db_path) as conn:
        # Insert out of chronological order + boundary rows + null epoch + admin rows
        for raw_id, ts, src in (
            ("p-late", iso_utc(t2), "codex_local"),  # == end -> excluded
            ("p-mid", iso_utc(t1), "codex_local"),
            ("p-start", iso_utc(t0), "codex_local"),  # == start -> included
            ("p-admin", iso_utc(t1), "openai_admin"),
            ("p-anth", iso_utc(t1), "anthropic_admin"),
            ("p-bucket", iso_utc(t1), "provider_cost_buckets"),
        ):
            upsert_usage_event(
                conn,
                UsageEvent(
                    source=src,
                    tool_key="codex",
                    model_key="gpt-5.6-sol",
                    occurred_at=ts,
                    session_id="s1",
                    project="p1",
                    input_tokens=100,
                    cached_input_tokens=0,
                    cache_write_tokens=0,
                    cache_write_1h_tokens=0,
                    output_tokens=10,
                    reasoning_tokens=None,
                    cost_usd=None,
                    computed_cost_usd=0.5,
                    raw_id=raw_id,
                    ingested_at=ts,
                    is_exact=True,
                ),
            )
        conn.execute(
            "INSERT INTO usage_events(source,tool_key,model_key,occurred_at,input_tokens,output_tokens,computed_cost_usd,occurred_epoch_us,raw_id,ingested_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("codex_local", "codex", "gpt-5.6-sol", iso_utc(t1), 10, 1, 0.1, None, "p-null-epoch", iso_utc(t1)),
        )

        # Unpriced rows with telemetry_complete 0 and 1, out of order
        for raw_id, ts, complete, src in (
            ("u-end", iso_utc(t2), True, "codex_local"),
            ("u-inc", iso_utc(t1), False, "codex_local"),
            ("u-ok", iso_utc(t0), True, "codex_local"),
            ("u-admin", iso_utc(t1), True, "openai_admin"),
        ):
            upsert_unpriced_event(
                conn,
                UnpricedUsageEvent(
                    source=src,
                    tool_key="codex",
                    model_key="unknown-m",
                    occurred_at=ts,
                    session_id="s1",
                    project="p1",
                    input_tokens=100,
                    cached_input_tokens=0,
                    cache_write_tokens=0,
                    cache_write_1h_tokens=0,
                    output_tokens=10,
                    reasoning_tokens=None,
                    unclassified_tokens=0,
                    telemetry_complete=complete,
                    cost_usd=None,
                    raw_id=raw_id,
                    ingested_at=ts,
                ),
            )

        base_priced = _baseline_load_priced_usage_events(conn, t0, t2)
        curr_priced = load_priced_usage_events(conn, t0, t2)
        assert curr_priced == base_priced
        assert [r["raw_id"] for r in curr_priced] == ["p-start", "p-mid", "p-bucket"]

        base_unpriced = _baseline_load_unpriced_usage_events(conn, t0, t2)
        curr_unpriced = load_unpriced_usage_events(conn, t0, t2)
        assert curr_unpriced == base_unpriced
        assert [r["raw_id"] for r in curr_unpriced] == ["u-ok", "u-inc"]
        assert [r["telemetry_complete"] for r in curr_unpriced] == [True, False]
        assert all(isinstance(r["telemetry_complete"], bool) for r in curr_unpriced)


# ---------------------------------------------------------------------------
# 2. Direct edge cases: assemble_group_valuation & assemble_unassigned_summary
# ---------------------------------------------------------------------------


def test_assemble_group_valuation_dataclass_and_dict_edge_cases() -> None:
    baseline_pricing = BaselinePricingEngine.load(PRICING_DIR)
    current_pricing = PricingEngine.load(PRICING_DIR)
    start = datetime(2026, 9, 1, 4, 0, tzinfo=UTC)
    end = datetime(2026, 9, 10, 4, 0, tzinfo=UTC)

    plan_group = PlanGroup(
        group_id="tool:codex",
        name="Codex",
        tool_keys=("codex",),
        plan_ids=("p-1", "p-2"),
        plans=[
            {
                "plan_id": "p-1",
                "name": "Codex Plus",
                "tool_key": "codex",
                "accrued_cost": Decimal("30"),
                "amount_usd": Decimal("100"),
                "cadence": "monthly",
            },
            {
                "id": "p-2",
                "name": "Codex Extra",
                "tool_key": "codex",
                "accruedCostUsd": "10.50",
                "amount_usd": Decimal("35"),
                "cadence": "monthly",
            },
        ],
        active_intervals=[(start, end)],
        accrued_cost=Decimal("40.50"),
    )

    dict_group = {
        "group_id": "tool:codex",
        "name": "Codex",
        "tool_keys": ("codex",),
        "plan_ids": ("p-1", "p-2"),
        "plans": [
            {
                "id": "p-1",
                "name": "Codex Plus",
                "tool_key": "codex",
                "accruedCostUsd": "30",
                "amount_usd": "100",
                "cadence": "monthly",
            },
            {
                "id": "p-2",
                "name": "Codex Extra",
                "tool_key": "codex",
                "accruedCostUsd": "10.50",
                "amount_usd": "35",
                "cadence": "monthly",
            },
        ],
        "active_intervals": [(start, end)],
        "accrued_cost": Decimal("40.50"),
        "association_basis": "configured_tool_association",
    }

    priced_events = [
        {
            "source": "codex_local",
            "tool_key": "codex",
            "model_key": "gpt-6-astra",
            "occurred_at": "2026-09-05T12:00:00Z",
            "input_tokens": 100_000,
            "cached_input_tokens": 90_000,
            "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0,
            "output_tokens": 1_000,
            "computed_cost_usd": "120.5",
            "raw_id": "g-priced-1",
        },
        {
            "source": "codex_local",
            "tool_key": "codex",
            "model_key": "gpt-6-astra",
            "occurred_at": "2026-09-06T12:00:00Z",
            "input_tokens": 500,
            "cached_input_tokens": 0,
            "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0,
            "output_tokens": 50,
            "scope_conflict": True,
            "computed_cost_usd": "5.0",
            "raw_id": "g-conflict",
        },
        {
            "source": "provider_cost_buckets",
            "tool_key": "codex",
            "model_key": "gpt-6-astra",
            "occurred_at": "2026-09-06T13:00:00Z",
            "input_tokens": 500,
            "cached_input_tokens": 0,
            "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0,
            "output_tokens": 50,
            "cost_usd": "19.0",
            "computed_cost_usd": "19.0",
            "raw_id": "g-bucket",
        },
    ]
    unpriced_events = [
        {
            "source": "codex_local",
            "tool_key": "codex",
            "model_key": "unknown-m",
            "occurred_at": "2026-09-07T12:00:00Z",
            "input_tokens": 200,
            "cached_input_tokens": 0,
            "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0,
            "output_tokens": 10,
            "telemetry_complete": 0,
            "raw_id": "g-unpriced-inc",
        },
        {
            "source": "codex_local",
            "tool_key": "codex",
            "model_key": "gpt-6-astra",
            "occurred_at": "2026-09-07T14:00:00Z",
            "input_tokens": 100_000,
            "cached_input_tokens": 90_000,
            "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0,
            "output_tokens": 1_000,
            "telemetry_complete": 1,
            "raw_id": "g-revalued",
        },
        {
            "source": "codex_local",
            "tool_key": "codex",
            "model_key": "invoice-item",
            "occurred_at": "2026-09-07T15:00:00Z",
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0,
            "output_tokens": 0,
            "cost_usd": "42.0",
            "raw_id": "g-charge-only",
        },
    ]
    source_health = [
        {
            "source": "codex_local",
            "sourceLabel": "Codex Local",
            "toolKeys": ["codex"],
            "associationKey": "codex",
            "relevant": True,
            "configuredState": "configured",
            "status": "success",
            "lastAttemptAt": "2026-09-10T03:59:00Z",
            "lastSuccessAt": "2026-09-10T03:59:00Z",
            "freshness": {"state": "recent", "ageSeconds": 60.0, "asOf": "2026-09-10T04:00:00Z"},
            "coverage": "Current attempt only; historical capture is unverified.",
            "reason": None,
            "eventsWritten": 3,
        }
    ]

    for grp in (plan_group, dict_group):
        base = _baseline_assemble_group_valuation(
            grp,
            priced_events,
            unpriced_events,
            source_health,
            pricing=baseline_pricing,
            as_of=end,
        )
        curr = assemble_group_valuation(
            grp,
            priced_events,
            unpriced_events,
            source_health,
            pricing=current_pricing,
            as_of=end,
        )
        _assert_json_equivalent(curr, base, f"group={type(grp).__name__}")

    # Negative accrued cost raises ValueError in both
    with pytest.raises(ValueError, match="nonnegative"):
        _baseline_assemble_group_valuation({"group_id": "x", "accrued_cost": "-1"}, [], [], [])
    with pytest.raises(ValueError, match="nonnegative"):
        assemble_group_valuation({"group_id": "x", "accrued_cost": "-1"}, [], [], [])

    # Unassigned summary equivalence across all exclusion modes & measured zero
    unassigned_cases = [
        ([], []),
        (
            [
                {
                    "source": "codex_local",
                    "tool_key": "codex",
                    "model_key": "gpt-5.6-sol",
                    "occurred_at": "2026-09-05T12:00:00Z",
                    "input_tokens": 0,
                    "cached_input_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 0,
                    "computed_cost_usd": "0",
                }
            ],
            [],
        ),
        (priced_events, unpriced_events),
        (
            [
                {
                    "source": "codex_local",
                    "tool_key": "codex",
                    "model_key": "gpt-5.6-sol",
                    "occurred_at": "2026-09-05T12:00:00Z",
                    "input_tokens": 100,
                    "cached_input_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 10,
                    "comparable": False,
                    "computed_cost_usd": "1.0",
                },
                {
                    "source": "openai_admin",
                    "tool_key": "codex",
                    "model_key": "gpt-5.6-sol",
                    "occurred_at": "2026-09-05T12:00:00Z",
                    "input_tokens": 100,
                    "cached_input_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 10,
                    "cost_usd": "5.0",
                    "computed_cost_usd": "5.0",
                },
            ],
            [
                {
                    "source": "codex_local",
                    "tool_key": "codex",
                    "model_key": "gpt-6-astra",
                    "occurred_at": "2026-09-05T12:00:00Z",
                    "input_tokens": 500,
                    "cached_input_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 10,
                    "exclusion_reason": "mixed_scope",
                }
            ],
        ),
    ]
    for ev_p, ev_u in unassigned_cases:
        _assert_json_equivalent(
            assemble_unassigned_summary(ev_p, ev_u, pricing=current_pricing),
            _baseline_assemble_unassigned_summary(ev_p, ev_u, pricing=baseline_pricing),
            "unassigned",
        )


# ---------------------------------------------------------------------------
# 3. PricingEngine equivalence (repo pricing/ cards + synthetic cards + errors)
# ---------------------------------------------------------------------------


def _build_synthetic_cards() -> list[Price]:
    t0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 8, 1, 0, 0, 0, tzinfo=UTC)
    return [
        # Single open-ended card (exercises single_open path)
        Price(
            model_key="syn-open",
            input_per_mtok=Decimal("2.5"),
            cached_input_per_mtok=Decimal("0.25"),
            cache_write_per_mtok=Decimal("3.125"),
            cache_write_1h_per_mtok=Decimal("5.0"),
            output_per_mtok=Decimal("10"),
            long_context_threshold=200_000,
            long_input_multiplier=Decimal("2"),
            long_output_multiplier=Decimal("1.5"),
            effective_from=t0,
            effective_to=None,
            source_url="https://developers.openai.com/api/docs/models/syn-open",
            aliases=("syn-open-alias",),
            provider="openai",
            is_exact=True,
            long_context_inclusive=False,
        ),
        # Inclusive long-context + cache-write inclusive + 1h fallback to 5m rate
        Price(
            model_key="syn-inclusive-cw",
            input_per_mtok=Decimal("1.0"),
            cached_input_per_mtok=Decimal("0.1"),
            cache_write_per_mtok=Decimal("1.25"),
            cache_write_1h_per_mtok=None,
            output_per_mtok=Decimal("5.0"),
            long_context_threshold=100_000,
            long_input_multiplier=Decimal("5"),
            long_output_multiplier=Decimal("3"),
            effective_from=t0,
            effective_to=None,
            source_url="https://platform.claude.com/docs/models/syn-inclusive-cw",
            aliases=("syn-cw-alias",),
            provider="anthropic",
            is_exact=True,
            long_context_inclusive=True,
            long_context_includes_cache_writes=True,
        ),
        # Multi-revision with gap [t1, t2)
        Price(
            model_key="syn-rev",
            input_per_mtok=Decimal("4"),
            cached_input_per_mtok=Decimal("0.4"),
            cache_write_per_mtok=Decimal("5"),
            cache_write_1h_per_mtok=Decimal("0"),
            output_per_mtok=Decimal("16"),
            long_context_threshold=None,
            long_input_multiplier=Decimal("1"),
            long_output_multiplier=Decimal("1"),
            effective_from=t0,
            effective_to=t1,
            source_url="https://developers.openai.com/api/docs/models/syn-rev",
            aliases=("syn-rev-alias",),
            provider="openai",
            is_exact=True,
        ),
        Price(
            model_key="syn-rev",
            input_per_mtok=Decimal("3"),
            cached_input_per_mtok=Decimal("0.3"),
            cache_write_per_mtok=Decimal("3.75"),
            cache_write_1h_per_mtok=Decimal("6"),
            output_per_mtok=Decimal("12"),
            long_context_threshold=None,
            long_input_multiplier=Decimal("1"),
            long_output_multiplier=Decimal("1"),
            effective_from=t2,
            effective_to=None,
            source_url="https://developers.openai.com/api/docs/models/syn-rev",
            aliases=("syn-rev-alias",),
            provider="openai",
            is_exact=True,
        ),
        # Peak hours card
        Price(
            model_key="syn-peak",
            input_per_mtok=Decimal("1.5"),
            cached_input_per_mtok=Decimal("0.15"),
            cache_write_per_mtok=Decimal("0"),
            cache_write_1h_per_mtok=None,
            output_per_mtok=Decimal("6.0"),
            long_context_threshold=None,
            long_input_multiplier=Decimal("1"),
            long_output_multiplier=Decimal("1"),
            effective_from=t0,
            effective_to=None,
            source_url="https://api-docs.deepseek.com/quick_start/pricing/",
            aliases=(),
            provider="deepseek",
            is_exact=False,
            peak_hours_utc=((1, 4), (6, 10)),
            peak_weekdays=frozenset({0, 1, 2, 3, 4}),
            peak_multiplier=Decimal("2"),
        ),
    ]


def _assert_pricing_call_equivalent(
    base_engine: BaselinePricingEngine,
    curr_engine: PricingEngine,
    *,
    model_key: str,
    occurred_at: datetime,
    input_tokens: int,
    cached_input_tokens: int,
    cache_write_tokens: int,
    cache_write_1h_tokens: int,
    output_tokens: int,
    request_bucket: bool = False,
    request_count: int | None = None,
) -> None:
    kwargs = dict(
        model_key=model_key,
        occurred_at=occurred_at,
        input_tokens=input_tokens,
        cached_input_tokens=cached_input_tokens,
        cache_write_tokens=cache_write_tokens,
        cache_write_1h_tokens=cache_write_1h_tokens,
        output_tokens=output_tokens,
        request_bucket=request_bucket,
        request_count=request_count,
    )
    base_err: BaseException | None = None
    curr_err: BaseException | None = None
    try:
        base_pac = base_engine.price_and_components(**kwargs)
        base_comp = base_engine.compute(**kwargs)
        base_parts = base_engine.components(**kwargs)
    except BaseException as exc:
        base_err = exc
    try:
        curr_pac = curr_engine.price_and_components(**kwargs)
        curr_comp = curr_engine.compute(**kwargs)
    except BaseException as exc:
        curr_err = exc

    if base_err is not None or curr_err is not None:
        assert type(curr_err) is type(base_err)
        assert str(curr_err) == str(base_err)
        return

    assert curr_pac == base_pac
    assert curr_comp == base_comp
    assert curr_pac[1] == base_parts


def test_pricing_engine_repo_cards_and_digest_equivalence() -> None:
    base_engine = BaselinePricingEngine.load(PRICING_DIR)
    curr_engine = PricingEngine.load(PRICING_DIR)

    assert pricing_digest(curr_engine) == _baseline_pricing_digest(base_engine)
    assert pricing_digest(snapshot_pricing(curr_engine)) == _baseline_pricing_digest(
        _baseline_snapshot_pricing(base_engine)
    )
    assert pricing_digest(None) == _baseline_pricing_digest(None)
    assert snapshot_pricing(None) is None

    # Probe every canonical key and alias across boundary timestamps
    probes = [
        datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        datetime(2026, 8, 30, 12, 0, 0, tzinfo=UTC),
        datetime(2026, 9, 1, 0, 0, 0, tzinfo=UTC),
        datetime(2026, 9, 9, 15, 59, 59, tzinfo=UTC),
        datetime(2026, 9, 9, 16, 0, 0, tzinfo=UTC),
        datetime(2026, 10, 26, 3, 59, 0, tzinfo=UTC),  # Monday DeepSeek peak
        datetime(2026, 10, 31, 7, 0, 0, tzinfo=UTC),  # Saturday DeepSeek off-peak
        datetime(2026, 11, 9, 0, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC),
        datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC),
    ]
    all_keys = sorted(
        {p.model_key for p in curr_engine.prices}
        | {alias for p in curr_engine.prices for alias in p.aliases}
    )
    for key in all_keys:
        for when in probes:
            base_exc: BaseException | None = None
            curr_exc: BaseException | None = None
            try:
                base_p = base_engine.resolve(key, when)
            except BaseException as exc:
                base_exc = exc
            try:
                curr_p = curr_engine.resolve(key, when)
            except BaseException as exc:
                curr_exc = exc
            if base_exc or curr_exc:
                assert type(curr_exc) is type(base_exc)
                assert str(curr_exc) == str(base_exc)
            else:
                assert curr_p == base_p

    # Compute/price_and_components parity on repo cards with peak, long-context, and bucket flags
    for key in ("gpt-6-astra", "claude-haiku-5-5", "supergrok:grok-4.6", "opencode:deepseek-flash"):
        for when in (
            datetime(2026, 10, 26, 3, 59, 0, tzinfo=UTC),
            datetime(2026, 10, 26, 12, 0, 0, tzinfo=ZoneInfo("America/New_York")),
            datetime(2026, 11, 9, 0, 0, 0, tzinfo=UTC),
        ):
            for in_tok, cw_tok in ((10_000, 0), (199_999, 0), (200_000, 0), (272_001, 0), (90_000, 10_001)):
                for req_bucket, req_count in ((False, None), (True, 1), (True, 2), (True, None)):
                    _assert_pricing_call_equivalent(
                        base_engine,
                        curr_engine,
                        model_key=key,
                        occurred_at=when,
                        input_tokens=in_tok,
                        cached_input_tokens=min(1000, in_tok),
                        cache_write_tokens=cw_tok,
                        cache_write_1h_tokens=cw_tok // 2,
                        output_tokens=500,
                        request_bucket=req_bucket,
                        request_count=req_count,
                    )


def test_pricing_engine_synthetic_cards_and_errors_equivalence() -> None:
    cards = _build_synthetic_cards()
    base_engine = BaselinePricingEngine(cards)
    curr_engine = PricingEngine(cards)

    assert pricing_digest(curr_engine) == _baseline_pricing_digest(base_engine)

    # Snapshot immutability & replace_with parity
    base_snap = snapshot_pricing(base_engine)
    curr_snap = snapshot_pricing(curr_engine)
    with pytest.raises(RuntimeError):
        base_snap.replace_with(base_engine)
    with pytest.raises(RuntimeError):
        curr_snap.replace_with(curr_engine)

    # Boundary timestamps around revisions, gaps, and peak hours
    timestamps = [
        datetime(2025, 12, 31, 23, 59, 59, 999999, tzinfo=UTC),
        datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        datetime(2026, 5, 31, 23, 59, 59, 999999, tzinfo=UTC),
        datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC),  # gap start
        datetime(2026, 7, 31, 23, 59, 59, 999999, tzinfo=UTC),
        datetime(2026, 8, 1, 0, 0, 0, tzinfo=UTC),  # rev2 start
        datetime(2026, 10, 26, 1, 0, 0, tzinfo=UTC),  # Mon peak start
        datetime(2026, 10, 26, 4, 0, 0, tzinfo=UTC),  # Mon peak end
        datetime(2026, 10, 26, 6, 30, 0, tzinfo=ZoneInfo("America/New_York")),
        datetime(2026, 10, 31, 7, 0, 0, tzinfo=UTC),  # Sat off-peak
    ]
    models = (
        "syn-open",
        "syn-open-alias",
        "syn-inclusive-cw",
        "syn-cw-alias",
        "syn-rev",
        "syn-rev-alias",
        "syn-peak",
        "missing-model",
    )
    rng = random.Random(2026)
    for _ in range(250):
        model_key = rng.choice(models)
        when = rng.choice(timestamps)
        in_tok = rng.choice([0, 1_000, 90_000, 100_000, 199_999, 200_000, 200_001])
        cw_tok = rng.choice([0, 9_999, 10_000, 10_001])
        cw1h_tok = rng.choice([0, cw_tok, cw_tok + 1])
        cached_tok = rng.choice([0, in_tok // 2, in_tok + 1])
        out_tok = rng.choice([0, 500, 10_000])
        req_bucket = rng.choice([False, True])
        req_count = rng.choice([None, 1, 2])
        _assert_pricing_call_equivalent(
            base_engine,
            curr_engine,
            model_key=model_key,
            occurred_at=when,
            input_tokens=in_tok,
            cached_input_tokens=cached_tok,
            cache_write_tokens=cw_tok,
            cache_write_1h_tokens=cw1h_tok,
            output_tokens=out_tok,
            request_bucket=req_bucket,
            request_count=req_count,
        )

    # Non-int / bool / negative input validation parity
    bad_inputs = [
        (-1, 0, 0, 0, 0),
        (True, 0, 0, 0, 0),
        (10, 0, 0, 0, -1),
        (10, 0, 10, True, 0),
        (10, 11, 0, 0, 0),
        (10, 0, 5, 6, 0),
    ]
    for in_t, c_t, cw_t, cw1_t, out_t in bad_inputs:
        _assert_pricing_call_equivalent(
            base_engine,
            curr_engine,
            model_key="syn-open",
            occurred_at=timestamps[1],
            input_tokens=in_t,
            cached_input_tokens=c_t,
            cache_write_tokens=cw_t,
            cache_write_1h_tokens=cw1_t,
            output_tokens=out_t,
        )
