"""Option 4B corner pill fit and hover-card layout checks in real Chrome."""

import json

import pytest

from spend_app.tab_window import TabModel
from tests_spend.browser_runtime import CHROME
from tests_spend.test_tab_page import run_page
from tests_spend.test_tab_review import (
    _error_only,
    _healthy,
    demo_report_and_providers,
    error_model,
    many_urgent,
    out_cards,
    providers,
)
from tests_spend.test_tab_window import NOW

pytestmark = pytest.mark.browser

BUDGETS = [240, 250, 260, 280, 320, 400, 560, 900, 1200]


@pytest.fixture(autouse=True)
def need_chrome():
    if not CHROME.exists():
        pytest.skip("Google Chrome is needed for the tab page checks")


def datasets():
    report, items = demo_report_and_providers()
    return {
        "demo+error": error_model(items, spend_report=report),
        "demo+error without code": error_model(items, code=None, spend_report=report),
        "many urgent+error": error_model(providers(*many_urgent(9))),
        "demo": _healthy(items, spend_report=report),
        "empty": _healthy([]),
        "loading": TabModel(),
        "error first": _error_only(),
    }


def test_the_rendered_pill_chip_card_and_more_pill_fit_every_budget(tmp_path):
    cases = []
    for name, model in datasets().items():
        for budget in BUDGETS:
            cases.append({"name": name, "budget": budget,
                          "payload": model.payload(dark=False, now=NOW, budget=budget)})
    report, items = demo_report_and_providers()
    chip_payload = error_model(items, spend_report=report).payload(dark=False, now=NOW, budget=260)
    assert chip_payload["layout"]["mode"]["chip"] in ("code", "icon")
    card_payload = _healthy(items, spend_report=report).payload(dark=False, now=NOW, budget=260)
    calm_more = _healthy(items, spend_report=report).payload(dark=False, now=NOW)
    red_model = TabModel()
    red_model.publish_report({"providers": providers(*out_cards(5))})
    red_more = red_model.payload(dark=False, now=NOW)

    out = run_page(tmp_path, f"""
      var cases = {json.dumps(cases)};
      report.rows = [];
      for (var i = 0; i < cases.length; i++) {{
        var c = cases[i];
        document.body.style.width = c.payload.layout.width + 'px';
        window.burnrateTab.update(c.payload);
        var tab = document.getElementById('tab');
        var over = [];
        tab.querySelectorAll('*').forEach(function (el) {{
          if (el.closest('[hidden]')) return;
          var r = el.getBoundingClientRect();
          if (r.width && r.right > c.payload.layout.width + 0.5) over.push(el.className || el.tagName);
        }});
        report.rows.push({{ name: c.name, budget: c.budget, width: c.payload.layout.width,
                           overflow: tab.scrollWidth - tab.clientWidth, outside: over.slice(0, 4),
                           mode: c.payload.layout.mode }});
      }}

      // Short chip keeps full text in tooltip and aria-label
      window.burnrateTab.update({json.dumps(chip_payload)});
      var chip = document.getElementById('chip');
      report.chip = {{ text: chip.textContent.trim(), title: chip.title, aria: chip.getAttribute('aria-label') }};

      // +more pill turns urgent only when another out/soon provider is hidden
      function readMore() {{
        var el = document.getElementById('more');
        var mc = el.querySelector('.more-chip');
        return {{ text: mc.textContent, urgent: el.classList.contains('urgent'), bg: getComputedStyle(mc).backgroundColor }};
      }}
      window.burnrateTab.update({json.dumps(calm_more)});
      report.calmMore = readMore();
      window.burnrateTab.update({json.dumps(red_more)});
      report.redMore = readMore();

      // Hover card fits a narrow budget
      document.body.style.width = Math.max({card_payload["layout"]["width"]}, {card_payload["layout"]["cardWidth"]}) + 'px';
      window.burnrateTab.update({json.dumps(card_payload)});
      window.burnrateTab.show();
      await tick();
      var card = document.getElementById('card').getBoundingClientRect();
      report.card = {{ left: card.left, right: card.right }};
      """)
    assert "error" not in out, out.get("error")
    rows = out["rows"]
    assert len(rows) == len(cases)
    bad = [r for r in rows if r["overflow"] > 0 or r["outside"]]
    assert not bad, bad[:6]
    assert all(r["width"] <= r["budget"] for r in rows)
    assert any(r["mode"]["chip"] == "code" for r in rows)
    assert any(r["mode"]["chip"] == "icon" for r in rows)
    assert any(r["mode"]["showSpend"] is False and r["name"] == "demo+error" for r in rows)
    assert out["chip"]["text"] in ("", "NET-001")
    assert "NET-001" in out["chip"]["aria"] and "Can't reach your hub" in out["chip"]["title"]
    assert out["card"]["left"] >= 0 and out["card"]["right"] <= max(card_payload["layout"]["width"], card_payload["layout"]["cardWidth"]) + 0.5
    assert card_payload["layout"]["cardWidth"] <= 260
    assert out["calmMore"]["urgent"] is False and out["calmMore"]["text"] == "+10"
    assert out["redMore"]["urgent"] is True and out["redMore"]["text"] == "+4"
    assert out["calmMore"]["bg"] != out["redMore"]["bg"]
