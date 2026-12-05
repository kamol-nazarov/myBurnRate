/* ---------- Guided first run: shown instead of the provider list when nothing is connected ---------- */
const ONBOARD_STALE_MS = 8000;
const ONBOARD_RETRY_MS = 30000;
state.onboarding = {
  status: "idle",
  data: null,
  fetching: false,
  fetchPromise: null,
  refetchQueued: false,
  fetchedAt: 0,
  sig: "",
  renderedSig: null,
  renderedStatus: "",
  expanded: null,
  moreOpen: false,
  busy: false,
  connectAllBusy: false,
  connectingSource: "",
  planDrafts: {},
  planErrors: {},
  planBusyKey: "",
  pendingRebuild: false,
  pointerInAccount: false,
  error: "",
  draft: { source: "", value: "" }
};

const OB_ACCOUNT_CONTAINER_SEL = '.h5-ob-account, form[data-hub-account-ctx="onboarding"], form[data-cloud-ctx="onboarding"]';
const OB_DRAFTED_INPUT_IDS = new Set([
  "obHubAccountUser",
  "obHubAccountPass",
  "obHubAccountComp",
  "ob_customHubUrlInput",
]);
const OB_UNDRAFTED_INPUT_IDS = [
  "ob_cloudPairCodeInput",
  "ob_cloudVerifyCodeInput",
  "obHubSetupToken",
  "ob_cloudResetEmailInput",
  "ob_cloudResetCode",
  "ob_cloudResetNewPass",
  "ob_cloudResetDisconnect",
];

function onboardingSig(data) {
  if (!data || typeof data !== "object") return "";
  if (data.scan && typeof data.scan === "object") {
    const stableScan = Object.assign({}, data.scan);
    delete stableScan.checkedAt;
    delete stableScan.progress;
    return JSON.stringify(Object.assign({}, data, { scan: stableScan }));
  }
  return JSON.stringify(data);
}

function onboardingAccountFormContainer(el) {
  if (!el || typeof el.closest !== "function") return null;
  return el.closest(OB_ACCOUNT_CONTAINER_SEL);
}

function onboardingHasDirtyUndraftedInput(list) {
  if (!list) return false;
  const container = list.querySelector(OB_ACCOUNT_CONTAINER_SEL);
  if (!container) return false;
  const fields = container.querySelectorAll("input, textarea");
  for (const el of fields) {
    if (!el || el.hidden || el.disabled) continue;
    const type = String(el.type || "").toLowerCase();
    if (type === "hidden") continue;
    if (OB_DRAFTED_INPUT_IDS.has(el.id)) continue;
    if (type === "checkbox" || type === "radio") {
      if (el.dataset.obDirty === "1" && el.checked !== !!el.defaultChecked) return true;
      continue;
    }
    const val = String(el.value || "");
    if (el.dataset.obDirty === "1" && val.trim() !== "") return true;
    if (val !== String(el.defaultValue || "") && val.trim() !== "") return true;
  }
  return false;
}

function onboardingAccountFormActive() {
  const list = document.getElementById("providerList");
  if (!list) return false;
  if (state.onboarding.pointerInAccount) return true;
  const active = document.activeElement;
  if (active && list.contains(active) && onboardingAccountFormContainer(active)) return true;
  if ((state.accountBusy || state.cloudResetBusy) && list.querySelector(OB_ACCOUNT_CONTAINER_SEL)) return true;
  if (onboardingHasDirtyUndraftedInput(list)) return true;
  return false;
}

function onboardingFormInputFocused() {
  return onboardingAccountFormActive();
}

function validatePlanPriceInput(inputEl, draftVal = "") {
  if (inputEl && inputEl.validity && inputEl.validity.badInput) {
    return { ok: false, error: "Enter a valid USD amount (e.g. 20 or 19.99)." };
  }
  const raw = String(inputEl ? inputEl.value : (draftVal ?? "")).trim();
  if (!raw) {
    return { ok: false, error: "Enter a monthly price between $0.01 and $1,000,000." };
  }
  const parsed = Number(raw);
  if (!Number.isFinite(parsed) || parsed < 0.01 || parsed > 1000000) {
    return { ok: false, error: "Price must be between $0.01 and $1,000,000." };
  }
  if (Math.round(parsed * 100) / 100 !== parsed) {
    return { ok: false, error: "Enter a price with at most 2 decimal places." };
  }
  return { ok: true, value: parsed };
}

function setOnboardingChrome(on) {
  if (!on && state.onboarding) {
    state.onboarding.expanded = null;
    state.onboarding.error = "";
    state.onboarding.draft = { source: "", value: "" };
  }
  document.getElementById("providersCard").classList.toggle("is-onboarding", on);
  document.getElementById("providersTitle").textContent = on ? "Get started" : "Active quotas";
  document.getElementById("providersSub").hidden = on;
  document.getElementById("footerStatus").hidden = on;
  const gb = document.getElementById("glanceBar");
  if (gb) gb.hidden = on;
}

async function loadOnboarding(opts = {}) {
  const ob = state.onboarding;
  const force = !!(opts && opts.force) || ob.status === "idle";
  if (ob.fetching && ob.fetchPromise) {
    if (force) ob.refetchQueued = true;
    try { await ob.fetchPromise; } catch (err) {}
    if (ob.fetching && ob.fetchPromise) {
      try { await ob.fetchPromise; } catch (err) {}
    }
    if (!ob.refetchQueued && ob.status !== "idle") return;
  }
  if (!apiHas("get_onboarding_data")) {
    ob.refetchQueued = false;
    ob.status = "failed";
    ob.fetchedAt = Date.now() + 1e12;
    return;
  }
  ob.refetchQueued = false;
  ob.fetching = true;
  if (ob.status === "idle" || !ob.data) ob.status = "loading";
  const run = (async () => {
    let next = null;
    let scanRes = null;
    try {
      const [obSettled, scanSettled] = await Promise.allSettled([
        window.pywebview.api.get_onboarding_data(),
        apiHas("get_setup_scan") ? window.pywebview.api.get_setup_scan() : Promise.resolve(null)
      ]);
      const res = obSettled.status === "fulfilled" ? obSettled.value : null;
      if (res && res.ok && (Array.isArray(res.tools) || Array.isArray(res.apiSources))) next = res;
      scanRes = scanSettled.status === "fulfilled" ? scanSettled.value : null;
    } catch (err) { next = null; }
    if (scanRes && scanRes.ok) {
      state.setupScan.data = scanRes;
      state.setupScan.status = "ready";
      state.setupScan.error = "";
      if (next) next = Object.assign({}, next, { scan: scanRes });
    } else if (scanRes && scanRes.error) {
      state.setupScan.error = String(scanRes.error);
      state.setupScan.status = "failed";
    }
    const invalidatedDuringFetch = ob.status === "idle";
    const needsRefetch = invalidatedDuringFetch || ob.refetchQueued;
    ob.fetching = false;
    ob.fetchPromise = null;
    if (needsRefetch && !next) {
      return loadOnboarding({ force: true });
    }
    ob.fetchedAt = Date.now();
    const sig = onboardingSig(next);
    const changed = ob.status !== (next ? "ready" : "failed") || sig !== ob.sig;
    ob.data = next;
    ob.sig = sig;
    ob.status = next ? "ready" : "failed";
    const stillEmpty = !state.report || !getNormalizedProviders(state.report).length;
    if (changed && stillEmpty) rebuildOnboarding();
    if (needsRefetch) {
      return loadOnboarding({ force: true });
    }
  })();
  ob.fetchPromise = run;
  return run;
}

function renderOnboarding() {
  const ob = state.onboarding;
  const age = Date.now() - ob.fetchedAt;
  const formTyping = onboardingFormInputFocused();
  if (ob.status === "idle") {
    ob.status = "loading";
    loadOnboarding({ force: true });
  } else if (ob.status === "ready" && !ob.expanded && !ob.busy && !ob.connectAllBusy && !ob.connectingSource && !ob.planBusyKey && !formTyping && age > ONBOARD_STALE_MS) {
    loadOnboarding();
  } else if (ob.status === "failed" && !formTyping && age > ONBOARD_RETRY_MS) {
    loadOnboarding();
  }
  const mounted = !!document.querySelector("#providerList .ob, #providerList .empty-state");
  if (mounted && ob.status === "loading" && ob.data) return;
  if (mounted && (ob.expanded || ob.busy || ob.connectAllBusy || ob.connectingSource || ob.planBusyKey)) return;
  if (mounted && ob.renderedStatus === ob.status && ob.renderedSig === ob.sig) return;
  if (mounted && formTyping) {
    ob.pendingRebuild = true;
    return;
  }
  rebuildOnboarding();
}

const OB_CHEVRON = '<span class="chevron" aria-hidden="true"><svg width="12.5" height="12.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="m9 18 6-6-6-6"/></svg></span>';

function onboardingFallbackHtml() {
  return `
    <div class="empty-state">
      <div>No AI providers connected yet.</div>
      <button class="btn-secondary" type="button" onclick="openSettings('sources')">Connect a source</button>
    </div>`;
}

function eligibleDetectedProfilesFor(t) {
  if (!t || !Array.isArray(t.detectedProfiles)) return [];
  return t.detectedProfiles.filter(p => p && !p.sameAccountAs && (p.candidateId || p.folder));
}

function onboardingToolRowHtml(t) {
  const ob = state.onboarding;
  const st = t.active ? ["Tracking", "ok"] : t.detected ? ["Detected", "accent"] : ["Not found", ""];
  const fallback = t.active
    ? "Usage is being recorded"
    : t.detected
      ? (t.manualOnly ? "Found on this PC — import manually in Settings" : "Installed on this computer")
      : "Not found on this computer";
  const eligibleProfiles = eligibleDetectedProfilesFor(t);
  const profilesCount = eligibleProfiles.length;
  const detailText = (t.detail || fallback) + (profilesCount > 0 ? ` · +${profilesCount} ${profilesCount === 1 ? "profile" : "profiles"} detected` : "");
  const canConnectDefault = !!t.canConnect && apiHas("connect_source");
  const canConnectProfiles = !t.canConnect && !t.manualOnly && profilesCount > 0 && apiHas("add_profile");
  const canQuickConnect = canConnectDefault || canConnectProfiles;
  const connectingThis = ob.connectingSource === t.source;
  const btnLabel = connectingThis
    ? "Connecting…"
    : (canConnectProfiles && t.active
      ? (profilesCount === 1 ? "Add profile" : `Add ${profilesCount} profiles`)
      : "Connect");
  return `
    <div class="ob-item">
      <div class="ob-row ${t.detected || t.active ? "" : "is-missing"}">
        ${logoHtml(t.brand || t.source, "source-logo")}
        <div class="source-info">
          <div class="source-name">${esc(t.name || t.source)}</div>
          <div class="source-meta">${esc(detailText)}</div>
        </div>
        <div class="ob-row-right">
          <span class="state-badge ${st[1]}">${st[0]}</span>
          ${canQuickConnect ? `<button class="btn-secondary ob-quick-connect" type="button" data-ob-connect-source="${esc(t.source)}" ${ob.connectAllBusy || ob.connectingSource ? "disabled" : ""}>${btnLabel}</button>` : ""}
        </div>
      </div>
    </div>`;
}

function onboardingPlanCardsHtml(scan) {
  const ob = state.onboarding;
  const rawSuggestions = scan && scan.plans && Array.isArray(scan.plans.suggestions) ? scan.plans.suggestions : [];
  if (!rawSuggestions.length) return "";
  const dismissed = new Set(typeof getDismissedPlans === "function" ? getDismissedPlans() : []);
  const suggestions = rawSuggestions.filter(item => item && !dismissed.has(String(item.lane || item.tool_key || "")));
  if (!suggestions.length) return "";
  const cards = suggestions.map(sug => {
    const laneKey = String(sug.lane || sug.tool_key || "");
    const defaultAmt = Number(sug.amount_usd || 0);
    const draftVal = Object.hasOwn(ob.planDrafts, laneKey)
      ? ob.planDrafts[laneKey]
      : (defaultAmt > 0 ? String(defaultAmt) : "");
    const planErr = Object.hasOwn(ob.planErrors, laneKey) ? ob.planErrors[laneKey] : "";
    const cadence = String(sug.cadence || "monthly");
    const cadenceShort = cadence === "monthly" ? "mo" : cadence;
    const busy = ob.planBusyKey === laneKey;
    return `
      <div class="ob-plan-card" data-ob-plan-lane="${esc(laneKey)}">
        <div class="ob-plan-head">
          ${logoHtml(sug.tool_key || laneKey, "source-logo")}
          <div class="source-info">
            <div class="source-name">${esc(sug.name || laneKey)}</div>
            ${sug.basis ? `<div class="source-meta">${esc(sug.basis)}</div>` : ""}
          </div>
        </div>
        <div class="ob-plan-controls">
          <label class="ob-plan-price-wrap">
            <span>$</span>
            <input class="text-input ob-plan-price-input" type="number" min="0.01" max="1000000" step="0.01"
              aria-label="${esc(sug.name || laneKey)} monthly price in USD"
              data-ob-plan-price="${esc(laneKey)}" value="${esc(draftVal)}" ${busy ? "disabled" : ""}/>
            <span class="ob-plan-cadence">/${esc(cadenceShort)}</span>
          </label>
          <div class="ob-plan-btns">
            <button class="btn-primary" type="button" data-ob-plan-confirm="${esc(laneKey)}" ${busy ? "disabled" : ""}>${busy ? "Saving…" : "Confirm plan"}</button>
            <button class="btn-ghost" type="button" data-ob-plan-dismiss="${esc(laneKey)}" ${busy ? "disabled" : ""}>Dismiss</button>
          </div>
        </div>
        <div class="ob-error ob-plan-error" data-ob-plan-err="${esc(laneKey)}" role="alert"${planErr ? "" : " hidden"}>${esc(planErr)}</div>
      </div>`;
  }).join("");
  return `
    <div class="ob-group" id="obPlansGroup">
      <div class="ob-label"><span>Confirm detected plans</span><span class="ob-count">${suggestions.length} suggested</span></div>
      <div class="ob-plan-list">${cards}</div>
    </div>`;
}

function onboardingHtml() {
  const ob = state.onboarding;
  const hero = `
    <div class="ob-hero">
      <span class="ob-mark" aria-hidden="true">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.6-3.6"/></svg>
      </span>
      <div class="ob-title">Let&#8217;s find your AI usage</div>
      <div class="ob-lede">BURNRATE reads usage from the AI tools on this computer, and can follow API balances too.</div>
    </div>`;
  if (!ob.data) {
    return `<div class="ob">${hero}<div class="ob-loading" role="status">Looking for AI tools on this computer…</div></div>`;
  }
  const d = ob.data;
  const tools = Array.isArray(d.tools) ? d.tools : [];
  const apis = Array.isArray(d.apiSources) ? d.apiSources : [];
  const found = tools.filter(t => t.detected || t.active).length;
  const connectable = tools.filter(t => t.canConnect);
  const profileOnlyConnectable = tools.filter(
    t => !t.canConnect && !t.manualOnly && eligibleDetectedProfilesFor(t).length > 0
  );
  const eligibleProfileCount = tools.reduce(
    (sum, t) => sum + (t && !t.manualOnly ? eligibleDetectedProfilesFor(t).length : 0),
    0
  );
  const connectAllCount = connectable.length + eligibleProfileCount;
  const manualDetected = tools.filter(t => t.manualOnly && t.detected && !t.active && !t.canConnect);
  const scanQuickTools = [...connectable, ...profileOnlyConnectable, ...manualDetected];
  const visibleTools = tools.filter(t => t.headline !== false || t.detected || t.active);
  const moreTools = tools.filter(t => t.headline === false && !t.detected && !t.active);

  const connectAllBar = connectAllCount > 0 && apiHas("connect_all_detected")
    ? `<div class="ob-connect-all-bar">
         <button class="btn-primary" id="obConnectAllBtn" type="button" data-ob-connect-all ${ob.connectAllBusy || ob.connectingSource ? "disabled" : ""}>
           ${ob.connectAllBusy ? "Connecting…" : `Connect all detected (${connectAllCount})`}
         </button>
       </div>`
    : "";

  const toolRows = visibleTools.map(onboardingToolRowHtml).join("");
  const moreToolsHtml = moreTools.length
    ? `<details class="ob-more-tools"${ob.moreOpen ? " open" : ""}>
         <summary data-ob-more-summary="1">More supported tools (${moreTools.length})</summary>
         <div class="ob-list">${moreTools.map(onboardingToolRowHtml).join("")}</div>
       </details>`
    : "";

  const apiRows = apis.map(a => {
    const src = esc(a.source);
    const open = ob.expanded === a.source;
    const draft = ob.draft.source === a.source ? ob.draft.value : "";
    if (a.connected) {
      return `
        <div class="ob-item">
          <div class="ob-row">
            ${logoHtml(a.brand || a.source, "source-logo")}
            <div class="source-info">
              <div class="source-name">${esc(a.name || a.source)}</div>
              <div class="source-meta">API balance</div>
            </div>
            <span class="state-badge ok">Connected</span>
          </div>
        </div>`;
    }
    return `
      <div class="ob-item ${open ? "open" : ""}">
        <button class="ob-row" type="button" data-ob-toggle="${src}" aria-expanded="${open}" aria-controls="obPanel_${src}">
          ${logoHtml(a.brand || a.source, "source-logo")}
          <div class="source-info">
            <div class="source-name">${esc(a.name || a.source)}</div>
            <div class="source-meta">API balance</div>
          </div>
          <span class="ob-cta">${open ? "Cancel" : "Add key"}</span>
          ${OB_CHEVRON}
        </button>
        <form class="ob-panel" id="obPanel_${src}" data-ob-form="${src}" autocomplete="off" novalidate ${open ? "" : "hidden"}>
          <div class="ob-help" id="obHelp_${src}">${esc(a.credentialHelp || "Paste an API or management key")}</div>
          <input class="text-input ob-key" id="obKey_${src}" type="password" autocomplete="new-password" spellcheck="false"
            aria-label="${esc(a.name || a.source)} API key" aria-describedby="obHelp_${src}" placeholder="Paste API key" value="${esc(draft)}"/>
          ${open && ob.error ? `<div class="ob-error" role="alert">${esc(ob.error)}</div>` : ""}
          <div class="ob-actions">
            <button class="btn-primary" type="submit" data-ob-connect="${src}" ${ob.busy ? "disabled" : ""}>${ob.busy ? "Testing…" : "Test &amp; connect"}</button>
          </div>
        </form>
      </div>`;
  }).join("");

  const hub = d.hubConnected
    ? `Hub connected. <button class="ob-link" type="button" data-ob-hub>Manage</button>`
    : `Using BURNRATE on another computer? <button class="ob-link" type="button" data-ob-hub>Sign in to your hub</button>`;

  /* H11 settings */
  const scan = d.scan || (apiHas("get_setup_scan") ? state.setupScan.data : null);
  const plansHtml = onboardingPlanCardsHtml(scan);
  if (scan && scan.ok) {
    const ss = state.setupScan;
    const scanBusy = !!ss.scanning || !!ss.pollTimer;
    const statusText = ss.error || ss.progressText || "";
    const statusCls = ss.error ? "err" : "";
    /* <!-- H5 --> */
    const hubAccountCard = `
      <div class="h11-ob-account h5-ob-account">
        ${h5HubAccountHtml("onboarding")}
      </div>`;
    /* <!-- /H5 --> */
    const obFootActions = `
      <div class="h11-ob-actions">
        <button class="btn-ghost" type="button" data-ob-defer ${ss.deferBusy ? "disabled" : ""}>${ss.deferBusy ? "Saving…" : "Set up later"}</button>
        <button class="btn-primary" type="button" data-ob-complete ${ss.completeBusy ? "disabled" : ""}>${ss.completeBusy ? "Finishing…" : "Complete setup"}</button>
      </div>`;
    return `
      <div class="ob">
        ${hero}
        <div class="ob-group">
          <div class="ob-label">
            <span>What we found</span>
            ${apiHas("run_setup_scan") ? `<button class="btn-secondary" type="button" data-ob-scan ${scanBusy ? "disabled" : ""}>${scanBusy ? "Scanning…" : "Recheck"}</button>` : `<span class="ob-count">${found} detected</span>`}
          </div>
          ${statusText ? `<div class="h11-status-line ${statusCls}" id="obScanStatus" role="status">${esc(statusText)}</div>` : ""}
          ${connectAllBar}
          ${scanQuickTools.length > 0 ? `<div class="ob-list">${scanQuickTools.map(onboardingToolRowHtml).join("")}</div>` : ""}
          ${h11ScanBodyHtml(scan, "ob")}
          ${moreToolsHtml}
        </div>
        ${plansHtml}
        ${apis.length ? `
          <div class="ob-group">
            <div class="ob-label"><span>Add an API balance</span></div>
            <div class="ob-list">${apiRows}</div>
          </div>` : ""}
        ${hubAccountCard}
        ${obFootActions}
      </div>`;
  }

  return `
    <div class="ob">
      ${hero}
      ${tools.length ? `
        <div class="ob-group">
          <div class="ob-label"><span>Found on this computer</span><span class="ob-count">${found} detected</span></div>
          ${connectAllBar}
          <div class="ob-list">${toolRows}</div>
          ${moreToolsHtml}
        </div>` : ""}
      ${plansHtml}
      ${apis.length ? `
        <div class="ob-group">
          <div class="ob-label"><span>Add an API balance</span></div>
          <div class="ob-list">${apiRows}</div>
        </div>` : ""}
      <div class="ob-foot">${hub}</div>
    </div>`;
}

function rebuildOnboarding(opts = {}) {
  const ob = state.onboarding;
  const list = document.getElementById("providerList");
  if (!list) return;
  const force = !!(opts && opts.force);
  if (!force && onboardingFormInputFocused()) {
    ob.pendingRebuild = true;
    return;
  }
  ob.pendingRebuild = false;
  const existingMore = list.querySelector(".ob-more-tools");
  if (existingMore) ob.moreOpen = !!existingMore.open;
  const active = document.activeElement;
  let refocus = null;
  let activeSelStart = null;
  let activeSelEnd = null;
  if (list.contains(active)) {
    if (active.dataset.obToggle) refocus = `[data-ob-toggle="${CSS.escape(active.dataset.obToggle)}"]`;
    else if (active.dataset.obConnect) refocus = `[data-ob-connect="${CSS.escape(active.dataset.obConnect)}"]`;
    else if (active.dataset.obConnectSource) refocus = `[data-ob-connect-source="${CSS.escape(active.dataset.obConnectSource)}"]`;
    else if (active.dataset.obConnectAll !== undefined) refocus = "[data-ob-connect-all]";
    else if (active.dataset.obMoreSummary !== undefined) refocus = '[data-ob-more-summary="1"]';
    else if (active.dataset.obPlanPrice) refocus = `[data-ob-plan-price="${CSS.escape(active.dataset.obPlanPrice)}"]`;
    else if (active.dataset.obPlanConfirm) refocus = `[data-ob-plan-confirm="${CSS.escape(active.dataset.obPlanConfirm)}"]`;
    else if (active.dataset.obPlanDismiss) refocus = `[data-ob-plan-dismiss="${CSS.escape(active.dataset.obPlanDismiss)}"]`;
    else if (active.dataset.consentKey) refocus = `[data-consent-key="${CSS.escape(active.dataset.consentKey)}"]`;
    else if (active.dataset.obScan !== undefined) refocus = "[data-ob-scan]";
    else if (active.dataset.obComplete !== undefined) refocus = "[data-ob-complete]";
    else if (active.dataset.obDefer !== undefined) refocus = "[data-ob-defer]";
    else if (active.dataset.obHub !== undefined) refocus = "[data-ob-hub]";
    else if (active.id) refocus = "#" + CSS.escape(active.id);
    try {
      if (typeof active.selectionStart === "number" && typeof active.selectionEnd === "number") {
        activeSelStart = active.selectionStart;
        activeSelEnd = active.selectionEnd;
      }
    } catch (err) {}
  }
  const clearAccountInputs = !!(opts && opts.clearAccountInputs);
  const savedAccountInputs = new Map();
  if (!clearAccountInputs) {
    for (const id of OB_UNDRAFTED_INPUT_IDS) {
      const el = list.querySelector("#" + CSS.escape(id));
      if (!el) continue;
      const type = String(el.type || "").toLowerCase();
      if (type === "checkbox" || type === "radio") {
        if (el.dataset.obDirty === "1" || el.checked !== !!el.defaultChecked) {
          savedAccountInputs.set(id, {
            isCheck: true,
            checked: !!el.checked,
            dirty: el.dataset.obDirty === "1" || el.checked !== !!el.defaultChecked,
          });
        }
      } else {
        const val = String(el.value || "");
        if (el.dataset.obDirty === "1" || val !== String(el.defaultValue || "")) {
          savedAccountInputs.set(id, {
            isCheck: false,
            value: val,
            dirty: el.dataset.obDirty === "1" || val.trim() !== "",
          });
        }
      }
    }
  }
  const typing = list.querySelector(".ob-key");
  if (typing && ob.expanded && typing.id === "obKey_" + ob.expanded) ob.draft = { source: ob.expanded, value: typing.value };
  if (ob.status !== "ready" && ob.status !== "failed" && !ob.data && !ob.fetching && list.querySelector(".h5-ob-account")) {
    return;
  }
  list.innerHTML = ob.status === "failed" ? onboardingFallbackHtml() : onboardingHtml();
  if (savedAccountInputs.size > 0) {
    for (const [id, snap] of savedAccountInputs.entries()) {
      const nextEl = list.querySelector("#" + CSS.escape(id));
      if (!nextEl) continue;
      if (snap.isCheck) {
        nextEl.checked = snap.checked;
      } else {
        nextEl.value = snap.value;
      }
      if (snap.dirty) nextEl.dataset.obDirty = "1";
    }
  }
  ob.renderedSig = ob.sig;
  ob.renderedStatus = ob.status;
  const obAcct = list.querySelector(".h5-ob-account");
  if (obAcct && typeof h5SyncSegThumbs === "function") h5SyncSegThumbs(obAcct, false);
  const nextMore = list.querySelector(".ob-more-tools");
  if (nextMore) {
    nextMore.addEventListener("toggle", () => {
      ob.moreOpen = !!nextMore.open;
    });
  }
  if (refocus) {
    const el = list.querySelector(refocus);
    if (el && !el.disabled) {
      el.focus();
      if (el.classList.contains("ob-key")) {
        el.setSelectionRange(el.value.length, el.value.length);
      } else if (activeSelStart !== null && activeSelEnd !== null) {
        try { el.setSelectionRange(activeSelStart, activeSelEnd); } catch (err) {}
      }
    }
  }
}

function toggleOnboardingSource(source) {
  const ob = state.onboarding;
  ob.expanded = ob.expanded === source ? null : source;
  ob.error = "";
  ob.draft = { source: "", value: "" };
  rebuildOnboarding({ force: true });
  if (ob.expanded) document.getElementById("obKey_" + ob.expanded)?.focus();
  else focusOnboardingToggle(source);
}

function focusOnboardingToggle(source) {
  document.querySelector(`#providerList [data-ob-toggle="${CSS.escape(source)}"]`)?.focus();
}

async function connectOnboardingSource(source) {
  const ob = state.onboarding;
  if (ob.busy || !ob.data) return;
  const input = document.getElementById("obKey_" + source);
  const key = input ? input.value.trim() : "";
  const entry = (ob.data.apiSources || []).find(a => a.source === source) || {};
  if (!key) {
    ob.error = "Paste your key first.";
    rebuildOnboarding({ force: true });
    document.getElementById("obKey_" + source)?.focus();
    return;
  }
  ob.busy = true;
  ob.error = "";
  ob.draft = { source, value: key };
  rebuildOnboarding({ force: true });
  let res = null;
  try {
    res = await window.pywebview.api.connect_source(source, true, key, entry.revision ?? 0);
  } catch (err) {
    res = { ok: false, error: "Could not reach BURNRATE to test that key." };
  }
  ob.busy = false;
  if (res && res.ok) {
    ob.expanded = null;
    ob.error = "";
    ob.draft = { source: "", value: "" };
    ob.status = "idle";
    showToast(`${entry.name || "Source"} connected`);
    announce(`${entry.name || "Source"} connected`);
    await loadUsage(true, false);
    if (!state.report || !getNormalizedProviders(state.report).length) {
      if (ob.fetching || ob.status !== "ready") await loadOnboarding();
      if ((!state.report || !getNormalizedProviders(state.report).length) && (ob.status === "ready" || ob.status === "failed")) {
        rebuildOnboarding({ force: true });
      }
    }
  } else {
    ob.error = (res && res.error) || "That key was not accepted.";
    rebuildOnboarding({ force: true });
    const field = document.getElementById("obKey_" + source);
    if (field) field.focus();
  }
}

async function connectAllDetectedTools() {
  const ob = state.onboarding;
  if (ob.connectAllBusy || ob.connectingSource || !apiHas("connect_all_detected")) return;
  ob.connectAllBusy = true;
  rebuildOnboarding({ force: true });
  let res = null;
  try {
    try {
      res = await window.pywebview.api.connect_all_detected();
    } catch (err) {
      res = { ok: false, error: "Could not connect detected tools." };
    }
    if (res && res.ok) {
      const connected = Array.isArray(res.connected) ? res.connected : [];
      const failed = Array.isArray(res.failed) ? res.failed : [];
      let msg = "";
      if (connected.length > 0 && failed.length > 0) {
        msg = `Connected ${connected.length} ${connected.length === 1 ? "tool" : "tools"}; ${failed.length} failed`;
      } else if (connected.length > 0) {
        msg = `Connected ${connected.length} detected ${connected.length === 1 ? "tool" : "tools"}`;
      } else if (failed.length > 0) {
        msg = `Could not connect ${failed.length} ${failed.length === 1 ? "tool" : "tools"}`;
      } else {
        msg = "All detected tools are already connected";
      }
      showToast(msg);
      announce(msg);
      ob.status = "idle";
      await loadOnboarding();
      if (connected.length > 0) await loadUsage(true, false);
    } else {
      const firstFailedErr = res && Array.isArray(res.failed) && res.failed[0] && res.failed[0].error;
      showToast((res && res.error) || firstFailedErr || "Could not connect detected tools");
    }
  } finally {
    ob.connectAllBusy = false;
    if ((!state.report || !getNormalizedProviders(state.report).length) && (ob.status === "ready" || ob.status === "failed")) {
      rebuildOnboarding({ force: true });
    }
  }
}

async function connectDetectedLocalTool(source) {
  const ob = state.onboarding;
  if (!source || ob.connectAllBusy || ob.connectingSource) return;
  const entry = ((ob.data && ob.data.tools) || []).find(t => t.source === source) || {};
  const eligibleProfiles = eligibleDetectedProfilesFor(entry);
  const useProfiles = !entry.canConnect && !entry.manualOnly && eligibleProfiles.length > 0;
  if (useProfiles) {
    if (!apiHas("add_profile")) return;
  } else if (!entry.canConnect || !apiHas("connect_source")) {
    return;
  }
  ob.connectingSource = source;
  rebuildOnboarding({ force: true });
  try {
    if (useProfiles) {
      let addedCount = 0;
      let failedCount = 0;
      let firstErr = "";
      for (const prof of eligibleProfiles) {
        const candId = String(prof.candidateId || "").trim();
        const candFolder = String(prof.folder || prof.location || "").trim();
        const candName = String(prof.name || "").trim();
        let pres = null;
        try {
          pres = await window.pywebview.api.add_profile(source, candId, candFolder, candName);
        } catch (err) {
          pres = { ok: false, error: "Could not add profile." };
        }
        if (pres && pres.ok) {
          addedCount += 1;
        } else {
          failedCount += 1;
          if (!firstErr) firstErr = (pres && pres.error) || "Could not add profile.";
        }
      }
      if (addedCount > 0) {
        const label = entry.name || source;
        const msg = failedCount > 0
          ? `Connected ${addedCount} ${label} ${addedCount === 1 ? "profile" : "profiles"}; ${failedCount} failed`
          : (addedCount === 1 ? `${label} connected` : `Connected ${addedCount} ${label} profiles`);
        showToast(msg);
        announce(msg);
        ob.status = "idle";
        await loadOnboarding();
        await loadUsage(true, false);
      } else {
        showToast(firstErr || "Could not connect tool");
      }
      return;
    }
    let res = null;
    try {
      res = await window.pywebview.api.connect_source(
        source,
        false,
        entry.location || "",
        Number(entry.revision || 0),
        "default"
      );
    } catch (err) {
      res = { ok: false, error: "Could not connect tool." };
    }
    if (res && res.ok) {
      const msg = `${entry.name || source} connected`;
      showToast(msg);
      announce(msg);
      ob.status = "idle";
      await loadOnboarding();
      await loadUsage(true, false);
    } else {
      showToast((res && res.error) || "Could not connect tool");
    }
  } finally {
    ob.connectingSource = "";
    if ((!state.report || !getNormalizedProviders(state.report).length) && (ob.status === "ready" || ob.status === "failed")) {
      rebuildOnboarding({ force: true });
    }
  }
}

async function confirmOnboardingPlan(laneKey) {
  const ob = state.onboarding;
  if (!laneKey || ob.planBusyKey) return;
  if (!apiHas("confirm_suggested_plan")) {
    showToast("Plan saving unavailable");
    return;
  }
  const scan = (ob.data && ob.data.scan) || state.setupScan.data;
  const suggestions = (scan && scan.plans && Array.isArray(scan.plans.suggestions)) ? scan.plans.suggestions : [];
  const sug = suggestions.find(item => item && String(item.lane || item.tool_key || "") === laneKey);
  if (!sug) return;
  const input = document.querySelector(`#providerList [data-ob-plan-price="${CSS.escape(laneKey)}"]`);
  const errEl = document.querySelector(`#providerList [data-ob-plan-err="${CSS.escape(laneKey)}"]`);
  const check = validatePlanPriceInput(input, Object.hasOwn(ob.planDrafts, laneKey) ? ob.planDrafts[laneKey] : "");
  if (!check.ok) {
    ob.planErrors[laneKey] = check.error;
    if (errEl) {
      errEl.textContent = check.error;
      errEl.hidden = false;
    }
    showToast(check.error);
    if (input) input.focus();
    return;
  }
  delete ob.planErrors[laneKey];
  if (errEl) {
    errEl.textContent = "";
    errEl.hidden = true;
  }
  ob.planBusyKey = laneKey;
  rebuildOnboarding({ force: true });
  let res = null;
  try {
    try {
      res = await window.pywebview.api.confirm_suggested_plan(Object.assign({}, sug, { amount_usd: check.value }));
    } catch (err) {
      res = { ok: false, error: "Could not save plan." };
    }
    if (res && res.ok) {
      delete ob.planDrafts[laneKey];
      showToast(`Added ${sug.name || "plan"}`);
      announce(`Added ${sug.name || "plan"}`);
      state.lastPlanCheckAt = 0;
      if (typeof h11RefreshSetupScan === "function") await h11RefreshSetupScan(true);
      if (typeof checkSuggestedPlan === "function") await checkSuggestedPlan(true);
      await loadUsage(true, false);
    } else {
      const errMsg = (res && res.error) || "Could not save plan";
      ob.planErrors[laneKey] = errMsg;
      showToast(errMsg);
    }
  } finally {
    ob.planBusyKey = "";
    if ((!state.report || !getNormalizedProviders(state.report).length) && (ob.status === "ready" || ob.status === "failed")) {
      rebuildOnboarding({ force: true });
    }
  }
}

function dismissOnboardingPlan(laneKey) {
  if (!laneKey) return;
  const existing = typeof getDismissedPlans === "function" ? getDismissedPlans() : [];
  const next = [...new Set([...existing, laneKey])];
  try { localStorage.setItem("burnrate:hud-dismissed-plans", JSON.stringify(next)); } catch (err) {}
  delete state.onboarding.planDrafts[laneKey];
  delete state.onboarding.planErrors[laneKey];
  const qp = document.getElementById("hudQuickPlan");
  if (qp && qp.dataset.planKey === laneKey) {
    qp.hidden = true;
    qp.innerHTML = "";
    delete qp.dataset.planKey;
  }
  state.lastPlanCheckAt = 0;
  if (typeof checkSuggestedPlan === "function") checkSuggestedPlan(true);
  rebuildOnboarding({ force: true });
}

function bindOnboarding() {
  const list = document.getElementById("providerList");
  let pointerClearTimer = null;
  const releasePointerBeforeAction = () => {
    if (pointerClearTimer !== null) {
      clearTimeout(pointerClearTimer);
      pointerClearTimer = null;
    }
    state.onboarding.pointerInAccount = false;
  };
  list.addEventListener("click", (e) => {
    const toggle = e.target.closest("[data-ob-toggle]");
    if (toggle) { releasePointerBeforeAction(); toggleOnboardingSource(toggle.dataset.obToggle); return; }
    if (e.target.closest("[data-ob-connect-all]")) { releasePointerBeforeAction(); connectAllDetectedTools(); return; }
    const quickConnect = e.target.closest("[data-ob-connect-source]");
    if (quickConnect) { releasePointerBeforeAction(); connectDetectedLocalTool(quickConnect.dataset.obConnectSource); return; }
    const planConfirm = e.target.closest("[data-ob-plan-confirm]");
    if (planConfirm) { releasePointerBeforeAction(); confirmOnboardingPlan(planConfirm.dataset.obPlanConfirm); return; }
    const planDismiss = e.target.closest("[data-ob-plan-dismiss]");
    if (planDismiss) { releasePointerBeforeAction(); dismissOnboardingPlan(planDismiss.dataset.obPlanDismiss); return; }
    if (e.target.closest("[data-ob-scan]")) { releasePointerBeforeAction(); h11RunSetupScan(); return; }
    if (e.target.closest("[data-ob-complete]")) { releasePointerBeforeAction(); h11CompleteOnboarding(); return; }
    if (e.target.closest("[data-ob-defer]")) { releasePointerBeforeAction(); h11DeferOnboarding(); return; }
    if (e.target.closest("[data-ob-hub]")) openSettings("computers");
  });
  const markAccountFieldDirty = (target) => {
    const field = target && target.closest ? target.closest("input, textarea") : null;
    if (!field || !onboardingAccountFormContainer(field)) return;
    const type = String(field.type || "").toLowerCase();
    const dirty = (type === "checkbox" || type === "radio")
      ? field.checked !== !!field.defaultChecked
      : String(field.value || "").trim() !== "";
    if (dirty) field.dataset.obDirty = "1";
    else delete field.dataset.obDirty;
  };
  const flushPendingRebuildIfSafe = () => {
    if (!state.onboarding.pendingRebuild) return;
    if (onboardingAccountFormActive()) return;
    const stillEmpty = !state.report || !getNormalizedProviders(state.report).length;
    if (stillEmpty) rebuildOnboarding();
    else state.onboarding.pendingRebuild = false;
  };
  const markPointerInOnboarding = (e) => {
    if (e && typeof e.button === "number" && e.button !== 0) return;
    const target = e && e.target;
    const onboardingMounted = !!list.querySelector(".ob, .ob-wrap, .empty-state, " + OB_ACCOUNT_CONTAINER_SEL);
    if (!onboardingMounted) return;
    if (
      onboardingAccountFormContainer(target)
      || (target && typeof target.closest === "function" && target.closest(".ob, .ob-wrap, .empty-state"))
      || (target && list.contains(target))
    ) {
      if (pointerClearTimer !== null) {
        clearTimeout(pointerClearTimer);
        pointerClearTimer = null;
      }
      state.onboarding.pointerInAccount = true;
    }
  };
  const clearPointerInOnboarding = () => {
    if (!state.onboarding.pointerInAccount) return;
    if (pointerClearTimer !== null) {
      clearTimeout(pointerClearTimer);
      pointerClearTimer = null;
    }
    pointerClearTimer = setTimeout(() => {
      pointerClearTimer = null;
      state.onboarding.pointerInAccount = false;
      flushPendingRebuildIfSafe();
    }, 0);
  };
  list.addEventListener("pointerdown", markPointerInOnboarding, true);
  list.addEventListener("mousedown", markPointerInOnboarding, true);
  window.addEventListener("pointerup", clearPointerInOnboarding, true);
  window.addEventListener("mouseup", clearPointerInOnboarding, true);
  window.addEventListener("pointercancel", clearPointerInOnboarding, true);
  window.addEventListener("contextmenu", clearPointerInOnboarding, true);
  window.addEventListener("dragend", clearPointerInOnboarding, true);
  window.addEventListener("blur", clearPointerInOnboarding);
  list.addEventListener("input", (e) => {
    markAccountFieldDirty(e.target);
    const priceInput = e.target.closest("[data-ob-plan-price]");
    if (priceInput) {
      const laneKey = priceInput.dataset.obPlanPrice;
      state.onboarding.planDrafts[laneKey] = priceInput.value;
      delete state.onboarding.planErrors[laneKey];
      const errEl = list.querySelector(`[data-ob-plan-err="${CSS.escape(laneKey)}"]`);
      if (errEl) {
        errEl.textContent = "";
        errEl.hidden = true;
      }
    }
  });
  list.addEventListener("change", (e) => {
    markAccountFieldDirty(e.target);
  });
  list.addEventListener("reset", (e) => {
    const container = onboardingAccountFormContainer(e.target);
    if (!container) return;
    container.querySelectorAll("input, textarea").forEach((el) => {
      delete el.dataset.obDirty;
    });
  });
  list.addEventListener("focusout", (e) => {
    if (!state.onboarding.pendingRebuild) return;
    if (e.relatedTarget && onboardingAccountFormContainer(e.relatedTarget)) return;
    if (state.onboarding.pointerInAccount) return;
    setTimeout(() => {
      flushPendingRebuildIfSafe();
    }, 0);
  });
  list.addEventListener("submit", (e) => {
    const form = e.target.closest("[data-ob-form]");
    if (!form) return;
    e.preventDefault();
    releasePointerBeforeAction();
    connectOnboardingSource(form.dataset.obForm);
  });
}
