"""Selecting a tool narrows a card to that tool and changes nothing else about it.

Regression cover for three findings of the 0.6.20 audit:

- G8-extra-1: with a tool selected, the Today headline showed the last 24 hours
  under the title Today, so one tool could show more than every tool together.
- T3-1: with a tool selected, Waste counted every other paid plan as unused and
  the pay-as-you-go capacity cards lost their month-to-date figure.
- T8b-2: with a tool selected on Today, 7 days, Month or All, the Burn rate and
  plan cells kept the all-tools figures.

The server tests call the aggregation on a temporary database. The page tests
run the page's own JavaScript under Node, through the harness in
``test_page_math``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spend_app import aggregate
from spend_app.db import (
    UnpricedUsageEvent,
    UsageEvent,
    connect,
    initialize,
    upsert_unpriced_event,
    upsert_usage_event,
)
from spend_app.native_usage import usage_report
from spend_app.plan_service import create_plan
from spend_app.pricing import PricingEngine
from tests_spend.test_api import make_settings
from tests_spend.test_page_math import run_page

ROOT = Path(__file__).resolve().parents[1]
NEW_YORK = "America/New_York"


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _use(
    connection,
    pricing: PricingEngine,
    raw_id: str,
    tool: str,
    model: str,
    when: datetime,
    tokens_in: int,
    tokens_out: int,
) -> float:
    """Store one priced call and return what it is worth."""
    cost = float(
        pricing.compute(
            model_key=model,
            occurred_at=when,
            input_tokens=tokens_in,
            cached_input_tokens=0,
            cache_write_tokens=0,
            output_tokens=tokens_out,
        )
    )
    upsert_usage_event(
        connection,
        UsageEvent(
            source=f"{tool}_local",
            tool_key=tool,
            model_key=model,
            occurred_at=_stamp(when),
            session_id=raw_id,
            project=None,
            input_tokens=tokens_in,
            cached_input_tokens=0,
            cache_write_tokens=0,
            cache_write_1h_tokens=0,
            output_tokens=tokens_out,
            reasoning_tokens=None,
            cost_usd=None,
            computed_cost_usd=cost,
            raw_id=raw_id,
            ingested_at=_stamp(when),
            is_exact=True,
        ),
    )
    return cost


def _meter(provider: str, limit: str, now: datetime, **values) -> dict:
    """A limit reading at 30% used, or the fields given instead."""
    return {
        "provider_key": provider,
        "limit_key": limit,
        "label": f"{provider} {limit}",
        "unit": "pct",
        "used": 30.0,
        "allowance": 100.0,
        "pct": 30.0,
        "is_payg": 0,
        "source": "synthetic",
        "polled_at": _stamp(now),
        "resets_at": _stamp(now + timedelta(days=3)),
        **values,
    }


def _summary(database: Path, pricing, window: str, tool: str, now: datetime, **more):
    return aggregate.aggregate_summary(
        database_path=database,
        pricing=pricing,
        window_key=window,
        tool=tool,
        cache_threshold=0.75,
        now=now,
        **{"timezone": "UTC", "quotas": [], "activity": [], **more},
    )


# ---- T3-1: Waste and capacity are account figures -----------------------------------


def _two_plans_both_in_use(tmp_path):
    """Two $200 plans, each with usage this month and its meters at 30%."""
    database = tmp_path / "two-plans.db"
    initialize(database)
    pricing = PricingEngine.load(ROOT / "pricing")
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    when = datetime(2026, 12, 5, 12, tzinfo=UTC)
    with connect(database) as connection:
        for name, tool in (("Claude Max", "claude-code"), ("ChatGPT Pro", "codex")):
            create_plan(
                connection,
                {
                    "name": name,
                    "tool_key": tool,
                    "amount_usd": "200",
                    "cadence": "monthly",
                    "start_date": "2026-12-01",
                    "end_date": None,
                },
            )
        worth = {
            "claude-code": _use(
                connection,
                pricing,
                "claude-month",
                "claude-code",
                "claude-sonnet-5-5",
                when,
                60_000_000,
                12_000_000,
            ),
            "codex": _use(
                connection,
                pricing,
                "codex-month",
                "codex",
                "gpt-5.6-sol",
                when,
                20_000_000,
                4_000_000,
            ),
        }
    quotas = [
        _meter("claude-code", "5h", now),
        _meter("claude-code", "weekly", now),
        _meter("codex", "weekly", now),
    ]
    return database, pricing, now, worth, quotas


def test_waste_is_the_same_whichever_tool_is_selected(tmp_path):
    database, pricing, now, worth, quotas = _two_plans_both_in_use(tmp_path)
    assert worth == {"claude-code": 240.0, "codex": 280.0}

    by_tool = {
        tool: _summary(database, pricing, "30d", tool, now, quotas=quotas)
        for tool in ("all", "codex", "claude-code")
    }

    waste = by_tool["all"]["waste"]
    assert waste["perDay"] == 6.45
    assert [item["key"] for item in waste["items"]] == ["cache_gap"]
    # Before the fix: 10.27 with "Claude Max ... $0.00 of reference usage this
    # month" under the Codex filter, and 9.52 naming ChatGPT Pro under the other.
    assert by_tool["codex"]["waste"] == waste
    assert by_tool["claude-code"]["waste"] == waste


def test_the_tool_filter_still_narrows_the_cards_that_belong_to_the_tool(tmp_path):
    database, pricing, now, _worth, quotas = _two_plans_both_in_use(tmp_path)

    everything = _summary(database, pricing, "30d", "all", now, quotas=quotas)
    codex = _summary(database, pricing, "30d", "codex", now, quotas=quotas)

    assert [tool["key"] for tool in codex["tools"]] == ["codex"]
    assert [model["toolKey"] for model in codex["models"]] == ["codex"]
    assert codex["totals"]["trackedValue"] == 280.0
    # "Plans against value" compares the selected tool with its own plan.
    assert codex["projected"]["value"] == 280.0
    assert everything["projected"]["value"] == 520.0
    assert codex["projected"]["planCost"] == pytest.approx(
        everything["projected"]["planCost"] / 2
    )


def test_pay_as_you_go_card_keeps_its_month_to_date_under_another_tool(tmp_path):
    database, pricing, now, _worth, quotas = _two_plans_both_in_use(tmp_path)
    with connect(database) as connection:
        metered = _use(
            connection,
            pricing,
            "openrouter-month",
            "openrouter",
            "openrouter:glm-5.3-flash",
            datetime(2026, 12, 6, 12, tzinfo=UTC),
            10_000_000,
            2_000_000,
        )
    assert metered == 2.5
    balance = _meter(
        "openrouter",
        "balance",
        now,
        unit="usd",
        used=12.5,
        allowance=None,
        pct=None,
        is_payg=1,
        resets_at=None,
    )

    month_to_date = {}
    for tool in ("all", "openrouter", "codex", "claude-code"):
        summary = _summary(
            database, pricing, "1w", tool, now, quotas=[*quotas, balance]
        )
        card = next(c for c in summary["capacity"] if c["providerKey"] == "openrouter")
        assert card["isPayg"] is True
        month_to_date[tool] = card["monthToDateUsd"]

    # Before the fix the last two were None: the figure vanished with the filter.
    assert month_to_date == {
        "all": 2.5,
        "openrouter": 2.5,
        "codex": 2.5,
        "claude-code": 2.5,
    }


# ---- G8-extra-1: Today under a tool filter starts at local midnight -----------------


def _codex_last_night_and_this_morning(tmp_path):
    """09:00 in New York: $28.00 of Codex at 20:00 yesterday, $0.80 at 08:00 today."""
    settings = make_settings(tmp_path / "today.db")
    assert settings.timezone == NEW_YORK
    initialize(settings.database_path)
    pricing = PricingEngine.load(ROOT / "pricing")
    now = datetime(2026, 12, 7, 14, tzinfo=UTC)
    with connect(settings.database_path) as connection:
        last_night = _use(
            connection,
            pricing,
            "codex-last-night",
            "codex",
            "gpt-5.6-sol",
            datetime(2026, 12, 7, 1, tzinfo=UTC),
            2_000_000,
            400_000,
        )
        this_morning = _use(
            connection,
            pricing,
            "codex-this-morning",
            "codex",
            "gpt-5.6-sol",
            datetime(2026, 12, 7, 13, tzinfo=UTC),
            100_000,
            20_000,
        )
    assert (last_night, this_morning) == (28.0, 0.8)
    return settings, pricing, now


def test_tool_filtered_1d_summary_carries_that_tool_since_local_midnight(tmp_path):
    settings, pricing, now = _codex_last_night_and_this_morning(tmp_path)
    database = settings.database_path

    report = usage_report(settings, pricing, now=now, period="today")
    codex = _summary(database, pricing, "1d", "codex", now, timezone=NEW_YORK)

    # What 1d means has not changed: the last 24 hours.
    assert codex["window"]["from"] == "2026-12-06T14:00:00Z"
    assert codex["totals"]["trackedValue"] == 28.8
    # The headline's figures cover the span of the unfiltered Today headline.
    today = codex["today"]
    assert today["window"] == {
        "key": "today",
        "label": "Today",
        "from": report["activeFrom"],
        "to": "2026-12-07T14:00:00Z",
        "buckets": 10,
    }
    assert report["activeFrom"] == "2026-12-07T05:00:00Z"
    assert today["totals"] == {
        "trackedValue": 0.8,
        "knownValue": 0.8,
        "tokens": 120_000,
        "records": 1,
        "cacheReusePct": 0.0,
    }
    assert today["totals"]["trackedValue"] <= report["total"]["valueUsd"] == 0.8
    # One bar per started hour since midnight: ten bars of 54 minutes, and the
    # 08:00 call falls in the ninth (07:12 to 08:06).
    assert [bar["label"] for bar in today["series"]][:2] == ["00:00", "00:54"]
    assert [bar["bucketUsd"] for bar in today["series"]] == [0.0] * 8 + [0.8, 0.0]
    assert [bar["total"] for bar in today["series"]] == [0.0] * 8 + [120_000.0, 0.0]
    assert all(bar["bucketUsdComplete"] for bar in today["series"])


def test_only_a_tool_filtered_1d_summary_carries_the_since_midnight_block(tmp_path):
    settings, pricing, now = _codex_last_night_and_this_morning(tmp_path)
    database = settings.database_path

    carried = {
        (window, tool): "today"
        in _summary(database, pricing, window, tool, now, timezone=NEW_YORK)
        for window in ("1d", "12h", "1w", "mtd")
        for tool in ("all", "codex")
    }

    assert [key for key, present in carried.items() if present] == [("1d", "codex")]


def test_since_midnight_block_keeps_a_tool_with_no_usage_today_at_zero_records(
    tmp_path,
):
    settings, pricing, now = _codex_last_night_and_this_morning(tmp_path)

    idle = _summary(
        settings.database_path, pricing, "1d", "claude-code", now, timezone=NEW_YORK
    )["today"]

    assert idle["totals"]["records"] == 0 and idle["totals"]["tokens"] == 0
    assert idle["totals"]["knownValue"] is None
    assert idle["totals"]["cacheReusePct"] is None


def test_since_midnight_block_does_not_price_usage_that_has_no_price(tmp_path):
    settings, pricing, now = _codex_last_night_and_this_morning(tmp_path)
    with connect(settings.database_path) as connection:
        upsert_unpriced_event(
            connection,
            UnpricedUsageEvent(
                source="codex_local",
                tool_key="codex",
                model_key="synthetic-model-without-a-price",
                occurred_at="2026-12-07T13:03:00Z",
                session_id=None,
                project=None,
                input_tokens=5_000,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=0,
                reasoning_tokens=0,
                unclassified_tokens=0,
                telemetry_complete=True,
                cost_usd=None,
                raw_id="codex-unpriced-this-morning",
                ingested_at="2026-12-07T13:03:00Z",
            ),
        )

    today = _summary(
        settings.database_path, pricing, "1d", "codex", now, timezone=NEW_YORK
    )["today"]

    # A known subtotal, never a complete total and never a measured zero.
    assert today["totals"]["trackedValue"] is None
    assert today["totals"]["knownValue"] == 0.8
    assert today["totals"]["tokens"] == 125_000 and today["totals"]["records"] == 2
    # 08:03 is in the same bar as the priced 08:00 call.
    shared_bar = today["series"][8]
    assert shared_bar["bucketUsd"] == 0.8 and shared_bar["bucketUsdComplete"] is False


def test_since_midnight_block_covers_all_25_hours_of_the_day_the_clocks_go_back(
    tmp_path,
):
    # 1 November 2026 in New York is 25 hours long. At 23:30 its midnight is 24.5
    # hours ago, half an hour before the 1d window begins.
    settings = make_settings(tmp_path / "clocks-back.db")
    initialize(settings.database_path)
    pricing = PricingEngine.load(ROOT / "pricing")
    now = datetime(2026, 11, 2, 4, 30, tzinfo=UTC)
    with connect(settings.database_path) as connection:
        just_after_midnight = _use(
            connection,
            pricing,
            "codex-0010",
            "codex",
            "gpt-5.6-sol",
            datetime(2026, 11, 1, 4, 10, tzinfo=UTC),
            100_000,
            20_000,
        )
        afternoon = _use(
            connection,
            pricing,
            "codex-1500",
            "codex",
            "gpt-5.6-sol",
            datetime(2026, 11, 1, 20, tzinfo=UTC),
            200_000,
            40_000,
        )

    report = usage_report(settings, pricing, now=now, period="today")
    codex = _summary(
        settings.database_path, pricing, "1d", "codex", now, timezone=NEW_YORK
    )

    assert codex["window"]["from"] == "2026-11-01T04:30:00Z"
    assert codex["totals"]["records"] == 1
    today = codex["today"]
    assert today["window"]["from"] == report["activeFrom"] == "2026-11-01T04:00:00Z"
    assert today["window"]["buckets"] == len(today["series"]) == 24
    assert today["totals"]["records"] == 2
    assert today["totals"]["trackedValue"] == pytest.approx(
        just_after_midnight + afternoon
    )
    assert today["totals"]["trackedValue"] == pytest.approx(report["total"]["valueUsd"])


# ---- The page: the headline, Burn rate and plan cells under a tool filter -----------

HERO = """
const text = id => document.getElementById(id).textContent;
const out = {};
for (const row of fixture.rows) {
  state.period = row.period;
  state.analyticsWindow = h9WindowForPeriod(row.period);
  state.machine = row.machine || "all";
  state.h9KnownTools = [{ key: "codex", name: "Codex" }];
  state.report = fixture.report;
  // What renderReport paints first: every tool.
  state.tool = "all";
  paintHeroText(fixture.report, false);
  paintSummary(fixture.report);
  state.tool = row.tool;
  state.h9Summary = row.summary || null;
  state.h9SummaryScope = row.summary ? h9ScopeKey() : null;
  h9SyncHeroFromFilter(false);
  const shown = filteredHeroSummary();
  out[row.name] = {
    title: text("heroTitle"),
    value: text("heroValue"),
    tokens: text("heroTokens") + " " + text("heroTokensContext"),
    cache: text("metricCache"),
    rate: text("metricRate") + " " + text("metricRateNote"),
    plans: text("metricPlans") + " " + text("metricPlansNote"),
    timeline: shown ? filteredHeroSeries(shown).map(point => point.cumulativeUsd) : null,
  };
}
return out;
"""

# Every tool, since midnight: what the usage report sends at 09:00.
ALL_TOOLS_TODAY = {
    "scope": "all-computers",
    "total": {"events": 4, "tokens": 900_000, "valueUsd": 2.3, "complete": True},
    "rate": {"perHourUsd": 2.3 / 9, "perDayUsd": 2.3 / 9 * 24, "spanHours": 9.0},
    "plans": {"accruedUsd": 1.2, "multiple": 1.9, "basis": "ratio"},
    "tools": [
        {"key": "codex", "name": "Codex", "input": 60, "cached": 40, "writes": 0},
        {
            "key": "claude-code",
            "name": "Claude",
            "input": 20,
            "cached": 80,
            "writes": 0,
        },
    ],
    "machines": [],
}


def _totals(value: float, tokens: int, cache: float, records: int = 2) -> dict:
    return {
        "records": records,
        "trackedValue": value,
        "knownValue": value,
        "tokens": tokens,
        "cacheReusePct": cache,
    }


def _bars(*values: float) -> list[dict]:
    return [
        {"label": f"bar {index}", "total": 1000.0, "bucketUsd": value}
        for index, value in enumerate(values)
    ]


def _window_summary(key: str, start: str, end: str, value: float) -> dict:
    return {
        "window": {"key": key, "from": start, "to": end},
        "totals": _totals(value, 2_520_000, 55.0),
        "series": _bars(value),
        "subscriptions": [],
        "tools": [],
        "displayTimezone": NEW_YORK,
    }


# Codex over the last 24 hours, as a 1d summary has always been.
CODEX_1D = _window_summary("1d", "2026-12-06T14:00:00Z", "2026-12-07T14:00:00Z", 28.8)
CODEX_1D["series"] = _bars(28.0, 0.8)
# What a 0.6.21 hub adds to it: Codex since local midnight.
CODEX_SINCE_MIDNIGHT = {
    "window": {
        "key": "today",
        "from": "2026-12-07T05:00:00Z",
        "to": "2026-12-07T14:00:00Z",
    },
    "totals": _totals(0.8, 120_000, 40.0, records=1),
    "series": _bars(0.0, 0.8),
}


def _hero(tmp_path, rows: list[dict], report: dict = ALL_TOOLS_TODAY) -> dict:
    return run_page(
        tmp_path,
        HERO,
        fixture={"report": report, "rows": rows},
        api=("fetch_analytics_summary",),
    )


def test_today_headline_filtered_to_a_tool_reads_since_midnight(tmp_path):
    out = _hero(
        tmp_path,
        [
            {"name": "every tool", "period": "today", "tool": "all"},
            {
                "name": "codex",
                "period": "today",
                "tool": "codex",
                "summary": {**CODEX_1D, "today": CODEX_SINCE_MIDNIGHT},
            },
        ],
    )

    assert out["every tool"] == {
        "title": "Today",
        "value": "$2.30",
        "tokens": "900.0K tokens across 2 providers",
        "cache": "60%",
        "rate": "$0.26 per hour",
        "plans": "1.9× of plan cost",
        "timeline": None,
    }
    # Before the fix: "Today", "$28.80", against $2.30 for every tool together.
    assert out["codex"] == {
        "title": "Today",
        "value": "$0.80",
        "tokens": "120.0K tokens filtered to Codex",
        "cache": "40%",
        # $0.80 over the nine hours since midnight; plans are an all-tools figure.
        "rate": "$0.09 per hour",
        "plans": "— all tools",
        "timeline": [0, 0.8],
    }


def test_today_headline_from_a_hub_without_the_block_is_titled_last_24_hours(
    tmp_path,
):
    # A hub older than 0.6.21 sends the 1d summary alone. Its figures are the
    # last 24 hours, so the page says so instead of calling them Today.
    out = _hero(
        tmp_path,
        [{"name": "codex", "period": "today", "tool": "codex", "summary": CODEX_1D}],
    )

    assert out["codex"] == {
        "title": "Last 24 hours",
        "value": "$28.80",
        "tokens": "2.5M tokens filtered to Codex",
        "cache": "55%",
        "rate": "$1.20 per hour",
        "plans": "— all tools",
        "timeline": [28, 28.8],
    }


def test_rate_and_plan_cells_follow_the_tool_on_every_main_range(tmp_path):
    week = _window_summary("1w", "2026-11-30T14:00:00Z", "2026-12-07T14:00:00Z", 35.0)
    month = _window_summary("mtd", "2026-12-01T05:00:00Z", "2026-12-07T14:00:00Z", 30.6)
    ever = _window_summary("all", "2026-06-07T14:00:00Z", "2026-12-07T14:00:00Z", 366.0)
    out = _hero(
        tmp_path,
        [
            {"name": "7 days", "period": "week", "tool": "codex", "summary": week},
            {"name": "month", "period": "month", "tool": "codex", "summary": month},
            {"name": "all", "period": "all", "tool": "codex", "summary": ever},
            {
                "name": "one computer",
                "period": "week",
                "tool": "codex",
                "machine": "laptop",
                "summary": week,
            },
            {"name": "still loading", "period": "week", "tool": "codex"},
        ],
    )

    shown = {
        name: [row["title"], row["value"], row["rate"], row["plans"]]
        for name, row in out.items()
    }
    # Before the fix every row kept "$0.26 per hour" or "$6.13 per day" and
    # "1.9× of plan cost": the figures for all tools.
    assert shown == {
        "7 days": ["Last 7 days", "$35.00", "$5.00 per day", "— all tools"],
        "month": ["This month", "$30.60", "$4.80 per day", "— all tools"],
        "all": ["All time", "$366.00", "$2.00 per day", "— all tools"],
        "one computer": ["Last 7 days", "$35.00", "$5.00 per day", "— all computers"],
        "still loading": ["Last 7 days", "—", "— per day", "— all tools"],
    }


def test_page_shows_what_the_server_sends_for_the_audit_scenario(tmp_path):
    settings, pricing, now = _codex_last_night_and_this_morning(tmp_path)
    report = usage_report(settings, pricing, now=now, period="today")
    codex = _summary(
        settings.database_path, pricing, "1d", "codex", now, timezone=NEW_YORK
    )
    older_hub = {key: value for key, value in codex.items() if key != "today"}

    out = _hero(
        tmp_path,
        [
            {"name": "every tool", "period": "today", "tool": "all"},
            {"name": "codex", "period": "today", "tool": "codex", "summary": codex},
            {
                "name": "codex, older hub",
                "period": "today",
                "tool": "codex",
                "summary": older_hub,
            },
        ],
        report=report,
    )

    shown = {name: [row["title"], row["value"]] for name, row in out.items()}
    assert shown == {
        "every tool": ["Today", "$0.80"],
        "codex": ["Today", "$0.80"],
        "codex, older hub": ["Last 24 hours", "$28.80"],
    }
    assert out["codex"]["tokens"] == "120.0K tokens filtered to Codex"
    assert out["codex"]["rate"] == "$0.09 per hour"
    assert out["codex"]["timeline"][-1] == 0.8
    assert out["codex, older hub"]["timeline"][-1] == pytest.approx(28.8)
