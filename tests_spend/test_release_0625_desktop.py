"""The coverage panel and credit readings use the same bundled page as the desktop."""

import pytest

from tests_spend.test_h9_desktop_analytics import _exact_coverage_fixture, _h9_api_js
from tests_spend.test_wealthfront_ui import build_page, demo_report, needs_chrome, probe

pytestmark = [pytest.mark.browser, needs_chrome]


@pytest.mark.parametrize("width", [304, 380, 480])
def test_coverage_only_loads_when_opened(tmp_path, width):
    page = build_page(
        init={"demo": False},
        motion="reduce",
        api_js="""
api.get_diagnostics_data=async()=>({ok:true,health:{},freshness:{}});
window.coverageCalls=0;
api.get_usage_coverage=async()=>{
  window.coverageCalls++;
  const counts={events:123,tokens:100000,pendingRateTokens:10500,pendingRateEvents:2,incompleteEvents:3};
  return {ok:true,report:{scope:"local",days:7,total:counts,sync:{lastSyncAt:"2026-12-11T15:00:00Z",pending:true},sources:[
    {...counts,source:"codex_local",collection:"recorded",missingRates:[{model:"<fake-element>test",events:2}],
      lastChangedBatch:{at:"2026-12-11T14:00:00Z",rows:21}},
    {...counts,source:"claude_local",collection:"partial",reasons:{unfinished_tail:1,claude_older_usage_revision:3}},
    {...counts,source:"qoder_local",collection:"recorded",lastChangedRead:{at:"2026-12-11T13:00:00Z",observations:4,
      calls:3,newCalls:2,correctedCalls:1,duplicateRows:1,merged:1}}
  ]}};
};""",
        probe="""
await until(()=>state.report);
await window.openDiagnostics();
const panel=document.getElementById("diagCoverage"), list=document.getElementById("diagCoverageList");
const initial=window.coverageCalls;
panel.querySelector("summary").click();
await until(()=>list.children.length===3);
const loaded=window.coverageCalls, text=panel.innerText;
const overflow=panel.scrollWidth-panel.clientWidth;
const safe=!list.querySelector("fake-element") && text.includes("<fake-element>test");
await loadDiagnostics(true);
const background=window.coverageCalls;
window.closeDiagnostics();
report({initial,loaded,text,overflow,safe,background,closed:!panel.open});
""",
    )
    r = probe(page, width, tmp_path)
    assert r["initial"] == 0 and r["loaded"] == r["background"] == 1
    assert r["closed"] and r["safe"] and r["overflow"] <= 1
    assert "older revisions" in r["text"] and "unfinished lines" in r["text"]
    assert "awaiting a rate" in r["text"]
    assert "21 rows changed" in r["text"]
    assert "2 new" in r["text"] and "1 corrected" in r["text"]
    assert "1 stored duplicate removed" in r["text"]
    assert "Last sync" in r["text"] and "Changes waiting to sync" in r["text"]


def test_historical_gap_does_not_relabel_exact_window(tmp_path):
    fixture = _exact_coverage_fixture()
    fixture["health"]["pricingGaps"] = ["other-model"]
    page = build_page(
        api_js=_h9_api_js(fixture),
        motion="reduce",
        probe="""
await until(()=>state.report);
document.querySelector("[data-view=spend]").click();
await until(()=>state.h9Summary);
report({title:document.getElementById("h9CoverageTitle").innerText});
""",
    )
    assert probe(page, 380, tmp_path)["title"] == "Exact pricing coverage"


def test_qoder_mixed_window_exposes_both_units(tmp_path):
    data = demo_report()
    row = data["providers"][0]
    row.update(
        key="qoder",
        name="Qoder",
        creditEvents=2,
        credits=1.5,
        billedCredits=1.2,
        tokens=31000,
    )
    row["burn"].update(
        creditMetered=True,
        dayCredits=1.5,
        weekCredits=1.5,
        dayTokens=31000,
        weekTokens=31000,
    )
    page = build_page(
        report=data,
        motion="reduce",
        probe="""
await until(()=>document.querySelector('[data-row-key="qoder"]'));
document.querySelector('[data-row-key="qoder"]').click();
await wait(90);
const node=document.querySelector('[data-key="qoder"] .diag-note');
report({text:node?.innerText,overflow:node ? node.scrollWidth-node.clientWidth : null});
""",
    )
    result = probe(page, 304, tmp_path)
    assert (
        "1.5 list credits" in result["text"] and "1.2 billed credits" in result["text"]
    )
    assert "tokens" in result["text"] and result["overflow"] <= 1
