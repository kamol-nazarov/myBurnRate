/* Smooth in-place expand/collapse without destroying DOM */
function toggleProviderByKey(key) {
  if (!key) return;
  const list = document.getElementById("providerList");
  const item = Array.from(list.querySelectorAll(".provider-item")).find(el => el.dataset.key === key);
  if (!item) return;
  const drawer = item.querySelector(".drawer-collapse");
  if (state.expandedTools.has(key)) {
    state.expandedTools.delete(key);
    item.classList.remove("open");
    // Let the height transition finish before releasing the breakdown.
    const clear = () => { if (!item.classList.contains("open")) drawer.replaceChildren(); };
    if (prefersReducedMotion()) clear();
    else setTimeout(clear, 300);
  } else {
    const provider = list._providersByKey?.get(key);
    if (!provider) return;
    state.expandedTools.add(key);
    drawer.innerHTML = providerDrawerHtml(provider);
    item.classList.add("open");
  }
  const row = item.querySelector(".provider-row");
  if (row) row.setAttribute("aria-expanded", String(state.expandedTools.has(key)));
  if (state.expandedTools.has(key)) {
    // A disclosure opened next to the dock can be completely below the fold.
    // Reveal the breakdown without moving its button out of view.
    requestAnimationFrame(() => {
      if (!item.isConnected || !item.classList.contains("open") || !item.getClientRects().length) return;
      const scroller = document.getElementById("scrollBody");
      const bounds = scroller.getBoundingClientRect();
      const box = item.querySelector(".drawer-box").getBoundingClientRect();
      const room = item.getBoundingClientRect().top - bounds.top - 8;
      const delta = Math.min(room, box.bottom - bounds.bottom + 16);
      if (delta > 1) scroller.scrollBy({ top: delta, behavior: prefersReducedMotion() ? "instant" : "smooth" });
    });
  }
}

/* Tactile 2D Pointer Drag-and-Drop with Real-Time FLIP Sibling Glide */
const dragState = {
  pointerId: null,
  item: null,
  row: null,
  startX: 0,
  startY: 0,
  anchorX: 0,
  anchorY: 0,
  lastClientX: 0,
  lastClientY: 0,
  scrollStart: 0,
  active: false,
  pendingRender: false,
  autoScrollRaf: 0
};

/* Read the DOM order back into state and persist it (shared by drag and Alt+Arrow). */
function commitProviderOrder() {
  const list = document.getElementById("providerList");
  list._limitsMarkup = null;
  const newOrder = Array.from(list.querySelectorAll(".provider-item"))
    .map(el => el.dataset.key)
    .filter(Boolean);
  state.providerOrder = newOrder;
  list.classList.add("is-custom-order");
  document.getElementById("providersSub").textContent = newOrder.length + " providers · your order";
  if (state.report && Array.isArray(state.report.providers)) {
    const idxMap = new Map(newOrder.map((k, i) => [k, i]));
    state.report.providers.sort((a, b) => (idxMap.get(a.key) ?? 999) - (idxMap.get(b.key) ?? 999));
  }
  if (apiAvailable() && window.pywebview.api.save_provider_order) {
    window.pywebview.api.save_provider_order(newOrder);
  }
  return newOrder;
}

function moveProviderByKeyboard(row, dir) {
  const item = row.closest(".provider-item");
  const list = document.getElementById("providerList");
  if (!item || !list) return;
  const sibling = dir < 0 ? item.previousElementSibling : item.nextElementSibling;
  if (!sibling || !sibling.classList.contains("provider-item")) return;
  const oldRect = sibling.getBoundingClientRect();
  if (dir < 0) list.insertBefore(item, sibling);
  else list.insertBefore(sibling, item);
  if (!prefersReducedMotion()) animateFlipSibling(sibling, oldRect.left, oldRect.top);
  row.focus({ focusVisible: true });
  const order = commitProviderOrder();
  const name = [item.querySelector(".provider-name")?.textContent, item.querySelector(".pc-nameline .acct-tag")?.textContent]
    .map(t => (t || "").trim()).filter(Boolean).join(", ") || "Provider";
  announce(`${name} moved to position ${order.indexOf(item.dataset.key) + 1} of ${order.length}`);
}

function bindProviderInteractions() {
  const list = document.getElementById("providerList");
  const scroller = document.getElementById("scrollBody");

  list.addEventListener("keydown", (e) => {
    if (!e.altKey || !["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(e.key)) return;
    const row = e.target.closest(".provider-row");
    if (!row) return;
    e.preventDefault();
    if (filteredProviders()) {
      announce("Show all providers to change their order");
      return;
    }
    const dir = (e.key === "ArrowUp" || e.key === "ArrowLeft") ? -1 : 1;
    moveProviderByKeyboard(row, dir);
  });

  list.addEventListener("click", (e) => {
    const row = e.target.closest(".provider-row");
    if (!row) return;
    if (state.suppressNextClick) {
      state.suppressNextClick = false;
      e.preventDefault();
      e.stopPropagation();
      return;
    }
    toggleProviderByKey(row.dataset.rowKey);
  });

  list.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 || filteredProviders()) return;
    if (e.pointerType === "touch" && !e.target.closest(".drag-grip")) return;
    const row = e.target.closest(".provider-row");
    if (!row) return;
    const item = row.closest(".provider-item");
    if (!item) return;

    dragState.pointerId = e.pointerId;
    dragState.item = item;
    dragState.row = row;
    dragState.startX = e.clientX;
    dragState.startY = e.clientY;
    dragState.anchorX = e.clientX;
    dragState.anchorY = e.clientY;
    dragState.lastClientX = e.clientX;
    dragState.lastClientY = e.clientY;
    dragState.scrollStart = scroller.scrollTop;
    dragState.active = false;
  });

  window.addEventListener("pointermove", (e) => {
    if (dragState.pointerId === null || e.pointerId !== dragState.pointerId || !dragState.item) return;
    if (!dragState.item.isConnected) {
      finishDrag();
      return;
    }
    const dyRaw = e.clientY - dragState.startY;
    const dxRaw = e.clientX - dragState.startX;

    if (!dragState.active) {
      if (Math.hypot(dxRaw, dyRaw) < 6) return;
      dragState.active = true;
      dragState.anchorX = e.clientX;
      dragState.anchorY = e.clientY;
      dragState.scrollStart = scroller.scrollTop;
      state.suppressNextClick = true;
      document.body.classList.add("dragging-active");
      dragState.item.classList.add("dragging");
      dragState.item.style.transition = "none";
      if (apiAvailable() && window.pywebview.api.set_ui_busy) {
        window.pywebview.api.set_ui_busy(true);
      }
      startDragAutoScroll();
    }

    e.preventDefault();
    dragState.lastClientX = e.clientX;
    dragState.lastClientY = e.clientY;
    updateDraggedPosition();
  }, { passive: false });

  function finishDrag() {
    if (dragState.pointerId === null) return;
    cancelAnimationFrame(dragState.autoScrollRaf);
    const item = dragState.item;
    const wasActive = dragState.active;
    const hadPendingRender = dragState.pendingRender;

    dragState.pointerId = null;
    dragState.item = null;
    dragState.row = null;
    dragState.active = false;
    dragState.pendingRender = false;

    function flushPendingRender() {
      if (!hadPendingRender || !state.report) return;
      if (dragState.active || dragState.pointerId !== null) {
        dragState.pendingRender = true;
        return;
      }
      renderReport(state.report, false);
    }

    if (!wasActive || !item) {
      if (hadPendingRender) {
        setTimeout(flushPendingRender, 0);
      }
      return;
    }

    document.body.classList.remove("dragging-active");
    if (!item.isConnected) {
      syncUiBusy();
      setTimeout(() => { state.suppressNextClick = false; }, 60);
      if (hadPendingRender) {
        setTimeout(flushPendingRender, 0);
      }
      return;
    }

    const reduced = prefersReducedMotion();
    item.style.transition = reduced ? "none" : "transform 0.24s cubic-bezier(0.22, 1, 0.36, 1), box-shadow 0.22s ease";
    item.style.transform = "translate3d(0, 0, 0) scale(1) rotate(0deg)";
    setTimeout(() => {
      item.classList.remove("dragging");
      item.style.transition = "";
      item.style.transform = "";
      if (hadPendingRender) {
        flushPendingRender();
        return;
      }
      if (!reduced) {
        item.classList.remove("just-dropped");
        void item.offsetWidth;
        item.classList.add("just-dropped");
        setTimeout(() => item.classList.remove("just-dropped"), 460);
      }
    }, reduced ? 0 : 240);

    commitProviderOrder();
    syncUiBusy();
    setTimeout(() => { state.suppressNextClick = false; }, 60);
  }

  window.addEventListener("pointerup", finishDrag);
  window.addEventListener("pointercancel", finishDrag);
}

function updateDraggedPosition() {
  const item = dragState.item;
  if (!item || !dragState.active) return;
  const list = document.getElementById("providerList");
  const scroller = document.getElementById("scrollBody");

  const scrollDelta = scroller.scrollTop - dragState.scrollStart;
  let offsetX = dragState.lastClientX - dragState.anchorX;
  let offsetY = (dragState.lastClientY - dragState.anchorY) + scrollDelta;
  const tilt = prefersReducedMotion() ? 0 : Math.max(-1.6, Math.min(1.6, offsetX * 0.035));
  item.style.transform = `translate3d(${offsetX.toFixed(1)}px, ${offsetY.toFixed(1)}px, 0) scale(1.028) rotate(${tilt.toFixed(2)}deg)`;

  const px = dragState.lastClientX;
  const py = dragState.lastClientY;
  const items = Array.from(list.querySelectorAll(".provider-item"));
  const fromIdx = items.indexOf(item);
  if (fromIdx < 0) return;

  let target = null;
  let toIdx = -1;
  for (let i = 0; i < items.length; i++) {
    const el = items[i];
    if (el === item) continue;
    const r = el.getBoundingClientRect();
    const mx = r.width * 0.12;
    const my = r.height * 0.12;
    if (px >= r.left + mx && px <= r.right - mx && py >= r.top + my && py <= r.bottom - my) {
      target = el;
      toIdx = i;
      break;
    }
  }
  if (!target || toIdx < 0) return;

  const beforeRects = new Map();
  items.forEach(el => {
    if (el !== item) {
      const r = el.getBoundingClientRect();
      beforeRects.set(el, { left: r.left, top: r.top });
    }
  });
  const itemBeforeLeft = item.offsetLeft;
  const itemBeforeTop = item.offsetTop;

  if (fromIdx < toIdx) {
    list.insertBefore(item, target.nextElementSibling);
  } else {
    list.insertBefore(item, target);
  }

  dragState.anchorX += item.offsetLeft - itemBeforeLeft;
  dragState.anchorY += item.offsetTop - itemBeforeTop;
  offsetX = dragState.lastClientX - dragState.anchorX;
  offsetY = (dragState.lastClientY - dragState.anchorY) + scrollDelta;
  item.style.transform = `translate3d(${offsetX.toFixed(1)}px, ${offsetY.toFixed(1)}px, 0) scale(1.02)`;

  if (!prefersReducedMotion()) {
    beforeRects.forEach((oldPos, el) => animateFlipSibling(el, oldPos.left, oldPos.top));
  }
}

function animateFlipSibling(el, oldLeft, oldTop) {
  const rect = el.getBoundingClientRect();
  const dx = oldLeft - rect.left;
  const dy = oldTop - rect.top;
  if (Math.abs(dx) < 1 && Math.abs(dy) < 1) return;
  el.style.transition = "none";
  el.style.transform = `translate3d(${dx.toFixed(1)}px, ${dy.toFixed(1)}px, 0)`;
  requestAnimationFrame(() => {
    el.style.transition = "transform 0.22s cubic-bezier(0.22, 1, 0.36, 1)";
    el.style.transform = "translate3d(0, 0, 0)";
  });
}

function startDragAutoScroll() {
  const scroller = document.getElementById("scrollBody");
  function tick() {
    if (!dragState.active) return;
    const rect = scroller.getBoundingClientRect();
    const y = dragState.lastClientY;
    const edge = 44;
    if (y < rect.top + edge && scroller.scrollTop > 0) {
      scroller.scrollTop -= Math.ceil(((rect.top + edge - y) / edge) * 6);
      updateDraggedPosition();
    } else if (y > rect.bottom - edge && scroller.scrollTop < scroller.scrollHeight - scroller.clientHeight) {
      scroller.scrollTop += Math.ceil(((y - (rect.bottom - edge)) / edge) * 6);
      updateDraggedPosition();
    }
    dragState.autoScrollRaf = requestAnimationFrame(tick);
  }
  dragState.autoScrollRaf = requestAnimationFrame(tick);
}

function showFirstLoadFailure(code = "") {
  if (state.report) return;
  const heroSection = document.getElementById("heroSection");
  heroSection.classList.remove("is-loading");
  heroSection.removeAttribute("aria-busy");
  document.getElementById("heroValue").textContent = "Unavailable";
  document.getElementById("heroTokens").textContent = "Usage could not be loaded";
  document.getElementById("heroTokensContext").textContent = "";
  const heroMeta = document.getElementById("heroMeta");
  if (code === "APP-901") {
    heroMeta.innerHTML = 'Local tracker stopped responding. <button class="btn-secondary recovery-btn" id="firstLoadRestartBtn" type="button" data-recovery-action="restart_service">Restart service</button>';
  } else {
    heroMeta.textContent = "Press refresh to try again";
  }
}

let usageRequest = 0;
let usageInFlight = 0;
const USAGE_CACHE_TTL_MS = 20000;
const usageReportCache = new Map();
let usageScopeChanging = false;

// Never put a cached value from a different computer or period under the
// selected controls. Keep those controls available even when a read fails.
function showReportChange(phase = "") {
  const notice = document.getElementById("reportNotice");
  const retry = document.getElementById("retryReport");
  const stack = document.getElementById("sectionStack");
  const loading = phase === "loading";
  const wasRetrying = document.activeElement === retry;
  usageScopeChanging = !!phase;
  stack.classList.toggle("is-changing-report", usageScopeChanging);
  notice.hidden = !phase;
  notice.dataset.loading = String(loading);
  retry.hidden = !phase || loading;
  if (wasRetrying) document.getElementById("refreshBtn").focus({ preventScroll: true });
  if (!phase) return;
  const period = { today: "Today", week: "Last 7 days", month: "This month", all: "All time" }[state.period];
  const computer = state.machine === "all" ? "All computers" :
    state.report?.machines?.find(m => m.id === state.machine)?.name || "Selected computer";
  document.getElementById("scopeLabel").textContent = computer;
  document.getElementById("scopeBtn").title = "Computer scope · " + computer;
  document.getElementById("reportMessage").textContent =
    (loading ? "Loading usage" : "Usage unavailable") + " · " + period + " · " + computer;
  document.querySelectorAll("[data-plan-period]").forEach(button => {
    button.setAttribute("aria-pressed", String(button.dataset.planPeriod === state.period));
  });
}

document.getElementById("retryReport").addEventListener("click", () => {
  loadUsage(false, true, { fromSwitch: true });
});

function rememberClientView(cache, key, entry) {
  cache.delete(key);
  cache.set(key, entry);
  while (cache.size > 12) cache.delete(cache.keys().next().value);
}

function setHeroSwitching(active) {
  const hero = document.getElementById("heroSection");
  if (!hero) return;
  hero.classList.toggle("is-switching", !!active);
  if (active) hero.setAttribute("aria-busy", "true");
  else if (!hero.classList.contains("is-loading")) hero.removeAttribute("aria-busy");
}

function clearClientViewCaches() {
  usageReportCache.clear();
  if (typeof h9SummaryCache !== "undefined") h9SummaryCache.clear();
  state.h9Request++;
  state.h9Deferred = true;
}

async function loadUsage(restart = false, animateChart = false, opts = {}) {
  if (opts.background && (usageInFlight > 0 || state.h9InFlight > 0)) return;
  if (restart) clearClientViewCaches();
  const request = ++usageRequest;
  const targetPeriod = state.period;
  const targetMachine = state.machine || "all";
  const cacheKey = JSON.stringify([targetPeriod, targetMachine]);
  const btn = document.getElementById("refreshBtn");
  if (!opts.background) btn.classList.add("spinning");
  let paintedFromCache = false;
  if (usageScopeChanging && !opts.fromSwitch) showReportChange("loading");
  if (opts.fromSwitch && !restart) {
    closePriceDisclosure(false);
    showAnalysisNotice();
    if (state.h9SummaryScope !== h9ScopeKey()) document.getElementById("h9AnalyticsSection").hidden = true;
    const cached = usageReportCache.get(cacheKey);
    if (cached && (Date.now() - cached.at) < USAGE_CACHE_TTL_MS &&
        (cached.report.scope === "local-fallback") === (state.report?.scope === "local-fallback")) {
      paintedFromCache = true;
      if (usageScopeChanging) showReportChange();
      renderReport(cached.report, animateChart);
    } else {
      if (state.report) showReportChange("loading");
      setHeroSwitching(true);
    }
  }
  usageInFlight++;
  // While the first load waits for the tracker, ask the desktop whether it is really
  // upgrading the data (it has identified its own service and the stored schema is
  // behind). A slow spoke read is not an update, so never infer this from elapsed time.
  let startStatePoll = 0;
  if (!state.report && !opts.background && apiHas("service_start_state")) {
    const showStartState = async () => {
      let info = null;
      try {
        info = await window.pywebview.api.service_start_state();
      } catch (err) {
        return;
      }
      if (!info || !info.updating || state.report) return;
      const hero = document.getElementById("heroSection");
      const meta = document.getElementById("heroMeta");
      if (!hero || !meta) return;
      hero.classList.add("is-first-start");
      meta.textContent = "Updating your data — this happens once after an update.";
    };
    showStartState();
    startStatePoll = window.setInterval(showStartState, 1000);
  }
  try {
    if (apiAvailable()) {
      const res = await window.pywebview.api.fetch_usage(targetPeriod, targetMachine, restart);
      if (request !== usageRequest) return;
      if (res && res.ok && res.report) {
        const scope = res.report.scope;
        const localChanged = (scope === "local-fallback") !== (state.report?.scope === "local-fallback");
        if (localChanged || scope === "unavailable") {
          // A spoke may lose or regain its hub between polls. Keep the
          // previous account's totals and tool list out of the local view.
          clearClientViewCaches();
          closePriceDisclosure(false);
          state.h9KnownTools = [];
          state.h9Summary = null;
          state.h9SummaryScope = null;
          state.h9Pinned = state.h9Hover = null;
          document.getElementById("h9AnalyticsSection").hidden = true;
          document.getElementById("h9Controls").hidden = true;
          if (state.h9View === "detail") resetH9DetailData();
        }
        if (scope === "unavailable") {
          state.report = res.report;
          showReportChange("failed");
          if (state.h9View === "detail") closeH9Detail(false);
          clearUpgradeState();
          showLoadError({ error: res.report.warning || "This computer is unavailable until the hub reconnects." }, "Usage unavailable");
          document.getElementById("liveBadge").classList.remove("pending");
          document.getElementById("liveBadge").classList.add("warn");
          document.getElementById("liveText").textContent = "Offline";
          return;
        }
        if (usageScopeChanging) showReportChange();
        reconcileCloudSync(res.report.sync);
        if (!document.hidden) rememberClientView(usageReportCache, cacheKey, { at: Date.now(), report: res.report });
        clearUpgradeState();
        renderReport(res.report, !paintedFromCache && animateChart);
        checkSuggestedPlan();
        if (state.diagnosticsOpen) {
          state.h9Deferred = true;
          if (!opts.refreshDiagnostics) loadDiagnostics(true);
        } else if (state.h9View === "detail" && state.h9Entity) {
          loadH9Detail(restart);
        } else if (h9NeedsSummary()) {
          loadH9Analytics(false, { fromSwitch: !!opts.fromSwitch });
        } else {
          state.h9Deferred = true;
        }
      } else {
        const errParts = loadErrorParts(res, "Could not refresh usage");
        showLoadError(res, "Could not refresh usage");
        if (upgradeStateLatched()) return;
        showToast((res && res.error) || "Could not refresh usage");
        document.getElementById("liveBadge").classList.remove("pending");
        document.getElementById("liveBadge").classList.add("warn");
        document.getElementById("liveText").textContent = "Unavailable";
        showFirstLoadFailure(errParts.code || "");
      }
    }
  } catch (err) {
    if (request !== usageRequest) return;
    showLoadError(null, "Could not refresh usage");
    if (upgradeStateLatched()) return;
    showToast("Refresh failed");
    showFirstLoadFailure("");
  } finally {
    if (startStatePoll) window.clearInterval(startStatePoll);
    usageInFlight = Math.max(0, usageInFlight - 1);
    if (request === usageRequest) {
      if (usageScopeChanging) {
        if (upgradeStateLatched()) document.getElementById("reportNotice").hidden = true;
        else showReportChange("failed");
      }
      btn.classList.remove("spinning");
      if (!state.h9InFlight) setHeroSwitching(false);
    }
  }
}
