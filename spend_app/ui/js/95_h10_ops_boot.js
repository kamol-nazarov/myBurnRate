/* Theme: the head script resolved it before first paint; tell the host whenever the resolved value changes. */
function reportEffectiveTheme() {
  if (apiHas("publish_effective_theme")) {
    try { window.pywebview.api.publish_effective_theme(document.documentElement.dataset.theme === "dark"); } catch (err) {}
  }
}
window.burnrateTheme.onChange(reportEffectiveTheme);

/* Entry points for the native host */
window.burnrateHost = {
  refresh() { return loadUsage(true, false); },
  openSettings(tab) { return window.openSettings(["sources", "computers", "general"].includes(tab) ? tab : "sources"); },
  notify(message) { if (message) showToast(String(message)); },
  setGlass(glass) { if (glass && typeof glass === "object") applyGlassState(glass); },
  setUpdate(info) {
    if (!info || typeof info !== "object") return;
    const normalized = normalizeUpdate(info);
    if ((state.updateCheck.status === "done" && state.updateCheck.error) || state.updateCheck.status === "restarting") {
      normalized.progress = null;
    }
    state.updateInfo = normalized;
    updateGearDot();
    if (state.settingsOpen && state.settingsTab === "general" && !patchGeneralSettingsInPlace()) {
      renderSettingsBody();
    }
  }
};

async function boot() {
  if (!apiAvailable()) return;
  const init = await window.pywebview.api.get_initial_state();
  if (init) {
    state.period = init.period || "today";
    state.analyticsWindow = (init.analyticsWindow && H9_WINDOW_KEYS.has(init.analyticsWindow)) ? init.analyticsWindow : h9WindowForPeriod(state.period);
    state.topmost = !!init.topmost;
    updatePinButton();
    state.autoFade = init.autoFade !== undefined ? !!init.autoFade : true;
    state.idleOpacity = Number.isFinite(Number(init.idleOpacity)) ? Number(init.idleOpacity) : 0.38;
    state.pillLimit = init.pillLimit ? String(init.pillLimit) : null;
    state.providerOrder = Array.isArray(init.providerOrder) ? init.providerOrder : [];
    state.demo = !!init.demo;
    if (init.glass && typeof init.glass === "object") applyGlassState(init.glass);
    if (init.theme === "system" || init.theme === "light" || init.theme === "dark") {
      state.theme = init.theme;
      window.burnrateTheme.apply(init.theme);
    }
    state.closeToTray = !!init.closeToTray;
    state.closeToTab = init.closeToTab !== undefined ? !!init.closeToTab : true;
    state.hideFromTaskbar = !!init.hideFromTaskbar;
    state.lowQuotaAlerts = !!init.lowQuotaAlerts;
    state.trayAvailable = !!init.trayAvailable;
    state.version = init.version ? String(init.version) : "";
    state.update = init.update && typeof init.update === "object" ? init.update : null;
    if (init.quickPeekHotkey && typeof init.quickPeekHotkey === "object") {
      applyHotkeyState(init.quickPeekHotkey);
    }
    document.querySelectorAll(".period-pill").forEach(b => {
      const on = b.dataset.period === state.period;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", String(on));
    });
    updatePeriodIndicator();
    renderH9Ranges();
  }
  reportEffectiveTheme();
  // The native pill polls independently. Keep the selected view and its
  // scroll position, but release other reports while this page sleeps.
  let usageTimer = 0;
  const refreshVisibleUsage = () => {
    if (!document.hidden && !upgradeStateLatched()) loadUsage(false, false, { background: true });
  };
  const scheduleVisibleUsage = () => {
    if (usageTimer) clearInterval(usageTimer);
    usageTimer = 0;
    if (document.hidden) {
      usageReportCache.clear();
      h9SummaryCache.clear();
    } else if (!upgradeStateLatched()) {
      usageTimer = setInterval(refreshVisibleUsage, 15000);
    }
  };
  document.addEventListener("visibilitychange", () => {
    scheduleVisibleUsage();
    refreshVisibleUsage();
  });
  scheduleVisibleUsage();
  if (!(document.hidden && init?.surface === "tab")) await loadUsage(false, true);
}

/* H10 ops/hud */
function isLiveRow(row) {
  const flag = String(row?.state || "").toLowerCase().replace(/\s+/g, "_");
  return flag === "live" || flag === "running";
}

function fmtSessionAge(iso) {
  const ms = Date.parse(iso || "");
  if (!Number.isFinite(ms)) return "";
  const mins = Math.max(0, Math.round((Date.now() - ms) / 60000));
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m`;
  return `${Math.round(mins / 60)}h`;
}

function renderRunningNow(data) {
  const rows = Array.isArray(data?.activity) ? data.activity.filter(isLiveRow) : [];
  const card = document.getElementById("runningNowCard");
  const list = document.getElementById("runningNowList");
  const countEl = document.getElementById("runningNowCount");
  if (!card || !list) return;

  if (!rows.length) {
    card.hidden = true;
    list.innerHTML = "";
    return;
  }

  const minsAll = rows.map(r => {
    const t = Date.parse(r.startedAt || "");
    return Number.isFinite(t) ? Math.max(0, Math.round((Date.now() - t) / 60000)) : null;
  });
  const longest = Math.max(1, ...minsAll.filter(v => v != null));

  card.hidden = false;
  if (countEl) countEl.textContent = `${rows.length} live`;

  list.innerHTML = rows.map((row, idx) => {
    const rawName = String(row.name || "Active session").replace(/\s+/g, " ").replace(/^[\x23*>-]+\s*/, "").trim() || "Active session";
    const shortName = rawName.length > 56 ? rawName.slice(0, 55).trimEnd() + "…" : rawName;
    const model = String(row.modelKey || "live");
    const computer = String(row.machineName || row.machineId || "Local");
    const age = fmtSessionAge(row.startedAt);
    const mins = minsAll[idx];
    const fillPct = mins == null ? 8 : Math.max(8, Math.round((mins / longest) * 100));
    const logoKey = model || row.toolKey || "custom";
    return `
      <div class="running-row">
        ${logoHtml(logoKey, "logo-badge", true)}
        <div class="running-main">
          <span class="running-title" title="${esc(rawName)}">${esc(shortName)}</span>
          <span class="running-meta">${esc(model)} · ${esc(computer)}</span>
          <div class="running-track"><span class="running-fill" style="width:${fillPct}%"></span></div>
        </div>
        <span class="running-age">${esc(age || "Live")}</span>
      </div>
    `;
  }).join("");
}

function renderHudOps(data) {
  renderRunningNow(data);
}

function diagAgoText(seconds) {
  const n = Number(seconds);
  if (seconds === null || seconds === undefined || !Number.isFinite(n)) return "—";
  if (n < 90) return `${Math.round(n)}s`;
  if (n < 5400) return `${Math.round(n / 60)}m`;
  if (n < 172800) return `${Math.round(n / 3600)}h`;
  return `${Math.round(n / 86400)}d`;
}

function fmtDiagTimestamp(raw) {
  const text = String(raw || "").trim();
  if (!text) return "";
  const ms = Date.parse(text);
  if (!Number.isFinite(ms)) return text;
  const d = new Date(ms);
  const ageSec = (Date.now() - ms) / 1000;
  if (ageSec >= -5 && ageSec < 3600) {
    const rel = diagAgoText(Math.max(0, ageSec));
    return rel && rel !== "—" ? `${rel} ago` : d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }
  const now = new Date();
  if (d.toDateString() === now.toDateString()) {
    return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }
  return d.toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

const DIAG_SOURCE_DISPLAY_NAMES = {
  claude_local: "Claude Code",
  "claude-code": "Claude Code",
  claude: "Claude Code",
  anthropic_admin: "Anthropic",
  anthropic: "Anthropic",
  codex_local: "Codex",
  codex: "Codex",
  openai_admin: "OpenAI",
  openai: "OpenAI",
  opencode_local: "OpenCode Go",
  "opencode-go": "OpenCode Go",
  opencode: "OpenCode",
  zcode_local: "Z.AI Coding Plan",
  zcode: "Z.AI Coding Plan",
  zai: "Z.AI",
  grok_local: "Grok Build",
  grok: "Grok Build",
  xai: "xAI",
  antigravity_local: "Antigravity",
  antigravity: "Antigravity",
  muse_local: "Muse Code",
  muse: "Muse Code",
  copilot_local: "GitHub Copilot",
  copilot: "GitHub Copilot",
  qoder_local: "Qoder",
  qoder: "Qoder",
  minimax_local: "MiniMax Agent",
  minimax: "MiniMax Agent",
  cursor_local: "Cursor",
  cursor_usage_service: "Cursor",
  cursor_csv: "Cursor",
  cursor_admin: "Cursor",
  cursor: "Cursor",
  traycer_local: "Traycer",
  traycer: "Traycer",
  openrouter: "OpenRouter",
  deepseek: "DeepSeek",
  gemini: "Gemini",
  sync: "Hub sync"
};

function diagDisplayName(rawKey) {
  const key = String(rawKey || "").trim();
  if (!key) return "";
  const lower = key.toLowerCase();

  const providers = Array.isArray(state.report?.providers) ? state.report.providers : [];
  const exactProv = providers.find(p => String(p.key || "").toLowerCase() === lower);
  if (exactProv && exactProv.name) {
    const showBadge = exactProv.badge && !["primary", "default"].includes(String(exactProv.badge).trim().toLowerCase());
    return showBadge ? `${exactProv.name} · ${exactProv.badge}` : exactProv.name;
  }

  const storeMatch = findStoreProfileName(key);
  if (storeMatch && storeMatch.providerName) {
    return storeMatch.profileName && storeMatch.profileName !== "Default"
      ? `${storeMatch.providerName} · ${storeMatch.profileName}`
      : storeMatch.providerName;
  }

  const conns = Array.isArray(state.settingsData?.connections) ? state.settingsData.connections : [];
  const connMatch = conns.find(c => String(c.source || "").toLowerCase() === lower);
  if (connMatch && connMatch.name) return connMatch.name;

  if (DIAG_SOURCE_DISPLAY_NAMES[lower]) return DIAG_SOURCE_DISPLAY_NAMES[lower];
  if (lower.startsWith("claude-code-")) return "Claude Code";
  if (lower.startsWith("opencode-go-")) return "OpenCode Go";
  if (lower.startsWith("zcode-")) return "Z.AI Coding Plan";
  if (lower.startsWith("codex-")) return "Codex";
  if (lower.startsWith("antigravity-")) return "Antigravity";
  if (lower.startsWith("grok-")) return "Grok Build";
  if (lower.startsWith("muse-")) return "Muse Code";
  if (lower.startsWith("copilot-")) return "GitHub Copilot";
  if (lower.startsWith("qoder-")) return "Qoder";
  if (lower.startsWith("minimax-")) return "MiniMax Agent";
  if (lower.startsWith("opencode-provider:")) return key.slice("opencode-provider:".length) || "OpenCode";
  return key;
}

function pricingGuidanceRows(data) {
  const labels = {
    unknown_model_identity: "Model identity unavailable",
    missing_current_rate: "Current rate unavailable",
    missing_historical_rate: "Historical rate unavailable",
    incomplete_telemetry: "Token details incomplete",
    invalid_timestamp: "Usage date unavailable"
  };
  const rows = [];
  const covered = new Set();
  for (const source of (data?.sources || [])) {
    for (const model of (source?.pricingCoverage?.models || [])) {
      covered.add(model.model);
      if (!model.reasons?.length) continue;
      const detail = [...new Set(model.reasons.map(r => labels[r.code] || r.message || "Pricing unavailable"))].join(" · ");
      rows.push({
        key: `${source.source}:${model.model}`,
        label: model.model,
        detail,
        records: model.records
      });
    }
  }
  for (const model of (data?.pricingGaps || [])) {
    if (!covered.has(model)) {
      rows.push({ key: `legacy:${model}`, label: model, detail: "Pricing unavailable", records: null });
    }
  }
  return rows;
}

function formatRetryEta(seconds) {
  const n = Number(seconds);
  if (seconds === null || seconds === undefined || !Number.isFinite(n)) return "";
  if (n <= 0) return "soon";
  if (n < 60) return `${Math.ceil(n)}s`;
  if (n < 3600) return `${Math.ceil(n / 60)}m`;
  return `${Math.ceil(n / 3600)}h`;
}

function syncBackoffBadgeHtml(meta) {
  if (!meta || typeof meta !== "object") return "";
  const pills = [];
  const pending = Number(meta.pendingEvents || 0);
  if (Number.isFinite(pending) && pending > 0) {
    pills.push(`<span class="sync-meta-pill">${esc(pending.toLocaleString())} pending ${pending === 1 ? "event" : "events"}</span>`);
  }
  const retrySec = meta.nextRetrySeconds;
  if (retrySec !== null && retrySec !== undefined && Number.isFinite(Number(retrySec))) {
    pills.push(`<span class="sync-meta-pill">Next retry in ${esc(formatRetryEta(Number(retrySec)))}</span>`);
  }
  if (meta.circuitOpen) {
    pills.push('<span class="sync-meta-pill is-warn">Sync paused</span>');
  }
  return pills.length ? `<div class="sync-meta-row">${pills.join("")}</div>` : "";
}

function fmtDiagBytes(bytes) {
  const n = Number(bytes);
  if (bytes === null || bytes === undefined || !Number.isFinite(n) || n < 0) return "—";
  if (n < 1024) return `${Math.round(n)} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function diagApiSourceKey(rawKey) {
  const low = String(rawKey || "").trim().toLowerCase();
  if (!low) return null;
  if (low === "openrouter" || low === "api:openrouter") return "openrouter";
  if (low === "deepseek" || low === "api:deepseek") return "deepseek";
  if (low === "openai_admin" || low === "api:openai_admin" || low === "openai") return "openai_admin";
  if (low === "anthropic_admin" || low === "api:anthropic_admin" || low === "anthropic") return "anthropic_admin";
  return null;
}

function diagHealthSummaryHtml() {
  const dh = state.diagHealth || {};
  if (!dh.data && !dh.error && !dh.lastActions.length) return "";
  const data = dh.data || {};
  const checks = Array.isArray(data.checks) ? data.checks : [];
  const actions = Array.isArray(dh.lastActions) ? dh.lastActions : [];
  const metaParts = [];
  if (data.dbSizeBytes !== null && data.dbSizeBytes !== undefined) {
    metaParts.push(`DB ${fmtDiagBytes(data.dbSizeBytes)}`);
  }
  if (data.walSizeBytes !== null && data.walSizeBytes !== undefined) {
    metaParts.push(`WAL ${fmtDiagBytes(data.walSizeBytes)}`);
  }
  const unpricedCount = Array.isArray(data.unpricedModels)
    ? data.unpricedModels.length
    : (data.unpricedModels !== null && data.unpricedModels !== undefined && Number.isFinite(Number(data.unpricedModels))
      ? Math.max(0, Number(data.unpricedModels))
      : null);
  if (unpricedCount !== null) {
    metaParts.push(`${unpricedCount} unpriced ${unpricedCount === 1 ? "model" : "models"}`);
  }
  if (data.lastRecovery) {
    const recText = typeof data.lastRecovery === "string"
      ? data.lastRecovery
      : (data.lastRecovery.reason || data.lastRecovery.at || "recorded");
    metaParts.push(`Last recovery: ${recText}`);
  }
  const checksHtml = checks.map(chk => {
    const st = String(chk.status || "ok").toLowerCase();
    const tone = (st === "ok" || st === "pass" || st === "healthy")
      ? "tone-mint"
      : (st === "warn" || st === "degraded")
        ? "tone-warn"
        : "tone-danger";
    return `
      <div class="diag-item">
        <div class="diag-item-main">
          <strong>${esc(chk.name || chk.id || "Check")}</strong>
          ${chk.detail ? `<small>${esc(chk.detail)}</small>` : ""}
        </div>
        <span class="diag-tag ${tone}">${esc(chk.status || "ok")}</span>
      </div>`;
  }).join("");
  const formatAction = (a) => (
    typeof a === "string"
      ? a
      : (a.detail || a.error || a.action || a.id || a.name || (a.ok ? "ok" : "failed"))
  );
  const applied = actions.filter(a => (typeof a === "string" ? !!a : !!(a && a.ok)));
  const failed = actions.filter(a => a && typeof a === "object" && !a.ok);
  const actionsHtml = [
    applied.length
      ? `<div class="diag-note">Repairs applied: ${esc(applied.map(formatAction).join(", "))}</div>`
      : "",
    failed.length
      ? `<div class="h11-status-line err" role="alert">Repairs failed: ${esc(failed.map(formatAction).join(", "))}</div>`
      : "",
  ].filter(Boolean).join("");
  const canRepair = apiHas("run_diagnostics_repair");
  return `
    ${dh.error ? `<div class="h11-status-line err" role="alert">${esc(dh.error)}</div>` : ""}
    ${metaParts.length ? `<div class="diag-health-meta">${esc(metaParts.join(" · "))}</div>` : ""}
    ${checksHtml ? `<div class="diag-list">${checksHtml}</div>` : ""}
    ${actionsHtml}
    ${canRepair ? `<div class="diag-action-row"><button class="btn-secondary recovery-btn" type="button" data-recovery-action="run_safe_repair" ${dh.repairBusy ? "disabled" : ""}>${dh.repairBusy ? "Repairing…" : "Run safe repairs"}</button></div>` : ""}
  `;
}

function renderDiagHealthResults() {
  const el = document.getElementById("diagHealthResults");
  if (el) {
    const html = diagHealthSummaryHtml();
    const dh = state.diagHealth || {};
    const exportLine = dh.exportStatus
      ? `<div class="h11-status-line ${dh.exportError ? "err" : "ok"}" role="${dh.exportError ? "alert" : "status"}">${esc(dh.exportStatus)}</div>`
      : "";
    const combined = html + exportLine;
    el.innerHTML = combined;
    el.hidden = !combined.trim();
  }
  const runBtn = document.getElementById("diagRunHealthRepairBtn");
  if (runBtn) {
    const busy = !!(state.diagHealth && (state.diagHealth.busy || state.diagHealth.repairBusy));
    runBtn.disabled = busy;
    runBtn.textContent = busy ? "Checking…" : "Run health check & repair";
  }
  const expBtn = document.getElementById("diagExportBundleBtn");
  if (expBtn) {
    const busy = !!(state.diagHealth && state.diagHealth.exportBusy);
    expBtn.disabled = busy;
    expBtn.textContent = busy ? "Exporting…" : "Export support bundle (.zip)";
  }
  if (state.settingsOpen && state.settingsTab === "general") {
    h11PatchDiagnosticsCard();
  }
}

function renderDiagnosticsView() {
  const payload = state.diagnosticsData;
  const fresh = payload?.freshness || null;
  const health = payload?.health || null;

  const diagBtn = document.getElementById("diagBtn");
  if (diagBtn && fresh) {
    diagBtn.classList.toggle("has-alarm", fresh.status === "alarm");
    diagBtn.classList.toggle("has-warn", fresh.status === "warn");
  }

  const noteEl = document.getElementById("diagFreshnessNote");
  const freshList = document.getElementById("diagFreshnessList");
  if (noteEl && freshList) {
    const beat = fresh?.ingest || {};
    const parts = [];
    if (beat.lastPassSeconds !== null && beat.lastPassSeconds !== undefined) {
      parts.push(`Last collection pass ${beat.lastPassSeconds}s, ${diagAgoText(beat.lastPassAgeSeconds)} ago`);
    }
    if (fresh?.sync) {
      parts.push(fresh.sync.failing ? "Hub sync failing" : `Hub sync ${diagAgoText(fresh.sync.ageSeconds)} ago`);
    }
    if (fresh?.hub?.version) {
      parts.push(`Hub ${fresh.hub.version}${fresh.hub.matches === false && fresh.version ? `, this computer ${fresh.version}` : ""}`);
    }
    noteEl.textContent = parts.join(" · ") || (fresh ? "" : "Freshness unavailable.");
    noteEl.hidden = !noteEl.textContent;

    const syncMeta = fresh?.sync || null;
    const syncLastErr = String((syncMeta && syncMeta.lastError) || "");
    const machineRows = (fresh?.machines || []).map(item => ({
      kind: "machine",
      key: item.key,
      short: item.key,
      state: item.state || "online",
      severity: item.state === "online" ? "info" : "warn",
      ageSeconds: item.ageSeconds,
      detail: item.lastSeenAt ? `Last synced ${fmtDiagTimestamp(item.lastSeenAt)}` : "Never synced"
    }));
    const issueRows = (fresh?.issues || []).map(item => ({
      kind: item.kind || "issue",
      key: item.key || "",
      short: diagDisplayName(item.short || item.name || item.key),
      state: item.state || "issue",
      severity: item.severity || "warn",
      ageSeconds: item.ageSeconds,
      detail: item.detail || ""
    }));
    const combined = [...issueRows, ...machineRows];
    if (!combined.length) {
      const status = fresh?.status === "ok" ? "Every source on this computer is current." : "No source status reported.";
      freshList.innerHTML = fresh ? `<p class="diag-note">${status}</p>` : "";
    } else {
      freshList.innerHTML = combined.map(item => {
        const tone = item.severity === "alarm" ? "tone-danger" : item.severity === "warn" ? "tone-warn" : item.state === "online" ? "tone-mint" : "";
        const ageTag = item.ageSeconds !== null && item.ageSeconds !== undefined ? ` · ${diagAgoText(item.ageSeconds)}` : "";
        let actionHtml = "";
        let extraBadges = "";
        if (item.kind === "sync" && item.key === "hub") {
          const isRejected = syncLastErr === "hub_rejected" || /rejected|sign in again/i.test(String(item.detail || ""));
          const canRetry = item.state === "stale"
            || (syncMeta && (syncMeta.failing || syncLastErr === "hub_unreachable" || syncLastErr === "sync_failed" || syncMeta.circuitOpen));
          if (isRejected) {
            actionHtml = '<button class="btn-secondary recovery-btn" type="button" data-recovery-action="sign_in">Sign in again</button>';
          } else if (canRetry) {
            actionHtml = '<button class="btn-secondary recovery-btn" type="button" data-recovery-action="retry_sync">Retry sync now</button>';
            if (syncMeta) extraBadges = syncBackoffBadgeHtml(syncMeta);
          }
        } else if (item.kind !== "sync") {
          const apiSrc = diagApiSourceKey(item.key);
          if (apiSrc && (item.severity === "alarm" || /rejected|401|403|auth/i.test(String(item.detail || "")))) {
            actionHtml = `<button class="btn-secondary recovery-btn" type="button" data-recovery-action="update_api_key" data-source-key="${esc(apiSrc)}">Update API key</button>`;
          }
        }
        return `
          <div class="diag-item">
            <div class="diag-item-main">
              <strong>${esc(item.short)}</strong>
              <small>${esc(item.detail)}</small>
              ${extraBadges}
            </div>
            <div class="diag-item-side">
              ${actionHtml}
              <span class="diag-tag ${tone}">${esc(item.state + ageTag)}</span>
            </div>
          </div>
        `;
      }).join("");
    }
  }

  const grid = document.getElementById("diagIngestGrid");
  if (grid) {
    const ingest = Array.isArray(health?.ingest) ? health.ingest : [];
    if (!ingest.length) {
      grid.innerHTML = `<p class="diag-note">${health ? "No ingest runs recorded." : "Collection history unavailable."}</p>`;
    } else {
      grid.innerHTML = ingest.map(item => {
        const st = String(item.status || "unknown");
        const tone = (st === "success" || st === "partial") ? "tone-mint" : (st === "skipped" || st === "unavailable") ? "tone-warn" : "tone-danger";
        const srcKey = String(item.source || "").split(/[_:]/)[0];
        const srcName = diagDisplayName(item.source);
        const detail = item.lastSuccess ? `Last success ${fmtDiagTimestamp(item.lastSuccess)}` : (item.error || "No successful run");
        const count = item.eventsLast24h !== null && item.eventsLast24h !== undefined ? Number(item.eventsLast24h).toLocaleString() : "0";
        const apiSrc = diagApiSourceKey(item.source);
        const showApiKeyFix = !!apiSrc && (st === "failed" || st === "error" || /rejected|401|403|auth/i.test(String(item.error || "")));
        return `
          <div class="diag-ingest-card">
            <div class="diag-ingest-head">
              ${srcKey !== "sync" ? logoHtml(srcKey, "logo-badge", false) : ""}
              <span class="diag-ingest-source" title="${esc(item.source)}">${esc(srcName)}</span>
            </div>
            <span class="diag-ingest-status ${tone}">${esc(st)}</span>
            <span class="diag-ingest-meta">${esc(count)} events in 24h</span>
            <span class="diag-ingest-meta">${esc(detail)}</span>
            ${showApiKeyFix ? `<button class="btn-secondary recovery-btn" type="button" data-recovery-action="update_api_key" data-source-key="${esc(apiSrc)}">Update API key</button>` : ""}
          </div>
        `;
      }).join("");
    }
  }

  const quotasEl = document.getElementById("diagQuotasList");
  if (quotasEl) {
    const quotas = Array.isArray(health?.quotas) ? health.quotas : [];
    if (!quotas.length) {
      quotasEl.innerHTML = `<p class="diag-note">No quota pollers reported.</p>`;
    } else {
      quotasEl.innerHTML = quotas.map(item => {
        const st = String(item.status || "unknown");
        const tone = st === "ok" || st === "live" ? "tone-mint" : st === "error" || st === "failed" ? "tone-danger" : "tone-warn";
        const provName = diagDisplayName(item.providerKey);
        const sub = item.reason || (item.lastPoll ? `polled ${fmtDiagTimestamp(item.lastPoll)}` : "no poll");
        const apiSrc = diagApiSourceKey(item.providerKey);
        const showApiKeyFix = !!apiSrc && (st === "error" || st === "failed" || /rejected|401|403|auth/i.test(String(item.reason || "")));
        return `
          <div class="diag-item">
            <div class="diag-item-main">
              <strong title="${esc(item.providerKey)}">${esc(provName)}</strong>
              <small>${esc(sub)}</small>
            </div>
            <div class="diag-item-side">
              ${showApiKeyFix ? `<button class="btn-secondary recovery-btn" type="button" data-recovery-action="update_api_key" data-source-key="${esc(apiSrc)}">Update API key</button>` : ""}
              <span class="diag-tag ${tone}">${esc(st)}</span>
            </div>
          </div>
        `;
      }).join("");
    }
  }

  const pricingEl = document.getElementById("diagPricingList");
  if (pricingEl) {
    const rows = pricingGuidanceRows(health || {});
    if (!rows.length) {
      pricingEl.innerHTML = `<p class="diag-note">${Array.isArray(health?.pricingGaps) ? "No pricing gaps." : "Pricing status unavailable."}</p>`;
    } else {
      pricingEl.innerHTML = rows.map(row => `
        <div class="diag-item">
          <div class="diag-item-main">
            <strong>${esc(row.label)}</strong>
            <small>${esc(row.detail)}</small>
          </div>
          <span class="diag-tag">${row.records === null || row.records === undefined ? "—" : esc(Number(row.records).toLocaleString() + " records")}</span>
        </div>
      `).join("");
    }
  }

  const varEl = document.getElementById("diagVarianceNote");
  if (varEl) {
    const v = health?.providerVsComputedVariancePct;
    varEl.textContent = (v === null || v === undefined || !Number.isFinite(Number(v)))
      ? "Variance unavailable."
      : `Provider-reported versus computed cost differs by ${Number(v).toFixed(1)}%.`;
  }
  renderDiagHealthResults();
}

const coveragePanel = document.getElementById("diagCoverage");
let coverageSeq = 0;
let diagnosticsSeq = 0;
let diagnosticsReturnId = "diagBtn";
const coverageReview = document.getElementById("diagOnlyIssues");
function filterCoverage(onlyIssues) {
  const entries = document.querySelectorAll("#diagCoverageList .diag-item");
  let review = 0;
  for (const entry of entries) {
    const needsReview = entry.dataset.review === "true";
    if (needsReview) review++;
    entry.hidden = onlyIssues && !needsReview;
  }
  coverageReview.textContent = "Needs review · " + review;
  coverageReview.disabled = review === 0;
  coverageReview.setAttribute("aria-pressed", String(onlyIssues && review > 0));
  document.getElementById("diagSourceCount").textContent =
    (onlyIssues ? review + " of " : "") + entries.length + (entries.length === 1 ? " source" : " sources");
  document.getElementById("diagCoverageFilters").hidden = entries.length === 0;
}
coverageReview.addEventListener("click", () => filterCoverage(coverageReview.getAttribute("aria-pressed") !== "true"));
async function loadLocalCoverage() {
  const seq = ++coverageSeq;
  if (!coveragePanel?.open || coveragePanel.hidden || state.demo || !state.diagnosticsOpen || !apiHas("get_usage_coverage")) return;
  const status = document.getElementById("diagCoverageStatus");
  const list = document.getElementById("diagCoverageList");
  document.getElementById("diagCoverageFilters").hidden = true;
  list.replaceChildren();
  status.textContent = "Checking recorded usage…";
  try {
    const reply = await window.pywebview.api.get_usage_coverage();
    if (seq !== coverageSeq || !coveragePanel.open || !state.diagnosticsOpen) return;
    const data = reply?.report;
    if (!reply?.ok || data?.scope !== "local" || !data.total || !Array.isArray(data.sources)) throw new Error();
    const fmt = n => Number(n).toLocaleString();
    const counts = row => [
      fmt(row.events) + " events",
      fmtTokens(row.tokens) + " tokens",
      row.pendingRateEvents ? fmtTokens(row.pendingRateTokens) + " tokens awaiting a rate" : "",
      row.incompleteEvents ? fmt(row.incompleteEvents) + " incomplete" : ""
    ].filter(Boolean).join(" · ");
    const sync = data.sync;
    const latestSync = !sync ? "" : sync.lastSyncAt ? "Last sync " + fmtDiagTimestamp(sync.lastSyncAt) : "No successful sync yet";
    status.textContent = [counts(data.total), latestSync, sync?.pending ? "Changes waiting to sync" : ""].filter(Boolean).join(" · ");
    const labels = {
      unfinished_tail: "possible unfinished lines", invalid_json: "invalid lines", invalid_shape: "unexpected records",
      claude_request_identity_missing: "missing IDs", claude_usage_time_missing: "missing times",
      claude_older_usage_revision: "older revisions", claude_optional_cache_metadata_invalid: "invalid cache details",
      claude_equal_authority_field_conflict: "conflicting readings",
      claude_cache_duration_conflict: "conflicting cache periods", claude_cache_duration_unknown: "unknown cache periods",
      other: "unclassified issues"
    };
    // Historical parse notes and a quiet source are not evidence of a current gap.
    const needsReview = row => row.pendingRateEvents > 0 || row.incompleteEvents > 0 ||
      row.collection === "failed" || row.collection === "partial";
    const sources = [...data.sources].sort((a, b) => Number(needsReview(b)) - Number(needsReview(a)) ||
      b.pendingRateTokens - a.pendingRateTokens || b.tokens - a.tokens);
    list.innerHTML = sources.map(row => {
      const rates = (row.missingRates || []).map(m => m.model + " · " + fmt(m.events) + " awaiting a rate");
      const reasons = Object.entries(row.reasons || {}).map(([k, v]) => fmt(v) + " " + (labels[k] || "other issues"));
      const last = row.lastRead ? "Last check " + fmtDiagTimestamp(row.lastRead) : "No completed check recorded";
      const success = row.lastSuccessfulRead && row.lastSuccessfulRead !== row.lastRead ? "Last successful read " + fmtDiagTimestamp(row.lastSuccessfulRead) : "";
      const newest = row.lastEvent ? "Latest event " + fmtDiagTimestamp(row.lastEvent) : "";
      const batch = row.lastChangedBatch;
      const updated = batch?.rows ? "Last update " + fmtDiagTimestamp(batch.at) + " · " + fmt(batch.rows) +
        (batch.rows === 1 ? " row changed" : " rows changed") : "";
      const read = row.lastChangedRead;
      const activity = read ? ["Read " + fmtDiagTimestamp(read.at), read.observations ? fmt(read.observations) + " records" : "",
        read.calls ? fmt(read.calls) + " calls" : "", read.merged ? fmt(read.merged) + " repeats merged" : "",
        read.newCalls ? fmt(read.newCalls) + " new" : "", read.correctedCalls ? fmt(read.correctedCalls) + " corrected" : "",
        read.duplicateRows ? fmt(read.duplicateRows) + (read.duplicateRows === 1 ? " stored duplicate removed" : " stored duplicates removed") : "",
        read.unresolved ? fmt(read.unresolved) + " unresolved" : "", read.readIssues ? fmt(read.readIssues) + " read issues" : ""
      ].filter(Boolean).join(" · ") : "";
      const lines = [row.events ? counts(row) : "No recorded usage in this window", last, success, newest, updated, activity, ...rates,
        reasons.length ? "History · " + reasons.join(" · ") : ""];
      return '<div class="diag-item" data-review="' + needsReview(row) + '"><div class="diag-item-main"><strong>' + esc(diagDisplayName(row.source)) +
        '</strong>' + lines.filter(Boolean).map(line => "<small>" + esc(line) + "</small>").join("") +
        '</div><span class="diag-tag">' + esc(row.collection) + "</span></div>";
    }).join("");
    filterCoverage(coverageReview.getAttribute("aria-pressed") === "true" && sources.some(needsReview));
  } catch (_) {
    if (seq === coverageSeq && state.diagnosticsOpen && coveragePanel.open) status.textContent = "Could not read local coverage. Refresh diagnostics to retry.";
  }
}
coveragePanel?.addEventListener("toggle", loadLocalCoverage);

async function loadDiagnostics(background = false) {
  const seq = ++diagnosticsSeq;
  if (coveragePanel) {
    coveragePanel.hidden = !apiHas("get_usage_coverage") || !!state.demo;
    if (!background && !coveragePanel.hidden && coveragePanel.open) loadLocalCoverage();
  }
  if (!apiHas("get_diagnostics_data")) {
    if (!background) showToast("Diagnostics unavailable");
    return;
  }
  try {
    const res = await window.pywebview.api.get_diagnostics_data();
    if (seq !== diagnosticsSeq || !state.diagnosticsOpen) return;
    if (res && res.ok) {
      state.diagnosticsData = { health: res.health || null, freshness: res.freshness || null };
      renderDiagnosticsView();
    } else if (!background) {
      showToast((res && res.error) || "Diagnostics unavailable");
    }
  } catch (err) {
    if (!background && seq === diagnosticsSeq && state.diagnosticsOpen) showToast("Could not load diagnostics");
  }
}

window.openDiagnostics = async function({ coverage = false } = {}) {
  const scrollBody = document.getElementById("scrollBody");
  if (scrollBody && !state.diagnosticsOpen) {
    state.savedOverviewScrollTop = scrollBody.scrollTop;
    diagnosticsReturnId = coverage ? "reviewCoverage" : "diagBtn";
  }
  closeScopePopover(false);
  closeH9RangePopover(false);
  state.diagnosticsOpen = true;
  document.documentElement.classList.add("is-diagnostics");
  document.getElementById("opsBar").hidden = true;
  if (scrollBody) scrollBody.hidden = true;
  const view = document.getElementById("diagnosticsView");
  view.hidden = false;
  view.scrollTop = 0;
  renderDiagnosticsView();
  const back = document.getElementById("diagnosticsBackBtn");
  const viewName = state.h9View === "detail" ? "Details" :
    ({ spend: "Spend", plans: "Plans" })[h9ActiveTab()] || "Overview";
  back.textContent = "← " + viewName;
  const pending = loadDiagnostics(false);
  if (coverage && coveragePanel && !coveragePanel.hidden) {
    coveragePanel.open = true; // The toggle event does the one local read.
    coveragePanel.querySelector("summary").focus({ preventScroll: true });
  } else {
    back.focus({ preventScroll: true });
  }
  await pending;
};

window.closeDiagnostics = function(returnFocus = true) {
  if (!state.diagnosticsOpen) return;
  coverageSeq++;
  diagnosticsSeq++;
  coverageReview.setAttribute("aria-pressed", "false");
  if (coveragePanel) coveragePanel.open = false;
  state.diagnosticsOpen = false;
  document.getElementById("diagnosticsView").hidden = true;
  document.documentElement.classList.remove("is-diagnostics");
  document.getElementById("opsBar").hidden = false;
  const scrollBody = document.getElementById("scrollBody");
  if (scrollBody) {
    scrollBody.hidden = false;
    const targetTop = Number(state.savedOverviewScrollTop) || 0;
    const expectedView = state.h9View;
    // Restore against the final chart geometry. Otherwise browser scroll
    // anchoring can apply the chart's change in height a second time.
    scrollBody.style.overflowAnchor = "none";
    if (state.report) renderChart(false);
    h9JumpScroll(scrollBody, targetTop);
    requestAnimationFrame(() => {
      if (!state.diagnosticsOpen && state.h9View === expectedView && !state.settingsOpen) {
        h9JumpScroll(scrollBody, targetTop);
      }
      requestAnimationFrame(() => { scrollBody.style.overflowAnchor = ""; });
    });
  }
  if (returnFocus) {
    const origin = document.getElementById(diagnosticsReturnId);
    (origin?.getClientRects().length ? origin : document.getElementById("diagBtn"))?.focus({ preventScroll: true });
  }
  if (state.h9Deferred && state.h9View !== "detail" && h9NeedsSummary()) h9EnterView();
};

function drawWeekCard(week) {
  /* The exported PNG must use the solid theme colours, not the translucent glass ones. */
  const rootEl = document.documentElement;
  const glassWasOn = rootEl.dataset.glass === "on";
  if (glassWasOn) rootEl.dataset.glass = "off";
  const cs = getComputedStyle(rootEl);
  const tok = (name) => cs.getPropertyValue(name).trim();
  const bgCanvas = tok("--bg-canvas");
  const surface = tok("--surface");
  const ink = tok("--ink");
  const muted = tok("--ink-secondary");
  const accent = tok("--accent");
  const line = tok("--border");
  const track = tok("--track");
  const displayFont = tok("--display");
  const bodyFont = tok("--font");
  const onAccent = tok("--on-accent");
  if (glassWasOn) rootEl.dataset.glass = "on";

  const canvas = document.createElement("canvas");
  canvas.width = 1200;
  canvas.height = 630;
  const ctx = canvas.getContext("2d");

  ctx.fillStyle = bgCanvas;
  ctx.fillRect(0, 0, 1200, 630);
  ctx.fillStyle = surface;
  ctx.fillRect(40, 40, 1120, 550);
  ctx.strokeStyle = line;
  ctx.strokeRect(40.5, 40.5, 1119, 549);

  ctx.fillStyle = accent;
  ctx.fillRect(80, 82, 34, 34);
  ctx.fillStyle = onAccent;
  ctx.font = "700 20px " + displayFont;
  ctx.fillText("↗", 89, 106);

  ctx.fillStyle = ink;
  ctx.font = "700 22px " + displayFont;
  if ("letterSpacing" in ctx) ctx.letterSpacing = "4px";
  ctx.fillText("BURNRATE", 128, 108);
  if ("letterSpacing" in ctx) ctx.letterSpacing = "0px";

  const from = new Date(week.from || Date.now());
  const to = new Date(week.to || Date.now());
  const range = from.toLocaleDateString("en-US", { month: "short", day: "numeric" }) + " – " +
    to.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" });
  ctx.fillStyle = muted;
  ctx.font = "20px " + bodyFont;
  ctx.textAlign = "right";
  ctx.fillText("Last 7 days · " + range, 1120, 108);
  ctx.textAlign = "left";

  ctx.fillStyle = ink;
  ctx.font = "700 112px " + displayFont;
  const valuePrefix = week.complete === false && week.usd != null ? "≥" : "";
  ctx.fillText(valuePrefix + fmtMoney(week.usd), 80, 265);
  ctx.fillStyle = muted;
  ctx.font = "25px " + bodyFont;
  ctx.fillText("of AI coding at published API rates", 84, 312);
  if (week.planUsd && week.usd != null) {
    ctx.fillStyle = accent;
    ctx.font = "600 25px " + bodyFont;
    const times = Number(week.usd) / Number(week.planUsd);
    ctx.fillText(
      "on " + fmtMoney(week.planUsd) + " of plans" + (times >= 1.5 ? " · " + times.toFixed(1) + "× the plan cost" : ""),
      84,
      352
    );
  }

  const stats = [
    ["Tokens", fmtTokens(week.tokens)],
    ["Cache hit", week.cacheReusePct == null ? "—" : Math.round(Number(week.cacheReusePct)) + "%"],
    ["Sessions", String(week.sessions || 0)]
  ];
  stats.forEach(([label, value], index) => {
    const x = 84 + index * 190;
    ctx.fillStyle = muted;
    ctx.font = "600 15px " + displayFont;
    if ("letterSpacing" in ctx) ctx.letterSpacing = "2px";
    ctx.fillText(label.toUpperCase(), x, 444);
    if ("letterSpacing" in ctx) ctx.letterSpacing = "0px";
    ctx.fillStyle = ink;
    ctx.font = "700 42px " + displayFont;
    ctx.fillText(value, x, 494);
  });

  const tools = (week.tools || []).slice(0, 4);
  const top = Math.max(...tools.map(t => Number(t.usd) || 0), 0);
  ctx.fillStyle = muted;
  ctx.font = "600 15px " + displayFont;
  if ("letterSpacing" in ctx) ctx.letterSpacing = "2px";
  ctx.fillText("TOP TOOLS", 760, 196);
  if ("letterSpacing" in ctx) ctx.letterSpacing = "0px";
  tools.forEach((tool, index) => {
    const y = 240 + index * 70;
    ctx.fillStyle = ink;
    ctx.font = "600 22px " + bodyFont;
    ctx.fillText(String(tool.name || ""), 760, y);
    ctx.fillStyle = muted;
    ctx.font = "20px " + bodyFont;
    ctx.textAlign = "right";
    ctx.fillText(fmtMoney(tool.usd), 1120, y);
    ctx.textAlign = "left";
    ctx.fillStyle = track;
    ctx.fillRect(760, y + 14, 360, 6);
    ctx.fillStyle = accent;
    ctx.fillRect(760, y + 14, top ? Math.max(4, (360 * (Number(tool.usd) || 0)) / top) : 0, 6);
  });

  ctx.strokeStyle = line;
  ctx.beginPath();
  ctx.moveTo(80, 540.5);
  ctx.lineTo(1120, 540.5);
  ctx.stroke();
  ctx.fillStyle = muted;
  ctx.font = "18px " + bodyFont;
  ctx.fillText("Measured locally with BURNRATE · nothing left my computer", 80, 572);
  ctx.textAlign = "right";
  ctx.fillText("github.com/kamol-nazarov/myBurnRate", 1120, 572);
  ctx.textAlign = "left";
  return canvas;
}

async function shareWeek() {
  if (!apiHas("get_week_share_data")) {
    showToast("Weekly share unavailable");
    return;
  }
  const btn = document.getElementById("shareWeekBtn");
  if (btn) btn.disabled = true;
  try {
    const res = await window.pywebview.api.get_week_share_data(state.machine || "all");
    if (!res || !res.ok || !res.week) {
      showToast((res && res.error) || "This week's card could not be made");
      return;
    }
    const canvas = drawWeekCard(res.week);
    const dataUrl = canvas.toDataURL("image/png");
    if (apiHas("copy_image_to_clipboard")) {
      const clipRes = await window.pywebview.api.copy_image_to_clipboard(dataUrl);
      if (clipRes && clipRes.ok) {
        showToast("This week's card copied to clipboard");
      } else {
        showToast((clipRes && clipRes.error) || "Could not copy card to clipboard");
      }
    } else {
      showToast("Weekly card rendered");
    }
  } catch (err) {
    showToast("This week's card could not be made");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function getDismissedPlans() {
  try {
    const raw = JSON.parse(localStorage.getItem("burnrate:hud-dismissed-plans") || "[]");
    return Array.isArray(raw) ? raw.map(String) : [];
  } catch (err) {
    return [];
  }
}

async function checkSuggestedPlan(force = false) {
  const banner = document.getElementById("hudQuickPlan");
  if (!banner || !apiHas("get_setup_check")) return;
  if (state.savingQuickPlan) return;
  if (!force && Date.now() - state.lastPlanCheckAt < 60000) return;
  state.lastPlanCheckAt = Date.now();
  try {
    const res = await window.pywebview.api.get_setup_check();
    if (state.savingQuickPlan) return;
    if (!res || !res.ok || !res.check) return;
    const suggestions = res.check.plans?.suggestions || [];
    const dismissed = new Set(getDismissedPlans());
    const sug = suggestions.find(item => !dismissed.has(String(item.lane || item.tool_key || "")));
    if (!sug) {
      banner.hidden = true;
      banner.innerHTML = "";
      delete banner.dataset.planKey;
      return;
    }
    const laneKey = String(sug.lane || sug.tool_key || "");
    const existingInput = banner.querySelector("#quickPlanPriceInput");
    const samePlan = !banner.hidden && banner.dataset.planKey === laneKey;
    if (!force && samePlan && existingInput && (banner.contains(document.activeElement) || existingInput.dataset.dirty === "1")) {
      return;
    }
    const amount = Number(sug.amount_usd || 0);
    const amountVal = amount > 0 ? String(amount % 1 === 0 ? amount : amount.toFixed(2)) : "";
    const cadence = String(sug.cadence || "monthly");
    const cadenceShort = cadence === "monthly" ? "mo" : cadence;
    banner.dataset.planKey = laneKey;
    banner.innerHTML = `
      <div class="quick-plan-copy">
        <span>Track <strong>${esc(sug.name)}</strong>${amountVal ? ` ($${esc(amountVal)}/${esc(cadence)})` : ""}?</span>
        ${sug.basis ? `<small>${esc(sug.basis)}</small>` : ""}
      </div>
      <div class="quick-plan-actions">
        <label class="quick-plan-price-wrap">
          <span>$</span>
          <input class="text-input quick-plan-price-input" id="quickPlanPriceInput" type="number" min="0.01" max="1000000" step="0.01"
            aria-label="${esc(sug.name)} price in USD" value="${esc(amountVal)}"/>
          <span>/${esc(cadenceShort)}</span>
        </label>
        <button class="ops-confirm-btn" id="quickPlanConfirmBtn" type="button">Confirm</button>
        <button class="ops-dismiss-btn" id="quickPlanDismissBtn" type="button" aria-label="Dismiss plan suggestion">×</button>
      </div>
      <div class="h11-status-line err quick-plan-err" id="quickPlanError" role="alert" hidden></div>
    `;
    banner.hidden = false;

    const priceInputEl = document.getElementById("quickPlanPriceInput");
    const errEl = document.getElementById("quickPlanError");
    if (priceInputEl) {
      priceInputEl.addEventListener("input", () => {
        priceInputEl.dataset.dirty = "1";
        if (errEl) {
          errEl.textContent = "";
          errEl.hidden = true;
        }
      });
    }

    document.getElementById("quickPlanConfirmBtn").addEventListener("click", async () => {
      if (state.savingQuickPlan) return;
      const btn = document.getElementById("quickPlanConfirmBtn");
      const priceEl = document.getElementById("quickPlanPriceInput");
      if (!apiHas("confirm_suggested_plan")) {
        showToast("Plan saving unavailable");
        return;
      }
      const check = validatePlanPriceInput(priceEl, "");
      if (!check.ok) {
        if (errEl) {
          errEl.textContent = check.error;
          errEl.hidden = false;
        }
        showToast(check.error);
        if (priceEl) priceEl.focus();
        return;
      }
      if (errEl) {
        errEl.textContent = "";
        errEl.hidden = true;
      }
      state.savingQuickPlan = true;
      btn.disabled = true;
      btn.textContent = "Saving…";
      try {
        const saveRes = await window.pywebview.api.confirm_suggested_plan(
          Object.assign({}, sug, { amount_usd: check.value })
        );
        if (saveRes && saveRes.ok) {
          banner.hidden = true;
          banner.innerHTML = "";
          delete banner.dataset.planKey;
          showToast(`Added ${sug.name}`);
          await loadUsage(true, false);
          state.savingQuickPlan = false;
          setTimeout(() => checkSuggestedPlan(true), 250);
        } else {
          const msg = (saveRes && saveRes.error) || "Could not save plan";
          if (errEl) {
            errEl.textContent = msg;
            errEl.hidden = false;
          }
          showToast(msg);
        }
      } catch (err) {
        if (errEl) {
          errEl.textContent = "Could not save plan";
          errEl.hidden = false;
        }
        showToast("Could not save plan");
      } finally {
        state.savingQuickPlan = false;
        if (btn && btn.isConnected) {
          btn.disabled = false;
          btn.textContent = "Confirm";
        }
      }
    });

    document.getElementById("quickPlanDismissBtn").addEventListener("click", () => {
      const next = [...new Set([...getDismissedPlans(), laneKey])];
      try { localStorage.setItem("burnrate:hud-dismissed-plans", JSON.stringify(next)); } catch (err) {}
      banner.hidden = true;
      banner.innerHTML = "";
      delete banner.dataset.planKey;
      setTimeout(() => checkSuggestedPlan(true), 100);
    });
  } catch (err) {
  }
}

window.openRecoverySignIn = async function() {
  if (state.diagnosticsOpen) closeDiagnostics(false);
  state.accountAuthMode = "login";
  state.cloudResetOpen = false;
  state.cloudOtpPending = false;
  state.forceReauthSignIn = true;
  if (!state.settingsOpen || state.settingsTab !== "computers") {
    try {
      await openSettings("computers");
    } catch (err) {
      showToast("Could not load account settings");
    }
  } else {
    renderSettingsBody();
  }
  if (!state.settingsOpen || state.settingsTab !== "computers") return;
  const active = document.activeElement;
  const form = document.querySelector('#h5AccountCard form[data-hub-account-ctx]');
  if (form && active && form.contains(active) && (active.tagName === "INPUT" || active.tagName === "TEXTAREA")) {
    return;
  }
  const emailEl = document.getElementById("hubAccountUser") || document.getElementById("hubSignInBtn");
  if (emailEl) emailEl.focus();
};

window.retryHubSyncNow = async function(triggerBtn = null) {
  if (!apiHas("trigger_sync")) {
    await loadUsage(true, false);
    return;
  }
  const st = state.syncTrigger;
  if (st.busy) return;
  st.busy = true;
  h11PatchSyncCard();
  const origText = triggerBtn ? triggerBtn.textContent : "";
  if (triggerBtn) {
    triggerBtn.disabled = true;
    triggerBtn.textContent = "Retrying…";
  }
  let res = null;
  try {
    try {
      res = await window.pywebview.api.trigger_sync();
    } catch (err) {
      res = { ok: false, code: "SYNC-201", error: "Could not sync with hub." };
    }
    applySyncResultToCachedState(res);
    if (res && res.ok) {
      st.code = "";
      st.isError = false;
      st.status = res.triggeredAt
        ? `Synced at ${h11FormatTime(res.triggeredAt)}.`
        : "Synced with hub.";
      showToast("Synced with hub");
      announce("Synced with hub");
      if (state.settingsOpen && state.settingsTab === "computers") renderSettingsBody();
      if (state.diagnosticsOpen) await loadDiagnostics(false);
      await loadUsage(false, false);
    } else {
      st.code = (res && res.code) || "SYNC-201";
      st.isError = true;
      st.status = `[${st.code}] ${(res && res.error) || "Sync failed."}`;
      showToast((res && res.error) || "Could not reach the hub");
      if (state.settingsOpen && state.settingsTab === "computers") renderSettingsBody();
      if (state.diagnosticsOpen) await loadDiagnostics(false);
    }
  } finally {
    st.busy = false;
    if (triggerBtn && triggerBtn.isConnected) {
      triggerBtn.disabled = false;
      triggerBtn.textContent = origText || "Retry sync now";
    }
    if (state.settingsOpen && state.settingsTab === "computers") {
      h11PatchSyncCard();
    }
  }
};

window.restartLocalService = async function(triggerBtn = null) {
  if (state.restartingService) return;
  if (!apiHas("restart_service")) {
    showToast("Service restart unavailable");
    return;
  }
  state.restartingService = true;
  const buttons = Array.from(document.querySelectorAll('[data-recovery-action="restart_service"]'));
  if (triggerBtn && !buttons.includes(triggerBtn)) buttons.push(triggerBtn);
  buttons.forEach(b => {
    b.disabled = true;
    b.textContent = "Restarting…";
  });
  try {
    let res = null;
    try {
      res = await window.pywebview.api.restart_service();
    } catch (err) {
      res = { ok: false, error: "Could not restart local service." };
    }
    if (res && res.ok) {
      clearLoadError();
      state.accountError = null;
      showToast("Local service restarted");
      announce("Local service restarted");
      await loadUsage(true, false);
      if (state.settingsOpen) {
        try { await refreshSettingsData(); } catch (err) {}
      }
      if (state.diagnosticsOpen) {
        try { await loadDiagnostics(false); } catch (err) {}
      }
    } else if (res && res.code === "APP-904") {
      // A newer BURNRATE version upgraded the database: restarting the old service
      // cannot help, so show the same plain restart state instead of an error toast.
      showLoadError({ code: res.code, error: res.error }, "Could not restart local service");
    } else {
      showToast((res && res.error) || "Could not restart local service");
    }
  } finally {
    state.restartingService = false;
    buttons.forEach(b => {
      if (b.isConnected) {
        b.disabled = false;
        b.textContent = "Restart service";
      }
    });
  }
};

window.triggerRefreshPricing = async function(triggerBtn = null) {
  if (state.pricingRefreshBusy) return;
  if (!apiHas("refresh_pricing")) {
    showToast("Pricing refresh unavailable");
    return;
  }
  state.pricingRefreshBusy = true;
  const buttons = Array.from(document.querySelectorAll('[data-recovery-action="refresh_pricing"]'));
  if (triggerBtn && !buttons.includes(triggerBtn)) buttons.push(triggerBtn);
  const savedLabels = new Map();
  buttons.forEach(b => {
    savedLabels.set(b, b.textContent);
    b.disabled = true;
    b.textContent = "Refreshing…";
  });
  try {
    let res = null;
    try {
      res = await window.pywebview.api.refresh_pricing();
    } catch (err) {
      res = { ok: false, error: "Could not refresh pricing." };
    }
    if (res && res.ok) {
      const repriced = Number(res.repriced || 0);
      const remainingCount = Array.isArray(res.remainingUnpriced)
        ? res.remainingUnpriced.length
        : Math.max(0, Number(res.remainingUnpriced || 0) || 0);
      let msg = "";
      if (repriced > 0 && remainingCount === 0) {
        msg = `Repriced ${repriced} ${repriced === 1 ? "event" : "events"} — all models priced`;
      } else if (repriced > 0) {
        msg = `Repriced ${repriced} ${repriced === 1 ? "event" : "events"} · ${remainingCount} ${remainingCount === 1 ? "model" : "models"} still unpriced`;
      } else if (remainingCount > 0 && res.updateAvailable) {
        msg = "Update BURNRATE to get newer model pricing rate cards";
      } else if (remainingCount > 0) {
        msg = `${remainingCount} ${remainingCount === 1 ? "model" : "models"} still missing rate cards`;
      } else {
        msg = "Pricing is up to date";
      }
      showToast(msg);
      announce(msg);
      clearClientViewCaches();
      await loadUsage(false, false, { refreshDiagnostics: true });
      // loadUsage already schedules the visible summary or detail. A
      // second request here can overwrite a newer selection on return.
      if (state.diagnosticsOpen) await loadDiagnostics(false);
    } else {
      showToast((res && res.error) || "Could not refresh pricing");
    }
  } finally {
    state.pricingRefreshBusy = false;
    buttons.forEach(b => {
      if (b.isConnected) {
        b.disabled = false;
        if (savedLabels.has(b)) b.textContent = savedLabels.get(b);
      }
    });
  }
};

window.runHealthCheckAndRepair = async function(triggerBtn = null, repairOnly = false) {
  const dh = state.diagHealth;
  if (dh.busy || dh.repairBusy) return;
  if (!apiHas("run_diagnostics_health") && !apiHas("run_diagnostics_repair")) {
    showToast("Health check unavailable");
    return;
  }
  dh.error = "";
  dh.lastActions = [];
  if (repairOnly) dh.repairBusy = true;
  else dh.busy = true;
  renderDiagHealthResults();
  try {
    let healthRes = null;
    if (!repairOnly && apiHas("run_diagnostics_health")) {
      healthRes = await window.pywebview.api.run_diagnostics_health();
      if (!healthRes || !healthRes.ok) {
        dh.error = (healthRes && healthRes.error) || "Health check failed.";
        showToast(dh.error);
        return;
      }
      dh.data = healthRes;
    }
    const checks = Array.isArray(dh.data && dh.data.checks) ? dh.data.checks : [];
    const needsRepair = repairOnly || !apiHas("run_diagnostics_health") || checks.some(c => {
      const st = String(c && c.status || "ok").toLowerCase();
      return st !== "ok" && st !== "pass" && st !== "healthy";
    });
    if (needsRepair && apiHas("run_diagnostics_repair")) {
      dh.repairBusy = true;
      renderDiagHealthResults();
      const repairRes = await window.pywebview.api.run_diagnostics_repair("all_safe");
      if (repairRes && typeof repairRes === "object") {
        if (repairRes.health && typeof repairRes.health === "object") dh.data = repairRes.health;
        if (Array.isArray(repairRes.actions)) dh.lastActions = repairRes.actions;
      }
      if (repairRes && repairRes.ok) {
        dh.error = "";
        const appliedCount = dh.lastActions.filter(a => (typeof a === "string" ? !!a : !!(a && a.ok))).length;
        showToast(appliedCount ? "Health check & safe repairs complete" : "Health check complete");
        await loadUsage(false, false);
        if (state.diagnosticsOpen) await loadDiagnostics(false);
      } else {
        dh.error = (repairRes && repairRes.error) || "Safe repair failed.";
        showToast(dh.error);
      }
    } else if (healthRes && healthRes.ok) {
      showToast("All health checks passed");
    }
  } catch (err) {
    dh.error = "Health check failed.";
    showToast(dh.error);
  } finally {
    dh.busy = false;
    dh.repairBusy = false;
    renderDiagHealthResults();
  }
};

window.triggerExportSupportBundle = async function(triggerBtn = null) {
  const dh = state.diagHealth;
  if (dh.exportBusy) return;
  if (!apiHas("export_support_bundle")) {
    showToast("Support bundle export unavailable");
    return;
  }
  dh.exportBusy = true;
  dh.exportStatus = "";
  dh.exportError = false;
  renderDiagHealthResults();
  let res = null;
  try {
    res = await window.pywebview.api.export_support_bundle();
  } catch (err) {
    res = { ok: false, error: "Could not export support bundle." };
  } finally {
    dh.exportBusy = false;
  }
  if (res && res.cancelled) {
    renderDiagHealthResults();
    return;
  }
  if (res && res.ok) {
    const rawName = String(res.filename || "support-bundle.zip");
    const baseName = rawName.split(/[\\/]/).pop() || rawName;
    const sizeText = Number.isFinite(Number(res.bytes)) && Number(res.bytes) > 0
      ? ` (${fmtDiagBytes(Number(res.bytes))})`
      : "";
    const msg = `Exported ${baseName}${sizeText}`;
    dh.exportError = false;
    dh.exportStatus = msg;
    showToast(msg);
    announce(msg);
  } else {
    const msg = (res && res.error) || "Could not export support bundle";
    dh.exportError = true;
    dh.exportStatus = msg;
    showToast(msg);
  }
  renderDiagHealthResults();
};

document.getElementById("diagBtn")?.addEventListener("click", () => openDiagnostics());
document.getElementById("viewNavBar")?.addEventListener("click", (e) => {
  const btn = e.target.closest(".view-tab");
  if (!btn) return;
  switchReportView(btn.dataset.view);
});
document.getElementById("diagnosticsBackBtn")?.addEventListener("click", () => closeDiagnostics(true));
document.getElementById("diagRefreshBtn")?.addEventListener("click", () => loadDiagnostics(false));
document.getElementById("shareWeekBtn")?.addEventListener("click", () => shareWeek());
document.getElementById("scopePopover")?.addEventListener("click", (e) => {
  const opt = e.target.closest("[data-scope-id]");
  if (opt && typeof window.selectScope === "function") window.selectScope(opt.dataset.scopeId);
});
document.addEventListener("click", (e) => {
  const recBtn = e.target.closest("[data-recovery-action]");
  if (recBtn && !recBtn.disabled) {
    const action = recBtn.dataset.recoveryAction;
    if (action === "sign_in") { window.openRecoverySignIn(); return; }
    if (action === "retry_sync") { window.retryHubSyncNow(recBtn); return; }
    if (action === "restart_service") { window.restartLocalService(recBtn); return; }
    if (action === "update_api_key" && typeof window.openUpdateApiKey === "function") {
      window.openUpdateApiKey(recBtn.dataset.sourceKey || "");
      return;
    }
    if (action === "refresh_pricing") { window.triggerRefreshPricing(recBtn); return; }
    if (action === "health_repair") { window.runHealthCheckAndRepair(recBtn, false); return; }
    if (action === "run_safe_repair") { window.runHealthCheckAndRepair(recBtn, true); return; }
    if (action === "export_bundle") { window.triggerExportSupportBundle(recBtn); return; }
  }
  const sw = e.target.closest("[data-switch-action]");
  if (sw) {
    const fn = window[sw.dataset.switchAction];
    if (typeof fn === "function") fn();
    return;
  }
  const themeBtn = e.target.closest("button[data-theme-pref]");
  if (themeBtn && typeof window.selectTheme === "function") {
    window.selectTheme(themeBtn.dataset.themePref);
    return;
  }
  const opBtn = e.target.closest("[data-idle-opacity]");
  if (opBtn && typeof window.selectIdleOpacity === "function") {
    window.selectIdleOpacity(Number(opBtn.dataset.idleOpacity));
    return;
  }
  const askBtn = e.target.closest("[data-h5-remove-ask]");
  if (askBtn && !askBtn.disabled && typeof window.h5AskRemoveComputer === "function") {
    window.h5AskRemoveComputer(askBtn.dataset.h5RemoveAsk);
    return;
  }
  const confirmBtn = e.target.closest("[data-h5-remove-confirm]");
  if (confirmBtn && !confirmBtn.disabled && typeof window.h5ConfirmRemoveComputer === "function") {
    window.h5ConfirmRemoveComputer(confirmBtn.dataset.h5RemoveConfirm);
  }
});
document.addEventListener("submit", (e) => {
  const form = e.target.closest("form[data-hub-account-ctx]");
  if (!form) return;
  e.preventDefault();
  if (typeof window.submitHubAccount === "function") {
    window.submitHubAccount(form.dataset.hubAccountCtx || "settings");
  }
});

if (window.pywebview && window.pywebview.api) {
  boot();
} else {
  window.addEventListener("pywebviewready", boot, { once: true });
}
