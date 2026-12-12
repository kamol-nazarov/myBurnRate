/* Scope Popover */
function closeScopePopover(returnFocus = true) {
  const pop = document.getElementById("scopePopover");
  if (!pop.classList.contains("open")) return false;
  pop.classList.remove("open");
  document.getElementById("scopeBackdrop").classList.remove("open");
  pop.inert = true;
  const trigger = document.getElementById("scopeBtn");
  trigger.setAttribute("aria-expanded", "false");
  syncUiBusy();
  if (returnFocus) trigger.focus();
  return true;
}

/* Anchor the menu to whichever edge of the trigger keeps it on screen. In the
   narrow layout the trigger wraps to the left of a second row, so right-edge
   anchoring would push the 194px menu past the window's left edge. */
function positionScopePopover() {
  const pop = document.getElementById("scopePopover");
  const btnRect = document.getElementById("scopeBtn").getBoundingClientRect();
  const margin = 8;
  const viewW = document.documentElement.clientWidth || window.innerWidth;
  const width = Math.min(194, viewW - margin * 2);
  const alignLeft = btnRect.left + btnRect.width / 2 < viewW / 2;
  const preferred = alignLeft ? btnRect.left : btnRect.right - width;
  const left = Math.max(margin, Math.min(Math.round(preferred), viewW - width - margin));
  pop.style.width = `${width}px`;
  pop.style.top = `${Math.round(btnRect.bottom + 5)}px`;
  pop.style.left = `${left}px`;
  pop.style.right = "auto";
  pop.style.transformOrigin = alignLeft ? "top left" : "top right";
}

function toggleScopePopover() {
  closeH9RangePopover(false);
  const pop = document.getElementById("scopePopover");
  const back = document.getElementById("scopeBackdrop");
  if (pop.classList.contains("open")) {
    closeScopePopover(true);
    return;
  }
  positionScopePopover();

  const machines = state.report?.machines || [];
  const items = [{ id: "all", name: "All computers", online: true }, ...machines];
  pop.innerHTML = items.map(m => `
    <button class="scope-opt ${state.machine === m.id ? "selected" : ""}" type="button" role="menuitemradio" aria-checked="${state.machine === m.id}" data-scope-id="${esc(m.id)}">
      <span>
        ${m.id !== "all" ? `<span class="scope-dot ${m.online === false ? "offline" : ""}" aria-hidden="true"></span>` : ""}
        ${esc(m.name || m.id)}
      </span>
      ${state.machine === m.id ? '<span aria-hidden="true">✓</span>' : ""}
    </button>
  `).join("");
  pop.inert = false;
  pop.classList.add("open");
  back.classList.add("open");
  document.getElementById("scopeBtn").setAttribute("aria-expanded", "true");
  syncUiBusy();
  (pop.querySelector(".scope-opt.selected") || pop.querySelector(".scope-opt"))?.focus();
}

document.getElementById("scopePopover").addEventListener("keydown", (e) => {
  const opts = Array.from(document.querySelectorAll("#scopePopover .scope-opt"));
  const at = opts.indexOf(document.activeElement);
  let next = -1;
  if (e.key === "ArrowDown") next = (at + 1) % opts.length;
  else if (e.key === "ArrowUp") next = (at - 1 + opts.length) % opts.length;
  else if (e.key === "Home") next = 0;
  else if (e.key === "End") next = opts.length - 1;
  else if (e.key === "Tab") { e.preventDefault(); closeScopePopover(true); return; }
  if (next >= 0) {
    e.preventDefault();
    opts[next].focus();
  }
});

window.selectScope = function(machineId) {
  if (machineId !== state.machine && state.h9View === "detail") resetH9DetailData();
  state.machine = machineId;
  state.providerFilter = "all";
  closeScopePopover(true);
  loadUsage(false, true, { fromSwitch: true });
};

/* Settings Sheet */
window.openSettings = async function(tab = "sources", trigger = null) {
  closeScopePopover(false);
  closeH9RangePopover(false);
  const sheet = document.getElementById("settingsSheet");
  const wasOpen = state.settingsOpen;
  if (!wasOpen) {
    state.settingsTrigger = trigger;
    document.getElementById("sourceQuery").value = "";
  }
  state.settingsOpen = true;
  syncUiBusy();
  setSettingsTab(tab, false);
  sheet.inert = false;
  const shellEl = document.getElementById("appShell");
  shellEl.inert = true;
  shellEl.classList.add("sheet-open");
  sheet.classList.add("open");
  if (!wasOpen) {
    (sheet.querySelector(".sheet-tab.active") || document.getElementById("settingsDoneBtn")).focus();
  }
  await refreshSettingsData();
};

window.closeSettings = function(returnFocus = true) {
  if (!state.settingsOpen) return;
  /* H11 settings */
  h11StopScanPollIfIdle();
  state.settingsOpen = false;
  state.forceReauthSignIn = false;
  const sheet = document.getElementById("settingsSheet");
  sheet.classList.remove("open");
  sheet.inert = true;
  const shellEl = document.getElementById("appShell");
  shellEl.inert = false;
  shellEl.classList.remove("sheet-open");
  syncUiBusy();
  if (returnFocus) (state.settingsTrigger || document.getElementById("settingsBtn")).focus();
  state.settingsTrigger = null;
};

function setSettingsTab(tab, rerender = true) {
  const changed = tab !== state.settingsTab;
  state.settingsTab = tab;
  const tabBar = document.querySelector(".sheet-tabs");
  const tabs = Array.from(document.querySelectorAll(".sheet-tab"));
  const idx = Math.max(0, tabs.findIndex(b => b.dataset.tab === tab));
  if (tabBar) tabBar.dataset.idx = String(idx);
  tabs.forEach(b => {
    const on = b.dataset.tab === tab;
    b.classList.toggle("active", on);
    b.setAttribute("aria-selected", String(on));
    b.tabIndex = on ? 0 : -1;
  });
  if (rerender || state.settingsOpen) renderSettingsBody();
  if (changed) {
    const body = document.getElementById("sheetBody");
    if (body) {
      body.scrollTop = 0;
      body.classList.remove("tab-switch");
      void body.offsetWidth;
      body.classList.add("tab-switch");
    }
  }
  if (tab === "plans" && !state.planSettings.editor) loadPlanSettings();
  /* H11 settings */
  h11EnsureSettingsTabExtras(tab);
}

function sourcesEditorHasActiveDraft() {
  if (!state.settingsOpen || state.settingsTab !== "sources") return false;
  if (!state.editingSource && !state.addingProvider) return false;
  const body = document.getElementById("sheetBody");
  if (!body) return false;
  const active = document.activeElement;
  const inputs = [];
  if (state.editingSource) {
    const srcInp = document.getElementById("srcInput_" + state.editingSource);
    const profInp = document.getElementById("profName_" + state.editingSource);
    if (srcInp && body.contains(srcInp)) inputs.push(srcInp);
    if (profInp && body.contains(profInp)) inputs.push(profInp);
  }
  if (state.addingProvider) {
    const addPath = document.getElementById("addPath_" + state.addingProvider);
    const addName = document.getElementById("addName_" + state.addingProvider);
    if (addPath && body.contains(addPath)) inputs.push(addPath);
    if (addName && body.contains(addName)) inputs.push(addName);
  }
  for (const inp of inputs) {
    if (!inp || inp.hidden || inp.disabled) continue;
    if (active === inp) return true;
    const val = String(inp.value ?? "");
    const def = String(inp.defaultValue ?? "");
    if (val !== def) return true;
    if (inp.id.startsWith("srcInput_") && inp.type === "password" && val.trim() !== "") return true;
  }
  return false;
}

async function refreshSettingsData() {
  if (!apiAvailable()) return;
  let res = null;
  try {
    res = await window.pywebview.api.get_settings_data();
  } catch (err) {
    showToast("Could not load settings.");
    return;
  }
  if (res && res.ok) {
    state.settingsData = res;
    if (state.settingsOpen && state.settingsTab !== "plans" && !sourcesEditorHasActiveDraft()) renderSettingsBody();
  } else if (res && res.error) {
    showToast(res.error);
  }
  /* H11 settings */
  if (state.settingsOpen) h11EnsureSettingsTabExtras(state.settingsTab);
}

// Limit search to the display names. Keep paths, detected folders, connection
// details, and the contents of any editor out of the search index.
function filterSources(resetScroll = false) {
  const finder = document.getElementById("sourceFinder");
  const groups = document.getElementById("sourceGroups");
  const conns = state.settingsData?.connections || [];
  if (state.settingsTab !== "sources" || !groups || !conns.length) {
    finder.hidden = true;
    return;
  }
  const input = document.getElementById("sourceQuery");
  const editing = !!(state.editingSource || state.addingProvider);
  const profiles = conns.map(connectionProfiles);
  const many = profiles.reduce((count, items) => count + items.length, 0) >= 4;
  if (!many) input.value = "";
  finder.hidden = !many || editing;
  const terms = input.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  let visible = 0;
  conns.forEach((c, i) => {
    const row = groups.children[i];
    if (!row) return;
    const names = [c.name, ...profiles[i].map(p => p.name)].filter(Boolean).join(" ").toLowerCase();
    const active = state.editingProfile?.source === c.source || state.addingProvider === c.source;
    row.hidden = !active && !terms.every(term => names.includes(term));
    if (!row.hidden) visible++;
  });
  document.getElementById("sourceMatches").textContent = terms.length ? visible + " of " + conns.length : "";
  document.getElementById("clearSources").hidden = !input.value;
  document.getElementById("sourceEmpty").hidden = visible !== 0;
  if (resetScroll) document.getElementById("sheetBody").scrollTop = 0;
}

function resetSourceSearch() {
  const input = document.getElementById("sourceQuery");
  input.value = "";
  filterSources(true);
  input.focus({ preventScroll: true });
}
document.getElementById("sourceQuery").addEventListener("input", () => filterSources(true));
document.getElementById("clearSources").addEventListener("click", resetSourceSearch);
document.addEventListener("keydown", e => {
  if (!state.settingsOpen || state.settingsTab !== "sources" || document.getElementById("sourceFinder").hidden ||
      !(e.ctrlKey || e.metaKey) || e.altKey || e.key.toLowerCase() !== "f") return;
  e.preventDefault();
  const input = document.getElementById("sourceQuery");
  input.focus();
  input.select();
});

function renderSettingsBody() {
  const body = document.getElementById("sheetBody");
  const active = document.activeElement;
  let focusId = null;
  let focusIdx = -1;
  if (body.contains(active)) {
    if (active.id) focusId = active.id;
    else focusIdx = Array.from(body.querySelectorAll("button, input, a")).indexOf(active);
  }
  paintSettingsBody();
  filterSources();
  let target = null;
  if (focusId) target = document.getElementById(focusId);
  else if (focusIdx >= 0) target = body.querySelectorAll("button, input, a")[focusIdx];
  if (target && state.settingsOpen) target.focus({ preventScroll: true });
}

function switchRow(id, title, desc, on, action, disabled) {
  return `
    <div class="toggle-row">
      <div>
        <div class="source-name" id="${id}Label">${title}</div>
        <div class="source-meta" id="${id}Desc">${desc}</div>
      </div>
      <button class="switch ${on ? "on" : ""}" id="${id}" type="button" role="switch" aria-checked="${on ? "true" : "false"}" aria-labelledby="${id}Label" aria-describedby="${id}Desc" data-switch-action="${esc(action)}"${disabled ? " disabled" : ""}></button>
    </div>`;
}

/* Glass window: what the switch shows for the current glass state.
   Unsupported (or no bridge method): off and disabled with the reason.
   Enabled but not active on a supported PC with a reason: on, with the reason text (never pretend glass is on). */
const GLASS_DESC = "Blur what is behind the window. Small text looks slightly softer.";
const GLASS_REASONS = {
  "windows-too-old": "Needs Windows 11 version 22H2 or later",
  "transparency-off": "Turn on Transparency effects in Windows settings to use this",
  "not-windows": "Available on Windows 11",
  "apply-failed": "Could not turn glass on. Try again.",
  "pending": "Turning on…"
};
function glassSwitchView() {
  const g = state.glass;
  const reasonText = GLASS_REASONS[g.reason] || "Not available on this PC";
  if (!apiHas("set_glass_window") || !g.supported) {
    return { on: false, disabled: true, desc: apiHas("set_glass_window") ? reasonText : "Not available on this PC" };
  }
  if (g.enabled && !g.active && g.reason) return { on: true, disabled: false, desc: reasonText };
  return { on: !!g.enabled, disabled: false, desc: GLASS_DESC };
}
/* Auto-fade is paused by the host while glass is active; the saved setting is untouched. */
function autoFadeDesc() {
  return state.glass.active ? "Paused while Glass window is on" : "Fade when the pointer leaves, including while pinned";
}
function syncGlassSwitch() {
  const fadeDesc = document.getElementById("sw_autofadeDesc");
  if (fadeDesc) fadeDesc.textContent = autoFadeDesc();
  const el = document.getElementById("sw_glass");
  if (!el) return;
  const v = glassSwitchView();
  el.classList.toggle("on", v.on);
  el.setAttribute("aria-checked", v.on ? "true" : "false");
  el.disabled = v.disabled;
  const desc = document.getElementById("sw_glassDesc");
  if (desc) desc.textContent = v.desc;
}

function updateProgressHtml(progress) {
  if (!progress) return "";
  const phase = String(progress.phase || "Working").replace(/^./, c => c.toUpperCase());
  const pct = Number(progress.percent);
  if (progress.percent === null || progress.percent === undefined || !Number.isFinite(pct)) {
    return `<span class="update-progress" role="status">${esc(phase)}\u2026</span>`;
  }
  const clamped = Math.max(0, Math.min(100, Math.round(pct)));
  return `<span class="update-progress" role="status">${esc(phase)} ${clamped}%<span class="update-bar" aria-hidden="true"><span style="width:${clamped}%"></span></span></span>`;
}

function updatesHtml() {
  const u = state.update || {};
  const info = state.updateInfo;
  const chk = state.updateCheck;
  const kind = u.kind || "";
  const kindLabel = ({ installer: "Installed app", portable: "Portable copy", source: "Source install", wheel: "Managed Python runtime" })[kind] || "";
  const ver = state.version || u.current || "";
  const canCheck = apiHas("check_for_update");
  const busy = chk.status === "checking" || chk.status === "installing" || chk.status === "restarting";
  let body = "";
  const showLastErr = !!(u.lastError && chk.status === "idle");
  if (chk.error || showLastErr) body += `<div class="setting-note err" role="alert">${esc(chk.error || u.lastError)}</div>`;
  if (chk.status === "restarting") {
    body += `<div class="setting-note" role="status">Restarting BURNRATE to finish the update\u2026</div>`;
  } else if (info && info.available) {
    const notes = String(info.notes || "").trim();
    body += `
      <div class="update-actions">
        <span class="source-name">Version ${esc(info.version || "")} available</span>
        ${info.canInstall
          ? `<button class="btn-primary" id="updInstallBtn" type="button" onclick="installUpdate()" ${busy ? "disabled" : ""}>${chk.status === "installing" ? "Installing\u2026" : "Install &amp; restart"}</button>${updateProgressHtml(info.progress)}`
          : (info.pageUrl ? `<a class="btn-secondary" id="updPageLink" href="${esc(info.pageUrl)}" target="_blank" rel="noopener" onclick="return openUpdatePage(this.href)">Open download page</a>` : "")}
      </div>
      ${notes ? `<div class="setting-note">${esc(notes.length > 280 ? notes.slice(0, 277) + "\u2026" : notes)}</div>` : ""}`;
  } else if (chk.status === "done" && !chk.error) {
    body += `<div class="setting-note" role="status">You&#8217;re up to date.</div>`;
  }
  if (kind === "source") {
    body += `<div class="setting-note">This copy updates through pip or git.</div>`;
  }
  return `
    <div class="update-block">
      <div class="update-head">
        <div>
          <div class="source-name">Updates</div>
          <div class="source-meta">${ver ? `Version ${esc(ver)}` : "Version unknown"}${kindLabel ? ` &middot; ${kindLabel}` : ""}</div>
        </div>
        ${canCheck ? `<button class="btn-secondary" id="updCheckBtn" type="button" onclick="checkForUpdates()" ${busy ? "disabled" : ""}>${chk.status === "checking" ? "Checking\u2026" : "Check for updates"}</button>` : ""}
      </div>
      ${body}
    </div>`;
}

function renderOpenPlanSettings() {
  if (state.settingsOpen && state.settingsTab === "plans") renderSettingsBody();
}

async function loadPlanSettings() {
  const settings = state.planSettings;
  if (state.demo || !apiHas("get_plan_settings") || settings.loading || settings.saving) return;
  settings.loading = true;
  settings.error = "";
  renderOpenPlanSettings();
  try {
    const response = await window.pywebview.api.get_plan_settings();
    if (!response?.ok) throw new Error(response?.error || "Could not load plans.");
    settings.data = response.result;
  } catch (error) {
    settings.data = null;
    settings.error = error.message || "Could not load plans.";
  } finally {
    settings.loading = false;
    renderOpenPlanSettings();
  }
}

function planField(label, control) {
  return `<label class="editor-field"><span class="editor-label">${label}</span>${control}</label>`;
}

function planEditorHtml(editor, data, busy) {
  const { operation, values, preview } = editor;
  const text = (name, attributes = "") => `<input class="text-input" name="${name}" value="${esc(values[name] || "")}" ${attributes} ${busy ? "disabled" : ""}>`;
  const select = (name, options, label) => buildCpSelectHtml({
    name,
    value: values[name] || "",
    disabled: busy,
    options: options.map(value => ({
      value,
      label: label(value),
      iconHtml: name === "tool_key" ? logoHtml(value, "cp-select-ico", false) : "",
    })),
  });
  let fields = "";
  if (preview) {
    fields = `<div class="source-meta">${esc(preview.from)} to ${esc(preview.through)}<br>Accrued cost $${esc(preview.before_usd)} → $${esc(preview.after_usd)}</div>`;
  } else {
    if (operation === "add" || operation === "correct") {
      fields += planField("Plan name", text("name", 'required maxlength="80"'));
      fields += planField("Provider", select("tool_key", data.tools, key => diagDisplayName(key) || key));
    }
    if (operation !== "end") {
      fields += planField("Price in USD", text("amount_usd", 'type="number" required min="0" max="1000000" step="0.01"'));
      fields += planField("Billing interval", select("cadence", data.cadences, key => ({ monthly: "Monthly", quarterly: "Quarterly", annual: "Annual" })[key] || key));
    }
    if (operation === "schedule") fields += planField("New price starts", text("effective_date", `type="date" required min="${esc(data.today)}"`));
    if (operation === "add" || operation === "correct") fields += planField("First active day", text("start_date", 'type="date" required'));
    if (operation !== "schedule") fields += planField(operation === "end" ? "Last active day" : "Last active day (optional)", text("end_date", `type="date" ${operation === "end" ? "required" : ""}`));
    if (operation === "end") fields += '<div class="editor-hint">Choose today to move the plan to history now. Its cost accrues through the last active day.</div>';
  }
  const title = { add: "Add plan", schedule: "Change price", end: "End plan", correct: "Correct term" }[operation];
  const save = preview ? "Confirm correction" : (operation === "correct" ? "Preview correction" : title);
  return `<div class="wf-card"><form class="plan-settings-row" id="planEditor">
    <div class="source-name">${title}${editor.name ? ` · ${esc(editor.name)}` : ""}</div>${fields}
    <div class="editor-actions">
      <button class="btn-secondary" id="cancelPlanEditBtn" type="button" ${busy ? "disabled" : ""}>${preview ? "Back" : "Cancel"}</button>
      <button class="btn-primary" type="submit" ${busy ? "disabled" : ""}>${busy ? "Saving…" : save}</button>
    </div></form></div>`;
}

function planSettingsHtml() {
  const { data, loading, saving, editor, error } = state.planSettings;
  if (state.demo || !apiHas("get_plan_settings")) return '<div class="setting-note">Plan editing is unavailable here.</div>';
  const status = error ? `<div class="setting-note err" role="alert">${esc(error)}</div>` : "";
  if (loading) return '<div class="setting-note" role="status">Loading plans…</div>';
  if (!data) return `${status}<div><button class="btn-secondary" id="reloadPlansBtn" type="button">Reload plans</button></div>`;
  const rows = [];
  const endedRows = [];
  const termMonthly = term => planMonthlyEquiv({ amountUsd: Number(term.amount_usd) || null, cadence: term.cadence });
  const activeTerms = data.plans.map(plan => plan.terms.find(term => term.status === "active")).filter(Boolean);
  const activeMonthlyTotal = activeTerms.reduce((sum, item) => sum + (termMonthly(item) || 0), 0);
  const shared = sharedPlanSources(activeTerms.map(item => item.tool_key));
  const provList = state.report ? getNormalizedProviders(state.report).filter(p => !p.organization) : [];
  for (const plan of data.plans) {
    const current = plan.terms.find(term => term.status === "active");
    const term = current || plan.terms.find(item => item.status === "scheduled") || plan.terms.at(-1);
    const action = (op, label, item = term) => `<button class="btn-secondary" type="button" data-plan-action="${op}" data-plan-id="${Number(plan.id)}" data-term-id="${Number(item.id)}">${label}</button>`;
    const price = item => planPrice({ amountUsd: Number(item.amount_usd) || null, cadence: item.cadence });
    const where = term.status === "ended" ? endedRows : rows;
    const lastDay = plan.end_date || (term.status === "ended" ? term.end_date : null);
    const statusText = lastDay ? `${term.status} · last active ${lastDay}` : term.status;
    const roiChip = current && state.machine === "all" && state.report?.scope !== "local-fallback" && !usageScopeChanging
      ? (() => {
          if (shared.has(planSourceKey(term.tool_key))) return '<span class="plan-roi-badge">Shared usage</span>';
          const pCost = planAccruedCost(termMonthly(term), activeMonthlyTotal, state.report && state.report.plans);
          const val = matchProvidersValue(term.tool_key, provList);
          if (pCost === null) return "";
          const partial = matchProvidersUnpriced(term.tool_key, provList);
          if (val <= 0 && partial) return '<span class="plan-roi-badge">—</span>';
          const mult = val / pCost;
          const cls = mult >= 1 ? "is-good" : "is-warn";
          return `<span class="plan-roi-badge ${cls}">${esc(val > 0 ? `${fmtMultiple(mult)}${partial ? "+" : ""} · ${fmtMoney(val)}` : "0×")}</span>`;
        })()
      : "";
    where.push(`<div class="plan-settings-row">
      <div class="plan-settings-head"><div class="source-name">${esc(term.name)}</div>${roiChip}</div>
      <div class="source-meta">${esc(price(term))} · ${esc(statusText)}</div>
      <div class="editor-actions">${current ? action("schedule", "Change price") : ""}${term.status !== "ended" ? action("end", "End plan") : ""}</div>
      <details><summary>History</summary>${plan.terms.map(item => `<div class="editor-actions">
        <span class="source-meta">${esc(item.start_date)} · ${esc(price(item))}</span>${action("correct", "Correct", item)}</div>`).join("")}</details>
    </div>`);
  }
  return `${status}${editor ? planEditorHtml(editor, data, saving) : `
    <div class="wf-card"><div class="card-header">
      <span class="card-title">${data.authority === "local" ? "Plans on this computer" : "Plans on your hub"}</span>
      <button class="btn-secondary" id="addPlanBtn" type="button" data-plan-action="add">Add plan</button>
    </div>${rows.join("") || '<div class="plan-settings-row source-meta">No active or scheduled plans.</div>'}</div>
    ${endedRows.length ? `<details class="wf-card plan-settings-row" id="endedPlans"><summary>Ended plans</summary>${endedRows.join("")}</details>` : ""}
    <div><button class="btn-secondary" id="reloadPlansBtn" type="button">Reload plans</button></div>`}`;
}

function editPlan(operation, planId, termId) {
  const settings = state.planSettings;
  if (!settings.data || settings.saving) return;
  const plan = settings.data.plans.find(item => item.id === planId);
  const term = plan?.terms.find(item => item.id === termId);
  if (operation !== "add" && !term) return;
  const today = settings.data.today;
  let effectiveDate = today;
  if (operation === "schedule" && term.start_date === today) {
    const nextDay = new Date(`${today}T00:00:00Z`);
    nextDay.setUTCDate(nextDay.getUTCDate() + 1);
    effectiveDate = nextDay.toISOString().slice(0, 10);
  }
  // "End plan" keeps the last active day on the plan and leaves the last term's own date empty.
  const planEnd = operation === "correct" && term === plan.terms.at(-1) && plan.end_date >= term.start_date ? plan.end_date : "";
  const values = {
    name: term?.name || "", tool_key: term?.tool_key || settings.data.tools[0],
    amount_usd: term?.amount_usd || "", cadence: term?.cadence || "monthly",
    start_date: term?.start_date || today, effective_date: effectiveDate,
    end_date: operation === "end" ? (term.start_date > today ? term.start_date : today) : (term?.end_date || planEnd),
  };
  settings.error = "";
  settings.editor = { operation, values, plan, term, name: term?.name, authority: settings.data.authority, endShown: values.end_date };
  renderOpenPlanSettings();
  document.getElementById("planEditor").querySelector("input")?.focus();
}

function cancelPlanEdit() {
  const settings = state.planSettings;
  if (!settings.editor || settings.saving) return;
  if (settings.editor.preview) settings.editor.preview = null;
  else settings.editor = null;
  settings.error = "";
  renderOpenPlanSettings();
  (document.querySelector("#planEditor input") || document.getElementById("addPlanBtn"))?.focus();
}

async function submitPlanEdit(form) {
  const settings = state.planSettings;
  const editor = settings.editor;
  if (!editor || settings.saving) return;
  const { operation, values, plan, term, preview, authority } = editor;
  Object.assign(values, Object.fromEntries(new FormData(form)));
  const { name, tool_key, amount_usd, cadence, start_date, end_date, effective_date } = values;
  const body = { operation };
  if (plan) Object.assign(body, { plan_id: plan.id, expected_version: plan.version });
  if (operation === "schedule") Object.assign(body, { effective_date, values: { amount_usd, cadence } });
  else if (operation === "end") body.end_date = end_date;
  else body.values = { name, tool_key, amount_usd, cadence, start_date, end_date: end_date || null };
  if (operation === "correct") {
    Object.assign(body, { term_id: term.id, preview: !preview });
    if (preview) Object.assign(body, { confirmed: true, preview_token: preview.preview_token });
  }
  const fingerprint = JSON.stringify(body);
  if (editor.request?.fingerprint !== fingerprint) {
    editor.request = { fingerprint, id: "desktop-plan-" + crypto.getRandomValues(new Uint32Array(4)).join("-") };
  }
  body.request_id = editor.request.id;
  settings.error = "";
  settings.saving = true;
  renderOpenPlanSettings();
  let saved = false;
  try {
    const response = await window.pywebview.api.change_plan(authority, body);
    if (!response?.ok) throw new Error(response?.error || "Could not save the plan.");
    // A date the form showed and the user emptied reopens the plan. A server that keeps an ended
    // plan ended on an empty date offers that as its own preview; an older server reopens anyway.
    if (body.preview) editor.preview = (editor.endShown && !end_date && response.result.reopen) || response.result;
    else { settings.editor = null; saved = true; }
  } catch (error) {
    settings.error = error.message || "Could not save the plan.";
  } finally {
    settings.saving = false;
    renderOpenPlanSettings();
  }
  if (saved) {
    showToast(operation === "end" ? "Last active day saved" : "Plan saved");
    ++state.h9Request;
    await loadPlanSettings();
    if (state.h9Summary && state.report && settings.data) {
      const subscriptions = settings.data.plans.flatMap(plan => plan.terms
        .filter(item => item.status === "active")
        .map(item => ({ toolKey: item.tool_key, name: item.name, amountUsd: Number(item.amount_usd) || null, cadence: item.cadence })));
      state.h9Summary = { ...state.h9Summary, subscriptions };
      renderPlans(state.report, getNormalizedProviders(state.report).filter(p => !p.organization));
    }
    if (state.settingsOpen && state.settingsTab === "plans") document.getElementById("addPlanBtn")?.focus();
    loadUsage(false, false);
  } else if (editor.preview && body.preview) {
    document.querySelector('#planEditor button[type="submit"]')?.focus();
  }
}

function paintSettingsBody() {
  const body = document.getElementById("sheetBody");
  const tab = state.settingsTab;

  if (tab === "plans") {
    body.innerHTML = planSettingsHtml();
    return;
  }

  if (tab === "sources") {
    const conns = state.settingsData.connections || [];
    const totalProfiles = conns.reduce((sum, c) => {
      const profs = connectionProfiles(c);
      return sum + profs.filter(p => p.state !== "not_found").length;
    }, 0);
    const hdrSub = `${conns.length} ${conns.length === 1 ? "provider" : "providers"} &middot; ${totalProfiles} ${totalProfiles === 1 ? "profile" : "profiles"}`;
    body.innerHTML = `
      <div class="wf-card">
        <div class="card-header">
          <span class="card-title">Usage &amp; balance sources</span>
          <span class="card-subtitle">${hdrSub}</span>
        </div>
        <div id="sourceGroups">
          ${conns.map(c => renderConnectionGroup(c)).join("")}
        </div>
        <p id="sourceEmpty" hidden>No matching providers. Try a different name.</p>
      </div>
      ${apiHas("get_setup_scan") ? h11SourcesScanCardHtml() : ""}
    `;
    return;
  }

  if (tab === "computers") {
    /* <!-- H5 --> */
    const acctInfo = !state.demo ? h5AccountContextData() : null;
    body.innerHTML = `
      ${!state.demo ? `
        <div class="wf-card h5-acct-card" id="h5AccountCard">
          ${h5HubAccountHtml("settings")}
        </div>
      ` : `
        <div class="wf-card">
          <div class="card-header">
            <span class="card-title">Computers</span>
            <span class="card-subtitle">${(state.settingsData.machines || []).length} in view</span>
          </div>
          <div style="padding:0 12px 10px">${h5MachinesListHtml(state.settingsData.machines || [], "", false)}</div>
        </div>
      `}
      ${!state.demo && acctInfo && acctInfo.signedIn && apiHas("trigger_sync") ? `<div id="h11SyncSlot">${h11SyncCardHtml()}</div>` : ""}
    `;
    h5SyncSegThumbs(body, false);
    /* <!-- /H5 --> */
    return;
  }

  const presets = [
    [0.25, "25%"],
    [0.38, "38%"],
    [0.55, "55%"],
    [0.70, "70%"]
  ];
  const themes = [["system", "System"], ["light", "Light"], ["dark", "Dark"]];
  const pref = state.theme;
  const showTray = state.trayAvailable && apiHas("set_close_to_tray");
  const showAlerts = apiHas("set_low_quota_alerts");
  const showQuit = state.trayAvailable && apiHas("quit_app");
  const showUpdates = !!(state.update || state.version || apiHas("check_for_update"));

  body.innerHTML = `
    <div class="wf-card" id="generalSettingsCard">
      <div class="toggle-row wrap">
        <div>
          <div class="source-name" id="themeLabel">Theme</div>
          <div class="source-meta">System follows your Windows setting</div>
        </div>
        <div class="opacity-pills" role="radiogroup" aria-labelledby="themeLabel">
          ${themes.map(([val, lbl]) => `
            <button class="btn-secondary ${pref === val ? "active" : ""}" id="theme_${val}" type="button" role="radio" aria-checked="${pref === val}" tabindex="${pref === val ? 0 : -1}" data-theme-pref="${esc(val)}">${lbl}</button>
          `).join("")}
        </div>
      </div>
      ${(() => { const gv = glassSwitchView(); return switchRow("sw_glass", "Glass window", gv.desc, gv.on, "toggleGlassWindow", gv.disabled); })()}
      ${switchRow("sw_topmost", "Keep window on top", "Pin BURNRATE above your editor and terminal windows", state.topmost, "toggleTopmost")}
      ${switchRow("sw_autofade", "Transparent when not hovered", autoFadeDesc(), state.autoFade, "toggleAutoFade")}
      <div class="cloud-drawer ${state.autoFade ? "open" : ""}" id="idleOpacityDrawer">
        <div class="cloud-drawer-inner">
          <div class="opacity-presets">
            <span class="source-meta" id="idleOpacityLabel">Idle opacity</span>
            <div class="opacity-pills" role="group" aria-labelledby="idleOpacityLabel">
              ${presets.map(([val, lbl]) => `
                <button class="btn-secondary ${Math.abs(state.idleOpacity - val) < 0.05 ? "active" : ""}" id="opacity_${Math.round(val * 100)}" type="button" aria-pressed="${Math.abs(state.idleOpacity - val) < 0.05}" data-idle-opacity="${Number(val)}">${lbl}</button>
              `).join("")}
            </div>
          </div>
        </div>
      </div>
      ${showTray ? switchRow("sw_tray", "Keep running in the tray when closed", "Closing the window keeps BURNRATE running instead of quitting", state.closeToTray, "toggleCloseToTray") : ""}
      ${showTray && apiHas("set_close_to_tab") ? `
        <div class="cloud-drawer ${state.closeToTray ? "open" : ""}" id="closeToTabDrawer">
          <div class="cloud-drawer-inner">
            ${switchRow("sw_close_to_tab", "Keep desktop pill visible when closed", "Closing the taskbar icon shrinks BURNRATE to the floating desktop pill", state.closeToTab, "toggleCloseToTab")}
          </div>
        </div>
      ` : ""}
      ${apiHas("set_hide_from_taskbar") ? switchRow("sw_hide_taskbar", "Hide full window from Windows taskbar", "Keep BURNRATE on your desktop without a taskbar icon", state.hideFromTaskbar, "toggleHideFromTaskbar") : ""}
      ${showAlerts ? switchRow("sw_alerts", "Low-quota notifications", "Warn when a plan or balance is about to run out", state.lowQuotaAlerts, "toggleLowQuotaAlerts") : ""}
      ${apiHas("set_pill_limit") ? `
        <div class="toggle-row wrap">
          <div>
            <div class="source-name" id="pillLimitLabel">Floating pill limit</div>
            <div class="source-meta">Choose which usage limit shows in the corner pill</div>
          </div>
          ${buildCpSelectHtml({
            id: "pillLimitSelect",
            labelledBy: "pillLimitLabel",
            inline: true,
            value: state.pillLimit || "",
            onSelectAction: "pillLimit",
            options: pillLimitOptionsData(),
          })}
        </div>
      ` : ""}
      ${(apiHas("set_quick_peek_hotkey") || apiHas("hotkey_state")) ? `<div id="quickPeekHotkeySlot" data-hk-sig="${esc(quickPeekHotkeySig())}">${quickPeekHotkeyRowHtml()}</div>` : ""}
      ${state.providerOrder.length ? `
        <div class="toggle-row">
          <div>
            <div class="source-name">Custom provider order</div>
            <div class="source-meta">Providers are sorted in your custom drag-and-drop order</div>
          </div>
          <button class="btn-secondary" id="resetOrderBtn" type="button" onclick="resetProviderOrder()">Reset</button>
        </div>
      ` : ""}
      ${showUpdates ? `<div id="generalUpdatesSlot">${updatesHtml()}</div>` : ""}
      ${showQuit ? `
        <div class="toggle-row">
          <div>
            <div class="source-name">Quit BURNRATE</div>
            <div class="source-meta">Exit completely, including the tray icon</div>
          </div>
          <button class="btn-danger-quiet" id="quitBtn" type="button" onclick="quitApp()">Quit</button>
        </div>
      ` : ""}
    </div>
    <div class="wf-card" id="generalTrayNote" style="padding:10px 12px;font-size:11px;color:var(--ink-secondary);line-height:1.45">
      ${state.trayAvailable && state.closeToTray
        ? (state.closeToTab
          ? "Closing this window removes the taskbar icon, keeps BURNRATE in the tray, and leaves the floating pill on your desktop. Use Quit to exit."
          : "Closing this window keeps BURNRATE in the tray. Background collection and live quota polling continue automatically; use Quit to exit.")
        : "Background collection and live quota polling continue automatically when you close this window."}
    </div>
    ${apiHas("get_notification_settings") ? `<div id="h11NotificationsSlot">${h11NotificationsCardHtml()}</div>` : ""}
    ${(apiHas("get_diagnostics_report") || apiHas("run_diagnostics_health") || apiHas("run_diagnostics_repair") || apiHas("export_support_bundle")) ? `<div id="h11DiagnosticsSlot">${h11DiagnosticsCardHtml()}</div>` : ""}
  `;
}

function patchGeneralSettingsInPlace() {
  if (!state.settingsOpen || state.settingsTab !== "general") return false;
  const card = document.getElementById("generalSettingsCard");
  if (!card) return false;

  const setSw = (id, on) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.toggle("on", !!on);
    el.setAttribute("aria-checked", on ? "true" : "false");
  };

  ["system", "light", "dark"].forEach(val => {
    const btn = document.getElementById(`theme_${val}`);
    if (!btn) return;
    const on = state.theme === val;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-checked", String(on));
    btn.tabIndex = on ? 0 : -1;
  });

  syncGlassSwitch();
  setSw("sw_topmost", state.topmost);
  setSw("sw_autofade", state.autoFade);
  setSw("sw_tray", state.closeToTray);
  setSw("sw_close_to_tab", state.closeToTab);
  setSw("sw_hide_taskbar", state.hideFromTaskbar);
  setSw("sw_alerts", state.lowQuotaAlerts);

  const opDrawer = document.getElementById("idleOpacityDrawer");
  if (opDrawer) opDrawer.classList.toggle("open", !!state.autoFade);
  card.querySelectorAll("button[data-idle-opacity]").forEach(btn => {
    const val = Number(btn.dataset.idleOpacity);
    const on = Math.abs(state.idleOpacity - val) < 0.05;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-pressed", String(on));
  });

  const tabDrawer = document.getElementById("closeToTabDrawer");
  if (tabDrawer) tabDrawer.classList.toggle("open", !!state.closeToTray);

  const note = document.getElementById("generalTrayNote");
  if (note) {
    note.textContent = state.trayAvailable && state.closeToTray
      ? (state.closeToTab
        ? "Closing this window removes the taskbar icon, keeps BURNRATE in the tray, and leaves the floating pill on your desktop. Use Quit to exit."
        : "Closing this window keeps BURNRATE in the tray. Background collection and live quota polling continue automatically; use Quit to exit.")
      : "Background collection and live quota polling continue automatically when you close this window.";
  }

  const hkSlot = document.getElementById("quickPeekHotkeySlot");
  if (hkSlot) {
    const nextSig = quickPeekHotkeySig();
    if (hkSlot.dataset.hkSig !== nextSig) {
      const active = document.activeElement;
      const wasFocused = !!(active && hkSlot.contains(active));
      hkSlot.innerHTML = quickPeekHotkeyRowHtml();
      hkSlot.dataset.hkSig = nextSig;
      if (wasFocused) {
        const combo = document.getElementById("quickPeekHotkeySelect");
        if (combo && !combo.disabled) combo.focus({ preventScroll: true });
      }
    }
  }

  const updSlot = document.getElementById("generalUpdatesSlot");
  if (updSlot) updSlot.innerHTML = updatesHtml();
  return true;
}

function profileEditorKey(source, profileKey) {
  return !profileKey || profileKey === "default" ? String(source) : `${source}__${profileKey}`;
}

function connectionProfiles(c) {
  if (Array.isArray(c.profiles) && c.profiles.length) return c.profiles;
  return [{
    key: "default",
    name: c.name || "Default",
    location: c.location || "",
    origin: "default",
    state: String(c.state || "not_found"),
    revision: Number(c.revision || 0),
    plan: null,
    sharesLimitsWith: null
  }];
}

function profileBadgeClass(st) {
  if (["receiving", "receiving_usage", "connected", "active", "ready"].includes(st)) return "ok";
  if (st === "added") return "accent";
  if (st === "error" || st === "needs_attention") return "warn";
  return "";
}

function profileBadgeLabel(st) {
  return String(st || "unknown").replace(/_/g, " ");
}

function suggestProfileNameFromFolder(folder) {
  const raw = String(folder || "").replace(/[\\/]+$/, "");
  const base = raw.split(/[\\/]/).pop() || "";
  const trimmed = base.replace(/^\.+/, "");
  if (!trimmed) return "";
  const dash = trimmed.indexOf("-");
  const token = dash >= 0 ? trimmed.slice(dash + 1) : trimmed;
  if (!token) return trimmed;
  if (/^\d+$/.test(token)) return "Profile " + token;
  return token.charAt(0).toUpperCase() + token.slice(1);
}

function renderApiConnectionRow(c) {
  const st = String(c.state || "unknown");
  const ok = profileBadgeClass(st) === "ok";
  const needsAttn = st === "needs_attention" || st === "error";
  const badgeCls = ok ? "ok" : (needsAttn ? "warn" : "");
  const label = st.replace(/_/g, " ");
  const editing = state.editingSource === c.source;
  const actionLabel = editing ? "Cancel" : (needsAttn ? "Update API key" : "Configure");
  return `
    <div>
      <div class="source-row">
        ${logoHtml(c.source, "source-logo")}
        <div class="source-info">
          <div class="source-name">${esc(c.name)}</div>
          <div class="source-meta">${esc(c.detail || c.location || c.capabilityNote || "API telemetry")}</div>
        </div>
        <span class="state-badge ${badgeCls}">${esc(label)}</span>
        ${!state.demo && c.kind !== "external" ? `
          <button class="${needsAttn && !editing ? "btn-primary" : "btn-secondary"}" id="cfg_${esc(c.source)}" type="button"
            aria-expanded="${editing}" aria-label="${editing ? "Cancel editing" : actionLabel} ${esc(c.name)}"
            data-source="${esc(c.source)}" data-profile="default"
            onclick="toggleSourceEdit(this.dataset.source, this.dataset.profile)">
            ${actionLabel}
          </button>
        ` : ""}
      </div>
      ${editing ? `
        <form class="inline-editor" autocomplete="off" novalidate
          data-source="${esc(c.source)}" data-kind="${esc(c.kind || "")}" data-revision="${Number(c.revision || 0)}" data-profile="default" data-editor="${esc(c.source)}"
          onsubmit="event.preventDefault();window.saveSource(this.dataset.source, this.dataset.kind, Number(this.dataset.revision), this.dataset.profile, this.dataset.editor)">
          <input class="text-input" id="srcInput_${esc(c.source)}"
            type="password" autocomplete="new-password" spellcheck="false"
            placeholder="${esc(c.credentialHelp || "Paste API or management key")}"
            value=""/>
          <div class="editor-actions">
            <div style="display:flex;gap:5px">
              ${ok ? `<button class="btn-danger-quiet" type="button" data-source="${esc(c.source)}" data-revision="${Number(c.revision || 0)}" data-profile="default" onclick="disconnectSource(this.dataset.source, Number(this.dataset.revision), this.dataset.profile)">Disconnect</button>` : ""}
            </div>
            <button class="btn-primary" type="submit">Test &amp; connect</button>
          </div>
        </form>
      ` : ""}
    </div>
  `;
}

function renderProfileEditor(c, p, isSub) {
  const edKey = profileEditorKey(c.source, p.key);
  const rev = Number(p.revision || 0);
  const canRemove = p.key === "default" ? p.state !== "disabled" : p.state !== "not_found";
  const removeLabel = p.key === "default" ? "Stop tracking" : "Remove";
  return `
    <div class="inline-editor ${isSub ? "sub" : ""}">
      <form autocomplete="off" novalidate
        data-source="${esc(c.source)}" data-kind="${esc(c.kind || "")}" data-revision="${rev}" data-profile="${esc(p.key)}" data-editor="${esc(edKey)}"
        onsubmit="event.preventDefault();window.saveSource(this.dataset.source, this.dataset.kind, Number(this.dataset.revision), this.dataset.profile, this.dataset.editor)">
        <div class="editor-field">
          <label class="editor-label" for="srcInput_${esc(edKey)}">Folder or DB path</label>
          <div class="editor-inline-row">
            <input class="text-input" id="srcInput_${esc(edKey)}"
              type="text" autocomplete="off" spellcheck="false"
              placeholder="Path to usage folder or DB"
              value="${esc(p.location || "")}"/>
            <button class="btn-secondary" type="button" data-editor="${esc(edKey)}" data-kind="${esc(c.kind || "")}" onclick="browseForSource(this.dataset.editor, this.dataset.kind)">Browse&#8230;</button>
          </div>
        </div>
        <div class="editor-actions" style="margin-top:6px">
          <div>
            ${canRemove ? `<button class="btn-danger-quiet" type="button" data-source="${esc(c.source)}" data-profile="${esc(p.key)}" data-revision="${rev}" onclick="removeProfile(this.dataset.source, this.dataset.profile, Number(this.dataset.revision))">${removeLabel}</button>` : ""}
          </div>
          <button class="btn-primary" type="submit">Test &amp; connect</button>
        </div>
      </form>
      ${p.state !== "not_found" ? `
        <form autocomplete="off" novalidate
          data-source="${esc(c.source)}" data-profile="${esc(p.key)}" data-revision="${rev}" data-editor="${esc(edKey)}"
          onsubmit="event.preventDefault();window.renameProfile(this.dataset.source, this.dataset.profile, Number(this.dataset.revision), this.dataset.editor)">
          <div class="editor-field">
            <label class="editor-label" for="profName_${esc(edKey)}">Profile name</label>
            <div class="editor-inline-row">
              <input class="text-input" id="profName_${esc(edKey)}"
                type="text" maxlength="40" autocomplete="off" spellcheck="false"
                placeholder="Profile name" value="${esc(p.name || "")}"/>
              <button class="btn-secondary" type="submit">Rename</button>
            </div>
          </div>
        </form>
      ` : ""}
    </div>
  `;
}

function renderProfileRow(c, p, profileByKey, isSub) {
  const edKey = profileEditorKey(c.source, p.key);
  const editing = state.editingSource === edKey;
  const st = String(p.state || "unknown");
  const isMissing = st === "not_found";
  const badgeCls = profileBadgeClass(st);
  const badgeText = profileBadgeLabel(st);
  const canConfigure = !state.demo && c.kind !== "external" && st !== "externally_managed";
  const metaParts = [];
  if (isMissing) {
    metaParts.push("Not found on this PC");
  } else {
    if (p.location) metaParts.push(p.location);
    if (p.plan) metaParts.push(p.plan);
    if (p.sharesLimitsWith) {
      const target = profileByKey.get(p.sharesLimitsWith);
      metaParts.push("Shares limits with " + (target ? target.name : p.sharesLimitsWith));
    }
    if (st === "externally_managed") metaParts.push("Managed externally");
  }
  const metaText = metaParts.join(" · ") || c.detail || "Local telemetry";
  const titleText = isSub ? (p.name || p.key) : c.name;
  const subNameTag = !isSub && p.name && p.name !== "Default" && p.name !== c.name ? ` · ${p.name}` : "";
  const btnText = editing ? "Cancel" : (isMissing && !isSub ? "Choose folder" : "Configure");
  return `
    <div>
      <div class="source-row ${isSub ? "sub" : ""} ${isMissing ? "is-missing" : ""}">
        ${logoHtml(c.source, "source-logo")}
        <div class="source-info">
          <div class="source-name">${esc(titleText)}</div>
          <div class="source-meta">${esc(metaText + subNameTag)}</div>
        </div>
        <span class="state-badge ${badgeCls}">${esc(badgeText)}</span>
        ${canConfigure ? `
          <button class="btn-secondary" id="cfg_${esc(edKey)}" type="button"
            aria-expanded="${editing}" aria-label="${editing ? "Cancel editing" : "Configure"} ${esc(titleText)}"
            data-source="${esc(c.source)}" data-profile="${esc(p.key)}"
            onclick="toggleSourceEdit(this.dataset.source, this.dataset.profile)">
            ${btnText}
          </button>
        ` : ""}
      </div>
      ${editing && canConfigure ? renderProfileEditor(c, p, isSub) : ""}
    </div>
  `;
}

function renderDetectedRow(c, d, profileByKey) {
  const sameKey = d.sameAccountAs;
  if (sameKey) {
    const matched = profileByKey.get(sameKey);
    const sameName = matched ? matched.name : sameKey;
    const metaParts = ["Same account as " + sameName];
    if (d.plan) metaParts.push(d.plan);
    return `
      <div class="source-row sub">
        ${logoHtml(c.source, "source-logo")}
        <div class="source-info">
          <div class="source-name">${esc(d.folder)}</div>
          <div class="source-meta">${esc(metaParts.join(" · "))}</div>
        </div>
        <span class="state-badge">same account</span>
        ${!state.demo ? `
          <div class="source-actions">
            <button class="btn-secondary" type="button"
              data-source="${esc(c.source)}" data-candidate="${esc(d.candidateId)}"
              onclick="dismissCandidate(this.dataset.source, this.dataset.candidate)">Dismiss</button>
          </div>
        ` : ""}
      </div>
    `;
  }
  const metaParts = ["Detected"];
  if (d.plan) metaParts.push(d.plan);
  return `
    <div class="source-row sub">
      ${logoHtml(c.source, "source-logo")}
      <div class="source-info">
        <div class="source-name">${esc(d.folder)}</div>
        <div class="source-meta">${esc(metaParts.join(" · "))}</div>
      </div>
      <span class="state-badge new">detected</span>
      ${!state.demo ? `
        <div class="source-actions">
          <button class="btn-primary" type="button"
            data-source="${esc(c.source)}" data-candidate="${esc(d.candidateId)}"
            onclick="openAddProfile(this.dataset.source, this.dataset.candidate)">Add</button>
          <button class="btn-secondary" type="button"
            data-source="${esc(c.source)}" data-candidate="${esc(d.candidateId)}"
            onclick="dismissCandidate(this.dataset.source, this.dataset.candidate)">Dismiss</button>
        </div>
      ` : ""}
    </div>
  `;
}

function renderAddProfileEditor(c, detected) {
  const eligible = detected.filter(d => !d.sameAccountAs);
  const draft = state.addDraft || { choice: "__custom__", location: "", name: "", nameTouched: false, busy: false };
  return `
    <form class="add-profile-panel" autocomplete="off" novalidate
      data-source="${esc(c.source)}"
      onsubmit="event.preventDefault();window.submitAddProfile(this.dataset.source)">
      <div class="add-profile-head">
        <span class="add-profile-title">Add a ${esc(c.name)} profile</span>
        <button class="btn-ghost" type="button" onclick="cancelAddProfile()">Cancel</button>
      </div>
      ${eligible.length ? `<div class="editor-hint">Found on this PC and not added yet:</div>` : ""}
      ${eligible.map(d => {
        const checked = draft.choice === d.candidateId;
        return `
          <label class="add-option ${checked ? "sel" : ""}">
            <input type="radio" name="addChoice_${esc(c.source)}" value="${esc(d.candidateId)}" ${checked ? "checked" : ""}
              onchange="selectAddChoice(this.value)"/>
            <div class="source-info">
              <div class="source-name">${esc(d.folder)}</div>
              <div class="source-meta">${esc(["Detected", d.plan].filter(Boolean).join(" · "))}</div>
            </div>
          </label>
        `;
      }).join("")}
      <label class="add-option ${draft.choice === "__custom__" ? "sel" : ""}">
        <input type="radio" name="addChoice_${esc(c.source)}" value="__custom__" ${draft.choice === "__custom__" ? "checked" : ""}
          onchange="selectAddChoice('__custom__')"/>
        <div class="source-info">
          <div class="source-name">Another folder&#8230;</div>
          <div class="source-meta">Choose a profile directory on this PC</div>
        </div>
      </label>
      ${draft.choice === "__custom__" ? `
        <div class="editor-field">
          <label class="editor-label" for="addPath_${esc(c.source)}">Folder or DB path</label>
          <div class="editor-inline-row">
            <input class="text-input" id="addPath_${esc(c.source)}" type="text" autocomplete="off" spellcheck="false"
              placeholder="Path to profile folder or DB"
              value="${esc(draft.location || "")}"
              oninput="if(state.addDraft)state.addDraft.location=this.value"/>
            <button class="btn-secondary" type="button" data-source="${esc(c.source)}" data-kind="${esc(c.kind || "")}"
              onclick="browseForNewProfile(this.dataset.source, this.dataset.kind)">Browse&#8230;</button>
          </div>
        </div>
      ` : ""}
      <div class="editor-field">
        <label class="editor-label" for="addName_${esc(c.source)}">Profile name</label>
        <input class="text-input" id="addName_${esc(c.source)}" type="text" maxlength="40" autocomplete="off" spellcheck="false"
          placeholder="e.g. Work or Personal"
          value="${esc(draft.name || "")}"
          oninput="if(state.addDraft){state.addDraft.name=this.value;state.addDraft.nameTouched=true;}"/>
      </div>
      <div class="editor-hint">Usage from this profile is tracked separately. Duplicate accounts are skipped automatically.</div>
      <div class="editor-actions">
        <button class="btn-secondary" type="button" onclick="cancelAddProfile()">Cancel</button>
        <button class="btn-primary" id="addSubmitBtn_${esc(c.source)}" type="submit" ${draft.busy ? "disabled" : ""}>
          ${draft.busy ? "Adding&#8230;" : "Test &amp; add"}
        </button>
      </div>
    </form>
  `;
}

function renderConnectionGroup(c) {
  if (c.kind === "api") return renderApiConnectionRow(c);
  const profiles = connectionProfiles(c);
  const detected = Array.isArray(c.detected) ? c.detected : [];
  const supportsProfiles = !!c.supportsProfiles;
  const profileByKey = new Map(profiles.map(p => [p.key, p]));
  const grouped = profiles.length > 1 || detected.length > 0;
  const adding = supportsProfiles && !state.demo && c.kind !== "external" && state.addingProvider === c.source;

  let html = "";
  if (grouped) {
    const addedCount = profiles.filter(p => p.state !== "not_found").length;
    const eligibleCount = detected.filter(d => !d.sameAccountAs).length;
    const metaParts = [`${addedCount} ${addedCount === 1 ? "profile" : "profiles"}`];
    if (eligibleCount > 0) metaParts.push(`${eligibleCount} found, not added`);
    else if (detected.length > 0) metaParts.push(`${detected.length} detected`);
    html += `
      <div class="source-row">
        ${logoHtml(c.source, "source-logo")}
        <div class="source-info">
          <div class="source-name">${esc(c.name)}</div>
          <div class="source-meta">${esc(metaParts.join(" · "))}</div>
        </div>
      </div>
    `;
    html += profiles.map(p => renderProfileRow(c, p, profileByKey, true)).join("");
    html += detected.map(d => renderDetectedRow(c, d, profileByKey)).join("");
  } else {
    html += renderProfileRow(c, profiles[0], profileByKey, false);
  }

  if (supportsProfiles && !state.demo && c.kind !== "external") {
    if (adding) {
      html += renderAddProfileEditor(c, detected);
    } else {
      const btnText = profiles.length > 1 ? "+ Add another profile" : "+ Add profile";
      html += `
        <div class="source-add-line">
          <button class="btn-ghost" id="addProfBtn_${esc(c.source)}" type="button" data-source="${esc(c.source)}"
            onclick="openAddProfile(this.dataset.source)">${btnText}</button>
        </div>
      `;
    }
  }
  return `<div>${html}</div>`;
}

window.toggleSourceEdit = function(source, profileKey = "default") {
  const edKey = profileEditorKey(source, profileKey);
  if (state.editingSource === edKey) {
    state.editingSource = null;
    state.editingProfile = null;
  } else {
    state.editingSource = edKey;
    state.editingProfile = { source, profile: profileKey || "default" };
    state.addingProvider = null;
    state.addDraft = null;
  }
  renderSettingsBody();
  if (state.editingSource) {
    const field = document.getElementById("srcInput_" + edKey);
    field?.focus({ preventScroll: true });
    field?.scrollIntoView({ block: "nearest" });
  }
};

window.openUpdateApiKey = async function(sourceKey) {
  const src = String(sourceKey || "").trim();
  if (!src) return;
  if (state.diagnosticsOpen) {
    closeDiagnostics(false);
  }
  state.cloudResetOpen = false;
  try {
    await openSettings("sources");
  } catch (err) {
    showToast("Could not load source settings");
  }
  if (!state.settingsOpen || state.settingsTab !== "sources") return;
  const edKey = profileEditorKey(src, "default");
  if (state.editingSource !== edKey) {
    toggleSourceEdit(src, "default");
  }
  if (!state.settingsOpen || state.settingsTab !== "sources") return;
  const inp = document.getElementById("srcInput_" + src);
  if (inp) {
    const active = document.activeElement;
    const editorForm = inp.closest("form");
    if (editorForm && active && editorForm.contains(active) && (active.tagName === "INPUT" || active.tagName === "TEXTAREA")) {
      return;
    }
    try { inp.scrollIntoView({ block: "nearest" }); } catch (err) {}
    inp.focus();
  }
};

window.browseForSource = async function(editorKey, kind) {
  if (!apiAvailable()) return;
  const picked = await window.pywebview.api.browse_location(kind);
  if (picked) {
    const inp = document.getElementById("srcInput_" + editorKey);
    if (inp) inp.value = picked;
  }
};

window.saveSource = async function(source, kind, revision, profile = "default", editorKey = null) {
  if (!apiAvailable()) return;
  const edKey = editorKey || profileEditorKey(source, profile);
  const inp = document.getElementById("srcInput_" + edKey);
  const val = inp ? inp.value : "";
  const res = await window.pywebview.api.connect_source(source, kind === "api", val, revision, profile || "default");
  if (res && res.ok) {
    state.editingSource = null;
    state.editingProfile = null;
    showToast("Source connected");
    await refreshSettingsData();
    loadUsage(true, false);
  } else {
    showToast((res && res.error) || "Connection failed");
  }
};

window.disconnectSource = async function(source, revision, profile = "default") {
  if (!apiAvailable()) return;
  let res;
  try {
    res = await window.pywebview.api.disconnect_source(source, revision, profile || "default");
  } catch {
    showToast("Could not disconnect the source. Try again.");
    return;
  }
  if (res && res.ok) {
    state.editingSource = null;
    state.editingProfile = null;
    showToast("Source disconnected");
    await refreshSettingsData();
    loadUsage(false, false);
  } else {
    showToast((res && res.error) || "Could not disconnect");
  }
};

window.openAddProfile = function(source, candidateId = null) {
  const conns = state.settingsData.connections || [];
  const conn = conns.find(x => x.source === source);
  const detected = (conn && Array.isArray(conn.detected)) ? conn.detected : [];
  const eligible = detected.filter(d => !d.sameAccountAs);
  let choice = "__custom__";
  if (candidateId && eligible.some(d => d.candidateId === candidateId)) {
    choice = candidateId;
  } else if (eligible.length > 0) {
    choice = eligible[0].candidateId;
  }
  const picked = eligible.find(d => d.candidateId === choice);
  state.editingSource = null;
  state.editingProfile = null;
  state.addingProvider = source;
  state.addDraft = {
    choice,
    location: "",
    name: picked ? suggestProfileNameFromFolder(picked.folder) : "",
    nameTouched: false,
    busy: false
  };
  renderSettingsBody();
  const field = document.getElementById("addPath_" + source) || document.getElementById("addName_" + source);
  field?.focus({ preventScroll: true });
  field?.scrollIntoView({ block: "nearest" });
};

window.cancelAddProfile = function() {
  state.addingProvider = null;
  state.addDraft = null;
  renderSettingsBody();
};

window.selectAddChoice = function(choice) {
  if (!state.addDraft) return;
  state.addDraft.choice = choice;
  if (!state.addDraft.nameTouched) {
    if (choice === "__custom__") {
      state.addDraft.name = state.addDraft.location ? suggestProfileNameFromFolder(state.addDraft.location) : "";
    } else {
      const conns = state.settingsData.connections || [];
      const conn = conns.find(x => x.source === state.addingProvider);
      const cand = ((conn && conn.detected) || []).find(d => d.candidateId === choice);
      state.addDraft.name = cand ? suggestProfileNameFromFolder(cand.folder) : "";
    }
  }
  renderSettingsBody();
};

window.browseForNewProfile = async function(source, kind) {
  if (!apiAvailable()) return;
  const picked = await window.pywebview.api.browse_location(kind);
  if (picked && state.addDraft) {
    state.addDraft.location = picked;
    if (!state.addDraft.nameTouched) {
      state.addDraft.name = suggestProfileNameFromFolder(picked);
    }
    if (state.settingsOpen && state.settingsTab === "sources") renderSettingsBody();
  }
};

window.submitAddProfile = async function(source) {
  if (!apiAvailable() || !state.addDraft || state.addDraft.busy) return;
  const nameInp = document.getElementById("addName_" + source);
  const pathInp = document.getElementById("addPath_" + source);
  const draft = state.addDraft;
  const isCustom = draft.choice === "__custom__";
  const candidateId = isCustom ? "" : draft.choice;
  const location = isCustom ? ((pathInp ? pathInp.value : draft.location) || "").trim() : "";
  const name = ((nameInp ? nameInp.value : draft.name) || "").trim();
  if (isCustom && !location) {
    showToast("Choose or enter a profile folder");
    return;
  }
  draft.location = location;
  draft.name = name;
  draft.busy = true;
  if (state.settingsOpen && state.settingsTab === "sources") renderSettingsBody();
  let res = null;
  try {
    res = await window.pywebview.api.add_profile(source, candidateId, location, name);
  } catch (err) {
    res = null;
  }
  if (res && res.ok) {
    state.addingProvider = null;
    state.addDraft = null;
    showToast("Profile added");
    await refreshSettingsData();
    loadUsage(true, false);
  } else {
    if (state.addDraft) state.addDraft.busy = false;
    if (state.settingsOpen && state.settingsTab === "sources") renderSettingsBody();
    showToast((res && res.error) || "Could not add profile");
  }
};

window.renameProfile = async function(source, profile, revision, editorKey = null) {
  if (!apiAvailable()) return;
  const edKey = editorKey || profileEditorKey(source, profile);
  const inp = document.getElementById("profName_" + edKey);
  const name = (inp ? inp.value : "").trim();
  if (!name) {
    showToast("Enter a profile name");
    return;
  }
  const res = await window.pywebview.api.rename_profile(source, profile, name, revision);
  if (res && res.ok) {
    state.editingSource = null;
    state.editingProfile = null;
    showToast("Profile renamed");
    await refreshSettingsData();
    loadUsage(false, false);
  } else {
    showToast((res && res.error) || "Could not rename profile");
  }
};

window.removeProfile = async function(source, profile, revision) {
  if (!apiAvailable()) return;
  let res;
  try {
    res = await window.pywebview.api.remove_profile(source, profile, revision);
  } catch {
    showToast("Could not stop tracking the profile. Try again.");
    return;
  }
  if (res && res.ok) {
    state.editingSource = null;
    state.editingProfile = null;
    showToast(res.disabled ? "Stopped tracking profile" : "Profile removed");
    await refreshSettingsData();
    loadUsage(false, false);
  } else {
    showToast((res && res.error) || "Could not remove profile");
  }
};

window.dismissCandidate = async function(source, candidateId) {
  if (!apiAvailable()) return;
  const res = await window.pywebview.api.dismiss_candidate(source, candidateId);
  if (res && res.ok) {
    showToast("Candidate dismissed");
    await refreshSettingsData();
  } else {
    showToast((res && res.error) || "Could not dismiss candidate");
  }
};
