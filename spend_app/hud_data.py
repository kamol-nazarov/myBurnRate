"""HUD reads: live meters first, bounded recorded-usage statistics separately."""

import bisect
import calendar
from collections import defaultdict
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from spend_app import aggregate
from spend_app.capacity_forecast import (
    active_provider_keys,
    apply_balance_runway,
    apply_forecasts,
    load_pace_samples,
)
from spend_app.db import connect_readonly, has_usage_cache_revisions, usage_cache_revision
from spend_app.native_usage import ORGANIZATION_SOURCES
from spend_app.pricing import snapshot_pricing
from spend_app.sync import list_machines
from spend_app.timeutil import epoch_micros

# Telemetry that draws on each plan's quota windows. An extra Claude account
# or OpenCode profile records its sessions under its own card key.
BURN_TOOL_KEYS = {
    "claude-code": ("claude-code",),
    "codex": ("codex",),
    "grok": ("grok",),
    "opencode": ("opencode", "zcode"),
    "opencode-go": ("opencode-go",),
    "antigravity": ("antigravity",),
    "muse": ("muse",),
}


def _burn_tools(provider_key: str) -> tuple[str, ...] | None:
    """Tool keys whose usage burns a plan card; an extra profile's card has its own."""
    if provider_key in BURN_TOOL_KEYS:
        return BURN_TOOL_KEYS[provider_key]
    if provider_key.startswith(("claude-code-", "opencode-go-")):
        return (provider_key,)
    return None


# The plan already names the provider; model rows drop the repeat.
MODEL_PREFIXES = {
    "claude-code": "Claude ",
    "antigravity": "Antigravity ",
    "grok": "SuperGrok ",
    "muse": "Muse ",
    "opencode-go": "OpenCode Go ",
}
MODEL_WORDS = {"glm": "GLM", "gpt": "GPT", "oss": "OSS", "deepseek": "DeepSeek", "ai": "AI"}
WINDOW_LENGTHS = {"5h": timedelta(hours=5), "weekly": timedelta(days=7)}


def _compact_burn_rows(rows_by_tool: dict[str, list[tuple]], cuts: tuple[int, ...]) -> dict[str, list[tuple]]:
    """Fold settled per-event tuples into exact per-(cutpoint, model) sums.

    Because every open quota window start (and today_start when present) is in
    ``cuts``, summing within each cutpoint interval produces identical totals
    to retaining every raw event while shrinking the memo entry from tens of
    megabytes to a few kilobytes.
    """
    compacted: dict[str, list[tuple]] = {}
    for tool, tool_rows in rows_by_tool.items():
        if not tool_rows:
            compacted[tool] = []
            continue
        totals: dict[tuple[int, str], list[int]] = {}
        for when, model, cache_read, new_input, out in tool_rows:
            idx = bisect.bisect_right(cuts, when) - 1
            if idx < 0:
                idx = 0
            key = (cuts[idx], model)
            acc = totals.get(key)
            if acc is None:
                totals[key] = [cache_read, new_input, out]
            else:
                acc[0] += cache_read
                acc[1] += new_input
                acc[2] += out
        compacted[tool] = [
            (bucket_us, model, acc[0], acc[1], acc[2])
            for (bucket_us, model), acc in totals.items()
        ]
    return compacted


def _fetch_open_lane_burn_rows(
    connection,
    capacity: list[dict],
    *,
    now: datetime,
    machine: str,
    skip_payg: bool = False,
    require_known_span: bool = False,
    floor_since: datetime | None = None,
    memo_tag: str = "",
) -> tuple[list[tuple[str, str, datetime]], dict[str, list]]:
    lanes: list[tuple[str, str, datetime]] = []
    for card in capacity:
        provider_key = card.get("providerKey") or ""
        if _burn_tools(provider_key) is None or (skip_payg and card.get("isPayg")):
            continue
        for row in card.get("rows") or []:
            limit_key = row.get("limitKey") or ""
            if require_known_span and _window_span(limit_key) not in WINDOW_LENGTHS:
                continue
            start = _window_start(limit_key, row.get("resetsAt"))
            if start is not None and start <= now < aggregate._parse(row["resetsAt"]):
                lanes.append((provider_key, limit_key, start))
    if not lanes:
        return [], {}
    since = min(start for *_, start in lanes)
    if floor_since is not None:
        since = min(since, floor_since)
    tools = tuple(sorted({tool for provider_key, *_ in lanes for tool in _burn_tools(provider_key)}))
    cutoff = max(since, now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1))
    since_us = epoch_micros(since)
    cutoff_us = epoch_micros(cutoff)
    raw_cuts = {epoch_micros(start) for *_, start in lanes}
    if floor_since is not None:
        raw_cuts.add(epoch_micros(floor_since))
    cuts = tuple(sorted({c for c in raw_cuts if c < cutoff_us} | {since_us}))
    key = (
        aggregate._connection_identity(connection),
        *( (memo_tag,) if memo_tag else () ),
        machine,
        tools,
        since,
        cutoff,
        cuts,
        _usage_fingerprint(connection, since, cutoff),
    )
    settled = aggregate._memo(
        "hud_burn_rows",
        key,
        lambda: _compact_burn_rows(_burn_rows(connection, tools, since, cutoff, machine), cuts),
    )
    recent = _burn_rows(connection, tools, cutoff, now, machine)
    return lanes, {tool: settled[tool] + recent[tool] for tool in tools}


def lane_usage_pace(connection, capacity: list[dict], *, now: datetime, machine: str = "all") -> dict[tuple[str, str], dict]:
    """Measured token burn inside each open 5h/weekly window, from local usage records.

    This is the Claude-Code-Usage-Monitor data model: burn velocity comes
    from the usage the harnesses actually wrote — never from the quota
    poller — so a held or failing quota lane cannot silence the forecast.
    Settled hours are memoized behind the same row fingerprint window_burn
    uses; only the latest hour is read on each poll.
    """
    lanes, rows_by_tool = _fetch_open_lane_burn_rows(
        connection,
        capacity,
        now=now,
        machine=machine,
        skip_payg=True,
        require_known_span=True,
        memo_tag="pace",
    )
    if not lanes:
        return {}
    hour_ago_us = epoch_micros(now - timedelta(hours=1))
    pace: dict[tuple[str, str], dict] = {}
    for provider_key, limit_key, start in lanes:
        takes = _lane_takes(provider_key, limit_key)
        start_us = epoch_micros(start)
        tokens = recent_tokens = 0
        for tool in _burn_tools(provider_key):
            for when, model, cache_read, new_input, out in rows_by_tool[tool]:
                if not takes(model) or when < start_us:
                    continue
                total = cache_read + new_input + out
                tokens += total
                if when >= hour_ago_us:
                    recent_tokens += total
        elapsed_hours = (now - start).total_seconds() / 3600
        # Last-hour velocity; a younger window falls back to its own average.
        # An idle last hour is zero burn, not the window's historical average,
        # so a quiet window cannot forecast a run-dry it is not heading for.
        if elapsed_hours >= 1:
            rate = float(recent_tokens)
        else:
            rate = tokens / elapsed_hours if elapsed_hours > 0 else 0.0
        pace[(provider_key, limit_key)] = {
            "tokens": tokens, "tokensPerHour": rate, "since": aggregate._iso(start),
        }
    return pace


# A HUD read whose newest successful ingest is older than this is labelled
# stale so the page can alarm instead of trusting held numbers.
DATA_STALE_AFTER_SECONDS = 600


def _last_success_stamp(connection) -> str | None:
    return connection.execute(
        "SELECT MAX(finished_at) FROM ingest_runs WHERE status IN ('success','partial')"
    ).fetchone()[0]


def _ingest_staleness(last_ingest: str | None, now: datetime) -> tuple[int | None, bool]:
    age = None if last_ingest is None else max(0, int((now - aggregate._parse(last_ingest)).total_seconds()))
    return age, age is not None and age > DATA_STALE_AFTER_SECONDS


def _is_antigravity_key(key: str) -> bool:
    text = str(key or "").lower()
    return text == "antigravity" or text.startswith("antigravity-")


def apply_antigravity_hud_quota(capacity: list[dict]) -> list[dict]:
    """HUD capacity with no Antigravity windows when its quota cannot be read.

    The provider cards already replace Antigravity's unavailable windows
    with one plain note (``wealthfront.providers._antigravity_quota_note``);
    the raw HUD capacity handed a standalone HUD the unavailable rows
    instead, so it drew placeholder bars. An Antigravity card with no
    measured row therefore loses its rows here and gains that same note
    as the optional ``quotaNote`` field: a HUD that shows text shows the
    note, one that only draws bars shows no Antigravity windows, and
    older spokes ignore the extra field. A card with any measured row is
    returned untouched, so the real agy windows keep the same labels,
    percentages and resets on every surface. No other provider changes.
    """
    from spend_app.wealthfront.providers import (
        ANTIGRAVITY_TRANSIENT_DETAIL,
        _antigravity_quota_note,
        _clean_window_label,
    )

    cleaned: list[dict] = []
    for card in capacity or []:
        key = str(card.get("providerKey") or "") if isinstance(card, dict) else ""
        if not isinstance(card, dict) or not _is_antigravity_key(key):
            cleaned.append(card)
            continue
        windows = []
        for row in card.get("rows") or []:
            if not isinstance(row, dict):
                continue
            _label, reason = _clean_window_label(
                str(row.get("label") or ""), str(row.get("limitKey") or "")
            )
            pct = row.get("pct")
            windows.append(
                {
                    "remainingPct": (
                        100.0 - float(pct)
                        if isinstance(pct, (int, float)) and not isinstance(pct, bool)
                        else None
                    ),
                    "remainingUsd": row.get("used") if row.get("unit") == "usd" else None,
                    "unavailable": bool(row.get("unavailable"))
                    or row.get("unit") == "unavailable",
                    "unit": row.get("unit"),
                    "reason": reason,
                }
            )
        measured = any(
            (w["remainingPct"] is not None or w["remainingUsd"] is not None)
            and not w["unavailable"]
            and w["unit"] != "unavailable"
            for w in windows
        )
        if measured:
            cleaned.append(card)
            continue
        carried = card.get("quotaNote")
        cleaner = dict(card)
        cleaner["rows"] = []
        cleaner["quotaNote"] = (
            _antigravity_quota_note(key, windows)
            or (carried if isinstance(carried, str) and carried else None)
            or ANTIGRAVITY_TRANSIENT_DETAIL
        )
        cleaned.append(cleaner)
    return cleaned


def live_snapshot(settings, *, now: datetime, machine: str = "all") -> dict:
    with connect_readonly(settings.database_path) as connection:
        machines = list_machines(connection, now=now)
        # Read once: it paces the forecasts and flags an old reading on a tool in use.
        active = active_provider_keys(connection, now)
        capacity = apply_antigravity_hud_quota(
            aggregate._capacity_from_rows(
                aggregate._load_quota_rows(connection, now=now), now=now, month_to_date={},
                in_use=aggregate.providers_in_use(connection, now), active=active,
            )
        )
        usage_pace = lane_usage_pace(connection, capacity, now=now, machine=machine)
        apply_forecasts(capacity, load_pace_samples(connection, now), now=now,
                        active=active, usage_pace=usage_pace)
        apply_balance_runway(capacity, connection, now=now)
        last_ingest = _last_success_stamp(connection)
        activity = aggregate._activity_from_rows(
            aggregate._load_activity_rows(connection, machine), {m["id"]: m["name"] for m in machines}
        )
    last_ingest_age, is_stale = _ingest_staleness(last_ingest, now)
    return {"generatedAt": aggregate._iso(now), "status": "live", "capacity": capacity,
            "activity": activity, "selectedMachine": machine,
            "lastIngestAt": last_ingest, "lastIngestAgeSeconds": last_ingest_age,
            "stale": is_stale}


def recorded_usage(settings, pricing, *, now: datetime, machine: str = "all") -> dict:
    pricing = snapshot_pricing(pricing)
    zone = ZoneInfo(settings.timezone)
    local_now = now.astimezone(zone)
    today_start = datetime.combine(local_now.date(), time.min, zone).astimezone(UTC)
    with connect_readonly(settings.database_path) as connection:
        today = aggregate._tracked_value(connection, pricing, today_start, now, "all", settings.timezone,
                                         cap_date=local_now.date(), machine=machine)
        burn, average = aggregate._seven_day_pace(connection, pricing, now, settings.timezone, machine)
        mix = aggregate.TokenMix()
        # The local day can exceed 24 hours at a DST transition. Keep the
        # cache statistic's rolling day and the repository calendar day apart.
        recent_start = now - timedelta(days=1)
        recent = aggregate.usage_projection(connection, pricing, min(today_start, recent_start), now, machine=machine)
        for event in recent:
            if event["when"] < recent_start:
                continue
            mix.add_event(event)
        repos = repo_breakdown([event for event in recent if event["when"] >= today_start])
        last_import = _last_success_stamp(connection)
        capacity = apply_antigravity_hud_quota(
            aggregate._capacity_from_rows(
                aggregate._load_quota_rows(connection, now=now), now=now, month_to_date={}
            )
        )
        window_tokens = window_burn(connection, capacity, now=now, today_start=today_start, machine=machine)
    last_import_age, is_stale = _ingest_staleness(last_import, now)
    return {"generatedAt": aggregate._iso(now), "historyUpdatedAt": last_import,
            "lastIngestAt": last_import, "lastIngestAgeSeconds": last_import_age,
            "stale": is_stale,
            "navigation": {"burnRatePerDay": float(burn) if burn is not None else None,
                           "todayUsd": float(today.usage_value) if today.records and today.usage_value is not None else None,
                           "todayTokens": int(today.tokens) if today.records else 0,
                           # Tokens counted above with no published price: the
                           # value is then a floor and the HUD says so.
                           "todayUnpricedTokens": int(today.unpriced_tokens) if today.records else 0,
                           "todayUnpricedModels": sorted(today.unpriced_models) if today.records else [],
                           "tokensAvgPerDay": average, "todayComplete": today.complete if today.records else False},
            "totals": {"cacheReusePct": aggregate._cache_reuse(mix)},
            "windowTokens": window_tokens,
            "repos": repos}


def week_card(settings, pricing, *, now: datetime, machine: str = "all") -> dict:
    """The last seven days, for the shareable card: value, plans, tokens and top tools.

    Totals and tool names only; repository names stay off a card meant for sharing.
    """
    pricing = snapshot_pricing(pricing)
    start = now - timedelta(days=7)
    with connect_readonly(settings.database_path) as connection:
        parts = aggregate._tracked_value(connection, pricing, start, now, "all", settings.timezone, machine=machine)
        events = aggregate.usage_projection(connection, pricing, start, now, machine=machine)
    mix = aggregate.TokenMix()
    for event in events:
        mix.add_event(event)
    by_tool: dict[str, Decimal] = defaultdict(Decimal)
    for event in events:
        if event.get("spend") is not None:
            by_tool[event["tool_key"]] += event["spend"]
    total = sum(by_tool.values(), Decimal(0))
    tools = sorted(by_tool.items(), key=lambda item: item[1], reverse=True)[:4]
    return {
        "from": aggregate._iso(start), "to": aggregate._iso(now), "days": 7,
        "usd": aggregate._money(parts.usage_value),
        "complete": parts.complete,
        "planUsd": float(parts.subscriptions) if parts.subscriptions else None,
        "tokens": int(parts.tokens), "sessions": parts.sessions,
        "cacheReusePct": aggregate._cache_reuse(mix),
        "tools": [{"name": aggregate.tool_name(key), "usd": float(value),
                   "sharePct": float(value / total * 100) if total else None} for key, value in tools if value > 0],
    }


def repo_breakdown(enriched: list[dict], *, limit: int = 5) -> dict:
    """Today's API-rate value and tokens by repository (the session's project).

    The top ``limit`` repositories are listed; the rest, and usage with no
    known project, are summed as ``other``.
    """
    totals: dict[str | None, list] = {}
    valued_projects: set[str | None] = set()
    for event in enriched:
        project = event.get("project") or None
        row = totals.setdefault(project, [Decimal(0), 0])
        if event.get("spend") is not None:
            row[0] += event["spend"]
            valued_projects.add(project)
        row[1] += aggregate._measured(event)
    total = sum((value for value, _tokens in totals.values()), Decimal(0))
    ranked = sorted(((name, row) for name, row in totals.items() if name), key=lambda item: (item[1][0], item[1][1]),
                    reverse=True)
    rest = ranked[limit:] + ([(None, totals[None])] if None in totals else [])
    other_value = sum((row[0] for _name, row in rest), Decimal(0))
    return {
        "period": "today",
        "totalUsd": float(total) if valued_projects or not enriched else None,
        "rows": [{"project": name, "usd": float(value) if name in valued_projects else None, "tokens": tokens,
                  "sharePct": float(value / total * 100) if total and name in valued_projects else None}
                 for name, (value, tokens) in ranked[:limit]],
        "other": {"usd": float(other_value) if any(name in valued_projects for name, _row in rest) else None,
                  "tokens": sum(row[1] for _name, row in rest)} if rest else None,
    }


def _window_span(limit_key: str) -> str:
    """Span suffix for a limit key, treating model-scoped ``weekly-<model>`` as ``weekly``."""
    if limit_key.startswith("weekly-"):
        return "weekly"
    return limit_key.rsplit("-", 1)[-1]


def _window_start(limit_key: str, resets_at: str | None) -> datetime | None:
    """Start of the quota window that ends at ``resets_at``."""
    if not resets_at:
        return None
    try:
        reset = aggregate._parse(resets_at)
    except ValueError:
        return None
    span = _window_span(limit_key)
    if span == "monthly":
        year, month = (reset.year - 1, 12) if reset.month == 1 else (reset.year, reset.month - 1)
        return reset.replace(year=year, month=month, day=min(reset.day, calendar.monthrange(year, month)[1]))
    length = WINDOW_LENGTHS.get(span)
    return reset - length if length else None


def _lane_takes(provider_key: str, limit_key: str):
    """Antigravity and scoped Claude weekly pools meter subsets of models."""
    if provider_key == "antigravity" and limit_key.startswith("gemini-"):
        return lambda model: "gemini" in model
    if provider_key == "antigravity" and limit_key.startswith("3p-"):
        return lambda model: "gemini" not in model
    if (provider_key == "claude-code" or provider_key.startswith("claude-code-")) and limit_key.startswith("weekly-"):
        scope = limit_key[len("weekly-"):].lower()
        return lambda model, s=scope: s in model.lower()
    return lambda _model: True


def _pretty_slug(slug: str) -> str:
    """"deepseek-v4.1-flash" -> "DeepSeek V4.1 Flash"."""
    words = []
    for word in slug.replace("_", "-").split("-"):
        if not word:
            continue
        if word.lower() in MODEL_WORDS:
            words.append(MODEL_WORDS[word.lower()])
        elif word[0].isdigit() or (word[0] in "vV" and word[1:2].isdigit()):
            words.append(word.upper())
        else:
            words.append(word.capitalize())
    return " ".join(words)


def _model_name(provider_key: str, model_key: str) -> str:
    model_key = aggregate.reporting_model_key(model_key)
    name = aggregate.display_model(model_key)
    slug = model_key.split(":", 1)[-1]
    # display_model upper- or title-cases an uncurated slug; tidy it, keep the client ("OpenCode Go").
    generic = next((form for form in (slug.replace("-", " ").upper(), slug.replace("-", " ").title())
                    if name.endswith(form)), None)
    if model_key not in aggregate.MODEL_NAMES and (name == model_key or generic):
        client = "" if name == model_key else name[: -len(generic)].strip()
        name = " ".join(filter(None, [client, _pretty_slug(slug)]))
    base = next((key for key in ("claude-code", "opencode-go") if provider_key.startswith(key + "-")), provider_key)
    prefix = MODEL_PREFIXES.get(provider_key) or MODEL_PREFIXES.get(base)
    return name[len(prefix):] if prefix and name.startswith(prefix) and len(name) > len(prefix) else name


def window_burn(connection, capacity: list[dict], *, now: datetime, today_start: datetime,
                machine: str = "all") -> dict:
    """Measured tokens inside each open quota window, by plan and limit.

    Weekly lanes also carry today's tokens since local midnight by model.
    """
    lanes, rows_by_tool = _fetch_open_lane_burn_rows(
        connection,
        capacity,
        now=now,
        machine=machine,
        floor_since=today_start,
    )
    if not lanes:
        return {}
    return _burn_lanes(lanes, rows_by_tool, today_start)


def _usage_fingerprint(connection, start: datetime, end: datetime) -> tuple:
    """Identity of the rows in ``[start, end)``.

    When ``usage_cache_revisions`` triggers are active (all current databases),
    every insert, update, and delete on ``usage_events`` and
    ``unpriced_usage_events`` increments the affected hour bucket(s), avoiding
    a ~200 MB table-page scan on every cached HUD read.
    """
    if has_usage_cache_revisions(connection):
        return ("rev", usage_cache_revision(connection, start, end))
    bounds = (epoch_micros(start), epoch_micros(end))
    usage = connection.execute(
        "SELECT COUNT(*), MAX(id), MAX(ingested_at), SUM(input_tokens), "
        "SUM(cached_input_tokens), SUM(cache_write_tokens), SUM(output_tokens) "
        "FROM usage_events "
        "WHERE occurred_epoch_us IS NOT NULL AND occurred_epoch_us >= ? AND occurred_epoch_us < ?",
        bounds,
    ).fetchone()
    unpriced = connection.execute(
        "SELECT COUNT(*), MAX(id), MAX(ingested_at), SUM(input_tokens), "
        "SUM(cached_input_tokens), SUM(cache_write_tokens), SUM(output_tokens) "
        "FROM unpriced_usage_events "
        "WHERE occurred_epoch_us IS NOT NULL AND occurred_epoch_us >= ? AND occurred_epoch_us < ?",
        bounds,
    ).fetchone()
    return tuple(usage), tuple(unpriced), usage_cache_revision(connection, start, end)


def _burn_rows(connection, tools, start: datetime, end: datetime, machine: str) -> dict[str, list[tuple]]:
    """(epoch_us, model, cache reads, fresh input + cache writes, output) per tool."""
    rows: dict[str, list[tuple]] = {}
    start_us = epoch_micros(start)
    end_us = epoch_micros(end)
    if start_us >= end_us or not tools:
        return {tool: [] for tool in tools}
    cursor_sources = tuple(aggregate._CURSOR_EVENT_SOURCE_SET)
    cursor_marks = ",".join("?" for _ in cursor_sources)
    has_reconcilable = (
        connection.execute(
            "SELECT 1 FROM usage_events "
            "WHERE occurred_epoch_us IS NOT NULL AND occurred_epoch_us >= ? AND occurred_epoch_us < ? "
            f"AND (organization_scope IS NOT NULL OR source IN ({cursor_marks})) LIMIT 1",
            (start_us, end_us, *cursor_sources),
        ).fetchone()
        is not None
    )
    if has_reconcilable:
        for tool in tools:
            events = [*aggregate._load_events(connection, start, end, tool, machine),
                      *aggregate._load_unpriced_events(connection, start, end, tool, machine)]
            rows[tool] = [
                (int(event["occurred_epoch_us"]), str(event.get("model_key") or "unknown"),
                 int(event.get("cached_input_tokens") or 0),
                 aggregate._fresh(event) + int(event.get("cache_write_tokens") or 0),
                 int(event.get("output_tokens") or 0))
                for event in events
                if event.get("source") not in ORGANIZATION_SOURCES
            ]
        return rows
    # Fast column-projected single-range path: one idx_usage_events_epoch scan
    # partitioned by tool_key in Python instead of N per-tool queries that let
    # SQLite choose idx_usage_events_tool_model and scan full tool history.
    tool_set = set(tools)
    rows = {tool: [] for tool in tools}
    org_sources = ORGANIZATION_SOURCES
    filter_machine = machine != "all"
    row_machine = aggregate.row_machine_id
    for sql in (
        "SELECT tool_key, occurred_epoch_us, model_key, input_tokens, cached_input_tokens, "
        "cache_write_tokens, output_tokens, raw_id, source FROM usage_events "
        "WHERE occurred_epoch_us IS NOT NULL AND occurred_epoch_us >= ? AND occurred_epoch_us < ?",
        "SELECT tool_key, occurred_epoch_us, model_key, input_tokens, cached_input_tokens, "
        "cache_write_tokens, output_tokens, raw_id, source FROM unpriced_usage_events AS staged "
        "WHERE occurred_epoch_us IS NOT NULL AND occurred_epoch_us >= ? AND occurred_epoch_us < ? "
        "AND NOT EXISTS (SELECT 1 FROM usage_events AS priced WHERE priced.raw_id = staged.raw_id)",
    ):
        cur = connection.cursor()
        cur.row_factory = None
        cur.execute(sql, (start_us, end_us))
        for tool_key, when_us, model_key, inp, cached, cache_write, out, raw_id, source in cur:
            if tool_key not in tool_set or source in org_sources:
                continue
            if filter_machine and row_machine(raw_id) != machine:
                continue
            cached_int = int(cached or 0)
            fresh = max(int(inp or 0) - cached_int, 0)
            rows[tool_key].append(
                (
                    int(when_us),
                    str(model_key or "unknown"),
                    cached_int,
                    fresh + int(cache_write or 0),
                    int(out or 0),
                )
            )
        cur.close()
    return rows


def _burn_lanes(lanes, rows: dict[str, list[tuple]], today_start: datetime) -> dict:
    today_us = epoch_micros(today_start)
    result: dict[str, dict] = {}
    for provider_key, limit_key, start in lanes:
        takes = _lane_takes(provider_key, limit_key)
        start_us = epoch_micros(start)
        cached = fresh = output = 0
        today_by_model: dict[str, int] = defaultdict(int)
        for tool in _burn_tools(provider_key):
            for when, model, cache_read, new_input, out in rows[tool]:
                if not takes(model):
                    continue
                if when >= start_us:
                    cached += cache_read
                    fresh += new_input
                    output += out
                if when >= today_us:
                    today_by_model[model] += cache_read + new_input + out
        lane = {"since": aggregate._iso(start), "tokens": cached + fresh + output,
                "input": fresh, "cached": cached, "output": output}
        if limit_key.rsplit("-", 1)[-1] == "weekly":
            named: dict[str, int] = defaultdict(int)
            for model, tokens in today_by_model.items():
                named[_model_name(provider_key, model)] += tokens
            models = sorted(((name, tokens) for name, tokens in named.items() if tokens > 0),
                            key=lambda item: (-item[1], item[0]))
            lane["today"] = {"tokens": sum(tokens for _, tokens in models),
                             "models": [{"name": name, "tokens": tokens} for name, tokens in models]}
        result.setdefault(provider_key, {})[limit_key] = lane
    return result
