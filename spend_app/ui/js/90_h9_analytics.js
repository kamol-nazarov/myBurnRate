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
  const pk = String(providerKey || "").toLowerCase();
  const tk = String(toolKey || "").toLowerCase();
  if (!tk || tk === "all") return true;
  if (pk === tk) return true;
  if (tk === "claude-code" && pk.startsWith("claude")) return true;
  if (tk === "opencode" && pk.startsWith("opencode")) return true;
  if (tk === "codex" && pk.startsWith("codex")) return true;
  return pk.startsWith(tk + "-");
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
  if (!state.report || !apiHas("fetch_analytics_summary")) return;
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
  list.querySelectorAll(".provider-item").forEach(item => {
    item.hidden = !!(activeTool && !h9MatchToolKey(item.dataset.key, activeTool));
  });
  if (!activeTool && !moreActive) {
    paintHeroText(report, false);
    paintSummary(report);
  } else {
    const summary = filteredHeroSummary();
    /* Without the since-midnight figures (a hub that does not send them yet) a
       filtered Today holds the last 24 hours, so it is not titled Today. */
    const lastDay = !moreActive && state.period === "today" && summary?.window?.key === "1d";
    document.getElementById("heroTitle").textContent = moreActive
      ? (H9_WINDOW_TITLES[state.analyticsWindow] || "Spend")
      : lastDay
        ? "Last 24 hours"
        : (({ today: "Today", week: "Last 7 days", month: "This month", all: "All time" })[state.period] || "Spend");
    if (!summary && moreActive) {
      if (redrawChart) renderChart(false);
      return;
    }
    const totals = summary?.totals;
    if (heroAnimId) { cancelAnimationFrame(heroAnimId); heroAnimId = 0; }
    const records = Number(totals?.records || 0);
    const val = h9Finite(totals?.trackedValue) ?? h9Finite(totals?.knownValue);
    if (val != null) state.displayedUsd = val;
    document.getElementById("heroValue").textContent =
      totals && records === 0 ? "$0.00" : h9Usd(val);
    document.getElementById("subtotalPill").style.display =
      records > 0 && totals?.trackedValue == null && val != null ? "" : "none";
    if (activeTool) {
      document.getElementById("heroTokens").textContent = totals ? `${fmtTokens(totals.tokens || 0)} tokens` : "—";
      const toolObj = state.h9KnownTools.find(t => t.key === activeTool);
      document.getElementById("heroTokensContext").textContent = `filtered to ${toolObj?.name || activeTool}`;
    } else if (totals && records === 0) {
      document.getElementById("heroTokens").textContent = "No usage recorded this period";
      document.getElementById("heroTokensContext").textContent = "";
    } else {
      const sumTools = (summary?.tools || []).filter(t => !t.organization);
      const count = sumTools.length || getNormalizedProviders(report).filter(p => !p.organization).length;
      document.getElementById("heroTokens").textContent = totals ? `${fmtTokens(totals.tokens || 0)} tokens` : "—";
      document.getElementById("heroTokensContext").textContent = count
        ? `across ${count} ${count === 1 ? "provider" : "providers"}`
        : "";
    }
    document.getElementById("metricCache").textContent = totals?.cacheReusePct == null
      ? "—"
      : `${Math.round(Number(totals.cacheReusePct))}%`;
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
      if (state.machine !== "all") {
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
    return `<button type="button" class="h9-tool-pill ${on ? "active" : ""}" role="radio" aria-checked="${on}" data-h9-tool="${esc(item.key)}">${dot}<span>${esc(item.name)}</span></button>`;
  }).join("");
  if (state.tool && state.tool !== "all") {
    html += `<button type="button" class="h9-drill-btn" data-h9-drill-tool="${esc(state.tool)}">Detail &#8594;</button>`;
  }
  if (bar._lastMarkup !== html || !bar.childElementCount) {
    bar.innerHTML = html;
    bar._lastMarkup = html;
  }
}


function h9MixItem(rows, key) {
  return (rows || []).find(item => item.key === key);
}

function renderH9Coverage(data) {
  const cov = data.coverage || {};
  const exact = cov.exactProviders || [];
  const derived = cov.derivedProviders || [];
  const unpricedModels = (data.totals?.unpricedModels || []).filter(Boolean);
  // Health contains historical gaps for every scope. The selected window owns this banner.
  const hasUnpriced = unpricedModels.length > 0 || (data.models || []).some(m => m.value == null);
  const banner = document.getElementById("h9CoverageBanner");
  if (!banner) return;
  const titleEl = document.getElementById("h9CoverageTitle");
  const exactEl = document.getElementById("h9CoverageExact");
  const noteEl = document.getElementById("h9CoverageNote");
  const unpricedEl = document.getElementById("h9CoverageUnpriced");

  const st = derived.length || hasUnpriced ? "partial" : exact.length ? "exact" : "quiet";
  banner.dataset.state = st;
  if (hasUnpriced && !exact.length && !derived.length) {
    titleEl.textContent = "Pricing coverage";
  } else if (derived.length || hasUnpriced) {
    titleEl.textContent = "Partial pricing coverage";
  } else if (exact.length) {
    titleEl.textContent = "Exact pricing coverage";
  } else {
    titleEl.textContent = "Pricing coverage";
  }
  exactEl.textContent = exact.length ? "exact: " + exact.join(", ") : "exact: —";
  if (cov.note) {
    noteEl.innerHTML = esc(cov.note).replace(/\u2248/g, "<b>\u2248</b>");
  } else {
    const total = exact.length + derived.length;
    const prefix = total > 0 ? `${exact.length} of ${total} providers publish exact per-token rates. ` : "";
    noteEl.innerHTML = `${prefix}Every figure derived from published rates instead of a billed amount is marked <b>\u2248</b>. Unpriced usage is counted in tokens and never estimated in dollars.`;
  }
  if (unpricedModels.length) {
    const names = unpricedModels.map(m => m.name || m.modelKey || m).filter(Boolean).join(", ");
    unpricedEl.hidden = false;
    unpricedEl.textContent = `Unpriced models in window: ${names}`;
  } else {
    unpricedEl.hidden = true;
    unpricedEl.textContent = "";
  }
  const actionsEl = document.getElementById("h9CoverageActions");
  if (actionsEl) actionsEl.hidden = !hasUnpriced;
}

function renderH9Kpis(data) {
  const t = data.totals || {};
  const mix = data.mix || [];
  const known = h9Finite(t.knownValue);
  const unpriced = Array.isArray(t.unpricedModels) ? t.unpricedModels : [];
  const partial = h9Finite(t.trackedValue) == null && known != null && unpriced.length > 0;
  const tracked = partial ? known : h9Finite(t.trackedValue);
  const priced = h9Finite(t.priced);
  const published = h9Finite(t.publishedRate);
  const mixed = (data.coverage?.derivedProviders || []).length > 0 || (published || 0) > 0;
  const marker = partial ? "\u2248" : (t.trackedValueMarker ?? (tracked == null ? "" : mixed ? "\u2248" : ""));

  document.getElementById("h9KpiTrackedMarker").textContent = marker;
  document.getElementById("h9KpiTrackedVal").textContent = h9Usd(tracked);
  const tChip = document.getElementById("h9KpiTrackedChip");
  const tState = partial ? "partial" : mixed ? "mixed" : tracked == null ? "unknown" : "exact";
  tChip.textContent = tState;
  tChip.className = "h9-chip " + (tState === "exact" ? "good" : (tState === "partial" || tState === "mixed") ? "warn" : "");

  const unpricedRows = unpriced.reduce((s, x) => s + (h9Finite(x.records) || 0), 0);
  const unpricedNames = unpriced.map(x => x.modelKey || x.name).filter(Boolean).join(", ");
  document.getElementById("h9KpiTrackedNote").textContent = partial
    ? `${h9Usd(priced)} priced + ${h9Usd(published)} published-rate · ${h9Num(unpricedRows)} rows unpriced: ${unpricedNames}`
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
  if (hits) hits.querySelectorAll(".h9-hit").forEach((btn, i) => btn.classList.toggle("active", state.h9Pinned === i || (state.h9Hover === i && state.h9Pinned == null)));
  const hoverLabel = document.getElementById("h9HoverLabel");
  const hoverVal = document.getElementById("h9HoverValue");
  if (!bucket) {
    if (tip) tip.hidden = true;
    const tot = data.totals?.tokens;
    if (hoverLabel) hoverLabel.textContent = `${h9WindowLabel(data.window?.key || state.analyticsWindow)} total`;
    if (hoverVal) hoverVal.textContent = fmtTokens(tot);
    return;
  }
  if (hoverLabel) hoverLabel.textContent = bucket.label || "";
  if (hoverVal) hoverVal.textContent = fmtTokens(bucket.total) + " tokens";
  const live = document.getElementById("h9ChartLive");
  if (live) live.textContent = `${bucket.label}, ${fmtTokens(bucket.total)} tokens`;
  if (!tip) return;
  tip.hidden = false;
  const pctLeft = ((idx + 0.5) / Math.max(1, series.length)) * 100;
  tip.style.left = `${pctLeft}%`;
  tip.style.transform = idx < series.length * 0.2 ? "translateX(-10%)" : idx > series.length * 0.8 ? "translateX(-90%)" : "translateX(-50%)";
  const rowsHtml = tools.map(t => {
    const v = h9Finite(bucket.byTool?.[t.key]);
    if (v == null || v <= 0) return "";
    return `<div class="h9-tip-row"><span><i class="h9-swatch-dot" style="background:${h9ColorFor(t.key)}"></i>${esc(t.name || t.key)}</span><strong>${esc(fmtTokens(v))}</strong></div>`;
  }).join("");
  tip.innerHTML = `<div class="h9-tip-head"><span>${esc(bucket.label)}</span><strong>${esc(fmtTokens(bucket.total))}</strong></div><div class="h9-tip-rows">${rowsHtml}</div><div class="h9-tip-hint">${state.h9Pinned != null ? "Pinned · click or Esc to release" : "Click to pin"}</div>`;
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
    if (svg) svg.hidden = true;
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
        const hPct = Math.max(2, (val / scale) * 94);
        return `<div class="h9-seg" style="height:${hPct.toFixed(2)}%;background:${h9ColorFor(t.key)}"></div>`;
      }).join("");
      return `<div class="h9-col">${segs}</div>`;
    }).join("");
  }

  if (svg) {
    svg.hidden = state.h9Mode !== "cumulative";
    const cumMax = Math.max(1, scale);
    const pts = cumVals.map((val, i) => {
      const x = series.length === 1 ? 600 : (i / (series.length - 1)) * 600;
      const y = 16 + (1 - Math.min(1, val / cumMax)) * 198;
      return [x, y];
    });
    const d = pts.map((p, i) => `${i === 0 ? "M" : "L"}${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(" ");
    const lineEl = document.getElementById("h9CumLine");
    const areaEl = document.getElementById("h9CumArea");
    const endEl = document.getElementById("h9CumEnd");
    if (lineEl) lineEl.setAttribute("d", d);
    if (areaEl) areaEl.setAttribute("d", `${d} L600 222 L0 222 Z`);
    const last = pts[pts.length - 1];
    if (endEl && last) {
      endEl.setAttribute("cx", last[0].toFixed(1));
      endEl.setAttribute("cy", last[1].toFixed(1));
    }
  }

  if (hits) {
    hits.innerHTML = series.map((b, i) => {
      const lbl = `${b.label || "Interval"}: ${fmtTokens(b.total)} tokens`;
      return `<button type="button" class="h9-hit" data-h9-hit="${i}" aria-label="${esc(lbl)}"></button>`;
    }).join("");
  }
  renderH9Axis(axis, series);

  if (legend) {
    if (!tools.length) {
      legend.innerHTML = `<p class="h9-empty">No tools in this window.</p>`;
    } else {
      const totalTok = tools.reduce((s, t) => s + (h9Finite(t.tokens) || 0), 0);
      legend.innerHTML = tools.map(t => {
        const share = totalTok > 0 ? Math.max(6, Math.round(((h9Finite(t.tokens) || 0) / totalTok) * 100)) : 0;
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
    ? `Output is ${h9Pct(output.share)} of measured volume and the highest-rate class. Cached input carries ${h9Pct(cached?.share)} at a fraction of fresh input.`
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
    const share = Math.max(4, Math.round((r.rate / Math.max(leader.rate, 0.001)) * 100));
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

function renderH9Models(data) {
  const cols = [
    { key: "name", label: "Model", numeric: false },
    { key: "toolKey", label: "Tool", numeric: false },
    { key: "value", label: "Value", numeric: true },
    { key: "tokens", label: "Tokens", numeric: true },
    { key: "cachePct", label: "Cache", numeric: true },
    { key: "runs", label: "Runs", numeric: true }
  ];
  const head = document.getElementById("h9ModelHead");
  head.innerHTML = cols.map(c => {
    const on = state.h9SortKey === c.key;
    const arrow = on ? (state.h9SortDir < 0 ? "\u25bc" : "\u25b2") : "";
    const direction = state.h9SortDir < 0 ? "descending" : "ascending";
    return `<button type="button" class="h9-sort-btn ${c.numeric ? "numeric" : ""} ${on ? "active" : ""}" data-h9-sort="${c.key}" aria-label="Sort by ${esc(c.label)}${on ? ", " + direction : ""}">${esc(c.label)}<span aria-hidden="true">${arrow}</span></button>`;
  }).join("");

  const tools = new Map((data.tools || []).map(t => [t.key, t]));
  const rows = [...(data.models || [])].sort((a, b) => {
    const isStr = state.h9SortKey === "name" || state.h9SortKey === "toolKey";
    const av = isStr ? String(a[state.h9SortKey] || "").toLowerCase() : (h9Finite(a[state.h9SortKey]) ?? -Infinity);
    const bv = isStr ? String(b[state.h9SortKey] || "").toLowerCase() : (h9Finite(b[state.h9SortKey]) ?? -Infinity);
    return av > bv ? state.h9SortDir : av < bv ? -state.h9SortDir : 0;
  });
  const body = document.getElementById("h9ModelBody");
  if (!rows.length) {
    body.innerHTML = `<p class="h9-empty">No models in this window.</p>`;
    return;
  }
  body.innerHTML = rows.map(m => {
    const toolName = tools.get(m.toolKey)?.name || m.toolKey || "";
    const valStr = m.value == null ? "—" : h9MarkedUsd(m.value, m.isExact);
    const tokStr = fmtTokens(m.tokens);
    const cacheStr = h9Pct(m.cachePct);
    const runsStr = h9Num(m.runs);
    const label = `${m.name || m.key} (${toolName}): ${valStr}, ${tokStr} tokens, ${cacheStr} cache`;
    return `<div class="h9-model-row" tabindex="0" role="button" data-h9-entity-kind="model" data-h9-entity-key="${esc(m.key)}" data-h9-entity-tool="${esc(m.toolKey || "")}" aria-label="${esc(label)}">
        <strong>${logoHtml(m.toolKey, "logo-badge logo-mini")}${esc(m.name || m.key)}</strong>
        <span class="h9-card-sub">${esc(toolName)}</span>
        <span class="h9-num">${esc(valStr)}</span>
        <span class="h9-num">${esc(tokStr)}</span>
        <span class="h9-num">${esc(cacheStr)}</span>
        <span class="h9-num">${esc(runsStr)}</span>
      </div>
      <button type="button" class="h9-model-card" data-h9-entity-kind="model" data-h9-entity-key="${esc(m.key)}" data-h9-entity-tool="${esc(m.toolKey || "")}">
        ${logoHtml(m.toolKey, "logo-badge logo-mini")}
        <span class="h9-model-main">
          <strong>${esc(m.name || m.key)}</strong>
          <small>${esc([toolName, `${tokStr} tokens`, `${cacheStr} cache`, `${runsStr} runs`].filter(Boolean).join(" · "))}</small>
        </span>
        <b class="h9-model-val">${esc(valStr)}</b>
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
  document.querySelectorAll("#h9DetailHits .h9-hit").forEach((btn, i) => btn.classList.toggle("active", idx === i));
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
    const h = v > 0 ? Math.max(2, (v / scale) * 94) : 0;
    return `<div class="h9-detail-bar-col"><i style="height:${h.toFixed(2)}%;background:${color}"></i></div>`;
  }).join("");
  document.getElementById("h9DetailHits").innerHTML = series.map((b, i) => `<button type="button" class="h9-hit" data-h9-detail-hit="${i}" aria-label="${esc((b.label || "Interval") + ": " + fmtTokens(b.tokens) + " tokens")}"></button>`).join("");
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
    update("coverage", [data.coverage, data.totals, data.models], renderH9Coverage);
    update("kpis", [data.coverage, data.mix, data.totals], renderH9Kpis);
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
  if (!apiHas("fetch_analytics_summary")) return;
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

async function fetchH9Summary(requestScope, reqId, showErrors, opts) {
  const cached = opts.fromSwitch ? h9SummaryCache.get(requestScope) : null;
  if (state.h9SummaryScope !== requestScope) {
    document.getElementById("h9AnalyticsSection").hidden = true;
  }
  if (cached && (Date.now() - cached.at) < H9_SUMMARY_CACHE_TTL_MS) {
    state.h9SummaryScope = requestScope;
    renderH9Summary(cached.summary);
  } else if (opts.fromSwitch && isMoreWindowActive()) {
    setHeroSwitching(true);
    h9SyncHeroFromFilter(false);
  }
  state.h9InFlight = (state.h9InFlight || 0) + 1;
  try {
    const res = await window.pywebview.api.fetch_analytics_summary(state.analyticsWindow, state.tool || "all", state.machine || "all", false);
    if (reqId !== state.h9Request || requestScope !== h9ScopeKey()) return;
    if (res && res.ok && res.summary) {
      state.h9SummaryScope = requestScope;
      state.h9Deferred = !!state.diagnosticsOpen;
      rememberClientView(h9SummaryCache, requestScope, { at: Date.now(), summary: res.summary });
      renderH9Summary(res.summary);
    } else if (showErrors && res && res.error) {
      showToast(res.error);
    }
  } catch (err) {
    if (showErrors && reqId === state.h9Request && requestScope === h9ScopeKey()) showToast("Analytics could not be loaded");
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
    if (!res?.ok || !res.entity) {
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
  if (apiHas("save_analytics_window")) {
    window.pywebview.api.save_analytics_window(winKey);
  } else if (apiHas("save_period")) {
    window.pywebview.api.save_period(state.period);
  }
  if (state.h9View === "detail" && state.h9Entity) {
    const { kind, key, tool } = state.h9Entity;
    openH9Detail(kind, key, { preserveFocus: true, tool });
  } else if (!H9_MAIN_WINDOWS.has(winKey) && state.report) {
    loadH9Analytics(true, { fromSwitch: true });
  } else {
    loadUsage(false, true, { fromSwitch: true });
  }
}

function setH9Tool(toolKey) {
  const next = String(toolKey || "all").trim() || "all";
  if (next === state.tool) return;
  state.tool = next;
  state.h9Hover = null;
  state.h9Pinned = null;
  renderH9ToolBar(state.h9Summary);
  h9SyncHeroFromFilter();
  loadH9Analytics(false);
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

  const hits = document.getElementById("h9ChartHits");
  if (hits) {
    hits.addEventListener("pointermove", (e) => {
      const btn = e.target.closest("[data-h9-hit]");
      if (!btn || state.h9Pinned != null) return;
      const idx = Number(btn.dataset.h9Hit);
      if (state.h9Hover !== idx) {
        state.h9Hover = idx;
        if (state.h9Summary) renderH9ChartHover(state.h9Summary);
      }
    });
    hits.addEventListener("pointerleave", () => {
      if (state.h9Hover != null) {
        state.h9Hover = null;
        if (state.h9Summary) renderH9ChartHover(state.h9Summary);
      }
    });
    hits.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-h9-hit]");
      if (!btn) return;
      const idx = Number(btn.dataset.h9Hit);
      state.h9Pinned = state.h9Pinned === idx ? null : idx;
      if (state.h9Summary) renderH9ChartHover(state.h9Summary);
    });
    hits.addEventListener("keydown", (e) => {
      const btn = e.target.closest("[data-h9-hit]");
      if (!btn) return;
      const all = Array.from(hits.querySelectorAll("[data-h9-hit]"));
      const cur = all.indexOf(btn);
      if (e.key === "ArrowLeft" && cur > 0) {
        e.preventDefault();
        all[cur - 1].focus();
        state.h9Hover = cur - 1;
        if (state.h9Summary) renderH9ChartHover(state.h9Summary);
      } else if (e.key === "ArrowRight" && cur < all.length - 1) {
        e.preventDefault();
        all[cur + 1].focus();
        state.h9Hover = cur + 1;
        if (state.h9Summary) renderH9ChartHover(state.h9Summary);
      }
    });
  }

  document.getElementById("h9MixToggle")?.addEventListener("click", () => {
    state.h9MixOpen = !state.h9MixOpen;
    if (state.h9Summary) renderH9MixAndPrices(state.h9Summary);
  });

  document.getElementById("h9ModelHead")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-h9-sort]");
    if (!btn) return;
    const key = btn.dataset.h9Sort;
    state.h9SortDir = state.h9SortKey === key ? -state.h9SortDir : -1;
    state.h9SortKey = key;
    if (state.h9Summary) h9KeepPosition(() => renderH9Models(state.h9Summary));
  });

  const handleEntityTrigger = (e) => {
    const el = e.target.closest("[data-h9-entity-kind]");
    if (!el) return;
    openH9Detail(el.dataset.h9EntityKind, el.dataset.h9EntityKey, { triggerEl: el, tool: el.dataset.h9EntityTool });
  };
  document.getElementById("h9LegendCards")?.addEventListener("click", handleEntityTrigger);
  document.getElementById("h9ModelBody")?.addEventListener("click", handleEntityTrigger);
  document.getElementById("h9ModelBody")?.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    const el = e.target.closest("[data-h9-entity-kind]");
    if (!el) return;
    e.preventDefault();
    openH9Detail(el.dataset.h9EntityKind, el.dataset.h9EntityKey, { triggerEl: el, tool: el.dataset.h9EntityTool });
  });

  const heat = document.getElementById("h9Heatmap");
  if (heat) {
    heat.addEventListener("pointerenter", (e) => {
      const btn = e.target.closest(".h9-heat-cell");
      if (btn) h9ApplyHeatCell(btn);
    }, true);
    heat.addEventListener("click", (e) => {
      const btn = e.target.closest(".h9-heat-cell");
      if (btn) h9ApplyHeatCell(btn);
    });
    heat.addEventListener("keydown", (e) => {
      const btn = e.target.closest(".h9-heat-cell");
      if (!btn) return;
      const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -24, ArrowDown: 24 }[e.key];
      if (!step) return;
      e.preventDefault();
      const cells = Array.from(heat.querySelectorAll(".h9-heat-cell"));
      const cur = Number(btn.dataset.h9HeatIdx || 0);
      let day = Math.floor(cur / 24);
      let hr = cur % 24;
      if (step === -1 || step === 1) hr = Math.max(0, Math.min(23, hr + step));
      else day = Math.max(0, Math.min(6, day + step / 24));
      const next = Math.max(0, Math.min(cells.length - 1, day * 24 + hr));
      cells.forEach(c => { c.tabIndex = -1; });
      if (cells[next]) {
        state.h9HeatFocus = next;
        cells[next].tabIndex = 0;
        cells[next].focus();
        h9ApplyHeatCell(cells[next]);
      }
    });
  }

  document.getElementById("h9DetailBack")?.addEventListener("click", () => closeH9Detail(true));

  const dHits = document.getElementById("h9DetailHits");
  if (dHits) {
    dHits.addEventListener("pointermove", (e) => {
      const btn = e.target.closest("[data-h9-detail-hit]");
      if (!btn || state.h9DetailPinned != null) return;
      state.h9DetailHover = Number(btn.dataset.h9DetailHit);
      if (state.h9EntityData) renderH9DetailHover(state.h9EntityData);
    });
    dHits.addEventListener("pointerleave", () => {
      if (state.h9DetailHover != null) {
        state.h9DetailHover = null;
        if (state.h9EntityData) renderH9DetailHover(state.h9EntityData);
      }
    });
    dHits.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-h9-detail-hit]");
      if (!btn) return;
      const idx = Number(btn.dataset.h9DetailHit);
      state.h9DetailPinned = state.h9DetailPinned === idx ? null : idx;
      if (state.h9EntityData) renderH9DetailHover(state.h9EntityData);
    });
  }
}

bindH9Events();
