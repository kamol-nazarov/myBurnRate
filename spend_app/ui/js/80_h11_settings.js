/* H11 settings */
const H11_METER_BADGES = {
  ok: ["Meter OK", "ok"],
  held: ["Old reading", "warn"],
  unavailable: ["No meter", "danger"],
  idle: ["Idle", ""]
};
const H11_USAGE_BADGES = {
  ok: ["Reading", "ok"],
  warn: ["Not recent", "warn"],
  bad: ["Failed", "danger"],
  waiting: ["Waiting", "warn"],
  missing: ["Not installed", ""]
};
const H11_HEALTH_BADGES = {
  healthy: ["Healthy", "ok"],
  partial: ["Partial", "warn"],
  failed: ["Failed", "danger"],
  stale: ["Stale", "warn"],
  detected_without_history: ["No usage yet", "warn"],
  waiting_activity: ["Waiting", "warn"],
  awaiting_ingest: ["Waiting", "warn"],
  not_detected: ["Not found", ""],
  stalled: ["Not recording", "warn"],
  store_gone: ["Folder gone", "warn"],
  not_checked: ["Not checked", ""],
  configuration_missing: ["Off", ""]
};

function h11SafeId(raw) {
  return String(raw || "").replace(/[^a-zA-Z0-9_-]/g, "_");
}

function h11FormatTime(iso) {
  if (!iso) return "none";
  const parsed = Date.parse(iso);
  if (!Number.isFinite(parsed)) return String(iso);
  try {
    return new Date(parsed).toLocaleString();
  } catch (err) {
    return String(iso);
  }
}

function h11ConsentSwitchHtml(info, prefix) {
  const key = String(info && info.key || "");
  if (!key) return "";
  const idBase = `${prefix}_consent_${h11SafeId(key)}`;
  const on = !!info.enabled;
  return `
    <div class="h11-consent-row">
      <div class="h11-consent-copy">
        <div class="h11-consent-title" id="${idBase}Label">${esc(info.label || key)}</div>
        ${info.detail ? `<div class="h11-consent-detail" id="${idBase}Desc">${esc(info.detail)}</div>` : ""}
      </div>
      <button class="switch ${on ? "on" : ""}" id="${idBase}" type="button" role="switch" aria-checked="${on ? "true" : "false"}" aria-labelledby="${idBase}Label" ${info.detail ? `aria-describedby="${idBase}Desc"` : ""} data-consent-key="${esc(key)}" onclick="h11ToggleConsent(this.dataset.consentKey)"></button>
    </div>`;
}

function h11ScanBodyHtml(scan, prefix) {
  if (!scan) return "";
  const lanes = Array.isArray(scan.lanes) ? scan.lanes : [];
  const usageOnly = Array.isArray(scan.usageOnly) ? scan.usageOnly : [];
  const notFound = Array.isArray(scan.notFound) ? scan.notFound : [];
  const consentList = Array.isArray(scan.consent) ? scan.consent : [];
  const sources = Array.isArray(scan.sources) ? scan.sources : [];
  const renderedConsent = new Set();

  const laneHtml = lanes.map(row => {
    const meter = row.meter || {};
    const usage = row.usage || {};
    const badge = H11_METER_BADGES[meter.state] || [String(meter.state || "Unknown"), ""];
    const attention = meter.state && meter.state !== "ok" && meter.state !== "idle";
    const consentInfo = row.consent ? consentList.find(item => item.key === row.consent) : null;
    if (consentInfo && consentInfo.key) renderedConsent.add(consentInfo.key);
    return `
      <div class="h11-scan-row ${attention ? "is-attention" : ""}">
        <div class="h11-scan-top">
          ${logoHtml(row.tool || row.key, "source-logo")}
          <div class="source-info">
            <div class="source-name">${esc(row.name || row.key)}</div>
            ${row.plan ? `<div class="source-meta">${esc(row.plan)}</div>` : ""}
          </div>
          <span class="state-badge ${badge[1]}">${esc(badge[0])}</span>
        </div>
        <div class="h11-scan-facts">
          <div class="h11-fact-line"><span class="h11-fact-key">Usage</span><span class="h11-fact-val">${esc(usage.text || "Not checked")}</span></div>
          <div class="h11-fact-line"><span class="h11-fact-key">Meter</span><span class="h11-fact-val">${esc(meter.text || "No reading")}</span></div>
          ${meter.detail ? `<div class="h11-health-meta">${esc(meter.detail)}</div>` : ""}
          ${meter.fix ? `<div class="h11-fix-hint">&rarr; ${esc(meter.fix)}</div>` : ""}
        </div>
        ${consentInfo ? h11ConsentSwitchHtml(consentInfo, prefix) : ""}
      </div>`;
  }).join("");

  const extraConsent = consentList.filter(item => item && item.key && !renderedConsent.has(item.key));
  const extraConsentHtml = extraConsent.map(info => `
    <div class="h11-consent-row standalone">
      <div class="h11-consent-copy">
        <div class="h11-consent-title" id="${prefix}_consent_${h11SafeId(info.key)}Label">${esc(info.label || info.key)}</div>
        ${info.detail ? `<div class="h11-consent-detail" id="${prefix}_consent_${h11SafeId(info.key)}Desc">${esc(info.detail)}</div>` : ""}
      </div>
      <button class="switch ${info.enabled ? "on" : ""}" id="${prefix}_consent_${h11SafeId(info.key)}" type="button" role="switch" aria-checked="${info.enabled ? "true" : "false"}" aria-labelledby="${prefix}_consent_${h11SafeId(info.key)}Label" ${info.detail ? `aria-describedby="${prefix}_consent_${h11SafeId(info.key)}Desc"` : ""} data-consent-key="${esc(info.key)}" onclick="h11ToggleConsent(this.dataset.consentKey)"></button>
    </div>`).join("");

  const usageOnlyHtml = usageOnly.map(item => {
    const usage = item.usage || {};
    const badge = H11_USAGE_BADGES[usage.state] || [String(usage.state || "Usage"), ""];
    const meta = [usage.text, usage.path].filter(Boolean).join(" · ");
    return `
      <div class="h11-scan-row">
        <div class="h11-scan-top">
          ${logoHtml(item.tool || item.key, "source-logo")}
          <div class="source-info">
            <div class="source-name">${esc(item.name || item.key)}</div>
            ${meta ? `<div class="source-meta">${esc(meta)}</div>` : ""}
          </div>
          <span class="state-badge ${badge[1]}">${esc(badge[0])}</span>
        </div>
      </div>`;
  }).join("");

  const sourceHealthHtml = sources.map(src => {
    const st = String(src.state || "");
    const badge = H11_HEALTH_BADGES[st] || [st.replace(/_/g, " ") || "Unknown", ""];
    const attemptLine = `Last attempt: ${h11FormatTime(src.lastAttempt)} · Last success: ${h11FormatTime(src.lastSuccess)}`;
    const detectedNote = st === "detected_without_history" ? "Installed on this computer, waiting for recorded usage." : "";
    return `
      <div class="h11-source-health">
        <div class="h11-health-head">
          <span class="source-name">${esc(src.source)}</span>
          <span class="state-badge ${badge[1]}">${esc(badge[0])}</span>
        </div>
        ${src.path ? `<div class="h11-health-meta">${esc(src.path)}</div>` : ""}
        ${detectedNote ? `<div class="h11-health-meta">${esc(detectedNote)}</div>` : ""}
        ${src.reason ? `<div class="h11-health-meta">${esc(src.reason)}</div>` : ""}
        ${(Array.isArray(src.standing) ? src.standing : []).map(item => (item && item.summary ? `<div class="h11-health-meta">${esc(item.summary)}</div>` : "")).join("")}
        ${src.nextAction ? `<div class="h11-health-meta">${esc(src.nextAction)}</div>` : ""}
        <div class="h11-health-meta">${esc(attemptLine)}</div>
      </div>`;
  }).join("");

  return `
    <div class="h11-scan-body">
      ${laneHtml ? `<div class="h11-scan-section">${laneHtml}</div>` : ""}
      ${extraConsentHtml ? `<div class="h11-scan-section"><div class="h11-section-label">Experimental quota meters</div>${extraConsentHtml}</div>` : ""}
      ${usageOnlyHtml ? `<div class="h11-scan-section"><div class="h11-section-label">Also reading usage from</div>${usageOnlyHtml}</div>` : ""}
      ${notFound.length ? `<div class="h11-scan-section"><div class="h11-not-found">Not installed on this computer: ${esc(notFound.join(", "))}.</div></div>` : ""}
      ${sourceHealthHtml ? `<div class="h11-scan-section"><div class="h11-section-label">Source status &amp; history</div>${sourceHealthHtml}</div>` : ""}
    </div>`;
}

function h11SourcesScanCardHtml() {
  const ss = state.setupScan;
  const busy = !!ss.scanning || !!ss.pollTimer;
  let inner = "";
  if (ss.status === "loading" && !ss.data) {
    inner = '<div class="ob-loading" role="status">Checking tools on this computer…</div>';
  } else if (ss.error && !ss.data) {
    inner = `<div class="h11-card-block"><div class="h11-status-line err" role="alert">${esc(ss.error)}</div></div>`;
  } else if (ss.data) {
    inner = `
      ${(ss.error || ss.progressText) ? `<div class="h11-card-block" style="padding-bottom:4px"><div class="h11-status-line ${ss.error ? "err" : ""}" id="srcScanStatus" role="status">${esc(ss.error || ss.progressText)}</div></div>` : ""}
      ${h11ScanBodyHtml(ss.data, "src")}`;
  } else {
    inner = '<div class="ob-loading" role="status">No scan results yet.</div>';
  }
  return `
    <div class="wf-card" id="h11SourcesScanCard">
      <div class="card-header">
        <span class="card-title">Tool scan &amp; status</span>
        <div class="h11-card-head-actions">
          ${apiHas("run_setup_scan") ? `<button class="btn-secondary" id="srcScanBtn" type="button" onclick="h11RunSetupScan()" ${busy ? "disabled" : ""}>${busy ? "Scanning…" : "Recheck"}</button>` : ""}
        </div>
      </div>
      ${inner}
    </div>`;
}

function h11SyncCardHtml() {
  const st = state.syncTrigger;
  const statusText = st.status || "";
  const spoke = (state.settingsData && state.settingsData.setup && state.settingsData.setup.spokeConfig) || null;
  const backoffBadges = spoke ? syncBackoffBadgeHtml(spoke) : "";
  return `
    <div class="wf-card" id="h11SyncCard">
      <div class="toggle-row">
        <div>
          <div class="source-name">Hub sync</div>
          <div class="source-meta">Push recent usage and refresh computers in view</div>
          ${backoffBadges}
        </div>
        <button class="btn-secondary" id="syncNowBtn" type="button" onclick="h11TriggerSync()" ${st.busy ? "disabled" : ""}>${st.busy ? "Syncing…" : "Sync now"}</button>
      </div>
      ${statusText ? `<div class="h11-card-block" style="padding-top:0"><div class="h11-status-line ${st.isError ? "err" : "ok"}" id="syncNowStatus" role="status">${esc(statusText)}</div></div>` : ""}
    </div>`;
}

function h11NotificationsCardHtml() {
  const nf = state.notifications;
  const kinds = Array.isArray(nf.kinds) ? nf.kinds : [];
  let rows = "";
  if (nf.status === "loading" && !kinds.length) {
    rows = '<div class="ob-loading" role="status">Loading Windows notification settings…</div>';
  } else if (nf.status === "failed" && !kinds.length) {
    rows = '<div class="h11-card-block"><div class="h11-status-line err" role="alert">Could not load notification settings.</div></div>';
  } else {
    rows = kinds.map(k => {
      const key = String(k.key || "");
      const id = `sw_notify_${h11SafeId(key)}`;
      const on = !!k.on;
      return `
        <div class="toggle-row">
          <div>
            <div class="source-name" id="${id}Label">${esc(k.label || key)}</div>
            <div class="source-meta" id="${id}Desc">Windows desktop alert</div>
          </div>
          <button class="switch ${on ? "on" : ""}" id="${id}" type="button" role="switch" aria-checked="${on ? "true" : "false"}" aria-labelledby="${id}Label" aria-describedby="${id}Desc" data-notify-key="${esc(key)}" onclick="h11ToggleNotificationKind(this.dataset.notifyKey)" ${nf.busyKey === key ? "disabled" : ""}></button>
        </div>`;
    }).join("");
  }
  const canTest = apiHas("send_test_notification");
  const availNote = nf.status === "ready" && !nf.available ? "Notifications come from the desktop service on Windows." : "";
  const statusMsg = nf.testStatus || availNote;
  const statusCls = nf.testError ? "err" : (nf.testStatus && !nf.testing ? "ok" : "");
  return `
    <div class="wf-card" id="h11NotificationsCard">
      <div class="card-header">
        <span class="card-title">Windows notifications</span>
        ${canTest ? `<button class="btn-secondary" id="notifyTestBtn" type="button" onclick="h11SendTestNotification()" ${nf.testing || (nf.status === "ready" && !nf.available) ? "disabled" : ""}>${nf.testing ? "Sending…" : "Send a test"}</button>` : ""}
      </div>
      ${rows}
      ${statusMsg ? `<div class="h11-card-block" style="padding-top:2px"><div class="h11-status-line ${statusCls}" id="notifyTestStatus" role="status">${esc(statusMsg)}</div></div>` : ""}
    </div>`;
}

function h11DiagnosticsCardHtml() {
  const dg = state.diagnostics;
  const dh = state.diagHealth || {};
  const canCopy = apiHas("get_diagnostics_report");
  const canHealth = apiHas("run_diagnostics_health") || apiHas("run_diagnostics_repair");
  const canExport = apiHas("export_support_bundle");
  const healthSummary = diagHealthSummaryHtml();
  return `
    <div class="wf-card" id="h11DiagnosticsCard">
      <div class="toggle-row">
        <div>
          <div class="source-name">Diagnostics</div>
          <div class="source-meta">Copy a redacted report, run a health check &amp; repair, or export a support bundle</div>
        </div>
        <div class="h11-diag-actions">
          ${canHealth ? `<button class="btn-primary" id="settingsHealthRepairBtn" type="button" data-recovery-action="health_repair" ${dh.busy || dh.repairBusy ? "disabled" : ""}>${dh.busy || dh.repairBusy ? "Checking…" : "Run health check &amp; repair"}</button>` : ""}
          ${canExport ? `<button class="btn-secondary" id="settingsExportBundleBtn" type="button" data-recovery-action="export_bundle" ${dh.exportBusy ? "disabled" : ""}>${dh.exportBusy ? "Exporting…" : "Export support bundle (.zip)"}</button>` : ""}
          ${canCopy ? `<button class="btn-secondary" id="diagCopyBtn" type="button" onclick="h11CopyDiagnostics()" ${dg.busy ? "disabled" : ""}>${dg.busy ? "Collecting…" : "Copy diagnostics"}</button>` : ""}
        </div>
      </div>
      ${healthSummary ? `<div class="h11-card-block" style="padding-top:0">${healthSummary}</div>` : ""}
      ${dh.exportStatus ? `<div class="h11-card-block" style="padding-top:0"><div class="h11-status-line ${dh.exportError ? "err" : "ok"}" id="settingsExportStatus" role="${dh.exportError ? "alert" : "status"}">${esc(dh.exportStatus)}</div></div>` : ""}
      ${(dg.status || dg.showBox) ? `
        <div class="h11-card-block" style="padding-top:0">
          ${dg.status ? `<div class="h11-status-line ${dg.isError ? "err" : "ok"}" id="diagStatus" role="status">${esc(dg.status)}</div>` : ""}
          <textarea class="text-input h11-diag-text" id="diagReportText" readonly rows="6" aria-label="Redacted diagnostics report" ${dg.showBox ? "" : "hidden"}>${esc(dg.text || "")}</textarea>
        </div>` : ""}
    </div>`;
}

function h11PatchSourcesScanCard() {
  if (!state.settingsOpen || state.settingsTab !== "sources") return false;
  const body = document.getElementById("sheetBody");
  const card = body && body.querySelector("#h11SourcesScanCard");
  if (!card) return false;
  const active = document.activeElement;
  let refocusSel = "";
  if (active && card.contains(active)) {
    if (active.id) {
      refocusSel = "#" + CSS.escape(active.id);
    } else if (active.dataset && active.dataset.consentKey) {
      refocusSel = `[data-consent-key="${CSS.escape(active.dataset.consentKey)}"]`;
    }
  }
  const tpl = document.createElement("template");
  tpl.innerHTML = h11SourcesScanCardHtml().trim();
  const nextCard = tpl.content.firstElementChild;
  if (!nextCard) return false;
  card.replaceWith(nextCard);
  if (refocusSel) {
    const nextEl = nextCard.querySelector(refocusSel);
    if (nextEl && !nextEl.disabled && !nextEl.hidden) {
      nextEl.focus({ preventScroll: true });
    }
  }
  return true;
}

function h11RenderScanSurfaces(opts = {}) {
  const force = !!(opts && typeof opts === "object" && opts.force);
  if (state.settingsOpen && state.settingsTab === "sources") {
    if (!h11PatchSourcesScanCard()) {
      const hasDraft = sourcesEditorHasActiveDraft();
      if (!hasDraft) renderSettingsBody();
    }
  }
  if (!state.report || !getNormalizedProviders(state.report).length) {
    rebuildOnboarding(force ? { force: true } : {});
  }
}

function h11StopScanPollIfIdle() {
  const ss = state.setupScan;
  const obVisible = !state.report || !getNormalizedProviders(state.report).length;
  if (!state.settingsOpen && !obVisible && ss.pollTimer) {
    clearInterval(ss.pollTimer);
    ss.pollTimer = 0;
  }
}

async function h11RefreshSetupScan(silent = false, opts = {}) {
  if (!apiHas("get_setup_scan")) return;
  const ss = state.setupScan;
  if (!silent && !ss.data) {
    ss.status = "loading";
    h11RenderScanSurfaces(opts);
  }
  let res = null;
  try {
    res = await window.pywebview.api.get_setup_scan();
  } catch (err) {
    res = { ok: false, error: "Could not check this computer." };
  }
  if (res && res.ok) {
    ss.data = res;
    ss.status = "ready";
    ss.error = "";
    if (state.onboarding.data) {
      state.onboarding.data = Object.assign({}, state.onboarding.data, { scan: res });
      state.onboarding.sig = onboardingSig(state.onboarding.data);
    }
  } else {
    ss.status = "failed";
    ss.error = (res && res.error) || "Could not check this computer.";
  }
  h11RenderScanSurfaces(opts);
}

async function h11PollSetupProgress(opts = {}) {
  if (!apiHas("get_setup_progress")) return;
  const force = !!(opts && typeof opts === "object" && opts.force);
  const renderOpts = force ? { force: true } : {};
  const ss = state.setupScan;
  let data = null;
  try {
    data = await window.pywebview.api.get_setup_progress();
  } catch (err) {
    return;
  }
  if (!data || !data.ok) return;
  const since = Date.parse(ss.startedAt || "") || 0;
  const sources = Array.isArray(data.sources) ? data.sources : [];
  const beat = data.heartbeat && typeof data.heartbeat === "object" ? data.heartbeat : {};
  const done = sources.filter(item => item.status !== "running" && Date.parse(item.finishedAt || "") >= since);
  const failed = sources.filter(item => item.status === "failed").map(item => item.name || item.source);
  const passDone = Date.parse(beat.lastPassAt || "") >= since;
  const gaveUp = Date.now() - ss.pollStarted > 10 * 60 * 1000;
  let msg = passDone
    ? `Checked ${sources.length} tools.`
    : `Reading your tools… ${done.length} of ${sources.length} done.`;
  if (failed.length) msg += ` Could not read ${failed.join(", ")}.`;
  if (gaveUp && !passDone) msg = "Still reading your tools in the background. Latest results shown below.";
  ss.progressText = msg;
  if (ss.data) {
    ss.data = Object.assign({}, ss.data, { progress: { heartbeat: beat, sources } });
  }
  if (passDone || gaveUp) {
    if (ss.pollTimer) {
      clearInterval(ss.pollTimer);
      ss.pollTimer = 0;
    }
    await h11RefreshSetupScan(true, renderOpts);
  } else {
    h11RenderScanSurfaces(renderOpts);
  }
}

window.h11RunSetupScan = async function() {
  if (!apiHas("run_setup_scan")) return;
  const ss = state.setupScan;
  if (ss.scanning) return;
  ss.scanning = true;
  ss.error = "";
  ss.progressText = "Starting tool check…";
  h11RenderScanSurfaces({ force: true });
  let res = null;
  try {
    res = await window.pywebview.api.run_setup_scan();
  } catch (err) {
    res = { ok: false, error: "Could not start a check." };
  }
  ss.scanning = false;
  if (!res || !res.ok) {
    ss.error = (res && res.error) || "Could not start a check.";
    ss.progressText = "";
    h11RenderScanSurfaces({ force: true });
    return;
  }
  ss.startedAt = res.started || "";
  if (apiHas("get_setup_progress")) {
    if (ss.pollTimer) clearInterval(ss.pollTimer);
    ss.pollStarted = Date.now();
    ss.pollTimer = setInterval(() => { h11PollSetupProgress(); }, 2500);
    await h11PollSetupProgress({ force: true });
  } else {
    await h11RefreshSetupScan(true, { force: true });
  }
};

window.h11ToggleConsent = async function(key) {
  if (!key || !apiHas("set_setup_consent")) return;
  const ss = state.setupScan;
  const list = (ss.data && Array.isArray(ss.data.consent)) ? ss.data.consent : [];
  const current = list.find(item => item.key === key);
  const nextVal = !(current && current.enabled);
  const patchConsent = (enabled) => {
    if (!ss.data || !Array.isArray(ss.data.consent)) return;
    ss.data.consent = ss.data.consent.map(item => item.key === key ? Object.assign({}, item, { enabled }) : item);
  };
  patchConsent(nextVal);
  ss.error = "";
  h11RenderScanSurfaces({ force: true });
  let res = null;
  try {
    res = await window.pywebview.api.set_setup_consent(key, nextVal);
  } catch (err) {
    res = { ok: false, error: "Could not change that setting." };
  }
  if (res && res.ok) {
    if (Array.isArray(res.consent) && ss.data) ss.data.consent = res.consent;
    if (res.warning) ss.progressText = String(res.warning);
    h11RenderScanSurfaces({ force: true });
    setTimeout(() => { h11RefreshSetupScan(true); }, 3000);
  } else {
    patchConsent(!nextVal);
    ss.error = (res && res.error) || "Could not change that setting.";
    h11RenderScanSurfaces({ force: true });
  }
};

window.h11CompleteOnboarding = async function() {
  if (!apiHas("complete_onboarding")) return;
  const ss = state.setupScan;
  if (ss.completeBusy) return;
  ss.completeBusy = true;
  ss.error = "";
  if (!state.report || !getNormalizedProviders(state.report).length) rebuildOnboarding({ force: true });
  let res = null;
  try {
    res = await window.pywebview.api.complete_onboarding("");
  } catch (err) {
    res = { ok: false, error: "Could not finish setup." };
  }
  ss.completeBusy = false;
  if (res && res.ok) {
    ss.progressText = "Setup complete.";
    showToast("Setup complete");
    announce("Setup complete");
    await loadUsage(true, false);
  } else {
    ss.error = (res && res.error) || "Could not finish setup.";
  }
  if (!state.report || !getNormalizedProviders(state.report).length) rebuildOnboarding({ force: true });
};

window.h11DeferOnboarding = async function() {
  if (!apiHas("defer_onboarding")) return;
  const ss = state.setupScan;
  if (ss.deferBusy) return;
  ss.deferBusy = true;
  ss.error = "";
  if (!state.report || !getNormalizedProviders(state.report).length) rebuildOnboarding({ force: true });
  let res = null;
  try {
    res = await window.pywebview.api.defer_onboarding();
  } catch (err) {
    res = { ok: false, error: "Could not defer setup." };
  }
  ss.deferBusy = false;
  if (res && res.ok) {
    ss.progressText = "Setup paused. You can recheck anytime in Settings → Sources.";
    showToast("Setup paused");
  } else {
    ss.error = (res && res.error) || "Could not defer setup.";
  }
  if (!state.report || !getNormalizedProviders(state.report).length) rebuildOnboarding({ force: true });
};

function h11PatchNotificationsCard() {
  const slot = document.getElementById("h11NotificationsSlot");
  if (!slot) return false;
  const nf = state.notifications;
  const existing = document.getElementById("h11NotificationsCard");
  const kinds = Array.isArray(nf.kinds) ? nf.kinds : [];
  if (existing && kinds.length && existing.querySelector("[data-notify-key]")) {
    kinds.forEach(k => {
      const key = String(k.key || "");
      const sw = existing.querySelector(`[data-notify-key="${CSS.escape(key)}"]`);
      if (sw) {
        sw.classList.toggle("on", !!k.on);
        sw.setAttribute("aria-checked", k.on ? "true" : "false");
        sw.disabled = nf.busyKey === key;
      }
    });
    const testBtn = document.getElementById("notifyTestBtn");
    if (testBtn) {
      testBtn.disabled = !!(nf.testing || (nf.status === "ready" && !nf.available));
      testBtn.textContent = nf.testing ? "Sending…" : "Send a test";
    }
    const availNote = nf.status === "ready" && !nf.available ? "Notifications come from the desktop service on Windows." : "";
    const statusMsg = nf.testStatus || availNote;
    const statusCls = nf.testError ? "err" : (nf.testStatus && !nf.testing ? "ok" : "");
    let statusEl = document.getElementById("notifyTestStatus");
    if (statusMsg) {
      if (!statusEl) {
        const wrap = document.createElement("div");
        wrap.className = "h11-card-block";
        wrap.style.paddingTop = "2px";
        wrap.innerHTML = `<div class="h11-status-line ${statusCls}" id="notifyTestStatus" role="status"></div>`;
        existing.appendChild(wrap);
        statusEl = document.getElementById("notifyTestStatus");
      }
      statusEl.className = `h11-status-line ${statusCls}`;
      statusEl.textContent = statusMsg;
    } else if (statusEl && statusEl.parentElement) {
      statusEl.parentElement.remove();
    }
    patchGeneralSettingsInPlace();
    return true;
  }
  slot.innerHTML = h11NotificationsCardHtml();
  return true;
}

function h11PatchDiagnosticsCard() {
  const slot = document.getElementById("h11DiagnosticsSlot");
  if (!slot) return false;
  const active = document.activeElement;
  let refocusSel = "";
  if (active && slot.contains(active)) {
    if (active.id) {
      refocusSel = "#" + CSS.escape(active.id);
    } else if (active.dataset && active.dataset.recoveryAction) {
      refocusSel = `[data-recovery-action="${CSS.escape(active.dataset.recoveryAction)}"]`;
    }
  } else if (slot.dataset.pendingRefocus && (!active || active === document.body || active === document.documentElement)) {
    refocusSel = slot.dataset.pendingRefocus;
  } else {
    delete slot.dataset.pendingRefocus;
  }
  slot.innerHTML = h11DiagnosticsCardHtml();
  if (refocusSel) {
    const nextEl = slot.querySelector(refocusSel);
    if (nextEl && !nextEl.disabled && !nextEl.hidden) {
      delete slot.dataset.pendingRefocus;
      nextEl.focus({ preventScroll: true });
    } else if (nextEl && nextEl.disabled) {
      slot.dataset.pendingRefocus = refocusSel;
    } else {
      delete slot.dataset.pendingRefocus;
    }
  }
  return true;
}

async function h11LoadNotifications(force = false) {
  if (!apiHas("get_notification_settings")) return;
  const nf = state.notifications;
  if (nf.status === "loading" || (nf.status === "ready" && !force)) return;
  nf.status = "loading";
  if (state.settingsOpen && state.settingsTab === "general" && !h11PatchNotificationsCard()) renderSettingsBody();
  let res = null;
  try {
    res = await window.pywebview.api.get_notification_settings();
  } catch (err) {
    res = { ok: false };
  }
  if (res && res.ok) {
    nf.status = "ready";
    nf.available = !!res.available;
    nf.kinds = Array.isArray(res.kinds) ? res.kinds : [];
  } else {
    nf.status = "failed";
  }
  if (state.settingsOpen && state.settingsTab === "general" && !h11PatchNotificationsCard()) renderSettingsBody();
}

window.h11ToggleNotificationKind = async function(key) {
  if (!key || !apiHas("set_notification_kind")) return;
  const nf = state.notifications;
  const prev = nf.kinds.map(item => Object.assign({}, item));
  const target = nf.kinds.find(item => item.key === key);
  const nextVal = !(target && target.on);
  nf.kinds = nf.kinds.map(item => item.key === key ? Object.assign({}, item, { on: nextVal }) : item);
  nf.busyKey = key;
  nf.testStatus = "";
  nf.testError = false;
  if (state.settingsOpen && state.settingsTab === "general" && !h11PatchNotificationsCard()) renderSettingsBody();
  let res = null;
  try {
    res = await window.pywebview.api.set_notification_kind(key, nextVal);
  } catch (err) {
    res = { ok: false, error: "Could not save notification preference." };
  }
  nf.busyKey = "";
  if (res && res.ok) {
    if (Array.isArray(res.kinds)) nf.kinds = res.kinds;
    if (res.lowQuotaAlerts !== undefined) state.lowQuotaAlerts = !!res.lowQuotaAlerts;
  } else {
    nf.kinds = prev;
    nf.testStatus = (res && res.error) || "Could not save notification preference.";
    nf.testError = true;
  }
  if (state.settingsOpen && state.settingsTab === "general" && !h11PatchNotificationsCard()) renderSettingsBody();
};

window.h11SendTestNotification = async function() {
  if (!apiHas("send_test_notification")) return;
  const nf = state.notifications;
  if (nf.testing) return;
  nf.testing = true;
  nf.testStatus = "Sending…";
  nf.testError = false;
  if (state.settingsOpen && state.settingsTab === "general" && !h11PatchNotificationsCard()) renderSettingsBody();
  let res = null;
  try {
    res = await window.pywebview.api.send_test_notification();
  } catch (err) {
    res = { ok: false, error: "Could not send test notification." };
  }
  nf.testing = false;
  if (res && res.ok) {
    nf.testStatus = "Sent. If nothing appeared, check Windows notification settings for BURNRATE.";
    nf.testError = false;
  } else {
    nf.testStatus = (res && res.error) || "Could not send test notification.";
    nf.testError = true;
  }
  if (state.settingsOpen && state.settingsTab === "general" && !h11PatchNotificationsCard()) renderSettingsBody();
};

window.h11CopyDiagnostics = async function() {
  if (!apiHas("get_diagnostics_report")) return;
  const dg = state.diagnostics;
  if (dg.busy) return;
  dg.busy = true;
  dg.status = "Collecting…";
  dg.isError = false;
  if (state.settingsOpen && state.settingsTab === "general" && !h11PatchDiagnosticsCard()) renderSettingsBody();
  let res = null;
  try {
    res = await window.pywebview.api.get_diagnostics_report();
  } catch (err) {
    res = { ok: false, error: "Could not collect diagnostics." };
  }
  dg.busy = false;
  if (!res || !res.ok) {
    dg.status = (res && res.error) || "Could not collect diagnostics.";
    dg.isError = true;
    if (state.settingsOpen && state.settingsTab === "general" && !h11PatchDiagnosticsCard()) renderSettingsBody();
    return;
  }
  const reportText = String(res.text || "");
  dg.text = reportText;
  let copied = false;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(reportText);
      copied = true;
    }
  } catch (err) {
    copied = false;
  }
  if (copied) {
    dg.status = "Copied to the clipboard.";
    dg.showBox = false;
    dg.isError = false;
    if (state.settingsOpen && state.settingsTab === "general" && !h11PatchDiagnosticsCard()) renderSettingsBody();
  } else {
    dg.status = "Select the text below and copy it.";
    dg.showBox = true;
    dg.isError = false;
    if (state.settingsOpen && state.settingsTab === "general") {
      if (!h11PatchDiagnosticsCard()) renderSettingsBody();
      const box = document.getElementById("diagReportText");
      if (box) {
        box.focus();
        box.select();
      }
    }
  }
};

function h11PatchSyncCard() {
  if (!state.settingsOpen || state.settingsTab !== "computers") return false;
  const slot = document.getElementById("h11SyncSlot");
  if (!slot) return false;
  slot.innerHTML = h11SyncCardHtml();
  return true;
}

function h11RefreshSyncSurface(fullComputers = false) {
  if (!state.settingsOpen || state.settingsTab !== "computers") return;
  if (fullComputers || !h11PatchSyncCard()) renderSettingsBody();
}

function isLocalOnlyMachinePlaceholder(machines) {
  return Array.isArray(machines)
    && machines.length === 1
    && machines[0]
    && typeof machines[0] === "object"
    && String(machines[0].id || "") === "local";
}

function applySyncResultToCachedState(res) {
  if (!res || typeof res !== "object") return;
  const hasNonEmptySetup = !!(res.setup && typeof res.setup === "object" && Object.keys(res.setup).length > 0);
  if (state.settingsData) {
    if (hasNonEmptySetup) {
      state.settingsData.setup = res.setup;
    }
    if (Array.isArray(res.machines) && res.machines.length > 0) {
      const existingMachines = Array.isArray(state.settingsData.machines) ? state.settingsData.machines : [];
      const hasRemoteMachines = existingMachines.some(
        m => m && typeof m === "object" && String(m.id || "") && String(m.id || "") !== "local"
      );
      const existingSpoke = (state.settingsData.setup && state.settingsData.setup.spokeConfig) || {};
      const signedInToHub = !!(
        state.settingsData.hasOwnerSession
        || existingSpoke.hasOwnerSession
        || (existingSpoke.enabled && (existingSpoke.hubConfigured || existingSpoke.hubUrl))
      );
      if (!(isLocalOnlyMachinePlaceholder(res.machines) && (hasRemoteMachines || signedInToHub))) {
        state.settingsData.machines = res.machines;
      }
    }
    if (res.ok) {
      state.settingsData.syncState = { status: "ok", code: null, message: null };
      if (!hasNonEmptySetup && state.settingsData.setup && state.settingsData.setup.spokeConfig && typeof state.settingsData.setup.spokeConfig === "object") {
        state.settingsData.setup.spokeConfig.lastSyncError = null;
        state.settingsData.setup.spokeConfig.circuitOpen = false;
        state.settingsData.setup.spokeConfig.nextRetrySeconds = null;
      }
    } else {
      state.settingsData.syncState = {
        status: "error",
        code: res.code || "SYNC-201",
        failedAt: new Date().toISOString(),
        message: res.error || "Sync failed.",
      };
      if (!hasNonEmptySetup && res.rawError && state.settingsData.setup && state.settingsData.setup.spokeConfig && typeof state.settingsData.setup.spokeConfig === "object") {
        state.settingsData.setup.spokeConfig.lastSyncError = String(res.rawError);
      }
    }
  }
  const spoke = hasNonEmptySetup && res.setup.spokeConfig && typeof res.setup.spokeConfig === "object"
    ? res.setup.spokeConfig
    : null;
  if (state.diagnosticsData && state.diagnosticsData.freshness) {
    const fresh = state.diagnosticsData.freshness;
    if (res.ok) {
      if (fresh.sync && typeof fresh.sync === "object") {
        fresh.sync.failing = false;
        fresh.sync.lastError = null;
        fresh.sync.circuitOpen = false;
        fresh.sync.nextRetrySeconds = null;
        fresh.sync.pendingEvents = spoke && spoke.pendingEvents !== undefined ? Number(spoke.pendingEvents || 0) : 0;
        if (res.triggeredAt) fresh.sync.lastSuccessAt = res.triggeredAt;
        fresh.sync.ageSeconds = 0;
      }
      if (Array.isArray(fresh.issues)) {
        fresh.issues = fresh.issues.filter(item => !(item && item.kind === "sync" && item.key === "hub"));
      }
    } else if (fresh.sync && typeof fresh.sync === "object") {
      const rawErr = String(res.rawError || (spoke && spoke.lastSyncError) || "sync_failed");
      fresh.sync.failing = true;
      fresh.sync.lastError = rawErr;
      if (spoke) {
        if (spoke.pendingEvents !== undefined) fresh.sync.pendingEvents = Number(spoke.pendingEvents || 0);
        if (spoke.nextRetrySeconds !== undefined) fresh.sync.nextRetrySeconds = spoke.nextRetrySeconds;
        if (spoke.circuitOpen !== undefined) fresh.sync.circuitOpen = !!spoke.circuitOpen;
      }
    }
  }
}

window.h11TriggerSync = async function() {
  if (!apiHas("trigger_sync")) return;
  const st = state.syncTrigger;
  if (st.busy) return;
  st.busy = true;
  st.status = "";
  st.code = "";
  st.isError = false;
  h11RefreshSyncSurface(false);
  let res = null;
  try {
    res = await window.pywebview.api.trigger_sync();
  } catch (err) {
    res = { ok: false, code: "SYNC-201", error: "Could not sync with hub." };
  } finally {
    st.busy = false;
  }
  applySyncResultToCachedState(res);
  if (res && res.ok) {
    st.code = "";
    st.isError = false;
    st.status = res.triggeredAt ? `Synced at ${h11FormatTime(res.triggeredAt)}.` : "Synced with hub.";
    h11RefreshSyncSurface(true);
    loadUsage(false, false);
  } else {
    st.code = (res && res.code) || "SYNC-201";
    st.isError = true;
    const msg = (res && res.error) || "Sync failed.";
    st.status = `[${st.code}] ${msg}`;
    h11RefreshSyncSurface(true);
  }
};

function h11EnsureSettingsTabExtras(tab) {
  if (tab === "sources" && apiHas("get_setup_scan") && state.setupScan.status === "idle") {
    h11RefreshSetupScan(false);
  }
  if (tab === "general" && apiHas("get_notification_settings") && state.notifications.status === "idle") {
    h11LoadNotifications(false);
  }
  if (tab === "general" && apiHas("hotkey_state") && !state.quickPeekHotkey.loaded) {
    loadHotkeyState(false);
  }
}
