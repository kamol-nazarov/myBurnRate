/* View-only controls. No bridge traffic for filtering, inspecting an amount or changing chart units. */
function reportToolName() {
  return state.h9KnownTools.find(t => t.key === state.tool)?.name ||
    state.report?.tools?.find(t => t.key === state.tool)?.name || state.tool;
}

function updateToolReset() {
  const control = document.getElementById("heroToolReset");
  const active = state.tool && state.tool !== "all";
  control.hidden = !active;
  if (!active) return;
  const name = reportToolName();
  const label = control.querySelector("span");
  if (label && label.textContent !== name) label.textContent = name;
  control.title = "Clear " + name + " filter";
  control.setAttribute("aria-label", control.title);
}

function filteredProviders() {
  return state.providerFilter !== "all" || (!!state.tool && state.tool !== "all");
}

function applyProviderView() {
  const list = document.getElementById("providerList");
  const group = document.getElementById("providerFilters");
  const empty = document.getElementById("providerEmpty");
  const items = list.querySelectorAll(".provider-item");
  const counts = { all: 0, attention: 0, active: 0 };
  const filter = state.providerFilter;
  for (const item of items) {
    const inScope = h9MatchToolKey(item.dataset.key, state.tool);
    const attention = Object.hasOwn(LIMIT_TAGS, item.dataset.level);
    const active = item.dataset.active === "true";
    if (inScope) {
      counts.all++;
      if (attention) counts.attention++;
      if (active) counts.active++;
    }
    const hide = !inScope || (filter === "attention" && !attention) || (filter === "active" && !active);
    if (item.hidden !== hide) item.hidden = hide;
    const row = item.querySelector(".provider-row");
    if (filteredProviders()) row?.removeAttribute("aria-keyshortcuts");
    else if (row && !row.hasAttribute("aria-keyshortcuts")) row.setAttribute("aria-keyshortcuts", "Alt+ArrowUp Alt+ArrowDown");
  }
  list.classList.toggle("is-filtered", filteredProviders());
  const caption = document.getElementById("providersSub");
  const shown = counts[filter];
  const order = list.classList.contains("is-custom-order") ? "your order" : "most urgent first";
  const text = filteredProviders() ? shown + " of " + items.length + " shown" :
    counts.all + (counts.all === 1 ? " provider" : " providers") + " · " + order;
  if (caption.textContent !== text) caption.textContent = text;
  group.hidden = filter === "all" && (counts.all < 3 || !counts.attention && !counts.active);
  for (const button of group.querySelectorAll("button")) {
    const key = button.dataset.providerFilter;
    const counter = document.getElementById(key + "Count");
    if (counter.textContent !== String(counts[key])) counter.textContent = String(counts[key]);
    button.setAttribute("aria-pressed", String(filter === key));
    button.disabled = !counts[key] && filter !== key;
  }
  empty.hidden = !items.length || counts[filter] > 0;
  if (!empty.hidden) {
    empty.querySelector("span").textContent = filter === "attention" ? "No quotas are at risk." :
      filter === "active" ? "No providers are in use." : "No matching providers.";
  }
  const waiting = list.querySelector(".limits-empty");
  if (waiting) waiting.hidden = filteredProviders();
  const footer = document.getElementById("footerStatus");
  if (items.length) footer.hidden = !counts[filter];
  return counts[filter];
}

document.getElementById("providerFilters").addEventListener("click", e => {
  const key = e.target.closest("[data-provider-filter]")?.dataset.providerFilter;
  if (!key || key === state.providerFilter) return;
  state.providerFilter = key;
  const count = applyProviderView();
  announce(count + (count === 1 ? " provider shown" : " providers shown"));
});
document.getElementById("resetProviders").addEventListener("click", () => {
  state.providerFilter = "all";
  if (state.tool !== "all") setH9Tool("all");
  applyProviderView();
  document.querySelector("#providerList .provider-item:not([hidden]) .provider-row")?.focus({ preventScroll: true });
});
document.getElementById("heroToolReset").addEventListener("click", () => {
  setH9Tool("all");
  document.querySelector("#h9ToolBar [aria-checked=true]:not([hidden])")?.focus({ preventScroll: true });
  if (h9ActiveTab() !== "spend") document.getElementById("scopeBtn").focus({ preventScroll: true });
  announce("Showing all tools");
});

/* Keep the disclosure tied to the same report as the amount. In particular,
   Today's total is not the rolling 24-hour analysis or the local 7-day audit. */
function updatePriceDisclosure(partial, hasValue) {
  const button = document.getElementById("subtotalPill");
  const panel = document.getElementById("pricingExplanation");
  const scope = h9ScopeKey();
  if (!partial || panel.dataset.scope !== scope) closePriceDisclosure(false);
  button.hidden = !partial;
  button.style.display = partial ? "" : "none";
  if (!partial) return;
  const label = button.querySelector("span");
  const text = hasValue ? "Subtotal" : "Why unpriced?";
  if (label && label.textContent !== text) label.textContent = text;
  button.title = hasValue ? "Why is this a subtotal?" : "Why is there no price?";
  if (!panel.hidden) paintPriceDisclosure();
}

function closePriceDisclosure(restore) {
  const panel = document.getElementById("pricingExplanation");
  if (panel.hidden) return;
  const button = document.getElementById("subtotalPill");
  panel.hidden = true;
  button.setAttribute("aria-expanded", "false");
  if (restore) button.focus({ preventScroll: true });
}

function paintPriceDisclosure() {
  const summary = filteredHeroSummary();
  const report = state.report;
  if (!report) return;
  const totals = summary?.totals;
  const selected = state.tool !== "all" || isMoreWindowActive();
  if (selected && !totals) return;
  const rows = [];
  let events = null;
  let tokens = null;
  if (totals) {
    tokens = h9Finite(totals.unpricedTokens);
    const gaps = Array.isArray(totals.unpricedModels) ? totals.unpricedModels : [];
    if (gaps.length && gaps.every(m => h9Finite(m?.records) != null)) {
      events = gaps.reduce((n, m) => n + Number(m.records), 0);
    }
    for (const model of gaps) {
      const name = model?.name || model?.modelKey || (typeof model === "string" ? model : "");
      if (name) rows.push([name, h9Finite(model?.records)]);
    }
  } else {
    events = h9Finite(report.total?.unpricedEvents);
    // A partially priced model's complete token count would overstate the gap.
    let measured = 0, counted = 0, allKnown = true;
    for (const tool of report.tools || []) {
      if (tool.organization) continue;
      for (const m of tool.models || []) {
        const n = h9Finite(m.unpricedEvents);
        if (!n && m.complete !== false) continue;
        const name = m.name || m.key || "Unknown model";
        rows.push([[name, tool.name || tool.key].filter(Boolean).join(" · "), n]);
        if (!n || m.pricedEvents !== 0 || n !== m.events || h9Finite(m.tokens) == null) allKnown = false;
        measured += Number(m.tokens || 0);
        counted += n || 0;
      }
    }
    if (allKnown && counted > 0 && counted === events) tokens = measured;
    else if (report.total?.pricedEvents === 0) tokens = h9Finite(report.total.tokens);
  }
  const missing = [events > 0 ? h9Num(events) + (events === 1 ? " event" : " events") : "",
    tokens > 0 ? fmtTokens(tokens) + " tokens" : ""].filter(Boolean);
  const inWindow = document.getElementById("heroTitle").textContent;
  const scope = [inWindow, document.getElementById("scopeLabel").textContent,
    state.tool !== "all" ? reportToolName() : ""].filter(Boolean);
  document.getElementById("pricingScope").textContent = scope.join(" · ");
  document.getElementById("pricingReason").textContent = missing.length ?
    missing.join(" · ") + " without a price" : "Some usage has no price";
  const list = document.getElementById("pricingGaps");
  list.hidden = !rows.length;
  const markup = rows.map(([name,n]) => `<li><span>${esc(name)}</span>${n > 0 ? `<b>${h9Num(n)} ${n === 1 ? "event" : "events"}</b>` : ""}</li>`).join("");
  if (list._markup !== markup) {
    list.innerHTML = markup;
    list._markup = markup;
  }
  const refresh = document.getElementById("heroRefreshPricing");
  refresh.hidden = !apiHas("refresh_pricing") || !!state.demo;
  document.getElementById("reviewCoverage").hidden = !apiHas("get_usage_coverage") || !!state.demo;
  document.getElementById("pricingHelp").textContent =
    "Measured tokens are included. Value only covers usage with a known price. A rate or part of the token breakdown may be missing." +
    (refresh.hidden ? "" : " Refresh pricing rechecks saved rates for all history.");
}

document.getElementById("subtotalPill").addEventListener("click", e => {
  const panel = document.getElementById("pricingExplanation");
  if (!panel.hidden) return closePriceDisclosure(true);
  endScrub();
  panel.dataset.scope = h9ScopeKey();
  paintPriceDisclosure();
  panel.hidden = false;
  e.currentTarget.setAttribute("aria-expanded", "true");
});
document.getElementById("reviewCoverage").addEventListener("click", () => openDiagnostics({ coverage: true }));

/* Match the roles in the tool and chart controls with one tab stop and native activation. */
function bindRadioKeys(group) {
  group.addEventListener("keydown", e => {
    const choices = Array.from(group.querySelectorAll('[role="radio"]'));
    const at = choices.indexOf(e.target);
    if (at === -1 || e.altKey || e.ctrlKey || e.metaKey) return;
    const n = choices.length;
    const next = { ArrowDown: (at + 1) % n, ArrowRight: (at + 1) % n,
      ArrowUp: (at + n - 1) % n, ArrowLeft: (at + n - 1) % n, Home: 0, End: n - 1 }[e.key];
    if (next == null) return;
    e.preventDefault();
    choices[next].click();
    group.querySelector('[role="radio"][aria-checked="true"]')?.focus({ preventScroll: true });
  });
}
bindRadioKeys(document.getElementById("h9ToolBar"));
bindRadioKeys(document.getElementById("h9ChartMode"));

function showAnalysisNotice(status = "") {
  const notice = document.getElementById("analysisNotice");
  const retry = document.getElementById("retryAnalysis");
  const loading = status === "Loading";
  notice.hidden = !status;
  notice.dataset.loading = String(loading);
  retry.hidden = loading || !status;
  document.getElementById("analysisMessage").textContent = loading
    ? "Loading " + (h9ActiveTab() === "plans" ? "plans" : "usage breakdown") + "…"
    : status;
}

function showAnalysisFailure(scope, showErrors, detail) {
  if (!h9NeedsSummary() || state.diagnosticsOpen || state.h9View === "detail") return;
  const available = state.h9SummaryScope === scope && state.h9Summary;
  showAnalysisNotice(available
    ? "Couldn’t update this breakdown. Showing the last reading."
    : "Couldn’t load this breakdown.");
  state.h9Deferred = true;
  if (showErrors && detail) showToast(detail);
}

document.getElementById("retryAnalysis").addEventListener("click", () => {
  const next = document.querySelector("#viewNavBar [aria-current]");
  next?.focus({ preventScroll: true });
  showAnalysisNotice("Loading");
  loadH9Analytics(true);
});

/* Each main view has its own place. Re-selecting the tab jumps to its top.
   Changing the report invalidates an old scroll position. */
const reportPositions = new Map();
function switchReportView(view) {
  const root = document.getElementById("scrollBody");
  const old = h9ActiveTab();
  const inDetail = state.h9View === "detail";
  if (inDetail) closeH9Detail(false);
  const scope = h9ScopeKey();
  reportPositions.set(old, { scope, top: root.scrollTop });
  const saved = reportPositions.get(view);
  setActiveViewTab(view, true);
  if (state.report && view !== "plans") renderChart(false);
  const top = saved?.scope === scope && (old !== view || inDetail) ? saved.top : 0;
  h9JumpScroll(root, top);
  if (view === "limits" && !h9NeedsSummary()) showAnalysisNotice();
}

/* A wider Overview has space for three shortcuts. Read the usage report
   already on screen, so the normal collapsed / narrow view costs no extra I/O. */
function renderUsageLeaders() {
  if (window.innerWidth < 720 || h9ActiveTab() !== "limits") return;
  const card = document.getElementById("usageLeaders");
  const data = state.report;
  const enabled = data && data.scope !== "unavailable" && state.tool === "all" &&
    !isMoreWindowActive() && apiHas("fetch_analytics_summary");
  const rows = enabled ? (data.tools || []).filter(t => !t.organization && t.key && h9Finite(t.tokens) > 0)
    .sort((a, b) => b.tokens - a.tokens).slice(0, 3) : [];
  card.hidden = rows.length < 2;
  if (card.hidden) return;
  const total = h9Finite(data.total?.tokens);
  const list = document.getElementById("leadersList");
  document.getElementById("leadersWindow").textContent = document.getElementById("heroTitle").textContent;
  const markup = rows.map(tool => {
    const share = total > 0 ? Math.min(100, 100 * tool.tokens / total) : null;
    const ratio = share == null ? "" : (share < 1 ? "<1" : Math.round(share)) + "%";
    const name = tool.name || tool.key;
    const label = "Show " + name + " in Spend, " + fmtTokens(tool.tokens) + " tokens" + (ratio ? ", " + ratio : "");
    return `<button class="tool-leader" type="button" data-leader="${esc(tool.key)}" aria-label="${esc(label)}">
      ${logoHtml(tool.key)}
      <span class="leader-name">${esc(name)}</span>
      <span class="leader-count">${fmtTokens(tool.tokens)}</span>
      <span class="leader-share">${esc(ratio)}</span>
      <span class="leader-track"><i style="width:${share || 0}%;background-color:${h9ColorFor(tool.key)}"></i></span>
    </button>`;
  }).join("");
  if (list._markup === markup) return;
  const focusKey = list.contains(document.activeElement) && document.activeElement.dataset.leader;
  list.innerHTML = markup;
  list._markup = markup;
  if (focusKey) {
    const match = Array.from(list.children).find(button => button.dataset.leader === focusKey);
    (match || list.firstElementChild).focus({ preventScroll: true });
  }
}
document.getElementById("leadersList").addEventListener("click", event => {
  const key = event.target.closest("[data-leader]")?.dataset.leader;
  if (!key) return;
  setH9Tool(key);
  switchReportView("spend");
  document.getElementById("heroToolReset").focus({ preventScroll: true });
});

document.getElementById("planPeriods").addEventListener("click", event => {
  const period = event.target.closest("[data-plan-period]")?.dataset.planPeriod;
  if (period) document.querySelector('#periodBar [data-period="' + period + '"]')?.click();
});

function paintPlanSummary(data, hasPlans, canManage, shared) {
  const card = document.getElementById("planSummary");
  const empty = document.getElementById("plansEmpty");
  const accrued = finiteOrNull(data.plans?.accruedUsd);
  const total = data.total;
  const account = state.machine === "all" && data.scope !== "local-fallback";
  const visible = data.scope !== "unavailable" && !!total && (hasPlans || accrued > 0);
  card.hidden = !visible;
  document.querySelectorAll("[data-plan-period]").forEach(button => {
    button.setAttribute("aria-pressed", String(button.dataset.planPeriod === (data.period || state.period)));
  });
  empty.hidden = hasPlans;
  if (!hasPlans) {
    empty.textContent = data.scope === "unavailable" ? "Plan usage is unavailable." :
      canManage ? "Open Manage to review or add subscription prices." : "No plan details available for this selection.";
  }
  if (!visible) return;
  // Plans follow the unfiltered usage report, including when Spend has a custom range.
  const span = data.periodLabel || ({ today: "Today", week: "Last 7 days", month: "This month", all: "All time" })[data.period || state.period];
  const partial = total.complete === false;
  const measured = finiteOrNull(total.valueUsd);
  const multiple = account && accrued > 0 && measured != null ? finiteOrNull(data.plans?.multiple) : null;
  document.getElementById("planRange").textContent = span + " · API value";
  document.getElementById("planValue").textContent = measured != null
    ? fmtMoney(measured) + (partial ? "+" : "") : total.events === 0 ? "$0.00" : "Unpriced";
  document.getElementById("planCost").textContent = account && accrued != null ? fmtMoney(accrued) : "—";
  const note = data.scope === "local-fallback" ? "Reconnect to the hub to compare plan costs." :
    !account ? "Select All computers to compare with plan costs." :
    multiple != null ? fmtMultiple(multiple) + (partial || data.plans.basis === "lower_bound" ? "+" : "") + " the accrued cost." :
    partial ? "Some usage could not be priced." : "No comparable plan cost for this period.";
  document.getElementById("planContext").textContent = note +
    " Includes all tools. API value is an estimate, separate from your bill." +
    (shared ? " Shared usage counts once in the total. The source cannot split it by subscription." : "");
}
