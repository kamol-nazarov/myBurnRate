/* Wire UI Controls */
document.getElementById("scopeBtn").addEventListener("click", toggleScopePopover);
document.getElementById("pinBtn").addEventListener("click", window.toggleTopmost);
document.getElementById("scopeBackdrop").addEventListener("click", () => closeScopePopover(true));
document.getElementById("refreshBtn").addEventListener("click", () => loadUsage(true, true));
document.getElementById("settingsBtn").addEventListener("click", () => openSettings("sources"));
document.getElementById("managePlansBtn").addEventListener("click", (event) => openSettings("plans", event.currentTarget));
document.getElementById("settingsDoneBtn").addEventListener("click", () => closeSettings(true));
document.querySelectorAll(".sheet-tab").forEach(btn => {
  btn.addEventListener("click", () => setSettingsTab(btn.dataset.tab));
});
document.getElementById("sheetBody").addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button || state.settingsTab !== "plans") return;
  if (button.id === "reloadPlansBtn") loadPlanSettings();
  else if (button.id === "cancelPlanEditBtn") cancelPlanEdit();
  else if (button.dataset.planAction) editPlan(button.dataset.planAction, Number(button.dataset.planId), Number(button.dataset.termId));
});
document.getElementById("sheetBody").addEventListener("input", (event) => {
  const editor = state.planSettings.editor;
  if (editor && event.target.form?.id === "planEditor") editor.values[event.target.name] = event.target.value;
});
document.getElementById("sheetBody").addEventListener("submit", (event) => {
  if (event.target.id !== "planEditor") return;
  event.preventDefault();
  submitPlanEdit(event.target);
});
document.querySelector(".sheet-tabs").addEventListener("keydown", (e) => {
  const tabs = Array.from(document.querySelectorAll(".sheet-tab"));
  const at = tabs.indexOf(document.activeElement);
  if (at < 0) return;
  let next = -1;
  if (e.key === "ArrowRight") next = (at + 1) % tabs.length;
  else if (e.key === "ArrowLeft") next = (at - 1 + tabs.length) % tabs.length;
  else if (e.key === "Home") next = 0;
  else if (e.key === "End") next = tabs.length - 1;
  if (next < 0) return;
  e.preventDefault();
  setSettingsTab(tabs[next].dataset.tab);
  tabs[next].focus();
});
document.getElementById("sheetBody").addEventListener("keydown", (e) => {
  const group = e.target.closest && e.target.closest('[role="radiogroup"]');
  if (!group || !["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(e.key)) return;
  const radios = Array.from(group.querySelectorAll('[role="radio"]'));
  const at = radios.indexOf(document.activeElement);
  if (at < 0) return;
  e.preventDefault();
  const step = (e.key === "ArrowRight" || e.key === "ArrowDown") ? 1 : -1;
  const nextRadio = radios[(at + step + radios.length) % radios.length];
  nextRadio.focus();
  nextRadio.click();
});

/* Escape closes the topmost layer: scope menu, then an open editor or form, then the settings sheet. */
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || e.defaultPrevented) return;
  if (closeCpSelect(true)) { e.preventDefault(); return; }
  if (closeScopePopover(true)) { e.preventDefault(); return; }
  if (closeH9RangePopover(true)) { e.preventDefault(); return; }
  if (state.diagnosticsOpen && !state.settingsOpen) { e.preventDefault(); closeDiagnostics(true); return; }
  if (state.settingsOpen) {
    e.preventDefault();
    if (state.settingsTab === "plans") {
      if (state.planSettings.editor) cancelPlanEdit();
      else closeSettings(true);
      return;
    }
    if (state.settingsTab === "sources" && state.editingSource) {
      const src = state.editingSource;
      state.editingSource = null;
      state.editingProfile = null;
      renderSettingsBody();
      document.getElementById("cfg_" + src)?.focus();
    } else if (state.settingsTab === "sources" && state.addingProvider) {
      const src = state.addingProvider;
      state.addingProvider = null;
      state.addDraft = null;
      renderSettingsBody();
      document.getElementById("addProfBtn_" + src)?.focus();
    } else if (state.settingsTab === "sources" && document.getElementById("sourceQuery").value) {
      resetSourceSearch();
    } else if (state.settingsTab === "computers" && state.removeConfirmId) {
      state.removeConfirmId = null;
      renderSettingsBody();
    } else if (state.settingsTab === "computers" && state.changePwOpen) {
      if (state.changePwBusy) return;
      state.changePwOpen = false;
      state.changePwError = null;
      renderSettingsBody();
      document.getElementById("h5ChangePwToggleBtn")?.focus();
    } else {
      closeSettings(true);
    }
    return;
  }
  if (!state.diagnosticsOpen && state.h9View !== "detail" && !document.getElementById("pricingExplanation").hidden) {
    e.preventDefault();
    closePriceDisclosure(true);
    return;
  }
  const ob = state.onboarding;
  const onboardingActive = !state.report || !getNormalizedProviders(state.report).length;
  if (ob && ob.expanded) {
    const src = ob.expanded;
    ob.expanded = null;
    ob.error = "";
    ob.draft = { source: "", value: "" };
    if (onboardingActive) {
      e.preventDefault();
      rebuildOnboarding({ force: true });
      focusOnboardingToggle(src);
      return;
    }
  }
  if (!state.diagnosticsOpen && state.h9Pinned != null && state.h9View !== "detail") {
    e.preventDefault();
    state.h9Pinned = null;
    if (state.h9Summary) renderH9ChartHover(state.h9Summary);
    return;
  }
  if (!state.diagnosticsOpen && state.h9DetailPinned != null && state.h9View === "detail") {
    e.preventDefault();
    state.h9DetailPinned = null;
    if (state.h9EntityData) renderH9DetailHover(state.h9EntityData);
    return;
  }
  if (!state.diagnosticsOpen && state.h9View === "detail") {
    e.preventDefault();
    closeH9Detail(true);
  }
});
document.querySelectorAll(".period-pill").forEach(btn => {
  btn.addEventListener("click", () => {
    const nextPeriod = btn.dataset.period;
    const nextWindow = h9WindowForPeriod(nextPeriod);
    if (nextPeriod === state.period && nextWindow === state.analyticsWindow && !isMoreWindowActive()) return;
    state.period = nextPeriod;
    state.analyticsWindow = nextWindow;
    document.querySelectorAll(".period-pill").forEach(b => {
      const on = b === btn;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", String(on));
    });
    updatePeriodIndicator();
    if (apiAvailable()) window.pywebview.api.save_period(state.period);
    if (apiHas("save_analytics_window")) window.pywebview.api.save_analytics_window(state.analyticsWindow);
    renderH9Ranges();
    loadUsage(false, true, { fromSwitch: true });
  });
});
document.getElementById("tabBtn").addEventListener("click", () => {
  if (apiHas("show_tab")) window.pywebview.api.show_tab();
  else if (apiHas("minimize_window")) window.pywebview.api.minimize_window();
});
document.getElementById("closeBtn").addEventListener("click", () => {
  if (apiAvailable()) window.pywebview.api.close_window();
});
document.querySelectorAll(".rz").forEach(el => {
  el.addEventListener("mousedown", (e) => {
    if (e.button === 0 && apiAvailable()) {
      e.preventDefault();
      window.pywebview.api.begin_resize(el.dataset.edge);
    }
  });
});

let _segResizeRaf = 0;
window.addEventListener("resize", () => {
  if (document.getElementById("scopePopover").classList.contains("open")) positionScopePopover();
  if (document.getElementById("h9RangePopover")?.classList.contains("open")) positionH9RangePopover();
  if (!_segResizeRaf) {
    _segResizeRaf = requestAnimationFrame(() => {
      _segResizeRaf = 0;
      if (state.report) {
        renderChart(false);
        renderUsageLeaders();
      }
      const acctCard = document.getElementById("h5AccountCard");
      if (acctCard && state.settingsOpen && state.settingsTab === "computers") h5SyncSegThumbs(acctCard, false);
      const obPanel = document.querySelector("#providerList .h5-ob-account");
      if (obPanel && !obPanel.hidden) h5SyncSegThumbs(obPanel, false);
    });
  }
});

bindChartScrub();
bindProviderInteractions();
bindOnboarding();
