"""Tests for the Glass window look and General-settings switch in spend_app/wealthfront_ui.html."""

from __future__ import annotations

import re

import pytest

from tests_spend.test_wealthfront_ui import (
    FAST,
    UI_HTML,
    build_page,
    needs_chrome,
    probe,
)

browser = pytest.mark.browser

GLASS_DESC = "Blur what is behind the window. Small text looks slightly softer."
AUTOFADE_ON_GLASS_DESC = "Paused while Glass window is on"
AUTOFADE_DEFAULT_DESC = "Fade when the pointer leaves, including while pinned"


def _source() -> str:
    return UI_HTML.read_text(encoding="utf-8")


def _extract_glass_css_span(text: str) -> tuple[int, int]:
    marker = text.index("Glass window (opt-in)")
    start = text.rindex("/*", 0, marker)
    end = text.index("/* Reduced motion: no loops", marker)
    return start, end


def _parse_css_rules(css: str) -> list[tuple[str, str]]:
    """Strip comments and parse top-level CSS ``prelude { body }`` pairs."""
    cleaned = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    rules: list[tuple[str, str]] = []
    prelude_buf: list[str] = []
    body_buf: list[str] = []
    depth = 0
    quote: str | None = None
    i = 0
    n = len(cleaned)
    while i < n:
        ch = cleaned[i]
        if quote is not None:
            (prelude_buf if depth == 0 else body_buf).append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1
                (prelude_buf if depth == 0 else body_buf).append(cleaned[i])
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            (prelude_buf if depth == 0 else body_buf).append(ch)
            i += 1
            continue
        if ch == "{":
            if depth == 0:
                body_buf.clear()
            else:
                body_buf.append(ch)
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                rules.append(("".join(prelude_buf).strip(), "".join(body_buf).strip()))
                prelude_buf.clear()
                body_buf.clear()
            else:
                body_buf.append(ch)
        else:
            (prelude_buf if depth == 0 else body_buf).append(ch)
        i += 1
    assert depth == 0, "unbalanced braces in glass CSS block"
    assert not "".join(prelude_buf).strip(), (
        "trailing unclosed prelude in glass CSS block"
    )
    return rules


def _split_selectors(prelude: str) -> list[str]:
    selectors: list[str] = []
    buf: list[str] = []
    paren = 0
    bracket = 0
    quote: str | None = None
    for ch in prelude:
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == "(":
            paren += 1
            buf.append(ch)
        elif ch == ")":
            paren -= 1
            buf.append(ch)
        elif ch == "[":
            bracket += 1
            buf.append(ch)
        elif ch == "]":
            bracket -= 1
            buf.append(ch)
        elif ch == "," and paren == 0 and bracket == 0:
            selectors.append("".join(buf).strip())
            buf.clear()
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        selectors.append(tail)
    return selectors


# ---- static checks ----------------------------------------------------------------


def test_html_root_literal_has_data_glass_off():
    text = _source()
    literal = '<html lang="en" data-theme-pref="system" data-glass="off">'
    assert text.count(literal) == 1


def test_glass_css_block_isolation_and_tokens():
    text = _source()
    style_start = text.index("<style>")
    style_end = text.index("</style>", style_start)
    glass_start, glass_end = _extract_glass_css_span(text)
    assert style_start < glass_start < glass_end < style_end

    glass_block = text[glass_start:glass_end]
    rules = _parse_css_rules(glass_block)
    assert len(rules) >= 10

    by_selector: dict[str, list[str]] = {}
    for prelude, body in rules:
        sels = _split_selectors(prelude)
        assert sels, f"empty selector list in {prelude!r}"
        for sel in sels:
            assert sel.startswith('html[data-glass="on"]'), (
                f"glass block selector escapes opt-in scope: {sel!r}"
            )
            by_selector.setdefault(sel, []).append(body)

    light_vars = dict(
        re.findall(
            r"(--[\w-]+):\s*([^;]+);",
            "\n".join(by_selector['html[data-glass="on"]']),
        )
    )
    dark_vars = dict(
        re.findall(
            r"(--[\w-]+):\s*([^;]+);",
            "\n".join(by_selector['html[data-glass="on"][data-theme="dark"]']),
        )
    )
    assert light_vars["--glass-tint-alpha"].strip() == "0.45"
    assert light_vars["--glass-plate-alpha"].strip() == "0.62"
    assert dark_vars["--glass-tint-alpha"].strip() == "0.30"
    assert dark_vars["--glass-plate-alpha"].strip() == "0.36"

    rest_of_stylesheet = text[style_start:glass_start] + text[glass_end:style_end]
    assert "data-glass" not in rest_of_stylesheet
    # guard rail: no --glass-* token is read (or set) anywhere but inside the glass block
    assert "--glass-" not in rest_of_stylesheet
    assert "var(--glass-" not in text[:style_start] + text[style_end:]
    assert text.count("var(--glass-") == glass_block.count("var(--glass-") > 0


# ---- browser checks ---------------------------------------------------------------


BOOT_STATE_PROBE = """
await until(() => document.querySelector('.provider-row'));
report({
  glass: state.glass,
  attr: document.documentElement.dataset.glass,
});
"""


@needs_chrome
@browser
def test_glass_state_defaults_and_reads_initial_state(tmp_path):
    r_default = probe(
        build_page(pref="light", probe=BOOT_STATE_PROBE, extra_css=FAST),
        440,
        tmp_path / "default",
        height=640,
    )
    assert r_default["glass"] == {
        "enabled": False,
        "supported": False,
        "active": False,
        "reason": "",
    }
    assert r_default["attr"] == "off"

    init_glass = {
        "enabled": True,
        "supported": True,
        "active": True,
        "reason": "",
    }
    r_init = probe(
        build_page(
            pref="dark",
            init={"glass": init_glass},
            probe=BOOT_STATE_PROBE,
            extra_css=FAST,
        ),
        440,
        tmp_path / "init",
        height=640,
    )
    assert r_init["glass"] == init_glass
    assert r_init["attr"] == "on"


SUPPORTED_SWITCH_PROBE = """
await until(() => document.querySelector('.provider-row'));
await openSettings('general');
await wait(40);
const card = document.getElementById('generalSettingsCard');
const rows = [...card.querySelectorAll(':scope > .toggle-row')];
const sw = document.getElementById('sw_glass');
report({
  switchIds: [...card.querySelectorAll('.switch')].map(s => s.id),
  firstRowHasTheme: !!rows[0].querySelector('#themeLabel'),
  secondRowHasGlass: !!rows[1].querySelector('#sw_glass'),
  thirdRowHasTopmost: !!rows[2].querySelector('#sw_topmost'),
  label: document.getElementById('sw_glassLabel').textContent,
  desc: document.getElementById('sw_glassDesc').textContent,
  role: sw.getAttribute('role'),
  checked: sw.getAttribute('aria-checked'),
  onClass: sw.classList.contains('on'),
  disabled: sw.disabled,
  action: sw.dataset.switchAction,
  autofadeDesc: document.getElementById('sw_autofadeDesc').textContent,
  attr: document.documentElement.dataset.glass,
});
"""


@needs_chrome
@browser
def test_glass_switch_placement_and_supported_state(tmp_path):
    api_js = "api.set_glass_window = async function (v) { return { ok: true }; };"
    init = {
        "glass": {"enabled": False, "supported": True, "active": False, "reason": ""}
    }
    r = probe(
        build_page(
            pref="light",
            init=init,
            api_js=api_js,
            probe=SUPPORTED_SWITCH_PROBE,
            extra_css=FAST,
        ),
        440,
        tmp_path,
        height=640,
    )
    assert r["switchIds"][:3] == ["sw_glass", "sw_topmost", "sw_autofade"]
    assert r["firstRowHasTheme"] is True
    assert r["secondRowHasGlass"] is True
    assert r["thirdRowHasTopmost"] is True
    assert r["label"] == "Glass window"
    assert r["desc"] == GLASS_DESC
    assert r["role"] == "switch"
    assert r["checked"] == "false"
    assert r["onClass"] is False
    assert r["disabled"] is False
    assert r["action"] == "toggleGlassWindow"
    assert r["autofadeDesc"] == AUTOFADE_DEFAULT_DESC
    assert r["attr"] == "off"


UNSUPPORTED_PROBE = """
await until(() => document.querySelector('.provider-row'));
await openSettings('general');
await wait(40);
const sw = document.getElementById('sw_glass');
const desc = document.getElementById('sw_glassDesc').textContent;
const p = window.toggleGlassWindow();
const isPromise = !!p && typeof p.then === 'function';
await p;
report({
  checked: sw.getAttribute('aria-checked'),
  onClass: sw.classList.contains('on'),
  disabled: sw.disabled,
  desc,
  attr: document.documentElement.dataset.glass,
  enabledAfter: state.glass.enabled,
  isPromise,
  calls: window.__calls.filter(c => c[0] === 'set_glass_window').length,
});
"""


@needs_chrome
@browser
@pytest.mark.parametrize(
    ("supported", "reason", "has_method", "expected_desc"),
    [
        (False, "windows-too-old", True, "Needs Windows 11 version 22H2 or later"),
        (
            False,
            "transparency-off",
            True,
            "Turn on Transparency effects in Windows settings to use this",
        ),
        (False, "not-windows", True, "Available on Windows 11"),
        (False, "other-reason", True, "Not available on this PC"),
        (False, "", True, "Not available on this PC"),
        (True, "transparency-off", False, "Not available on this PC"),
    ],
)
def test_glass_switch_unsupported_and_missing_bridge_reasons(
    tmp_path, supported, reason, has_method, expected_desc
):
    api_js = ""
    if has_method:
        api_js = (
            "api.set_glass_window = async function (v) { "
            "window.__calls.push(['set_glass_window', v]); return { ok: true }; };"
        )
    init = {
        "glass": {
            "enabled": False,
            "supported": supported,
            "active": False,
            "reason": reason,
        }
    }
    r = probe(
        build_page(
            pref="light",
            init=init,
            api_js=api_js,
            probe=UNSUPPORTED_PROBE,
            extra_css=FAST,
        ),
        440,
        tmp_path,
        height=640,
    )
    assert r["checked"] == "false"
    assert r["onClass"] is False
    assert r["disabled"] is True
    assert r["desc"] == expected_desc
    assert r["attr"] == "off"
    assert r["enabledAfter"] is False
    assert r["isPromise"] is True
    assert r["calls"] == 0


INACTIVE_WITH_REASON_PROBE = """
await until(() => document.querySelector('.provider-row'));
await openSettings('general');
await wait(40);
const sw = document.getElementById('sw_glass');
const initial = {
  checked: sw.getAttribute('aria-checked'),
  onClass: sw.classList.contains('on'),
  disabled: sw.disabled,
  desc: document.getElementById('sw_glassDesc').textContent,
  attr: document.documentElement.dataset.glass,
  autofadeDesc: document.getElementById('sw_autofadeDesc').textContent,
};
burnrateHost.setGlass({
  enabled: true,
  supported: true,
  active: false,
  reason: 'transparency-off',
});
const pushed = {
  checked: sw.getAttribute('aria-checked'),
  onClass: sw.classList.contains('on'),
  disabled: sw.disabled,
  desc: document.getElementById('sw_glassDesc').textContent,
  attr: document.documentElement.dataset.glass,
};
const snap = () => ({
  checked: sw.getAttribute('aria-checked'),
  disabled: sw.disabled,
  desc: document.getElementById('sw_glassDesc').textContent,
  attr: document.documentElement.dataset.glass,
});
burnrateHost.setGlass({ enabled: true, supported: true, active: false, reason: 'pending' });
const pending = snap();
burnrateHost.setGlass({ enabled: true, supported: true, active: false, reason: 'apply-failed' });
const failed = snap();
report({ initial, pushed, pending, failed });
"""


@needs_chrome
@browser
def test_glass_switch_enabled_but_inactive_with_reason(tmp_path):
    api_js = "api.set_glass_window = async function (v) { return { ok: true }; };"
    init = {
        "glass": {
            "enabled": True,
            "supported": True,
            "active": False,
            "reason": "apply-failed",
        }
    }
    r = probe(
        build_page(
            pref="light",
            init=init,
            api_js=api_js,
            probe=INACTIVE_WITH_REASON_PROBE,
            extra_css=FAST,
        ),
        440,
        tmp_path,
        height=640,
    )
    assert r["initial"] == {
        "checked": "true",
        "onClass": True,
        "disabled": False,
        "desc": "Could not turn glass on. Try again.",
        "attr": "off",
        "autofadeDesc": AUTOFADE_DEFAULT_DESC,
    }
    # a switch still turning on says so; a failed one can be tried again (still enabled and clickable)
    assert r["pending"] == {
        "checked": "true",
        "disabled": False,
        "desc": "Turning on…",
        "attr": "off",
    }
    assert r["failed"] == {
        "checked": "true",
        "disabled": False,
        "desc": "Could not turn glass on. Try again.",
        "attr": "off",
    }
    assert r["pushed"] == {
        "checked": "true",
        "onClass": True,
        "disabled": False,
        "desc": "Turn on Transparency effects in Windows settings to use this",
        "attr": "off",
    }


TOGGLE_FLOW_PROBE = """
await until(() => document.querySelector('.provider-row'));
await openSettings('general');
await wait(40);
const sw = document.getElementById('sw_glass');
const out = {};

// 1. Optimistic flip + promise return + applying res.glass
const p1 = window.toggleGlassWindow();
out.p1IsPromise = !!p1 && typeof p1.then === 'function';
out.optimistic = {
  enabled: state.glass.enabled,
  checked: sw.getAttribute('aria-checked'),
  onClass: sw.classList.contains('on'),
  attr: document.documentElement.dataset.glass,
};
await until(() => window.__pending.length >= 1);
out.firstCallArg = window.__glassLog.slice();
window.__pending[0].resolve({
  ok: true,
  glass: { enabled: true, supported: true, active: true, reason: '' },
});
await p1;
out.afterFirst = {
  glass: { ...state.glass },
  checked: sw.getAttribute('aria-checked'),
  attr: document.documentElement.dataset.glass,
  autofadeDesc: document.getElementById('sw_autofadeDesc').textContent,
};

// 2. Serialised queue: rapid calls wait for the prior call before invoking API
const q1 = window.toggleGlassWindow();
const q2 = window.toggleGlassWindow();
await until(() => window.__pending.length >= 2);
await wait(10);
out.midQueue = {
  callsCount: window.__glassLog.length,
  calls: window.__glassLog.slice(),
  enabled: state.glass.enabled,
};
window.__pending[1].resolve({
  ok: true,
  glass: { enabled: false, supported: true, active: false, reason: '' },
});
await q1;
await until(() => window.__pending.length >= 3);
out.betweenQueued = {
  callsCount: window.__glassLog.length,
  calls: window.__glassLog.slice(),
};
window.__pending[2].resolve({
  ok: true,
  glass: { enabled: true, supported: true, active: true, reason: '' },
});
await q2;
out.afterQueue = {
  calls: window.__glassLog.slice(),
  glass: { ...state.glass },
  attr: document.documentElement.dataset.glass,
};

// 3. Revert on thrown error
const pThrow = window.toggleGlassWindow();
out.throwOptimistic = state.glass.enabled;
await until(() => window.__pending.length >= 4);
window.__pending[3].reject(new Error('bridge error'));
await pThrow;
out.afterThrow = {
  enabled: state.glass.enabled,
  checked: sw.getAttribute('aria-checked'),
  onClass: sw.classList.contains('on'),
};

// 4. Revert when response lacks .glass
const pMissing = window.toggleGlassWindow();
out.missingOptimistic = state.glass.enabled;
await until(() => window.__pending.length >= 5);
window.__pending[4].resolve({ ok: false });
await pMissing;
out.afterMissing = {
  enabled: state.glass.enabled,
  checked: sw.getAttribute('aria-checked'),
  onClass: sw.classList.contains('on'),
};

report(out);
"""


@needs_chrome
@browser
def test_toggle_glass_window_optimistic_queue_and_revert(tmp_path):
    api_js = """
    window.__glassLog = [];
    window.__pending = [];
    api.set_glass_window = function (next) {
      window.__glassLog.push(next);
      return new Promise(function (resolve, reject) {
        window.__pending.push({ resolve: resolve, reject: reject });
      });
    };
    """
    init = {
        "glass": {"enabled": False, "supported": True, "active": False, "reason": ""}
    }
    r = probe(
        build_page(
            pref="light",
            init=init,
            api_js=api_js,
            probe=TOGGLE_FLOW_PROBE,
            extra_css=FAST,
        ),
        440,
        tmp_path,
        height=640,
    )
    assert r["p1IsPromise"] is True
    assert r["optimistic"] == {
        "enabled": True,
        "checked": "true",
        "onClass": True,
        "attr": "off",
    }
    assert r["firstCallArg"] == [True]
    assert r["afterFirst"] == {
        "glass": {"enabled": True, "supported": True, "active": True, "reason": ""},
        "checked": "true",
        "attr": "on",
        "autofadeDesc": AUTOFADE_ON_GLASS_DESC,
    }
    # Second queued API call must not start until the first in-flight one settles.
    assert r["midQueue"] == {
        "callsCount": 2,
        "calls": [True, False],
        "enabled": True,
    }
    assert r["betweenQueued"] == {
        "callsCount": 3,
        "calls": [True, False, True],
    }
    assert r["afterQueue"] == {
        "calls": [True, False, True],
        "glass": {"enabled": True, "supported": True, "active": True, "reason": ""},
        "attr": "on",
    }
    assert r["throwOptimistic"] is False
    assert r["afterThrow"] == {"enabled": True, "checked": "true", "onClass": True}
    assert r["missingOptimistic"] is False
    assert r["afterMissing"] == {"enabled": True, "checked": "true", "onClass": True}


HOST_AND_PATCH_PROBE = """
await until(() => document.querySelector('.provider-row'));
const hostKeys = Object.keys(window.burnrateHost).sort();
await openSettings('general');
await wait(40);
const card = document.getElementById('generalSettingsCard');
const sw = document.getElementById('sw_glass');
const fadeDesc = document.getElementById('sw_autofadeDesc');
sw.focus();

burnrateHost.setGlass({
  enabled: true,
  supported: true,
  active: true,
  reason: '',
});
const afterPush = {
  attr: document.documentElement.dataset.glass,
  checked: sw.getAttribute('aria-checked'),
  onClass: sw.classList.contains('on'),
  autofadeDesc: fadeDesc.textContent,
  sameCard: document.getElementById('generalSettingsCard') === card,
  sameSwitch: document.getElementById('sw_glass') === sw,
  sameFadeDesc: document.getElementById('sw_autofadeDesc') === fadeDesc,
  focusKept: document.activeElement.id,
};

sw.click();
await wait(30);
const afterClick = {
  attr: document.documentElement.dataset.glass,
  checked: sw.getAttribute('aria-checked'),
  onClass: sw.classList.contains('on'),
  autofadeDesc: fadeDesc.textContent,
  sameCard: document.getElementById('generalSettingsCard') === card,
  sameSwitch: document.getElementById('sw_glass') === sw,
  sameFadeDesc: document.getElementById('sw_autofadeDesc') === fadeDesc,
  focusKept: document.activeElement.id,
};

report({ hostKeys, afterPush, afterClick });
"""


@needs_chrome
@browser
def test_host_set_glass_and_patch_in_place_preserve_nodes_and_focus(tmp_path):
    api_js = """
    api.set_glass_window = async function (v) {
      return {
        ok: true,
        glass: { enabled: !!v, supported: true, active: !!v, reason: '' },
      };
    };
    """
    init = {
        "glass": {"enabled": False, "supported": True, "active": False, "reason": ""}
    }
    r = probe(
        build_page(
            pref="light",
            init=init,
            api_js=api_js,
            probe=HOST_AND_PATCH_PROBE,
            extra_css=FAST,
        ),
        440,
        tmp_path,
        height=640,
    )
    assert r["hostKeys"] == [
        "notify",
        "openSettings",
        "refresh",
        "setGlass",
        "setUpdate",
    ]
    assert r["afterPush"] == {
        "attr": "on",
        "checked": "true",
        "onClass": True,
        "autofadeDesc": AUTOFADE_ON_GLASS_DESC,
        "sameCard": True,
        "sameSwitch": True,
        "sameFadeDesc": True,
        "focusKept": "sw_glass",
    }
    assert r["afterClick"] == {
        "attr": "off",
        "checked": "false",
        "onClass": False,
        "autofadeDesc": AUTOFADE_DEFAULT_DESC,
        "sameCard": True,
        "sameSwitch": True,
        "sameFadeDesc": True,
        "focusKept": "sw_glass",
    }


GLASS_STYLES_PROBE = """
await until(() => document.querySelector('#providerList > .provider-item'));
await wait(40);
const bg = (sel) => {
  const el = typeof sel === 'string' ? document.querySelector(sel) : sel;
  return el ? parseColor(getComputedStyle(el).backgroundColor) : null;
};
const out = {
  attr: document.documentElement.dataset.glass,
  theme: document.documentElement.dataset.theme,
  html: bg(document.documentElement),
  body: bg(document.body),
  shell: bg('.app-shell'),
  scrollBody: bg('.scroll-body'),
  topbar: bg('.topbar'),
  dockWrap: bg('.dock-wrap'),
  providerItem: bg('#providerList > .provider-item'),
  scopePopover: bg('#scopePopover'),
};
await openSettings('general');
await wait(40);
out.settingsSheet = bg('.settings-sheet');
report(out);
"""


@needs_chrome
@browser
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_computed_styles_with_glass_on(tmp_path, theme):
    init = {"glass": {"enabled": True, "supported": True, "active": True, "reason": ""}}
    r = probe(
        build_page(
            pref=theme,
            init=init,
            probe=GLASS_STYLES_PROBE,
            extra_css=FAST,
        ),
        440,
        tmp_path,
        height=640,
    )
    assert r["attr"] == "on"
    assert r["theme"] == theme
    assert r["html"]["a"] == 0
    assert r["body"]["a"] == 0
    assert r["scrollBody"]["a"] == 0
    assert r["topbar"]["a"] == 0
    assert r["dockWrap"]["a"] == 0

    expected_shell_rgb = [244, 246, 251] if theme == "light" else [16, 20, 30]
    assert [round(c) for c in r["shell"]["rgb"]] == expected_shell_rgb
    assert r["shell"]["a"] == pytest.approx(
        0.45 if theme == "light" else 0.30, abs=0.01
    )

    expected_plate_alpha = 0.62 if theme == "light" else 0.36
    assert r["providerItem"]["a"] == pytest.approx(expected_plate_alpha, abs=0.01)
    assert r["scopePopover"]["a"] >= 0.9
    assert r["settingsSheet"]["a"] >= 0.8


@needs_chrome
@browser
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_computed_styles_with_glass_off(tmp_path, theme):
    r = probe(
        build_page(
            pref=theme,
            probe=GLASS_STYLES_PROBE,
            extra_css=FAST,
        ),
        440,
        tmp_path,
        height=640,
    )
    assert r["attr"] == "off"
    assert r["theme"] == theme
    expected_rgb = [242, 245, 250] if theme == "light" else [11, 14, 20]
    assert r["html"]["rgb"] == expected_rgb and r["html"]["a"] == 1
    assert r["shell"]["rgb"] == expected_rgb and r["shell"]["a"] == 1


REV_PROBE = """
await until(() => document.querySelector('.provider-row'));
await openSettings('general');
await wait(40);
const sw = document.getElementById('sw_glass');
const snap = () => ({
  enabled: state.glass.enabled,
  active: state.glass.active,
  attr: document.documentElement.dataset.glass,
  checked: sw.getAttribute('aria-checked'),
});
const g = (enabled, active, rev) => {
  const o = { enabled, supported: true, active, reason: '' };
  if (rev !== undefined) o.rev = rev;
  return o;
};
const out = { boot: snap() };

// a push older than what boot applied (rev 5) is ignored
burnrateHost.setGlass(g(false, false, 3));
out.stalePush = snap();
// a newer push applies
burnrateHost.setGlass(g(true, true, 7));
out.newerPush = snap();
// an older push landing after it is ignored again
burnrateHost.setGlass(g(false, false, 6));
out.olderAfterNewer = snap();
// an equal rev is the same state and applies
burnrateHost.setGlass(g(true, true, 7));
out.equalRev = snap();

// a toggle whose result is older than what is applied: dropped, and the switch shows the applied
// state rather than the optimistic flip
window.__nextGlass = { ok: true, glass: g(false, false, 2) };
await window.toggleGlassWindow();
out.staleToggleResult = snap();

// a toggle result that is newer applies
window.__nextGlass = { ok: true, glass: g(false, false, 9) };
await window.toggleGlassWindow();
out.newerToggleResult = snap();

// a state without rev (an older host) applies as before, and does not move the remembered rev
burnrateHost.setGlass(g(true, true));
out.noRev = snap();
burnrateHost.setGlass(g(false, false, 8));
out.afterNoRevStillGuarded = snap();
report(out);
"""


@needs_chrome
@browser
def test_glass_states_with_a_lower_rev_are_ignored_whichever_way_they_arrive(tmp_path):
    api_js = (
        "api.set_glass_window = async function (v) { "
        "window.__calls.push(['set_glass_window', v]); return window.__nextGlass; };"
    )
    init = {
        "glass": {
            "enabled": True,
            "supported": True,
            "active": True,
            "reason": "",
            "rev": 5,
        }
    }
    r = probe(
        build_page(
            pref="light", init=init, api_js=api_js, probe=REV_PROBE, extra_css=FAST
        ),
        440,
        tmp_path,
        height=640,
    )
    on = {"enabled": True, "active": True, "attr": "on", "checked": "true"}
    off = {"enabled": False, "active": False, "attr": "off", "checked": "false"}
    assert r["boot"] == on
    assert r["stalePush"] == on
    assert r["newerPush"] == on
    assert r["olderAfterNewer"] == on
    assert r["equalRev"] == on
    assert r["staleToggleResult"] == on
    assert r["newerToggleResult"] == off
    assert r["noRev"] == on
    assert (
        r["afterNoRevStillGuarded"] == on
    )  # rev 8 < 9: still ignored after a rev-less state
