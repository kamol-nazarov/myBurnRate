const PERIOD_INDEX = { today: 0, week: 1, month: 2, all: 3 };

/* Per brand: symbol, light chip (bg, fg, ring), dark chip (bg, fg, ring).
   Saturated brand fills stay put in dark; near-black and pale tints are re-toned so nothing vanishes or glares. */
const MONO_DARK = ["#2c2e3b", "#e7e6f2", "1px solid #3f4254"];
const BRAND_STYLES = {
  "claude":       { sym: "claude",      light: ["#d97757", "#ffffff", "none"], dark: ["#d97757", "#ffffff", "none"] },
  "claude-code":  { sym: "claude",      light: ["#d97757", "#ffffff", "none"], dark: ["#d97757", "#ffffff", "none"] },
  "claude_local": { sym: "claude",      light: ["#d97757", "#ffffff", "none"], dark: ["#d97757", "#ffffff", "none"] },
  "anthropic":    { sym: "anthropic",   light: ["#f3efea", "#18172b", "1px solid #e4ded5"], dark: ["#2b2824", "#ece4da", "1px solid #403a33"] },
  "codex":        { sym: "codex",       light: ["#18172b", "#ffffff", "none"], dark: MONO_DARK },
  "codex_local":  { sym: "codex",       light: ["#18172b", "#ffffff", "none"], dark: MONO_DARK },
  "openai":       { sym: "openai",      light: ["#10a37f", "#ffffff", "none"], dark: ["#10a37f", "#ffffff", "none"] },
  "opencode-go":  { sym: "opencode",    light: ["#e7f6f0", "#13795b", "1px solid #cbece0"], dark: ["#17302a", "#5fd3a8", "1px solid #23463d"] },
  "opencode":     { sym: "zai",         light: ["#eef4ff", "#2563eb", "1px solid #d7e6ff"], dark: ["#1a2640", "#7fa8ff", "1px solid #28365a"] },
  "muse":         { sym: "meta",        light: ["#ebf3ff", "#0064e0", "1px solid #d6e7ff"], dark: ["#17283f", "#6fb0ff", "1px solid #24395a"] },
  "grok":         { sym: "grok",        light: ["#18172b", "#ffffff", "none"], dark: MONO_DARK },
  "xai":          { sym: "xai",         light: ["#18172b", "#ffffff", "none"], dark: MONO_DARK },
  "zcode":        { sym: "zai",         light: ["#2563eb", "#ffffff", "none"], dark: ["#2563eb", "#ffffff", "none"] },
  "zai":          { sym: "zai",         light: ["#2563eb", "#ffffff", "none"], dark: ["#2563eb", "#ffffff", "none"] },
  "antigravity":  { sym: "antigravity", light: ["#eef4ff", "#2563eb", "1px solid #dce8ff"], dark: ["#1a2640", "#7fa8ff", "1px solid #28365a"] },
  "cursor":       { sym: "cursor",      light: ["#222138", "#ffffff", "none"], dark: ["#323445", "#e7e6f2", "1px solid #444759"] },
  "traycer":      { sym: "traycer",     light: ["#efeffb", "#4840bb", "1px solid #dfdef7"], dark: ["#25264a", "#a9a4ff", "1px solid #34366a"] },
  "gemini":       { sym: "gemini",      light: ["#eef2ff", "#4f46e5", "1px solid #e0e7ff"], dark: ["#22244a", "#9aa0ff", "1px solid #33366a"] },
  "openrouter":   { sym: "openrouter",  light: ["#f1f0fb", "#4840bb", "1px solid #e2e0f6"], dark: ["#262846", "#aaa6ff", "1px solid #363968"] },
  "deepseek":     { sym: "deepseek",    light: ["#eef2ff", "#4d6bfe", "1px solid #dbe4ff"], dark: ["#1d2750", "#8ea4ff", "1px solid #2e3a70"] },
  "copilot":      { sym: "copilot",     light: ["#eef2ff", "#1f2328", "1px solid #d4d8e8"], dark: ["#232736", "#e6edf3", "1px solid #383e54"] },
  "copilot_local":{ sym: "copilot",     light: ["#eef2ff", "#1f2328", "1px solid #d4d8e8"], dark: ["#232736", "#e6edf3", "1px solid #383e54"] },
  "qoder":        { sym: "qoder",       light: ["#ecfdf5", "#047857", "1px solid #c6f2e2"], dark: ["#132e27", "#6ee7b7", "1px solid #1f4c40"] },
  "qoder_local":  { sym: "qoder",       light: ["#ecfdf5", "#047857", "1px solid #c6f2e2"], dark: ["#132e27", "#6ee7b7", "1px solid #1f4c40"] },
  "minimax":      { sym: "minimax",     light: ["#fff1f2", "#be123c", "1px solid #fecdd3"], dark: ["#381724", "#fda4af", "1px solid #572437"] },
  "minimax_local":{ sym: "minimax",     light: ["#fff1f2", "#be123c", "1px solid #fecdd3"], dark: ["#381724", "#fda4af", "1px solid #572437"] },
  "custom":       { sym: "custom",      light: ["#f1f1f7", "#68677d", "1px solid #e4e4ee"], dark: ["#262833", "#9b9db2", "1px solid #363948"] }
};

function resolveBrand(rawKey) {
  const k = String(rawKey || "").toLowerCase().trim();
  if (Object.hasOwn(BRAND_STYLES, k)) return BRAND_STYLES[k];
  if (k.startsWith("opencode-go")) return BRAND_STYLES["opencode-go"];
  if (k.includes("deepseek")) return BRAND_STYLES["deepseek"];
  if (k.includes("anthropic")) return BRAND_STYLES["anthropic"];
  if (k.includes("claude")) return BRAND_STYLES["claude"];
  if (k.includes("openai")) return BRAND_STYLES["openai"];
  if (k.includes("codex")) return BRAND_STYLES["codex"];
  if (k.includes("opencode")) return BRAND_STYLES["opencode-go"];
  if (k.includes("muse") || k.includes("meta")) return BRAND_STYLES["muse"];
  if (k.includes("grok")) return BRAND_STYLES["grok"];
  if (k.includes("xai")) return BRAND_STYLES["xai"];
  if (k.includes("zcode") || k.includes("zai")) return BRAND_STYLES["zcode"];
  if (k.includes("antigravity")) return BRAND_STYLES["antigravity"];
  if (k.includes("cursor")) return BRAND_STYLES["cursor"];
  if (k.includes("traycer")) return BRAND_STYLES["traycer"];
  if (k.includes("gemini")) return BRAND_STYLES["gemini"];
  if (k.includes("openrouter")) return BRAND_STYLES["openrouter"];
  if (k.includes("copilot")) return BRAND_STYLES["copilot"];
  if (k.includes("qoder")) return BRAND_STYLES["qoder"];
  if (k.includes("minimax")) return BRAND_STYLES["minimax"];
  return BRAND_STYLES["custom"];
}

function logoHtml(key, cls = "logo-badge", inUse = false) {
  const b = resolveBrand(key);
  const pip = inUse ? '<span class="live-pip"></span>' : '';
  const [lbg, lfg, lring] = b.light;
  const [dbg, dfg, dring] = b.dark;
  const vars = `--bl-bg:${lbg};--bl-fg:${lfg};--bl-ring:${lring};--bd-bg:${dbg};--bd-fg:${dfg};--bd-ring:${dring}`;
  return `<span class="${cls} brand-chip" style="${vars}" aria-hidden="true"><svg><use href="#${b.sym}"/></svg>${pip}</span>`;
}

function fmtTokens(val) {
  if (val === null || val === undefined || val === "") return "\u2014";
  const n = Number(val);
  if (!Number.isFinite(n)) return "—";
  if (Math.abs(n) >= 1e9) return (n / 1e9).toFixed(2) + "B";
  if (Math.abs(n) >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if (Math.abs(n) >= 1e3) return (n / 1e3).toFixed(1) + "K";
  return Math.round(n).toLocaleString();
}

function formatUnits(value) {
  const n = finiteOrNull(value);
  return n == null ? "—" : n.toLocaleString("en-US", { maximumFractionDigits: 6 });
}

function creditReading(row) {
  if (!row?.creditEvents) return "";
  const billed = row.billedCredits == null ? "Billed amount unknown" : formatUnits(row.billedCredits) + " billed credits";
  return formatUnits(row.credits) + " list credits · " + billed;
}

function fmtCredits(val) {
  const n = finiteOrNull(val);
  if (n == null) return "—";
  if (Math.abs(n) >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if (Math.abs(n) >= 1e3) return (n / 1e3).toFixed(1) + "K";
  return formatUnits(n);
}

function fmtMoney(val) {
  if (val === null || val === undefined) return "Unpriced";
  const n = Number(val);
  if (!Number.isFinite(n) || n < 0) return "Unpriced";
  return (n > 0 && n < 0.005) ? "<$0.01" : "$" + n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function fmtCountdown(iso) {
  if (!iso) return "";
  const ms = Date.parse(iso) - Date.now();
  if (!Number.isFinite(ms)) return "";
  if (ms <= 0) return "resets soon";
  const mins = Math.floor(ms / 60000);
  if (mins < 60) return `${Math.max(1, mins)}m`;
  const hrs = Math.floor(mins / 60);
  const remMins = mins % 60;
  if (hrs < 24) return remMins >= 10 ? `${hrs}h ${remMins}m` : `${hrs}h`;
  const days = Math.floor(hrs / 24);
  const remHrs = hrs % 24;
  return remHrs > 0 ? `${days}d ${remHrs}h` : `${days}d`;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>'"]/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
}

const state = {
  analyticsWindow: "1d",
  tool: "all",
  h9KnownTools: [],
  h9Mode: "stacked",
  h9Hover: null,
  h9Pinned: null,
  h9View: "overview",
  h9Entity: null,
  h9Summary: null,
  h9SummaryScope: null,
  h9Deferred: true,
  h9EntityData: null,
  h9SortKey: "value",
  h9SortDir: -1,
  h9OnlyUnpriced: false,
  h9ModelsExpanded: false,
  providerFilter: "all",
  chartUnit: "usd",
  h9MixOpen: true,
  h9HeatFocus: 0,
  h9HeatCell: null,
  h9HeatShort: false,
  h9DetailHover: null,
  h9DetailPinned: null,
  h9Request: 0,
  h9DetailRequest: 0,
  h9DetailReturnFocus: null,
  h9SavedScrollTop: 0,
  h9RangeAnchorId: null,
  h9RangeIncludeMain: false,
  period: "today",
  machine: "all",
  topmost: false,
  autoFade: true,
  glass: { enabled: false, supported: false, active: false, reason: "" },
  glassRev: null,
  idleOpacity: 0.38,
  pillLimit: null,
  providerOrder: [],
  demo: false,
  report: null,
  firstRender: true,
  displayedUsd: 0,
  expandedTools: new Set(),
  suppressNextClick: false,
  settingsOpen: false,
  settingsTab: "sources",
  settingsTrigger: null,
  planSettings: { data: null, loading: false, saving: false, editor: null, error: "" },
  theme: window.burnrateTheme ? window.burnrateTheme.pref() : "system",
  closeToTray: false,
  closeToTab: true,
  hideFromTaskbar: false,
  lowQuotaAlerts: false,
  trayAvailable: false,
  version: "",
  update: null,
  /* H10 ops/hud */
  diagnosticsOpen: false,
  diagnosticsData: null,
  savedOverviewScrollTop: 0,
  lastPlanCheckAt: 0,
  savingQuickPlan: false,
  updateInfo: null,
  updateCheck: { status: "idle", error: "" },
  settingsData: { connections: [], machines: [], setup: {}, hubAvailable: false },
  editingSource: null,
  editingProfile: null,
  addingProvider: null,
  addDraft: null,
  accountAuthMode: "login",
  accountBusy: false,
  // H5 + Cloud
  accountError: null,
  accountDraft: { email: "", password: "", computerName: "" },
  cloudTarget: "auto",
  customHubUrl: "",
  cloudOtpPending: false,
  cloudOtpEmail: "",
  cloudPairCodeIssued: null,
  cloudPairCopied: false,
  cloudPairBusy: false,
  cloudResetOpen: false,
  cloudResetStep: "request",
  cloudResetEmail: "",
  cloudResetBusy: false,
  cloudResetError: null,
  cloudEmailOpen: false,
  cloudEmailStep: "request",
  cloudEmailTarget: "",
  cloudEmailBusy: false,
  cloudEmailError: null,
  cloudDeleteOpen: false,
  cloudDeleteBusy: false,
  cloudDeleteError: null,
  changePwOpen: false,
  changePwBusy: false,
  changePwError: null,
  removeConfirmId: null,
  removeBusyId: null,
  signOutBusy: false,
  /* H11 settings */
  setupScan: { status: "idle", data: null, scanning: false, startedAt: "", pollTimer: 0, pollStarted: 0, progressText: "", error: "", completeBusy: false, deferBusy: false },
  notifications: { status: "idle", available: true, kinds: [], busyKey: "", testing: false, testStatus: "", testError: false },
  diagnostics: { busy: false, text: "", status: "", showBox: false, isError: false },
  syncTrigger: { busy: false, status: "", code: "", isError: false },
  forceReauthSignIn: false,
  restartingService: false,
  pricingRefreshBusy: false,
  quickPeekHotkey: {
    loaded: false,
    supported: true,
    enabled: false,
    shortcut: "off",
    registered: false,
    conflict: false,
    error: "",
    busy: false,
    presets: [
      { id: "off", label: "Off" },
      { id: "ctrl+alt+b", label: "Ctrl+Alt+B" },
      { id: "ctrl+shift+b", label: "Ctrl+Shift+B" },
      { id: "win+alt+b", label: "Win+Alt+B" }
    ]
  },
  diagHealth: {
    busy: false,
    repairBusy: false,
    exportBusy: false,
    data: null,
    error: "",
    lastActions: [],
    exportStatus: "",
    exportError: false
  }
};

function syncUiBusy() {
  if (!apiAvailable() || !window.pywebview.api.set_ui_busy) return;
  const scopeOpen = document.getElementById("scopePopover")?.classList.contains("open");
  const rangeOpen = document.getElementById("h9RangePopover")?.classList.contains("open");
  window.pywebview.api.set_ui_busy(!!(state.settingsOpen || scopeOpen || rangeOpen));
}

function updatePeriodIndicator() {
  const idx = PERIOD_INDEX[state.period] ?? 0;
  const ind = document.getElementById("periodIndicator");
  if (ind) {
    ind.style.transform = `translateX(calc(${idx * 100}% + ${idx * 2}px))`;
  }
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.remove("show"), 2600);
}

function announce(msg) {
  const el = document.getElementById("liveRegion");
  if (!el) return;
  el.textContent = "";
  setTimeout(() => { el.textContent = msg; }, 30);
}

function apiAvailable() {
  return window.pywebview && window.pywebview.api;
}

function apiHas(name) {
  return !!(apiAvailable() && typeof window.pywebview.api[name] === "function");
}

function prefersReducedMotion() {
  try { return window.matchMedia("(prefers-reduced-motion: reduce)").matches; } catch (e) { return false; }
}
