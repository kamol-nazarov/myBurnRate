function setHeroValue(value) {
  const el = document.getElementById("heroValue");
  const long = String(value.length > 9);
  if (el.dataset.long !== long) el.dataset.long = long;
  el.textContent = value;
}

/* Smooth animated hero number counter */
let heroAnimId = 0;
function animateHeroNumber(targetVal, hasEvents, unavailable) {
  cancelAnimationFrame(heroAnimId);
  if (unavailable) {
    setHeroValue("Unavailable");
    return;
  }
  /* Usage with no priced value is unknown, not a measured $0.00: print what the
     non-animated branch of paintHeroText prints, and do not count toward zero. */
  if (hasEvents && (targetVal === null || targetVal === undefined)) {
    state.displayedUsd = 0;
    setHeroValue(fmtMoney(targetVal));
    return;
  }
  const end = hasEvents && Number.isFinite(Number(targetVal)) ? Math.max(0, Number(targetVal)) : 0;
  const start = Number.isFinite(state.displayedUsd) ? state.displayedUsd : end;
  if (prefersReducedMotion() || Math.abs(end - start) < 0.01) {
    state.displayedUsd = end;
    setHeroValue(fmtMoney(end));
    return;
  }
  const t0 = performance.now();
  const dur = 320;
  function step(now) {
    const p = Math.min(1, Math.max(0, (now - t0) / dur));
    const eased = 1 - Math.pow(1 - p, 3);
    const cur = start + (end - start) * eased;
    state.displayedUsd = cur;
    setHeroValue(fmtMoney(cur));
    if (p < 1) {
      heroAnimId = requestAnimationFrame(step);
    } else {
      state.displayedUsd = end;
      setHeroValue(fmtMoney(end));
    }
  }
  heroAnimId = requestAnimationFrame(step);
}

/* Limit Bézier control points to their interval. A flat running total must stay flat. */
function smoothPath(pts) {
  if (!pts.length) return "";
  if (pts.length === 1) return `M ${pts[0][0]} ${pts[0][1]}`;
  let d = `M ${pts[0][0].toFixed(1)} ${pts[0][1].toFixed(1)}`;
  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[Math.max(0, i - 1)];
    const p1 = pts[i];
    const p2 = pts[i + 1];
    const p3 = pts[Math.min(pts.length - 1, i + 2)];
    const cp1x = p1[0] + (p2[0] - p0[0]) / 6;
    const slope = (p2[1] - p1[1]) / 2;
    const clamp = delta => Math.max(Math.min(0, slope), Math.min(Math.max(0, slope), delta));
    const cp1y = p1[1] + clamp((p2[1] - p0[1]) / 6);
    const cp2x = p2[0] - (p3[0] - p1[0]) / 6;
    const cp2y = p2[1] - clamp((p3[1] - p1[1]) / 6);
    d += ` C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)}, ${cp2x.toFixed(1)} ${cp2y.toFixed(1)}, ${p2[0].toFixed(1)} ${p2[1].toFixed(1)}`;
  }
  return d;
}

/* Only a timeline the tracker measured is drawn. An older hub that sends no
   series gets an explicit "No timeline" state rather than an invented curve. */
function getSeriesPoints(report) {
  if (report && Array.isArray(report.series) && report.series.length >= 2) {
    return report.series;
  }
  return [];
}

const H9_WINDOW_TITLES = {
  "15m": "Last 15 min",
  "30m": "Last 30 min",
  "1h": "Last hour",
  "3h": "Last 3 hours",
  "6h": "Last 6 hours",
  "12h": "Last 12 hours",
  "1d": "Today",
  "1w": "Last 7 days",
  "1mo": "Last 30 days",
  "mtd": "This month",
  "ytd": "Year to date",
  "all": "All time"
};

function isMoreWindowActive() {
  return !!(
    typeof H9_MAIN_WINDOWS !== "undefined" &&
    apiHas("fetch_analytics_summary") &&
    state.analyticsWindow &&
    !H9_MAIN_WINDOWS.has(state.analyticsWindow)
  );
}

function h9ScopeKey() {
  return JSON.stringify([state.analyticsWindow, state.machine, state.tool || "all",
    state.report?.scope === "local-fallback" ? "local-fallback" : "requested"]);
}

/* The summary behind the headline while a tool or a More range is selected.
   Today's headline starts at local midnight, but its summary is the 1d range,
   the last 24 hours. A tool-filtered 1d summary therefore carries that tool's
   figures since midnight in `today`, and the headline reads those. A hub that
   does not send them yet leaves the 24-hour figures, which the title names. */
function filteredHeroSummary() {
  const wantsSummary = state.tool !== "all" || isMoreWindowActive();
  const summary = wantsSummary && state.h9SummaryScope === h9ScopeKey()
    ? state.h9Summary
    : null;
  if (summary?.today && state.analyticsWindow === "1d") {
    return { ...summary.today, displayTimezone: summary.displayTimezone };
  }
  return summary;
}

function filteredHeroSeries(summary) {
  let tokens = 0;
  let value = 0;
  let hasPricedUsage = false;
  let complete = true;
  const buckets = summary?.series || [];
  const hasPricing = buckets.some(bucket => Object.hasOwn(bucket, "bucketUsd"));
  return buckets.map(bucket => {
    const bucketTokens = Number(bucket.total || 0);
    const bucketUsd = h9Finite(bucket.bucketUsd);
    tokens += bucketTokens;
    if (bucketUsd != null) {
      value += bucketUsd;
      hasPricedUsage ||= bucketTokens > 0 || bucketUsd !== 0;
    }
    complete &&= bucket.bucketUsdComplete !== false && bucketUsd != null;
    return {
      label: bucket.label,
      tokens: bucketTokens,
      cumulativeTokens: tokens,
      bucketUsd,
      cumulativeUsd: hasPricing && (!tokens || hasPricedUsage) ? value : null,
      cumulativeUsdComplete: complete
    };
  });
}

/* No recorded usage at all: nothing to plot, so draw an honest flat baseline instead of a synthetic climb. */
function reportIsEmpty(data) {
  if (!data || data.scope === "unavailable") return false;
  const total = data.total || {};
  return Number(total.events || 0) === 0 && Number(total.tokens || 0) === 0 && Number(total.valueUsd || 0) === 0;
}

function renderChart(animate = false) {
  const svg = document.getElementById("chartSvg");
  const wrap = document.getElementById("chartWrap");
  const w = Math.max(104, wrap.clientWidth || 134);
  const h = Math.max(38, wrap.clientHeight || 44);
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);

  const scope = JSON.stringify([state.period, h9ScopeKey()]);
  if (wrap._chartScope !== scope) {
    wrap._chartScope = scope;
    wrap._scrubIdx = null;
  }
  const filtered = state.tool !== "all" || isMoreWindowActive();
  const summary = filteredHeroSummary();
  // Never leave the previous filter's inspection points under a new heading.
  const pending = filtered && !summary;
  const flat = filtered
    ? !!summary?.totals && Number(summary.totals.records || 0) === 0
    : reportIsEmpty(state.report);
  const measured = flat ? [] : filtered ? filteredHeroSeries(summary) : getSeriesPoints(state.report);
  const hasValue = filtered
    ? measured.some(p => p.cumulativeUsd != null && (p.cumulativeTokens > 0 || p.cumulativeUsd !== 0))
    : state.report?.total?.valueUsd != null && measured.some(p => h9Finite(p.cumulativeUsd) != null);
  const hasTokens = measured.some(p => h9Finite(p.cumulativeTokens) > 0);
  const noSeries = !flat && !pending && !!state.report && state.report.scope !== "unavailable" &&
    (measured.length < 2 || (!hasTokens && !hasValue));
  wrap.classList.toggle("no-series", noSeries);
  const hasUsd = hasValue && (state.chartUnit !== "tokens" || !hasTokens);
  wrap._hasValue = hasValue;
  wrap._unit = hasUsd ? "usd" : "tokens";
  const usable = !pending && !flat && !noSeries && measured.length >= 2 && (hasValue || hasTokens);
  wrap.tabIndex = usable ? 0 : -1;
  wrap.setAttribute("aria-label", usable ?
    (hasUsd ? "API-equivalent value." : "Measured tokens.") +
    " Bars show each interval. Line shows the total so far. Scales are independent. Use left and right arrows to inspect." :
    flat ? "No usage in this period" : "No timeline available");
  document.getElementById("chartUnit").hidden = !usable;
  document.getElementById("chartKey").hidden = !usable;
  document.getElementById("chartUnit").querySelectorAll("button").forEach(button => {
    const dollar = button.dataset.chartUnit === "usd";
    button.disabled = dollar ? !hasValue : !hasTokens;
    button.setAttribute("aria-pressed", String(button.dataset.chartUnit === wrap._unit));
  });
  paintChartAxis(usable ? measured : [], summary);
  const chartData = JSON.stringify([scope, w, h, flat, hasUsd, hasValue, measured]);
  if (!animate && wrap._renderedData === chartData && svg.childElementCount) {
    if (wrap._scrubIdx != null) scrubTo(wrap._scrubIdx);
    return;
  }
  wrap._renderedData = chartData;
  if (!flat && !usable) {
    svg.innerHTML = `
      <line x1="5" y1="${h - 3}" x2="${w - 5}" y2="${h - 3}" class="ch-grid" stroke-width="1" stroke-dasharray="2.5 2.5"/>
      <line id="scrubLine" x1="0" y1="0" x2="0" y2="0" style="display:none"/>
      <circle id="scrubDot" cx="0" cy="0" r="0" style="display:none"/>
    `;
    wrap._coords = [];
    wrap._scrubIdx = null;
    return;
  }
  const series = flat ? [{ cumulativeUsd: 0 }, { cumulativeUsd: 0 }] : measured;
  const padX = 5;
  const padTop = 5;
  const padBot = 5;
  const plotW = w - padX * 2;
  const plotH = h - padTop - padBot;

  const vals = series.map(p => Number((hasUsd ? p.cumulativeUsd : p.cumulativeTokens) || 0));
  const maxV = Math.max(...vals, 0.01);
  const minV = 0;

  // Points sit at bar centres so the running-total line lines up with its interval.
  const slot = plotW / series.length;
  const coords = series.map((p, i) => {
    const x = padX + slot * (i + 0.5);
    const norm = (vals[i] - minV) / (maxV - minV);
    const y = padTop + plotH * (1 - norm * 0.92);
    return [x, y, p, i];
  });

  const lineD = smoothPath(coords);
  const first = coords[0];
  const last = coords[coords.length - 1];
  const areaD = `${lineD} L ${last[0].toFixed(1)} ${(h - 3).toFixed(1)} L ${first[0].toFixed(1)} ${(h - 3).toFixed(1)} Z`;
  const buckets = series.map(p => Math.max(0, Number((hasUsd ? p.bucketUsd : p.tokens) || 0)));
  const maxB = Math.max(...buckets, 0);
  const barW = Math.max(1.5, slot * 0.58);
  const bars = maxB > 0 ? buckets.map((v, i) => {
    const bh = (v / maxB) * plotH * 0.92;
    const x = padX + slot * i + (slot - barW) / 2;
    return `<rect class="ch-bar" x="${x.toFixed(1)}" y="${(h - 3 - bh).toFixed(1)}" width="${barW.toFixed(1)}" height="${bh.toFixed(1)}" rx="1.5"/>`;
  }).join("") : "";

  if (flat) {
    svg.innerHTML = `
      <line x1="${padX}" y1="${h - 3}" x2="${w - padX}" y2="${h - 3}" class="ch-grid" stroke-width="1" stroke-dasharray="2.5 2.5"/>
      <line x1="${padX}" y1="${(h - padBot).toFixed(1)}" x2="${w - padX}" y2="${(h - padBot).toFixed(1)}" class="ch-line ch-flat" stroke-width="2" stroke-linecap="round"/>
      <line id="scrubLine" x1="0" y1="0" x2="0" y2="0" style="display:none"/>
      <circle id="scrubDot" cx="0" cy="0" r="0" style="display:none"/>
    `;
    wrap._coords = [];
    wrap._scrubIdx = null;
    return;
  }

  svg.innerHTML = `
    <defs>
      <linearGradient id="heroAreaGrad" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" class="ch-fill-top"/>
        <stop offset="100%" class="ch-fill-bottom"/>
      </linearGradient>
    </defs>
    <line x1="${padX}" y1="${h - 3}" x2="${w - padX}" y2="${h - 3}" class="ch-grid" stroke-width="1" stroke-dasharray="2.5 2.5"/>
    <g class="${animate && !prefersReducedMotion() ? "chart-line-anim" : ""}">
      ${bars}
      <path d="${areaD}" fill="url(#heroAreaGrad)"/>
      <path d="${lineD}" class="ch-line" fill="none" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"/>
    </g>
    <circle id="endDotHalo" class="halo-pulse ch-dot" cx="${last[0].toFixed(1)}" cy="${last[1].toFixed(1)}" r="4.8"/>
    <circle id="endDot" cx="${last[0].toFixed(1)}" cy="${last[1].toFixed(1)}" r="2.8" class="ch-dot ch-dot-ring" stroke-width="1.5"/>
    <line id="scrubLine" x1="0" y1="${padTop - 2}" x2="0" y2="${h - 3}" class="ch-scrub" stroke-width="1.1" style="display:none"/>
    <circle id="scrubDot" cx="0" cy="0" r="3.6" class="ch-dot ch-dot-ring" stroke-width="1.8" style="display:none"/>
  `;

  wrap._coords = coords;
  if (wrap._scrubIdx !== null && wrap._scrubIdx !== undefined) scrubTo(wrap._scrubIdx);
}

function axisStartLabel(report, series, summary) {
  const iso = summary?.window?.from || report?.activeFrom || (state.period !== "all" ? report?.from : null);
  const t = iso ? Date.parse(iso) : NaN;
  if (Number.isFinite(t) && new Date(t).getUTCFullYear() >= 2000) {
    const shortWindow = summary ? H9_SHORT_WINDOWS.has(summary.window?.key) : state.period === "today";
    const opts = shortWindow ? { hour: "numeric", minute: "2-digit" } : { month: "short", day: "numeric" };
    try {
      return new Date(t).toLocaleString([], { ...opts, timeZone: summary?.displayTimezone || report?.timezone || undefined });
    } catch (e) {
      return new Date(t).toLocaleString([], opts);
    }
  }
  return series.length ? String(series[0].label || "") : "";
}

function paintChartAxis(series, summary) {
  const start = document.getElementById("chartAxisStart");
  const end = document.getElementById("chartAxisEnd");
  if (!start || !end) return;
  const show = series.length >= 2;
  start.textContent = show ? axisStartLabel(state.report, series, summary) : "";
  const asOf = summary?.window?.to || summary?.generatedAt || state.report?.generatedAt;
  const time = Date.parse(asOf);
  const stale = Number.isFinite(time) && Date.now() - time >= 5 * 60000;
  if (!show || !stale || state.demo) {
    end.textContent = show ? "Now" : "";
  } else {
    const zone = summary?.displayTimezone || state.report?.timezone || undefined;
    const opts = Date.now() - time >= 86400000 ? { month: "short", day: "numeric" } : { hour: "numeric", minute: "2-digit" };
    try {
      end.textContent = new Date(time).toLocaleString([], { ...opts, timeZone: zone });
    } catch (_) {
      end.textContent = new Date(time).toLocaleString([], opts);
    }
  }
}

/* Inspect one interval: the hero shows the running total through it and what it added. */
function scrubTo(idx) {
  const wrap = document.getElementById("chartWrap");
  const coords = wrap._coords;
  if (!coords || !coords.length || !state.report) return false;
  idx = Math.max(0, Math.min(coords.length - 1, idx));
  wrap._scrubIdx = idx;
  const best = coords[idx];
  const line = document.getElementById("scrubLine");
  const dot = document.getElementById("scrubDot");
  if (line && dot) {
    line.setAttribute("x1", best[0].toFixed(1));
    line.setAttribute("x2", best[0].toFixed(1));
    line.style.display = "";
    dot.setAttribute("cx", best[0].toFixed(1));
    dot.setAttribute("cy", best[1].toFixed(1));
    dot.style.display = "";
  }
  document.querySelectorAll("#chartSvg .ch-bar").forEach((b, i) => b.classList.toggle("on", i === idx));
  const pt = best[2];
  cancelAnimationFrame(heroAnimId);
  const value = fmtMoney(wrap._hasValue ? pt.cumulativeUsd : null);
  const partial = wrap._hasValue && pt.cumulativeUsd != null && pt.cumulativeUsdComplete === false;
  setHeroValue(partial ? "≈" + value : value);
  document.getElementById("heroTokens").textContent = `${fmtTokens(pt.cumulativeTokens)} tokens`;
  const added = wrap._unit === "tokens"
    ? (pt.tokens != null ? ` (+${fmtTokens(pt.tokens)} tokens)` : "")
    : (pt.bucketUsd == null ? "" : ` (+${fmtMoney(Math.max(0, Number(pt.bucketUsd)))})`);
  document.getElementById("heroTokensContext").textContent = `through ${pt.label}${added}`;
  return true;
}

function endScrub() {
  const wrap = document.getElementById("chartWrap");
  if (wrap._scrubIdx === null || wrap._scrubIdx === undefined) return false;
  wrap._scrubIdx = null;
  const line = document.getElementById("scrubLine");
  const dot = document.getElementById("scrubDot");
  if (line) line.style.display = "none";
  if (dot) dot.style.display = "none";
  document.querySelectorAll("#chartSvg .ch-bar.on").forEach(b => b.classList.remove("on"));
  h9SyncHeroFromFilter(false);
  return true;
}

function bindChartScrub() {
  const wrap = document.getElementById("chartWrap");
  wrap._scrubIdx = null;
  document.getElementById("chartUnit").addEventListener("click", e => {
    const button = e.target.closest("[data-chart-unit]");
    if (!button || button.disabled || button.dataset.chartUnit === wrap._unit) return;
    endScrub();
    state.chartUnit = button.dataset.chartUnit;
    renderChart(true);
  });
  wrap.addEventListener("mousemove", (e) => {
    const coords = wrap._coords;
    if (!coords || !coords.length) return;
    const mx = e.clientX - wrap.getBoundingClientRect().left;
    let bestIdx = 0;
    let bestDist = Infinity;
    coords.forEach((c, i) => {
      const d = Math.abs(c[0] - mx);
      if (d < bestDist) { bestDist = d; bestIdx = i; }
    });
    if (wrap._scrubIdx !== bestIdx) scrubTo(bestIdx);
  });
  wrap.addEventListener("mouseleave", endScrub);
  wrap.addEventListener("blur", endScrub);
  wrap.addEventListener("keydown", (e) => {
    const coords = wrap._coords;
    if (!coords || !coords.length) return;
    const cur = wrap._scrubIdx;
    let next = null;
    if (e.key === "ArrowLeft") next = cur === null || cur === undefined ? coords.length - 1 : cur - 1;
    else if (e.key === "ArrowRight") next = cur === null || cur === undefined ? coords.length - 1 : cur + 1;
    else if (e.key === "Home") next = 0;
    else if (e.key === "End") next = coords.length - 1;
    else if (e.key === "Escape" && endScrub()) { e.preventDefault(); e.stopPropagation(); return; }
    if (next !== null) {
      e.preventDefault();
      scrubTo(next);
      announce(["heroValue", "heroTokens", "heroTokensContext"].map(id => document.getElementById(id).textContent).join(", "));
    }
  });
}

function findStoreProfileName(toolKey) {
  const conns = state.settingsData?.connections || [];
  for (const c of conns) {
    const profs = Array.isArray(c.profiles) ? c.profiles : [];
    for (const p of profs) {
      if (p.key === toolKey) return { providerName: c.name, profileName: p.name, plan: p.plan };
    }
  }
  return null;
}

function getNormalizedProviders(data) {
  if (Array.isArray(data.providers) && (data.providers.length || data.providersAuthoritative)) {
    return data.providers;
  }
  const tools = data.tools || [];
  return tools.map(t => {
    let displayName = t.name;
    let badge = t.organization ? "Org API" : "";
    let plan = "API";
    const storeMatch = findStoreProfileName(t.key);
    if (storeMatch && storeMatch.profileName) {
      displayName = storeMatch.providerName || displayName;
      if (!badge && storeMatch.profileName !== "Default") badge = storeMatch.profileName;
      if (storeMatch.plan) plan = storeMatch.plan;
    } else if (!t.organization && typeof t.name === "string" && t.name.includes(" · ")) {
      const idx = t.name.indexOf(" · ");
      displayName = t.name.slice(0, idx).trim();
      if (!badge) badge = t.name.slice(idx + 3).trim();
      plan = "Recorded usage";
    }
    return {
    key: t.key,
    name: displayName,
    badge,
    plan,
    inUse: false,
    isPayg: true,
    organization: !!t.organization,
    remaining: {
      kind: "usage_only",
      headline: fmtMoney(t.valueUsd),
      sub: "API value",
      barPct: 100,
      tone: "muted",
      resetsAt: null,
      summary: `${(t.models || []).length} models`
    },
    burn: {
      dayTokens: state.period === "today" ? Number(t.tokens || 0) : null,
      sessionTokens: null,
      hasSession: false,
      weekTokens: state.period === "week" ? Number(t.tokens || 0) : null,
      weekBasis: state.period === "week" ? "rolling" : null
    },
    windows: [],
    tokens: Number(t.tokens || 0),
    valueUsd: t.valueUsd,
    complete: t.complete,
    input: t.input,
    cached: t.cached,
    writes: t.writes,
    output: t.output,
    unclassified: t.unclassified,
    creditEvents: t.creditEvents,
    credits: t.credits,
    billedCredits: t.billedCredits,
    reasoning: t.reasoning,
    models: t.models || []
  };
  });
}

function paintHeroCredits(total) {
  const credit = document.getElementById("heroCredits");
  const text = creditReading(total);
  credit.hidden = !text;
  if (credit.textContent !== text) credit.textContent = text;
}

function providerCountText(tools) {
  // The list can include idle quota accounts and credit-only providers.
  // Count sources that contributed tokens to this window, including older
  // reports that only supplied the input and output components.
  const count = tools.filter(t => !t.organization &&
    (t.tokens != null ? t.tokens > 0 : [t.input, t.cached, t.writes, t.output].some(n => n > 0))).length;
  return count ? "across " + count + (count === 1 ? " provider" : " providers") : "";
}

function paintHeroText(data, animate = true) {
  const heroSection = document.getElementById("heroSection");
  heroSection.classList.remove("is-loading", "is-first-start");
  heroSection.removeAttribute("aria-busy");
  const total = data.total || {};
  const unavailable = data.scope === "unavailable";
  const hasEvents = Number(total.events || 0) > 0;
  if (animate) {
    animateHeroNumber(total.valueUsd, hasEvents, unavailable);
  } else {
    cancelAnimationFrame(heroAnimId);
    heroAnimId = 0;
    if (!unavailable) {
      state.displayedUsd = hasEvents && Number.isFinite(Number(total.valueUsd))
        ? Math.max(0, Number(total.valueUsd))
        : 0;
    }
    setHeroValue(unavailable ? "Unavailable" : hasEvents ? fmtMoney(total.valueUsd) : "$0.00");
  }
  if (state.tool === "all" && !isMoreWindowActive()) {
    paintHeroCredits(unavailable ? null : total);
    updatePriceDisclosure(!unavailable && hasEvents && total.complete === false, total.valueUsd != null);
  }

  const providers = getNormalizedProviders(data).filter(p => !p.organization);
  const machines = data.machines || [];
  const selectedMachines = data.scope === "local-fallback"
    ? machines.filter(m => m.isLocal)
    : state.machine === "all" ? machines : machines.filter(m => m.id === state.machine);
  const machineCount = Math.max(1, selectedMachines.length);

  if (unavailable) {
    document.getElementById("heroTokens").textContent = "—";
    document.getElementById("heroTokensContext").textContent = "";
  } else if (reportIsEmpty(data)) {
    document.getElementById("heroTokens").textContent = providers.length ? "No usage recorded this period" : "No usage recorded yet";
    document.getElementById("heroTokensContext").textContent = "";
  } else {
    document.getElementById("heroTokens").textContent = total.creditEvents && !total.tokens
      ? "Credit usage" : `${fmtTokens(total.tokens || 0)} tokens`;
    document.getElementById("heroTokensContext").textContent = providerCountText(data.tools?.length ? data.tools : providers);
  }

  let freshness = "Updated just now";
  if (state.demo) {
    freshness = "Sample data";
  } else if (data.generatedAt) {
    const ageSec = Math.max(0, Math.round((Date.now() - Date.parse(data.generatedAt)) / 1000));
    if (!Number.isFinite(ageSec)) freshness = "Update time unknown";
    else if (ageSec >= 86400) freshness = `Updated ${Math.floor(ageSec / 86400)}d ago`;
    else if (ageSec >= 3600) freshness = `Updated ${Math.floor(ageSec / 3600)}h ago`;
    else if (ageSec >= 60) freshness = `Updated ${Math.floor(ageSec / 60)}m ago`;
  }
  const offline = selectedMachines.filter(m => m.online === false).length;
  const syncText = data.scope === "local-fallback" ? "This computer only" :
    `${machineCount} ${machineCount === 1 ? "computer" : "computers"}${offline ? ` (${offline} offline)` : ""}`;
  document.getElementById("heroMeta").textContent = unavailable ? "Usage could not be loaded" : `${syncText} · ${freshness}`;
  document.getElementById("footerStatus").textContent =
    `Click a provider for its tokens and models${data.timezone ? " · " + data.timezone : ""}`;
  document.getElementById("heroTitle").textContent = isMoreWindowActive()
    ? (H9_WINDOW_TITLES[state.analyticsWindow] || "Spend")
    : (({ today: "Today", week: "Last 7 days", month: "This month", all: "All time" })[state.period] || "Spend");

  const warn = data.scope === "unavailable" || data.scope === "local-fallback";
  const badge = document.getElementById("liveBadge");
  badge.classList.remove("pending");
  badge.classList.toggle("warn", warn);
  document.getElementById("liveText").textContent =
    state.demo ? "Sample" :
    data.scope === "unavailable" ? "Offline" :
    data.scope === "local-fallback" ? "Local copy" : "Live";
}
