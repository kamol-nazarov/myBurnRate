"""The 440 x 640 full window: limits first, provider cards, profiles and states, light and dark."""

from __future__ import annotations

import re

import pytest

from spend_app.wealthfront_window import merge_provider_entries
from tests_spend.d2_fixtures import d2_report
from tests_spend.test_h9_desktop_analytics import _h9_api_js
from tests_spend.test_wealthfront_ui import (
    FAST,
    build_page,
    needs_chrome,
    probe,
)

browser = pytest.mark.browser


def test_disabled_profile_hides_local_capacity_and_history_from_live_providers():
    report = {
        "tools": [
            {"key": "claude-code", "tokens": 17},
            {"key": "claude-code-work", "tokens": 23},
        ]
    }
    hud = {
        "capacity": [
            {"providerKey": "claude-code", "rows": [{"source": "sync:desk:usage"}]}
        ]
    }
    connections = [
        {
            "source": "claude_local",
            "profiles": [
                {"key": "default", "state": "disabled"},
                {"key": "claude-code-work", "state": "receiving"},
            ],
        }
    ]
    scopes = {"connections": connections, "local_machine_id": "desk"}
    assert [
        row["key"] for row in merge_provider_entries(report, hud=hud, **scopes)
    ] == ["claude-code-work"]
    assert report["tools"][0] == {"key": "claude-code", "tokens": 17}
    hud["capacity"][0]["rows"][0]["source"] = "sync:laptop:usage"
    assert {
        row["key"] for row in merge_provider_entries(report, hud=hud, **scopes)
    } == {"claude-code", "claude-code-work"}
    assert [
        row["key"]
        for row in merge_provider_entries(report, hud=hud, machine="desk", **scopes)
    ] == ["claude-code-work"]


def test_removed_profile_does_not_reappear_from_cached_quota_or_old_usage():
    report = {"tools": [{"key": "claude-code-work", "tokens": 23}]}
    hud = {
        "capacity": [
            {"providerKey": "claude-code-work", "rows": [{"source": "sync:desk:usage"}]}
        ]
    }
    connections = [
        {
            "source": "claude_local",
            "profiles": [{"key": "default", "state": "receiving"}],
            "removedProfileKeys": ["claude-code-work"],
        }
    ]
    assert (
        merge_provider_entries(
            report, hud=hud, connections=connections, local_machine_id="desk"
        )
        == []
    )
    connections[0]["profiles"].append({"key": "claude-code-work", "state": "receiving"})
    assert [
        p["key"]
        for p in merge_provider_entries(
            report, hud=hud, connections=connections, local_machine_id="desk"
        )
    ] == ["claude-code-work"]


@needs_chrome
@browser
def test_configured_codex_speed_is_labeled_as_local_preference(tmp_path):
    report = d2_report()
    for provider in report["providers"]:
        provider["configuredSpeed"] = "ultrafast"
    script = """
await until(() => document.querySelector('.provider-speed'));
report([...document.querySelectorAll('.provider-speed')].map(row => [
  row.closest('.provider-item').dataset.key, row.textContent.trim(),
  row.getBoundingClientRect().right <= window.innerWidth,
]));
"""
    html = build_page(report=report, pref="dark", probe=script, extra_css=FAST)
    assert probe(html, 380, tmp_path, height=520) == [
        ["codex", "Ultrafast · configured on this PC", True]
    ]


LIMITS_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 5);
const groups = [...document.querySelectorAll('#providerList .provider-item')];
const text = (el, sel) => { const n = el ? el.querySelector(sel) : null; return n ? n.textContent.trim().replace(/\\s+/g, ' ') : null; };
const bar = (g, key) => g.querySelector('.pc-bar[data-limit="' + key + '"]');
const readBar = (b) => b ? {
  name: text(b, '.pc-bn'),
  pct: text(b, '.pc-bp'),
  width: b.querySelector('.pc-fill') ? b.querySelector('.pc-fill').style.width : null,
  styleAttr: b.querySelector('.pc-fill') ? b.querySelector('.pc-fill').getAttribute('style') : null,
  title: b.getAttribute('title'),
  aria: b.getAttribute('aria-label'),
  role: b.getAttribute('role'),
  cls: b.className,
} : null;
const urgencySr = (g) => {
  const spans = [...g.querySelectorAll('.tile-ident > .sr-only')].map(s => s.textContent.trim()).filter(t => t !== 'Active now');
  return spans[0] || null;
};
const claude = groups[0];
report({
  order: groups.map(g => g.dataset.key),
  levels: groups.map(g => g.dataset.level),
  titles: groups.map(g => text(g, '.provider-name')),
  srUrgency: groups.map(urgencySr),
  heads: groups.map(g => ({
    text: text(g, '.pc-head'),
    sub: text(g, '.pc-sub'),
    cls: g.querySelector('.pc-head') ? g.querySelector('.pc-head').className : null,
  })),
  claude5h: readBar(bar(claude, '5h')),
  claudeWeekly: readBar(bar(claude, 'weekly')),
  go: [...groups[2].querySelectorAll('.pc-bar')].map(b => [text(b, '.pc-bn'), text(b, '.pc-bp'), b.getAttribute('title'), b.classList.contains('is-warn')]),
  grok: [text(groups[3], '.pc-bn'), text(groups[3], '.pc-bp'), groups[3].querySelector('.pc-bar').getAttribute('title')],
  balance: {
    head: text(groups[4], '.pc-head'),
    sub: text(groups[4], '.pc-sub'),
    bars: groups[4].querySelectorAll('.pc-bar').length,
  },
  plans: [...document.querySelectorAll('#plansList li')].map(li => li.children[0].textContent + ' | ' + li.children[1].textContent),
  logos: groups.map(g => {
    const chip = g.querySelector('.provider-row .brand-chip');
    return { sym: chip && chip.querySelector('use').getAttribute('href'), letters: chip ? chip.textContent.trim() : null };
  }),
  monograms: document.querySelectorAll('.mono').length,
  titleText: document.getElementById('providersTitle').textContent,
  subText: document.getElementById('providersSub').textContent,
  obsoleteAbsent: ['#providersHint', '#limitTicks', '#limitLegend'].every(s => !document.querySelector(s)),
});
"""


@needs_chrome
@browser
@pytest.mark.parametrize("pref", ["light", "dark"])
def test_limits_follow_the_contract_with_real_logos_and_level_bars(tmp_path, pref):
    html = build_page(
        pref=pref,
        color_scheme=pref,
        report=d2_report(),
        probe=LIMITS_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)

    # most urgent first: soon, then warn by hours to dry (14h before 32h), ok, then the balance
    assert r["order"] == ["claude-code", "codex", "opencode-go", "grok", "openrouter"]
    assert r["levels"] == ["soon", "warn", "warn", "ok", "balance"]
    assert r["titles"] == [
        "Claude Code",
        "Codex",
        "OpenCode Go",
        "Grok Build",
        "OpenRouter",
    ]
    assert r["srUrgency"] == [
        "About to run out",
        "Dry before refill",
        "Dry before refill",
        None,
        None,
    ]
    assert r["titleText"] == "Active quotas"
    assert r["subText"] == "5 providers · most urgent first"
    assert r["obsoleteAbsent"] is True

    # card headlines follow urgency.limitKey or least-left fallback, with urgency.level tone
    assert (
        r["heads"][0]["text"] == "39% left"
        and r["heads"][0]["sub"] == "dry in ~27h"
        and "is-soon" in r["heads"][0]["cls"]
    )
    assert (
        r["heads"][1]["text"] == "62% left"
        and r["heads"][1]["sub"] == "dry in ~14h"
        and "is-warn" in r["heads"][1]["cls"]
    )
    assert (
        r["heads"][2]["text"] == "46% left"
        and re.match(r"^resets in (11d 23h|12d)$", r["heads"][2]["sub"])
        and "is-warn" in r["heads"][2]["cls"]
    )
    assert r["heads"][3]["text"] == "88% left" and re.match(
        r"^resets in (4d 23h|5d)$", r["heads"][3]["sub"]
    )
    assert (
        "is-soon" not in r["heads"][3]["cls"] and "is-warn" not in r["heads"][3]["cls"]
    )

    c = r["claude5h"]
    assert (
        c["name"] == "5-hour"
        and c["pct"] == "54%"
        and c["width"] == "54%"
        and c["styleAttr"] == "width:54.0%"
    )
    assert (
        c["role"] == "img"
        and c["title"] == c["aria"] == "5-hour: 54% left. Dry in ~1h · refills in 2h"
    )
    assert "is-soon" in c["cls"]
    assert (
        r["claudeWeekly"]["title"]
        == r["claudeWeekly"]["aria"]
        == "Weekly: 39% left. Dry in ~27h · refills in 3d"
    )
    assert "is-warn" in r["claudeWeekly"]["cls"]
    assert r["go"] == [
        ["5-hour", "69%", "5-hour: 69% left. Refills in 1h", False],
        ["Weekly", "56%", "Weekly: 56% left. Dry in ~32h · refills in 2d", True],
        ["Monthly", "46%", "Monthly: 46% left. Refills in 12d", False],
    ]
    assert r["grok"] == ["Weekly", "88%", "Weekly: 88% left. Refills in 5d"]
    assert r["balance"] == {
        "head": "$23.40 left",
        "sub": "~42d at recent pace",
        "bars": 0,
    }
    assert r["plans"] == [
        "Claude Code | Claude Max",
        "Codex | ChatGPT Pro",
        "OpenCode Go | Go",
        "Grok Build | SuperGrok Heavy",
    ]
    # the real provider logos, never letters
    assert [x["sym"] for x in r["logos"]] == [
        "#claude",
        "#codex",
        "#opencode",
        "#grok",
        "#openrouter",
    ]
    assert all(x["letters"] == "" for x in r["logos"])
    assert r["monograms"] == 0


OLD_SERVICE_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 5);
const g = [...document.querySelectorAll('#providerList .provider-item')];
const srUrgencyCount = g.reduce((n, x) => n + [...x.querySelectorAll('.tile-ident > .sr-only')].filter(s => s.textContent.trim() !== 'Active now').length, 0);
report({
  order: g.map(x => x.dataset.key),
  tags: document.querySelectorAll('#providerList .tag').length + srUrgencyCount,
  drySub: [...document.querySelectorAll('#providerList .pc-sub')].filter(s => s.textContent.startsWith('dry in')).length,
  dryBar: [...document.querySelectorAll('#providerList .pc-bar')].filter(b => /Dry in ~/.test(b.getAttribute('title') || '')).length,
  note: g[0].querySelector('.pc-bar').getAttribute('title'),
  titles: g.map(x => x.querySelector('.provider-name').textContent),
  balanceHead: g[4].querySelector('.pc-head').textContent,
  balanceSub: g[4].querySelector('.pc-sub').textContent,
  sub: document.getElementById('providersSub').textContent,
  heads: g.map(x => x.querySelector('.pc-head').textContent),
  barCounts: g.map(x => x.querySelectorAll('.pc-bar').length),
  barLimits: g.map(x => [...x.querySelectorAll('.pc-bar')].map(b => b.dataset.limit)),
  fills: g.map(x => [...x.querySelectorAll('.pc-bar .pc-fill')].map(f => f.style.width)),
  pcts: g.map(x => [...x.querySelectorAll('.pc-bar .pc-bp')].map(b => b.textContent)),
});
"""


@needs_chrome
@browser
def test_an_older_service_without_the_contract_fields_still_renders(tmp_path):
    html = build_page(
        pref="light",
        report=d2_report("old-service"),
        probe=OLD_SERVICE_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)
    # nothing derived: no urgency tags, no derived dry forecasts, the existing forecast text shown as is, service order kept
    assert r["order"] == ["claude-code", "codex", "opencode-go", "grok", "openrouter"]
    assert r["tags"] == 0 and r["drySub"] == 0 and r["dryBar"] == 0
    assert (
        r["note"]
        == "5-hour: 54% left. Refills in 2h · Runs dry in about 1h at this pace"
    )
    assert r["balanceHead"] == "$23.40 left"
    assert r["balanceSub"] == "Runway ~42d at recent pace"
    assert r["sub"] == "5 providers · your order"
    # structure, not wording: one headline per card and one bar per percent limit, widths = share left
    report = d2_report("old-service")
    pct = [
        [w for w in p["windows"] if w.get("unit") != "usd"] for p in report["providers"]
    ]
    assert r["barCounts"] == [len(ws) for ws in pct]
    assert r["barLimits"] == [[w["limitKey"] for w in ws] for ws in pct]
    assert r["fills"] == [[f"{w['remainingPct']:g}%" for w in ws] for ws in pct]
    assert r["pcts"] == [[f"{round(w['remainingPct'])}%" for w in ws] for ws in pct]
    assert [h for h, ws in zip(r["heads"], pct) if ws] and all(
        re.fullmatch(r"\d+% left", h) for h, ws in zip(r["heads"], pct) if ws
    )
    assert r["heads"][4] == "$23.40 left" and r["barCounts"][4] == 0


PROFILES_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 6);
const g = [...document.querySelectorAll('#providerList .provider-item')];
report({
  titles: g.map(x => x.querySelector('.provider-name').textContent),
  profiles: g.map(x => (x.querySelector('.acct-tag.neutral') || {}).textContent || null),
  keys: g.map(x => x.dataset.key),
  badges: g.map(x => (x.querySelector('.acct-tag:not(.neutral)') || {}).textContent || null),
  sub: document.getElementById('providersSub').textContent,
  logos: g.filter(x => x.dataset.key.startsWith('claude-code')).map(x => x.querySelector('.brand-chip use').getAttribute('href')),
});
"""


@needs_chrome
@browser
def test_two_profiles_of_one_provider_get_one_group_each_ordered_by_display_rank(
    tmp_path,
):
    html = build_page(
        pref="dark",
        color_scheme="dark",
        report=d2_report("profiles"),
        probe=PROFILES_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)
    by_key = dict(zip(r["keys"], zip(r["titles"], r["profiles"])))
    assert by_key["claude-code"] == ("Claude Code", "Personal")
    assert by_key["claude-code-work"] == ("Claude Code", "Work")
    # the service's displayRank decides: the healthy Work profile does not jump ahead of Codex or OpenCode Go
    assert r["keys"] == [
        "claude-code",
        "codex",
        "opencode-go",
        "claude-code-work",
        "grok",
        "openrouter",
    ]
    assert r["sub"] == "6 providers · most urgent first"
    assert r["badges"].count(None) == len(r["badges"])
    assert r["logos"] == ["#claude", "#claude"]


ORDER_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 3);
const g = [...document.querySelectorAll('#providerList .provider-item')];
report({ keys: g.map(x => x.dataset.key), levels: g.map(x => x.dataset.level), sub: document.getElementById('providersSub').textContent });
"""


@needs_chrome
@browser
def test_a_more_urgent_provider_is_never_behind_a_healthy_profile(tmp_path):
    """Claude Primary out, Claude Work ok, Codex soon must render out, soon, ok."""
    html = build_page(
        pref="light",
        report=d2_report("mixed-profiles"),
        probe=ORDER_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)
    assert r["keys"] == ["claude-code", "codex", "claude-code-work"]
    assert r["levels"] == ["out", "soon", "ok"]
    assert r["sub"] == "3 providers · most urgent first"


@needs_chrome
@browser
def test_a_saved_custom_order_beats_display_rank(tmp_path):
    report = d2_report("profiles")
    service_order = [p["key"] for p in report["providers"]]
    html = build_page(
        pref="light",
        report=report,
        init={"providerOrder": service_order},
        probe=ORDER_PROBE.replace(">= 3", ">= 6"),
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)
    assert r["keys"] == service_order and r["keys"] != sorted(
        service_order,
        key=lambda k: {p["key"]: p["displayRank"] for p in report["providers"]}[k],
    )
    assert r["sub"] == "6 providers · your order"


@needs_chrome
@browser
def test_without_display_rank_the_service_order_is_kept(tmp_path):
    report = d2_report("mixed-profiles")
    for prov in report["providers"]:
        del prov["displayRank"]
    html = build_page(pref="light", report=report, probe=ORDER_PROBE, extra_css=FAST)
    r = probe(html, 440, tmp_path, height=640)
    assert r["keys"] == [
        "claude-code",
        "claude-code-work",
        "codex",
    ]  # as sent: the page does not sort on its own
    assert r["sub"] == "3 providers · your order"


LANE_STATES_PROBE = """
await until(() => document.querySelectorAll('#providerList .pc-bar').length >= 5);
const bar = (key) => document.querySelector('#providerList .pc-bar[data-limit="' + key + '"]');
const read = (key) => {
  const b = bar(key);
  const fill = b.querySelector('.pc-fill');
  return {
    pct: b.querySelector('.pc-bp').textContent,
    fillWidth: fill ? fill.style.width : null,
    styleAttr: fill ? fill.getAttribute('style') : null,
    soon: b.classList.contains('is-soon'),
    warn: b.classList.contains('is-warn'),
    muted: b.classList.contains('is-muted'),
    title: b.getAttribute('title'),
    label: b.getAttribute('aria-label'),
  };
};
const card = document.querySelector('#providerList .provider-item');
report({
  none: read('5h'), stale: read('weekly'), out: read('monthly'), safe: read('credits'), outDry: read('extra'),
  head: card.querySelector('.pc-head').textContent,
  headSoon: card.querySelector('.pc-head').classList.contains('is-soon'),
  sub: card.querySelector('.pc-sub').textContent,
});
"""


@needs_chrome
@browser
@pytest.mark.parametrize("pref", ["light", "dark"])
def test_bars_make_no_pace_claim_without_a_forecast_and_flag_exhausted_limits(
    tmp_path, pref
):
    html = build_page(
        pref=pref,
        color_scheme=pref,
        report=d2_report("lane-states"),
        probe=LANE_STATES_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)

    # no forecast, and a stale one: level bar at remaining%, refill text without pace claim, no dry/warn tone
    for case in ("none", "stale"):
        b = r[case]
        assert not b["soon"] and not b["warn"] and not b["muted"], (case, b)
        assert b["title"] == b["label"], (case, b)
        assert "pace unknown" not in b["title"] and "Dry in" not in b["title"], (
            case,
            b,
        )
    assert (
        r["none"]["pct"] == "40%"
        and r["none"]["fillWidth"] == "40%"
        and r["none"]["styleAttr"] == "width:40.0%"
    )
    assert (
        r["stale"]["pct"] == "35%"
        and r["stale"]["fillWidth"] == "35%"
        and r["stale"]["styleAttr"] == "width:35.0%"
    )
    assert (
        r["none"]["title"] == "5-hour: 40% left. Refills in 3h · no pace forecast yet"
    )
    assert (
        r["stale"]["title"] == "Weekly: 35% left. Refills in 3d · no pace forecast yet"
    )

    # exhausted: 0% left, is-soon tone, label and title report Out · refills in ...
    for case in ("out", "outDry"):
        b = r[case]
        assert b["pct"] == "0%" and b["fillWidth"] == "0%" and b["soon"] is True, (
            case,
            b,
        )
        assert (
            b["title"] == b["label"]
            and "0% left" in b["label"]
            and "Out · refills in " in b["label"]
        ), (case, b)
    assert r["out"]["title"] == "Monthly: 0% left. Out · refills in 24h"
    assert (
        r["head"] == "0% left"
        and r["headSoon"] is True
        and re.match(r"^out · resets in (23h 59m|24h)$", r["sub"])
    )

    # a forecast that says it lasts (even with numeric hours) stays healthy without a dry or unknown-pace note
    safe = r["safe"]
    assert safe["pct"] == "70%" and safe["fillWidth"] == "70%"
    assert not safe["soon"] and not safe["warn"] and not safe["muted"]
    assert safe["title"] == safe["label"] == "Safe numeric: 70% left. Refills in 10h"


STATES_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 5);
const codex = [...document.querySelectorAll('#providerList .provider-item')].find(g => g.dataset.key === 'codex');
const bar = codex.querySelector('.pc-bar');
const urgencySr = [...codex.querySelectorAll('.tile-ident > .sr-only')].filter(s => s.textContent.trim() !== 'Active now');
report({
  muted: bar.classList.contains('is-muted'),
  name: bar.querySelector('.pc-bn').textContent,
  pct: bar.querySelector('.pc-bp').textContent,
  hasFill: !!bar.querySelector('.pc-fill'),
  title: bar.getAttribute('title'),
  aria: bar.getAttribute('aria-label'),
  head: codex.querySelector('.pc-head').textContent,
  headMuted: codex.querySelector('.pc-head').classList.contains('is-muted'),
  sub: codex.querySelector('.pc-sub').textContent,
  urgencyCount: urgencySr.length,
  level: codex.dataset.level,
});
"""


@needs_chrome
@browser
def test_an_unavailable_provider_is_a_muted_bar_with_its_reason(tmp_path):
    html = build_page(
        pref="light",
        report=d2_report("unavailable"),
        probe=STATES_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)
    assert r == {
        "muted": True,
        "name": "Weekly",
        "pct": "—",
        "hasFill": False,
        "title": "Weekly: Sign in to Codex to read limits",
        "aria": "Weekly: Sign in to Codex to read limits",
        "head": "—",
        "headMuted": True,
        "sub": "Sign in to Codex to read limits",
        "urgencyCount": 0,
        "level": "idle",
    }


EMPTY_PROBE = """
await until(() => document.querySelector('#providerList .limits-empty'));
const card = document.querySelector('#providerList .limits-empty');
const btn = card.querySelector('button');
const rows = [...document.querySelectorAll('#providerList .provider-item')];
const out = {
  title: card.querySelector('b').textContent,
  button: btn.textContent,
  buttonClass: btn.className,
  sub: card.querySelector('span').textContent,
  groups: rows.length,
  mutedBars: document.querySelectorAll('#providerList .pc-bar.is-muted').length,
  heads: [...new Set([...document.querySelectorAll('#providerList .pc-head.is-muted')].map(n => n.textContent))],
  reasons: [...new Set([...document.querySelectorAll('#providerList .pc-sub')].map(n => n.textContent))],
  barTitles: [...new Set([...document.querySelectorAll('#providerList .pc-bar.is-muted')].map(b => b.getAttribute('title')))],
  ticksGone: !document.getElementById('limitTicks'),
  legendGone: !document.getElementById('limitLegend'),
};
btn.click();
await until(() => state.settingsOpen);
out.settingsOpen = state.settingsOpen;
out.settingsTab = state.settingsTab;
report(out);
"""


@needs_chrome
@browser
def test_connected_but_idle_sources_wait_for_readings_with_add_a_source_as_a_link(
    tmp_path,
):
    html = build_page(
        pref="light", report=d2_report("no-limits"), probe=EMPTY_PROBE, extra_css=FAST
    )
    r = probe(html, 440, tmp_path, height=640)
    assert r == {
        "title": "Waiting for the first readings",
        "button": "Add a source",
        "buttonClass": "limits-empty-link",
        "sub": "Limits show here as each source reports.",
        "groups": 5,
        "mutedBars": 5,
        "heads": ["—"],
        "reasons": ["Waiting for fresh reading"],
        "barTitles": ["Idle: Waiting for fresh reading"],
        "ticksGone": True,
        "legendGone": True,
        "settingsOpen": True,
        "settingsTab": "sources",
    }


SUMMARY_ONLY_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 5);
const heads = [...document.querySelectorAll('#providerList .provider-item .pc-head')];
report({
  empty: !!document.querySelector('#providerList .limits-empty'),
  heads: heads.length,
  first: heads[0].textContent,
  bars: document.querySelectorAll('#providerList .pc-bar').length,
});
"""


@needs_chrome
@browser
def test_an_older_service_headline_without_windows_is_a_headline_card_not_an_empty_card(
    tmp_path,
):
    html = build_page(
        pref="light",
        report=d2_report("summary-only"),
        probe=SUMMARY_ONLY_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)
    assert r == {"empty": False, "heads": 5, "first": "54% left", "bars": 0}


PLANS_PROBE = """
await until(() => !document.getElementById('h9AnalyticsSection').hidden);
document.querySelector('#viewNavBar [data-view="plans"]').click();
await wait(40);
const rows = () => [...document.querySelectorAll('#plansList li')].map(li => li.children[0].textContent + ' | ' + li.children[1].textContent);
report({ rows: rows(), sub: document.getElementById('plansSub').textContent, shown: getComputedStyle(document.getElementById('plansCard')).display });
"""


@needs_chrome
@browser
def test_plans_show_their_price_from_the_analytics_summary(tmp_path):
    api_js = (
        _h9_api_js()
        + """
    var __sum = api.fetch_analytics_summary;
    api.fetch_analytics_summary = async function () {
      var res = await __sum.apply(null, arguments);
      res.summary.subscriptions = [
        { name: "Claude Max 20x", toolKey: "claude-code", amountUsd: 200, cadence: "monthly", planState: "paid" },
        { name: "ChatGPT Pro", toolKey: "codex", amountUsd: 200, cadence: "monthly", planState: "paid" },
        { name: "Cursor annual", toolKey: "cursor", amountUsd: 192.5, cadence: "annual", planState: "paid" },
        { name: "Grok free", toolKey: "grok", amountUsd: null, cadence: "monthly", planState: "no paid plan" },
      ];
      return res;
    };
    """
    )
    html = build_page(
        pref="light",
        report=d2_report(),
        api_js=api_js,
        probe=PLANS_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)
    assert r["rows"] == [
        "Claude Max 20x | $200/mo",
        "ChatGPT Pro | $200/mo",
        "Cursor annual | $192.50/yr",
        "Grok free | no paid plan",
    ]
    assert r["sub"].endswith("accrued this period") and r["shown"] != "none"


PLAN_SETTINGS_API = """
const testPlans = { plans: [], authority: "local", today: "2026-09-20",
    tools: ["codex", "claude-code"], cadences: ["monthly", "annual"] };
let rejectFirst = true;
window.planChanges = [];
api.get_plan_settings = async () => ({ok: true, result: structuredClone(testPlans)});
api.change_plan = async (authority, body) => {
  window.planChanges.push({ authority, ...body });
  if (rejectFirst) { rejectFirst = false; return {ok: false, error: "Please retry"}; }
  if (body.operation === "add") {
    testPlans.plans = [{ id: 8, version: 1, terms: [{ id: 17, status: "active", ...body.values }] }];
  } else if (body.preview) {
    return {ok: true, result: { from: "2026-09-01", through: "2026-09-20", before_usd: "10", after_usd: "12", preview_token: "preview" }};
  } else if (body.operation === "end") {
    testPlans.plans[0].terms[0].status = "ended";
  }
  return {ok: true, result: {id: 8, version: 2}};
};
"""


PLAN_SETTINGS_PROBE = """
const byId = id => document.getElementById(id);
const pick = selector => document.querySelector(selector);
const submit = () => byId('planEditor').requestSubmit();
await until(() => !byId('managePlansBtn').hidden);
const out = { inferredPlans: document.querySelectorAll('#plansList li').length };
byId('managePlansBtn').click();
await until(() => byId('addPlanBtn'));
byId('addPlanBtn').click();
pick('#planEditor [name=name]').value = 'Synthetic Plan';
pick('#planEditor [name=amount_usd]').value = '18.25';
pick('#planEditor [name=start_date]').value = '2026-09-01';
submit();
await until(() => pick('#sheetBody [role=alert]')?.textContent === 'Please retry');
out.retainedPrice = pick('#planEditor [name=amount_usd]').value;
submit();
await until(() => pick('[data-plan-action=end]'));
out.savedPlan = byId('sheetBody').textContent.includes('Synthetic Plan');
out.reusedRequest = window.planChanges[0].request_id === window.planChanges[1].request_id;
pick('#sheetBody details').open = true;
pick('[data-plan-action=correct]').click();
pick('#planEditor [name=name]').value = 'Corrected Plan';
submit();
await until(() => pick('#planEditor [type=submit]')?.textContent === 'Confirm correction');
out.preview = byId('planEditor').textContent.includes('Accrued cost $10 → $12');
submit();
await until(() => pick('[data-plan-action=end]'));
pick('[data-plan-action=end]').click();
submit();
await until(() => byId('endedPlans'));
out.historyPreserved = byId('endedPlans').textContent.includes('Synthetic Plan') && !byId('endedPlans').open;
out.requests = window.planChanges;
out.hiddenProviders = getNormalizedProviders({providers: [], providersAuthoritative: true, tools: [{key: 'codex'}]}).length;
report(out);
"""


@needs_chrome
@browser
def test_manage_plans_uses_configured_terms_and_preserves_draft_on_retry(tmp_path):
    html = build_page(
        pref="dark",
        report=d2_report(),
        init={"demo": False},
        api_js=PLAN_SETTINGS_API,
        probe=PLAN_SETTINGS_PROBE,
        extra_css=FAST,
    )
    result = probe(html, 380, tmp_path, height=520)
    assert result["inferredPlans"] == result["hiddenProviders"] == 0
    assert result["retainedPrice"] == "18.25"
    assert all(
        result[key]
        for key in ("savedPlan", "reusedRequest", "preview", "historyPreserved")
    )
    add, retry, preview, correction, end = result["requests"]
    assert add == retry
    assert add["authority"] == "local" and add["values"]["amount_usd"] == "18.25"
    assert preview["preview"] is True and preview["term_id"] == 17
    assert correction["confirmed"] is True and correction["preview_token"] == "preview"
    assert correction["values"]["name"] == "Corrected Plan"
    assert (
        end["operation"],
        end["plan_id"],
        end["expected_version"],
        end["end_date"],
    ) == ("end", 8, 1, "2026-09-20")


LOADING_PROBE = """
await wait(120);
report({
  skeleton: !!document.querySelector('#providerList .limits-skel'),
  status: (document.querySelector('#providerList .limits-skel .sr-only') || {}).textContent,
  heroLoading: document.getElementById('heroSection').classList.contains('is-loading'),
  heroBusy: document.getElementById('heroSection').getAttribute('aria-busy'),
  ticksGone: !document.getElementById('limitTicks'),
  legendGone: !document.getElementById('limitLegend'),
  fakeValues: document.querySelectorAll('#providerList .pc-bp, #providerList .pc-head, #providerList .provider-name').length,
});
"""


@needs_chrome
@browser
def test_loading_shows_skeletons_and_no_invented_values(tmp_path):
    api_js = "api.fetch_usage = function () { return new Promise(function () {}); };"
    html = build_page(pref="light", api_js=api_js, probe=LOADING_PROBE, extra_css=FAST)
    r = probe(html, 440, tmp_path, height=640)
    assert r == {
        "skeleton": True,
        "status": "Loading your AI providers…",
        "heroLoading": True,
        "heroBusy": "true",
        "ticksGone": True,
        "legendGone": True,
        "fakeValues": 0,
    }


ERROR_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 5);
const banner = document.getElementById('errorBanner');
const before = { hidden: banner.hidden, stale: document.getElementById('sectionStack').classList.contains('is-stale') };
window.__fail = { ok: false, error: "Can't reach the hub. Error NET-001" };
await loadUsage(true, false);
await wait(30);
const during = {
  hidden: banner.hidden,
  message: banner.querySelector('span').textContent,
  code: banner.querySelector('code').textContent,
  note: banner.querySelector('small').textContent,
  role: banner.getAttribute('role'),
  stale: document.getElementById('sectionStack').classList.contains('is-stale'),
  groupsKept: document.querySelectorAll('#providerList .provider-item').length,
  pill: document.getElementById('liveText').textContent,
  hubAddress: /https?:|\\d+\\.\\d+\\.\\d+\\.\\d+/.test(banner.textContent),
};
window.__fail = { ok: false, error: 'Usage service stopped', code: 'SVC-210' };
await loadUsage(true, false);
await wait(30);
const coded = { message: banner.querySelector('span').textContent, code: banner.querySelector('code').textContent };
window.__fail = null;
await loadUsage(true, false);
await wait(30);
report({ before, during, coded, after: { hidden: banner.hidden, stale: document.getElementById('sectionStack').classList.contains('is-stale') } });
"""


@needs_chrome
@browser
def test_a_failed_refresh_shows_the_message_and_code_and_marks_values_stale(tmp_path):
    api_js = """
    var __usage = api.fetch_usage;
    api.fetch_usage = async function () { return window.__fail ? window.__fail : __usage.apply(null, arguments); };
    """
    html = build_page(
        pref="dark",
        color_scheme="dark",
        report=d2_report(),
        api_js=api_js,
        probe=ERROR_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)
    assert r["before"] == {"hidden": True, "stale": False}
    d = r["during"]
    assert d["hidden"] is False and d["role"] == "alert"
    assert d["message"] == "Can't reach the hub." and d["code"] == "NET-001"
    assert d["note"] == "Showing the last known values."
    assert d["stale"] is True and d["groupsKept"] == 5
    assert d["pill"] == "Unavailable"
    assert d["hubAddress"] is False
    assert r["coded"] == {"message": "Usage service stopped", "code": "SVC-210"}
    assert r["after"] == {"hidden": True, "stale": False}


WINDOW_BUTTONS_PROBE = """
await until(() => document.querySelector('.provider-row'));
const top = [...document.querySelectorAll('.top-actions button')].map(b => b.id);
const foot = [...document.querySelectorAll('#opsBar button')].map(b => b.id);
document.getElementById('tabBtn').click();
document.getElementById('pinBtn').click();
await wait(40);
report({ top, foot, calls: window.__calls.map(c => c[0]).filter(n => ['show_tab', 'minimize_window', 'set_topmost'].includes(n)) });
"""


@needs_chrome
@browser
def test_title_bar_shrinks_to_the_tab_and_the_pin_lives_in_the_footer(tmp_path):
    api_js = """
    api.show_tab = async function () { window.__calls.push(['show_tab']); return { ok: true }; };
    api.minimize_window = function () { window.__calls.push(['minimize_window']); };
    api.set_topmost = async function (v) { window.__calls.push(['set_topmost', v]); return { ok: true, topmost: v }; };
    """
    html = build_page(
        pref="light", api_js=api_js, probe=WINDOW_BUTTONS_PROBE, extra_css=FAST
    )
    r = probe(html, 440, tmp_path, height=640)
    assert r["top"] == ["refreshBtn", "tabBtn", "closeBtn"]
    assert r["foot"] == ["diagBtn", "shareWeekBtn", "pinBtn", "settingsBtn"]
    assert r["calls"] == ["show_tab", "set_topmost"]


FALLBACK_PROBE = """
await until(() => document.querySelector('.provider-row'));
document.getElementById('tabBtn').click();
await wait(30);
report(window.__calls.map(c => c[0]).filter(n => ['show_tab', 'minimize_window'].includes(n)));
"""


@needs_chrome
@browser
def test_shrink_falls_back_to_minimize_on_a_host_without_show_tab(tmp_path):
    api_js = "api.minimize_window = function () { window.__calls.push(['minimize_window']); };"
    html = build_page(pref="light", api_js=api_js, probe=FALLBACK_PROBE, extra_css=FAST)
    assert probe(html, 440, tmp_path, height=640) == ["minimize_window"]


FIT_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 5);
const out = [];
for (const width of [440, 380, 360]) {
  await setWidth(width);
  const de = document.documentElement;
  const sb = document.getElementById('scrollBody');
  const over = [];
  const inner = window.innerWidth;
  document.querySelectorAll('body *').forEach(el => {
    if (el.closest('svg') || el.closest('[hidden]') || el.closest('.sr-only') || el.classList.contains('sr-only')) return;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.position === 'fixed') return;
    const r = el.getBoundingClientRect();
    if (r.width && (r.right > inner + 0.5 || r.left < -0.5) && !el.closest('.settings-sheet, .scope-popover, .rz, .toast')) over.push((el.id || el.className || el.tagName).toString().slice(0, 40));
  });
  const scope = document.getElementById('scopeBtn').getBoundingClientRect();
  const label = document.getElementById('scopeLabel');
  const rows = [...document.querySelectorAll('#providerList .provider-row')];
  const bars = [...document.querySelectorAll('#providerList .pc-bar')];
  const singleBarCard = document.querySelector('#providerList .provider-item[data-key="codex"] .pc-track');
  out.push({
    width, inner,
    docScroll: de.scrollWidth - inner,
    bodyScroll: sb.scrollWidth - sb.clientWidth,
    over: over.slice(0, 6),
    scopeLabelClipped: label.scrollWidth > label.clientWidth + 1,
    scopeInside: scope.right <= inner + 0.5,
    statOverlap: rows.some(row => row.querySelector('.tile-ident').getBoundingClientRect().right > row.querySelector('.pc-stat').getBoundingClientRect().left + 1),
    barOverlap: bars.some(b => b.querySelector('.pc-bn').getBoundingClientRect().right > b.querySelector('.pc-bp').getBoundingClientRect().left + 1),
    singleTrackWidth: singleBarCard ? Math.round(singleBarCard.getBoundingClientRect().width) : 0,
  });
}
report(out);
"""


@needs_chrome
@browser
@pytest.mark.parametrize("pref", ["light", "dark"])
def test_no_horizontal_overflow_at_440_380_and_360(tmp_path, pref):
    html = build_page(
        pref=pref,
        color_scheme=pref,
        report=d2_report("profiles"),
        probe=FIT_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)
    assert [c["width"] for c in r] == [440, 380, 360]
    for case in r:
        assert case["inner"] == case["width"], case
        assert case["docScroll"] <= 0, case
        assert case["bodyScroll"] <= 1, case
        assert case["over"] == [], case
        assert (
            case["scopeInside"] is True
            and case["statOverlap"] is False
            and case["barOverlap"] is False
        ), case
    assert r[0]["scopeLabelClipped"] is False, r[
        0
    ]  # the computer selector fits at 440 without an ellipsis
    assert r[0]["singleTrackWidth"] > r[2]["singleTrackWidth"] > 120


CONTRAST_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 5);
const pairs = {
  head_soon: '.pc-head.is-soon',
  head_warn: '.pc-head.is-warn',
  head_ok: '.pc-head.is-ok',
  head_balance: '.provider-item[data-level="balance"] .pc-head',
  sub_soon: '.provider-item[data-level="soon"] .pc-sub',
  sub_warn: '.provider-item[data-level="warn"] .pc-sub',
  sub_balance: '.provider-item[data-level="balance"] .pc-sub',
  bar_name: '.pc-bn',
  bar_pct: '.pc-bp',
  sub: '.provider-sub',
  title: '.provider-name',
  providers_sub: '#providersSub',
};
const out = {};
for (const [k, sel] of Object.entries(pairs)) { const el = document.querySelector(sel); out[k] = el ? textContrast(el) : null; }
document.getElementById('errorBanner').hidden = false;
document.getElementById('errorBanner').innerHTML = '<span>Can\\'t reach the hub.</span><code>NET-001</code><small>Showing the last known values.</small>';
out.err = textContrast(document.querySelector('#errorBanner span'));
out.err_small = textContrast(document.querySelector('#errorBanner small'));
report(out);
"""


@needs_chrome
@browser
@pytest.mark.parametrize("pref", ["light", "dark"])
def test_limit_text_meets_aa_contrast_in_light_and_dark(tmp_path, pref):
    html = build_page(
        pref=pref,
        color_scheme=pref,
        report=d2_report(),
        probe=CONTRAST_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)
    for key, ratio in r.items():
        assert ratio is not None, key
        # the section subtitle is a tertiary caption; everything else is body text
        floor = 3.0 if key == "providers_sub" else 4.5
        assert ratio >= floor, (pref, key, ratio)


def test_the_page_no_longer_carries_the_mini_bar_or_monograms():
    from tests_spend.test_wealthfront_ui import _source

    text = _source()
    for gone in (
        "hudMiniBar",
        "hud-mini",
        "fullModeBtn",
        "miniModeBtn",
        "is-mini",
        'class="mono"',
    ):
        assert gone not in text, gone
    assert "set_hud_mini" not in text
    assert "show_tab" in text


REAL_DATA_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 8);
const g = [...document.querySelectorAll('#providerList .provider-item')];
const urgencySr = (el) => {
  const spans = [...el.querySelectorAll('.tile-ident > .sr-only')].map(s => s.textContent.trim()).filter(t => t !== 'Active now');
  return spans[0] || null;
};
report({
  keys: g.map(x => x.dataset.key),
  titles: g.map(x => x.querySelector('.provider-name').textContent),
  profiles: g.map(x => (x.querySelector('.acct-tag.neutral') || {}).textContent || null),
  srUrgency: g.map(urgencySr),
  claudeBar: g[0].querySelector('.pc-bar[data-limit="5h"]').getAttribute('title'),
  claudeHead: [g[0].querySelector('.pc-head').textContent, g[0].querySelector('.pc-sub').textContent],
  barCount: document.querySelectorAll('#providerList .pc-bar').length,
  noteGlitches: [...document.querySelectorAll('#providerList .pc-bar')].map(b => b.getAttribute('title') || '')
    .concat([...document.querySelectorAll('#providerList .pc-sub, #providerList .pc-head, #providerList .pc-note')].map(n => n.textContent))
    .filter(t => /pace →|→|undefined|NaN/.test(t)).length,
  balance: g.filter(x => x.dataset.level === 'balance').map(x => x.querySelector('.pc-head').textContent + ' | ' + x.querySelector('.pc-sub').textContent),
});
"""


@needs_chrome
@browser
@pytest.mark.parametrize("pref", ["light", "dark"])
def test_real_demo_data_follows_display_rank_and_renders_cleanly(tmp_path, pref):
    """The demo snapshot as the real ``merge_provider_entries`` sends it, not a hand-made fixture."""
    from tests_spend.test_wealthfront_ui import demo_report

    report = demo_report()
    html = build_page(
        pref=pref,
        color_scheme=pref,
        report=report,
        probe=REAL_DATA_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)
    providers = report["providers"]
    ranks = [p.get("displayRank") for p in providers]
    # one source of order for both surfaces: the window shows exactly the service's ranking
    expected = (
        [p["key"] for p in sorted(providers, key=lambda p: p["displayRank"])]
        if all(rank is not None for rank in ranks)
        else [p["key"] for p in providers]
    )
    assert r["keys"] == expected
    by_key = dict(zip(r["keys"], zip(r["titles"], r["profiles"], r["srUrgency"])))
    assert by_key["claude-code"] == ("Claude Code", "Primary", "About to run out")
    assert by_key["claude-code-work"] == ("Claude Code", "Work", None)
    assert (
        by_key["codex"][2] == "Dry before refill"
        and by_key["opencode-go"][2] == "Dry before refill"
    )
    assert r["keys"][0] == "claude-code"
    assert r["claudeBar"] == "5-hour: 54% left. Dry in ~1h · refills in 2h"
    assert r["claudeHead"] == ["54% left", "dry in ~1h"]
    assert r["barCount"] > 0
    assert r["noteGlitches"] == 0
    assert any(
        line.startswith("$23.40 left | ~42d at recent pace") for line in r["balance"]
    )


LEVEL_CONTRAST_PROBE = """
await until(() => document.querySelector('#providerList .pc-fill'));
const check = (sel) => {
  const bar = document.querySelector(sel);
  if (!bar) return null;
  const track = parseColor(getComputedStyle(bar.querySelector('.pc-track')).backgroundColor);
  const fill = parseColor(getComputedStyle(bar.querySelector('.pc-fill')).backgroundColor);
  return { ratio: contrast(fill.rgb, track.rgb), alpha: fill.a };
};
report({
  ok: check('#providerList .pc-bar:not(.is-soon):not(.is-warn):not(.is-muted)'),
  warn: check('#providerList .pc-bar.is-warn'),
  soon: check('#providerList .pc-bar.is-soon'),
});
"""


@needs_chrome
@browser
@pytest.mark.parametrize("pref", ["light", "dark"])
def test_level_bar_fills_meet_non_text_contrast_against_the_track(tmp_path, pref):
    html = build_page(
        pref=pref,
        color_scheme=pref,
        report=d2_report(),
        probe=LEVEL_CONTRAST_PROBE,
        extra_css=FAST,
    )
    r = probe(html, 440, tmp_path, height=640)
    for tone in ("ok", "warn", "soon"):
        assert r[tone] is not None and r[tone]["alpha"] == 1, (pref, tone, r)
        assert r[tone]["ratio"] >= 3.0, (pref, tone, r[tone])


def test_every_quota_window_in_the_canvas_fixture_carries_a_pace_forecast():
    # structural: every quota window in the canvas fixture carries a pace forecast
    from tests_spend.d2_fixtures import d2_report as build

    for prov in build()["providers"]:
        for win in prov["windows"]:
            assert win["unit"] == "usd" or win["pace"] is not None


RULER_PROBE = """
await until(() => document.querySelectorAll('#providerList .provider-item').length >= 5);
const snap = () => {
  const bar = document.querySelector('#providerList .provider-item[data-key="claude-code"] .pc-bar[data-limit="5h"]');
  return {
    rulerGone: !document.getElementById('limitTicks'),
    legendGone: !document.getElementById('limitLegend'),
    soon: bar.classList.contains('is-soon'),
    warn: bar.classList.contains('is-warn'),
    title: bar.getAttribute('title'),
    aria: bar.getAttribute('aria-label'),
  };
};
const out = { levelOnly: snap() };
// one window gets a tight pace forecast: the card bar updates in-place with dry tone and forecast label
state.report.providers[0].windows[0].pace = { state: 'tight', hoursToDry: 1.2, hoursDryBeforeReset: 1, runsDryAt: null };
renderReport(state.report, false);
out.withPace = snap();
// and reverts when the forecast goes
state.report.providers[0].windows[0].pace = null;
renderReport(state.report, false);
out.levelOnlyAgain = snap();
report(out);
"""


@needs_chrome
@browser
def test_a_bar_switches_between_no_forecast_and_tight_pace_in_place_without_a_time_axis(
    tmp_path,
):
    report = d2_report("level-only")
    html = build_page(pref="light", report=report, probe=RULER_PROBE, extra_css=FAST)
    r = probe(html, 440, tmp_path, height=640)

    for case in ("levelOnly", "levelOnlyAgain"):
        s = r[case]
        assert s["rulerGone"] is True and s["legendGone"] is True, (case, s)
        assert s["soon"] is False and s["warn"] is False, (case, s)
        assert s["title"] == s["aria"] and "no pace forecast yet" in s["title"], (
            case,
            s,
        )
    s = r["withPace"]
    assert s["soon"] is True and s["title"] == s["aria"] and "Dry in ~1h" in s["title"]
