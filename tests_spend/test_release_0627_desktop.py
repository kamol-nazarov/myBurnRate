"""0.6.27 desktop interaction regressions against the generated application."""

import pytest

from spend_app.native_desktop import DemoClient
from tests_spend.test_h9_desktop_analytics import _h9_api_js, _partial_coverage_fixture
from tests_spend.test_wealthfront_ui import build_page, demo_report, needs_chrome, probe

pytestmark = [pytest.mark.browser, needs_chrome]


def page(script, *, data=None, api="", fixture=None, settings=None):
    return build_page(
        init={"demo": False, "period": "today", "analyticsWindow": "1d"},
        report=data or demo_report(),
        settings=settings,
        motion="reduce",
        api_js=_h9_api_js(fixture) + "\n" + api,
        probe="""
const $ = selector => document.querySelector(selector);
const all = selector => [...document.querySelectorAll(selector)];
const shown = e => !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
const select = name => $('#viewNavBar [data-view="'+name+'"]').click();
const settled = () => until(()=>!usageInFlight && !state.h9InFlight);
const reads = () => window.__calls.filter(c=>c[0].startsWith('fetch_')).length;
const key = (el, key, init={}) => el.dispatchEvent(new KeyboardEvent('keydown', {key,bubbles:true,cancelable:true,...init}));
const type = (el, text) => { el.value=text;el.dispatchEvent(new Event('input',{bubbles:true})); };
await until(()=>state.report);
await settled();
await document.fonts.ready;
"""
        + script,
    )


@pytest.mark.parametrize("width", [304, 380, 440, 719, 720, 760, 1024])
def test_overview_filter_chart_and_keyboard_restore_without_fetch(tmp_path, width):
    html = page("""
const before=reads(), rows=all('#providerList > .provider-item');
const held = rows[0];
const urgent=rows.filter(e=>['out','soon','warn'].includes(e.dataset.level));
const count=Number($('#attentionCount').textContent);
$('[data-provider-filter=attention]').click();
const risk=rows.filter(shown);
const noDrag=risk.every(e=>!e.querySelector('.provider-row').hasAttribute('aria-keyshortcuts'));
$('[data-provider-filter=active]').click();
const inUse=rows.filter(shown);
$('[data-provider-filter=all]').click();
const same=rows.every(shown) && held===$('#providerList > .provider-item');
const amount=$('#heroValue').textContent;
$('[data-chart-unit=tokens]').click();
const wrap=$('#chartWrap');
wrap.focus();
key(wrap,'Home');
const tokens=$('#heroTokensContext').textContent;
key(wrap,'Escape');
const restored=document.activeElement===wrap && $('#heroValue').textContent===amount;
$('[data-chart-unit=usd]').click();
const visible=shown($('#usageLeaders'));
const top=$('#dragHeader').getBoundingClientRect().top;
const last=$('#dockWrap').getBoundingClientRect().bottom;
report({same,noDrag, risk:risk.length, count,
  urgent:urgent.length,filtered:risk.every(e=>urgent.includes(e)),
  active:inUse.length,allActive:inUse.every(e=>e.dataset.active==='true'),
  tokens,restored,visible,unit:wrap._unit,reads:reads()-before,
  overflow:$('#scrollBody').scrollWidth-innerWidth,top,last});
""")
    r = probe(html, width, tmp_path, height=640)
    assert r["same"] and r["noDrag"] and r["filtered"]
    assert r["risk"] == r["count"] == r["urgent"] > 0
    assert r["active"] > 0 and r["allActive"]
    assert "tokens)" in r["tokens"] and r["restored"] and r["unit"] == "usd"
    assert r["reads"] == 0 and r["visible"] is (width >= 720)
    assert r["overflow"] <= 1 and r["top"] == 0 and r["last"] == 640


def test_subtotal_coverage_keeps_windows_separate_and_returns_focus(tmp_path):
    data = demo_report()
    data["total"].update(complete=False, unpricedEvents=2)
    data["tools"][0]["models"] = [
        {
            "name": "<missing>",
            "tokens": 5000,
            "events": 5,
            "pricedEvents": 3,
            "unpricedEvents": 2,
            "complete": False,
        }
    ]
    html = page(
        """
const pill=$('#subtotalPill');
pill.focus(); pill.click();
const panel=$('#pricingExplanation');
const before=[calls.rate,calls.coverage,shown(panel),pill.getAttribute('aria-expanded')];
const reason=$('#pricingReason').textContent;
const escaped=!panel.querySelector('missing') && panel.innerText.includes('<missing>');
const control=$('#reviewCoverage');
control.focus(); control.click();
await until(()=>$('#diagCoverageList').children.length===3);
const first=document.activeElement===$('#diagCoverage summary');
const local=$('#diagCoverage').innerText;
$('#diagOnlyIssues').click();
const filtered=all('#diagCoverageList .diag-item').filter(shown).map(e=>e.textContent);
$('#diagOnlyIssues').click();
const allAgain=all('#diagCoverageList .diag-item').filter(shown).length;
$('#diagnosticsBackBtn').click();
finish();
await wait(30);
const returned=document.activeElement===control && !state.diagnosticsOpen;
key(control,'Escape');
report({before,reason,escaped,first,local,filtered,allAgain,calls,returned,
    collapse:panel.hidden && document.activeElement===pill});
""",
        data=data,
        api="""
window.calls={rate:0,coverage:0};
api.refresh_pricing=async()=>{calls.rate++;return {ok:true}};
api.get_diagnostics_data=()=>new Promise(resolve=>{window.finish=()=>resolve({ok:true,health:{}})});
api.get_usage_coverage=async()=>{
  calls.coverage++;
  const zero={events:0,tokens:0,pendingRateEvents:0,incompleteEvents:0,collection:'success'};
  const gap={...zero,events:10,tokens:23000,pendingRateEvents:4,pendingRateTokens:4000};
  return {ok:true,report:{scope:'local',days:7,total:gap,sources:[
    {...zero,source:'codex_local',reasons:{unfinished_tail:3}},
    {...gap,source:'claude_local'},
    {...zero,source:'qoder_local',collection:'failed'}
  ]}};
};
""",
    )
    r = probe(html, 340, tmp_path)
    assert r["before"] == [0, 0, True, "true"]
    # All 5,000 tokens for that model must not be claimed as the two missing events.
    assert r["reason"] == "2 events without a price" and r["escaped"]
    assert "last 7 days" in r["local"] and "unfinished lines" in r["local"]
    assert len(r["filtered"]) == 2 and r["allAgain"] == 3
    assert all("unfinished" not in item for item in r["filtered"])
    assert r["calls"] == {"rate": 0, "coverage": 1}
    assert r["first"] and r["returned"] and r["collapse"]


def test_scope_switch_failure_hides_mismatched_amount_and_retry_recovers(tmp_path):
    html = page("""
const api=window.pywebview.api, original=api.fetch_usage, before=$('#heroValue').textContent;
let release;
api.fetch_usage=()=>new Promise(resolve=>{release=()=>resolve({ok:false,error:'Read failed'})});
selectScope('other');
const busy=!shown($('#heroValue')) && !shown($('#providerList')) && shown($('#reportNotice'));
release();await settled();
const failed=shown($('#retryReport')) && !shown($('#heroValue')) && !shown($('#glanceUrgentBadge'));
api.fetch_usage=async(...args)=>{
  const r=await original(...args);
  return {...r,report:{...r.report,total:{...r.report.total,valueUsd:15.75}}};
};
$('#retryReport').click();await settled();
const after=$('#heroValue').textContent;
report({before,busy,failed,after,machine:state.machine,
    recovered:shown($('#providerList')) && !shown($('#reportNotice')) && !shown($('#errorBanner'))});
""")
    r = probe(html, 380, tmp_path)
    assert r["busy"] and r["failed"] and r["recovered"]
    assert (
        r["before"] == "$127.34" and r["after"] == "$15.75" and r["machine"] == "other"
    )


@pytest.mark.parametrize("width", [320, 480, 960])
def test_spend_model_search_sort_missing_last_and_one_control_per_result(
    tmp_path, width
):
    fixture = _partial_coverage_fixture()
    summary = fixture["summariesAll"]["1d"]
    models = summary["models"]
    more = [
        dict(
            models[0],
            key=f"local-{i}",
            name=f"Local model {i}",
            tokens=500 + i,
            value=float(i),
        )
        for i in range(10)
    ]
    models.extend(more)
    models.append(
        dict(models[0], key="mystery-model", name="Mystery Model", value=None)
    )
    html = page(
        """
select('spend');await settled();
const before=reads(), rows=()=>all('.h9-model-row');
const initial=[rows().length,shown($('#showMoreModels'))];
$('#showMoreModels').click();
const expanded=[rows().length,document.activeElement===rows()[8]];
key(document,'f',{ctrlKey:true});
const query=$('#modelQuery'), focus=document.activeElement===query;
type(query,'CLAUDE local-7');
const found=rows().map(e=>e.dataset.h9EntityKey);
type(query,'no match for this');
const empty=rows().length===0 && shown($('#resetModels'));
key(query,'Escape');
$('#showMoreModels').click();
$('#modelDirection').click();
const asc=[rows()[0].dataset.h9EntityKey, rows().at(-1).dataset.h9EntityKey];
$('#modelDirection').click();
const desc=[rows()[0].dataset.h9EntityKey, rows().at(-1).dataset.h9EntityKey];
$('#findUnpriced').click();
await wait(20);
const gaps=rows().map(e=>e.dataset.h9EntityKey);
const inside=shown(rows()[0]) && $('#unpricedOnly').getAttribute('aria-pressed')==='true';
const chart=$('#h9ChartCard');
chart.scrollIntoView({block:'start'});
const pinned=$('#dragHeader').getBoundingClientRect().top===0 && $('#dockWrap').getBoundingClientRect().bottom===innerHeight;
report({initial,expanded,focus,found,empty,asc,desc,gaps,inside,pinned,
   overflow:$('#scrollBody').scrollWidth-innerWidth,extra:reads()-before});
""",
        fixture=fixture,
    )
    r = probe(html, width, tmp_path)
    assert r["initial"] == [8, True] and r["expanded"] == [len(models), True]
    assert r["focus"] and r["found"] == ["local-7"] and r["empty"]
    assert r["asc"] == ["local-0", "mystery-model"]
    assert r["desc"] == ["gpt-5.3-codex", "mystery-model"]
    assert r["gaps"] == ["mystery-model"] and r["inside"]
    assert r["extra"] == 0 and r["pinned"] and r["overflow"] <= 1


def test_timeline_modes_read_the_right_total_and_take_one_tab_stop(tmp_path):
    html = page("""
select('spend');await settled();
const bars=$('#h9StackedPlot'), line=$('#h9CumulativePlot');
const initial=shown(bars) && !shown(line);
const switcher=$('[data-mode=stacked]');
key(switcher,'ArrowRight');
const switched=!shown(bars) && shown(line) && document.activeElement===$('[data-mode=cumulative]');
const buttons=all('#h9ChartHits button');
buttons[0].focus();key(buttons[0],'End');
const end=buttons.at(-1), top=document.activeElement===end && end.tabIndex===0;
const latest=$('#h9HoverValue').textContent;
const expected=fmtTokens(state.h9Summary.series.reduce((n,b)=>n+b.total,0))+' tokens';
end.click();
const pinned=end.getAttribute('aria-pressed');
key(end,'Escape');const released=$('#h9ChartTooltip').hidden;
key(end,'Home');
const home=document.activeElement===buttons[0] && buttons.filter(b=>b.tabIndex===0).length===1;
key(buttons[0],'ArrowRight');
const next=document.activeElement===buttons[1] && buttons[0].tabIndex===-1;
const marker=$('#h9ChartTooltip').getBoundingClientRect();
const fits=marker.left>=0 && marker.right<=innerWidth;
$('#h9LegendCards button').click();
await until(()=>$('#h9DetailHits button'));
const detail=all('#h9DetailHits button');
detail[0].focus();key(detail[0],'End');
const detailEnd=document.activeElement===detail.at(-1) && detail.filter(b=>b.tabIndex===0).length===1;
report({initial,switched,top,latest,expected,pinned,released,home,next,fits,detailEnd});
""")
    r = probe(html, 304, tmp_path, height=540)
    assert r["initial"] and r["switched"] and r["top"]
    assert r["latest"] == r["expected"] and r["pinned"] == "true"
    assert r["released"] and r["home"] and r["next"] and r["fits"] and r["detailEnd"]


def test_source_finder_uses_display_names_and_leaves_a_draft_alone(tmp_path):
    data = {"ok": True, **DemoClient().request("/api/connections")}
    row = next(c for c in data["connections"] if c["source"] == "openrouter")
    row.update(state="not_connected", detail="opaque-location-that-should-never-match")
    html = page(
        """
await openSettings('sources');
const query=$('#sourceQuery');
const groups=()=>all('#sourceGroups > div').filter(shown);
const hasBadge=$('#cfg_openrouter').closest('.source-row').querySelector('.state-badge').classList.contains('ok');
const count=groups().length;
key(document,'f',{ctrlKey:true});
const focused=document.activeElement===query;
type(query,'opaque-location');
const empty=groups().length===0 && shown($('#sourceEmpty'));
type(query,'OpenRouter');
const match=groups().length===1 && shown($('#cfg_openrouter'));
$('#cfg_openrouter').click();
const field=$('#srcInput_openrouter');
field.focus();
type(field,'synthetic draft');
await refreshSettingsData();
const held=document.activeElement===field && field.value==='synthetic draft' && !shown(query);
key(field,'Escape');
const restored=document.activeElement===$('#cfg_openrouter') && shown(query) && groups().length===1;
key(document,'Escape');
const cleared=groups().length===count && document.activeElement===query && !query.value;
const fit=$('#sheetBody').scrollWidth-$('#sheetBody').clientWidth;
key(query,'Escape');
report({hasBadge,focused,empty,match,held,restored,cleared,fit,closed:!state.settingsOpen});
""",
        settings=data,
    )
    r = probe(html, 304, tmp_path, height=520)
    assert r["focused"] and not r["hasBadge"]
    assert r["empty"] and r["match"] and r["held"]
    assert r["restored"] and r["cleared"] and r["closed"] and r["fit"] <= 1


def test_closed_cards_are_deferred_and_pick_up_new_telemetry_without_remounting(
    tmp_path,
):
    html = page("""
const rows=all('#providerList .provider-item'), first=rows[0], second=rows[1];
const data=structuredClone(state.report);
const prov=data.providers.find(p=>p.key===first.dataset.key);
const changed=data.providers.find(p=>p.key===second.dataset.key);
const before=all('.drawer-box').length;
prov.models=[{name:'New reading',tokens:12000,valueUsd:1.23,complete:false}];
prov.unclassified=1234;
changed.inUse=!changed.inUse;
const button=first.querySelector('.provider-row');
button.focus({preventScroll:true});
renderReport(data);
const stable=first.isConnected && document.activeElement===button && !second.isConnected;
button.click();
await wait(35);
const drawer=document.getElementById(button.getAttribute('aria-controls'));
const after=all('.drawer-box').length;
const digits=drawer.querySelector('.model-row').textContent;
const exposed=drawer.innerText.includes('Unclassified');
const bounds=first.getBoundingClientRect(), viewport=$('#scrollBody').getBoundingClientRect();
const visible=bounds.top>=viewport.top-1 && drawer.getBoundingClientRect().top<viewport.bottom;
button.click();
report({before,stable,digits,exposed,after,visible,closed:all('.drawer-box').length});
""")
    r = probe(html, 380, tmp_path, height=520)
    assert r["stable"] and r["visible"] and r["exposed"]
    assert r["before"] == r["closed"] == 0 and r["after"] == 1
    assert "New reading" in r["digits"] and "$1.23+" in r["digits"]


def test_spoke_never_relabels_account_analytics_as_local_or_unavailable(tmp_path):
    html = page("""
select('spend');await settled();
const api=window.pywebview.api;
const original=api.fetch_usage, analytics=api.fetch_analytics_summary;
const first=state.h9SummaryScope;
const loaded=()=>!$('#h9AnalyticsSection').hidden && shown($('#h9ModelsCard')) && shown($('.h9-model-row'));
let mode='local-fallback';
api.fetch_usage=async(...args)=>{
  const reply=await original(...args);
  return {...reply,report:{...reply.report,scope:mode,warning:'Check the connection'}};
};
await loadUsage(false,false,{background:true});await settled();
const mismatched=[shown($('#h9ModelsCard')),shown($('#retryAnalysis')),$('#scopeLabel').textContent];
api.fetch_analytics_summary=async(...args)=>{
  const response=await analytics(...args);
  response.summary.scope=mode;
  return response;
};
$('#retryAnalysis').click();await settled();
const local=state.h9SummaryScope!==first && loaded() && !shown($('#analysisNotice'));
mode='unavailable';
await loadUsage(false,false,{background:true});await settled();
const blocked=shown($('#retryReport')) && !shown($('#heroValue')) && !shown($('#h9ModelsCard')) &&
  !shown($('#providerList')) && !shown($('#glanceUrgentBadge')) && !document.querySelector('#providerList .ob');
mode='all-computers';$('#retryReport').click();await settled();
report({mismatched,local,blocked,online:loaded() &&
  !shown($('#reportNotice')) && $('#scopeLabel').textContent==='All computers' && state.h9SummaryScope===first});
""")
    r = probe(html, 440, tmp_path)
    assert r["mismatched"] == [False, True, "This computer"]
    assert r["local"] and r["blocked"] and r["online"]


def test_plan_ranges_and_wide_shortcut_use_the_selected_profile(tmp_path):
    html = page("""
const chip=$('[data-leader="claude-code"]');
const api=window.pywebview.api;
const original=api.fetch_usage;
api.fetch_usage=async(period,...args)=>{
  const reply=await original(period,...args);
  return {...reply,report:{...reply.report,period,periodLabel:period==='week'?'Last 7 days':'Today'}};
};
chip.click();await settled();
const filter=[h9ActiveTab(),state.tool,shown($('#heroToolReset'))];
select('limits');
const visible=all('#providerList .provider-item').filter(shown).map(el=>el.dataset.key);
$('#heroToolReset').click();
const cleared=all('#providerList .provider-item').every(shown);
select('plans');await settled();
const period=$('[data-plan-period=week]');
period.click();await settled();
report({filter,visible,cleared,range:$('#planRange').textContent, selected:period.getAttribute('aria-pressed'),
    scope:state.period,title:$('#heroTitle').textContent});
""")
    r = probe(html, 860, tmp_path, height=740)
    assert r["filter"] == ["spend", "claude-code", True]
    assert r["visible"] == ["claude-code"] and r["cleared"]
    assert r["selected"] == "true" and r["scope"] == "week"
    assert r["title"] == "Last 7 days" and "Last 7 days" in r["range"]


def test_an_unpriced_timeline_offers_tokens_and_preserves_credit_precision(tmp_path):
    data = demo_report()
    data["total"].update(
        valueUsd=None,
        pricedEvents=0,
        unpricedEvents=data["total"]["events"],
        complete=False,
        creditEvents=2,
        credits=1.25,
        billedCredits=None,
    )
    for point in data["series"]:
        point.update(cumulativeUsd=None, bucketUsd=None)
    html = page(
        """
const unit=$('#chartUnit'), chart=$('#chartWrap');
const disabled=$('[data-chart-unit=usd]').disabled;
key(chart,'Home');
const ctx=$('#heroTokensContext').textContent;
key(chart,'Escape');
report({unit:chart._unit,shown:shown(unit),disabled,ctx,value:$('#heroValue').textContent,
    button:$('#subtotalPill').innerText,credits:$('#heroCredits').innerText});
""",
        data=data,
    )
    r = probe(html, 304, tmp_path)
    assert r["value"] == "Unpriced" and r["button"] == "Why unpriced?"
    assert (
        r["unit"] == "tokens" and r["disabled"] and r["shown"] and "tokens)" in r["ctx"]
    )
    assert r["credits"] == "1.25 list credits · Billed amount unknown"
