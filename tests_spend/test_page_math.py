"""Figures the desktop page computes itself: the headline, Burn rate and plan chips.

Regression cover for audit findings T8a-1 (headline of unpriced-only usage),
T8b-1 (rate on the 15m and 30m ranges) and T8a-2 (the per-plan value chip).

Most tests load the real JavaScript partials into a Node ``vm`` context with a
stub DOM: no browser, no network, a fixed clock and locale, and animation
frames that run only when a scenario flushes them. The last three repeat one
case per finding in the built page in headless Chrome.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import UTC, datetime

import pytest

from spend_app import aggregate
from spend_app.db import UsageEvent, connect, initialize, upsert_usage_event
from spend_app.native_usage import usage_report
from spend_app.plan_service import apply_mutation, list_plans
from spend_app.pricing import PricingEngine
from spend_app.ui.build import JS_PARTS, UI_DIR
from tests_spend.test_api import make_settings
from tests_spend.test_h9_desktop_analytics import _build_h9_fixtures, _h9_api_js
from tests_spend.test_wealthfront_ui import (
    FAST,
    browser,
    build_page,
    demo_report,
    needs_chrome,
    probe,
)

NODE = shutil.which("node")

NOW = "2026-12-07T12:00:00Z"

HARNESS_JS = r"""
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const job = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));

function makeElement(id) {
  const classes = new Set();
  const attrs = new Map();
  return {
    id, textContent: "", innerHTML: "", value: "", hidden: false, disabled: false, inert: false,
    isConnected: true, children: [], dataset: {},
    style: { setProperty() {}, removeProperty() {} },
    scrollTop: 0, scrollLeft: 0, clientWidth: 0, clientHeight: 0, offsetWidth: 0, offsetHeight: 0,
    classList: {
      add: (...names) => names.forEach(name => classes.add(name)),
      remove: (...names) => names.forEach(name => classes.delete(name)),
      toggle(name, force) {
        const on = force === undefined ? !classes.has(name) : Boolean(force);
        if (on) classes.add(name); else classes.delete(name);
        return on;
      },
      contains: name => classes.has(name),
    },
    setAttribute: (key, value) => { attrs.set(key, String(value)); },
    getAttribute: key => (attrs.has(key) ? attrs.get(key) : null),
    removeAttribute: key => { attrs.delete(key); },
    hasAttribute: key => attrs.has(key),
    addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true,
    querySelector: () => null, querySelectorAll: () => [],
    closest: () => null, matches: () => false, contains: () => false,
    appendChild: child => child, insertBefore: child => child, removeChild: child => child,
    append() {}, prepend() {}, remove() {}, replaceChildren() {}, insertAdjacentHTML() {},
    focus() {}, blur() {}, click() {}, scrollTo() {}, scrollIntoView() {},
    setPointerCapture() {}, releasePointerCapture() {},
    getBoundingClientRect: () => ({ left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }),
    animate: () => ({ finished: Promise.resolve(), cancel() {} }),
    getContext: () => null,
  };
}

const elements = new Map();
const byId = id => {
  if (!elements.has(id)) elements.set(id, makeElement(id));
  return elements.get(id);
};

const NOW = Date.parse(job.now);
class FixedDate extends Date {
  constructor(...args) { if (args.length) super(...args); else super(NOW); }
  static now() { return NOW; }
}

// Frames never run on their own: a scenario counts them or flushes them.
const frames = new Map();
let nextFrame = 1;
const quiet = (...args) => console.error(...args);
const observer = class { observe() {} unobserve() {} disconnect() {} };

const sandbox = {
  console: { log: quiet, info: quiet, debug: quiet, warn: quiet, error: quiet },
  queueMicrotask,
  Date: FixedDate,
  document: {
    getElementById: byId,
    querySelector: selector => byId("qs:" + selector),
    querySelectorAll: () => [],
    addEventListener() {}, removeEventListener() {},
    createElement: tag => makeElement("created:" + tag),
    createElementNS: (ns, tag) => makeElement("created:" + tag),
    createDocumentFragment: () => makeElement("fragment"),
    documentElement: byId("documentElement"),
    body: byId("body"),
    hidden: false,
    activeElement: null,
    fonts: { ready: Promise.resolve() },
  },
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
  requestAnimationFrame(fn) { const id = nextFrame++; frames.set(id, fn); return id; },
  cancelAnimationFrame(id) { frames.delete(id); },
  pendingFrames: () => frames.size,
  runFrames(timestamp) {
    for (let round = 0; round < 50 && frames.size; round++) {
      const due = [...frames.values()];
      frames.clear();
      due.forEach(fn => fn(timestamp));
    }
  },
  performance: { now: () => 0 },
  navigator: { userAgent: "node", platform: "Win32", clipboard: { writeText: async () => {} } },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  matchMedia: () => ({
    matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  }),
  getComputedStyle: () => ({ getPropertyValue: () => "" }),
  ResizeObserver: observer, IntersectionObserver: observer, MutationObserver: observer,
  CSS: { escape: value => String(value), supports: () => false },
  innerWidth: 440, innerHeight: 640, devicePixelRatio: 1,
  addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true,
  burnrateTheme: {
    onChange() {}, pref: () => "light", apply() {}, get: () => "light", set() {}, resolved: () => "light",
  },
  pywebview: undefined, // set after the partials load, so the page does not boot itself
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
sandbox.self = sandbox;
const context = vm.createContext(sandbox);

// The page formats money in the viewer's locale. Pin it, so the host's does not matter.
vm.runInContext(`(() => {
  const native = Number.prototype.toLocaleString;
  Number.prototype.toLocaleString = function (locales, options) {
    return native.call(this, locales || "en-US", options);
  };
})();`, context);

for (const part of job.parts) {
  vm.runInContext(fs.readFileSync(path.join(job.jsDir, part), "utf8"), context, { filename: part });
}
sandbox.pywebview = { api: Object.fromEntries(job.api.map(name => [name, async () => ({ ok: false })])) };
vm.runInContext("globalThis.fixture = " + JSON.stringify(job.fixture) + ";", context);
const result = vm.runInContext("(function () {\n" + job.scenario + "\n})()", context, { filename: "scenario.js" });
// A scenario that drives an async page call returns a promise; its value is the result.
Promise.resolve(result).then(value => process.stdout.write(JSON.stringify(value === undefined ? null : value)));
"""


def run_page(
    tmp_path, scenario: str, *, fixture: dict | None = None, api: tuple[str, ...] = ()
):
    """Run ``scenario`` (a JavaScript function body) in the page and return what it returns."""
    if NODE is None:
        pytest.skip("node is needed to run the page's JavaScript")
    harness = tmp_path / "page_harness.js"
    harness.write_text(HARNESS_JS, encoding="utf-8")
    job = tmp_path / "page_job.json"
    job.write_text(
        json.dumps(
            {
                "jsDir": str(UI_DIR / "js"),
                "parts": list(JS_PARTS),
                "api": list(api),
                "now": NOW,
                "fixture": fixture or {},
                "scenario": scenario,
            }
        ),
        encoding="utf-8",
    )
    result = subprocess.run(
        [NODE, str(harness), str(job)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def chips(html: str) -> list[str]:
    """Text of every plan value chip in a piece of rendered page HTML."""
    return re.findall(r'<span class="plan-roi-badge[^"]*">([^<]*)</span>', html)


# ---- T8a-1: the headline of a period whose usage has no price ----------------------


def _report(total: dict, **extra) -> dict:
    return {
        "scope": "all-computers",
        "total": total,
        "tools": [],
        "machines": [],
        **extra,
    }


UNPRICED_ONLY = _report(
    {"events": 5, "tokens": 1_200_000, "valueUsd": None, "complete": False}
)

HERO_UNPRICED = """
const shown = () => document.getElementById("heroValue").textContent;
const out = {};
state.displayedUsd = 0;                    // first paint after start-up
paintHeroText(fixture.report, true);       // the animated path renderReport takes
out.firstPaint = shown();
state.displayedUsd = 12.34;                // arriving from a priced period: the counter would run
paintHeroText(fixture.report, true);
out.afterPricedPeriod = shown();
out.framesQueued = pendingFrames();
runFrames(10000);                          // let any count animation finish
out.afterAnimation = shown();
out.countsFrom = state.displayedUsd;
out.subtotalPillShown = document.getElementById("subtotalPill").style.display === "";
paintHeroText(fixture.report, false);      // the non-animated path
out.plainPath = shown();
return out;
"""


def test_unpriced_only_usage_never_shows_a_zero_dollar_headline(tmp_path):
    out = run_page(tmp_path, HERO_UNPRICED, fixture={"report": UNPRICED_ONLY})

    assert out == {
        "firstPaint": "Unpriced",
        "afterPricedPeriod": "Unpriced",
        "framesQueued": 0,
        "afterAnimation": "Unpriced",
        "countsFrom": 0,
        "subtotalPillShown": True,
        "plainPath": "Unpriced",
    }


FULL_RENDER = """
renderReport(fixture.report);              // what the window does with every report
runFrames(10000);
return {
  value: document.getElementById("heroValue").textContent,
  tokens: document.getElementById("heroTokens").textContent,
};
"""


def test_full_render_of_unpriced_only_usage_shows_unpriced(tmp_path):
    out = run_page(tmp_path, FULL_RENDER, fixture={"report": UNPRICED_ONLY})

    assert out == {"value": "Unpriced", "tokens": "1.2M tokens"}


def test_priced_measured_zero_and_empty_headlines_are_unchanged(tmp_path):
    out = run_page(
        tmp_path,
        """
        const shown = () => document.getElementById("heroValue").textContent;
        const out = {};
        state.displayedUsd = 0;
        paintHeroText(fixture.priced, true);
        out.pricedFramesQueued = pendingFrames();
        runFrames(10000);
        out.priced = shown();
        out.pricedCountsFrom = state.displayedUsd;
        paintHeroText(fixture.measuredZero, true);
        runFrames(10000);
        out.measuredZero = shown();
        paintHeroText(fixture.empty, true);
        runFrames(10000);
        out.empty = shown();
        paintHeroText(fixture.unavailable, true);
        out.unavailable = shown();
        return out;
        """,
        fixture={
            "priced": _report(
                {"events": 5, "tokens": 900_000, "valueUsd": 12.34, "complete": True}
            ),
            "measuredZero": _report(
                {"events": 5, "tokens": 900_000, "valueUsd": 0, "complete": True}
            ),
            "empty": _report(
                {"events": 0, "tokens": 0, "valueUsd": None, "complete": True}
            ),
            "unavailable": {**UNPRICED_ONLY, "scope": "unavailable"},
        },
    )

    assert out == {
        "pricedFramesQueued": 1,
        "priced": "$12.34",
        "pricedCountsFrom": 12.34,
        "measuredZero": "$0.00",
        "empty": "$0.00",
        "unavailable": "Unavailable",
    }


# ---- T8b-1: Burn rate and plan multiple on the ranges picked from More -------------

MORE_RANGE = """
const out = {};
for (const row of fixture.rows) {
  const to = Date.parse(fixture.now);
  state.report = fixture.report;
  state.period = "today";
  state.analyticsWindow = row.window;
  state.tool = "all";
  state.machine = "all";
  state.h9Summary = {
    window: {
      key: row.window, label: row.window,
      from: new Date(to - row.minutes * 60000).toISOString(), to: new Date(to).toISOString(),
    },
    totals: { records: 5, trackedValue: row.usd, knownValue: row.usd, tokens: 1000000, cacheReusePct: 50 },
    subscriptions: [{ name: "Plan", toolKey: "claude-code", amountUsd: 200, cadence: "monthly" }],
    tools: [], series: [],
  };
  state.h9SummaryScope = h9ScopeKey();
  h9SyncHeroFromFilter(false);
  const text = id => document.getElementById(id).textContent;
  out[row.name] = [
    text("heroValue"),
    text("metricRate") + " " + text("metricRateNote"),
    text("metricPlans") + " " + text("metricPlansNote"),
  ];
}
return out;
"""


def _more_range(tmp_path, rows: list[dict]) -> dict:
    return run_page(
        tmp_path,
        MORE_RANGE,
        fixture={
            "now": NOW,
            "rows": rows,
            "report": _report(
                {"events": 5, "tokens": 1_000_000, "valueUsd": 40, "complete": True}
            ),
        },
        api=("fetch_analytics_summary",),
    )


def test_short_ranges_use_their_real_length_for_rate_and_plan_multiple(tmp_path):
    # A $200 a month plan accrues $200 * hours / 24 / 30 over a fixed-length range.
    out = _more_range(
        tmp_path,
        [
            {"name": "15m $2.00", "window": "15m", "minutes": 15, "usd": 2.0},
            {"name": "30m $2.00", "window": "30m", "minutes": 30, "usd": 2.0},
            {"name": "15m $0.50", "window": "15m", "minutes": 15, "usd": 0.5},
            {"name": "30m $1.00", "window": "30m", "minutes": 30, "usd": 1.0},
            {"name": "1h $2.00", "window": "1h", "minutes": 60, "usd": 2.0},
            {"name": "6h $12.00", "window": "6h", "minutes": 360, "usd": 12.0},
        ],
    )

    assert out == {
        # 28.8x and 14.4x: the page prints a multiple of ten or more as a whole number.
        "15m $2.00": ["$2.00", "$8.00 per hour", "29× of plan cost"],
        "30m $2.00": ["$2.00", "$4.00 per hour", "14× of plan cost"],
        "15m $0.50": ["$0.50", "$2.00 per hour", "7.2× of plan cost"],
        "30m $1.00": ["$1.00", "$2.00 per hour", "7.2× of plan cost"],
        "1h $2.00": ["$2.00", "$2.00 per hour", "7.2× of plan cost"],
        "6h $12.00": ["$12.00", "$2.00 per hour", "7.2× of plan cost"],
    }


def test_calendar_range_that_just_started_keeps_the_one_hour_floor(tmp_path):
    # Year to date, half an hour into the year: the floor that guards an
    # early-morning Today still applies to a range that starts at a calendar boundary.
    out = _more_range(
        tmp_path, [{"name": "ytd", "window": "ytd", "minutes": 30, "usd": 1.0}]
    )

    assert out == {"ytd": ["$1.00", "$24.00 per day", "3.6× of plan cost"]}


# ---- T8a-2: the per-plan value chip ------------------------------------------------


def _provider(
    key: str, value: float | None, *, tokens: int = 4_000_000, complete: bool = True
) -> dict:
    return {
        "key": key,
        "name": key,
        "tokens": tokens,
        "valueUsd": value,
        "complete": complete,
    }


def _plan_report(
    value: float | None,
    providers: list[dict],
    plans: dict | None,
    *,
    complete: bool = True,
) -> dict:
    return _report(
        {"events": 40, "tokens": 4_000_000, "valueUsd": value, "complete": complete},
        providers=providers,
        providersAuthoritative=True,
        plans=plans,
    )


def _subscription(
    name: str, tool_key: str, amount: float, cadence: str = "monthly"
) -> dict:
    return {
        "name": name,
        "toolKey": tool_key,
        "amountUsd": amount,
        "cadence": cadence,
        "planState": "paid",
    }


PLANS_CARD = """
state.period = fixture.period;
state.machine = fixture.machine || "all";
state.report = fixture.report;
state.h9Summary = { subscriptions: fixture.subscriptions };
paintSummary(fixture.report);
renderPlans(fixture.report, getNormalizedProviders(fixture.report).filter(p => !p.organization));
return {
  html: document.getElementById("plansList").innerHTML,
  headline: document.getElementById("metricPlans").textContent,
  headlineNote: document.getElementById("metricPlansNote").textContent,
};
"""


def _plans_card(
    tmp_path, period: str, report: dict, subscriptions: list[dict], **extra
) -> dict:
    out = run_page(
        tmp_path,
        PLANS_CARD,
        fixture={
            "period": period,
            "report": report,
            "subscriptions": subscriptions,
            **extra,
        },
    )
    return {**out, "chips": chips(out["html"])}


CODEX_20 = [_subscription("Codex", "codex", 20)]


def test_shared_plans_do_not_each_claim_the_whole_usage_value(tmp_path):
    report = _plan_report(
        70,
        [
            _provider("opencode", 10),
            _provider("zcode", 20),
            _provider("opencode-go", 30),
            _provider("opencode-go-work", 10),
        ],
        {"accruedUsd": 30, "multiple": 70 / 30, "basis": "ratio"},
    )
    settings = _plan_settings(
        _term("Plan A", "opencode", "20"),
        _term("Plan B", "zcode", "20"),
        _term("Go", "opencode-go", "20"),
    )
    subscriptions = [
        _subscription("Plan A", "opencode", 20),
        _subscription("Plan B", "zcode", 20),
        _subscription("Go", "opencode-go", 20),
    ]
    assert _plans_card(tmp_path, "month", report, subscriptions)["chips"] == [
        "Shared usage",
        "Shared usage",
        "4.0× · $40.00 value",
    ]
    assert _settings_chips(tmp_path, "month", report, settings) == [
        "Shared usage",
        "Shared usage",
        "4.0× · $40.00",
    ]
    assert _plans_card(tmp_path, "month", report, subscriptions[1:])["chips"] == [
        "2.0× · $30.00 value",
        "2.7× · $40.00 value",
    ]


def test_missing_rates_and_published_rates_are_distinct_in_the_selected_window(
    tmp_path,
):
    result = run_page(
        tmp_path,
        """
const scope = { coverage: { derivedProviders: ["Elsewhere"] },
  tools: [{value: 3, isExact:true}], models: [{value:3, isExact:true}],
  health: {pricingGaps:["history"]} };
const kind = (extra) => h9PricingState({...scope,
  totals: {records: 2, trackedValue:3, priced:3, ...extra}}).kind;
return [kind({}), kind({publishedRate:1}), kind({unpricedTokens:1}),
  kind({trackedValue:null, knownValue:3}), h9PricingState({totals:{records:0}}).kind];
""",
    )
    assert result == ["exact", "mixed", "partial", "partial", "quiet"]


def test_unclassified_tokens_survive_combined_and_individual_desktop_cards():
    from spend_app.wealthfront.providers import merge_provider_entries

    tools = [
        {"key": "opencode", "tokens": 80, "unclassified": 13},
        {"key": "zcode", "tokens": 20, "unclassified": 2},
        {"key": "codex", "tokens": 90, "unclassified": 10},
    ]
    providers = merge_provider_entries(
        {"tools": tools},
        {"capacity": [{"providerKey": "opencode", "title": "OpenCode", "rows": []}]},
    )
    assert {p["key"]: (p["tokens"], p["unclassified"]) for p in providers} == {
        "opencode": (100, 15),
        "codex": (90, 10),
    }


def test_missing_credits_stay_unknown_and_fractional_readings_survive(tmp_path):
    assert run_page(
        tmp_path,
        """
return [fmtCredits(.25),fmtCredits(null),fmtCredits(0),
  creditReading({creditEvents:1,credits:1.25,billedCredits:0}),
  creditReading({creditEvents:1,credits:1.25,billedCredits:null}),
  providerCountText([{tokens:0}, {tokens:10}, {tokens:20,organization:true}]),
  h9MatchToolKey("codex-work", "codex"), h9MatchToolKey("opencode-go", "opencode")];
""",
    ) == [
        "0.25",
        "—",
        "0",
        "1.25 list credits · 0 billed credits",
        "1.25 list credits · Billed amount unknown",
        "across 1 provider",
        False,
        False,
    ]


def test_all_time_chip_divides_by_plan_cost_accrued_over_the_whole_span(tmp_path):
    # $600 of value over six months of a $20 a month plan: $120 accrued, so 5x, not 30x.
    report = _plan_report(
        600,
        [_provider("codex", 600)],
        {"accruedUsd": 120.0, "multiple": 5.0, "basis": "ratio"},
    )

    card = _plans_card(tmp_path, "all", report, CODEX_20)

    assert card["chips"] == ["5.0× · $600.00 value"]
    assert (card["headline"], card["headlineNote"]) == ("5.0×", "of plan cost")


def test_this_month_chip_agrees_with_the_of_plan_cost_figure(tmp_path):
    # Day three: $10 of value against $2 accrued so far, not against the whole month's $20.
    report = _plan_report(
        10,
        [_provider("codex", 10)],
        {"accruedUsd": 2.0, "multiple": 5.0, "basis": "ratio"},
    )

    card = _plans_card(tmp_path, "month", report, CODEX_20)

    assert card["chips"] == ["5.0× · $10.00 value"]
    assert card["chips"][0].split(" · ")[0] == card["headline"] == "5.0×"


@pytest.mark.parametrize(
    ("period", "accrued", "value", "chip"),
    [
        ("today", 0.4, 1.0, "2.5× · $1.00 value"),
        ("week", 4.0, 10.0, "2.5× · $10.00 value"),
    ],
)
def test_today_and_week_chips_use_the_same_accrued_cost(
    tmp_path, period, accrued, value, chip
):
    report = _plan_report(
        value,
        [_provider("codex", value)],
        {"accruedUsd": accrued, "multiple": 2.5, "basis": "ratio"},
    )

    card = _plans_card(tmp_path, period, report, CODEX_20)

    assert card["chips"] == [chip]
    assert card["headline"] == "2.5×"


def test_plan_with_only_unpriced_usage_shows_a_dash_not_unused(tmp_path):
    report = _plan_report(
        None,
        [_provider("codex", None, complete=False)],
        {"accruedUsd": 2.0, "multiple": None, "basis": "unavailable"},
        complete=False,
    )

    card = _plans_card(tmp_path, "month", report, CODEX_20)

    assert card["chips"] == ["—"]
    assert "unused" not in card["html"]
    assert "is-warn" not in card["html"] and "is-good" not in card["html"]


def test_plan_with_no_usage_still_reads_unused(tmp_path):
    report = _plan_report(
        0,
        [_provider("codex", None, tokens=0)],
        {"accruedUsd": 2.0, "multiple": 0.0, "basis": "ratio"},
    )

    card = _plans_card(tmp_path, "month", report, CODEX_20)

    assert card["chips"] == ["0× · unused"]


def test_accrued_cost_is_split_between_plans_by_monthly_price(tmp_path):
    # $30 accrued across a $200 and a $100 plan (one of them billed yearly): $20 and $10.
    report = _plan_report(
        55,
        [_provider("codex", 50), _provider("claude-code", 5)],
        {"accruedUsd": 30.0, "multiple": 1.83, "basis": "ratio"},
    )
    subscriptions = [
        _subscription("Codex", "codex", 200),
        _subscription("Claude", "claude-code", 1200, "annual"),
    ]

    card = _plans_card(tmp_path, "month", report, subscriptions)

    assert card["chips"] == ["2.5× · $50.00 value", "0.5× · $5.00 value"]


@pytest.mark.parametrize(
    "plans",
    [
        None,
        {"accruedUsd": None, "multiple": None, "basis": "unavailable"},
        {"accruedUsd": 0.0, "multiple": None},
    ],
)
def test_without_an_accrued_cost_the_chip_shows_value_and_no_multiple(tmp_path, plans):
    report = _plan_report(600, [_provider("codex", 600)], plans)

    card = _plans_card(tmp_path, "all", report, CODEX_20)

    assert card["chips"] == ["$600.00 API value"]
    assert card["headline"] == "—"


def test_single_computer_view_has_no_plan_multiple(tmp_path):
    report = _plan_report(600, [_provider("codex", 600)], None)

    card = _plans_card(tmp_path, "all", report, CODEX_20, machine="laptop")

    assert card["chips"] == ["$600.00 API value"]
    assert (card["headline"], card["headlineNote"]) == ("—", "all computers")


def _plan_settings(*terms: dict) -> dict:
    return {
        "authority": "local",
        "today": "2026-12-07",
        "tools": ["codex", "claude-code"],
        "cadences": ["monthly", "quarterly", "annual"],
        "plans": [
            {
                "id": index,
                "version": 1,
                "end_date": None,
                "terms": [{"id": 10 + index, **term}],
            }
            for index, term in enumerate(terms, start=1)
        ],
    }


def _term(
    name: str,
    tool_key: str,
    amount: str,
    cadence: str = "monthly",
    status: str = "active",
) -> dict:
    return {
        "name": name,
        "tool_key": tool_key,
        "amount_usd": amount,
        "cadence": cadence,
        "start_date": "2026-06-07",
        "end_date": None,
        "status": status,
    }


SETTINGS_CHIPS = """
state.period = fixture.period;
state.machine = "all";
state.report = fixture.report;
state.planSettings = { data: fixture.settings, loading: false, saving: false, editor: null, error: "" };
return planSettingsHtml();
"""


def _settings_chips(tmp_path, period: str, report: dict, settings: dict) -> list[str]:
    html = run_page(
        tmp_path,
        SETTINGS_CHIPS,
        fixture={"period": period, "report": report, "settings": settings},
        api=("get_plan_settings",),
    )
    return chips(html)


def test_settings_chip_uses_the_accrued_cost_too(tmp_path):
    report = _plan_report(
        600,
        [_provider("codex", 600)],
        {"accruedUsd": 120.0, "multiple": 5.0, "basis": "ratio"},
    )

    assert _settings_chips(
        tmp_path, "all", report, _plan_settings(_term("Codex", "codex", "20"))
    ) == ["5.0× · $600.00"]


def test_settings_chip_splits_between_active_plans_and_dashes_unpriced_usage(tmp_path):
    report = _plan_report(
        50,
        [_provider("codex", 50), _provider("claude-code", None, complete=False)],
        {"accruedUsd": 30.0, "multiple": 1.67, "basis": "lower_bound"},
        complete=False,
    )
    settings = _plan_settings(
        _term("Codex", "codex", "200"),
        _term("Claude", "claude-code", "1200", "annual"),
        _term("Old Codex", "codex", "500", status="ended"),
    )

    assert _settings_chips(tmp_path, "month", report, settings) == [
        "2.5× · $50.00",
        "—",
    ]


def test_settings_chip_for_a_plan_with_no_usage_is_still_zero(tmp_path):
    report = _plan_report(
        0,
        [_provider("codex", None, tokens=0)],
        {"accruedUsd": 2.0, "multiple": 0.0, "basis": "ratio"},
    )

    assert _settings_chips(
        tmp_path, "month", report, _plan_settings(_term("Codex", "codex", "20"))
    ) == ["0×"]


# ---- The chip against the report the server really sends ---------------------------


SYNTHETIC_MODEL = "synthetic-page-math-1"
MODEL_WITHOUT_A_PRICE = "synthetic-page-math-new"


def _usage(
    connection, raw_id: str, occurred_at: datetime, input_tokens: int, model: str
) -> None:
    stamp = occurred_at.isoformat().replace("+00:00", "Z")
    upsert_usage_event(
        connection,
        UsageEvent(
            source="codex_local",
            tool_key="codex",
            model_key=model,
            occurred_at=stamp,
            session_id=None,
            project=None,
            input_tokens=input_tokens,
            cached_input_tokens=0,
            cache_write_tokens=0,
            cache_write_1h_tokens=0,
            output_tokens=0,
            reasoning_tokens=0,
            cost_usd=0.0,
            computed_cost_usd=0.0,
            raw_id=raw_id,
            ingested_at=stamp,
            is_exact=True,
        ),
    )


def _six_months_of_a_twenty_dollar_plan(tmp_path, model: str = SYNTHETIC_MODEL):
    """A $20 a month plan and six months of usage in a temporary database.

    On ``SYNTHETIC_MODEL`` the usage is worth $600; on a model without a price
    card the server can put no value on it.
    """
    pricing_dir = tmp_path / "pricing"
    pricing_dir.mkdir()
    (pricing_dir / "synthetic.yaml").write_text(
        "\n".join(
            [
                "provider: openai",
                "exactness: exact",
                "prices:",
                f"  - model_key: {SYNTHETIC_MODEL}",
                "    input_per_mtok: 10.00",
                "    cached_input_per_mtok: 1.00",
                "    cache_write_per_mtok: 10.00",
                "    output_per_mtok: 30.00",
                "    effective_from: 2026-01-01T00:00:00Z",
                "    source_url: https://developers.openai.com/api/docs/pricing",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    settings = make_settings(tmp_path / "plans.db")
    initialize(settings.database_path)
    now = datetime(2026, 12, 7, 17, tzinfo=UTC)
    with connect(settings.database_path) as connection:
        # $95 on the 7th of June to November, then $30 on 3 December: $600 in all.
        for month in range(6, 12):
            _usage(
                connection,
                f"page-math-{month}",
                datetime(2026, month, 7, 16, tzinfo=UTC),
                9_500_000,
                model,
            )
        _usage(
            connection,
            "page-math-12",
            datetime(2026, 12, 3, 16, tzinfo=UTC),
            3_000_000,
            model,
        )
        apply_mutation(
            connection,
            {
                "operation": "add",
                "request_id": "page-math-plan-1",
                "values": {
                    "name": "Codex",
                    "tool_key": "codex",
                    "amount_usd": "20",
                    "cadence": "monthly",
                    "start_date": "2026-06-01",
                    "end_date": None,
                },
            },
            now.date(),
        )
        plan_settings = {**list_plans(connection, now.date()), "authority": "local"}
    return settings, PricingEngine.load(pricing_dir), now, plan_settings


@pytest.mark.parametrize(
    ("period", "window", "value", "multiple"),
    [
        # Six months of the plan accrue just under $120, so $600 is 5.0x, not 30x.
        ("all", "all", "$600.00", "5.0×"),
        # A week into December the plan has accrued $4.19 of its $20.
        ("month", "mtd", "$30.00", "7.2×"),
    ],
)
def test_chips_agree_with_the_headline_on_the_report_the_server_sends(
    tmp_path, period, window, value, multiple
):
    settings, pricing, now, plan_settings = _six_months_of_a_twenty_dollar_plan(
        tmp_path
    )
    report = usage_report(settings, pricing, now=now, period=period)
    summary = aggregate.aggregate_summary(
        database_path=settings.database_path,
        pricing=pricing,
        window_key=window,
        tool="all",
        timezone=settings.timezone,
        cache_threshold=settings.cache_hit_threshold,
        now=now,
    )
    assert report["plans"]["basis"] == "ratio"

    card = _plans_card(tmp_path, period, report, summary["subscriptions"])

    assert (card["headline"], card["headlineNote"]) == (multiple, "of plan cost")
    assert card["chips"] == [f"{multiple} · {value} value"]
    assert _settings_chips(tmp_path, period, report, plan_settings) == [
        f"{multiple} · {value}"
    ]


def test_usage_the_server_could_not_price_is_never_shown_as_zero(tmp_path):
    settings, pricing, now, plan_settings = _six_months_of_a_twenty_dollar_plan(
        tmp_path, MODEL_WITHOUT_A_PRICE
    )
    report = usage_report(settings, pricing, now=now, period="month")
    summary = aggregate.aggregate_summary(
        database_path=settings.database_path,
        pricing=pricing,
        window_key="mtd",
        tool="all",
        timezone=settings.timezone,
        cache_threshold=settings.cache_hit_threshold,
        now=now,
    )
    assert report["total"]["events"] == 1 and report["total"]["valueUsd"] is None

    hero = run_page(tmp_path, FULL_RENDER, fixture={"report": report})
    card = _plans_card(tmp_path, "month", report, summary["subscriptions"])

    assert hero == {"value": "Unpriced", "tokens": "3.0M tokens"}
    assert card["chips"] == ["—"]
    assert (card["headline"], card["headlineNote"]) == ("—", "no plan data")
    assert _settings_chips(tmp_path, "month", report, plan_settings) == ["—"]


# ---- The same three figures in the built page, in headless Chrome ------------------


@needs_chrome
@browser
def test_window_headline_reads_unpriced_when_no_usage_in_the_period_has_a_price(
    tmp_path,
):
    unpriced = demo_report("week")
    unpriced["total"] = {
        "valueUsd": None,
        "tokens": 1_200_000,
        "events": 5,
        "complete": False,
        "unpricedEvents": 5,
    }
    html = build_page(
        api_js="var __UNPRICED = "
        + json.dumps(unpriced)
        + """;
        var __fetchUsage = api.fetch_usage;
        api.fetch_usage = async function (period) {
          if (period === "week") return { ok: true, report: __UNPRICED };
          return __fetchUsage.apply(null, arguments);
        };
        """,
        probe="""
const shown = () => document.getElementById('heroValue').textContent;
await until(() => shown() === '$127.34');
document.querySelector('.period-pill[data-period="week"]').click();
await until(() => state.report && state.report.total.events === 5);
// The count animation lasts 320 ms: sample well past it, so a tween toward $0.00 would show.
const seen = new Set();
for (let i = 0; i < 24; i++) { seen.add(shown()); await wait(25); }
report({
  title: document.getElementById('heroTitle').textContent,
  seen: [...seen],
  final: shown(),
  tokens: document.getElementById('heroTokens').textContent,
});
""",
        extra_css=FAST,
    )

    r = probe(html, 440, tmp_path)

    assert r == {
        "title": "Last 7 days",
        "seen": ["Unpriced"],
        "final": "Unpriced",
        "tokens": "1.2M tokens",
    }


@needs_chrome
@browser
def test_window_15m_range_shows_the_true_hourly_rate_and_plan_multiple(tmp_path):
    fixtures = _build_h9_fixtures()
    summary = fixtures["summariesAll"]["15m"]
    summary["window"].update(
        {"from": "2026-12-07T11:45:00Z", "to": "2026-12-07T12:00:00Z"}
    )
    summary["totals"].update({"trackedValue": 2.0, "knownValue": 2.0, "records": 5})
    summary["subscriptions"] = [_subscription("Plan", "claude-code", 200)]
    html = build_page(
        init={"analyticsWindow": "1d"},
        api_js=_h9_api_js(fixtures),
        probe="""
const text = id => document.getElementById(id).textContent;
await until(() => !document.getElementById('h9MoreRangeBtn').hidden && text('heroValue') === '$127.34');
document.getElementById('h9MoreRangeBtn').click();
const pop = document.getElementById('h9RangePopover');
await until(() => pop.classList.contains('open'));
pop.querySelector('[data-h9-window="15m"]').click();
await until(() => state.h9Summary?.window?.key === '15m' && text('heroTitle') === 'Last 15 min' && text('heroValue') === '$2.00');
report({
  rate: text('metricRate') + ' ' + text('metricRateNote'),
  plans: text('metricPlans') + ' ' + text('metricPlansNote'),
});
""",
        extra_css=FAST,
    )

    r = probe(html, 960, tmp_path, height=900)

    # $2.00 in a quarter of an hour is $8.00 an hour; a $200 plan accrues $0.069 in it (28.8x).
    assert r == {"rate": "$8.00 per hour", "plans": "29× of plan cost"}


@needs_chrome
@browser
def test_window_all_time_plan_chip_divides_by_the_accrued_plan_cost(tmp_path):
    report = demo_report("all")
    for provider in report["providers"]:
        if provider["key"] == "codex":
            provider["valueUsd"] = 600.0
    report["plans"] = {"accruedUsd": 120.0, "multiple": 5.0, "basis": "ratio"}
    fixtures = _build_h9_fixtures()
    for summary in fixtures["summariesAll"].values():
        summary["subscriptions"] = [_subscription("Codex", "codex", 20)]
    html = build_page(
        report=report,
        init={"period": "all", "analyticsWindow": "all"},
        api_js=_h9_api_js(fixtures),
        probe="""
await until(() => state.report);
document.querySelector('#viewNavBar [data-view="plans"]').click();
await until(() => state.h9Summary && document.querySelector('#plansList .plan-roi-badge'));
report({
  title: document.getElementById('heroTitle').textContent,
  plans: [...document.querySelectorAll('#plansList li')].map(li => li.children[0].textContent + ' | ' + li.querySelector('.plan-roi-badge').textContent),
  headline: document.getElementById('metricPlans').textContent + ' ' + document.getElementById('metricPlansNote').textContent,
});
""",
        extra_css=FAST,
    )

    r = probe(html, 440, tmp_path)

    # Six months of a $20 plan is $120 accrued: $600 of value is 5x, not 30x.
    assert r == {
        "title": "All time",
        "plans": ["Codex | 5.0× · $600.00 value"],
        "headline": "5.0× of plan cost",
    }
