"""Compact usage projection for the native desktop client.

Reference value always comes from measured token classes and the effective
rate card. Reported charges, plans, balances and quotas are not added to it.
"""

from __future__ import annotations

from array import array
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from spend_app import aggregate
from spend_app.db import connect_readonly
from spend_app.organization import ORGANIZATION_SOURCES, admin_row_pricing_args, verified_bucket_id
from spend_app.pricing import PricingEngine, UnpricedModelError, pricing_digest, snapshot_pricing
from spend_app.sync import list_machines
from spend_app.timeutil import EPOCH, iso_utc, month_start, parse_utc

PERIODS = {
    "today": "Today",
    "week": "Last 7 days",
    "month": "This month",
    "all": "All time",
}
def period_start(period: str, now: datetime, timezone: str) -> datetime:
    zone = ZoneInfo(timezone)
    local = now.astimezone(zone)
    if period == "today":
        return datetime.combine(local.date(), time.min, zone).astimezone(UTC)
    if period == "week":
        return now - timedelta(days=7)
    if period == "month":
        return month_start(now, zone)
    if period == "all":
        return EPOCH
    raise ValueError("Choose today, week, month, or all")


def _empty() -> dict:
    return {
        "tokens": 0,
        "input": 0,
        "cached": 0,
        "writes": 0,
        "output": 0,
        "unclassified": 0,
        "events": 0,
        "pricedEvents": 0,
        "unpricedEvents": 0,
        "reasoning": 0,
        "reasoningEvents": 0,
        "knownValue": Decimal(0),
    }


def _add(target: dict, parts: dict, value: Decimal | None) -> None:
    for key in ("tokens", "input", "cached", "writes", "output", "unclassified"):
        target[key] += parts[key]
    target["events"] += 1
    if "creditEvents" in parts:
        _merge_credits(target, parts)
    if parts.get("reasoning") is not None:
        target["reasoning"] += parts["reasoning"]
        target["reasoningEvents"] += 1
    if value is None:
        target["unpricedEvents"] += 1
    else:
        target["pricedEvents"] += 1
        target["knownValue"] += value


def _merge_credits(target, src):
    for key in ("credits", "knownBilledCredits", "creditEvents", "unknownBilledCreditEvents"):
        target[key] = target.get(key, 0) + src[key]


def _public(parts: dict) -> dict:
    value = parts["knownValue"]
    out = {key: val for key, val in parts.items() if key != "knownValue"} | {
        "valueUsd": float(value) if parts["pricedEvents"] else None,
        "complete": parts["unpricedEvents"] == 0,
        "reasoning": parts["reasoning"] if parts["reasoningEvents"] else None,
        "reasoningComplete": parts["reasoningEvents"] == parts["events"],
    }
    if parts.get("creditEvents"):
        out["credits"] = float(parts["credits"])
        out["knownBilledCredits"] = float(parts["knownBilledCredits"])
        out["billedCredits"] = None if parts["unknownBilledCreditEvents"] else out["knownBilledCredits"]
    return out


def _rows(connection, start: datetime, end: datetime, machine: str, *, staged=None, projection="native_credits") -> Iterable[dict]:
    # A single-table stream may be folded independently only while it
    # contains no candidates for cross-source reconciliation.
    if staged is not None:
        for row in aggregate._iter_usage_table(
            connection, start, end, "all", machine, staged=staged, projection=projection
        ):
            if aggregate._shared_candidate(row):
                raise aggregate._SharedIdentity
            yield row
        return
    priced, unpriced = aggregate._load_usage_events(connection, start, end, "all", machine)
    yield from priced
    yield from unpriced


def _merge_parts(target: dict, src: dict) -> None:
    for key in (
        "tokens",
        "input",
        "cached",
        "writes",
        "output",
        "unclassified",
        "events",
        "pricedEvents",
        "unpricedEvents",
        "reasoning",
        "reasoningEvents",
    ):
        target[key] += src[key]
    target["knownValue"] += src["knownValue"]
    if "creditEvents" in src:
        _merge_credits(target, src)


def _accumulate_rows(
    rows: Iterable[dict],
    pricing: PricingEngine,
) -> tuple[dict, dict, int, dict[str, dict], dict[str, dict[str, dict]], array, array, array, float | None]:
    total, organizations = _empty(), _empty()
    organization_scope_unknown = 0
    tools: dict[str, dict] = {}
    models: dict[str, dict[str, dict]] = defaultdict(dict)
    sample_ts = array("d")
    sample_usd = array("d")
    sample_tok = array("q")
    earliest_ts: float | None = None
    compute_price = pricing.compute
    event_when = aggregate._event_when
    for row in rows:
        cached_raw = row.get("cached_input_tokens") or 0
        inp_raw = row.get("input_tokens") or 0
        writes_raw = row.get("cache_write_tokens") or 0
        output_raw = row.get("output_tokens") or 0
        unknown_raw = row.get("unclassified_tokens") or 0
        cached = cached_raw if cached_raw > 0 else 0
        inp = inp_raw if inp_raw > 0 else 0
        writes = writes_raw if writes_raw > 0 else 0
        output = output_raw if output_raw > 0 else 0
        unknown = unknown_raw if unknown_raw > 0 else 0
        fresh = inp - cached
        if fresh < 0:
            fresh = 0
        # Some partial records only have the cached input count. Keep the
        # measured lower bound consistent with Spend and local coverage.
        tokens = fresh + cached + writes + output + unknown
        parts = {
            "input": fresh,
            "cached": cached,
            "writes": writes,
            "output": output,
            "unclassified": unknown,
            "tokens": tokens,
            "reasoning": row.get("reasoning_tokens"),
        }
        when: datetime | None = None
        try:
            when = event_when(row)
        except Exception:
            when = parse_utc(row.get("occurred_at"))
        value = None
        if row.get("telemetry_complete", True) and when is not None:
            try:
                value = compute_price(
                    model_key=row["model_key"],
                    occurred_at=when,
                    input_tokens=inp,
                    cached_input_tokens=cached,
                    cache_write_tokens=writes,
                    cache_write_1h_tokens=int(row.get("cache_write_1h_tokens") or 0),
                    output_tokens=output,
                    **admin_row_pricing_args(row),
                )
            except (UnpricedModelError, ValueError):
                pass
        src = row.get("source")
        if src == "copilot_local":
            # An independently metered call remains valued when tokens are incomplete.
            stored = aggregate._stored_cost(row.get("cost_usd"))
            if stored is not None:
                value = stored
        elif src == "qoder_local":
            from spend_app.credit_usage import decode_credit, QODER_USD_PER_CREDIT

            credit = decode_credit(row.get("credit_usage"))
            listed = credit.list_credits if credit else None
            billed = credit.billed_credits if credit else None
            if tokens == 0:
                stored = aggregate._stored_cost(row.get("cost_usd"))
                if stored is not None:
                    value = stored
                    if listed is None and stored > 0:
                        # Pre-upgrade credit-only rows have list value only.
                        listed = stored / QODER_USD_PER_CREDIT
            if listed is not None:
                parts.update(credits=listed, knownBilledCredits=billed or Decimal(0),
                             creditEvents=1, unknownBilledCreditEvents=int(billed is None))
        org = row.get("source") in ORGANIZATION_SOURCES
        if org and verified_bucket_id(row) is None:
            organization_scope_unknown += 1
        tool = ("api:" + row["source"]) if org else row["tool_key"]
        model = row["model_key"]
        group = tools.get(tool)
        if group is None:
            group = _empty()
            tools[tool] = group
        tool_models = models[tool]
        detail = tool_models.get(model)
        if detail is None:
            detail = _empty()
            tool_models[model] = detail
        _add(group, parts, value)
        _add(detail, parts, value)
        _add(organizations if org else total, parts, value)
        if not org and when is not None:
            ts = when.timestamp()
            sample_ts.append(ts)
            sample_usd.append(float(value) if value is not None else 0.0)
            sample_tok.append(tokens)
            if earliest_ts is None or ts < earliest_ts:
                earliest_ts = ts
    return (
        total,
        organizations,
        organization_scope_unknown,
        tools,
        {tk: dict(m) for tk, m in models.items()},
        sample_ts,
        sample_usd,
        sample_tok,
        earliest_ts,
    )


def _native_slice(connection, start, end, machine, pricing, projection):
    """Stream ordinary sources in table order. Cross-feed candidates need a full pass."""
    result = []
    try:
        for staged in (False, True):
            acc = _accumulate_rows(_rows(connection, start, end, machine, staged=staged, projection=projection), pricing)
            result.append(acc if acc[3] else None)
    except aggregate._SharedIdentity:
        return None
    return result


def _native_weight(tables):
    # Each trace point is three eight-byte array entries. Also charge
    # fixed overhead for each distinct model/tool counter in the slice.
    if tables is None:
        return 1
    return sum(len(a[5]) + 24 * (len(a[3]) + sum(map(len, a[4].values())))
               for a in tables if a)


def _build_series_from_arrays(
    chunks: list[tuple[array, array, array]],
    *,
    earliest_ts: float | None,
    period: str,
    start: datetime,
    now: datetime,
    timezone: str,
    sorted_chunks: bool = False,
) -> list[dict]:
    zone = ZoneInfo(timezone)
    if period == "all":
        earliest = (
            datetime.fromtimestamp(earliest_ts, tz=UTC)
            if earliest_ts is not None
            else now - timedelta(days=14)
        )
        span_start = min(earliest, now - timedelta(days=1))
    else:
        span_start = start
    total_seconds = max(3600.0, (now - span_start).total_seconds())
    if period == "today":
        hours = max(4, int(total_seconds // 3600) + 1)
        bucket_count = min(24, hours)
    elif period == "week":
        bucket_count = 14
    elif period == "month":
        days = max(
            2,
            (now.astimezone(zone).date() - span_start.astimezone(zone).date()).days + 1,
        )
        bucket_count = min(31, max(7, days))
    else:
        bucket_count = 20

    step = total_seconds / bucket_count
    span_start_ts = span_start.timestamp()
    bucket_usd = [0.0] * bucket_count
    bucket_tok = [0] * bucket_count
    last_bucket = bucket_count - 1
    for ts_arr, usd_arr, tok_arr in chunks:
        # Most ordered hours or days fit entirely into one chart bucket.
        # Never assume ordering across tables or on the reconciled path.
        # Preserve the original left-to-right addition of reported amounts.
        if sorted_chunks and ts_arr:
            first = int((ts_arr[0] - span_start_ts) / step)
            last = int((ts_arr[-1] - span_start_ts) / step)
            if first == last:
                idx = min(last_bucket, max(0, first))
                value = bucket_usd[idx]
                for amount in usd_arr:
                    value += amount
                bucket_usd[idx] = value
                bucket_tok[idx] += sum(tok_arr)
                continue
        for i in range(len(ts_arr)):
            idx = int((ts_arr[i] - span_start_ts) / step)
            if idx < 0:
                idx = 0
            elif idx > last_bucket:
                idx = last_bucket
            bucket_usd[idx] += usd_arr[i]
            bucket_tok[idx] += tok_arr[i]

    points: list[dict] = []
    running_usd = 0.0
    running_tok = 0
    for idx in range(bucket_count):
        point_end = span_start + timedelta(seconds=step * (idx + 1))
        local_end = point_end.astimezone(zone)
        if period == "today":
            label = local_end.strftime("%I:%M %p").lstrip("0")
        elif period in {"week", "month"}:
            label = local_end.strftime("%b %d").replace(" 0", " ")
        else:
            label = local_end.strftime("%b %d, %Y").replace(" 0", " ")
        running_usd += bucket_usd[idx]
        running_tok += bucket_tok[idx]
        points.append(
            {
                "label": label,
                "bucketUsd": float(bucket_usd[idx]),
                "cumulativeUsd": float(running_usd),
                "tokens": bucket_tok[idx],
                "cumulativeTokens": running_tok,
            }
        )
    return points


def usage_report(
    settings,
    pricing: PricingEngine,
    *,
    now: datetime,
    period: str = "today",
    machine: str = "all",
) -> dict:
    pricing = snapshot_pricing(pricing)
    now = now.astimezone(UTC)
    start = period_start(period, now, settings.timezone)
    db_resolved = str(settings.database_path.resolve())
    p_digest = pricing_digest(pricing)
    with connect_readonly(settings.database_path) as connection:
        fingerprint = aggregate._range_fingerprint(connection, start, now, "all")
        machines = list_machines(connection, now=now)
        key = (
            db_resolved,
            p_digest,
            period,
            machine,
            settings.timezone,
            iso_utc(start),
            iso_utc(now),
            fingerprint,
        )

    def compute():
        total, organizations = _empty(), _empty()
        organization_scope_unknown = 0
        tools: dict[str, dict] = {}
        models: dict[str, dict[str, dict]] = defaultdict(dict)
        sample_chunks: list[tuple[array, array, array]] = []
        earliest_ts: float | None = None

        def merge_slice(acc) -> None:
            nonlocal organization_scope_unknown, earliest_ts
            s_tot, s_org, s_unk, s_tools, s_models, s_ts, s_usd, s_tok, s_early = acc
            _merge_parts(total, s_tot)
            _merge_parts(organizations, s_org)
            organization_scope_unknown += s_unk
            for tk, parts in s_tools.items():
                dst = tools.get(tk)
                if dst is None:
                    dst = _empty()
                    tools[tk] = dst
                _merge_parts(dst, parts)
            for tk, m_map in s_models.items():
                dst_models = models[tk]
                for mk, parts in m_map.items():
                    dst = dst_models.get(mk)
                    if dst is None:
                        dst = _empty()
                        dst_models[mk] = dst
                    _merge_parts(dst, parts)
            if len(s_ts):
                sample_chunks.append((s_ts, s_usd, s_tok))
            if s_early is not None and (earliest_ts is None or s_early < earliest_ts):
                earliest_ts = s_early

        settled_end = now.replace(minute=0, second=0, microsecond=0)
        settled_start = start.replace(minute=0, second=0, microsecond=0)
        if settled_start < start:
            settled_start += timedelta(hours=1)

        slices = None
        with connect_readonly(settings.database_path) as connection, aggregate._report_snapshot(connection):
            if settled_end > settled_start:
                # A read-only report on a pre-upgrade database must work
                # without creating credit columns or inferring a billed amount.
                credits = all(
                    any(row[1] == "credit_usage" for row in connection.execute(f"PRAGMA table_info({table})"))
                    for table in ("usage_events", "unpriced_usage_events")
                )
                projection = "native_credits" if credits else "native"
                slices = aggregate._cached_slices(
                    connection, settled_start, settled_end, name="native_slice", weight=_native_weight,
                    scope=(p_digest, machine, projection),
                    compute=lambda a, b, key: _native_slice(connection, a, b, machine, pricing, projection),
                )
                if slices is not None:
                    for a, b in ((start, settled_start), (settled_end, now)):
                        if b <= a:
                            continue
                        edge = _native_slice(connection, a, b, machine, pricing, projection)
                        if edge is None:
                            slices = None
                            break
                        slices.extend((a, acc) for acc in edge if acc)
                if slices is None:
                    # A pair can straddle the hour boundary. Reconcile
                    # every provenance copy in the same read transaction.
                    merge_slice(_accumulate_rows(_rows(connection, start, now, machine), pricing))
                else:
                    for _, acc in slices:
                        merge_slice(acc)
            else:
                merge_slice(_accumulate_rows(_rows(connection, start, now, machine), pricing))

        result = []
        for tool, parts in tools.items():
            org = tool.startswith("api:")
            name = {
                "api:openai_admin": "OpenAI organization API",
                "api:anthropic_admin": "Anthropic organization API",
            }.get(tool) or aggregate.tool_name(tool)
            result.append(
                {
                    "key": tool,
                    "name": name,
                    "organization": org,
                    **_public(parts),
                    "models": sorted(
                        [
                            {
                                "key": model,
                                "name": aggregate.display_model(model),
                                **_public(p),
                            }
                            for model, p in models[tool].items()
                        ],
                        key=lambda item: (-(item["valueUsd"] or 0), item["name"]),
                    ),
                }
            )
        result.sort(
            key=lambda item: (
                item["organization"],
                -(item["valueUsd"] or 0),
                item["name"],
            )
        )
        series = _build_series_from_arrays(
            sample_chunks,
            earliest_ts=earliest_ts,
            period=period,
            start=start,
            now=now,
            timezone=settings.timezone,
            sorted_chunks=slices is not None,
        )
        earliest = datetime.fromtimestamp(earliest_ts, tz=UTC) if earliest_ts is not None else None
        active_from = earliest if period == "all" else start
        return {
            "period": period,
            "periodLabel": PERIODS[period],
            "timezone": settings.timezone,
            "from": iso_utc(start),
            "to": iso_utc(now),
            "generatedAt": iso_utc(now),
            "machine": machine,
            "scope": "all-computers" if machine == "all" else "computer",
            "total": _public(total),
            "organizationTotal": _public(organizations),
            "organizationScopeUnknown": organization_scope_unknown,
            "organizationWarning": (
                "Some organization usage has no verified account identity and may overlap."
                if organization_scope_unknown and machine == "all" else None
            ),
            "tools": result,
            "series": series,
            "activeFrom": iso_utc(active_from) if active_from is not None else None,
            "rate": _burn_rate(total, active_from, now),
        }

    report = aggregate._memo("native_usage", key, compute)
    plans = _plan_comparison(settings, report, now=now, machine=machine)
    return {**report, "machines": machines, "plans": plans}


def _burn_rate(total: dict, active_from: datetime | None, now: datetime) -> dict:
    """Average reference value per hour and per day across the shown span.

    The span is the period itself (or first recorded use for All time), with a
    one-hour floor so an early-morning Today does not explode the rate. No
    priced usage stays unknown rather than becoming a measured zero rate.
    """
    complete = total["unpricedEvents"] == 0
    if active_from is None or not total["pricedEvents"]:
        rate_known = complete and total["events"] == 0 and active_from is not None
        zero = 0.0 if rate_known else None
        return {"perHourUsd": zero, "perDayUsd": zero, "spanHours": None, "complete": complete}
    seconds = max(3600.0, (now - active_from).total_seconds())
    value = total["knownValue"]
    hours = Decimal(str(seconds)) / Decimal(3600)
    return {
        "perHourUsd": float(value / hours),
        "perDayUsd": float(value / hours * 24),
        "spanHours": float(hours),
        "complete": complete,
    }


def _plan_comparison(settings, report: dict, *, now: datetime, machine: str) -> dict | None:
    """Reference value versus configured plan accrual over the SAME span.

    Plans are account-wide, so a single-computer view has no fair denominator
    and returns None. The ratio reuses the month-to-date rules: complete usage
    is a ratio, partly priced usage is a lower bound, otherwise unavailable.
    """
    if machine != "all" or not report.get("activeFrom"):
        return None
    active_from = parse_utc(report["activeFrom"])
    if active_from is None:
        return None
    local_today = now.astimezone(ZoneInfo(settings.timezone)).date()
    with connect_readonly(settings.database_path) as connection:
        accrual, _ = aggregate._subscription_cost(
            connection, active_from, now, settings.timezone, cap_date=local_today
        )
    total = report.get("total") or {}
    usage = Decimal(str(total.get("valueUsd") or 0))
    _, basis, multiple = aggregate.plan_value_comparison(
        usage, complete=bool(total.get("complete", True)), accrual_to_date=accrual
    )
    return {
        "accruedUsd": float(accrual),
        "multiple": multiple,
        "basis": basis,
        "method": "Reference value versus configured plan cost accrued over the same span.",
    }
