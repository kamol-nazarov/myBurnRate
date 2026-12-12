/* ---------- Limits: one card per provider or profile, one level bar per limit ---------- */
const LIMIT_NAMES = {
  "5h": "5-hour",
  weekly: "Weekly",
  "weekly-fable": "Fable weekly",
  monthly: "Monthly",
  balance: "Balance",
};
const LIMIT_TAGS = { out: "Out of quota", soon: "About to run out", warn: "Dry before refill" };
function limitName(w) {
  const k = String(w.limitKey || "");
  if (LIMIT_NAMES[k]) return LIMIT_NAMES[k];
  if (k.startsWith("weekly-")) {
    const suffix = k.slice("weekly-".length).replace(/-/g, " ").trim();
    if (suffix) return suffix.replace(/\b\w/g, ch => ch.toUpperCase()) + " weekly";
  }
  return String(w.label || w.shortLabel || "Limit").replace(/\s+window$/i, "");
}

function hoursUntil(iso) {
  const ms = Date.parse(iso || "");
  return Number.isFinite(ms) ? (ms - Date.now()) / 3600000 : null;
}

/* Coarse spans for lane notes: 40m, 2h, 32h, 5d */
function fmtSpan(hours) {
  if (hours < 1 && Math.round(hours * 60) < 60) return `${Math.max(1, Math.round(hours * 60))}m`;
  if (hours < 1) return "1h";
  if (hours < 48) return `${Math.round(hours)}h`;
  return `${Math.round(hours / 24)}d`;
}

/* The forecast's verdict, or null when there is none (no forecast, a stale one, a state we do not know). */
function paceState(w) {
  const pace = w && w.pace && typeof w.pace === "object" ? w.pace : null;
  return pace && (pace.state === "tight" || pace.state === "dry" || pace.state === "safe") ? pace.state : null;
}

/* The forecast, only when it says the window runs dry before it resets. */
function paceOf(w) {
  const state = paceState(w);
  if (state !== "tight" && state !== "dry") return null;
  return Number.isFinite(Number(w.pace.hoursToDry)) ? w.pace : null;
}

/* How old the reading behind a limit is. The service sends readingAge only for sources that say when a
   reading was taken (Claude's cached plan usage can be days old), so most limits have none. An age the
   service does not know stays unknown: it is never shown as a time. */
function readingAge(w) {
  const age = w && w.readingAge && typeof w.readingAge === "object" ? w.readingAge : null;
  if (!age) return null;
  const at = Date.parse(age.observedAt || "");
  if (age.state === "unknown" || !Number.isFinite(at)) {
    return { known: false, flagged: false, hours: null, span: "", text: "reading age unknown" };
  }
  const hours = Math.max(0, (Date.now() - at) / 3600000);
  const span = hours * 60 < 1 ? "just now" : `${fmtSpan(hours)} ago`;
  /* old_in_use: over a day old while the tool is being used, so the number is behind. The service decides;
     a younger reading is only ever given its age, because the cache often goes half an hour unrefreshed in use. */
  return { known: true, flagged: age.state === "old_in_use", hours, span, text: `last reading ${span}` };
}

/* The one age a card states: an old reading on a tool in use first, then an unknown age, then the oldest. */
function cardReadingAge(infos) {
  const ages = infos.filter(i => !i.muted && i.age).map(i => i.age);
  if (!ages.length) return null;
  const oldest = (list) => list.reduce((a, b) => (b.hours > a.hours ? b : a));
  const flagged = ages.filter(a => a.flagged);
  if (flagged.length) return oldest(flagged);
  return ages.find(a => !a.known) || oldest(ages);
}


/* One limit as the card shows it: share left, tone, and the forecast and refill text.
   Tone thresholds are the page's long-standing ones (10% left, or dry within 2h, is "about to run out"). */
function limitInfo(w) {
  const name = limitName(w);
  const key = String(w.limitKey || "");
  const hasPct = !w.unavailable && w.remainingPct !== null && w.remainingPct !== undefined && Number.isFinite(Number(w.remainingPct));
  if (!hasPct) {
    return { key, name, muted: true, why: String(w.reason || "").trim() || "Awaiting reading", rem: null, tone: "", dry: "", reset: "", detail: "" };
  }
  const rem = Math.max(0, Math.min(100, Number(w.remainingPct)));
  const resetH = hoursUntil(w.resetsAt);
  const pace = paceOf(w);
  const hasClock = resetH !== null && resetH > 0;
  const cd = fmtCountdown(w.resetsAt);
  const resetWords = !hasClock ? "" : (cd === "resets soon" ? "resets soon" : `resets in ${cd}`);
  const notes = [];
  let tone = rem <= 10 ? "is-soon" : "";
  let dry = "";
  let reset = resetWords;
  if (w.unit === "credits" && w.remainingCredits !== null && w.remainingCredits !== undefined) {
    notes.push(`${fmtCredits(w.remainingCredits)} cr left`);
  }
  if (!hasClock) {
    if (!pace && (w.runway || w.forecast)) notes.push(w.runway || w.forecast);
  } else if (rem <= 0) {
    tone = "is-soon";
    reset = `out · ${resetWords}`;
    notes.push(`Out · refills in ${fmtSpan(resetH)}`);
  } else if (pace) {
    const hd = Number(pace.hoursToDry);
    tone = (hd <= 2 || rem <= 10) ? "is-soon" : "is-warn";
    dry = `dry in ~${fmtSpan(hd)}`;
    notes.push(`Dry in ~${fmtSpan(hd)}`, `refills in ${fmtSpan(resetH)}`);
  } else {
    notes.push(`Refills in ${fmtSpan(resetH)}`);
    if (w.runway || w.forecast) notes.push(w.runway || w.forecast);
    else if (paceState(w) !== "safe") notes.push("no pace forecast yet");
  }
  const age = readingAge(w);
  if (age) notes.push(age.text);
  return { key, name, muted: false, why: "", rem, tone, dry, reset, detail: notes.join(" · "), age };
}

/* One bar: the limit's short name and share left above a 6px level bar. The forecast stays in the hover title and accessible label. */
function renderLimitBar(info) {
  if (info.muted) {
    const label = `${info.name}: ${info.why}`;
    return `
      <div class="pc-bar is-muted" data-limit="${esc(info.key)}" role="img" aria-label="${esc(label)}" title="${esc(label)}">
        <span class="pc-bl"><span class="pc-bn">${esc(info.name)}</span><b class="pc-bp">—</b></span>
        <span class="pc-track"></span>
      </div>`;
  }
  const label = `${info.name}: ${Math.round(info.rem)}% left${info.detail ? ". " + info.detail : ""}`;
  return `
    <div class="pc-bar ${info.tone}" data-limit="${esc(info.key)}" role="img" aria-label="${esc(label)}" title="${esc(label)}">
      <span class="pc-bl"><span class="pc-bn">${esc(info.name)}</span><b class="pc-bp">${Math.round(info.rem)}%</b></span>
      <span class="pc-track"><i class="pc-fill" style="width:${info.rem.toFixed(1)}%"></i></span>
    </div>`;
}

function fundsRunwayText(prov, w) {
  const f = prov.fundsRunwayInfo;
  if (f && typeof f === "object") {
    if (f.state === "estimate" && Number.isFinite(Number(f.days))) return `runway ~${fmtSpan(Number(f.days) * 24)} at recent pace`;
    if (f.state === "learning") return "runway after a day of readings";
    if (f.state === "idle") return "no recent spend";
  }
  return (w && (w.runway || w.forecast)) || (prov.remaining && prov.remaining.summary) || "";
}

/* Anything to read a limit or a balance from: a measured window, funds, or an older service's headline. */
function hasReading(prov) {
  const measured = (prov.windows || []).some(w => !w.unavailable && (finiteOrNull(w.remainingPct) !== null || (w.unit === "usd" && finiteOrNull(w.remainingUsd) !== null)));
  const kind = prov.remaining && prov.remaining.kind;
  return measured || finiteOrNull(prov.fundsRemainingUsd) !== null || kind === "quota" || kind === "balance";
}

/* The provider's headline limit: the one the service ranked most urgent (urgency.limitKey, the same
   limit that orders the list and the edge tab); the least left when an older service names none. */
function headlineLimit(infos, prov) {
  const measured = infos.filter(i => !i.muted);
  if (!measured.length) return null;
  const key = prov.urgency && prov.urgency.limitKey ? String(prov.urgency.limitKey) : "";
  const named = key ? measured.find(i => i.key === key) : null;
  return named || measured.reduce((a, b) => (b.rem < a.rem ? b : a));
}

const URGENCY_TONE = { out: "is-soon", soon: "is-soon", warn: "is-warn", ok: "is-ok" };
const BALANCE_TONE = { danger: "is-soon", warn: "is-warn", mint: "" };

/* The card's right-hand headline and the line under it, plus its bars and an optional quiet note. */
function cardSummary(prov, windows) {
  if (prov.quotaNote) {
    return { head: "—", tone: "is-muted", sub: "", bars: [], note: String(prov.quotaNote), extra: "", age: null };
  }
  const level = prov.urgency && prov.urgency.level ? String(prov.urgency.level) : "";
  const rem = prov.remaining || {};
  const isBalance = (w) => w.unit === "usd" && w.remainingUsd !== null && w.remainingUsd !== undefined;
  const balWin = windows.find(isBalance);
  const infos = windows.filter(w => !isBalance(w)).map(limitInfo);
  const head = headlineLimit(infos, prov);
  const bars = infos.map(renderLimitBar);
  if (head) {
    const tone = (URGENCY_TONE[level] !== undefined ? URGENCY_TONE[level] : head.tone) || "is-ok";
    /* A provider that also reports a dollar balance keeps it visible, in the quiet line. */
    const extra = balWin ? `${fmtMoney(Number(balWin.remainingUsd))} left` : "";
    return { head: `${Math.round(head.rem)}% left`, tone, sub: head.dry || head.reset, bars, note: "", extra, age: cardReadingAge(infos) };
  }
  if (balWin) {
    const bal = Number(balWin.remainingUsd);
    const t = bal < 1 ? "danger" : bal < 5 ? "warn" : "mint";
    const runway = fundsRunwayText(prov, balWin).replace(/^runway (?=~)/, "");
    return { head: `${fmtMoney(bal)} left`, tone: BALANCE_TONE[t], sub: runway || "balance", bars, note: "" };
  }
  if (infos.length) {
    return { head: "—", tone: "is-muted", sub: infos[0].why, bars, note: "" };
  }
  if (rem.kind === "idle") {
    const why = String(rem.summary || rem.headline || "").trim() || "Awaiting reading";
    const dashed = renderLimitBar({ muted: true, key: "", name: rem.headline || "Idle", why });
    return { head: "—", tone: "is-muted", sub: why, bars: [dashed], note: "" };
  }
  /* Usage-only provider: its own headline, and the explanation as a quiet note. */
  const cd = fmtCountdown(rem.resetsAt);
  const sub = cd ? `${rem.sub || ""} · ${cd}` : (rem.sub || "");
  const text = String(prov.key || "").startsWith("opencode-provider:")
    ? "Usage recorded by OpenCode. No provider allowance is connected."
    : (rem.summary || "Pay-as-you-go telemetry feed — no fixed subscription cap.");
  const t = rem.tone === "danger" ? "is-soon" : rem.tone === "warn" ? "is-warn" : rem.tone === "muted" ? "is-muted" : "";
  return { head: rem.headline || "—", tone: t, sub: sub.replace(/^ · /, ""), bars: [], note: text };
}

const finiteOrNull = (v) => (v !== null && v !== undefined && v !== "" && Number.isFinite(Number(v))) ? Number(v) : null;

/* The service decides the order (provider.displayRank, 0 first) so this window and the tab can never drift apart.
   Without it (an older service) the service's own order stays; a saved custom order always wins. */
function orderProviders(providers) {
  const ranked = !state.providerOrder.length && providers.length > 0 && providers.every(p => finiteOrNull(p.displayRank) !== null);
  if (!ranked) return { list: providers, byUrgency: false };
  const list = providers.map((p, i) => ({ p, i })).sort((a, b) => Number(a.p.displayRank) - Number(b.p.displayRank) || a.i - b.i).map(x => x.p);
  return { list, byUrgency: true };
}

const CALM_LEVELS = new Set(["ok", "balance", "idle"]);
function isCalmProvider(prov) {
  const level = prov.urgency && prov.urgency.level ? String(prov.urgency.level) : "";
  if (!CALM_LEVELS.has(level)) return false;
  const windows = Array.isArray(prov.windows) ? prov.windows : [];
  for (const w of windows) {
    if (w.unit === "usd" || w.unavailable) continue;
    const rem = finiteOrNull(w.remainingPct);
    const resetH = hoursUntil(w.resetsAt);
    if (rem !== null && resetH !== null && resetH > 0 && (rem <= 0 || paceOf(w) || paceState(w) === "safe")) {
      return false;
    }
  }
  return true;
}

function renderLimitGroup(prov, idx, allowCalm = false) {
  const key = String(prov.key || "");
  const isOpen = state.expandedTools.has(key);
  const burn = prov.burn || {};
  const level = prov.urgency && prov.urgency.level ? String(prov.urgency.level) : "";
  const isCalm = allowCalm && isCalmProvider(prov);
  const windows = Array.isArray(prov.windows) ? prov.windows : [];
  const profile = prov.profile ? String(prov.profile) : "";
  const title = prov.name || "Unknown provider";
  /* An older service names the profile only through the badge; keep showing it as a tag. */
  const badge = prov.badge && prov.badge !== profile ? String(prov.badge) : "";
  const badgeCls = (badge === "Primary" || badge === "Org API") ? "acct-tag neutral" : "acct-tag";
  const plan = prov.plan === "PAYG" ? "Pay as you go" : String(prov.plan || "");
  const speedLabels = { standard: "Standard", fast: "Fast", ultrafast: "Ultrafast" };
  const configuredSpeed = prov.key === "codex" && Object.hasOwn(speedLabels, prov.configuredSpeed) ? speedLabels[prov.configuredSpeed] : "";
  const urgencyLabel = LIMIT_TAGS[level] || "";

  const creditMetered = !!burn.creditMetered;
  const dayValue = creditMetered ? burn.dayCredits : burn.dayTokens;
  const hoverSummary = dayValue === null || dayValue === undefined
    ? (creditMetered ? "No credit data for today" : "No token data for today")
    : Number(dayValue) === 0
      ? (creditMetered ? "No credits recorded today" : "No tokens recorded today")
      : creditMetered ? `Today: ${fmtCredits(dayValue)} credits` : `Today: ${fmtTokens(dayValue)} tokens`;
  const summary = cardSummary(prov, windows);
  const creditWin = windows.find(w => w.unit === "credits" && w.remainingCredits !== null && w.remainingCredits !== undefined);
  /* The reading's age is always in the quiet line; an old reading on a tool in use gets its own warning line instead. */
  const age = summary.age || null;
  const oldReading = age && age.flagged ? `Old reading · taken ${age.span}` : "";
  const quiet = [plan, prov.inUse ? "in use" : "", creditWin ? `${fmtCredits(creditWin.remainingCredits)} credits left` : "", summary.extra || "", age && !age.flagged ? age.text : ""].filter(Boolean).join(" · ");
  const cols = summary.bars.length <= 3 ? Math.max(1, summary.bars.length) : (summary.bars.length === 4 ? 2 : 3);

  return `
    <div class="provider-item ${isCalm ? "is-calm" : ""} ${isOpen ? "open" : ""}" data-key="${esc(key)}" data-level="${esc(level)}" data-active="${!!prov.inUse}">
      <button class="provider-row" type="button" data-row-key="${esc(key)}" aria-expanded="${isOpen}" aria-controls="providerDrawer${idx}" aria-keyshortcuts="Alt+ArrowUp Alt+ArrowDown" title="${esc(hoverSummary)}">
        ${logoHtml(key, "logo-badge", !!prov.inUse)}
        <span class="tile-ident">
          <span class="pc-nameline">
            <span class="provider-name">${esc(title)}</span>
            ${profile ? `<span class="acct-tag neutral">${esc(profile)}</span>` : ""}
            ${badge ? `<span class="${badgeCls}">${esc(badge)}</span>` : ""}
          </span>
          ${prov.inUse ? '<span class="sr-only">Active now</span>' : ""}
          ${urgencyLabel ? `<span class="sr-only">${esc(urgencyLabel)}</span>` : ""}
          ${oldReading ? '<span class="sr-only">Old reading</span>' : ""}
          ${quiet ? `<span class="provider-sub">${esc(quiet)}</span>` : ""}
        </span>
        <span class="pc-stat">
          <span class="pc-head ${summary.tone}">${esc(summary.head)}</span>
          ${summary.sub ? `<span class="pc-sub" title="${esc(summary.sub)}">${esc(summary.sub)}</span>` : ""}
        </span>
        <span class="tile-affordance" aria-hidden="true">
          <span class="drag-grip" title="Drag to reorder">
            <svg width="8" height="12" viewBox="0 0 10 16" fill="currentColor">
              <circle cx="3" cy="3" r="1.25"/><circle cx="7" cy="3" r="1.25"/>
              <circle cx="3" cy="8" r="1.25"/><circle cx="7" cy="8" r="1.25"/>
              <circle cx="3" cy="13" r="1.25"/><circle cx="7" cy="13" r="1.25"/>
            </svg>
          </span>
          <span class="chevron">
            <svg width="11.5" height="11.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="m9 18 6-6-6-6"/></svg>
          </span>
        </span>
      </button>
      ${prov.authError && prov.sourceKey && !state.demo ? `
        <div class="provider-recovery-row">
          <span class="provider-recovery-text">API key rejected or expired</span>
          <button class="btn-secondary recovery-btn" type="button" data-recovery-action="update_api_key" data-source-key="${esc(prov.sourceKey)}">Update API key</button>
        </div>
      ` : ""}
      ${configuredSpeed ? `<div class="provider-speed" title="Saved Codex default. Individual chats or turns can select another speed.">${configuredSpeed} · configured on this PC</div>` : ""}
      ${oldReading ? `<div class="pc-age" title="${esc(`${title} is in use, but the reading shown here was taken ${age.span}. It is replaced as soon as a newer reading arrives.`)}">${esc(oldReading)}</div>` : ""}
      ${summary.bars.length ? `<div class="pc-bars" style="grid-template-columns:repeat(${cols},minmax(0,1fr))">${summary.bars.join("")}</div>` : ""}
      ${summary.note ? `<div class="pc-note">${esc(summary.note)}</div>` : ""}
      <div class="drawer-collapse" id="providerDrawer${idx}">${isOpen ? providerDrawerHtml(prov) : ""}</div>
    </div>`;
}

/* Build the token ledger and the potentially long model list only on demand. */
function providerDrawerHtml(prov) {
  const burn = prov.burn || {};
  const creditMetered = !!burn.creditMetered;
  const dayValue = creditMetered ? burn.dayCredits : burn.dayTokens;
  const weekValue = creditMetered ? burn.weekCredits : burn.weekTokens;
  const models = Array.isArray(prov.models) ? prov.models : [];
  const creditDetail = prov.creditEvents
    ? [creditReading(prov), prov.tokens > 0 ? fmtTokens(prov.tokens) + " tokens" : ""].filter(Boolean).join(" · ")
    : "";
  const burnCells = [
    ["Today", dayValue],
    ...(!creditMetered && burn.hasSession ? [["5-hour", burn.sessionTokens, "5-hour window"]] : []),
    [burn.weekBasis === "window" ? "Weekly" : "7 days", weekValue, burn.weekBasis === "window" ? "Weekly window" : "Last 7 days"]
  ];
  const fmtBurn = (val) => val === null || val === undefined || val === "" ? "—" : creditMetered ? fmtCredits(val) : fmtTokens(val);
  const period = state.report?.period || state.period;
  const periodLabel = ({today: "Today", week: "Last 7 days", month: "This month", all: "All time"})[period] || "Selected period";
  const hasApiValue = prov.valueUsd !== null && prov.valueUsd !== undefined && Number(prov.valueUsd) > 0;
  const fallbackModels = Array.isArray(prov.fallbackModels) ? prov.fallbackModels : [];
  const fallbackPeriod = prov.fallbackPeriod ? String(prov.fallbackPeriod) : "Last 7 days";
  const periodHasUsage = models.length > 0 || Number(prov.tokens || 0) > 0 || hasApiValue;
  const hasBurnReading = (v) => v !== null && v !== undefined;
  const anyBurnReading = hasBurnReading(dayValue) || hasBurnReading(weekValue);
  const notUsedText = {today: "Not used today", week: "Not used in the last 7 days", month: "Not used this month", all: "No usage recorded yet"}[period] || "Not used in this period";
  /* A measured zero for the selected period says "not used"; a missing
     day or week reading (its report was never fetched) is no reading at
     all and must never be dressed up as a measured zero. */
  const selectedCellValue = period === "today" ? dayValue : period === "week" ? weekValue : null;
  const selectedMeasuredZero = (period === "today" || period === "week")
    ? hasBurnReading(selectedCellValue) && Number(selectedCellValue) === 0
    : anyBurnReading;
  const burnNote = !periodHasUsage && fallbackModels.length && hasBurnReading(dayValue) && Number(dayValue) === 0
    ? "Not used today"
    : !periodHasUsage && selectedMeasuredZero
      ? notUsedText
      : !hasBurnReading(dayValue) || !hasBurnReading(weekValue)
        ? "No reading available for this period"
        : "";
  const chips = [];
  if (Number(prov.tokens || 0) > 0) {
    chips.push(["Fresh input", prov.input], ["Cached input", prov.cached], ["Output", prov.output]);
    if (Number(prov.writes || 0) > 0) chips.push(["Cache writes", prov.writes]);
    if (prov.unclassified > 0) chips.push(["Unclassified", prov.unclassified, "Recorded tokens without an input or output category"]);
    if (prov.reasoning !== null && prov.reasoning !== undefined) chips.push(["Reasoning", prov.reasoning, "Reasoning tokens (included in output)"]);
  }

  const modelRowHtml = (m) => `
    <div class="model-row${m.credits != null ? " with-credits" : ""}">
      <span class="model-name" title="${esc(m.name || m.key || "Model")}">${esc(m.name || m.key || "Model")}</span>
      <span class="model-metrics">
        ${m.credits !== null && m.credits !== undefined
          ? `<span class="model-tok">${formatUnits(m.credits)} credits${m.tokens > 0 ? " · " + fmtTokens(m.tokens) + " tokens" : ""}</span><span class="model-val">${m.valueUsd == null ? "" : "≈ "}${esc(fmtMoney(m.valueUsd))}${m.complete === false && m.valueUsd != null ? "+" : ""}</span>`
          : `<span class="model-tok">${fmtTokens(m.tokens || 0)}</span><span class="model-val">${esc(fmtMoney(m.valueUsd))}${m.complete === false && m.valueUsd != null ? "+" : ""}</span>`}
      </span>
    </div>`;

  return `
    <div class="drawer-inner">
      <div class="model-drawer">
        <div class="drawer-box">
          <div class="burn-section-label burn-first">${creditMetered ? "Credits used" : "Tokens recorded"}</div>
          <div class="drawer-burn-strip">
            ${burnCells.map(([lbl, val, full]) => `
              <div class="burn-stat" title="${esc(full || lbl)}${val == null ? "" : " · " + formatUnits(val) + (creditMetered ? " credits" : " tokens")}">
                <span class="burn-stat-lbl">${esc(lbl)}</span>
                <span class="burn-stat-val">${esc(fmtBurn(val))}</span>
              </div>
            `).join("")}
          </div>
          ${burnNote ? `<div class="burn-note">&#8212; ${esc(burnNote)}</div>` : ""}
          ${creditDetail ? `<div class="diag-note">${esc(periodLabel)} · ${esc(creditDetail)}</div>` : ""}
          ${(chips.length || hasApiValue) ? `
            <div class="burn-section-label">${esc(periodLabel)} breakdown</div>
            <div class="breakdown-box">
              ${chips.length ? `
                <div class="breakdown-grid">
                  ${chips.map(([lbl, v, tip]) => `
                    <div class="breakdown-cell"${tip ? ` title="${esc(tip)}"` : ""}>
                      <span class="breakdown-lbl">${esc(lbl)}</span>
                      <strong class="breakdown-val">${fmtTokens(v || 0)}</strong>
                    </div>
                  `).join("")}
                </div>
              ` : ""}
              ${hasApiValue ? `
                <div class="api-equivalent${chips.length ? " has-sep" : ""}">
                  <span>API equivalent (${esc(periodLabel)})</span>
                  <strong>${esc(fmtMoney(prov.valueUsd))}${prov.complete === false ? "+" : ""}</strong>
                </div>
              ` : ""}
            </div>
          ` : ""}
          ${models.length ? `
            <div class="model-rows">
              ${models.map(modelRowHtml).join("")}
            </div>
          ` : ""}
          ${!models.length && fallbackModels.length ? `
            <div class="burn-section-label">${esc(fallbackPeriod)}</div>
            <div class="model-rows">
              ${fallbackModels.map(modelRowHtml).join("")}
            </div>
          ` : ""}
        </div>
      </div>
    </div>`;
}

/* A failed refresh: the plain message and its code, with the last values kept and marked stale. */
function loadErrorParts(res, fallback) {
  const parts = h5NormalizeErr(res, fallback);
  if (!parts.code) {
    const m = parts.message.match(/\s*Error\s+([A-Z]{2,5}-\d{3})\s*$/);
    if (m) return { code: m[1], message: parts.message.slice(0, m.index).trim() };
  }
  return parts;
}

/* APP-904: a newer BURNRATE version upgraded the database. Nothing here is broken and
   no value is stale; the window only asks for a restart, in a plain neutral state.
   The state is latched: the service exits right after the handoff, so the next poll is
   a network error and must not replace this with a generic error banner. */
let upgradeStateMessage = null;

function upgradeStateLatched() {
  return upgradeStateMessage !== null;
}

function showUpgradeState(message) {
  upgradeStateMessage = String(message || "").trim() || "BURNRATE was updated — restart to continue.";
  const banner = document.getElementById("errorBanner");
  banner.classList.add("is-upgraded");
  banner.innerHTML = `<div class="err-banner-copy"><span>${esc(upgradeStateMessage)}</span></div>`;
  banner.hidden = false;
  document.getElementById("sectionStack").classList.remove("is-stale");
}

/* Only a live answer from the service (a newer BURNRATE is up) ends the restart state. */
function clearUpgradeState() {
  upgradeStateMessage = null;
}

function showLoadError(res, fallback) {
  const { code, message } = loadErrorParts(res, fallback);
  if (code === "APP-904") {
    showUpgradeState(message);
    return;
  }
  if (upgradeStateLatched()) return;
  const stale = !!state.report && !usageScopeChanging;
  const banner = document.getElementById("errorBanner");
  const restartBtn = code === "APP-901"
    ? `<button class="btn-secondary recovery-btn" id="errorRestartServiceBtn" type="button" data-recovery-action="restart_service">Restart service</button>`
    : "";
  banner.classList.remove("is-upgraded");
  banner.innerHTML = `<div class="err-banner-copy"><span>${esc(message)}</span>${code ? `<code>${esc(code)}</code>` : ""}${stale ? `<small>Showing the last known values.</small>` : ""}</div>${restartBtn}`;
  banner.hidden = false;
  document.getElementById("sectionStack").classList.toggle("is-stale", stale);
}

function clearLoadError() {
  if (upgradeStateLatched()) return;
  const banner = document.getElementById("errorBanner");
  banner.hidden = true;
  banner.classList.remove("is-upgraded");
  document.getElementById("sectionStack").classList.remove("is-stale");
}

function renderLimits(providers) {
  if (dragState.active || dragState.pointerId !== null) {
    dragState.pendingRender = true;
    return;
  }
  const list = document.getElementById("providerList");
  const doStagger = state.firstRender;
  state.firstRender = false;
  const focusedKey = list.contains(document.activeElement) ? document.activeElement.dataset.rowKey : null;
  const { list: ordered, byUrgency } = orderProviders(providers);
  const emptyCard = !ordered.some(hasReading) ? `
    <div class="limits-empty">
      <b>Waiting for the first readings</b>
      <span>Limits show here as each source reports.</span>
      <button class="limits-empty-link" type="button" onclick="openSettings('sources')">Add a source</button>
    </div>` : "";
  list.classList.toggle("is-custom-order", !byUrgency);
  // A closed drawer never carries a stale reading, even when a changed
  // token count leaves the visible card exactly as it was.
  list._providersByKey = new Map(ordered.map(p => [String(p.key), p]));
  const previous = list._limitsMarkup;
  const cards = ordered.map((prov, idx) => renderLimitGroup(prov, idx, byUrgency));
  const current = list.querySelectorAll(".provider-item");
  if (!previous || previous.emptyCard !== emptyCard || current.length !== cards.length) {
    list.innerHTML = emptyCard + cards.join("");
    if (doStagger && !prefersReducedMotion()) {
      list.querySelectorAll(".provider-item").forEach((item, index) => {
        item.style.animationDelay = Math.min(index * 26, 220) + "ms";
        item.classList.add("enter-anim");
      });
    }
  } else {
    // Keep untouched rows, focus and expanded neighbours mounted on refresh.
    for (let i = 0; i < cards.length; i++) {
      if (cards[i] !== previous.cards[i]) current[i].outerHTML = cards[i];
    }
  }
  list._limitsMarkup = { emptyCard, cards };
  applyProviderView();
  if (focusedKey && !list.contains(document.activeElement)) {
    const again = Array.from(list.querySelectorAll(".provider-row")).find(el => el.dataset.rowKey === focusedKey);
    if (again) again.focus({ preventScroll: true });
  }
}

function renderWindowItem(w) {
  const cd = fmtCountdown(w.resetsAt);
  const resetText = cd ? (cd === "resets soon" ? "Resets soon" : `Resets in ${cd}`) : "";
  let rightHtml = "";
  let usedText = "";
  let barPct = null;
  let barTone = "accent";

  if (w.unit === "usd" && w.remainingUsd !== null && w.remainingUsd !== undefined) {
    const bal = Number(w.remainingUsd);
    rightHtml = `${esc(fmtMoney(bal))} left`;
    barPct = bal >= 25 ? 100 : Math.max(8, (bal / 25) * 100);
    barTone = bal < 1 ? "danger" : bal < 5 ? "warn" : "mint";
  } else if (!w.unavailable && w.remainingPct !== null && w.remainingPct !== undefined) {
    const rem = Number(w.remainingPct);
    const used = Number(w.usedPct ?? (100 - rem));
    usedText = `${used.toFixed(0)}% used`;
    barPct = Math.max(0, Math.min(100, rem));
    barTone = rem <= 8 ? "danger" : rem <= 20 ? "warn" : "accent";
    if (w.unit === "credits" && w.remainingCredits !== null && w.remainingCredits !== undefined) {
      rightHtml = `${esc(fmtCredits(w.remainingCredits))} cr left`;
    } else {
      rightHtml = `${rem.toFixed(0)}% left`;
    }
  } else {
    rightHtml = `<span class="used-muted">Awaiting reading</span>`;
  }

  const note = w.runway || w.forecast || w.reason || "";
  const winTok = (w.windowTokens !== null && w.windowTokens !== undefined && w.windowTokens > 0)
    ? `${fmtTokens(w.windowTokens)} tok in window`
    : "";
  const combinedNote = [winTok, note].filter(Boolean).join(" · ");

  return `
    <div class="limit-row">
      <div class="limit-head">
        <span class="limit-title">
          ${esc(w.label || w.shortLabel)}
        </span>
        <span class="limit-val">${rightHtml}</span>
      </div>
      ${resetText || usedText ? `
        <div class="limit-meta">
          ${resetText ? `<span class="limit-reset">${esc(resetText)}</span>` : ""}
          ${usedText ? `<span class="limit-used">${esc(usedText)}</span>` : ""}
        </div>
      ` : ""}
      ${barPct !== null ? `
        <div class="limit-bar-track">
          <span class="limit-bar-fill tone-${barTone}" style="width:${barPct.toFixed(1)}%"></span>
        </div>
      ` : ""}
      ${combinedNote ? `<div class="limit-note">${esc(combinedNote)}</div>` : ""}
    </div>
  `;
}

function fmtMultiple(n) {
  return n >= 10 ? `${Math.round(n)}×` : `${n.toFixed(1)}×`;
}

/* Burn rate, cache hit and value vs plans. Unknown stays a dash, never a zero. */
function paintSummary(data) {
  const set = (id, text) => { const el = document.getElementById(id); if (el) el.textContent = text; };
  const hourly = state.period === "today";
  const rate = data.rate || null;
  const perVal = rate ? (hourly ? rate.perHourUsd : rate.perDayUsd) : null;
  const rateKnown = perVal !== null && perVal !== undefined && Number.isFinite(Number(perVal));
  set("metricRate", rateKnown ? fmtMoney(Number(perVal)) + (rate.complete === false ? "+" : "") : "—");
  set("metricRateNote", hourly ? "per hour" : "per day");

  let cached = 0, fresh = 0, writes = 0;
  (data.tools || []).filter(t => !t.organization).forEach(t => {
    cached += Math.max(0, Number(t.cached || 0));
    fresh += Math.max(0, Number(t.input || 0));
    writes += Math.max(0, Number(t.writes || 0));
  });
  const prompt = cached + fresh + writes;
  set("metricCache", prompt > 0 ? `${Math.round((cached / prompt) * 100)}%` : "—");
  set("metricCacheNote", data.total?.unclassified > 0 ? "of known input" : "of input");

  const plans = data.plans || null;
  if (state.machine !== "all" || data.scope === "local-fallback") {
    set("metricPlans", "—");
    set("metricPlansNote", "all computers");
  } else if (plans && plans.multiple !== null && plans.multiple !== undefined && Number.isFinite(Number(plans.multiple))) {
    set("metricPlans", fmtMultiple(Number(plans.multiple)) + (plans.basis === "lower_bound" ? "+" : ""));
    set("metricPlansNote", "of plan cost");
  } else {
    set("metricPlans", "—");
    set("metricPlansNote", plans && Number(plans.accruedUsd) === 0 ? "no plans set" : "no plan data");
  }
}

/* Plans: the configured subscriptions with their price when the analytics summary has them,
   else the plan each provider reports. */
const PLAN_CADENCE = { monthly: "/mo", annual: "/yr", yearly: "/yr", quarterly: "/qtr", weekly: "/wk" };

function planPrice(sub) {
  const amount = finiteOrNull(sub.amountUsd);
  if (amount === null) return sub.planState ? String(sub.planState) : "no paid plan";
  const text = "$" + amount.toLocaleString(undefined, { minimumFractionDigits: amount % 1 === 0 ? 0 : 2, maximumFractionDigits: 2 });
  return text + (PLAN_CADENCE[sub.cadence] || (sub.cadence ? "/" + sub.cadence : ""));
}

function planMonthlyEquiv(sub) {
  const direct = finiteOrNull(sub.monthlyEquivalent);
  if (direct !== null && direct > 0) return direct;
  const amt = finiteOrNull(sub.amountUsd);
  if (amt === null || amt <= 0) return null;
  if (sub.cadence === "annual" || sub.cadence === "yearly") return amt / 12;
  if (sub.cadence === "quarterly") return amt / 3;
  if (sub.cadence === "weekly") return amt * 4.333;
  return amt;
}

function planSourceKey(toolKey) {
  // Keep the group names in sync with plans_value_groups.py.
  const key = String(toolKey || "").trim().toLowerCase();
  return key === "zcode" ? "opencode" : key === "cursor" ? "grok" : key;
}

function sharedPlanSources(keys) {
  const seen = new Set();
  const shared = new Set();
  for (const raw of keys) {
    const key = planSourceKey(raw);
    if (seen.has(key)) shared.add(key);
    seen.add(key);
  }
  return shared;
}

function matchProviders(toolKey, providers) {
  const tk = planSourceKey(toolKey);
  if (!tk || !Array.isArray(providers)) return [];
  // OpenCode Go is a separate subscription from OpenCode / ZCode.
  return providers.filter(p => {
    const pk = String(p.key || "").toLowerCase();
    if (tk === "opencode") return pk === "opencode" || pk === "zcode";
    return pk === tk || pk.startsWith(tk + "-");
  });
}

function matchProvidersValue(toolKey, providers) {
  return matchProviders(toolKey, providers).reduce((sum, p) => sum + Math.max(0, Number(p.valueUsd || 0)), 0);
}

/* True when a plan's providers have usage this period that carries no price. With
   no priced value beside it, the plan's value is unknown, never a measured zero. */
function matchProvidersUnpriced(toolKey, providers) {
  return matchProviders(toolKey, providers).some(p => p.complete === false
    || ((p.valueUsd === null || p.valueUsd === undefined) && Number(p.tokens || 0) > 0));
}

/* One plan's part of the plan cost the server accrued over the selected span
   (plans.accruedUsd, the denominator of "of plan cost"), split between the plans
   by monthly price. Null when the server sent no accrual to compare against. */
function planAccruedCost(monthlyEquiv, monthlyTotal, plans) {
  const accrued = plans ? finiteOrNull(plans.accruedUsd) : null;
  if (accrued === null || accrued <= 0) return null;
  if (!(monthlyEquiv > 0) || !(monthlyTotal > 0)) return null;
  return accrued * (monthlyEquiv / monthlyTotal);
}

function planRoiHtml(toolKey, periodCost, providers, maxVal) {
  const val = matchProvidersValue(toolKey, providers);
  if (periodCost !== null && periodCost > 0 && state.machine === "all" && state.report?.scope !== "local-fallback") {
    if (val <= 0 && matchProvidersUnpriced(toolKey, providers)) {
      return `<div class="plan-roi"><div class="plan-roi-track"></div><span class="plan-roi-badge">—</span></div>`;
    }
    const mult = val / periodCost;
    const pct = Math.max(0, Math.min(100, mult * 100));
    const good = mult >= 1;
    const cls = good ? "is-good" : "is-warn";
    const label = val > 0
      ? `${fmtMultiple(mult)}${matchProvidersUnpriced(toolKey, providers) ? "+" : ""} · ${fmtMoney(val)} value`
      : matchProviders(toolKey, providers).some(p => p.tokens > 0 || p.creditEvents > 0) ? "0× · $0.00 value" : "0× · unused";
    return `<div class="plan-roi"><div class="plan-roi-track"><span class="plan-roi-fill ${cls}" style="width:${pct.toFixed(1)}%"></span></div><span class="plan-roi-badge ${cls}">${esc(label)}</span></div>`;
  }
  if (val > 0 && maxVal > 0) {
    const pct = Math.min(100, (val / maxVal) * 100);
    return `<div class="plan-roi"><div class="plan-roi-track"><span class="plan-roi-fill" style="width:${pct.toFixed(1)}%"></span></div><span class="plan-roi-badge">${esc(fmtMoney(val))}${matchProvidersUnpriced(toolKey, providers) ? "+" : ""} API value</span></div>`;
  }
  return "";
}

function renderPlans(data, providers) {
  const card = document.getElementById("plansCard");
  const listEl = document.getElementById("plansList");
  const canManage = !state.demo && apiHas("get_plan_settings");
  document.getElementById("managePlansBtn").hidden = !canManage;
  card.classList.toggle("has-management", canManage);
  const subs = (!state.h9SummaryScope || state.h9SummaryScope === h9ScopeKey()) && Array.isArray(state.h9Summary?.subscriptions)
    ? state.h9Summary.subscriptions.filter(s => s && s.name) : [];
  const rows = [];
  const maxVal = providers.reduce((m, p) => Math.max(m, Number(p.valueUsd || 0)), 0);
  const plans = data && data.plans || null;
  const shared = sharedPlanSources(subs.map(s => s.toolKey));
  if (subs.length) {
    const monthlyTotal = subs.reduce((sum, s) => sum + (planMonthlyEquiv(s) || 0), 0);
    for (const s of subs) {
      rows.push({
        label: String(s.name),
        price: planPrice(s),
        roi: shared.has(planSourceKey(s.toolKey))
          ? '<div class="plan-roi"><span class="plan-roi-badge">Shared usage</span></div>'
          : planRoiHtml(s.toolKey, planAccruedCost(planMonthlyEquiv(s), monthlyTotal, plans), providers, maxVal),
      });
    }
  } else if (!canManage) {
    const seen = new Set();
    for (const p of providers) {
      if (p.isPayg || p.remaining?.kind === "usage_only" || !p.plan) continue;
      const label = p.profile ? `${p.name} · ${p.profile}` : p.name;
      const id = `${label}|${p.plan}`;
      if (seen.has(id)) continue;
      seen.add(id);
      rows.push({
        label,
        price: p.plan,
        roi: planRoiHtml(p.key, null, [p], maxVal),
      });
    }
  }
  const plansHtml = rows.map(r => `<li><span>${esc(r.label)}</span><b>${esc(r.price)}</b>${r.roi}</li>`).join("");
  if (listEl._planMarkup !== plansHtml) {
    listEl.innerHTML = plansHtml;
    listEl._planMarkup = plansHtml;
  }
  const accrued = plans && plans.accruedUsd !== null && plans.accruedUsd !== undefined ? Number(plans.accruedUsd) : NaN;
  const hasAccrued = state.machine === "all" && data.scope !== "local-fallback" && Number.isFinite(accrued) && accrued > 0;
  document.getElementById("plansSub").textContent = hasAccrued
    ? `${fmtMoney(accrued)} accrued this period` : "";
  const plansMeta = document.getElementById("glancePlansMeta");
  if (plansMeta) plansMeta.textContent = hasAccrued ? `· ${fmtMoney(accrued)}` : "";
  card.classList.toggle("has-rows", rows.length > 0);
  paintPlanSummary(data, rows.length > 0, canManage, shared.size > 0);
}

function setActiveViewTab(view, animate = false) {
  const next = view === "spend" || view === "plans" ? view : "limits";
  const nav = document.getElementById("viewNavBar");
  const stack = document.getElementById("sectionStack");
  const idx = next === "spend" ? "1" : next === "plans" ? "2" : "0";
  if (nav) nav.dataset.idx = idx;
  const changed = stack && stack.dataset.activeView !== next;
  if (stack) {
    stack.dataset.activeView = next;
    if (animate && changed && !prefersReducedMotion()) {
      stack.classList.remove("cp-view-enter");
      void stack.offsetWidth;
      stack.classList.add("cp-view-enter");
    }
  }
  document.querySelectorAll("#viewNavBar .view-tab").forEach(btn => {
    const on = btn.dataset.view === next;
    btn.classList.toggle("active", on);
    if (on) btn.setAttribute("aria-current", "true");
    else btn.removeAttribute("aria-current");
  });
  if (changed && next !== "limits" && !usageScopeChanging) h9EnterView();
  if (changed && next === "limits") renderUsageLeaders();
}

function updateGlanceBar(providers) {
  const badgeEl = document.getElementById("glanceUrgentBadge");
  if (!badgeEl) return;
  const urgent = (providers || []).filter(p => Object.hasOwn(LIMIT_TAGS, p.urgency?.level));
  if (urgent.length > 0) {
    const hasDanger = urgent.some(p => p.urgency.level === "out" || p.urgency.level === "soon");
    badgeEl.textContent = String(urgent.length);
    badgeEl.setAttribute("aria-label", urgent.length + " at risk");
    badgeEl.classList.toggle("is-warn", !hasDanger);
    badgeEl.hidden = false;
  } else {
    badgeEl.hidden = true;
  }
}

function renderNoticeBanner(data, providers = null) {
  const banner = document.getElementById("noticeBanner");
  if (!banner) return;
  const provList = Array.isArray(providers) ? providers : getNormalizedProviders(data || {});
  const notices = [];
  if (data && data.warning) notices.push(data.warning);
  if (data && data.organizationWarning) notices.push(data.organizationWarning);
  if (data && data.quotaStatus === "stale") notices.push("Could not refresh limits. Showing the last known readings.");
  if (data && data.quotaStatus === "unavailable") notices.push("Limits are unavailable.");
  if (provList.some(t => t.organization)) {
    notices.push("Organization API feeds carry an Org API tag because they can overlap local tool sessions.");
  }
  const hasExplicitSync = !!(data && Object.prototype.hasOwnProperty.call(data, "sync"));
  const isStandaloneSync = hasExplicitSync && (
    !data.sync
    || (typeof data.sync === "object" && !!data.sync.role && data.sync.role !== "spoke")
  );
  let diagSyncChanged = false;
  if (isStandaloneSync) {
    if (state.diagnosticsData && state.diagnosticsData.freshness) {
      if (state.diagnosticsData.freshness.sync !== null) diagSyncChanged = true;
      state.diagnosticsData.freshness.sync = null;
      if (Array.isArray(state.diagnosticsData.freshness.issues)) {
        const beforeLen = state.diagnosticsData.freshness.issues.length;
        state.diagnosticsData.freshness.issues = state.diagnosticsData.freshness.issues.filter(
          item => !(item && item.kind === "sync" && item.key === "hub")
        );
        if (state.diagnosticsData.freshness.issues.length !== beforeLen) diagSyncChanged = true;
      }
    }
  } else if (data && data.sync && typeof data.sync === "object") {
    const liveErr = String(data.sync.lastError || data.sync.lastSyncError || "").trim();
    const liveHealthy = !liveErr && !data.sync.failing && !data.sync.circuitOpen;
    if (liveHealthy && state.diagnosticsData && state.diagnosticsData.freshness && state.diagnosticsData.freshness.sync) {
      const cachedSync = state.diagnosticsData.freshness.sync;
      cachedSync.lastError = null;
      cachedSync.failing = false;
      cachedSync.circuitOpen = false;
      cachedSync.nextRetrySeconds = null;
      if (data.sync.pendingEvents !== undefined) cachedSync.pendingEvents = data.sync.pendingEvents;
      const syncTs = data.sync.lastSyncAt || data.sync.lastSuccessAt;
      if (syncTs) {
        cachedSync.lastSyncAt = syncTs;
        cachedSync.lastSuccessAt = syncTs;
        const parsedMs = Date.parse(String(syncTs));
        if (!Number.isNaN(parsedMs)) {
          cachedSync.ageSeconds = Math.max(0, Math.round((Date.now() - parsedMs) / 1000));
        }
      } else if (data.sync.ageSeconds !== undefined) {
        cachedSync.ageSeconds = data.sync.ageSeconds;
      }
      if (Array.isArray(state.diagnosticsData.freshness.issues)) {
        state.diagnosticsData.freshness.issues = state.diagnosticsData.freshness.issues.filter(
          item => !(item && item.kind === "sync" && item.key === "hub")
        );
      }
      diagSyncChanged = true;
    }
  }
  if (diagSyncChanged && state.diagnosticsOpen) {
    renderDiagnosticsView();
  }
  const spokeFallback = state.settingsData && state.settingsData.setup && state.settingsData.setup.spokeConfig;
  const syncMeta = hasExplicitSync
    ? (isStandaloneSync ? null : (data.sync || null))
    : ((state.diagnosticsData && state.diagnosticsData.freshness && state.diagnosticsData.freshness.sync)
      || (spokeFallback && spokeFallback.enabled ? spokeFallback : null)
      || null);
  const syncErrRaw = String((syncMeta && (syncMeta.lastError || syncMeta.lastSyncError)) || "").trim();
  const warningStr = String((data && data.warning) || "");
  const explicitRejected = syncErrRaw === "hub_rejected";
  const explicitUnreachable = syncErrRaw === "hub_unreachable"
    || syncErrRaw === "sync_failed"
    || !!(syncMeta && syncMeta.circuitOpen);
  const isHubRejected = explicitRejected
    || (!explicitUnreachable && !!warningStr && /sign in|rejected/i.test(warningStr));
  const isHubUnreachable = !isHubRejected && (
    explicitUnreachable
    || (!!warningStr && /until the hub reconnects|could not reach|reconnect your hub/i.test(warningStr))
  );
  if (isHubRejected && !(data && data.warning)) {
    notices.push("Hub rejected this computer's sync credential.");
  } else if (isHubUnreachable && !(data && data.warning)) {
    notices.push("Could not reach the hub. Usage stays saved locally.");
  }
  const badgesHtml = (isHubUnreachable && syncMeta)
    ? syncBackoffBadgeHtml(syncMeta)
    : "";
  const actionBtn = isHubRejected
    ? '<button class="btn-secondary recovery-btn" id="noticeSignInBtn" type="button" data-recovery-action="sign_in">Sign in again</button>'
    : isHubUnreachable
      ? '<button class="btn-secondary recovery-btn" id="noticeRetrySyncBtn" type="button" data-recovery-action="retry_sync">Retry sync now</button>'
      : "";
  if (actionBtn || badgesHtml) {
    banner.innerHTML = `<div class="notice-text">${esc(notices.join(" "))}</div>${badgesHtml}<div class="notice-actions">${actionBtn}</div>`;
  } else {
    banner.textContent = notices.join(" ");
  }
  banner.classList.toggle("visible", notices.length > 0 || !!actionBtn);
}

function renderReport(data, animateChart = false) {
  const previous = state.report;
  const sameSelection = !previous || (previous.scope === data.scope && previous.period === data.period &&
    previous.machine === data.machine);
  state.report = data;
  clearLoadError();
  // Amounts from a custom range cannot be interpolated into a different
  // period. Show the new amount as soon as its headline changes.
  paintHeroText(data, sameSelection && !state.heroUsedSummary);
  state.heroUsedSummary = false;
  renderChart(animateChart);

  const total = data.total || {};
  const providers = getNormalizedProviders(data);
  const ordinary = providers.filter(p => !p.organization);
  const machines = data.machines || [];
  paintSummary(data);
  renderHudOps(data);

  renderNoticeBanner(data, providers);

  let scopeName = data.scope === "local-fallback" ? "This computer" : "All computers";
  if (state.machine !== "all") {
    const found = machines.find(m => m.id === state.machine);
    scopeName = found ? (found.name || found.id) : "Selected computer";
  }
  document.getElementById("scopeLabel").textContent = scopeName;
  document.getElementById("scopeBtn").title = "Computer scope · " + scopeName;
  updateToolReset();
  if (!document.getElementById("pricingExplanation").hidden) paintPriceDisclosure();

  // Skip rebuilding DOM while holding or actively dragging so pointer state stays intact
  if (dragState.active || dragState.pointerId !== null) {
    dragState.pendingRender = true;
    return;
  }
  dragState.pendingRender = false;

  setOnboardingChrome(!providers.length);
  renderPlans(data, ordinary);
  renderUsageLeaders();
  updateGlanceBar(providers);
  if ((state.tool && state.tool !== "all") || isMoreWindowActive()) h9SyncHeroFromFilter();
  if (!providers.length) {
    renderOnboarding();
    return;
  }

  if (state.onboarding) state.onboarding.expanded = null;
  renderLimits(providers);
}
