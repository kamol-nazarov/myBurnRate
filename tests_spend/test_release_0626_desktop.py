"""Refresh behavior in the built desktop bundle. Drive real tabs and real controls."""

import pytest

from tests_spend.test_h9_desktop_analytics import _h9_api_js
from tests_spend.test_wealthfront_ui import build_page, needs_chrome, probe

pytestmark = [pytest.mark.browser, needs_chrome]


def page(script):
    return build_page(
        init={"period": "today", "analyticsWindow": "1d"},
        api_js=_h9_api_js(),
        motion="reduce",
        probe="""
const select = name => document.querySelector('#viewNavBar [data-view="'+name+'"]').click();
const calls = () => window.__calls.filter(c=>c[0]==='fetch_analytics_summary').length;
const spend = document.getElementById('h9AnalyticsSection');
const settled = () => until(()=>!usageInFlight && !state.h9InFlight);
await until(()=>state.report);
await settled();
"""
        + script,
    )


@pytest.mark.parametrize("width", [304, 380, 480, 820])
def test_background_skips_hidden_spend_and_a_visible_refresh_keeps_focus(
    tmp_path, width
):
    html = page("""
const initial = [calls(), spend.querySelectorAll('button').length, document.querySelectorAll('*').length];
let changed=0;
const observe=new MutationObserver(rows=>{for(const r of rows)changed+=r.addedNodes.length+r.removedNodes.length});
observe.observe(spend,{subtree:true,childList:true});
await loadUsage(false,false,{background:true});
await settled();
const hidden = [calls(),changed,!!document.querySelector('.h9-model-card')];
select('spend');
await until(()=>state.h9Summary && document.querySelector('.h9-model-card'));
await settled();
const mounted=calls();
const root=document.getElementById('scrollBody');
const visible=selector=>[...document.querySelectorAll(selector)].find(n=>n.getBoundingClientRect().width>0);
const model=visible('.h9-model-card,.h9-model-row');
model.focus({preventScroll:true});
root.scrollTop=230;
const y=root.scrollTop;
changed=0;
await loadUsage(false,false,{background:true});
await settled();
const unchanged=[model.isConnected,document.activeElement===model,changed,root.scrollTop===y];
const origin=window.pywebview.api.fetch_analytics_summary;
let round=0;
window.pywebview.api.fetch_analytics_summary=async(...args)=>{
  const res=await origin(...args);
  const s=res.summary;
  s.models[0].tokens+=++round;
  s.models.reverse();
  s.heatmap[0].value+=round;
  return res;
};
const results=[];
for (const selector of ['.h9-model-card,.h9-model-row','.h9-heat-cell[tabindex="0"]','[data-h9-sort]']) {
  const el=visible(selector);
  if(!el)continue;
  const key=n=>[n.dataset.h9EntityKey,n.dataset.h9EntityTool,n.dataset.h9HeatIdx,n.dataset.h9Sort].join(':');
  el.focus({preventScroll:true});
  const top=root.scrollTop;
  await loadUsage(false,false,{background:true});
  await settled();
  results.push([key(document.activeElement)===key(el),top===root.scrollTop]);
}
select('limits');
const oldCalls=calls();
changed=0;
await loadUsage(false,false,{background:true});
await settled();
const back=[calls()-oldCalls, changed];
select('spend');
await until(()=>calls()===oldCalls+1);
await settled();
observe.disconnect();
report({initial,hidden,mounted,unchanged,results,back,overflow:document.documentElement.scrollWidth-innerWidth});
""")
    r = probe(html, width, tmp_path, height=840)
    assert r["initial"][0] == 0 and r["hidden"] == [0, 0, False]
    assert r["mounted"] == 1 and r["unchanged"] == [True, True, 0, True]
    assert len(r["results"]) >= 2 and all(v == [True, True] for v in r["results"])
    assert r["back"] == [0, 0] and r["overflow"] <= 1


def test_hidden_more_range_and_tool_filters_remain_current(tmp_path):
    html = page("""
setH9Window('6h');
await until(()=>state.h9Summary?.window?.key==='6h');
await settled();
const title=document.getElementById('heroTitle').textContent;
await loadUsage(false,false,{background:true});
await settled();
const filtered=calls();
setH9Window('1d');
await settled();
await loadUsage(false,false,{background:true});
await settled();
const standard=calls();
select('spend');
await until(()=>document.querySelector('[data-h9-tool="claude-code"]'));
setH9Tool('claude-code');
await settled();
select('limits');
const before=calls();
await loadUsage(false,false,{background:true});
await settled();
report({title,filtered,standard,extra:calls()-before,matched:state.h9SummaryScope===h9ScopeKey(), tool:state.tool});
""")
    r = probe(html, 380, tmp_path)
    assert r == {
        "title": "Last 6 hours",
        "filtered": 2,
        "standard": 2,
        "extra": 1,
        "matched": True,
        "tool": "claude-code",
    }


def test_inflight_scope_is_shared_and_late_results_do_not_mount_a_hidden_panel(
    tmp_path,
):
    html = page("""
const original=window.pywebview.api.fetch_analytics_summary;
let release;
window.pywebview.api.fetch_analytics_summary=async(...args)=>{
  const res=await original(...args);
  return new Promise(resolve=>{release=()=>resolve(res);});
};
select('spend');
await until(()=>release);
select('plans');
select('spend');
select('limits');
release();
await settled();
const background=[calls(),spend.querySelectorAll('.h9-heat-cell').length];
window.pywebview.api.fetch_analytics_summary=original;
select('spend');
await until(()=>spend.querySelectorAll('.h9-heat-cell').length===168);
await settled();
report({background,calls:calls(),view:h9ActiveTab()});
""")
    assert probe(html, 380, tmp_path) == {
        "background": [1, 0],
        "calls": 1,
        "view": "spend",
    }
