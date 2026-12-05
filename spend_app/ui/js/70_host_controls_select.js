function updatePinButton() {
  const button = document.getElementById("pinBtn");
  const label = state.topmost ? "Unpin window" : "Pin window above other apps";
  button.classList.toggle("active", state.topmost);
  button.setAttribute("aria-pressed", String(state.topmost));
  button.setAttribute("aria-label", label);
  button.title = label;
}

let pinUpdatePending = false;
window.toggleTopmost = async function() {
  if (pinUpdatePending) return;
  const desired = !state.topmost;
  const button = document.getElementById("pinBtn");
  pinUpdatePending = true;
  button.disabled = true;
  try {
    if (apiAvailable()) {
      const result = await window.pywebview.api.set_topmost(desired);
      if (!result || !result.ok) {
        showToast((result && result.error) || "Could not change the window pin");
        return;
      }
    }
    state.topmost = desired;
    updatePinButton();
    if (state.settingsOpen && state.settingsTab === "general" && !patchGeneralSettingsInPlace()) {
      renderSettingsBody();
    }
  } catch (err) {
    showToast("Could not change the window pin");
  } finally {
    pinUpdatePending = false;
    button.disabled = false;
  }
};

function renderGeneralTabIfOpen() {
  if (state.settingsOpen && state.settingsTab === "general") renderSettingsBody();
}

window.selectTheme = async function(pref) {
  if (pref !== "system" && pref !== "light" && pref !== "dark") return;
  state.theme = pref;
  window.burnrateTheme.apply(pref);
  if (!patchGeneralSettingsInPlace()) renderGeneralTabIfOpen();
  if (apiHas("set_theme")) {
    try { await window.pywebview.api.set_theme(pref); } catch (err) { showToast("Could not save the theme"); }
  }
};

async function toggleHostFlag(stateKey, method, resultKey, failMessage) {
  if (!apiHas(method)) return;
  const desired = !state[stateKey];
  state[stateKey] = desired;
  if (!patchGeneralSettingsInPlace()) renderGeneralTabIfOpen();
  let res = null;
  try { res = await window.pywebview.api[method](desired); } catch (err) { res = null; }
  if (res && res.ok) {
    state[stateKey] = res[resultKey] !== undefined ? !!res[resultKey] : desired;
  } else {
    state[stateKey] = !desired;
    showToast((res && res.error) || failMessage);
  }
  if (!patchGeneralSettingsInPlace()) renderGeneralTabIfOpen();
}
window.toggleCloseToTray = () => toggleHostFlag("closeToTray", "set_close_to_tray", "closeToTray", "Could not change tray behavior");
window.toggleCloseToTab = () => toggleHostFlag("closeToTab", "set_close_to_tab", "closeToTab", "Could not change close behavior");
window.toggleHideFromTaskbar = () => toggleHostFlag("hideFromTaskbar", "set_hide_from_taskbar", "hideFromTaskbar", "Could not change taskbar visibility");
window.toggleLowQuotaAlerts = () => toggleHostFlag("lowQuotaAlerts", "set_low_quota_alerts", "lowQuotaAlerts", "Could not change notifications");

window.quitApp = function() {
  if (apiHas("quit_app")) window.pywebview.api.quit_app();
};

function normalizeUpdate(res) {
  return {
    current: res.current || "",
    available: !!res.available,
    version: res.version || "",
    notes: res.notes || "",
    pageUrl: res.pageUrl || "",
    canInstall: !!res.canInstall,
    progress: res.progress && typeof res.progress === "object" ? res.progress : null
  };
}

function updateGearDot() {
  const has = !!(state.updateInfo && state.updateInfo.available);
  const btn = document.getElementById("settingsBtn");
  if (!btn) return;
  btn.classList.toggle("has-update", has);
  btn.setAttribute("aria-label", has ? "Settings and sources, update available" : "Settings and sources");
}

window.checkForUpdates = async function() {
  const st = state.updateCheck.status;
  if (!apiHas("check_for_update") || st === "checking" || st === "installing" || st === "restarting") return;
  state.updateCheck = { status: "checking", error: "" };
  if (!patchGeneralSettingsInPlace()) renderGeneralTabIfOpen();
  try {
    const res = await window.pywebview.api.check_for_update();
    if (res && res.ok) {
      state.updateInfo = normalizeUpdate(res);
      state.updateCheck = { status: "done", error: "" };
      if (state.update && state.update.lastError) state.update = { ...state.update, lastError: "" };
    } else {
      state.updateCheck = { status: "done", error: (res && res.error) || "Could not check for updates." };
    }
  } catch (err) {
    state.updateCheck = { status: "done", error: "Could not check for updates." };
  }
  updateGearDot();
  if (!patchGeneralSettingsInPlace()) renderGeneralTabIfOpen();
};

window.installUpdate = async function() {
  const st = state.updateCheck.status;
  if (!apiHas("install_update") || st === "installing" || st === "restarting") return;
  state.updateCheck = { status: "installing", error: "" };
  if (state.update && state.update.lastError) state.update = { ...state.update, lastError: "" };
  if (state.updateInfo && state.updateInfo.progress) {
    state.updateInfo = { ...state.updateInfo, progress: null };
  }
  if (!patchGeneralSettingsInPlace()) renderGeneralTabIfOpen();
  let res = null;
  try { res = await window.pywebview.api.install_update(); } catch (err) { res = null; }
  if (res && res.ok) {
    state.updateCheck = { status: "restarting", error: "" };
  } else {
    if (state.updateInfo && state.updateInfo.progress) {
      state.updateInfo = { ...state.updateInfo, progress: null };
    }
    state.updateCheck = { status: "done", error: (res && res.error) || "The update could not be installed." };
  }
  if (!patchGeneralSettingsInPlace()) renderGeneralTabIfOpen();
};

window.openUpdatePage = function(url) {
  if (apiHas("open_external")) {
    window.pywebview.api.open_external(url);
    return false;
  }
  return true;
};

window.toggleAutoFade = async function() {
  state.autoFade = !state.autoFade;
  if (!patchGeneralSettingsInPlace()) renderGeneralTabIfOpen();
  if (apiAvailable() && window.pywebview.api.set_auto_fade) {
    await window.pywebview.api.set_auto_fade(state.autoFade);
  }
};

/* Glass window: html[data-glass] is "on" exactly when state.glass.active. */
let glassApplied = { enabled: false, supported: false, active: false, reason: "" };
function applyGlassState(raw) {
  const g = raw && typeof raw === "object" ? raw : {};
  /* Python numbers every state it hands out (rev only grows): ignore anything older than what is applied.
     A state without rev (an older host) is applied as before. */
  const rev = Number.isInteger(g.rev) ? g.rev : null;
  if (rev !== null) {
    if (state.glassRev !== null && rev < state.glassRev) return false;
    state.glassRev = rev;
  }
  state.glass = {
    enabled: !!g.enabled,
    supported: !!g.supported,
    active: !!g.active,
    reason: typeof g.reason === "string" ? g.reason : ""
  };
  glassApplied = { ...state.glass };
  document.documentElement.dataset.glass = state.glass.active ? "on" : "off";
  syncGlassSwitch();
  return true;
}

let glassQueue = Promise.resolve();
window.toggleGlassWindow = function() {
  if (!apiHas("set_glass_window") || !state.glass.supported) return glassQueue;
  const next = !state.glass.enabled;
  state.glass.enabled = next;
  syncGlassSwitch();
  glassQueue = glassQueue.then(async () => {
    let res = null;
    try { res = await window.pywebview.api.set_glass_window(next); } catch (err) { res = null; }
    if (res && res.glass && typeof res.glass === "object") {
      /* A result older than what is already applied is dropped; show the applied state, not the optimistic flip. */
      if (!applyGlassState(res.glass)) {
        state.glass = { ...glassApplied };
        syncGlassSwitch();
      }
    } else {
      state.glass.enabled = !next;
      syncGlassSwitch();
    }
  });
  return glassQueue;
};

window.selectIdleOpacity = async function(val) {
  state.idleOpacity = Number(val);
  if (!patchGeneralSettingsInPlace()) renderGeneralTabIfOpen();
  if (apiAvailable() && window.pywebview.api.set_idle_opacity) {
    await window.pywebview.api.set_idle_opacity(state.idleOpacity);
  }
};

function pillLimitOptionsHtml() {
  const current = state.pillLimit || "";
  const providers = Array.isArray(state.report?.providers) ? state.report.providers : [];
  const opts = [["", "Auto (most urgent)"]];
  const seen = new Set([""]);
  for (const p of providers) {
    if (!p || (p.remaining && p.remaining.kind === "usage_only")) continue;
    const key = String(p.key || "").trim();
    if (!key) continue;
    const title = p.profile ? `${p.name || key} · ${p.profile}` : String(p.name || key);
    const windows = (p.windows || []).filter(w => w && w.unit !== "usd" && String(w.limitKey || "").trim());
    for (const w of windows) {
      const id = `${key}::${String(w.limitKey).trim()}`;
      if (seen.has(id)) continue;
      seen.add(id);
      opts.push([id, `${title} · ${limitName(w)}`]);
    }
    const isBal = (p.remaining && p.remaining.kind === "balance") || (p.fundsRemainingUsd != null && !windows.length);
    if (isBal) {
      const id = `${key}::balance`;
      if (!seen.has(id)) {
        seen.add(id);
        opts.push([id, `${title} · Balance`]);
      }
    }
  }
  if (current && !seen.has(current)) {
    opts.push([current, current.replace("::", " · ")]);
  }
  return opts.map(([val, lbl]) =>
    `<option value="${esc(val)}"${val === current ? " selected" : ""}>${esc(lbl)}</option>`
  ).join("");
}

const CP_CHEVRON_SVG = '<svg class="cp-select-caret" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>';
const CP_CHECK_SVG = '<svg class="cp-select-check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 12 5 5 9-10"/></svg>';
const CP_AUTO_SVG = '<span class="cp-select-ico is-auto" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2 3 14h9l-1 8 10-12h-9l1-8z"/></svg></span>';

function pillLimitOptionsData() {
  const current = state.pillLimit || "";
  const providers = Array.isArray(state.report?.providers) ? state.report.providers : [];
  const opts = [{
    value: "",
    label: "Auto (most urgent)",
    sub: "Tracks tightest active window",
    iconHtml: CP_AUTO_SVG,
    badge: "Auto",
    badgeTone: "is-auto",
  }];
  const seen = new Set([""]);
  for (const p of providers) {
    if (!p || (p.remaining && p.remaining.kind === "usage_only")) continue;
    const key = String(p.key || "").trim();
    if (!key) continue;
    const title = p.profile ? `${p.name || key} · ${p.profile}` : String(p.name || key);
    const iconHtml = logoHtml(key, "cp-select-ico", false);
    const windows = (p.windows || []).filter(w => w && w.unit !== "usd" && String(w.limitKey || "").trim());
    for (const w of windows) {
      const id = `${key}::${String(w.limitKey).trim()}`;
      if (seen.has(id)) continue;
      seen.add(id);
      const rem = typeof w.remainingPct === "number" && Number.isFinite(w.remainingPct) ? Math.round(w.remainingPct) : null;
      const badge = rem !== null ? `${rem}%` : (w.unavailable ? "Idle" : "");
      const badgeTone = rem === null ? "" : (rem <= 15 ? "is-danger" : rem <= 35 ? "is-warn" : "is-ok");
      opts.push({
        value: id,
        label: `${title} · ${limitName(w)}`,
        sub: title,
        iconHtml,
        badge,
        badgeTone,
      });
    }
    const isBal = (p.remaining && p.remaining.kind === "balance") || (p.fundsRemainingUsd != null && !windows.length);
    if (isBal) {
      const id = `${key}::balance`;
      if (!seen.has(id)) {
        seen.add(id);
        const bal = p.fundsRemainingUsd != null ? `$${Number(p.fundsRemainingUsd).toFixed(2)}` : "";
        opts.push({
          value: id,
          label: `${title} · Balance`,
          sub: "Prepaid API balance",
          iconHtml,
          badge: bal,
          badgeTone: "is-bal",
        });
      }
    }
  }
  if (current && !seen.has(current)) {
    opts.push({
      value: current,
      label: current.replace("::", " · "),
      iconHtml: CP_AUTO_SVG,
      badge: "",
      badgeTone: "",
    });
  }
  return opts;
}

function buildCpSelectHtml({ id = "", name = "", labelledBy = "", value = "", disabled = false, inline = false, onSelectAction = "", options = [] }) {
  const active = options.find(o => o.value === value) || options[0] || { value: "", label: "" };
  const activeBadge = active.badge
    ? `<span class="cp-select-badge ${esc(active.badgeTone || "")}">${esc(active.badge)}</span>`
    : "";
  const hiddenInput = name ? `<input type="hidden" name="${esc(name)}" value="${esc(active.value)}">` : "";
  return `
    <div class="cp-select${inline ? " is-inline" : ""}" data-cp-select="${esc(onSelectAction || name || id)}">
      ${hiddenInput}
      <button class="cp-select-btn" type="button"${id ? ` id="${esc(id)}"` : ""}${labelledBy ? ` aria-labelledby="${esc(labelledBy)}"` : ""} role="combobox" aria-haspopup="listbox" aria-expanded="false" data-value="${esc(active.value)}" ${disabled ? "disabled" : ""}>
        <span class="cp-select-val">
          ${active.iconHtml || ""}
          <span class="cp-select-label">${esc(active.label)}</span>
        </span>
        <span class="cp-select-right">${activeBadge}${CP_CHEVRON_SVG}</span>
      </button>
      <div class="cp-select-menu" role="listbox"${labelledBy ? ` aria-labelledby="${esc(labelledBy)}"` : ""}>
        ${options.map(opt => {
          const isSel = opt.value === active.value;
          return `
            <button class="cp-select-opt${isSel ? " is-selected" : ""}" type="button" role="option" aria-selected="${isSel ? "true" : "false"}" data-cp-opt-value="${esc(opt.value)}" data-cp-opt-label="${esc(opt.label)}" data-cp-opt-badge="${esc(opt.badge || "")}" data-cp-opt-tone="${esc(opt.badgeTone || "")}">
              ${opt.iconHtml || ""}
              <span class="cp-select-opt-text">
                <span class="cp-select-opt-main">${esc(opt.label)}</span>
                ${opt.sub ? `<span class="cp-select-opt-sub">${esc(opt.sub)}</span>` : ""}
              </span>
              ${opt.badge ? `<span class="cp-select-badge ${esc(opt.badgeTone || "")}">${esc(opt.badge)}</span>` : ""}
              ${CP_CHECK_SVG}
            </button>
          `;
        }).join("")}
      </div>
    </div>
  `;
}

function closeCpSelect(restoreFocus = false) {
  const openEl = document.querySelector(".cp-select.open");
  if (!openEl) return false;
  openEl.classList.remove("open", "open-up");
  const btn = openEl.querySelector(".cp-select-btn");
  if (btn) {
    btn.setAttribute("aria-expanded", "false");
    if (restoreFocus) btn.focus();
  }
  return true;
}

document.addEventListener("click", (e) => {
  const opt = e.target.closest(".cp-select-opt");
  if (opt) {
    const wrap = opt.closest(".cp-select");
    if (!wrap) return;
    const val = opt.dataset.cpOptValue || "";
    const lbl = opt.dataset.cpOptLabel || "";
    const badge = opt.dataset.cpOptBadge || "";
    const tone = opt.dataset.cpOptTone || "";
    const action = wrap.dataset.cpSelect || "";
    const btn = wrap.querySelector(".cp-select-btn");
    const hidden = wrap.querySelector('input[type="hidden"]');
    if (hidden) hidden.value = val;
    if (btn) {
      btn.dataset.value = val;
      const ico = opt.querySelector(".cp-select-ico");
      const valWrap = btn.querySelector(".cp-select-val");
      if (valWrap) {
        valWrap.innerHTML = `${ico ? ico.outerHTML : ""}<span class="cp-select-label">${esc(lbl)}</span>`;
      }
      const rightWrap = btn.querySelector(".cp-select-right");
      if (rightWrap) {
        rightWrap.innerHTML = `${badge ? `<span class="cp-select-badge ${esc(tone)}">${esc(badge)}</span>` : ""}${CP_CHEVRON_SVG}`;
      }
    }
    wrap.querySelectorAll(".cp-select-opt").forEach(o => {
      const sel = o === opt;
      o.classList.toggle("is-selected", sel);
      o.setAttribute("aria-selected", sel ? "true" : "false");
    });
    closeCpSelect(true);
    if (action === "pillLimit") {
      selectPillLimit(val);
    } else if (action === "quickPeekHotkey") {
      selectQuickPeekHotkey(val);
    }
    return;
  }

  const btn = e.target.closest(".cp-select-btn");
  if (btn) {
    if (btn.disabled) return;
    const wrap = btn.closest(".cp-select");
    const wasOpen = wrap.classList.contains("open");
    closeCpSelect(false);
    if (!wasOpen) {
      const rect = btn.getBoundingClientRect();
      const spaceBelow = window.innerHeight - rect.bottom;
      wrap.classList.toggle("open-up", spaceBelow < 240 && rect.top > spaceBelow);
      wrap.classList.add("open");
      btn.setAttribute("aria-expanded", "true");
    }
    return;
  }

  if (!e.target.closest(".cp-select")) {
    closeCpSelect(false);
  }
});

document.addEventListener("keydown", (e) => {
  const wrap = e.target.closest && e.target.closest(".cp-select");
  if (!wrap) return;
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    const opts = [...wrap.querySelectorAll(".cp-select-opt")];
    if (!opts.length) return;
    e.preventDefault();
    if (!wrap.classList.contains("open")) {
      wrap.querySelector(".cp-select-btn")?.click();
    }
    const cur = opts.indexOf(document.activeElement);
    const dir = e.key === "ArrowDown" ? 1 : -1;
    const next = cur < 0 ? Math.max(0, opts.findIndex(o => o.classList.contains("is-selected"))) : (cur + dir + opts.length) % opts.length;
    opts[next]?.focus();
  }
});

window.selectPillLimit = async function(val) {
  state.pillLimit = val ? String(val) : null;
  if (apiAvailable() && window.pywebview.api.set_pill_limit) {
    const res = await window.pywebview.api.set_pill_limit(state.pillLimit);
    if (res && "pillLimit" in res) state.pillLimit = res.pillLimit || null;
  }
  showToast(state.pillLimit ? "Pinned limit to floating pill" : "Floating pill set to Auto");
};

window.syncPillLimitFromHost = function(val) {
  state.pillLimit = val ? String(val) : null;
  if (state.settingsOpen && state.settingsTab === "general") renderSettingsBody();
};

function applyHotkeyState(raw) {
  if (!raw || typeof raw !== "object") return;
  const hk = state.quickPeekHotkey;
  const presets = Array.isArray(raw.presets) && raw.presets.length
    ? raw.presets.map(p => ({ id: String(p.id ?? ""), label: String(p.label || p.id || "Off") }))
    : hk.presets;
  const offPreset = presets.find(p => !p.id || p.id.toLowerCase() === "off") || presets[0];
  const rawShortcut = raw.shortcut !== undefined && raw.shortcut !== null ? String(raw.shortcut) : "";
  const effective = (!raw.enabled || !rawShortcut || rawShortcut.toLowerCase() === "off")
    ? (offPreset ? offPreset.id : "off")
    : rawShortcut;
  hk.presets = presets;
  hk.supported = raw.supported !== undefined ? !!raw.supported : hk.supported;
  hk.enabled = !!raw.enabled;
  hk.shortcut = effective;
  hk.registered = !!raw.registered;
  hk.conflict = !!raw.conflict;
  hk.error = raw.error ? String(raw.error) : "";
  hk.loaded = true;
}

function quickPeekHotkeyOptionsData() {
  const hk = state.quickPeekHotkey;
  const presets = Array.isArray(hk.presets) && hk.presets.length
    ? hk.presets
    : [
        { id: "off", label: "Off" },
        { id: "ctrl+alt+b", label: "Ctrl+Alt+B" },
        { id: "ctrl+shift+b", label: "Ctrl+Shift+B" },
        { id: "win+alt+b", label: "Win+Alt+B" }
      ];
  return presets.map(p => ({
    value: String(p.id ?? ""),
    label: String(p.label || p.id || "Off"),
    badge: (!p.id || String(p.id).toLowerCase() === "off") ? "" : (hk.shortcut === p.id && hk.conflict ? "Conflict" : ""),
    badgeTone: (hk.shortcut === p.id && hk.conflict) ? "is-danger" : ""
  }));
}

function quickPeekHotkeySig() {
  const hk = state.quickPeekHotkey || {};
  return JSON.stringify({
    supported: !!hk.supported,
    enabled: !!hk.enabled,
    shortcut: String(hk.shortcut || "off"),
    registered: !!hk.registered,
    conflict: !!hk.conflict,
    error: String(hk.error || ""),
    busy: !!hk.busy,
    canSet: apiHas("set_quick_peek_hotkey"),
    presets: Array.isArray(hk.presets) ? hk.presets : []
  });
}

function quickPeekHotkeyRowHtml() {
  const hk = state.quickPeekHotkey;
  let statusHtml = "";
  if (hk.conflict) {
    statusHtml = `<div class="hotkey-status-wrap"><div class="setting-note err" id="quickPeekHotkeyStatus" role="alert">${esc(hk.error || "That shortcut is already used by another app. Pick a different shortcut.")}</div></div>`;
  } else if (!hk.supported) {
    statusHtml = '<div class="hotkey-status-wrap"><div class="setting-note" id="quickPeekHotkeyStatus">Global quick-peek hotkey is available on Windows.</div></div>';
  } else if (hk.error) {
    statusHtml = `<div class="hotkey-status-wrap"><div class="setting-note err" id="quickPeekHotkeyStatus" role="alert">${esc(hk.error)}</div></div>`;
  }
  return `
    <div class="toggle-row wrap">
      <div>
        <div class="source-name" id="quickPeekHotkeyLabel">Quick-peek hotkey</div>
        <div class="source-meta">Show or hide BURNRATE from anywhere with a global shortcut</div>
      </div>
      ${buildCpSelectHtml({
        id: "quickPeekHotkeySelect",
        labelledBy: "quickPeekHotkeyLabel",
        inline: true,
        value: hk.shortcut,
        disabled: !hk.supported || !!hk.busy || !apiHas("set_quick_peek_hotkey"),
        onSelectAction: "quickPeekHotkey",
        options: quickPeekHotkeyOptionsData(),
      })}
    </div>
    ${statusHtml}`;
}

window.loadHotkeyState = async function(force = false) {
  if (!apiHas("hotkey_state")) return;
  const hk = state.quickPeekHotkey;
  if (hk.loaded && !force) return;
  try {
    const res = await window.pywebview.api.hotkey_state();
    if (res && typeof res === "object") applyHotkeyState(res);
  } catch (err) {
    hk.loaded = true;
  }
  if (state.settingsOpen && state.settingsTab === "general" && !patchGeneralSettingsInPlace()) {
    renderSettingsBody();
  }
};

window.selectQuickPeekHotkey = async function(shortcut) {
  if (!apiHas("set_quick_peek_hotkey")) return;
  const hk = state.quickPeekHotkey;
  if (hk.busy) return;
  const target = String(shortcut ?? "off");
  const prevShortcut = hk.shortcut;
  const prevEnabled = hk.enabled;
  const prevRegistered = hk.registered;
  const prevConflict = hk.conflict;
  const hkSlotBefore = document.getElementById("quickPeekHotkeySlot");
  const hadFocus = !!(hkSlotBefore && document.activeElement && hkSlotBefore.contains(document.activeElement));
  hk.busy = true;
  hk.shortcut = target;
  if (!patchGeneralSettingsInPlace()) renderGeneralTabIfOpen();
  let res = null;
  let rejected = false;
  try {
    res = await window.pywebview.api.set_quick_peek_hotkey(target);
  } catch (err) {
    rejected = true;
    res = { ok: false, error: "Could not change quick-peek hotkey." };
  }
  hk.busy = false;
  if (rejected) {
    hk.shortcut = prevShortcut;
    hk.enabled = prevEnabled;
    hk.registered = prevRegistered;
    hk.conflict = prevConflict;
    hk.error = "Could not change quick-peek hotkey.";
  } else if (res && typeof res === "object") {
    const hasStateFields = ("shortcut" in res) || ("enabled" in res) || ("registered" in res) || ("conflict" in res) || ("supported" in res);
    if (hasStateFields) {
      applyHotkeyState(res);
    } else {
      hk.shortcut = prevShortcut;
      hk.enabled = prevEnabled;
      hk.registered = prevRegistered;
      hk.conflict = prevConflict;
      hk.error = res.error ? String(res.error) : (res.ok ? "" : "Could not change quick-peek hotkey.");
    }
  } else {
    hk.shortcut = prevShortcut;
    hk.enabled = prevEnabled;
    hk.registered = prevRegistered;
    hk.conflict = prevConflict;
    hk.error = "Could not change quick-peek hotkey.";
  }
  const isOff = !hk.shortcut || hk.shortcut.toLowerCase() === "off";
  if (hk.conflict) {
    showToast(hk.error || "Shortcut conflict — choose another key combination");
  } else if (res && res.ok && !hk.error && (isOff || hk.registered)) {
    if (isOff || !hk.enabled) {
      showToast("Quick-peek hotkey turned off");
    } else {
      const matched = (hk.presets || []).find(p => p.id === hk.shortcut);
      const label = matched ? matched.label : hk.shortcut;
      showToast(`Quick-peek hotkey set to ${label}`);
    }
  } else if (res && res.ok && !hk.error && !isOff && !hk.registered) {
    showToast("Quick-peek hotkey saved (not registered yet)");
  } else {
    showToast(hk.error || (res && res.error) || "Could not change quick-peek hotkey");
  }
  if (!patchGeneralSettingsInPlace()) renderGeneralTabIfOpen();
  if (hadFocus && state.settingsOpen && state.settingsTab === "general") {
    const body = document.getElementById("sheetBody");
    const active = document.activeElement;
    if (!body || !active || !body.contains(active) || active === document.body) {
      const combo = document.getElementById("quickPeekHotkeySelect");
      if (combo && !combo.disabled) combo.focus({ preventScroll: true });
    }
  }
};

window.resetProviderOrder = async function() {
  state.providerOrder = [];
  if (apiAvailable() && window.pywebview.api.save_provider_order) {
    await window.pywebview.api.save_provider_order([]);
  }
  renderGeneralTabIfOpen();
  loadUsage(false, false);
  showToast("Provider order reset");
};
