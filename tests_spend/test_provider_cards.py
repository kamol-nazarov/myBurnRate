"""Unit and browser tests for Overview provider cards (G3)."""

from __future__ import annotations

import copy
import re

import pytest

from tests_spend.d2_fixtures import _iso, _pace, _provider, _rank, _window, d2_report
from tests_spend.test_wealthfront_ui import (
    FAST,
    _source,
    build_page,
    needs_chrome,
    probe,
)

browser = pytest.mark.browser


def test_obsolete_lane_and_axis_markup_removed_from_page():
    src = _source()
    for gone in (
        'id="providersHint"',
        'id="limitTicks"',
        'id="limitLegend"',
        "function limitX(",
        "limitHorizon",
        "LIMIT_TICKS",
        "pctStyle",
        "balrow",
        "lane-dry",
        "lane-refill",
    ):
        assert gone not in src, gone
    for present in (
        ".pc-bars",
        ".pc-bar",
        ".pc-head",
        ".pc-sub",
        ".pc-note",
        "renderLimitBar",
        "headlineLimit",
        "cardSummary",
    ):
        assert present in src, present


GRID_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 6);
const cards = [...document.querySelectorAll('#providerList .provider-item')];
report(cards.map(c => {
  const wrap = c.querySelector('.pc-bars');
  const bars = [...c.querySelectorAll('.pc-bar')];
  const cs = wrap ? getComputedStyle(wrap) : null;
  return {
    key: c.dataset.key,
    barCount: bars.length,
    styleAttr: wrap ? wrap.getAttribute('style') : null,
    inlineCols: wrap ? wrap.style.gridTemplateColumns : null,
    computedCols: cs ? cs.gridTemplateColumns.trim().split(/\\s+/).length : 0,
    bars: bars.map(b => ({
      limit: b.dataset.limit,
      role: b.getAttribute('role'),
      title: b.getAttribute('title'),
      aria: b.getAttribute('aria-label'),
      name: b.querySelector('.pc-bn')?.textContent,
      pct: b.querySelector('.pc-bp')?.textContent,
      widthAttr: b.querySelector('.pc-fill')?.getAttribute('style') || null,
    })),
  };
}));
"""


@needs_chrome
@browser
def test_limit_bar_counts_and_grid_columns_for_one_to_six_limits(tmp_path):
    base = d2_report()
    providers = []
    for count in range(1, 7):
        wins = []
        for i in range(count):
            key = ["5h", "weekly", "monthly", "extra", "daily", "burst"][i]
            if count == 3 and i == 0:
                pace = _pace("tight", 1.2, 0.8)
            elif count == 3 and i == 1:
                pace = None
            else:
                pace = _pace("safe", None, None)
            wins.append(
                _window(
                    key,
                    f"{key} window",
                    54.0 if (count == 3 and i == 0) else 40.0 + i * 7,
                    2.0 + i,
                    pace=pace,
                )
            )
        p = _provider(
            f"p-{count}",
            f"Provider {count}",
            "Pro",
            wins,
            level="ok",
            text="resets in 2h",
        )
        p["displayRank"] = count - 1
        providers.append(p)
    base["providers"] = providers

    html = build_page(pref="light", report=base, probe=GRID_PROBE, extra_css=FAST)
    r = probe(html, 440, tmp_path, height=760)
    expected_cols = {1: 1, 2: 2, 3: 3, 4: 2, 5: 3, 6: 3}
    assert [row["barCount"] for row in r] == [1, 2, 3, 4, 5, 6]
    for idx, row in enumerate(r, 1):
        cols = expected_cols[idx]
        assert (
            row["styleAttr"] == f"grid-template-columns:repeat({cols},minmax(0,1fr))"
        ), row
        assert row["computedCols"] == cols, row
        for bar in row["bars"]:
            assert bar["role"] == "img"
            assert bar["title"] == bar["aria"]
            assert bar["widthAttr"] and re.match(r"^width:\d+\.\d%$", bar["widthAttr"])

    three = r[2]["bars"]
    assert three[0]["title"] == "5-hour: 54% left. Dry in ~1h · refills in 2h"
    assert three[1]["title"] == "Weekly: 47% left. Refills in 3h · no pace forecast yet"
    assert three[2]["title"] == "Monthly: 54% left. Refills in 4h"


BALANCE_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 3);
const cards = [...document.querySelectorAll('#providerList .provider-item')];
report(cards.map(c => ({
  key: c.dataset.key,
  level: c.dataset.level,
  head: c.querySelector('.pc-head')?.textContent,
  headCls: c.querySelector('.pc-head')?.className,
  sub: c.querySelector('.pc-sub')?.textContent,
  bars: c.querySelectorAll('.pc-bar').length,
  hasBarsWrap: !!c.querySelector('.pc-bars'),
})));
"""


@needs_chrome
@browser
def test_balance_providers_render_headline_runway_and_no_bars(tmp_path):
    base = d2_report()
    router = copy.deepcopy(base["providers"][4])
    low = copy.deepcopy(router)
    low["key"] = "deepseek"
    low["name"] = "DeepSeek"
    low["windows"][0]["remainingUsd"] = 3.2
    low["fundsRemainingUsd"] = 3.2
    low["fundsRunwayInfo"] = {"state": "learning"}
    critical = copy.deepcopy(router)
    critical["key"] = "crit"
    critical["name"] = "CritAI"
    critical["windows"][0]["remainingUsd"] = 0.5
    critical["fundsRemainingUsd"] = 0.5
    critical["fundsRunwayInfo"] = {"state": "idle"}

    base["providers"] = [router, low, critical]
    _rank(base, ["openrouter", "deepseek", "crit"])

    html = build_page(pref="light", report=base, probe=BALANCE_PROBE, extra_css=FAST)
    r = probe(html, 440, tmp_path, height=640)
    assert r[0]["head"] == "$23.40 left"
    assert r[0]["sub"] == "~42d at recent pace"
    assert r[0]["bars"] == 0 and r[0]["hasBarsWrap"] is False
    assert "is-soon" not in r[0]["headCls"] and "is-warn" not in r[0]["headCls"]

    assert r[1]["head"] == "$3.20 left" and "is-warn" in r[1]["headCls"]
    assert r[1]["sub"] == "runway after a day of readings" and r[1]["bars"] == 0

    assert r[2]["head"] == "$0.50 left" and "is-soon" in r[2]["headCls"]
    assert r[2]["sub"] == "no recent spend" and r[2]["bars"] == 0


UNMEASURED_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 3);
const cards = [...document.querySelectorAll('#providerList .provider-item')];
report(cards.map(c => ({
  key: c.dataset.key,
  head: c.querySelector('.pc-head')?.textContent,
  headCls: c.querySelector('.pc-head')?.className,
  sub: c.querySelector('.pc-sub')?.textContent,
  bars: [...c.querySelectorAll('.pc-bar')].map(b => ({
    limit: b.dataset.limit,
    muted: b.classList.contains('is-muted'),
    name: b.querySelector('.pc-bn')?.textContent,
    pct: b.querySelector('.pc-bp')?.textContent,
    hasFill: !!b.querySelector('.pc-fill'),
    title: b.getAttribute('title'),
    aria: b.getAttribute('aria-label'),
  })),
})));
"""


@needs_chrome
@browser
def test_limits_without_readings_render_muted_bars_dash_headline_and_reason(tmp_path):
    base = d2_report()
    unavail = _provider(
        "codex",
        "Codex",
        "ChatGPT Pro",
        [
            _window(
                "weekly",
                "Weekly",
                None,
                None,
                unavailable=True,
                reason="Sign in to Codex to read limits",
            )
        ],
        level="idle",
        text="Sign in to Codex to read limits",
    )
    blank_reason = _provider(
        "grok",
        "Grok Build",
        "Heavy",
        [_window("weekly", "Weekly", None, None, unavailable=False, reason="")],
        level="idle",
        text="",
    )
    mixed = _provider(
        "claude-code",
        "Claude Code",
        "Claude Max",
        [
            _window("5h", "5-hour window", 65.0, 3.0, pace=_pace("safe", None, None)),
            _window(
                "weekly",
                "Weekly window",
                None,
                None,
                unavailable=True,
                reason="Quota endpoint timed out",
            ),
        ],
        level="ok",
        text="resets in 3h",
    )
    base["providers"] = [unavail, blank_reason, mixed]
    _rank(base, ["codex", "grok", "claude-code"])

    html = build_page(pref="light", report=base, probe=UNMEASURED_PROBE, extra_css=FAST)
    r = probe(html, 440, tmp_path, height=640)

    assert r[0]["head"] == "—" and "is-muted" in r[0]["headCls"]
    assert r[0]["sub"] == "Sign in to Codex to read limits"
    assert r[0]["bars"] == [
        {
            "limit": "weekly",
            "muted": True,
            "name": "Weekly",
            "pct": "—",
            "hasFill": False,
            "title": "Weekly: Sign in to Codex to read limits",
            "aria": "Weekly: Sign in to Codex to read limits",
        }
    ]

    assert r[1]["head"] == "—" and r[1]["sub"] == "Awaiting reading"
    assert (
        r[1]["bars"][0]["pct"] == "—"
        and r[1]["bars"][0]["title"] == "Weekly: Awaiting reading"
    )

    assert r[2]["head"] == "65% left" and "is-muted" not in r[2]["headCls"]
    assert len(r[2]["bars"]) == 2
    assert r[2]["bars"][0]["muted"] is False and r[2]["bars"][0]["pct"] == "65%"
    assert r[2]["bars"][1]["muted"] is True and r[2]["bars"][1]["pct"] == "—"
    assert r[2]["bars"][1]["title"] == "Weekly: Quota endpoint timed out"


IDLE_USAGE_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 3);
const cards = [...document.querySelectorAll('#providerList .provider-item')];
report(cards.map(c => ({
  key: c.dataset.key,
  level: c.dataset.level,
  head: c.querySelector('.pc-head')?.textContent,
  headCls: c.querySelector('.pc-head')?.className,
  sub: c.querySelector('.pc-sub')?.textContent,
  note: c.querySelector('.pc-note')?.textContent || null,
  bars: [...c.querySelectorAll('.pc-bar')].map(b => ({
    muted: b.classList.contains('is-muted'),
    name: b.querySelector('.pc-bn')?.textContent,
    pct: b.querySelector('.pc-bp')?.textContent,
    title: b.getAttribute('title'),
    aria: b.getAttribute('aria-label'),
  })),
})));
"""


@needs_chrome
@browser
def test_idle_and_usage_only_provider_cards(tmp_path):
    base = d2_report()
    idle = _provider(
        "idle-src",
        "Muse Code",
        "Standard",
        [],
        level="idle",
        text="Waiting for fresh reading",
    )
    idle["remaining"] = {
        "kind": "idle",
        "headline": "Idle",
        "sub": "Standard",
        "barPct": 0.0,
        "tone": "muted",
        "resetsAt": None,
        "summary": "Waiting for fresh reading",
    }
    usage_only = _provider("payg-api", "Anthropic API", "PAYG", [], level="ok", text="")
    usage_only["isPayg"] = True
    usage_only["remaining"] = {
        "kind": "usage_only",
        "headline": "$14.25",
        "sub": "API value",
        "barPct": 100.0,
        "tone": "muted",
        "resetsAt": _iso(4.0),
        "summary": "3 models",
    }
    opencode_only = _provider(
        "opencode-provider:acme", "Acme", "PAYG", [], level="ok", text=""
    )
    opencode_only["remaining"] = {
        "kind": "usage_only",
        "headline": "$6.50",
        "sub": "Session",
        "barPct": 100.0,
        "tone": "",
        "resetsAt": None,
        "summary": "",
    }
    # keep one measured provider so the empty-readings banner doesn't dominate
    measured = base["providers"][0]
    base["providers"] = [measured, idle, usage_only, opencode_only]
    _rank(base, ["claude-code", "idle-src", "payg-api", "opencode-provider:acme"])

    html = build_page(pref="light", report=base, probe=IDLE_USAGE_PROBE, extra_css=FAST)
    r = probe(html, 440, tmp_path, height=640)

    by_key = {row["key"]: row for row in r}
    idle_r = by_key["idle-src"]
    assert idle_r["level"] == "idle"
    assert idle_r["head"] == "—" and "is-muted" in idle_r["headCls"]
    assert idle_r["sub"] == "Waiting for fresh reading"
    assert idle_r["note"] is None
    assert idle_r["bars"] == [
        {
            "muted": True,
            "name": "Idle",
            "pct": "—",
            "title": "Idle: Waiting for fresh reading",
            "aria": "Idle: Waiting for fresh reading",
        }
    ]

    payg_r = by_key["payg-api"]
    assert payg_r["head"] == "$14.25" and "is-muted" in payg_r["headCls"]
    assert re.match(r"^API value · (3h 5\dm|4h)$", payg_r["sub"])
    assert payg_r["bars"] == []
    assert payg_r["note"] == "3 models"

    oc_r = by_key["opencode-provider:acme"]
    assert oc_r["head"] == "$6.50" and oc_r["sub"] == "Session" and oc_r["bars"] == []
    assert (
        oc_r["note"]
        == "Usage recorded by OpenCode. No provider allowance is connected."
    )


HEADLINE_TONE_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 6);
const rgb = (str) => parseColor(str).rgb;
const cards = [...document.querySelectorAll('#providerList .provider-item')];
report(cards.map(c => {
  const head = c.querySelector('.pc-head');
  const bars = [...c.querySelectorAll('.pc-bar')];
  return {
    key: c.dataset.key,
    level: c.dataset.level,
    head: head?.textContent,
    headClasses: head ? [...head.classList] : [],
    headColor: head ? rgb(getComputedStyle(head).color) : null,
    sub: c.querySelector('.pc-sub')?.textContent || null,
    bars: bars.map(b => ({
      limit: b.dataset.limit,
      classes: [...b.classList],
      fillColor: b.querySelector('.pc-fill') ? rgb(getComputedStyle(b.querySelector('.pc-fill')).backgroundColor) : null,
    })),
  };
}));
"""


@needs_chrome
@browser
@pytest.mark.parametrize("pref", ["light", "dark"])
def test_headline_follows_urgency_limit_key_fallback_and_tone_colors(tmp_path, pref):
    base = d2_report()
    wins_pair = lambda: [
        _window("5h", "5-hour window", 54.0, 2.2, pace=_pace("tight", 1.1, 1.1)),
        _window("weekly", "Weekly window", 39.0, 76.0, pace=_pace("safe", None, None)),
    ]
    # 1) urgency.limitKey overrides least-left (5h=54% beats weekly=39%), level=soon -> is-soon + dry in
    p_named = _provider(
        "named-soon", "Claude Code", "Max", wins_pair(), level="soon", text="dry in ~1h"
    )
    p_named["urgency"]["limitKey"] = "5h"
    # 2) no limitKey -> falls back to least-left (weekly=39%), level=warn -> is-warn + resets in
    p_fallback = _provider(
        "fallback-warn", "Codex", "Pro", wins_pair(), level="warn", text="resets in 3d"
    )
    p_fallback["urgency"]["limitKey"] = None
    # 3) level=out -> is-soon + "out · resets in ..."
    p_out = _provider(
        "out-prov",
        "OpenCode Go",
        "Go",
        [_window("5h", "5-hour window", 0.0, 2.0, pace=None)],
        level="out",
        text="out · resets in 2h",
    )
    p_out["urgency"]["limitKey"] = "5h"
    # 4) level=warn with drying limit -> sub-line "dry in ~Xh"
    p_warn = _provider(
        "warn-dry",
        "Warn Co",
        "Pro",
        [_window("weekly", "Weekly", 62.0, 100.0, pace=_pace("dry", 14.0, 86.0))],
        level="warn",
        text="dry in ~14h",
    )
    p_warn["urgency"]["limitKey"] = "weekly"
    # 5) level=ok -> healthy headline (no is-soon/is-warn/is-muted) + resets in + green color
    p_ok = _provider(
        "ok-prov",
        "Grok Build",
        "Heavy",
        [_window("weekly", "Weekly", 88.0, 120.0, pace=_pace("safe", None, None))],
        level="ok",
        text="resets in 5d",
    )
    p_ok["urgency"]["limitKey"] = "weekly"
    # 6) limitKey points to missing/unavailable window -> falls back to least-left measured
    p_missing_key = _provider(
        "missing-key",
        "Cursor",
        "Pro",
        [
            _window("5h", "5-hour window", None, None, unavailable=True, reason="Down"),
            _window(
                "weekly", "Weekly window", 72.0, 48.0, pace=_pace("safe", None, None)
            ),
        ],
        level="ok",
        text="resets in 2d",
    )
    p_missing_key["urgency"]["limitKey"] = "5h"

    base["providers"] = [p_named, p_fallback, p_out, p_warn, p_ok, p_missing_key]
    _rank(
        base,
        [
            "named-soon",
            "fallback-warn",
            "out-prov",
            "warn-dry",
            "ok-prov",
            "missing-key",
        ],
    )

    html = build_page(
        pref=pref,
        color_scheme=pref,
        report=base,
        probe=HEADLINE_TONE_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=760)
    by_key = {row["key"]: row for row in r}

    assert by_key["named-soon"]["head"] == "54% left"
    assert by_key["named-soon"]["sub"] == "dry in ~1h"
    assert "is-soon" in by_key["named-soon"]["headClasses"]

    assert by_key["fallback-warn"]["head"] == "39% left"
    assert re.match(r"^resets in 3d\b", by_key["fallback-warn"]["sub"])
    assert "is-warn" in by_key["fallback-warn"]["headClasses"]

    assert by_key["out-prov"]["head"] == "0% left"
    assert re.match(r"^out · resets in (1h 5\dm|2h)$", by_key["out-prov"]["sub"])
    assert "is-soon" in by_key["out-prov"]["headClasses"]

    assert by_key["warn-dry"]["head"] == "62% left"
    assert by_key["warn-dry"]["sub"] == "dry in ~14h"
    assert "is-warn" in by_key["warn-dry"]["headClasses"]

    assert by_key["ok-prov"]["head"] == "88% left"
    assert re.match(r"^resets in (4d 23h|5d)$", by_key["ok-prov"]["sub"])
    assert not (
        set(by_key["ok-prov"]["headClasses"]) & {"is-soon", "is-warn", "is-muted"}
    )

    assert by_key["missing-key"]["head"] == "72% left"

    # Colors: is-soon = red (r dominant), is-warn = amber (r >= g > b), otherwise = green (g > r)
    def is_red(rgb_val):
        return rgb_val[0] > rgb_val[1] and rgb_val[0] > rgb_val[2]

    def is_amber(rgb_val):
        return rgb_val[0] >= rgb_val[1] > rgb_val[2]

    def is_green(rgb_val):
        return rgb_val[1] > rgb_val[0] and rgb_val[1] > rgb_val[2]

    assert is_red(by_key["named-soon"]["headColor"])
    assert is_amber(by_key["warn-dry"]["headColor"])
    assert is_green(by_key["ok-prov"]["headColor"])
    assert is_red(by_key["named-soon"]["bars"][0]["fillColor"])
    assert is_green(by_key["named-soon"]["bars"][1]["fillColor"])
    assert is_amber(by_key["warn-dry"]["bars"][0]["fillColor"])


IDENTITY_PROBE = """
await until(() => document.querySelector('#providerList .provider-item'));
const cards = [...document.querySelectorAll('#providerList .provider-item')];
report({
  title: document.getElementById('providersTitle').textContent,
  sub: document.getElementById('providersSub').textContent,
  cards: cards.map(c => {
    const row = c.querySelector('button.provider-row');
    return {
      key: c.dataset.key,
      level: c.dataset.level,
      rowKey: row ? row.dataset.rowKey : null,
      name: c.querySelector('.pc-nameline .provider-name')?.textContent,
      neutralTags: [...c.querySelectorAll('.pc-nameline .acct-tag.neutral')].map(t => t.textContent),
      accentTags: [...c.querySelectorAll('.pc-nameline .acct-tag:not(.neutral)')].map(t => t.textContent),
      quiet: c.querySelector('.provider-sub')?.textContent || null,
      srOnly: [...c.querySelectorAll('.tile-ident > .sr-only')].map(s => s.textContent),
      limits: [...c.querySelectorAll('.pc-bar')].map(b => b.dataset.limit),
    };
  }),
});
"""


@needs_chrome
@browser
def test_card_identity_profile_tag_quiet_line_and_header_counts(tmp_path):
    base = d2_report()
    one = _provider(
        "claude-code-work",
        "Claude Code",
        "Claude Max",
        [
            _window(
                "credits",
                "Credits",
                75.0,
                24.0,
                unit="credits",
                remainingCredits=120,
                pace=_pace("safe", None, None),
            )
        ],
        level="soon",
        text="dry in ~1h",
        profile="Work",
        badge="Work",
        inUse=True,
    )
    one["displayRank"] = 0
    base["providers"] = [one]

    # Single provider, urgency order
    html1 = build_page(pref="light", report=base, probe=IDENTITY_PROBE, extra_css=FAST)
    r1 = probe(html1, 440, tmp_path, height=640)
    assert r1["title"] == "Active quotas"
    assert r1["sub"] == "1 provider · most urgent first"
    c1 = r1["cards"][0]
    assert (
        c1["key"] == "claude-code-work"
        and c1["rowKey"] == "claude-code-work"
        and c1["level"] == "soon"
    )
    assert c1["name"] == "Claude Code"
    assert c1["neutralTags"] == [
        "Work"
    ]  # profile shown once; matching badge not duplicated
    assert c1["accentTags"] == []
    assert c1["quiet"] == "Claude Max · in use · 120 credits left"
    assert c1["srOnly"] == ["Active now", "About to run out"]
    assert c1["limits"] == ["credits"]

    # Two providers with custom order (sent in custom order; displayRank ignored) + PAYG + distinct legacy badge
    two = _provider(
        "zcode",
        "Z.AI Coding Plan",
        "PAYG",
        [_window("weekly", "Weekly", 90.0, 72.0, pace=_pace("safe", None, None))],
        level="ok",
        text="resets in 3d",
        profile=None,
        badge="OpenCode",
        inUse=False,
    )
    two["displayRank"] = 1
    base["providers"] = [two, one]
    html2 = build_page(
        pref="light",
        report=base,
        init={"providerOrder": ["zcode", "claude-code-work"]},
        probe=IDENTITY_PROBE,
        extra_css=FAST,
    )
    r2 = probe(html2, 440, tmp_path, height=640)
    assert r2["sub"] == "2 providers · your order"
    assert [c["key"] for c in r2["cards"]] == ["zcode", "claude-code-work"]
    assert r2["cards"][0]["name"] == "Z.AI Coding Plan"
    assert r2["cards"][0]["accentTags"] == ["OpenCode"]
    assert r2["cards"][0]["quiet"] == "Pay as you go"


INTERACTION_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 3);
const items = () => [...document.querySelectorAll('#providerList .provider-item')];
const keys = () => items().map(el => el.dataset.key);
const first = items()[0];
const row = first.querySelector('button.provider-row');

const beforeClick = { open: first.classList.contains('open'), expanded: row.getAttribute('aria-expanded'), tag: row.tagName, type: row.getAttribute('type') };
row.click();
await wait(30);
const afterClick = { open: first.classList.contains('open'), expanded: row.getAttribute('aria-expanded') };
// Native button Enter semantics: a non-Alt Enter keydown keeps row expandable, and clicking toggles closed
row.focus();
row.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
row.click();
await wait(30);
const afterToggleOff = { open: first.classList.contains('open'), expanded: row.getAttribute('aria-expanded') };

const orderBefore = keys();
row.focus();
row.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', altKey: true, bubbles: true }));
await wait(40);
const orderAfterDown = keys();
const focusStays = document.activeElement.dataset.rowKey;
renderReport(state.report, false);
const subCustom = document.getElementById('providersSub').textContent;

const movedRow = document.querySelector('#providerList .provider-row[data-row-key="' + focusStays + '"]');
movedRow.focus();
movedRow.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', altKey: true, bubbles: true }));
await wait(40);
const orderAfterUp = keys();

report({
  beforeClick,
  afterClick,
  afterToggleOff,
  orderBefore,
  orderAfterDown,
  focusStays,
  subCustom,
  orderAfterUp,
  calls: window.__calls.filter(c => c[0] === 'save_provider_order'),
});
"""


@needs_chrome
@browser
def test_provider_card_expand_toggle_and_alt_arrow_reorder(tmp_path):
    html = build_page(
        pref="dark",
        color_scheme="dark",
        report=d2_report(),
        probe=INTERACTION_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)

    assert r["beforeClick"] == {
        "open": False,
        "expanded": "false",
        "tag": "BUTTON",
        "type": "button",
    }
    assert r["afterClick"] == {"open": True, "expanded": "true"}
    assert r["afterToggleOff"] == {"open": False, "expanded": "false"}

    before = r["orderBefore"]
    after_down = r["orderAfterDown"]
    assert (
        after_down[0] == before[1]
        and after_down[1] == before[0]
        and after_down[2:] == before[2:]
    )
    assert r["focusStays"] == before[0]
    assert r["subCustom"] == f"{len(before)} providers · your order"
    assert r["orderAfterUp"] == before
    assert r["calls"] == [
        ["save_provider_order", after_down],
        ["save_provider_order", before],
    ]


BRIDGE_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 10);
await wait(100);
const css = (el) => getComputedStyle(el);
const chev = (c) => css(c.querySelector('.chevron')).opacity;
const cards = [...document.querySelectorAll('#providerList .provider-item')];
report(cards.map(c => {
  const sub = c.querySelector('.provider-sub');
  const cs = css(c);
  return {
    key: c.dataset.key,
    level: c.dataset.level,
    calm: c.classList.contains('is-calm'),
    quiet: sub ? sub.textContent.trim() : null,
    quietShown: !!sub && css(sub).display !== 'none' && sub.getBoundingClientRect().height > 0,
    borderColor: cs.borderTopColor,
    bgImage: cs.backgroundImage,
    chevronAtRest: chev(c),
    srLevel: [...c.querySelectorAll('.tile-ident > .sr-only')].map(s => s.textContent),
  };
}));
"""


def _bridge_report() -> dict:
    """The report the desktop app itself builds in demo mode (no window needed)."""
    from spend_app.native_desktop import DemoClient
    from spend_app.wealthfront_window import DesktopBridge

    return DesktopBridge(DemoClient(), demo=True).fetch_usage("today", "all")["report"]


@needs_chrome
@browser
@pytest.mark.parametrize("pref", ["light", "dark"])
def test_every_demo_card_shows_its_plan_has_no_urgency_frame_and_hides_the_chevron(
    tmp_path, pref
):
    report = _bridge_report()
    html = build_page(
        pref=pref, color_scheme=pref, report=report, probe=BRIDGE_PROBE, extra_css=FAST
    )
    cards = probe(html, 440, tmp_path, height=640)
    plans = {
        "claude-code": "Claude Max",
        "claude-code-work": "Claude Max",
        "opencode-go": "Go",
        "opencode-go-2": "Go",
        "opencode": "Max",
        "codex": "ChatGPT Pro",
        "grok": "SuperGrok",
        "openrouter": "Pay as you go",
        "deepseek": "Pay as you go",
        "muse": "Power Usage",
    }
    assert [c["key"] for c in cards] and set(plans) == {c["key"] for c in cards}
    # calm and urgent cards alike show the quiet line (plan first), never a hidden or missing one
    assert any(c["calm"] for c in cards) and any(not c["calm"] for c in cards)
    for c in cards:
        assert c["quietShown"] is True, c
        assert c["quiet"].startswith(plans[c["key"]]), c
    # plain cards: the same border and no wash whatever the urgency; urgency stays in data-level
    # and in the accessible label
    assert len({c["borderColor"] for c in cards}) == 1, [
        c["borderColor"] for c in cards
    ]
    assert all(c["bgImage"] == "none" for c in cards), [c["bgImage"] for c in cards]
    assert {c["level"] for c in cards} >= {"soon", "warn", "ok", "balance"}
    soon = next(c for c in cards if c["level"] == "soon")
    assert "About to run out" in soon["srLevel"]
    # at rest the headline is the card's right edge: no chevron until hover, focus or expand
    assert all(float(c["chevronAtRest"]) == 0.0 for c in cards)


CHEVRON_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-row').length >= 3);
await wait(100);
const op = (el) => parseFloat(getComputedStyle(el.querySelector('.chevron')).opacity);
const item = (i) => document.querySelectorAll('#providerList .provider-item')[i];
const out = { rest: op(item(0)) };
const row = item(0).querySelector('.provider-row');
row.focus();
await wait(80);
out.focusVisible = row.matches(':focus-visible') ? op(item(0)) : 'not-focus-visible';
item(1).querySelector('.provider-row').click();
await wait(300);
out.expanded = op(item(1));
out.expandedRest = op(item(2));
report(out);
"""


@needs_chrome
@browser
def test_chevron_shows_when_expanded_and_stays_hidden_on_other_cards(tmp_path):
    html = build_page(
        pref="dark", report=_bridge_report(), probe=CHEVRON_PROBE, extra_css=FAST
    )
    r = probe(html, 440, tmp_path, height=640)
    assert r["rest"] == 0.0
    assert r["expanded"] > 0.5 and r["expandedRest"] == 0.0
    assert r["focusVisible"] in ("not-focus-visible",) or r["focusVisible"] > 0.5


ANNOUNCE_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 6);
const live = () => document.getElementById('liveRegion').textContent;
const move = async (key, k) => {
  const row = document.querySelector('#providerList .provider-row[data-row-key="' + key + '"]');
  row.focus();
  row.dispatchEvent(new KeyboardEvent('keydown', { key: k, altKey: true, bubbles: true }));
  await wait(120);
  return live();
};
const out = {};
out.work = await move('claude-code-work', 'ArrowUp');
out.personal = await move('claude-code', 'ArrowDown');
out.plain = await move('grok', 'ArrowDown');
report(out);
"""


@needs_chrome
@browser
def test_alt_arrow_announcement_names_the_profile_as_well_as_the_provider(tmp_path):
    report = d2_report("profiles")
    keys = [p["key"] for p in report["providers"]]
    assert len(keys) == 6
    html = build_page(
        pref="dark",
        report=report,
        probe=ANNOUNCE_PROBE,
        extra_css=FAST,
        motion="reduce",
    )
    r = probe(html, 440, tmp_path, height=640)
    # two profiles of one provider must not both announce as "Claude Code"
    assert r["work"] == "Claude Code, Work moved to position 3 of 6"
    assert r["personal"].startswith("Claude Code, ")
    assert r["personal"] != r["work"] and r["personal"].endswith(" of 6")
    assert r["plain"] == "Grok Build moved to position 6 of 6"


MIXED_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 1);
const c = document.querySelector('#providerList .provider-item');
report({
  head: c.querySelector('.pc-head').textContent,
  headCls: c.querySelector('.pc-head').className,
  sub: c.querySelector('.pc-sub')?.textContent,
  quiet: c.querySelector('.provider-sub')?.textContent,
  bars: [...c.querySelectorAll('.pc-bar')].map(b => b.dataset.limit),
  cols: c.querySelector('.pc-bars').style.gridTemplateColumns,
});
"""


@needs_chrome
@browser
def test_a_provider_with_both_a_balance_and_percent_limits_keeps_its_balance_visible(
    tmp_path,
):
    base = d2_report()
    mixed = _provider(
        "mixed",
        "Mixed AI",
        "Max",
        [
            _window("5h", "5-hour window", 60.0, 2.0, pace=_pace("safe", 9.0, None)),
            _window("balance", "Balance", None, None, unit="usd", remainingUsd=23.4),
        ],
        level="ok",
        text="resets in 2h",
    )
    mixed["displayRank"] = 0
    base["providers"] = [mixed]
    html = build_page(pref="light", report=base, probe=MIXED_PROBE, extra_css=FAST)
    r = probe(html, 440, tmp_path, height=640)
    # the limit stays the headline and gets its bar; the dollar balance rides in the quiet line
    assert r["head"] == "60% left" and "is-ok" in r["headCls"]
    assert r["bars"] == ["5h"]
    assert r["quiet"] == "Max · $23.40 left"


PINS_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 3);
const cards = [...document.querySelectorAll('#providerList .provider-item')];
const sh = document.querySelector('#providersCard > .sh');
report({
  titles: cards.map(c => c.querySelector('.provider-row').getAttribute('title')),
  levels: cards.map(c => c.dataset.level),
  labels: cards.map(c => [...c.querySelectorAll('.tile-ident > .sr-only')].map(s => s.textContent)),
  tooltip: sh.getAttribute('title'),
});
"""


@needs_chrome
@browser
def test_row_hover_summary_out_of_quota_label_and_header_guidance_are_pinned(tmp_path):
    base = d2_report()
    out = _provider(
        "out-ai",
        "Out AI",
        "Max",
        [_window("5h", "5-hour window", 0.0, 3.0, pace=None)],
        level="out",
        text="out · resets in 3h",
    )
    out["burn"] = {**out["burn"], "dayTokens": 0}
    nodata = copy.deepcopy(out)
    nodata.update(key="no-data-ai", name="No Data AI")
    nodata["urgency"] = {"level": "ok", "limitKey": "5h", "text": "resets in 3h"}
    nodata["burn"] = {**out["burn"], "dayTokens": None}
    some = copy.deepcopy(out)
    some.update(key="some-ai", name="Some AI")
    some["urgency"] = {"level": "ok", "limitKey": "5h", "text": "resets in 3h"}
    some["burn"] = {**out["burn"], "dayTokens": 2900000}
    base["providers"] = [out, nodata, some]
    _rank(base, ["out-ai", "no-data-ai", "some-ai"])
    html = build_page(pref="light", report=base, probe=PINS_PROBE, extra_css=FAST)
    r = probe(html, 440, tmp_path, height=640)
    assert r["levels"][0] == "out" and "Out of quota" in r["labels"][0]
    # the row's hover summary: tokens today, none recorded, or no data
    assert r["titles"][0] == "No tokens recorded today"
    assert r["titles"][1] == "No token data for today"
    assert re.fullmatch(r"Today: [\d.]+[KMB]? tokens", r["titles"][2]), r["titles"][2]
    # the header tooltip carries the guidance the hint line used to
    assert "Alt+Up" in r["tooltip"] and "Alt+Down" in r["tooltip"]
    assert "Drag to sort" in r["tooltip"] and "tokens and models" in r["tooltip"]
