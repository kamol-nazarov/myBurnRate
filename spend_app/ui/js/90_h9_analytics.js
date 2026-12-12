/* H9 analytics */
const H9_WINDOWS = [
  { key: "15m", label: "15m" }, { key: "30m", label: "30m" }, { key: "1h", label: "1h" },
  { key: "3h", label: "3h" }, { key: "6h", label: "6h" }, { key: "12h", label: "12h" },
  { key: "1d", label: "1d" }, { key: "1w", label: "1w" }, { key: "1mo", label: "1mo" },
  { key: "mtd", label: "MTD" }, { key: "ytd", label: "YTD" }, { key: "all", label: "All" }
];
const H9_WINDOW_KEYS = new Set(H9_WINDOWS.map(w => w.key));
/* "today" is not a range to pick: it is the since-midnight block a tool-filtered
   1d summary carries for the Today headline (see filteredHeroSummary). */
const H9_SHORT_WINDOWS = new Set(["15m", "30m", "1h", "3h", "6h", "12h", "1d", "today"]);
/* Ranges that start at a calendar boundary, so they can be minutes old. Every
   other range has a fixed length. */
const H9_CALENDAR_WINDOWS = new Set(["mtd", "ytd", "all", "today"]);
const H9_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const H9_TOOL_VARS = {
  codex: "var(--h9-t-codex)",
  claude: "var(--h9-t-claude)",
  "claude-code": "var(--h9-t-claude)",
  cursor: "var(--h9-t-cursor)",
  opencode: "var(--h9-t-opencode)",
  "opencode-go": "var(--h9-t-opencode)",
  zai: "var(--h9-t-zcode)",
  zcode: "var(--h9-t-zcode)",
  grok: "var(--h9-t-grok)",
  "grok-build": "var(--h9-t-grok)",
  supergrok: "var(--h9-t-grok)",
  xai: "var(--h9-t-grok)",
  openrouter: "var(--h9-t-openrouter)",
  antigravity: "var(--h9-t-antigravity)",
  muse: "var(--h9-t-muse)",
  copilot: "var(--h9-t-copilot)",
  qoder: "var(--h9-t-qoder)",
  minimax: "var(--h9-t-minimax)"
};
const H9_MIX_VARS = {
  cached_input: "var(--h9-mix-cached)",
  fresh_input: "var(--h9-mix-fresh)",
  output: "var(--h9-mix-output)",
  cache_write: "var(--h9-mix-write)"
};
const H9_MIX_LABELS = {
  cached_input: "Cached input",
  fresh_input: "Fresh input",
  output: "Output",
  cache_write: "Cache writes"
};

function h9PeriodForWindow(win) {
  if (win === "1w") return "week";
  if (win === "1mo" || win === "mtd") return "month";
  if (win === "ytd" || win === "all") return "all";
  return "today";
}

function h9WindowForPeriod(period) {
  if (period === "week") return "1w";
  if (period === "month") return "mtd";
  if (period === "all") return "all";
  return "1d";
}

function h9ColorFor(key) {
  const k = String(key || "").toLowerCase();
  if (H9_TOOL_VARS[k]) return H9_TOOL_VARS[k];
  if (k.startsWith("claude-code")) return H9_TOOL_VARS.claude;
  if (k.startsWith("opencode")) return H9_TOOL_VARS.opencode;
  return "var(--h9-t-other)";
}

function h9Finite(v) {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function h9Usd(v) {
  const n = h9Finite(v);
  if (n == null) return "—";
  if (n > 0 && n < 0.005) return "<$0.01";
  return n >= 1000
    ? "$" + Math.round(n).toLocaleString("en-US")
    : "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function h9MarkedUsd(v, exact) {
  const s = h9Usd(v);
  if (s === "—") return "—";
  return exact === false ? "\u2248" + s : s;
}

function h9Pct(v) {
  const n = h9Finite(v);
  return n == null ? "—" : n.toFixed(1) + "%";
}

function h9Num(v) {
  const n = h9Finite(v);
  return n == null ? "—" : Math.round(n).toLocaleString("en-US");
}

function h9NiceMax(v) {
  const val = Math.max(v || 0, 0.01);
  const mag = Math.pow(10, Math.floor(Math.log10(val / 4)));
  const step = [1, 2, 2.5, 5, 10].map(m => m * mag).find(c => c * 4 >= val) || (10 * mag);
  return step * 4;
}

function h9Tick(v) {
  return fmtTokens(v).replace(/\.0([KMB])$/, "$1");
}

function h9WindowLabel(win) {
  return H9_WINDOWS.find(w => w.key === win)?.label || String(win || "1d");
}

function h9MatchToolKey(providerKey, toolKey) {
  // An analytics key identifies one profile. Family-prefix matches can
  // put another account's quotas beside a filtered amount.
  return !toolKey || toolKey === "all" || providerKey === toolKey;
}

const H9_SUMMARY_CACHE_TTL_MS = 20000;
const h9SummaryCache = new Map();
let h9ActiveRequest = null;
let h9Painted = {};

function h9ActiveTab() {
  return document.getElementById("sectionStack")?.dataset.activeView || "limits";
}

function h9NeedsSummary() {
  // The standard Overview headline comes from fetch_usage. Its More
  // ranges and filtered totals require a summary even outside Spend.
  return h9ActiveTab() !== "limits" || (state.tool && state.tool !== "all") || isMoreWindowActive();
}

function h9EnterView() {
  if (!state.report || usageScopeChanging || !apiHas("fetch_analytics_summary")) return;
  const scope = h9ScopeKey();
  const cached = h9SummaryCache.get(scope);
  if (!state.h9Deferred && cached && Date.now() - cached.at < H9_SUMMARY_CACHE_TTL_MS) {
    state.h9SummaryScope = scope;
    renderH9Summary(cached.summary);
    return;
  }
  loadH9Analytics(true, { fromSwitch: true });
}

function h9SyncHeroFromFilter(redrawChart = true) {
  const report = state.report;
  const list = document.getElementById("providerList");
  if (!report || !list) return;
  const activeTool = state.tool && state.tool !== "all" ? state.tool : null;
  const moreActive = isMoreWindowActive();
  state.heroUsedSummary = !!(activeTool || moreActive);
  updateToolReset();
  applyProviderView();
  if (!activeTool && !moreActive) {
    paintHeroText(report, false);
    paintSummary(report);
  } else {
    const summary = filteredHeroSummary();
    paintHeroCredits(summary?.totals);
    /* Without the since-midnight figures (a hub that does not send them yet) a
       filtered Today holds the last 24 hours, so it is not titled Today. */
    const lastDay = !moreActive && state.period === "today" && summary?.window?.key === "1d";
    document.getElementById("heroTitle").textContent = moreActive
      ? (H9_WINDOW_TITLES[state.analyticsWindow] || "Spend")
      : lastDay
        ? "Last 24 hours"
        : (({ today: "Today", week: "Last 7 days", month: "This month", all: "All time" })[state.period] || "Spend");
    if (!summary) {
      cancelAnimationFrame(heroAnimId);
      for (const id of ["heroValue", "heroTokens", "metricRate", "metricCache", "metricPlans"]) {
        document.getElementById(id).textContent = "—";
      }
      document.getElementById("heroTokensContext").textContent = "";
      document.getElementById("metricRateNote").textContent = H9_SHORT_WINDOWS.has(state.analyticsWindow) ? "per hour" : "per day";
      document.getElementById("metricPlansNote").textContent =
        state.machine !== "all" || report.scope === "local-fallback" ? "all computers" : activeTool ? "all tools" : "of plan cost";
      updatePriceDisclosure(false, false);
      if (redrawChart) renderChart(false);
      return;
    }
    const totals = summary?.totals;
    if (heroAnimId) { cancelAnimationFrame(heroAnimId); heroAnimId = 0; }
    const records = Number(totals?.records || 0);
    const val = h9Finite(totals?.trackedValue) ?? h9Finite(totals?.knownValue);
    if (val != null) state.displayedUsd = val;
    setHeroValue(totals && records === 0 ? "$0.00" : h9Usd(val));
    updatePriceDisclosure(records > 0 && totals?.trackedValue == null, val != null);
    if (activeTool) {
      document.getElementById("heroTokens").textContent = totals ? `${fmtTokens(totals.tokens || 0)} tokens` : "—";
      const toolObj = state.h9KnownTools.find(t => t.key === activeTool);
      document.getElementById("heroTokensContext").textContent = `filtered to ${toolObj?.name || activeTool}`;
    } else if (totals && records === 0) {
      document.getElementById("heroTokens").textContent = "No usage recorded this period";
      document.getElementById("heroTokensContext").textContent = "";
    } else {
      document.getElementById("heroTokens").textContent = totals ? `${fmtTokens(totals.tokens || 0)} tokens` : "—";
      document.getElementById("heroTokensContext").textContent = providerCountText(summary.tools || []);
    }
    document.getElementById("metricCache").textContent = totals?.cacheReusePct == null
      ? "—"
      : `${Math.round(Number(totals.cacheReusePct))}%`;
    document.getElementById("metricCacheNote").textContent = h9MixItem(summary.mix, "unclassified")?.tokens > 0
      ? "of known input" : "of input";
    /* The rate and plan cells describe the headline, so they take its tool and
       its span on every range. With a tool selected on Today, 7 days, Month or
       All they used to keep the all-tools figures paintSummary had left. */
    const win = summary?.window || {};
    const fromMs = Date.parse(win.from || "");
    const toMs = Date.parse(win.to || "");
    const windowHours = Number.isFinite(fromMs) && Number.isFinite(toMs) && toMs > fromMs
      ? (toMs - fromMs) / 3600000
      : null;
    const heroWindow = win.key === "today" ? "today" : state.analyticsWindow;
    /* A fixed-length range is as long as the server made it: 15m is a quarter
       of an hour. The one-hour floor guards a range that has only just begun
       (the server applies it to an early-morning Today), so it stays on the
       calendar ranges alone. */
    const spanHours = windowHours != null && H9_CALENDAR_WINDOWS.has(heroWindow)
      ? Math.max(1, windowHours)
      : windowHours;
    const hourly = H9_SHORT_WINDOWS.has(heroWindow);
    const rateEl = document.getElementById("metricRate");
    const rateNoteEl = document.getElementById("metricRateNote");
    if (rateNoteEl) rateNoteEl.textContent = hourly ? "per hour" : "per day";
    if (rateEl) {
      if (records === 0 && totals?.trackedValue === 0) {
        rateEl.textContent = "$0.00";
      } else if (val != null && spanHours != null) {
        const perVal = hourly ? (val / spanHours) : (val / spanHours) * 24;
        rateEl.textContent = fmtMoney(perVal) + (totals?.trackedValue == null ? "+" : "");
      } else {
        rateEl.textContent = "—";
      }
    }
    const plansEl = document.getElementById("metricPlans");
    const plansNoteEl = document.getElementById("metricPlansNote");
    if (plansEl && plansNoteEl) {
      if (state.machine !== "all" || report.scope === "local-fallback") {
        plansEl.textContent = "—";
        plansNoteEl.textContent = "all computers";
      } else if (activeTool) {
        plansEl.textContent = "—";
        plansNoteEl.textContent = "all tools";
      } else {
        const subs = Array.isArray(summary?.subscriptions) ? summary.subscriptions : [];
        const monthlyTotal = subs.reduce((acc, s) => acc + (planMonthlyEquiv(s) || 0), 0);
        const spanDays = spanHours != null ? (spanHours / 24) : null;
        const accrued = monthlyTotal > 0 && spanDays != null ? monthlyTotal * (spanDays / 30) : 0;
        if (accrued > 0 && val != null && records > 0) {
          plansEl.textContent = fmtMultiple(val / accrued) + (totals?.trackedValue == null ? "+" : "");
          plansNoteEl.textContent = "of plan cost";
        } else {
          plansEl.textContent = "—";
          plansNoteEl.textContent = monthlyTotal === 0 ? "no plans set" : "no plan data";
        }
      }
    }
  }
  if (redrawChart) renderChart(false);
}

const H9_MAIN_WINDOWS = new Set(["1d", "1w", "mtd", "all"]);
const H9_MORE_WINDOWS = [
  { key: "15m", label: "15m", note: "Last 15 minutes" },
  { key: "30m", label: "30m", note: "Last 30 minutes" },
  { key: "1h", label: "1h", note: "Last hour" },
  { key: "3h", label: "3h", note: "Last 3 hours" },
  { key: "6h", label: "6h", note: "Last 6 hours" },
  { key: "12h", label: "12h", note: "Last 12 hours" },
  { key: "1w", label: "1w", note: "Last 7 days" },
  { key: "1mo", label: "1mo", note: "Rolling 30 days" },
  { key: "mtd", label: "MTD", note: "Month to date" },
  { key: "ytd", label: "YTD", note: "Year to date" }
];
const H9_DETAIL_POPOVER_WINDOWS = [
  { key: "1d", label: "Today (1d)", note: "Last 24 hours" },
  ...H9_MORE_WINDOWS,
  { key: "all", label: "All", note: "All recorded usage" }
];

function renderH9Ranges() {
  const hasAnalytics = apiHas("fetch_analytics_summary");
  const moreBtn = document.getElementById("h9MoreRangeBtn");
  const moreLbl = document.getElementById("h9MoreRangeLabel");
  const periodBar = document.getElementById("periodBar");
  const isMain = H9_MAIN_WINDOWS.has(state.analyticsWindow);
  if (periodBar) {
    periodBar.classList.toggle("is-more-active", hasAnalytics && !isMain);
    periodBar.querySelectorAll(".period-pill").forEach(b => {
      const on = (!hasAnalytics || isMain) && b.dataset.period === state.period;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", String(on));
    });
  }
  if (moreBtn) {
    moreBtn.hidden = !hasAnalytics;
    moreBtn.classList.toggle("active", !isMain);
    if (moreLbl) moreLbl.textContent = isMain ? "More" : h9WindowLabel(state.analyticsWindow);
  }
  const dLbl = document.getElementById("h9DetailRangeLabel");
  if (dLbl) dLbl.textContent = h9WindowLabel(state.analyticsWindow);
}

function positionH9RangePopover() {
  const pop = document.getElementById("h9RangePopover");
  const anchor = document.getElementById(state.h9RangeAnchorId || "h9MoreRangeBtn");
  if (!pop || !anchor) return;
  const r = anchor.getBoundingClientRect();
  const margin = 8;
  const viewW = document.documentElement.clientWidth || window.innerWidth;
  const width = Math.min(196, viewW - margin * 2);
  const preferred = r.right - width;
  const left = Math.max(margin, Math.min(Math.round(preferred), viewW - width - margin));
  pop.style.width = `${width}px`;
  pop.style.top = `${Math.round(r.bottom + 5)}px`;
  pop.style.left = `${left}px`;
  pop.style.right = "auto";
  pop.style.transformOrigin = "top right";
}

function closeH9RangePopover(returnFocus = true) {
  const pop = document.getElementById("h9RangePopover");
  if (!pop || !pop.classList.contains("open")) return false;
  pop.classList.remove("open");
  document.getElementById("h9RangeBackdrop")?.classList.remove("open");
  pop.inert = true;
  const anchor = document.getElementById(state.h9RangeAnchorId || "h9MoreRangeBtn");
  if (anchor) anchor.setAttribute("aria-expanded", "false");
  syncUiBusy();
  if (returnFocus && anchor && anchor.isConnected) anchor.focus();
  return true;
}

function openH9RangePopover(anchorId, includeMain = false) {
  closeScopePopover(false);
  const pop = document.getElementById("h9RangePopover");
  const back = document.getElementById("h9RangeBackdrop");
  const anchor = document.getElementById(anchorId);
  if (!pop || !anchor) return;
  if (pop.classList.contains("open") && state.h9RangeAnchorId === anchorId) {
    closeH9RangePopover(true);
    return;
  }
  state.h9RangeAnchorId = anchorId;
  state.h9RangeIncludeMain = includeMain;
  positionH9RangePopover();
  const items = includeMain ? H9_DETAIL_POPOVER_WINDOWS : H9_MORE_WINDOWS;
  pop.innerHTML = items.map(item => {
    const on = item.key === state.analyticsWindow;
    return `<button type="button" class="scope-opt ${on ? "selected" : ""}" role="menuitemradio" aria-checked="${on}" data-h9-window="${esc(item.key)}">
      <span>${esc(item.label)}</span>
      ${on ? '<span aria-hidden="true">&#10003;</span>' : ""}
    </button>`;
  }).join("");
  pop.inert = false;
  pop.classList.add("open");
  back?.classList.add("open");
  anchor.setAttribute("aria-expanded", "true");
  syncUiBusy();
  (pop.querySelector(".scope-opt.selected") || pop.querySelector(".scope-opt"))?.focus();
}

function renderH9ToolBar(data) {
  const bar = document.getElementById("h9ToolBar");
  if (!bar) return;
  if ((!state.tool || state.tool === "all") && Array.isArray(data?.tools) && data.tools.length) {
    state.h9KnownTools = data.tools.map(t => ({ key: t.key, name: t.name || t.key }));
  }
  const byKey = new Map();
  (state.h9KnownTools || []).forEach(t => { if (t.key) byKey.set(t.key, t.name || t.key); });
  (data?.tools || []).forEach(t => { if (t.key) byKey.set(t.key, t.name || t.key); });
  if (state.report?.tools) {
    state.report.tools.forEach(t => {
      if (t.key && !t.organization && !byKey.has(t.key)) byKey.set(t.key, t.name || t.key);
    });
  }
  if (state.tool && state.tool !== "all" && !byKey.has(state.tool)) byKey.set(state.tool, reportToolName());
  if (byKey.size <= 1 && (!state.tool || state.tool === "all")) {
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }
  bar.hidden = false;
  const items = [{ key: "all", name: "All tools" }, ...Array.from(byKey.entries()).map(([key, name]) => ({ key, name }))];
  let html = items.map(item => {
    const on = item.key === (state.tool || "all");
    const dot = item.key === "all" ? "" : `<span class="h9-tool-dot" style="color:${h9ColorFor(item.key)}" aria-hidden="true"></span>`;
    return `<button type="button" class="h9-tool-pill ${on ? "active" : ""}" role="radio" tabindex="${on ? 0 : -1}" aria-checked="${on}" data-h9-tool="${esc(item.key)}">${dot}<span>${esc(item.name)}</span></button>`;
  }).join("");
  if (state.tool && state.tool !== "all") {
    html += `<button type="button" class="h9-drill-btn" data-h9-drill-tool="${esc(state.tool)}">Detail &#8594;</button>`;
  }
  if (bar._lastMarkup !== html || !bar.childElementCount) {
    const restore = bar.contains(document.activeElement);
    bar.innerHTML = html;
    bar._lastMarkup = html;
    if (restore) bar.querySelector('[aria-checked="true"]')?.focus({ preventScroll: true });
  }
}


function h9MixItem(rows, key) {
  return (rows || []).find(item => item.key === key);
}

/* The provider catalogue describes capabilities across all sources. Only
   the selected interval can tell us which rates were used or are missing. */
function h9PricingState(data) {
  const t = data.totals || {};
  const tools = data.tools || [];
  const models = data.models || [];
  const gaps = (t.unpricedModels || []).filter(Boolean);
  const unpriced = models.filter(m => h9Finite(m.value) == null);
  const missing = gaps.length > 0 || unpriced.length > 0 || t.unpricedTokens > 0 ||
    (t.records > 0 && h9Finite(t.trackedValue) == null);
  const active = t.records > 0 || t.tokens > 0 || models.length > 0;
  const derived = t.publishedRate > 0 || t.trackedValueMarker === "≈" ||
    [...tools, ...models].some(r => r.isExact === false && h9Finite(r.value) != null);
  const measured = tools.some(r => r.isExact === true) || models.some(r => r.isExact === true) || t.priced > 0;
  const kind = missing ? "partial" : !active ? "quiet" : derived ? "mixed" : measured ? "exact" : "unknown";
  return { kind, gaps, unpriced, derived };
}

function renderH9Coverage(data, pricing = h9PricingState(data)) {
  const banner = document.getElementById("h9CoverageBanner");
  if (!banner) return;
  const { kind, gaps, unpriced } = pricing;
  banner.dataset.state = kind;
  document.getElementById("h9CoverageTitle").textContent = ({
    partial: "Partial pricing coverage",
    exact: "Exact pricing coverage",
    mixed: "Published rates included",
    quiet: "No usage in this window",
    unknown: "Pricing coverage"
  })[kind];
  const total = data.totals || {};
  const scope = data.window?.key === "1d" ? "Last 24 hours" :
    H9_WINDOW_TITLES[data.window?.key] || data.window?.label || "";
  document.getElementById("h9CoverageExact").textContent = [
    scope, total.unpricedTokens > 0 ? fmtTokens(total.unpricedTokens) + " unpriced tokens" : ""
  ].filter(Boolean).join(" · ");
  document.getElementById("h9CoverageNote").textContent = ({
    partial: "Measured tokens include usage without a price. The subtotal only includes priced usage.",
    exact: "Every recorded event in this window has a price. Subscriptions are shown separately in Plans.",
    mixed: "All usage here has a price. ≈ marks estimates based on published API rates.",
    quiet: "Try another time range, tool or computer.",
    unknown: "The source did not specify how it priced this usage."
  })[kind];
  const names = [...new Set([...gaps, ...unpriced].map(m =>
    m.name || m.modelKey || m.key || (typeof m === "string" ? m : "")).filter(Boolean))];
  const unpricedEl = document.getElementById("h9CoverageUnpriced");
  unpricedEl.hidden = names.length === 0;
  unpricedEl.textContent = names.length ? "Unpriced models in window: " + names.join(", ") : "";
  const refresh = document.getElementById("h9RefreshPricingBtn");
  refresh.hidden = kind !== "partial" || !apiHas("refresh_pricing") || !!state.demo;
  const find = document.getElementById("findUnpriced");
  find.hidden = !unpriced.length;
  document.getElementById("h9CoverageActions").hidden = refresh.hidden && find.hidden;
}

function renderH9Kpis(data, pricing = h9PricingState(data)) {
  const t = data.totals || {};
  const mix = data.mix || [];
  const known = h9Finite(t.knownValue);
  const unpriced = Array.isArray(t.unpricedModels) ? t.unpricedModels : [];
  const { kind, derived } = pricing;
  const partial = kind === "partial" && h9Finite(t.trackedValue) == null && known != null;
  const tracked = partial ? known : h9Finite(t.trackedValue);
  const priced = h9Finite(t.priced);
  const published = h9Finite(t.publishedRate);
  const marker = tracked != null && (partial || derived) ? "≈" : "";

  document.getElementById("h9KpiTrackedMarker").textContent = marker;
  document.getElementById("h9KpiTrackedVal").textContent = h9Usd(tracked);
  const tChip = document.getElementById("h9KpiTrackedChip");
  const tState = kind === "quiet" ? "no usage" : tracked == null ? "unknown" : kind;
  tChip.textContent = tState;
  tChip.className = "h9-chip " + (tState === "exact" ? "good" : tState === "partial" ? "warn" : "");

  const unpricedRows = unpriced.reduce((s, x) => s + (h9Finite(x.records) || 0), 0);
  const unpricedNames = unpriced.map(x => x.modelKey || x.name).filter(Boolean).join(", ");
  const missingNote = unpricedRows > 0 ? h9Num(unpricedRows) + (unpricedRows === 1 ? " row" : " rows") +
    " unpriced" + (unpricedNames ? ": " + unpricedNames : "") : "Some usage is unpriced";
  document.getElementById("h9KpiTrackedNote").textContent = partial
    ? `${h9Usd(priced)} priced + ${h9Usd(published)} published-rate · ${missingNote}`
    : tracked == null
      ? "Tracked value unavailable: no priced or published-rate rows"
      : `${h9Usd(priced)} priced + ${h9Usd(published)} published-rate`;

  document.getElementById("h9KpiTokensVal").textContent = fmtTokens(t.tokens);
  const outputTok = h9Finite(t.outputTokens) ?? h9Finite(h9MixItem(mix, "output")?.tokens);
  document.getElementById("h9KpiTokensNote").textContent = `${h9Num(t.records)} records · ${fmtTokens(outputTok)} output`;

  const fullRate = h9Finite(t.effectiveCostPerMillionTokens);
  const knownRate = h9Finite(t.knownEffectiveCostPerMillionTokens);
  const rateComplete = t.effectiveCostComplete === true;
  const ratePartial = !rateComplete && fullRate == null && knownRate != null;
  const effRate = ratePartial ? knownRate : fullRate;
  document.getElementById("h9KpiRateMarker").textContent = effRate == null ? "" : "\u2248";
  document.getElementById("h9KpiRateVal").textContent = h9Usd(effRate);
  const rChip = document.getElementById("h9KpiRateChip");
  rChip.textContent = ratePartial ? "partial" : effRate == null ? "unavailable" : "API rates";
  rChip.className = "h9-chip " + (effRate != null && !ratePartial ? "good" : ratePartial ? "warn" : "");
  document.getElementById("h9KpiRateNote").textContent = effRate == null
    ? "No reliably priced tokens in this window"
    : ratePartial
      ? `Blended across ${fmtTokens(t.effectiveCostPricedTokens)} priced tokens · ${h9Pct(t.effectiveCostCoveragePct)} coverage`
      : "Blended from measured input, output and cache mix";

  document.getElementById("h9KpiCacheVal").textContent = h9Pct(t.cacheReusePct);
  const cachedTok = h9Finite(t.cachedInputTokens) ?? h9Finite(h9MixItem(mix, "cached_input")?.tokens);
  const freshTok = h9Finite(t.freshInputTokens) ?? h9Finite(h9MixItem(mix, "fresh_input")?.tokens);
  document.getElementById("h9KpiCacheNote").textContent = (cachedTok == null || freshTok == null)
    ? "Cache reuse unavailable for this mix"
    : `${fmtTokens(cachedTok)} cached of ${fmtTokens(cachedTok + freshTok)} input`;

  document.getElementById("h9KpiSessionsVal").textContent = h9Num(t.sessions);
  const meanSess = h9Finite(t.meanSessionValue);
  document.getElementById("h9KpiSessionsNote").textContent = meanSess == null
    ? "Mean session value unknown"
    : `\u2248${h9Usd(meanSess)} average tracked value`;
}

function renderH9Gutter(el, scale) {
  if (!el) return;
  const ticks = [1, 0.75, 0.5, 0.25, 0].map(f => `<span>${esc(h9Tick(scale * f))}</span>`);
  el.innerHTML = ticks.join("");
}

function renderH9Axis(el, series) {
  if (!el) return;
  if (!series.length) { el.innerHTML = ""; return; }
  const first = series[0]?.label || "";
  const mid = series[Math.floor(series.length / 2)]?.label || "";
  const last = series[series.length - 1]?.label || "";
  el.innerHTML = series.length > 2
    ? `<span>${esc(first)}</span><span>${esc(mid)}</span><span>${esc(last)}</span>`
    : `<span>${esc(first)}</span><span>${esc(last)}</span>`;
}

function renderH9ChartHover(data) {
  const series = data.series || [];
  const tools = data.tools || [];
  const idx = state.h9Pinned ?? state.h9Hover;
  const bucket = idx == null ? null : series[idx];
  const plot = document.getElementById("h9StackedPlot");
  const hits = document.getElementById("h9ChartHits");
  const tip = document.getElementById("h9ChartTooltip");
  if (plot) plot.querySelectorAll(".h9-col").forEach((col, i) => col.classList.toggle("dim", idx != null && idx !== i));
  if (hits) hits.querySelectorAll(".h9-hit").forEach((btn, i) => {
    btn.classList.toggle("active", idx === i);
    const pressed = String(state.h9Pinned === i);
    if (btn.getAttribute("aria-pressed") !== pressed) btn.setAttribute("aria-pressed", pressed);
  });
  const hoverLabel = document.getElementById("h9HoverLabel");
  const hoverVal = document.getElementById("h9HoverValue");
  if (!bucket) {
    if (tip) tip.hidden = true;
    const tot = data.totals?.tokens;
    if (hoverLabel) hoverLabel.textContent = `${h9WindowLabel(data.window?.key || state.analyticsWindow)} total`;
    if (hoverVal) hoverVal.textContent = fmtTokens(tot);
    return;
  }
  const cumulative = state.h9Mode === "cumulative";
  const amount = cumulative ? hits._running?.[idx] : bucket.total;
  const label = (cumulative ? "Through " : "") + (bucket.label || "");
  if (hoverLabel) hoverLabel.textContent = label;
  if (hoverVal) hoverVal.textContent = fmtTokens(amount) + " tokens";
  const live = document.getElementById("h9ChartLive");
  if (live) live.textContent = `${label}, ${fmtTokens(amount)} tokens`;
  if (!tip) return;
  tip.hidden = false;
  const pctLeft = ((idx + 0.5) / Math.max(1, series.length)) * 100;
  tip.style.left = `${pctLeft}%`;
  tip.style.transform = "translateX(-" + pctLeft + "%)";
  const active = tools.filter(t => h9Finite(bucket.byTool?.[t.key]) > 0)
    .sort((a, b) => bucket.byTool[b.key] - bucket.byTool[a.key]);
  const rowsHtml = active.slice(0, 3).map(t => {
    const v = h9Finite(bucket.byTool[t.key]);
    return `<div class="h9-tip-row"><span><i class="h9-swatch-dot" style="background:${h9ColorFor(t.key)}"></i>${esc(t.name || t.key)}</span><strong>${esc(fmtTokens(v))}</strong></div>`;
  }).join("");
  const rest = active.slice(3).reduce((n, t) => n + Number(bucket.byTool[t.key]), 0);
  const others = rest ? `<div class="h9-tip-row"><span>Other tools</span><strong>${fmtTokens(rest)}</strong></div>` : "";
  tip.innerHTML = `<div class="h9-tip-head"><span>${esc(bucket.label)}</span><strong>${cumulative ? "+" : ""}${esc(fmtTokens(bucket.total))}</strong></div><div class="h9-tip-rows">${rowsHtml}${others}</div><div class="h9-tip-hint">${state.h9Pinned != null ? "Pinned · click or Esc to release" : "Click to pin"}</div>`;
}

function renderH9Chart(data) {
  const series = data.series || [];
  const tools = data.tools || [];
  const plot = document.getElementById("h9StackedPlot");
  const svg = document.getElementById("h9CumulativePlot");
  const hits = document.getElementById("h9ChartHits");
  const axis = document.getElementById("h9ChartAxis");
  const gutter = document.getElementById("h9ValueGutter");
  const legend = document.getElementById("h9LegendCards");
  const tbody = document.getElementById("h9ChartTableBody");

  document.querySelectorAll("#h9ChartMode .h9-mode-btn").forEach(btn => {
    const on = btn.dataset.mode === state.h9Mode;
    btn.tabIndex = on ? 0 : -1;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-checked", String(on));
  });

  if (!series.length) {
    if (gutter) gutter.innerHTML = "";
    if (plot) plot.innerHTML = "";
    if (hits) hits.innerHTML = "";
    if (axis) axis.innerHTML = "";
    if (legend) legend.innerHTML = `<p class="h9-empty">No token activity in this window.</p>`;
    if (tbody) tbody.innerHTML = "";
    if (svg) svg.setAttribute("hidden", "");
    renderH9ChartHover(data);
    return;
  }

  let maxRaw = 0.01;
  series.forEach(b => {
    const tot = h9Finite(b.total);
    if (tot != null && tot > maxRaw) maxRaw = tot;
  });
  let cum = 0;
  const cumVals = series.map(b => {
    cum += (h9Finite(b.total) || 0);
    return cum;
  });
  const scale = state.h9Mode === "cumulative" ? h9NiceMax(Math.max(0.01, cumVals[cumVals.length - 1] || 1)) : h9NiceMax(maxRaw);
  renderH9Gutter(gutter, scale);

  if (plot) {
    plot.hidden = state.h9Mode !== "stacked";
    plot.innerHTML = series.map((bucket) => {
      const segs = tools.map(t => {
        const val = h9Finite(bucket.byTool?.[t.key]);
        if (!val || val <= 0) return "";
        const hPct = 100 * val / scale;
        return `<div class="h9-seg" style="height:${hPct.toFixed(2)}%;background:${h9ColorFor(t.key)}"></div>`;
      }).join("");
      return `<div class="h9-col">${segs}</div>`;
    }).join("");
  }

  if (svg) {
    svg.toggleAttribute("hidden", state.h9Mode !== "cumulative");
    const cumMax = Math.max(1, scale);
    const pts = cumVals.map((val, i) => {
      const x = ((i + 0.5) / series.length) * 600;
      const y = (1 - Math.min(1, val / cumMax)) * 222;
      return [x, y];
    });
    const d = pts.map((p, i) => `${i === 0 ? "M" : "L"}${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(" ");
    const lineEl = document.getElementById("h9CumLine");
    const areaEl = document.getElementById("h9CumArea");
    const endEl = document.getElementById("h9CumEnd");
    if (lineEl) lineEl.setAttribute("d", d);
    if (areaEl) areaEl.setAttribute("d", `${d} L${pts.at(-1)[0]} 222 L${pts[0][0]} 222 Z`);
    const last = pts[pts.length - 1];
    if (endEl && last) {
      endEl.setAttribute("cx", last[0].toFixed(1));
      endEl.setAttribute("cy", last[1].toFixed(1));
    }
  }

  if (hits) {
    hits._running = cumVals;
    const focus = hits.querySelector('[tabindex="0"]');
    const current = Math.min(series.length - 1, Number(focus?.dataset.h9Hit ?? state.h9Pinned ?? 0));
    hits.innerHTML = series.map((b, i) => {
      const cumulative = state.h9Mode === "cumulative";
      const lbl = (cumulative ? "Through " : "") + (b.label || "Interval") + ": " + fmtTokens(cumulative ? cumVals[i] : b.total) + " tokens";
      return `<button type="button" class="h9-hit" tabindex="${i === current ? 0 : -1}" data-h9-hit="${i}" aria-label="${esc(lbl)}"></button>`;
    }).join("");
  }
  renderH9Axis(axis, series);

  if (legend) {
    if (!tools.length) {
      legend.innerHTML = `<p class="h9-empty">No tools in this window.</p>`;
    } else {
      const totalTok = tools.reduce((s, t) => s + (h9Finite(t.tokens) || 0), 0);
      legend.innerHTML = tools.map(t => {
        const share = totalTok > 0 ? Math.max(0, 100 * (h9Finite(t.tokens) || 0) / totalTok) : 0;
        const valText = h9MarkedUsd(t.value, t.isExact);
        return `<button type="button" class="h9-legend-card" data-h9-entity-kind="tool" data-h9-entity-key="${esc(t.key)}" aria-label="${esc(t.name || t.key)} details: ${esc(fmtTokens(t.tokens))} tokens, ${esc(valText)}">
          <div class="h9-legend-top"><span class="h9-swatch-dot" style="background:${h9ColorFor(t.key)}"></span><span>${esc(t.name || t.key)}</span></div>
          <strong>${esc(fmtTokens(t.tokens))}</strong>
          <em>${esc(h9Pct(t.cachePct))} cache · ${esc(valText)}</em>
          <span class="h9-legend-bar"><i style="width:${share}%;background:${h9ColorFor(t.key)}"></i></span>
        </button>`;
      }).join("");
    }
  }

  if (tbody) {
    tbody.innerHTML = series.map(b => `<tr><td>${esc(b.label)}</td><td>${esc(fmtTokens(b.total))}</td><td>${esc(JSON.stringify(b.byTool || {}))}</td></tr>`).join("");
  }
  renderH9ChartHover(data);
}

function renderH9WasteAndForecast(data) {
  const waste = data.waste || {};
  const perDay = h9Finite(waste.perDay);
  const perMonth = h9Finite(waste.perMonth);
  document.getElementById("h9WasteMarker").textContent = perDay == null ? "" : "\u2248";
  document.getElementById("h9WasteDay").textContent = perDay == null ? "—" : h9Usd(perDay) + "/day";
  document.getElementById("h9WasteMonthNote").textContent = perMonth == null ? "unavailable" : `${h9Usd(perMonth)}/mo`;
  const wRoot = document.getElementById("h9WasteItems");
  const items = waste.items || [];
  wRoot.innerHTML = items.length
    ? items.map(item => `<div class="h9-waste-item"><div><strong>${esc(item.title || "")}</strong><small>${esc(item.detail || "")}</small>${item.fix ? `<span class="h9-fix-chip">${esc(item.fix)}</span>` : ""}</div><span class="h9-leak-val">${item.perDay == null ? "—" : "\u2248" + esc(h9Usd(item.perDay)) + "/day"}</span></div>`).join("")
    : `<p class="h9-empty">No recoverable leaks in this window.</p>`;
  const saved = h9Finite(data.cacheSavings);
  document.getElementById("h9CacheSavings").textContent = saved == null ? "—" : "\u2248" + h9Usd(saved);

  const proj = data.projected || {};
  const val = h9Finite(proj.value);
  const plan = h9Finite(proj.planCost);
  const mult = h9Finite(proj.multiple);
  const basis = proj.multipleBasis || (mult == null ? "unavailable" : "ratio");
  document.getElementById("h9ForecastMarker").textContent = val == null ? "" : (basis === "lower_bound" ? "\u2265" : "\u2248");
  document.getElementById("h9ForecastVal").textContent = h9Usd(val);
  document.getElementById("h9ForecastDelta").textContent = mult == null
    ? ""
    : `${mult.toFixed(2)}\u00d7 accrued${basis === "lower_bound" ? " · lower bound" : ""}`;
  const denom = (val || 0) + (plan || 0);
  document.getElementById("h9PaceBar").style.width = denom > 0 ? `${Math.min(100, ((val || 0) / denom) * 100).toFixed(1)}%` : "0%";
  document.getElementById("h9PaceLabel").textContent = `${basis === "lower_bound" ? "usage \u2265 " : "usage "}${h9Usd(val)}`;
  document.getElementById("h9RunRate").textContent = `plans ${h9Usd(plan)}`;
  const unpriced = (data.totals?.unpricedModels || []).map(m => m.name || m.modelKey).filter(Boolean);
  let note = proj.method || "Month-to-date reference usage versus configured accrual over the same elapsed days.";
  if (basis === "lower_bound" && unpriced.length) {
    note += ` ${unpriced.slice(0, 3).join(", ")} unpriced, so this is a lower bound.`;
  }
  document.getElementById("h9ForecastNote").textContent = note;
}

function renderH9MixAndPrices(data) {
  const rows = data.mix || [];
  const cached = h9MixItem(rows, "cached_input");
  const output = h9MixItem(rows, "output");
  document.getElementById("h9MixSummary").textContent = rows.length ? `${h9Pct(cached?.share)} cached` : "—";
  document.getElementById("h9MixCaret").textContent = state.h9MixOpen ? "\u25b2" : "\u25bc";
  document.getElementById("h9MixToggle").setAttribute("aria-expanded", String(state.h9MixOpen));
  document.getElementById("h9MixDetails").hidden = !state.h9MixOpen;
  document.getElementById("h9MixBar").innerHTML = rows.map(item => {
    const share = Math.max(0, h9Finite(item.share) || 0);
    return `<i style="width:${share.toFixed(1)}%;background:${H9_MIX_VARS[item.key] || "var(--h9-t-other)"}" title="${esc(item.label || item.key)}: ${esc(h9Pct(item.share))}"></i>`;
  }).join("");
  document.getElementById("h9MixRows").innerHTML = rows.map(item => `
    <div class="h9-mix-row">
      <span><i class="h9-swatch-dot" style="background:${H9_MIX_VARS[item.key] || "var(--h9-t-other)"}"></i>${esc(item.label || H9_MIX_LABELS[item.key] || item.key)}</span>
      <em>${esc(fmtTokens(item.tokens))}</em>
      <strong>${esc(h9Pct(item.share))}</strong>
    </div>
  `).join("");
  document.getElementById("h9MixNote").textContent = output
    ? `Output makes up ${h9Pct(output.share)} of measured tokens. Cached input accounts for ${h9Pct(cached?.share)}.`
    : "Token structure unavailable until component shares are present.";

  const board = document.getElementById("h9PriceBoard");
  const tools = new Map((data.tools || []).map(t => [t.key, t]));
  const priced = (data.models || []).flatMap(m => {
    const val = h9Finite(m.value);
    const tok = h9Finite(m.tokens);
    if (val == null || !tok) return [];
    return [{
      key: m.key,
      name: m.name || m.key,
      tool: tools.get(m.toolKey)?.name || m.toolKey || "",
      toolKey: m.toolKey,
      rate: (val / tok) * 1e6,
      tokens: tok,
      exact: m.isExact !== false && m.valueMarker !== "\u2248"
    }];
  }).sort((a, b) => b.rate - a.rate);
  const solid = priced.filter(r => r.tokens >= 10e6);
  const ranked = solid.length >= 2 ? solid : priced;
  if (!ranked.length) {
    board.innerHTML = `<p class="h9-empty">No priced tokens in this window.</p>`;
    return;
  }
  const leader = ranked[0];
  const floor = ranked[ranked.length - 1];
  const mult = floor.rate > 0 && ranked.length > 1 ? leader.rate / floor.rate : null;
  const fmtRate = r => r >= 100 ? "$" + r.toFixed(0) : r >= 10 ? "$" + r.toFixed(2) : "$" + r.toFixed(3);
  const omitted = ranked.length !== priced.length ? `<span class="h9-price-meta">Models under 10M tokens omitted.</span>` : "";
  const compare = mult && mult > 1.05 ? `<span class="h9-price-meta">${mult.toFixed(1)}\u00d7 ${esc(floor.name)}</span>` : "";
  const ladderHtml = ranked.map(r => {
    const share = leader.rate > 0 ? (100 * r.rate / leader.rate).toFixed(2) : 0;
    return `<div class="h9-price-rung">
      <div class="h9-price-rung-top">
        <span class="h9-price-who"><i class="h9-swatch-dot" style="background:${h9ColorFor(r.toolKey)}"></i><b>${esc(r.name)}</b><small>${esc(r.tool)}</small></span>
        <strong>${r.exact ? "" : "\u2248"}${esc(fmtRate(r.rate))}</strong>
      </div>
      <div class="h9-price-bar"><i style="width:${share}%;background:${h9ColorFor(r.toolKey)}"></i></div>
    </div>`;
  }).join("");
  board.innerHTML = `<div class="h9-price-lead">
    <span class="h9-price-kicker">Steepest model</span>
    <strong class="h9-price-fig">${leader.exact ? "" : "\u2248"}${esc(fmtRate(leader.rate))}</strong>
    <span class="h9-price-meta">${esc(leader.name)} · per 1M tokens · ${esc(fmtTokens(leader.tokens))}</span>
    ${compare}${omitted}
  </div><div class="h9-price-ladder">${ladderHtml}</div>`;
}

const MODEL_COLUMNS = [
  { key: "name", label: "Model" },
  { key: "toolKey", label: "Tool" },
  { key: "value", label: "Value" },
  { key: "tokens", label: "Tokens" },
  { key: "cachePct", label: "Cache" },
  { key: "runs", label: "Runs" }
];
const MODEL_PREVIEW_ROWS = 8;

function modelSort(key, direction) {
  if (!MODEL_COLUMNS.some(col => col.key === key)) return;
  state.h9SortDir = direction ?? (state.h9SortKey === key ? -state.h9SortDir : -1);
  state.h9SortKey = key;
  updateModelResults();
  announce(document.getElementById("modelDirection").title);
}

function updateModelResults() {
  if (state.h9SummaryScope !== h9ScopeKey() || !state.h9Summary) return;
  h9KeepPosition(() => renderH9Models(state.h9Summary));
  // A direct sort/filter also counts as the last paint on the next data refresh.
  h9Painted.models = JSON.stringify([state.h9Summary.models, state.h9Summary.tools, state.h9SortKey, state.h9SortDir]);
}

function renderH9Models(data) {
  const head = document.getElementById("h9ModelHead");
  const finder = document.getElementById("modelQuery");
  const sort = document.getElementById("modelSort");
  const direction = document.getElementById("modelDirection");
  const filter = document.getElementById("unpricedOnly");
  const more = document.getElementById("showMoreModels");
  const body = document.getElementById("h9ModelBody");
  const models = data.models || [];
  const terms = finder.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const key = state.h9SortKey;
  const dir = state.h9SortDir;
  const order = dir < 0 ? "descending" : "ascending";
  const selected = MODEL_COLUMNS.find(col => col.key === key);
  const time = data.window?.key || state.analyticsWindow;
  const period = time === "1d" ? "Last 24 hours" : (H9_WINDOW_TITLES[time] || data.window?.label);
  const heading = document.getElementById("modelWindow");
  heading.textContent = [period, models.length + (models.length === 1 ? " model" : " models")].filter(Boolean).join(" · ");
  if (body.dataset.scope !== h9ScopeKey()) {
    body.dataset.scope = h9ScopeKey();
    state.h9ModelsExpanded = false;
    state.h9OnlyUnpriced = false;
  }
  if (!sort.options?.length) {
    sort.innerHTML = MODEL_COLUMNS.map(c => `<option value="${c.key}">By ${c.label.toLowerCase()}</option>`).join("");
  }
  sort.value = key;
  direction.dataset.order = order;
  direction.title = selected.label + " · " + order;
  direction.setAttribute("aria-label", direction.title + ". Reverse order");
  const sortMarkup = MODEL_COLUMNS.map(c => {
    const on = key === c.key;
    const arrow = on ? (dir < 0 ? "↓" : "↑") : "";
    const numeric = c.key !== "name" && c.key !== "toolKey";
    return `<button type="button" class="h9-sort-btn ${numeric ? "numeric" : ""} ${on ? "active" : ""}" data-h9-sort="${c.key}" aria-label="Sort by ${c.label}${on ? ", " + order : ""}">${c.label}<span aria-hidden="true">${arrow}</span></button>`;
  }).join("");
  if (head._markup !== sortMarkup) {
    head.innerHTML = sortMarkup;
    head._markup = sortMarkup;
  }
  const unpriced = models.filter(m => h9Finite(m.value) == null).length;
  filter.hidden = !unpriced && !state.h9OnlyUnpriced;
  filter.textContent = "Unpriced " + unpriced;
  filter.setAttribute("aria-pressed", String(state.h9OnlyUnpriced));
  const tools = new Map((data.tools || []).map(t => [t.key, t.name || t.key]));
  const toolName = model => tools.get(model.toolKey) || model.toolKey || "";
  const field = model => key === "name" ? String(model.name || model.key || "").toLowerCase() :
    key === "toolKey" ? String(toolName(model)).toLowerCase() : h9Finite(model[key]);
  const rows = models.filter(m => {
    if (state.h9OnlyUnpriced && h9Finite(m.value) != null) return false;
    if (!terms.length) return true;
    const text = [m.name, m.key, m.toolKey, toolName(m)].join(" ").toLowerCase();
    return terms.every(term => text.includes(term));
  }).sort((a, b) => {
    const av = field(a), bv = field(b);
    // Unknown values stay last in both directions. Zero is a measurement.
    if (av == null || bv == null) return Number(av == null) - Number(bv == null);
    return av > bv ? dir : av < bv ? -dir : 0;
  });
  const filtered = terms.length > 0 || state.h9OnlyUnpriced;
  document.getElementById("modelControls").hidden = !models.length && !filtered;
  document.getElementById("modelResults").hidden = !filtered;
  document.getElementById("modelCount").textContent = rows.length + " of " + models.length + " match";
  head.hidden = !rows.length;
  more.hidden = rows.length <= MODEL_PREVIEW_ROWS;
  more.setAttribute("aria-expanded", String(!!state.h9ModelsExpanded));
  more.textContent = state.h9ModelsExpanded ? "Show fewer models" : "Show all " + rows.length + " models";
  if (!rows.length) {
    body.innerHTML = filtered ? '<p class="h9-empty">No models match these filters.</p>' : '<p class="h9-empty">No models in this window.</p>';
    return;
  }
  const metric = key === "name" || key === "toolKey" ? "value" : key;
  const high = metric === "cachePct" ? 100 : rows.reduce((n, row) => Math.max(n, h9Finite(row[metric]) ?? 0), 0);
  const shown = state.h9ModelsExpanded ? rows : rows.slice(0, MODEL_PREVIEW_ROWS);
  // A single button per model stays mounted across layout changes. A card is
  // the compact presentation of the same six fields as the desktop row.
  body.innerHTML = shown.map(m => {
    const name = m.name || m.key || "Unknown model";
    const tool = toolName(m);
    const known = h9Finite(m.value) != null;
    const value = known ? h9MarkedUsd(m.value, m.isExact) : "Unpriced";
    const detail = [tool, fmtTokens(m.tokens) + " tokens", h9Pct(m.cachePct) + " cache",
      h9Num(m.runs) + (m.runs === 1 ? " run" : " runs")];
    const label = [name, value, tool, h9Num(m.tokens) + " tokens", detail[2], detail[3]].join(", ");
    const amount = h9Finite(m[metric]);
    const width = high > 0 && amount > 0 ? Math.min(100, 100 * amount / high).toFixed(2) : "0";
    return `<button type="button" class="h9-model-card h9-model-row" data-h9-entity-kind="model" data-h9-entity-key="${esc(m.key)}" data-h9-entity-tool="${esc(m.toolKey || "")}" aria-label="${esc(label)}" title="${esc(label)}">
        <strong class="h9-model-main">${logoHtml(m.toolKey, "logo-badge logo-mini")}<span>${esc(name)}</span></strong>
        <span class="model-tool">${esc(tool)}</span>
        <b class="h9-num h9-model-val${known ? "" : " is-unpriced"}">${esc(value)}</b>
        <span class="h9-num model-tokens">${esc(fmtTokens(m.tokens))}<span> tokens</span></span>
        <span class="h9-num model-cache">${esc(h9Pct(m.cachePct))}<span> cache</span></span>
        <span class="h9-num model-runs">${esc(h9Num(m.runs))}<span> ${m.runs === 1 ? "run" : "runs"}</span></span>
        <span class="model-compare" aria-hidden="true"><i style="width:${width}%;background:${h9ColorFor(m.toolKey)}"></i></span>
      </button>`;
  }).join("");
}

function h9ApplyHeatCell(btn) {
  if (!btn) return;
  state.h9HeatCell = btn;
  document.getElementById("h9HeatLabel").textContent = btn.dataset.label || "Peak window";
  document.getElementById("h9HeatValue").textContent = btn.dataset.value ? h9Usd(btn.dataset.value) : "—";
}

function renderH9Heat(data) {
  const cells = data.heatmap || [];
  const win = data.window?.key || state.analyticsWindow;
  const short = Boolean(data.heatmapFallback || (H9_SHORT_WINDOWS.has(win) && cells.length));
  state.h9HeatShort = short;
  document.getElementById("h9HeatWarning").hidden = !short;
  const grid = document.getElementById("h9Heatmap");
  grid.classList.toggle("dim", short);

  const map = new Map();
  let max = 0.01;
  cells.forEach(c => {
    const day = typeof c.weekday === "string"
      ? Math.max(0, H9_DAYS.findIndex(d => d.toLowerCase() === c.weekday.slice(0, 3).toLowerCase()))
      : ((Number(c.weekday) % 7) + 7) % 7;
    const hr = Number(c.hour);
    map.set(`${day}:${hr}`, c);
    const val = h9Finite(c.value);
    if (val != null && val > max) max = val;
  });

  const byHour = Array.from({ length: 24 }, () => 0);
  let total = 0;
  map.forEach(c => {
    const v = h9Finite(c.value);
    const h = Number(c.hour);
    if (v != null && h >= 0 && h < 24) {
      total += v;
      byHour[h] += v;
    }
  });
  let peakHour = 0;
  byHour.forEach((v, h) => { if (v > byHour[peakHour]) peakHour = h; });
  const peakShare = total > 0 ? (byHour[peakHour] / total) * 100 : null;
  const clock = h => String(h).padStart(2, "0") + ":00";
  let band = null;
  if (total > 0) {
    const target = total * 0.5;
    for (let s = 0; s < 24; s++) {
      let run = 0;
      for (let len = 1; len <= 24; len++) {
        run += byHour[(s + len - 1) % 24];
        if (run + 1e-9 >= target) {
          if (!band || len < band.len) band = { s, len };
          break;
        }
      }
    }
  }
  document.getElementById("h9HeatShare").textContent = h9Pct(peakShare);
  const spanEl = document.getElementById("h9HeatSpan");
  if (peakShare == null || !band) spanEl.textContent = "No reference usage in this pattern.";
  else if (band.len >= 24) spanEl.textContent = `Spread across the day. ${clock(peakHour)} is the peak hour.`;
  else if (band.len <= 1) spanEl.textContent = `Half of this pattern sits at ${clock(band.s)}. Peak hour ${clock(peakHour)}.`;
  else spanEl.textContent = `Half of this pattern sits in ${clock(band.s)}\u2013${clock((band.s + band.len - 1) % 24)}. Peak hour ${clock(peakHour)}.`;

  let peakIdx = 0;
  let peakVal = -1;
  grid.innerHTML = H9_DAYS.map((dayLabel, d) => {
    const cols = Array.from({ length: 24 }, (_, h) => {
      const idx = d * 24 + h;
      const cell = map.get(`${d}:${h}`);
      const val = cell ? h9Finite(cell.value) : null;
      if (val != null && val > peakVal) { peakVal = val; peakIdx = idx; }
      const alpha = val == null || val <= 0 ? "0" : (0.14 + Math.sqrt(Math.max(0, val) / max) * 0.86).toFixed(3);
      const cellLabel = `${dayLabel} ${clock(h)}`;
      const aria = `${cellLabel} ${val == null ? "—" : h9Usd(val) + " reference usage"}`;
      const isPeak = total > 0 && h === peakHour;
      return `<button type="button" class="h9-heat-cell ${isPeak ? "is-peak" : ""}" tabindex="-1" data-h9-heat-idx="${idx}" data-label="${esc(cellLabel)}" data-value="${val == null ? "" : val}" aria-label="${esc(aria)}" title="${esc(aria)}"><span class="h9-heat-fill" style="opacity:${alpha}"></span></button>`;
    }).join("");
    return `<div class="h9-heat-row"><span class="h9-heat-day">${esc(dayLabel)}</span><div class="h9-heat-cells">${cols}</div></div>`;
  }).join("");

  const buttons = Array.from(grid.querySelectorAll(".h9-heat-cell"));
  if (state.h9HeatFocus >= buttons.length || state.h9HeatFocus < 0) state.h9HeatFocus = peakIdx;
  const focusIdx = buttons[state.h9HeatFocus] ? state.h9HeatFocus : peakIdx;
  state.h9HeatFocus = focusIdx;
  if (buttons[focusIdx]) buttons[focusIdx].tabIndex = 0;
  h9ApplyHeatCell(buttons[peakVal >= 0 ? peakIdx : focusIdx]);
  document.getElementById("h9HeatUnit").textContent = data.heatmapUnit || "reference usage (USD at documented rates)";
  document.getElementById("h9HeatTableBody").innerHTML = cells.map(c => `<tr><td>${esc(c.weekday)}</td><td>${esc(c.hour)}</td><td>${c.value == null ? "—" : esc(h9Usd(c.value))}</td></tr>`).join("");
}


function renderH9DetailHover(data) {
  const series = data.series || [];
  const idx = state.h9DetailPinned ?? state.h9DetailHover;
  const bucket = idx == null ? null : series[idx];
  document.querySelectorAll("#h9DetailBars .h9-detail-bar-col").forEach((col, i) => col.classList.toggle("dim", idx != null && idx !== i));
  document.querySelectorAll("#h9DetailHits .h9-hit").forEach((btn, i) => {
    btn.classList.toggle("active", idx === i);
    const pressed = String(state.h9DetailPinned === i);
    if (btn.getAttribute("aria-pressed") !== pressed) btn.setAttribute("aria-pressed", pressed);
  });
  document.getElementById("h9DetailHoverLabel").textContent = bucket ? bucket.label : `${h9WindowLabel(state.analyticsWindow)} total`;
  document.getElementById("h9DetailHoverVal").textContent = bucket ? fmtTokens(bucket.tokens) : fmtTokens(data.tokens);
}

function setH9DetailStatus(message) {
  const view = document.getElementById("h9DetailView");
  const status = document.getElementById("h9DetailStatus");
  view.toggleAttribute("data-unavailable", !!message);
  status.textContent = message;
  status.hidden = !message;
}

function resetH9DetailData() {
  state.h9EntityData = null;
  state.h9DetailHover = null;
  state.h9DetailPinned = null;
  setH9DetailStatus("Loading detail…");
}

function renderH9Detail(data) {
  setH9DetailStatus("");
  state.h9EntityData = data;
  renderH9Ranges();
  const exact = data.isExact !== false;
  const color = h9ColorFor(data.providerKey || data.key);
  document.getElementById("h9DetailKind").textContent = data.kind === "model" ? "Model detail" : "Tool detail";
  document.getElementById("h9DetailLogo").innerHTML = logoHtml(data.providerKey || data.key, "logo-badge", false);
  document.getElementById("h9DetailName").textContent = data.name || "—";
  document.getElementById("h9DetailPlan").textContent = data.plan || "—";
  const cov = document.getElementById("h9DetailCov");
  cov.textContent = exact ? "exact rates" : "published rates";
  cov.className = "h9-chip " + (exact ? "good" : "warn");
  document.getElementById("h9DetailSub").textContent = data.kind === "model"
    ? `Priced from ${data.providerName || "provider"} telemetry. ${h9Pct(data.shareOfTrackedValue)} of tracked value in this window.${exact ? "" : " Value is published-rate equivalent, not a billed amount."}`
    : `All models routed through ${data.name}, including any amortised plan cost.${exact ? "" : " Value is published-rate equivalent."}`;
  const share = Math.max(0, Math.min(100, h9Finite(data.shareOfTrackedValue) || 0));
  const sBar = document.getElementById("h9DetailShareBar");
  sBar.style.width = `${share}%`;
  sBar.style.background = color;
  document.getElementById("h9DetailShareLabel").textContent = `${h9MarkedUsd(data.value, data.isExact)} of tracked value · ${h9Pct(data.shareOfTrackedValue)}`;

  const opp = data.opportunity || {};
  const cacheIssue = opp.kind === "cache_gap" || opp.kind === "low_cache";
  const kpis = [
    { label: "Tracked value", value: h9Usd(data.value), marker: exact || data.value == null ? "" : "\u2248", chip: exact ? "exact" : "derived", good: exact, note: `${h9Pct(data.shareOfTrackedValue)} of tracked value` },
    { label: "Tokens", value: fmtTokens(data.tokens), marker: "", chip: "exact", good: true, note: `${fmtTokens(data.outputTokens)} output · ${h9Pct(data.shareOfTokens)} of volume` },
    { label: "Cache reuse", value: h9Pct(data.cachePct), marker: "", chip: cacheIssue ? "below target" : data.cachePct == null ? "unknown" : "exact", good: !cacheIssue && data.cachePct != null, note: data.cachePct == null ? "Reuse unknown" : `${fmtTokens(data.cachedInputTokens ?? h9MixItem(data.mix, "cached_input")?.tokens)} of input reused` },
    { label: "Value per run", value: h9Usd(data.valuePerRun), marker: exact || data.valuePerRun == null ? "" : "\u2248", chip: `${h9Num(data.runs)} runs`, good: false, note: `${fmtTokens(data.tokensPerRun)} tokens per run` }
  ];
  document.getElementById("h9DetailKpis").innerHTML = kpis.map(k => `<article class="h9-kpi-card">
    <div class="h9-kpi-top"><span class="h9-kpi-label">${esc(k.label)}</span><span class="h9-chip ${k.good ? "good" : ""}">${esc(k.chip)}</span></div>
    <div class="h9-kpi-val"><span>${esc(k.marker)}</span><span>${esc(k.value)}</span></div>
    <p class="h9-kpi-note">${esc(k.note)}</p>
  </article>`).join("");

  const series = data.series || [];
  let maxRaw = 0.01;
  series.forEach(b => { const v = h9Finite(b.tokens); if (v != null && v > maxRaw) maxRaw = v; });
  const scale = h9NiceMax(maxRaw);
  renderH9Gutter(document.getElementById("h9DetailGutter"), scale);
  document.getElementById("h9DetailBars").innerHTML = series.map(b => {
    const v = h9Finite(b.tokens) || 0;
    const h = v > 0 ? 100 * v / scale : 0;
    return `<div class="h9-detail-bar-col"><i style="height:${h.toFixed(2)}%;background:${color}"></i></div>`;
  }).join("");
  const hits = document.getElementById("h9DetailHits");
  const focus = hits.querySelector('[tabindex="0"]');
  const current = Math.min(series.length - 1, Number(focus?.dataset.h9DetailHit ?? state.h9DetailPinned ?? 0));
  hits.innerHTML = series.map((b, i) => `<button type="button" class="h9-hit" tabindex="${i === current ? 0 : -1}" data-h9-detail-hit="${i}" aria-label="${esc((b.label || "Interval") + ": " + fmtTokens(b.tokens) + " tokens")}"></button>`).join("");
  renderH9Axis(document.getElementById("h9DetailAxis"), series);
  renderH9DetailHover(data);

  const mix = data.mix || [];
  document.getElementById("h9DetailMixBar").innerHTML = mix.map(item => `<i style="width:${Math.max(0, h9Finite(item.share) || 0).toFixed(1)}%;background:${H9_MIX_VARS[item.key] || "var(--h9-t-other)"}"></i>`).join("");
  document.getElementById("h9DetailMixCards").innerHTML = mix.map(item => `<div class="h9-mix-row">
    <span><i class="h9-swatch-dot" style="background:${H9_MIX_VARS[item.key] || "var(--h9-t-other)"}"></i>${esc(item.label || H9_MIX_LABELS[item.key] || item.key)}</span>
    <em>${esc(fmtTokens(item.tokens))}</em>
    <strong>${esc(h9Pct(item.share))}</strong>
  </div>`).join("");

  const oppPanel = document.getElementById("h9OpportunityPanel");
  oppPanel.className = "h9-card h9-opp-card" + (cacheIssue ? " warn" : "");
  document.getElementById("h9OppTitle").textContent = opp.title || (opp.kind === "cache_gap" ? "Close the cache gap" : opp.kind === "healthy" ? "Cache reuse is healthy" : opp.kind || "Opportunity");
  document.getElementById("h9OppMarker").textContent = opp.amount == null ? "" : "\u2248";
  document.getElementById("h9OppVal").textContent = h9Usd(opp.amount);
  document.getElementById("h9OppDetail").textContent = opp.amount == null ? "Opportunity withheld until priced token components cover this entity." : (opp.detail || "");
  document.getElementById("h9OppFix").textContent = opp.fix || "—";
  document.getElementById("h9OppSaved").textContent = opp.alreadySaved == null ? "—" : "\u2248" + h9Usd(opp.alreadySaved);

  document.getElementById("h9EntityLimitTitle").textContent = (data.providerName || "Provider") + " limits";
  document.getElementById("h9EntityLimitPlan").textContent = data.plan || "—";
  const limEl = document.getElementById("h9EntityLimits");
  const limits = data.providerLimits || [];
  if (limits.length) {
    limEl.innerHTML = limits.map(w => renderWindowItem({
      label: w.label || w.limitKey || "Limit",
      shortLabel: w.limitKey || "Limit",
      unit: w.unit || "pct",
      remainingPct: w.unit === "usd" ? null : (w.pct != null ? Math.max(0, 100 - Number(w.pct)) : null),
      usedPct: w.pct,
      remainingUsd: w.unit === "usd" ? w.remainingUsd : null,
      resetsAt: w.resetsAt || null,
      reason: w.reason || "",
      unavailable: w.pct == null && w.remainingUsd == null
    })).join("");
  } else {
    limEl.innerHTML = `<p class="h9-empty">No live quota rows for this provider.</p>`;
  }

  const sessions = data.sessions || {};
  const sRows = sessions.rows || [];
  const runs = h9Finite(data.runs) || sRows.length;
  document.getElementById("h9SessionsFoot").textContent = sRows.length
    ? `${sRows.length === runs ? "All " + h9Num(runs) + " runs" : "Top " + sRows.length + " of " + h9Num(runs) + " runs"} · ${h9Usd(sessions.shownTotal)} of ${h9Usd(data.value)} · ${h9WindowLabel(state.analyticsWindow)}`
    : "No sessions in this window";
  const sBody = document.getElementById("h9SessionsBody");
  if (!sRows.length) {
    sBody.innerHTML = `<p class="h9-empty">No distinct sessions to attribute.</p>`;
  } else {
    sBody.innerHTML = sRows.map(r => {
      const sid = String(r.id || "").slice(0, 10);
      const dur = r.durationMin == null ? "—" : `${r.durationMin}m`;
      const valStr = h9MarkedUsd(r.value, r.isExact !== false && data.isExact !== false);
      return `<div class="h9-session-row">
          <span class="h9-sid">${esc(sid)}</span>
          <strong>${esc(r.project || "Unassigned")}</strong>
          <span class="h9-num">${esc(dur)}</span>
          <span class="h9-num">${esc(fmtTokens(r.tokens))}</span>
          <span class="h9-num">${esc(h9Pct(r.cachePct))}</span>
          <span class="h9-num">${esc(valStr)}</span>
        </div>
        <article class="h9-session-card">
          <div class="h9-model-card-top"><strong>${esc(r.project || "Unassigned")}</strong><span class="h9-sid">${esc(sid)}</span></div>
          <div class="h9-model-figures">
            <span>Duration<b>${esc(dur)}</b></span>
            <span>Tokens<b>${esc(fmtTokens(r.tokens))}</b></span>
            <span>Value<b>${esc(valStr)}</b></span>
          </div>
        </article>`;
    }).join("");
  }
}

// Keep the original elements when the displayed measurements have not
// changed. When an ordered list really changes, find the same control by
// its data identity. Two tools may have the same model name.
function h9KeepPosition(paint) {
  const active = document.activeElement;
  const scroller = document.getElementById("scrollBody");
  const bar = document.getElementById("h9ToolBar");
  const top = scroller?.scrollTop;
  const left = bar?.scrollLeft;
  const tracked = active?.closest("#h9AnalyticsSection, #h9Controls");
  paint();
  if (tracked && !active.isConnected && document.activeElement === document.body) {
    const selector = [".h9-model-row", ".h9-model-card", ".h9-legend-card",
      "[data-h9-sort]", "[data-h9-heat-idx]", "[data-h9-hit]",
      "[data-h9-tool]", "[data-h9-drill-tool]"].find(s => active.matches(s));
    if (selector) {
      const fields = ["h9EntityKey", "h9EntityTool", "h9Sort", "h9HeatIdx", "h9Hit", "h9Tool", "h9DrillTool"];
      const control = Array.from(tracked.querySelectorAll(selector)).find(candidate =>
        fields.every(k => candidate.dataset[k] === active.dataset[k]));
      if (control) {
        control.focus({ preventScroll: true });
        if (control.dataset.h9HeatIdx !== undefined) h9ApplyHeatCell(control);
      }
    }
  }
  if (bar && bar.scrollLeft !== left) bar.scrollLeft = left;
  if (scroller && scroller.scrollTop !== top) h9JumpScroll(scroller, top);
}

function renderH9Summary(data) {
  if (!data) return;
  const previous = state.h9Summary;
  state.h9Summary = data;
  showAnalysisNotice();
  const tab = h9ActiveTab();
  if (tab === "plans" && state.report) {
    renderPlans(state.report, getNormalizedProviders(state.report).filter(p => !p.organization));
  }
  if (state.tool !== "all" || isMoreWindowActive()) h9SyncHeroFromFilter();
  if (tab !== "spend" || state.h9View === "detail" || state.diagnosticsOpen) return;
  document.getElementById("h9AnalyticsSection").hidden = false;
  document.getElementById("h9Controls").hidden = false;
  // Ignore timestamps and unrelated background health changes. A new
  // filter, machine or window always invalidates all displayed sections.
  const scope = h9ScopeKey();
  const sameScope = h9Painted.scope === scope;
  if (!sameScope) h9Painted = { scope };
  function update(key, fields, render) {
    const value = JSON.stringify(fields);
    if (h9Painted[key] === value) return;
    render(data);
    h9Painted[key] = value;
  }
  h9KeepPosition(() => {
    renderH9ToolBar(data);
    const pricing = h9PricingState(data);
    update("coverage", [data.totals, pricing.kind, pricing.unpriced, data.window?.label], () => renderH9Coverage(data, pricing));
    update("kpis", [pricing.kind, pricing.derived, data.mix, data.totals], () => renderH9Kpis(data, pricing));
    if (sameScope && state.h9Pinned != null) {
      const old = previous?.series?.[state.h9Pinned];
      const key = old?.bucketKey ?? old?.bucketStart;
      if (key != null) {
        const index = (data.series || []).findIndex(b => (b.bucketKey ?? b.bucketStart) === key);
        state.h9Pinned = index >= 0 ? index : null;
      }
    }
    update("chart", [data.window?.key, data.series, data.tools, data.totals?.tokens, state.h9Mode], renderH9Chart);
    update("waste", [data.cacheSavings, data.projected, data.totals, data.waste], renderH9WasteAndForecast);
    update("mix", [data.mix, data.models, data.tools, state.h9MixOpen], renderH9MixAndPrices);
    update("models", [data.models, data.tools, state.h9SortKey, state.h9SortDir], renderH9Models);
    update("heat", [data.heatmap, data.heatmapFallback, data.heatmapUnit, data.window?.key], renderH9Heat);
  });
}

async function loadH9Analytics(showErrors = false, opts = {}) {
  if (usageScopeChanging || !apiHas("fetch_analytics_summary")) return;
  renderH9Ranges();
  const requestScope = h9ScopeKey();
  if (h9ActiveRequest?.scope === requestScope && h9ActiveRequest.id === state.h9Request) {
    return h9ActiveRequest.promise;
  }
  const reqId = ++state.h9Request;
  const promise = fetchH9Summary(requestScope, reqId, showErrors, opts);
  h9ActiveRequest = { scope: requestScope, id: reqId, promise };
  try {
    await promise;
  } finally {
    if (h9ActiveRequest?.id === reqId) h9ActiveRequest = null;
  }
}

function matchesReportScope(payload) {
  return payload.scope !== "unavailable" &&
    (payload.scope === "local-fallback") === (state.report?.scope === "local-fallback");
}

async function fetchH9Summary(requestScope, reqId, showErrors, opts) {
  const cached = opts.fromSwitch ? h9SummaryCache.get(requestScope) : null;
  if (state.h9SummaryScope !== requestScope) {
    document.getElementById("h9AnalyticsSection").hidden = true;
    if (h9NeedsSummary()) showAnalysisNotice("Loading");
  }
  if (cached && (Date.now() - cached.at) < H9_SUMMARY_CACHE_TTL_MS) {
    state.h9SummaryScope = requestScope;
    renderH9Summary(cached.summary);
  } else if (opts.fromSwitch && (isMoreWindowActive() || state.tool !== "all")) {
    setHeroSwitching(true);
    h9SyncHeroFromFilter();
  }
  state.h9InFlight = (state.h9InFlight || 0) + 1;
  try {
    const res = await window.pywebview.api.fetch_analytics_summary(state.analyticsWindow, state.tool || "all", state.machine || "all", false);
    if (reqId !== state.h9Request || requestScope !== h9ScopeKey()) return;
    if (res?.ok && res.summary && matchesReportScope(res.summary)) {
      state.h9SummaryScope = requestScope;
      state.h9Deferred = !!state.diagnosticsOpen;
      if (!document.hidden) rememberClientView(h9SummaryCache, requestScope, { at: Date.now(), summary: res.summary });
      renderH9Summary(res.summary);
    } else {
      showAnalysisFailure(requestScope, showErrors, res?.error);
    }
  } catch (err) {
    if (reqId === state.h9Request && requestScope === h9ScopeKey()) showAnalysisFailure(requestScope, showErrors);
  } finally {
    state.h9InFlight = Math.max(0, (state.h9InFlight || 1) - 1);
    if (reqId === state.h9Request && !usageInFlight) setHeroSwitching(false);
  }
}

function h9JumpScroll(el, top) {
  if (!el) return;
  const prev = el.style.scrollBehavior;
  el.style.scrollBehavior = "auto";
  el.scrollTop = top;
  el.style.scrollBehavior = prev;
}

async function openH9Detail(kind, key, opts = {}) {
  if (!apiHas("fetch_entity_detail")) return;
  closeScopePopover(false);
  closeH9RangePopover(false);
  if (!opts.preserveFocus) {
    if (state.diagnosticsOpen) closeDiagnostics(false);
  }
  const scrollEl = document.getElementById("scrollBody");
  if (state.h9View !== "detail" && scrollEl) {
    state.h9SavedScrollTop = scrollEl.scrollTop || 0;
  }
  state.h9Entity = { kind, key, tool: kind === "model" ? opts.tool || null : null };
  state.h9View = "detail";
  resetH9DetailData();
  if (opts.triggerEl) state.h9DetailReturnFocus = opts.triggerEl;
  document.getElementById("sectionStack").hidden = true;
  const dv = document.getElementById("h9DetailView");
  dv.hidden = false;
  h9JumpScroll(scrollEl, 0);
  renderH9Ranges();
  if (!opts.preserveFocus) document.getElementById("h9DetailBack")?.focus({ preventScroll: true });
  return loadH9Detail(true);
}

async function loadH9Detail(showErrors = false) {
  const entity = state.h9Entity;
  if (!entity || state.h9View !== "detail" || !apiHas("fetch_entity_detail")) return;
  const { kind, key, tool } = entity;
  const win = state.analyticsWindow;
  const machine = state.machine || "all";
  const reqId = ++state.h9DetailRequest;
  const isCurrent = () => reqId === state.h9DetailRequest && state.h9Entity === entity
    && state.analyticsWindow === win && (state.machine || "all") === machine;
  function showFailure(message) {
    if (!state.h9EntityData) setH9DetailStatus(message);
    if (showErrors) showToast(message);
  }

  try {
    const args = [kind, key, win, machine];
    if (tool) args.push(tool);
    const res = await window.pywebview.api.fetch_entity_detail(...args);
    if (!isCurrent()) return;
    if (!res?.ok || !res.entity || !matchesReportScope(res.entity)) {
      showFailure(res?.error || "Detail view could not be loaded");
      return;
    }
    if (tool && res.entity.selectedTool !== tool) {
      showFailure("Profile detail is unavailable on this hub");
      return;
    }

    const scrollEl = document.getElementById("scrollBody");
    const top = scrollEl.scrollTop;
    const focusedHit = document.activeElement?.dataset.h9DetailHit;
    renderH9Detail(res.entity);
    if (focusedHit !== undefined) {
      const hit = document.querySelectorAll("#h9DetailHits [data-h9-detail-hit]")[Number(focusedHit)];
      (hit || document.getElementById("h9DetailBack"))?.focus({ preventScroll: true });
    }
    h9JumpScroll(scrollEl, top);
  } catch (err) {
    if (isCurrent()) showFailure("Detail view could not be loaded");
  }
}

function closeH9Detail(returnFocus = true) {
  if (state.h9View !== "detail") return false;
  closeH9RangePopover(false);
  state.h9View = "overview";
  state.h9Entity = null;
  state.h9DetailHover = null;
  state.h9DetailPinned = null;
  document.getElementById("h9DetailView").hidden = true;
  document.getElementById("sectionStack").hidden = false;
  const scrollEl = document.getElementById("scrollBody");
  const savedScroll = state.h9SavedScrollTop || 0;
  h9JumpScroll(scrollEl, savedScroll);
  if (returnFocus && state.h9DetailReturnFocus && state.h9DetailReturnFocus.isConnected) {
    try {
      state.h9DetailReturnFocus.focus({ preventScroll: true });
    } catch {
      state.h9DetailReturnFocus.focus();
    }
  }
  h9JumpScroll(scrollEl, savedScroll);
  state.h9DetailReturnFocus = null;
  loadH9Analytics(false);
  return true;
}

function setH9Window(winKey) {
  if (!H9_WINDOW_KEYS.has(winKey) || winKey === state.analyticsWindow) return;
  state.analyticsWindow = winKey;
  state.period = h9PeriodForWindow(winKey);
  state.h9Hover = null;
  state.h9Pinned = null;
  state.h9DetailHover = null;
  state.h9DetailPinned = null;
  updatePeriodIndicator();
  renderH9Ranges();
  renderUsageLeaders();
  if (apiHas("save_analytics_window")) {
    window.pywebview.api.save_analytics_window(winKey);
  } else if (apiHas("save_period")) {
    window.pywebview.api.save_period(state.period);
  }
  if (state.h9View === "detail" && state.h9Entity) {
    const { kind, key, tool } = state.h9Entity;
    openH9Detail(kind, key, { preserveFocus: true, tool });
  } else if (!H9_MAIN_WINDOWS.has(winKey) && state.report && !usageScopeChanging) {
    loadH9Analytics(true, { fromSwitch: true });
  } else {
    loadUsage(false, true, { fromSwitch: true });
  }
}

function setH9Tool(toolKey) {
  const next = String(toolKey || "all").trim() || "all";
  if (next === state.tool) return;
  state.tool = next;
  state.providerFilter = "all";
  renderUsageLeaders();
  state.h9Hover = null;
  state.h9Pinned = null;
  renderH9ToolBar(state.h9Summary);
  h9SyncHeroFromFilter();
  if (h9NeedsSummary()) loadH9Analytics(false, { fromSwitch: true });
  else {
    showAnalysisNotice();
    state.h9Deferred = true;
    document.getElementById("h9AnalyticsSection").hidden = true;
  }
}

/* One stop per timeline. Use the same keyboard and pointer behaviour on
   the overview and its drill-down, including when the data is refreshed. */
function bindTimeline(hits, detail) {
  const hover = detail ? "h9DetailHover" : "h9Hover";
  const pinned = detail ? "h9DetailPinned" : "h9Pinned";
  const key = detail ? "h9DetailHit" : "h9Hit";
  const paint = () => {
    if (detail && state.h9EntityData) renderH9DetailHover(state.h9EntityData);
    if (!detail && state.h9Summary) renderH9ChartHover(state.h9Summary);
  };
  function inspect(index) {
    if (state[hover] === index) return;
    state[hover] = index;
    paint();
  }
  hits.addEventListener("pointermove", e => {
    const button = e.target.closest(".h9-hit");
    if (button && state[pinned] == null) inspect(Number(button.dataset[key]));
  });
  hits.addEventListener("pointerleave", () => inspect(null));
  hits.addEventListener("focusin", e => {
    const button = e.target.closest(".h9-hit");
    if (!button) return;
    const previous = hits.querySelector('[tabindex="0"]');
    if (previous && previous !== button) previous.tabIndex = -1;
    button.tabIndex = 0;
    if (button.matches(":focus-visible")) inspect(Number(button.dataset[key]));
  });
  hits.addEventListener("focusout", e => {
    if (!hits.contains(e.relatedTarget)) inspect(null);
  });
  hits.addEventListener("click", e => {
    const button = e.target.closest(".h9-hit");
    if (!button) return;
    const index = Number(button.dataset[key]);
    state[pinned] = state[pinned] === index ? null : index;
    state[hover] = null;
    paint();
  });
  hits.addEventListener("keydown", e => {
    const button = e.target.closest(".h9-hit");
    if (!button || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === "Escape" && (state[pinned] != null || state[hover] != null)) {
      e.preventDefault();
      e.stopPropagation();
      state[hover] = state[pinned] = null;
      paint();
      return;
    }
    const index = Number(button.dataset[key]);
    const last = hits.children.length - 1;
    const next = { ArrowLeft: Math.max(0, index - 1), ArrowRight: Math.min(last, index + 1),
      Home: 0, End: last }[e.key];
    if (next == null) return;
    e.preventDefault();
    if (state[pinned] != null) state[pinned] = next;
    hits.children[next].focus();
    inspect(next);
  });
}

function bindH9Events() {
  const moreBtn = document.getElementById("h9MoreRangeBtn");
  const detailRangeBtn = document.getElementById("h9DetailRangeBtn");
  moreBtn?.addEventListener("click", () => openH9RangePopover("h9MoreRangeBtn", false));
  detailRangeBtn?.addEventListener("click", () => openH9RangePopover("h9DetailRangeBtn", true));
  [
    [moreBtn, "h9MoreRangeBtn", false],
    [detailRangeBtn, "h9DetailRangeBtn", true]
  ].forEach(([el, id, includeMain]) => {
    el?.addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        const pop = document.getElementById("h9RangePopover");
        if (!pop?.classList.contains("open")) openH9RangePopover(id, includeMain);
        else (pop.querySelector(".scope-opt.selected") || pop.querySelector(".scope-opt"))?.focus();
      }
    });
  });
  document.getElementById("h9RangeBackdrop")?.addEventListener("click", () => closeH9RangePopover(true));
  const rPop = document.getElementById("h9RangePopover");
  if (rPop) {
    rPop.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-h9-window]");
      if (!btn) return;
      const win = btn.dataset.h9Window;
      closeH9RangePopover(true);
      setH9Window(win);
    });
    rPop.addEventListener("keydown", (e) => {
      const opts = Array.from(rPop.querySelectorAll(".scope-opt"));
      const at = opts.indexOf(document.activeElement);
      let next = -1;
      if (e.key === "ArrowDown") next = (at + 1) % opts.length;
      else if (e.key === "ArrowUp") next = (at - 1 + opts.length) % opts.length;
      else if (e.key === "Home") next = 0;
      else if (e.key === "End") next = opts.length - 1;
      else if (e.key === "Tab") { e.preventDefault(); closeH9RangePopover(true); return; }
      if (next >= 0) {
        e.preventDefault();
        opts[next].focus();
      }
    });
  }

  const toolBar = document.getElementById("h9ToolBar");
  if (toolBar) {
    toolBar.addEventListener("click", (e) => {
      const drill = e.target.closest("[data-h9-drill-tool]");
      if (drill) {
        openH9Detail("tool", drill.dataset.h9DrillTool, { triggerEl: drill });
        return;
      }
      const btn = e.target.closest("[data-h9-tool]");
      if (btn) setH9Tool(btn.dataset.h9Tool);
    });
  }

  document.getElementById("h9ChartMode")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-mode]");
    if (!btn || btn.dataset.mode === state.h9Mode) return;
    state.h9Mode = btn.dataset.mode;
    if (state.h9Summary) renderH9Chart(state.h9Summary);
  });

  bindTimeline(document.getElementById("h9ChartHits"), false);

  document.getElementById("h9MixToggle")?.addEventListener("click", () => {
    state.h9MixOpen = !state.h9MixOpen;
    if (state.h9Summary) renderH9MixAndPrices(state.h9Summary);
  });

  document.getElementById("findUnpriced").addEventListener("click", () => {
    document.getElementById("modelQuery").value = "";
    state.h9OnlyUnpriced = true;
    state.h9ModelsExpanded = false;
    updateModelResults();
    document.getElementById("unpricedOnly").focus({ preventScroll: true });
    document.getElementById("h9ModelsCard").scrollIntoView({ block: "start" });
  });
  document.getElementById("h9ModelHead")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-h9-sort]");
    if (!btn) return;
    modelSort(btn.dataset.h9Sort);
  });
  document.getElementById("modelSort").addEventListener("change", e => {
    const key = e.target.value;
    modelSort(key, key === "name" || key === "toolKey" ? 1 : -1);
  });
  document.getElementById("modelDirection").addEventListener("click", () => modelSort(state.h9SortKey));
  const query = document.getElementById("modelQuery");
  query.addEventListener("input", () => {
    state.h9ModelsExpanded = false;
    updateModelResults();
  });
  query.addEventListener("keydown", e => {
    if (e.key === "Escape" && query.value) {
      e.preventDefault();
      query.value = "";
      updateModelResults();
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      document.querySelector("#h9ModelBody .h9-model-row")?.focus();
    }
  });
  document.getElementById("unpricedOnly").addEventListener("click", () => {
    state.h9OnlyUnpriced = !state.h9OnlyUnpriced;
    state.h9ModelsExpanded = false;
    updateModelResults();
  });
  document.getElementById("resetModels").addEventListener("click", () => {
    state.h9OnlyUnpriced = false;
    state.h9ModelsExpanded = false;
    query.value = "";
    updateModelResults();
    query.focus({ preventScroll: true });
  });
  document.getElementById("showMoreModels").addEventListener("click", () => {
    state.h9ModelsExpanded = !state.h9ModelsExpanded;
    updateModelResults();
    const buttons = document.querySelectorAll("#h9ModelBody .h9-model-row");
    const next = state.h9ModelsExpanded ? buttons[MODEL_PREVIEW_ROWS] : query;
    next?.focus({ preventScroll: true });
    next?.scrollIntoView({ block: "nearest" });
  });
  document.addEventListener("keydown", e => {
    if (!(e.ctrlKey || e.metaKey) || e.altKey || e.key.toLowerCase() !== "f") return;
    if (state.settingsOpen || state.diagnosticsOpen || state.h9View === "detail" || h9ActiveTab() !== "spend" ||
        !query.getClientRects().length || document.querySelector(".scope-popover.open")) return;
    e.preventDefault();
    query.focus();
    query.select();
  });

  const handleEntityTrigger = (e) => {
    const el = e.target.closest("[data-h9-entity-kind]");
    if (!el) return;
    openH9Detail(el.dataset.h9EntityKind, el.dataset.h9EntityKey, { triggerEl: el, tool: el.dataset.h9EntityTool });
  };
  document.getElementById("h9LegendCards")?.addEventListener("click", handleEntityTrigger);
  document.getElementById("h9ModelBody")?.addEventListener("click", handleEntityTrigger);
  document.getElementById("h9ModelBody")?.addEventListener("keydown", (e) => {
    const el = e.target.closest(".h9-model-row");
    if (!el) return;
    if (e.key === "Enter") {
      e.preventDefault();
      if (!e.repeat) el.click();
    } else if (e.key === "ArrowUp" || e.key === "ArrowDown") {
      e.preventDefault();
      const next = e.key === "ArrowUp" ? el.previousElementSibling || query : el.nextElementSibling || document.getElementById("showMoreModels");
      if (!next.hidden) next.focus();
    }
  });

  const heat = document.getElementById("h9Heatmap");
  if (heat) {
    heat.addEventListener("pointerenter", (e) => {
      const btn = e.target.closest(".h9-heat-cell");
      if (btn) h9ApplyHeatCell(btn);
    }, true);
    const selectHour = (e) => {
      const btn = e.target.closest(".h9-heat-cell");
      if (!btn) return;
      const previous = heat.querySelector('[tabindex="0"]');
      if (previous && previous !== btn) previous.tabIndex = -1;
      btn.tabIndex = 0;
      state.h9HeatFocus = Number(btn.dataset.h9HeatIdx);
      h9ApplyHeatCell(btn);
    };
    heat.addEventListener("focusin", selectHour);
    heat.addEventListener("click", selectHour);
    heat.addEventListener("keydown", (e) => {
      const btn = e.target.closest(".h9-heat-cell");
      if (!btn) return;
      const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -24, ArrowDown: 24 }[e.key];
      if (!step && e.key !== "Home" && e.key !== "End") return;
      e.preventDefault();
      const cells = Array.from(heat.querySelectorAll(".h9-heat-cell"));
      const cur = Number(btn.dataset.h9HeatIdx || 0);
      let day = Math.floor(cur / 24);
      let hr = cur % 24;
      if (e.key === "Home" || e.key === "End") {
        hr = e.key === "Home" ? 0 : 23;
        if (e.ctrlKey || e.metaKey) day = e.key === "Home" ? 0 : 6;
      } else if (step === -1 || step === 1) hr = Math.max(0, Math.min(23, hr + step));
      else day = Math.max(0, Math.min(6, day + step / 24));
      const next = Math.max(0, Math.min(cells.length - 1, day * 24 + hr));
      cells[next]?.focus();
    });
  }

  document.getElementById("h9DetailBack")?.addEventListener("click", () => closeH9Detail(true));

  bindTimeline(document.getElementById("h9DetailHits"), true);
}

bindH9Events();
