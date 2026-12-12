// H5
function h5RelativeTime(iso) {
  if (!iso) return "";
  const ms = Date.parse(String(iso));
  if (Number.isNaN(ms)) return "";
  const diffMin = Math.max(0, Math.round((Date.now() - ms) / 60000));
  if (diffMin < 1) return "just now";
  if (diffMin < 60) return `${diffMin} min ago`;
  const diffHr = Math.round(diffMin / 60);
  if (diffHr < 24) return `${diffHr} h ago`;
  const diffDay = Math.round(diffHr / 24);
  if (diffDay === 1) return "yesterday";
  return `${diffDay} d ago`;
}

function h5ErrorGuidance(code) {
  const c = String(code || "");
  if (c === "AUTH-101") return "Check them and try again.";
  if (c === "AUTH-102") return "Wait a moment and try again.";
  if (c === "AUTH-103") return "Switch to Sign in to use that account.";
  if (c === "AUTH-104") return "Switch to Create account on a new hub.";
  if (c === "AUTH-105") return "Pick a longer password and try again.";
  if (c === "AUTH-106") return "Check the email address and try again.";
  if (c === "AUTH-107") return "Sign in again to continue.";
  if (c === "AUTH-108") return "Check the code or request a fresh one.";
  if (c === "CLOUD-409") return "Remove an unused computer first to free a slot.";
  if (c === "CLOUD-413") return "Cloud storage limit reached.";
  if (c === "CLOUD-503") return "Email service is temporarily busy. Try again shortly.";
  if (c === "DEV-301") return "Sign in again to re-add this computer.";
  if (c === "DEV-302") return "Choose a different name for this computer.";
  if (c === "NET-001" || c === "NET-002" || c === "NET-003") return "Check your connection and try again.";
  if (c === "SYNC-201") return "Usage on this computer stays saved locally.";
  return "";
}

function h5NormalizeErr(res, fallbackMsg) {
  const code = String((res && res.code) || "").trim();
  let msg = String((res && (res.message || res.error)) || fallbackMsg || "Something went wrong.").trim();
  if (code) {
    const suffix = " Error " + code;
    if (msg.endsWith(suffix)) msg = msg.slice(0, -suffix.length).trim();
  }
  return { code, message: msg };
}

// sign_out clears this computer before it contacts the hub, so NET-001 from it means the
// computer is signed out but the hub was never told. Say that, not the generic NET-001 text.
function h5SignOutHubNotToldErr() {
  return {
    code: "NET-001",
    message: "Signed out on this computer, but your hub couldn't be reached.",
    guidance: "Your hub still trusts this computer. It will be told when you next sign in here, or you can remove this computer from another one.",
  };
}

function h5RenderErrBanner(errObj, opts = {}) {
  if (!errObj || (!errObj.message && !errObj.code)) return "";
  const allowSyncActions = !!(opts && opts.allowSyncActions);
  const allowRestart = !(opts && opts.allowRestart === false);
  const code = String(errObj.code || "").trim();
  const msg = h5NormalizeErr(errObj).message;
  const rawError = String(errObj.rawError || "").trim();
  const guide = typeof errObj.guidance === "string" ? errObj.guidance : h5ErrorGuidance(code);
  const tail = code ? `${guide ? guide + " " : ""}Error ${code}` : guide;
  let actionHtml = "";
  if (code === "APP-901" && allowRestart && !/\bType DELETE\b/i.test(msg)) {
    actionHtml = '<button class="btn-secondary recovery-btn" type="button" data-recovery-action="restart_service">Restart service</button>';
  } else if (allowSyncActions) {
    if (rawError === "hub_rejected" || code === "AUTH-101" || code === "AUTH-107" || code === "DEV-301") {
      actionHtml = '<button class="btn-secondary recovery-btn" type="button" data-recovery-action="sign_in">Sign in again</button>';
    } else if (rawError === "hub_unreachable" || rawError === "sync_failed" || code === "NET-001" || code === "SYNC-201") {
      actionHtml = '<button class="btn-secondary recovery-btn" type="button" data-recovery-action="retry_sync">Retry sync now</button>';
    }
  }
  return `
    <div class="h5-err" role="alert">
      <b>${esc(msg)}</b>
      ${tail ? `<span>${esc(tail)}</span>` : ""}
      ${actionHtml ? `<div class="h5-err-actions">${actionHtml}</div>` : ""}
    </div>`;
}

// Only a fresh collector response may supersede a transport error. Keep
// rejected credentials, in-flight requests and newer failures visible.
function reconcileCloudSync(sync) {
  if (!sync || sync.role !== "spoke" || sync.failing || sync.circuitOpen ||
      sync.lastError || sync.lastSyncError || sync.usageRefused) return;
  const success = Date.parse(sync.lastSyncAt || sync.lastSuccessAt || "");
  if (!Number.isFinite(success)) return;
  const data = state.settingsData;
  const spoke = data?.setup?.spokeConfig;
  const previous = data?.syncState;
  if (!spoke?.enabled || spoke.requiresHubSignIn || previous?.status === "syncing") return;
  if (spoke.lastSyncError && !["hub_unreachable", "sync_failed"].includes(spoke.lastSyncError)) return;
  if (previous?.code && !["NET-001", "NET-002", "SYNC-201"].includes(previous.code)) return;
  if (!spoke.lastSyncError && previous?.status !== "error" && !spoke.circuitOpen) return;
  const last = Date.parse(spoke.lastSyncAt || "");
  const failed = Date.parse(previous?.failedAt || "");
  if (previous?.status === "error" && !Number.isFinite(failed)) return;
  if (success <= Math.max(last || 0, failed || 0)) return;
  Object.assign(spoke, {
    lastSyncAt: sync.lastSyncAt || sync.lastSuccessAt, lastSyncError: null,
    circuitOpen: false, nextRetrySeconds: null, pendingEvents: sync.pendingEvents ?? spoke.pendingEvents,
  });
  data.syncState = { status: "ok", code: null, message: null };
  // Never re-create a password, pairing or account form while it is open.
  const card = document.getElementById("h5AccountCard");
  const badge = card?.querySelector('[data-cloud-signed-in="1"] .state-badge');
  const detail = card?.querySelector('[data-cloud-slot="sync"]');
  if (badge && detail) {
    badge.classList.replace("warn", "ok");
    badge.textContent = "Syncing";
    detail.innerHTML = spoke.pendingEvents > 0 ? syncBackoffBadgeHtml(h5AccountContextData()) : "";
  }
}

function h5AccountContextData() {
  const sData = state.settingsData || {};
  const obData = (state.onboarding && state.onboarding.data) || {};
  const sSetup = (sData.setup && typeof sData.setup === "object") ? sData.setup : {};
  const obSetup = (obData.setup && typeof obData.setup === "object") ? obData.setup : {};
  const setup = Object.keys(sSetup).length ? sSetup : obSetup;
  const sAccount = (sSetup.account && typeof sSetup.account === "object" && Object.keys(sSetup.account).length)
    ? sSetup.account
    : null;
  const obAccount = (obSetup.account && typeof obSetup.account === "object") ? obSetup.account : {};
  const account = sAccount || obAccount;
  const sSpoke = (sSetup.spokeConfig && typeof sSetup.spokeConfig === "object" && Object.keys(sSetup.spokeConfig).length)
    ? sSetup.spokeConfig
    : null;
  const obSpoke = (obSetup.spokeConfig && typeof obSetup.spokeConfig === "object") ? obSetup.spokeConfig : {};
  const spoke = sSpoke || obSpoke;
  const machines = (Array.isArray(sData.machines) && sData.machines.length)
    ? sData.machines
    : (Array.isArray(obData.machines) ? obData.machines : []);
  const syncState = sData.syncState || obData.syncState || {};
  const hasOwnerSession = !!(
    sData.hasOwnerSession
    || spoke.hasOwnerSession
    || obData.hasOwnerSession
    || (spoke.enabled && (spoke.hubConfigured || spoke.hubUrl))
    || obData.hubConnected
  );
  const expired = !!(spoke.ownerSessionExpiresAt && Date.parse(spoke.ownerSessionExpiresAt) <= Date.now());
  const signedIn = hasOwnerSession && !expired;
  const email = String(
    sData.accountEmail
    || account.email
    || account.username
    || obData.accountEmail
    || ""
  ).trim();
  const computerName = String(
    setup.computerName
    || sData.computerName
    || obData.computerName
    || ""
  ).trim();
  const syncErrMap = {
    hub_unreachable: "Could not reach the hub",
    hub_rejected: "Hub rejected this computer's sync credential",
    sync_failed: "Sync failed",
  };
  const syncCodeMap = {
    hub_unreachable: "NET-001",
    hub_rejected: "AUTH-101",
    sync_failed: "SYNC-201",
  };
  const syncErrRaw = spoke.lastSyncError ? String(spoke.lastSyncError) : "";
  const syncErrMapped = syncErrRaw
    ? (Object.hasOwn(syncErrMap, syncErrRaw) ? syncErrMap[syncErrRaw] || "Sync failed" : "Sync failed")
    : "";
  const syncErrCode = String(
    syncState.code
    || (syncState.status === "error" ? "SYNC-201" : "")
    || (syncErrRaw ? (Object.hasOwn(syncCodeMap, syncErrRaw) ? syncCodeMap[syncErrRaw] || "SYNC-201" : "SYNC-201") : "")
  ).trim();
  const syncErrMsg = syncErrCode
    ? String(syncState.message || syncErrMapped || "Signed in, but the first sync didn't finish. It will retry.")
    : "";
  const pendingEvents = Number(spoke.pendingEvents || 0);
  const nextRetrySeconds = spoke.nextRetrySeconds !== null && spoke.nextRetrySeconds !== undefined && Number.isFinite(Number(spoke.nextRetrySeconds))
    ? Number(spoke.nextRetrySeconds)
    : null;
  return {
    signedIn,
    email,
    computerName,
    account,
    machines,
    currentMachineId: String(account.machineId || ""),
    syncStatus: String(syncState.status || (signedIn ? "syncing" : "idle")),
    syncErrRaw,
    syncErrCode,
    syncErrMsg,
    pendingEvents,
    nextRetrySeconds,
    circuitOpen: !!spoke.circuitOpen,
  };
}

function h5MachinesListHtml(machines, currentMachineId, canRemove, noAnim = false) {
  const list = Array.isArray(machines) ? machines : [];
  if (!list.length) {
    return '<div class="h5-hint">Waiting for this computer to appear in Computers…</div>';
  }
  return `<div class="h5-comp-list${noAnim ? " no-anim" : ""}">
    ${list.map(m => {
      const mid = String(m.id || "");
      const isCur = !!(m.isCurrent || m.isLocal || (currentMachineId && mid === currentMachineId));
      const rel = h5RelativeTime(m.lastSeenAt);
      let meta = "";
      if (isCur) {
        meta = rel ? `Synced ${rel}` : "Syncing…";
      } else if (rel) {
        meta = m.online !== false ? `Synced ${rel}` : `Last seen ${rel}`;
      } else {
        meta = m.online !== false ? "Connected" : "Offline";
      }
      const confirming = canRemove && !isCur && state.removeConfirmId === mid;
      const removing = canRemove && !isCur && state.removeBusyId === mid;
      return `
        <div class="h5-comp-row" data-machine-id="${esc(mid)}">
          <div class="h5-comp-info">
            <div class="h5-comp-name-row">
              <span class="cloud-live-dot ${m.online !== false ? "" : "off"}" aria-hidden="true"></span>
              <span class="h5-comp-name">${esc(m.name || mid)}</span>
              ${isCur ? '<span class="state-badge ok">This computer</span>' : ""}
            </div>
            <div class="h5-comp-meta">${esc(meta)}</div>
          </div>
          ${canRemove && !isCur && !confirming ? `
            <div class="h5-comp-actions">
              <button class="btn-secondary" type="button" data-h5-remove-ask="${esc(mid)}" ${removing ? "disabled" : ""}>${removing ? "Removing…" : "Remove"}</button>
            </div>
          ` : ""}
          ${confirming ? `
            <div class="h5-comp-confirm">
              <span>Remove ${esc(m.name || mid)}?</span>
              <div class="h5-comp-actions">
                <button class="btn-secondary" type="button" onclick="h5CancelRemoveComputer()" ${removing ? "disabled" : ""}>Cancel</button>
                <button class="btn-danger-quiet" type="button" data-h5-remove-confirm="${esc(mid)}" ${removing ? "disabled" : ""}>${removing ? "Removing…" : "Confirm"}</button>
              </div>
            </div>
          ` : ""}
        </div>`;
    }).join("")}
  </div>`;
}

function h5IsCloudMode(context = "settings") {
  const sData = state.settingsData || {};
  const obData = (state.onboarding && state.onboarding.data) || {};
  const info = h5AccountContextData();
  if (info.signedIn && !state.forceReauthSignIn) {
    const mode = sData.hubMode
      || obData.hubMode
      || (sData.setup && sData.setup.spokeConfig && sData.setup.spokeConfig.hubMode)
      || (obData.setup && obData.setup.spokeConfig && obData.setup.spokeConfig.hubMode);
    return mode === "cloud";
  }
  if (state.cloudTarget === "cloud") return true;
  if (state.cloudTarget === "self_hosted") return false;
  const detected = sData.hubMode
    || obData.hubMode
    || (sData.setup && sData.setup.spokeConfig && sData.setup.spokeConfig.hubMode)
    || (obData.setup && obData.setup.spokeConfig && obData.setup.spokeConfig.hubMode)
    || "cloud";
  return detected === "cloud" && apiHas("cloud_login");
}

function h5SyncSegThumbs(root, animate = true) {
  const scope = root || document;
  scope.querySelectorAll(".h5-seg").forEach(seg => {
    const thumb = seg.querySelector(".h5-seg-thumb");
    const active = seg.querySelector(".h5-seg-btn.on:not([hidden])");
    if (!thumb || !active) return;
    const applyPos = () => {
      if (!active.offsetWidth) return;
      thumb.style.width = active.offsetWidth + "px";
      thumb.style.height = active.offsetHeight + "px";
      thumb.style.transform = `translate3d(${active.offsetLeft}px, ${active.offsetTop}px, 0)`;
    };
    if (!animate) {
      seg.removeAttribute("data-thumb-ready");
      applyPos();
      requestAnimationFrame(() => {
        applyPos();
        seg.setAttribute("data-thumb-ready", "1");
      });
    } else {
      if (seg.getAttribute("data-thumb-ready") !== "1") {
        seg.setAttribute("data-thumb-ready", "1");
      }
      applyPos();
    }
  });
}

function h5PairBoxInnerHtml() {
  const pairIssued = state.cloudPairCodeIssued;
  if (!pairIssued || !pairIssued.code) return "";
  return `
    <div class="cloud-pair-box" id="cloudPairCodeBox">
      <div class="h5-hint">Enter this one-time code on your other computer (expires in 5 minutes):</div>
      <div class="cloud-pair-row">
        <code class="cloud-pair-pill" id="cloudPairCodeValue">${esc(pairIssued.code)}</code>
        <button class="btn-secondary ${state.cloudPairCopied ? "cloud-pair-copied" : ""}" id="cloudCopyBtn" type="button" onclick="cloudCopyPairingCode()">${state.cloudPairCopied ? "Copied ✓" : "Copy"}</button>
        <button class="btn-secondary" type="button" onclick="cloudDismissPairingCode()">Done</button>
      </div>
      <div class="cloud-timer-track" aria-hidden="true"><div class="cloud-timer-fill"></div></div>
    </div>`;
}

function h5SignedInActionsHtml(ctx, isCloud, pwAuthed) {
  const canManage = ctx === "settings";
  const prefix = ctx === "onboarding" ? "ob_" : "";
  if (!((canManage && apiHas("change_password") && !state.changePwOpen && (!isCloud || pwAuthed)) || apiHas("sign_out"))) return "";
  return `
    <div class="h5-actions" style="flex-wrap:wrap;gap:6px">
      ${canManage && apiHas("change_password") && !state.changePwOpen && (!isCloud || pwAuthed) ? `<button class="btn-secondary" id="h5ChangePwToggleBtn" type="button" onclick="h5ToggleChangePassword()">Change password</button>` : ""}
      ${canManage && isCloud && pwAuthed && apiHas("cloud_email_change_request") && !state.cloudEmailOpen ? `<button class="btn-secondary" id="cloudChangeEmailBtn" type="button" onclick="cloudToggleEmailChange()">Change email</button>` : ""}
      ${canManage && isCloud && pwAuthed && apiHas("cloud_delete_account") && !state.cloudDeleteOpen ? `<button class="btn-danger-quiet" id="cloudDeleteToggleBtn" type="button" onclick="cloudToggleDeleteAccount()">Delete account</button>` : ""}
      ${apiHas("sign_out") ? `<button class="btn-secondary" id="${prefix}h5SignOutBtn" type="button" onclick="h5SignOut()" ${state.signOutBusy ? "disabled" : ""}>${state.signOutBusy ? "Signing out…" : "Sign out"}</button>` : ""}
    </div>`;
}

function h5ChangePwFormHtml() {
  if (!state.changePwOpen) return "";
  return `
    <form class="h5-pw-form" id="h5ChangePwForm" autocomplete="off" novalidate onsubmit="event.preventDefault();h5SubmitChangePassword()">
      <div data-drawer-err="pw">${state.changePwError ? h5RenderErrBanner(state.changePwError) : ""}</div>
      <div class="h5-field">
        <label for="h5CurPass">Current password</label>
        <input class="text-input" id="h5CurPass" type="password" autocomplete="current-password" placeholder="Current password"/>
      </div>
      <div class="h5-field">
        <label for="h5NewPass">New password</label>
        <input class="text-input" id="h5NewPass" type="password" autocomplete="new-password" placeholder="At least 12 characters"/>
      </div>
      <div class="h5-field">
        <label for="h5ConfirmPass">Confirm new password</label>
        <input class="text-input" id="h5ConfirmPass" type="password" autocomplete="new-password" placeholder="Confirm new password"/>
      </div>
      <div class="h5-actions">
        <button class="btn-secondary" id="h5CancelPwBtn" type="button" onclick="h5ToggleChangePassword()" ${state.changePwBusy ? "disabled" : ""}>Cancel</button>
        <button class="btn-primary" id="h5SavePwBtn" type="submit" ${state.changePwBusy ? "disabled" : ""}>${state.changePwBusy ? "Updating…" : "Update password"}</button>
      </div>
    </form>`;
}

function h5EmailChangeFormHtml() {
  if (!state.cloudEmailOpen) return "";
  return `
    <form class="h5-pw-form" id="cloudEmailChangeForm" autocomplete="off" novalidate onsubmit="event.preventDefault();cloudSubmitEmailChange()">
      <div data-drawer-err="email">${state.cloudEmailError ? h5RenderErrBanner(state.cloudEmailError) : ""}</div>
      ${state.cloudEmailStep === "confirm" ? `
        <div class="h5-hint">Enter the 6-digit code sent to ${esc(state.cloudEmailTarget)}:</div>
        <div class="h5-field">
          <label for="cloudEmailCodeInput">Verification code</label>
          <input class="text-input cloud-code-input" id="cloudEmailCodeInput" type="text" inputmode="numeric" maxlength="6" placeholder="123456"/>
        </div>
      ` : `
        <div class="h5-field">
          <label for="cloudNewEmailInput">New email address</label>
          <input class="text-input" id="cloudNewEmailInput" type="email" autocomplete="off" placeholder="new@example.com"/>
        </div>
        <div class="h5-field">
          <label for="cloudNewEmailPass">Current password</label>
          <input class="text-input" id="cloudNewEmailPass" type="password" autocomplete="current-password" placeholder="Current password"/>
        </div>
      `}
      <div class="h5-actions">
        <button class="btn-secondary" type="button" onclick="cloudToggleEmailChange()" ${state.cloudEmailBusy ? "disabled" : ""}>Cancel</button>
        <button class="btn-primary" type="submit" ${state.cloudEmailBusy ? "disabled" : ""}>${state.cloudEmailBusy ? "Working…" : (state.cloudEmailStep === "confirm" ? "Confirm email" : "Send code")}</button>
      </div>
    </form>`;
}

function h5DeleteAccountFormHtml() {
  if (!state.cloudDeleteOpen) return "";
  return `
    <form class="h5-pw-form" id="cloudDeleteForm" autocomplete="off" novalidate onsubmit="event.preventDefault();cloudSubmitDeleteAccount()">
      <div data-drawer-err="delete">${state.cloudDeleteError ? h5RenderErrBanner(state.cloudDeleteError, { allowRestart: false }) : ""}</div>
      <div class="h5-hint">This permanently deletes your cloud account, synced database, and paired devices. Local usage on your PCs is untouched.</div>
      <div class="h5-field">
        <label for="cloudDeletePass">Password</label>
        <input class="text-input" id="cloudDeletePass" type="password" autocomplete="current-password" placeholder="Current password"/>
      </div>
      <div class="h5-field">
        <label for="cloudDeleteConfirm">Type DELETE to confirm</label>
        <input class="text-input" id="cloudDeleteConfirm" type="text" autocomplete="off" placeholder="DELETE"/>
      </div>
      <div class="h5-actions">
        <button class="btn-secondary" type="button" onclick="cloudToggleDeleteAccount()" ${state.cloudDeleteBusy ? "disabled" : ""}>Cancel</button>
        <button class="btn-danger-quiet" type="submit" ${state.cloudDeleteBusy ? "disabled" : ""}>${state.cloudDeleteBusy ? "Deleting…" : "Delete my account"}</button>
      </div>
    </form>`;
}

function h5SignedOutStageHtml(ctx) {
  const hubHost = ctx === "onboarding" ? state.onboarding?.data?.hubHost : state.settingsData?.hubHost;
  const prefix = ctx === "onboarding" ? "ob_" : "";
  const idUser = ctx === "onboarding" ? "obHubAccountUser" : "hubAccountUser";
  const idPass = ctx === "onboarding" ? "obHubAccountPass" : "hubAccountPass";
  const idSetup = ctx === "onboarding" ? "obHubSetupToken" : "hubSetupToken";
  const idComp = ctx === "onboarding" ? "obHubAccountComp" : "hubAccountComp";
  const idBtn = ctx === "onboarding" ? "obHubSignInBtn" : "hubSignInBtn";
  const info = h5AccountContextData();
  const isCloud = h5IsCloudMode(ctx);
  const mode = state.accountAuthMode === "register" ? "register" : (state.accountAuthMode === "pair" && isCloud ? "pair" : "login");
  const busy = !!state.accountBusy;
  const authBusy = !!(state.accountBusy || state.cloudResetBusy);
  const emailVal = state.accountDraft.email !== "" ? state.accountDraft.email : info.email;
  const compVal = state.accountDraft.computerName !== "" ? state.accountDraft.computerName : info.computerName;

  if (isCloud && state.cloudResetOpen) {
    return `
      <form class="h5-form cloud-stage" data-cloud-ctx="${esc(ctx)}" autocomplete="off" novalidate onsubmit="event.preventDefault();cloudSubmitPasswordReset(this.dataset.cloudCtx)">
        <div data-drawer-err="reset">${state.cloudResetError ? h5RenderErrBanner(state.cloudResetError) : ""}</div>
        ${state.cloudResetStep === "confirm" ? `
          <div class="h5-hint">Enter the 6-digit code sent to ${esc(state.cloudResetEmail)} and choose a new password.</div>
          <div class="h5-field">
            <label for="${prefix}cloudResetCode">6-digit reset code</label>
            <input class="text-input cloud-code-input" id="${prefix}cloudResetCode" type="text" inputmode="numeric" maxlength="6" placeholder="123456"/>
          </div>
          <div class="h5-field">
            <label for="${prefix}cloudResetNewPass">New password</label>
            <input class="text-input" id="${prefix}cloudResetNewPass" type="password" autocomplete="new-password" placeholder="At least 12 characters"/>
          </div>
          <label class="h5-hint" style="display:flex;align-items:center;gap:6px;margin:4px 0 8px;cursor:pointer">
            <input type="checkbox" id="${prefix}cloudResetDisconnect"/> Also disconnect all paired computers
          </label>
        ` : `
          <div class="h5-hint">We'll email a 6-digit password reset code to your account address.</div>
          <div class="h5-field">
            <label for="${prefix}cloudResetEmailInput">Email</label>
            <input class="text-input" id="${prefix}cloudResetEmailInput" type="email" autocomplete="email" placeholder="you@example.com" value="${esc(emailVal)}"/>
          </div>
        `}
        <div class="h5-actions">
          <button class="btn-secondary" type="button" onclick="cloudTogglePasswordReset(false)" ${authBusy ? "disabled" : ""}>Back</button>
          <button class="btn-primary" type="submit" ${state.cloudResetBusy ? "disabled" : ""}>${state.cloudResetBusy ? "Working…" : (state.cloudResetStep === "confirm" ? "Reset password" : "Send reset code")}</button>
        </div>
      </form>`;
  }

  return `
    <form class="h5-form hub-form cloud-stage" autocomplete="off" novalidate data-hub-account-ctx="${esc(ctx)}">
      ${!isCloud && !hubHost && state.cloudTarget === "self_hosted" ? `<div class="h5-field">
        <label for="${prefix}customHubUrlInput">Self-hosted hub address</label>
        <input class="text-input" id="${prefix}customHubUrlInput" type="url" autocomplete="off" spellcheck="false" placeholder="hub.example.com" value="${esc(state.customHubUrl || "")}" oninput="state.customHubUrl=this.value"/>
      </div>` : ""}
      ${isCloud && mode === "pair" ? `
        <div class="h5-hint">Generate an 8-character code on an already signed-in computer under Settings &rarr; Add another computer.</div>
        <div class="h5-field">
          <label for="${prefix}cloudPairCodeInput">8-character pairing code</label>
          <input class="text-input cloud-code-input" id="${prefix}cloudPairCodeInput" type="text" autocomplete="off" spellcheck="false" placeholder="K7M4-P9QX" style="text-transform:uppercase"/>
        </div>
        <div class="h5-field">
          <label for="${idComp}">This computer's name</label>
          <input class="text-input" id="${idComp}" type="text" autocomplete="off" placeholder="e.g. Work-Laptop" value="${esc(compVal)}" oninput="h5UpdateDraft('computerName', this.value)"/>
        </div>
        <div class="h5-actions">
          <button class="btn-primary" id="${idBtn}" type="submit" ${busy ? "disabled" : ""}>${busy ? "Pairing…" : "Pair this computer"}</button>
        </div>
      ` : (isCloud && mode === "register" && state.cloudOtpPending ? `
        <div class="h5-hint">We sent a 6-digit code to <strong>${esc(state.cloudOtpEmail)}</strong>. Enter it below to finish creating your account.</div>
        <div class="h5-field">
          <label for="${prefix}cloudVerifyCodeInput">6-digit verification code</label>
          <input class="text-input cloud-code-input" id="${prefix}cloudVerifyCodeInput" type="text" inputmode="numeric" maxlength="6" autocomplete="one-time-code" placeholder="123456"/>
        </div>
        <div class="h5-field">
          <label for="${idComp}">This computer's name</label>
          <input class="text-input" id="${idComp}" type="text" autocomplete="off" placeholder="e.g. Desktop-Office" value="${esc(compVal)}" oninput="h5UpdateDraft('computerName', this.value)"/>
        </div>
        <div class="h5-actions">
          <button class="btn-secondary" type="button" onclick="cloudCancelOtpStep()" ${authBusy ? "disabled" : ""}>Back</button>
          <button class="btn-primary" id="${idBtn}" type="submit" ${busy ? "disabled" : ""}>${busy ? "Verifying…" : "Verify & activate"}</button>
        </div>
      ` : `
        <div class="h5-field">
          <label for="${idUser}">Email</label>
          <input class="text-input" id="${idUser}" type="email" autocomplete="email" spellcheck="false" placeholder="you@example.com" value="${esc(emailVal)}" oninput="h5UpdateDraft('email', this.value)"/>
        </div>
        <div class="h5-field">
          <label for="${idPass}">Password</label>
          <input class="text-input" id="${idPass}" type="password" autocomplete="new-password" placeholder="At least 12 characters" value="${esc(state.accountDraft.password || "")}" oninput="h5UpdateDraft('password', this.value)"/>
        </div>
        ${!isCloud && mode === "register" ? `<div class="h5-field">
          <label for="${idSetup}">Hub setup token</label>
          <input class="text-input" id="${idSetup}" type="password" autocomplete="off"/>
        </div>` : ""}
        ${!(isCloud && mode === "register") ? `<div class="h5-field">
          <label for="${idComp}">This computer's name</label>
          <input class="text-input" id="${idComp}" type="text" autocomplete="off" placeholder="e.g. Desktop-Office" value="${esc(compVal)}" oninput="h5UpdateDraft('computerName', this.value)"/>
        </div>` : ""}
        <div class="h5-actions">
          <button class="btn-primary" id="${idBtn}" type="submit" ${busy ? "disabled" : ""}>
            ${busy ? (mode === "register" ? (isCloud ? "Sending code…" : "Creating…") : "Signing in…") : (mode === "register" ? (isCloud ? "Send verification code" : "Create account") : "Sign in")}
          </button>
          ${isCloud && mode === "login" ? `<button class="btn-secondary" type="button" onclick="cloudTogglePasswordReset(true)" ${authBusy ? "disabled" : ""}>Forgot password?</button>` : ""}
        </div>
      `)}
    </form>
    ${!isCloud ? '<div class="h5-hint">Forgot your password? It can be reset on the hub server.</div>' : ""}`;
}

function h5HubAccountHtml(context = "settings") {
  const ctx = context === "onboarding" ? "onboarding" : "settings";
  const hubHost = ctx === "onboarding" ? state.onboarding?.data?.hubHost : state.settingsData?.hubHost;
  const prefix = ctx === "onboarding" ? "ob_" : "";

  const info = h5AccountContextData();
  const isCloud = h5IsCloudMode(ctx);
  const mode = state.accountAuthMode === "register" ? "register" : (state.accountAuthMode === "pair" && isCloud ? "pair" : "login");
  const pwAuthed = state.settingsData?.passwordAuthenticated !== false;

  if (info.signedIn && !state.forceReauthSignIn) {
    const badgeCls = info.syncErrCode ? "warn" : "ok";
    const badgeLabel = info.syncErrCode ? "Sync issue" : "Syncing";
    const canManage = ctx === "settings";
    const showEmailMigrate = canManage && !isCloud && !!info.account.needsEmail && !info.account.emailPromptDismissed;
    const errBanner = state.accountError ? h5RenderErrBanner(state.accountError) : "";
    const syncBanner = info.syncErrCode
      ? h5RenderErrBanner(
          { code: info.syncErrCode, message: info.syncErrMsg, rawError: info.syncErrRaw },
          { allowSyncActions: true }
        )
      : "";
    const backoffBadges = (info.syncErrRaw === "hub_unreachable" || info.pendingEvents > 0 || info.nextRetrySeconds !== null || info.circuitOpen)
      ? syncBackoffBadgeHtml(info)
      : "";
    const pairOpen = !!(state.cloudPairCodeIssued && state.cloudPairCodeIssued.code);
    return `
      <div class="h5-head" data-cloud-signed-in="1">
        <span class="card-title">${isCloud ? "myBurnRate Cloud" : "Hub account"}</span>
        <span class="state-badge ${badgeCls}">${badgeLabel}</span>
      </div>
      <div class="h5-hint" data-cloud-slot="email">Signed in as ${esc(info.email || "account owner")}</div>
      ${isCloud && !pwAuthed ? '<div class="h5-hint">Paired device — sign in with your password to change email, password, or delete account.</div>' : ""}
      <div data-cloud-slot="sync">${syncBanner}${backoffBadges}</div>
      <div data-cloud-slot="err">${errBanner}</div>
      ${showEmailMigrate ? `
        <form autocomplete="off" novalidate onsubmit="event.preventDefault();submitAccountEmail()" class="h5-pw-form">
          <div class="h5-hint">Add an email address to your hub account so password resets work cleanly.</div>
          <input class="text-input" id="migrateEmailInput" type="email" autocomplete="off" spellcheck="false" placeholder="Email address"/>
          <input class="text-input" id="migrateEmailPassword" type="password" autocomplete="current-password" placeholder="Confirm current password"/>
          <div class="h5-actions">
            <button class="btn-secondary" type="button" onclick="dismissEmailPrompt()">Later</button>
            <button class="btn-primary" id="saveEmailBtn" type="submit">Save email</button>
          </div>
        </form>
      ` : ""}
      ${canManage && isCloud && apiHas("cloud_create_pairing_code") ? `
        <div class="h5-actions" style="margin-bottom:2px">
          <button class="btn-primary" id="cloudAddComputerBtn" type="button" onclick="cloudGeneratePairingCode()" ${state.cloudPairBusy ? "disabled" : ""}>${state.cloudPairBusy ? "Generating…" : "Add another computer"}</button>
        </div>
        <div class="cloud-drawer ${pairOpen ? "open" : ""}" data-cloud-slot="pair-drawer">
          <div class="cloud-drawer-inner" data-cloud-slot="pair-inner">${pairOpen ? h5PairBoxInnerHtml() : ""}</div>
        </div>
      ` : ""}
      <div data-cloud-slot="machines">${h5MachinesListHtml(info.machines, info.currentMachineId, canManage && apiHas("remove_computer"))}</div>
      <div data-cloud-slot="actions">${h5SignedInActionsHtml(ctx, isCloud, pwAuthed)}</div>
      <div class="cloud-drawer ${canManage && state.changePwOpen ? "open" : ""}" data-cloud-slot="pw-drawer">
        <div class="cloud-drawer-inner" data-cloud-slot="pw-inner">${canManage && state.changePwOpen ? h5ChangePwFormHtml() : ""}</div>
      </div>
      <div class="cloud-drawer ${canManage && isCloud && state.cloudEmailOpen ? "open" : ""}" data-cloud-slot="email-drawer">
        <div class="cloud-drawer-inner" data-cloud-slot="email-inner">${canManage && isCloud && state.cloudEmailOpen ? h5EmailChangeFormHtml() : ""}</div>
      </div>
      <div class="cloud-drawer ${canManage && isCloud && state.cloudDeleteOpen ? "open" : ""}" data-cloud-slot="delete-drawer">
        <div class="cloud-drawer-inner" data-cloud-slot="delete-inner">${canManage && isCloud && state.cloudDeleteOpen ? h5DeleteAccountFormHtml() : ""}</div>
      </div>
    `;
  }

  const inReset = isCloud && state.cloudResetOpen;
  const authBusy = !!(state.accountBusy || state.cloudResetBusy);
  const targetToggleHtml = apiHas("cloud_login") ? `
    <div class="h5-seg" data-seg-group="server" role="tablist" aria-label="Sync server" ${inReset ? "hidden" : ""}>
      <span class="h5-seg-thumb" aria-hidden="true"></span>
      <button class="h5-seg-btn ${isCloud ? "on" : ""}" id="${prefix}targetCloud" type="button" onclick="setCloudTarget('cloud')" ${authBusy ? "disabled" : ""}>myBurnRate Cloud</button>
      <button class="h5-seg-btn ${!isCloud ? "on" : ""}" id="${prefix}targetSelfHosted" type="button" onclick="setCloudTarget('self_hosted')" ${authBusy ? "disabled" : ""}>Self-hosted hub</button>
    </div>` : "";

  return `
    <div class="h5-head" data-cloud-signed-in="0" data-cloud-ctx="${esc(ctx)}">
      <span class="card-title" data-cloud-slot="title">${inReset ? "Reset cloud password" : (isCloud ? "myBurnRate Cloud" : "Hub account")}</span>
      <span class="state-badge" data-cloud-slot="badge">${inReset ? "Cloud" : "Not signed in"}</span>
    </div>
    <div class="h5-hint" data-cloud-slot="sub" ${inReset || state.accountError ? "hidden" : ""}>Everything stays local by default. Sign in optionally to sync usage across your computers.</div>
    ${targetToggleHtml}
    <div class="h5-hint" data-cloud-slot="hubhost" ${!isCloud && hubHost && !inReset ? "" : "hidden"}>${hubHost ? `Hub ${esc(hubHost)}` : ""}</div>
    <div class="h5-seg" data-seg-group="mode" role="tablist" aria-label="Account mode" ${inReset ? "hidden" : ""}>
      <span class="h5-seg-thumb" aria-hidden="true"></span>
      <button class="h5-seg-btn ${mode === "login" ? "on" : ""}" id="${prefix}authMode_login" type="button" role="tab" aria-selected="${mode === "login"}" onclick="setAccountAuthMode('login')" ${authBusy ? "disabled" : ""}>Sign in</button>
      <button class="h5-seg-btn ${mode === "register" ? "on" : ""}" id="${prefix}authMode_register" type="button" role="tab" aria-selected="${mode === "register"}" onclick="setAccountAuthMode('register')" ${authBusy ? "disabled" : ""}>Create account</button>
      ${apiHas("cloud_login") ? `<button class="h5-seg-btn ${mode === "pair" ? "on" : ""}" id="${prefix}authMode_pair" type="button" role="tab" aria-selected="${mode === "pair"}" ${isCloud ? "" : "hidden"} onclick="setAccountAuthMode('pair')" ${authBusy ? "disabled" : ""}>Pair with code</button>` : ""}
    </div>
    <div data-cloud-slot="err">${!inReset && state.accountError ? h5RenderErrBanner(state.accountError) : ""}</div>
    <div data-cloud-slot="form">${h5SignedOutStageHtml(ctx)}</div>
  `;
}

function h5PatchSignedOutCard(card, { stageChanged = true } = {}) {
  const head = card && card.querySelector(".h5-head");
  if (!head || head.getAttribute("data-cloud-signed-in") !== "0") return false;
  const ctx = head.getAttribute("data-cloud-ctx") || "settings";
  const prefix = ctx === "onboarding" ? "ob_" : "";
  const isCloud = h5IsCloudMode(ctx);
  const mode = state.accountAuthMode === "register" ? "register" : (state.accountAuthMode === "pair" && isCloud ? "pair" : "login");
  const inReset = isCloud && state.cloudResetOpen;
  const authBusy = !!(state.accountBusy || state.cloudResetBusy);
  const hubHost = ctx === "onboarding" ? state.onboarding?.data?.hubHost : state.settingsData?.hubHost;

  const titleEl = card.querySelector('[data-cloud-slot="title"]');
  const badgeEl = card.querySelector('[data-cloud-slot="badge"]');
  const subEl = card.querySelector('[data-cloud-slot="sub"]');
  const hostEl = card.querySelector('[data-cloud-slot="hubhost"]');
  const serverSeg = card.querySelector('[data-seg-group="server"]');
  const modeSeg = card.querySelector('[data-seg-group="mode"]');
  const errEl = card.querySelector('[data-cloud-slot="err"]');
  const formEl = card.querySelector('[data-cloud-slot="form"]');

  if (titleEl) titleEl.textContent = inReset ? "Reset cloud password" : (isCloud ? "myBurnRate Cloud" : "Hub account");
  if (badgeEl) badgeEl.textContent = inReset ? "Cloud" : "Not signed in";
  if (subEl) subEl.hidden = !!(inReset || state.accountError);
  if (hostEl) hostEl.hidden = !(!isCloud && hubHost && !inReset);

  if (serverSeg) {
    serverSeg.hidden = inReset;
    const bCloud = serverSeg.querySelector(`#${prefix}targetCloud`);
    const bSelf = serverSeg.querySelector(`#${prefix}targetSelfHosted`);
    if (bCloud) { bCloud.classList.toggle("on", isCloud); bCloud.disabled = authBusy; }
    if (bSelf) { bSelf.classList.toggle("on", !isCloud); bSelf.disabled = authBusy; }
  }
  if (modeSeg) {
    modeSeg.hidden = inReset;
    const bLogin = modeSeg.querySelector(`#${prefix}authMode_login`);
    const bReg = modeSeg.querySelector(`#${prefix}authMode_register`);
    const bPair = modeSeg.querySelector(`#${prefix}authMode_pair`);
    if (bLogin) { bLogin.classList.toggle("on", mode === "login"); bLogin.setAttribute("aria-selected", String(mode === "login")); bLogin.disabled = authBusy; }
    if (bReg) { bReg.classList.toggle("on", mode === "register"); bReg.setAttribute("aria-selected", String(mode === "register")); bReg.disabled = authBusy; }
    if (bPair) { bPair.hidden = !isCloud; bPair.classList.toggle("on", mode === "pair"); bPair.setAttribute("aria-selected", String(mode === "pair")); bPair.disabled = authBusy; }
  }
  if (errEl) {
    errEl.innerHTML = (!inReset && state.accountError) ? h5RenderErrBanner(state.accountError) : "";
  }
  if (stageChanged && formEl) {
    formEl.innerHTML = h5SignedOutStageHtml(ctx);
  } else if (!stageChanged && formEl) {
    const busy = !!state.accountBusy;
    const btn = formEl.querySelector(`#${ctx === "onboarding" ? "obHubSignInBtn" : "hubSignInBtn"}`);
    if (btn) {
      btn.disabled = busy;
      if (isCloud && mode === "pair") btn.textContent = busy ? "Pairing…" : "Pair this computer";
      else if (isCloud && mode === "register" && state.cloudOtpPending) btn.textContent = busy ? "Verifying…" : "Verify & activate";
      else btn.textContent = busy ? (mode === "register" ? (isCloud ? "Sending code…" : "Creating…") : "Signing in…") : (mode === "register" ? (isCloud ? "Send verification code" : "Create account") : "Sign in");
    }
    formEl.querySelectorAll('button[onclick*="cloudCancelOtpStep"], button[onclick*="cloudTogglePasswordReset"]').forEach(b => {
      b.disabled = authBusy;
    });
    const rErr = formEl.querySelector('[data-drawer-err="reset"]');
    if (rErr) {
      rErr.innerHTML = state.cloudResetError ? h5RenderErrBanner(state.cloudResetError) : "";
      const resetForm = rErr.closest("form") || formEl.querySelector("form[data-cloud-ctx]");
      if (resetForm) {
        const rBusy = !!state.cloudResetBusy;
        const backBtn = resetForm.querySelector('.h5-actions button[type="button"]');
        if (backBtn) backBtn.disabled = authBusy;
        const subBtn = resetForm.querySelector('.h5-actions button[type="submit"]');
        if (subBtn) {
          subBtn.disabled = rBusy;
          subBtn.textContent = rBusy
            ? "Working…"
            : (state.cloudResetStep === "confirm" ? "Reset password" : "Send reset code");
        }
      }
    }
  }
  requestAnimationFrame(() => h5SyncSegThumbs(card, true));
  return true;
}

function h5PatchSignedIn(part) {
  if (!state.settingsOpen || state.settingsTab !== "computers") return false;
  const card = document.getElementById("h5AccountCard");
  if (!card) return false;
  const head = card.querySelector(".h5-head");
  if (!head || head.getAttribute("data-cloud-signed-in") !== "1") return false;
  const info = h5AccountContextData();
  const isCloud = h5IsCloudMode("settings");
  const pwAuthed = state.settingsData?.passwordAuthenticated !== false;

  if (part === "copy") {
    const btn = document.getElementById("cloudCopyBtn");
    if (btn) {
      btn.textContent = state.cloudPairCopied ? "Copied ✓" : "Copy";
      btn.classList.toggle("cloud-pair-copied", !!state.cloudPairCopied);
    }
    return true;
  }
  if (part === "err") {
    const el = card.querySelector('[data-cloud-slot="err"]');
    if (el) el.innerHTML = state.accountError ? h5RenderErrBanner(state.accountError) : "";
    return true;
  }
  if (part === "pair") {
    const addBtn = document.getElementById("cloudAddComputerBtn");
    if (addBtn) {
      addBtn.disabled = !!state.cloudPairBusy;
      addBtn.textContent = state.cloudPairBusy ? "Generating…" : "Add another computer";
    }
    const drawer = card.querySelector('[data-cloud-slot="pair-drawer"]');
    const inner = card.querySelector('[data-cloud-slot="pair-inner"]');
    const errEl = card.querySelector('[data-cloud-slot="err"]');
    if (errEl) errEl.innerHTML = state.accountError ? h5RenderErrBanner(state.accountError) : "";
    if (drawer && inner) {
      const open = !!(state.cloudPairCodeIssued && state.cloudPairCodeIssued.code);
      if (open) {
        inner.innerHTML = h5PairBoxInnerHtml();
        requestAnimationFrame(() => drawer.classList.add("open"));
      } else {
        drawer.classList.remove("open");
        setTimeout(() => { if (!state.cloudPairCodeIssued) inner.innerHTML = ""; }, 240);
      }
    }
    return true;
  }
  if (part === "machines") {
    const el = card.querySelector('[data-cloud-slot="machines"]');
    if (el) el.innerHTML = h5MachinesListHtml(info.machines, info.currentMachineId, apiHas("remove_computer"), true);
    const errEl = card.querySelector('[data-cloud-slot="err"]');
    if (errEl) errEl.innerHTML = state.accountError ? h5RenderErrBanner(state.accountError) : "";
    return true;
  }
  if (part === "pw" || part === "email" || part === "delete") {
    const actEl = card.querySelector('[data-cloud-slot="actions"]');
    if (actEl) actEl.innerHTML = h5SignedInActionsHtml("settings", isCloud, pwAuthed);
    const drawer = card.querySelector(`[data-cloud-slot="${part}-drawer"]`);
    const inner = card.querySelector(`[data-cloud-slot="${part}-inner"]`);
    const isOpen = part === "pw" ? state.changePwOpen : (part === "email" ? state.cloudEmailOpen : state.cloudDeleteOpen);
    const htmlFn = part === "pw" ? h5ChangePwFormHtml : (part === "email" ? h5EmailChangeFormHtml : h5DeleteAccountFormHtml);
    if (drawer && inner) {
      if (isOpen) {
        inner.innerHTML = htmlFn();
        requestAnimationFrame(() => drawer.classList.add("open"));
      } else {
        drawer.classList.remove("open");
        inner.innerHTML = "";
      }
    }
    return true;
  }
  if (part === "pw-err" || part === "email-err" || part === "delete-err") {
    const key = part.replace("-err", "");
    const errObj = key === "pw" ? state.changePwError : (key === "email" ? state.cloudEmailError : state.cloudDeleteError);
    const errBox = card.querySelector(`[data-drawer-err="${key}"]`);
    if (errBox) errBox.innerHTML = errObj ? h5RenderErrBanner(errObj, key === "delete" ? { allowRestart: false } : {}) : "";
    const busy = key === "pw" ? state.changePwBusy : (key === "email" ? state.cloudEmailBusy : state.cloudDeleteBusy);
    const form = card.querySelector(`[data-cloud-slot="${key}-inner"] form`);
    if (form) {
      form.querySelectorAll("button").forEach(b => { b.disabled = !!busy; });
      const sub = form.querySelector('button[type="submit"]');
      if (sub) {
        if (key === "pw") sub.textContent = busy ? "Updating…" : "Update password";
        else if (key === "email") sub.textContent = busy ? "Working…" : (state.cloudEmailStep === "confirm" ? "Confirm email" : "Send code");
        else sub.textContent = busy ? "Deleting…" : "Delete my account";
      }
    }
    return true;
  }
  return false;
}

function h5RenderComputersTabIfOpen() {
  if (state.settingsOpen && state.settingsTab === "computers") renderSettingsBody();
}

function h5RenderAccountSurfaces(opts = {}) {
  const full = !!opts.full;
  if (state.settingsOpen && state.settingsTab === "computers") {
    const card = document.getElementById("h5AccountCard");
    if (!full && card && h5PatchSignedOutCard(card, { stageChanged: opts.stageChanged !== false })) {
      // Patched smoothly in place with zero card reload
    } else {
      renderSettingsBody();
    }
  }
  if (!state.report || !getNormalizedProviders(state.report).length) {
    const obCard = document.querySelector("#providerList .h5-ob-account");
    if (!full && obCard && h5PatchSignedOutCard(obCard, { stageChanged: opts.stageChanged !== false })) {
      // Patched smoothly in place without wiping onboarding DOM
    } else {
      rebuildOnboarding({ force: true, clearAccountInputs: full || opts.stageChanged !== false });
    }
  }
}

window.h5UpdateDraft = function(field, value) {
  if (field === "email" || field === "password" || field === "computerName") {
    state.accountDraft[field] = String(value ?? "");
  }
};

window.setAccountAuthMode = function(mode) {
  if (state.accountBusy || state.cloudResetBusy) return;
  const next = (mode === "register" || mode === "pair") ? mode : "login";
  const changed = state.accountAuthMode !== next || state.cloudOtpPending;
  state.accountAuthMode = next;
  state.accountError = null;
  state.cloudOtpPending = false;
  h5RenderAccountSurfaces({ stageChanged: changed });
};

window.setCloudTarget = function(target) {
  if (state.accountBusy || state.cloudResetBusy) return;
  const next = target === "self_hosted" ? "self_hosted" : "cloud";
  state.cloudTarget = next;
  if (state.cloudTarget === "self_hosted" && state.accountAuthMode === "pair") {
    state.accountAuthMode = "login";
  }
  state.accountError = null;
  state.cloudOtpPending = false;
  state.cloudResetOpen = false;
  h5RenderAccountSurfaces({ stageChanged: true });
};

window.cloudCancelOtpStep = function() {
  if (state.accountBusy || state.cloudResetBusy) return;
  state.cloudOtpPending = false;
  state.accountError = null;
  h5RenderAccountSurfaces({ stageChanged: true });
};

window.cloudGeneratePairingCode = async function() {
  if (!apiHas("cloud_create_pairing_code") || state.cloudPairBusy) return;
  state.cloudPairBusy = true;
  state.accountError = null;
  state.cloudPairCopied = false;
  if (!h5PatchSignedIn("pair")) h5RenderComputersTabIfOpen();
  try {
    const res = await window.pywebview.api.cloud_create_pairing_code();
    state.cloudPairBusy = false;
    if (res && res.ok) {
      state.cloudPairCodeIssued = res;
    } else {
      state.accountError = h5NormalizeErr(res, "Could not create pairing code.");
    }
  } catch (err) {
    state.cloudPairBusy = false;
    state.accountError = { code: "HUB-501", message: "Could not create pairing code." };
  }
  if (!h5PatchSignedIn("pair")) h5RenderComputersTabIfOpen();
};

window.cloudCopyPairingCode = function() {
  const code = state.cloudPairCodeIssued && state.cloudPairCodeIssued.code;
  if (!code) return;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(code).catch(() => {});
  }
  state.cloudPairCopied = true;
  showToast("Pairing code copied");
  h5PatchSignedIn("copy");
  clearTimeout(window._cloudCopyTimer);
  window._cloudCopyTimer = setTimeout(() => {
    state.cloudPairCopied = false;
    h5PatchSignedIn("copy");
  }, 1800);
};

window.cloudDismissPairingCode = function() {
  state.cloudPairCodeIssued = null;
  state.cloudPairCopied = false;
  if (!h5PatchSignedIn("pair")) h5RenderComputersTabIfOpen();
};

window.cloudTogglePasswordReset = function(open) {
  if (state.accountBusy || state.cloudResetBusy) return;
  state.cloudResetOpen = open !== undefined ? !!open : !state.cloudResetOpen;
  state.cloudResetStep = "request";
  state.cloudResetError = null;
  h5RenderAccountSurfaces({ stageChanged: true });
};

window.cloudSubmitPasswordReset = async function(ctx) {
  if (state.cloudResetBusy) return;
  const prefix = ctx === "onboarding" ? "ob_" : "";
  state.cloudResetError = null;
  if (state.cloudResetStep === "request") {
    const email = (document.getElementById(`${prefix}cloudResetEmailInput`)?.value || "").trim();
    if (!email) {
      state.cloudResetError = { code: "AUTH-106", message: "Enter your email address." };
      h5RenderAccountSurfaces({ stageChanged: false });
      return;
    }
    state.cloudResetBusy = true;
    h5RenderAccountSurfaces({ stageChanged: false });
    try {
      const res = await window.pywebview.api.cloud_password_reset_request(email);
      state.cloudResetBusy = false;
      if (res && res.ok) {
        state.cloudResetEmail = email;
        state.cloudResetStep = "confirm";
        showToast("Check your email for a 6-digit reset code");
        h5RenderAccountSurfaces({ stageChanged: true });
        return;
      } else {
        state.cloudResetError = h5NormalizeErr(res, "Could not request password reset.");
      }
    } catch (err) {
      state.cloudResetBusy = false;
      state.cloudResetError = { code: "HUB-501", message: "Could not request password reset." };
    }
    h5RenderAccountSurfaces({ stageChanged: false });
    return;
  }
  const code = (document.getElementById(`${prefix}cloudResetCode`)?.value || "").trim();
  const newPass = document.getElementById(`${prefix}cloudResetNewPass`)?.value || "";
  const disconnect = !!document.getElementById(`${prefix}cloudResetDisconnect`)?.checked;
  state.cloudResetBusy = true;
  h5RenderAccountSurfaces({ stageChanged: false });
  try {
    const res = await window.pywebview.api.cloud_password_reset_confirm(state.cloudResetEmail, code, newPass, disconnect);
    state.cloudResetBusy = false;
    if (res && res.ok) {
      state.cloudResetOpen = false;
      state.cloudResetStep = "request";
      state.accountDraft.email = state.cloudResetEmail;
      state.accountAuthMode = "login";
      showToast("Password reset — sign in with your new password");
      h5RenderAccountSurfaces({ stageChanged: true });
      return;
    } else {
      state.cloudResetError = h5NormalizeErr(res, "Could not reset password.");
    }
  } catch (err) {
    state.cloudResetBusy = false;
    state.cloudResetError = { code: "HUB-501", message: "Could not reset password." };
  }
  h5RenderAccountSurfaces({ stageChanged: false });
};

window.cloudToggleEmailChange = function() {
  const next = !state.cloudEmailOpen;
  state.cloudEmailOpen = next;
  state.cloudEmailStep = "request";
  state.cloudEmailError = null;
  if (next) {
    if (state.changePwOpen) { state.changePwOpen = false; state.changePwError = null; h5PatchSignedIn("pw"); }
    if (state.cloudDeleteOpen) { state.cloudDeleteOpen = false; state.cloudDeleteError = null; h5PatchSignedIn("delete"); }
  }
  if (!h5PatchSignedIn("email")) h5RenderComputersTabIfOpen();
};

window.cloudSubmitEmailChange = async function() {
  if (state.cloudEmailBusy) return;
  state.cloudEmailError = null;
  if (state.cloudEmailStep === "request") {
    const newEmail = (document.getElementById("cloudNewEmailInput")?.value || "").trim();
    const password = document.getElementById("cloudNewEmailPass")?.value || "";
    state.cloudEmailBusy = true;
    h5PatchSignedIn("email-err");
    try {
      const res = await window.pywebview.api.cloud_email_change_request(password, newEmail);
      state.cloudEmailBusy = false;
      if (res && res.ok) {
        state.cloudEmailTarget = res.targetEmail || newEmail;
        state.cloudEmailStep = "confirm";
        showToast("Verification code sent to your new email");
        h5PatchSignedIn("email");
        return;
      } else {
        state.cloudEmailError = h5NormalizeErr(res, "Could not start email change.");
      }
    } catch (err) {
      state.cloudEmailBusy = false;
      state.cloudEmailError = { code: "HUB-501", message: "Could not start email change." };
    }
    h5PatchSignedIn("email-err");
    return;
  }
  const code = (document.getElementById("cloudEmailCodeInput")?.value || "").trim();
  state.cloudEmailBusy = true;
  h5PatchSignedIn("email-err");
  try {
    const res = await window.pywebview.api.cloud_email_change_confirm(code);
    state.cloudEmailBusy = false;
    if (res && res.ok) {
      state.cloudEmailOpen = false;
      state.cloudEmailStep = "request";
      if (state.settingsData && res.email) state.settingsData.accountEmail = res.email;
      const emailSlot = document.querySelector('#h5AccountCard [data-cloud-slot="email"]');
      if (emailSlot && res.email) emailSlot.textContent = "Signed in as " + res.email;
      showToast("Email address updated");
      h5PatchSignedIn("email");
      return;
    } else {
      state.cloudEmailError = h5NormalizeErr(res, "Could not verify email change.");
    }
  } catch (err) {
    state.cloudEmailBusy = false;
    state.cloudEmailError = { code: "HUB-501", message: "Could not verify email change." };
  }
  h5PatchSignedIn("email-err");
};

window.cloudToggleDeleteAccount = function() {
  const next = !state.cloudDeleteOpen;
  state.cloudDeleteOpen = next;
  state.cloudDeleteError = null;
  if (next) {
    if (state.changePwOpen) { state.changePwOpen = false; state.changePwError = null; h5PatchSignedIn("pw"); }
    if (state.cloudEmailOpen) { state.cloudEmailOpen = false; state.cloudEmailError = null; h5PatchSignedIn("email"); }
  }
  if (!h5PatchSignedIn("delete")) h5RenderComputersTabIfOpen();
};

function h5ClearStaleSyncErrors({ standalone = false } = {}) {
  state.diagnosticsData = null;
  if (state.syncTrigger) {
    state.syncTrigger.code = "";
    state.syncTrigger.isError = false;
    if (standalone) state.syncTrigger.status = "";
  }
  const cleanReport = (rep) => {
    if (!rep || typeof rep !== "object") return;
    if (standalone) {
      rep.sync = null;
    } else if (rep.sync && typeof rep.sync === "object") {
      rep.sync.lastError = null;
      rep.sync.lastSyncError = null;
      rep.sync.failing = false;
      rep.sync.circuitOpen = false;
      rep.sync.nextRetrySeconds = null;
    }
    if (rep.warning && /sign in|rejected|until the hub reconnects|could not reach|reconnect your hub/i.test(String(rep.warning))) {
      rep.warning = "";
    }
  };
  cleanReport(state.report);
  cleanReport(state.lastReport);
  if (state.settingsData) {
    state.settingsData.syncState = standalone
      ? { status: "idle", code: null, message: null }
      : { status: "ok", code: null, message: null };
    if (state.settingsData.setup && state.settingsData.setup.spokeConfig && typeof state.settingsData.setup.spokeConfig === "object") {
      const sp = state.settingsData.setup.spokeConfig;
      delete sp.lastSyncError;
      sp.circuitOpen = false;
      sp.nextRetrySeconds = null;
      if (standalone) {
        sp.hasOwnerSession = false;
        sp.enabled = false;
        delete sp.ownerSessionExpiresAt;
      }
    }
  }
  if (state.report) {
    renderNoticeBanner(state.report);
  }
}

function h5ApplySignedInResult(res, { isCloud = true, email = "", computerName = "" } = {}) {
  const acctEmail = String(
    (res && res.account && (res.account.email || res.account.username))
    || (res && res.accountEmail)
    || email
    || ""
  ).trim();
  const compName = String((res && res.computerName) || computerName || "").trim();
  const hubMode = isCloud ? "cloud" : "self_hosted";
  const pwAuthed = (res && res.passwordAuthenticated !== undefined)
    ? res.passwordAuthenticated !== false
    : !(res && res.paired);
  const nextSessionExpiresAt = (res && (res.ownerSessionExpiresAt || res.sessionExpiresAt)) || null;
  if (state.settingsData) {
    const prevSetup = state.settingsData.setup || {};
    const nextSpoke = Object.assign({}, prevSetup.spokeConfig || {}, {
      enabled: true,
      hasOwnerSession: true,
      hubMode,
      circuitOpen: false,
      nextRetrySeconds: null,
    });
    delete nextSpoke.lastSyncError;
    if (nextSessionExpiresAt) {
      nextSpoke.ownerSessionExpiresAt = nextSessionExpiresAt;
    } else {
      delete nextSpoke.ownerSessionExpiresAt;
    }
    state.settingsData.setup = Object.assign({}, prevSetup, {
      account: (res && res.account) || prevSetup.account || (acctEmail ? { email: acctEmail } : {}),
      computerName: compName || prevSetup.computerName || "",
      spokeConfig: nextSpoke,
    });
    if (acctEmail) state.settingsData.accountEmail = acctEmail;
    state.settingsData.hasOwnerSession = true;
    state.settingsData.hubMode = hubMode;
    state.settingsData.passwordAuthenticated = pwAuthed;
    if (res && Array.isArray(res.machines)) state.settingsData.machines = res.machines;
  }
  h5ClearStaleSyncErrors({ standalone: false });
  if (state.settingsData && res && res.syncStarted) {
    state.settingsData.syncState = { status: "syncing", code: null, message: null };
  }
  if (state.onboarding && state.onboarding.data) {
    const nextOb = Object.assign({}, state.onboarding.data, {
      hubConnected: true,
      hasOwnerSession: true,
      hubMode,
      accountEmail: acctEmail || state.onboarding.data.accountEmail || "",
      computerName: compName || state.onboarding.data.computerName || "",
      machines: (res && Array.isArray(res.machines)) ? res.machines : (state.onboarding.data.machines || []),
      syncState: { status: (res && res.syncStarted) ? "syncing" : "ok", code: null, message: null },
    });
    if (nextOb.setup && typeof nextOb.setup === "object" && nextOb.setup.spokeConfig && typeof nextOb.setup.spokeConfig === "object") {
      const nextObSpoke = Object.assign({}, nextOb.setup.spokeConfig, {
        enabled: true,
        hasOwnerSession: true,
        hubMode,
        circuitOpen: false,
        nextRetrySeconds: null,
      });
      delete nextObSpoke.lastSyncError;
      if (nextSessionExpiresAt) {
        nextObSpoke.ownerSessionExpiresAt = nextSessionExpiresAt;
      } else {
        delete nextObSpoke.ownerSessionExpiresAt;
      }
      nextOb.setup = Object.assign({}, nextOb.setup, {
        account: (res && res.account) || nextOb.setup.account || (acctEmail ? { email: acctEmail } : {}),
        computerName: compName || nextOb.setup.computerName || "",
        spokeConfig: nextObSpoke,
      });
    }
    state.onboarding.data = nextOb;
    state.onboarding.sig = onboardingSig(state.onboarding.data);
  }
}

window.cloudSubmitDeleteAccount = async function() {
  if (state.cloudDeleteBusy || !apiHas("cloud_delete_account")) return;
  const password = document.getElementById("cloudDeletePass")?.value || "";
  const confirm = (document.getElementById("cloudDeleteConfirm")?.value || "").trim();
  state.cloudDeleteBusy = true;
  state.cloudDeleteError = null;
  h5PatchSignedIn("delete-err");
  let res = null;
  let threw = false;
  try {
    res = await window.pywebview.api.cloud_delete_account(password, confirm);
  } catch (err) {
    threw = true;
  } finally {
    state.cloudDeleteBusy = false;
    state.accountBusy = false;
  }
  if (!threw && res && res.ok) {
    state.forceReauthSignIn = false;
    state.changePwOpen = false;
    state.changePwError = null;
    state.cloudEmailOpen = false;
    state.cloudEmailError = null;
    state.cloudDeleteOpen = false;
    state.cloudDeleteError = null;
    state.cloudResetOpen = false;
    state.cloudResetStep = "request";
    state.cloudResetError = null;
    state.cloudOtpPending = false;
    state.cloudOtpEmail = "";
    state.cloudPairCodeIssued = null;
    state.cloudPairCopied = false;
    state.removeConfirmId = null;
    state.accountError = null;
    state.accountDraft.password = "";
    if (state.settingsData) {
      state.settingsData.hasOwnerSession = false;
      state.settingsData.accountEmail = "";
      if (state.settingsData.setup) {
        state.settingsData.setup.account = {};
      }
      state.settingsData.machines = [];
    }
    h5ClearStaleSyncErrors({ standalone: true });
    if (state.onboarding && state.onboarding.data) {
      const nextOb = Object.assign({}, state.onboarding.data, {
        hubConnected: false,
        hasOwnerSession: false,
        accountEmail: "",
        machines: [],
        syncState: null,
      });
      if (nextOb.setup && typeof nextOb.setup === "object") {
        const nextObSpoke = nextOb.setup.spokeConfig && typeof nextOb.setup.spokeConfig === "object"
          ? Object.assign({}, nextOb.setup.spokeConfig, { enabled: false, hasOwnerSession: false, hubConfigured: false })
          : nextOb.setup.spokeConfig;
        nextOb.setup = Object.assign({}, nextOb.setup, {
          account: {},
          ...(nextObSpoke !== undefined ? { spokeConfig: nextObSpoke } : {}),
        });
      }
      state.onboarding.data = nextOb;
      state.onboarding.sig = onboardingSig(state.onboarding.data);
    }
    showToast("Cloud account deleted. Local history kept.");
    h5RenderAccountSurfaces({ full: true });
    try { await refreshSettingsData(); } catch (err) {}
    loadUsage(false, false);
    return;
  }
  state.cloudDeleteError = threw
    ? { code: "HUB-501", message: "Could not delete account." }
    : h5NormalizeErr(res, "Could not delete account.");
  h5PatchSignedIn("delete-err");
};

window.submitHubAccount = async function(context = "settings") {
  if (!apiAvailable() || state.accountBusy) return;
  const ctx = context === "onboarding" ? "onboarding" : "settings";
  const prefix = ctx === "onboarding" ? "ob_" : "";
  const isCloud = h5IsCloudMode(ctx);
  const idUser = ctx === "onboarding" ? "obHubAccountUser" : "hubAccountUser";
  const idPass = ctx === "onboarding" ? "obHubAccountPass" : "hubAccountPass";
  const idSetup = ctx === "onboarding" ? "obHubSetupToken" : "hubSetupToken";
  const idComp = ctx === "onboarding" ? "obHubAccountComp" : "hubAccountComp";
  const computerName = (document.getElementById(idComp)?.value ?? state.accountDraft.computerName ?? "").trim();
  const customUrl = (document.getElementById(prefix + "customHubUrlInput")?.value ?? state.customHubUrl ?? "").trim();

  if (isCloud && state.accountAuthMode === "pair") {
    const pairCode = (document.getElementById(prefix + "cloudPairCodeInput")?.value || "").trim();
    if (!pairCode) {
      state.accountError = { code: "AUTH-108", message: "Enter your 8-character pairing code." };
      h5RenderAccountSurfaces({ stageChanged: false });
      return;
    }
    state.accountBusy = true;
    state.accountError = null;
    h5RenderAccountSurfaces({ stageChanged: false });
    let res = null;
    let threw = false;
    try {
      res = await window.pywebview.api.cloud_redeem_pairing_code(pairCode, computerName);
    } catch (err) {
      threw = true;
    } finally {
      state.accountBusy = false;
    }
    if (!threw && res && res.ok) {
      state.forceReauthSignIn = false;
      state.accountError = null;
      h5ApplySignedInResult(res, { isCloud: true, computerName });
      showToast(res.warning || "Computer paired with myBurnRate Cloud");
      h5RenderAccountSurfaces({ full: true });
      try { await refreshSettingsData(); } catch (err) {}
      loadUsage(false, false);
      if (res.syncStarted) {
        setTimeout(() => {
          if (!state.demo && apiHas("get_settings_data")) refreshSettingsData();
        }, 1600);
      }
      return;
    }
    state.accountError = threw
      ? { code: "HUB-501", message: "Could not pair this computer." }
      : h5NormalizeErr(res, "Could not pair this computer.");
    h5RenderAccountSurfaces({ stageChanged: false });
    return;
  }

  if (isCloud && state.accountAuthMode === "register" && state.cloudOtpPending) {
    const code = (document.getElementById(prefix + "cloudVerifyCodeInput")?.value || "").trim();
    state.accountBusy = true;
    state.accountError = null;
    h5RenderAccountSurfaces({ stageChanged: false });
    let res = null;
    let threw = false;
    try {
      res = await window.pywebview.api.cloud_register_verify(state.cloudOtpEmail, code, computerName);
    } catch (err) {
      threw = true;
    } finally {
      state.accountBusy = false;
    }
    if (!threw && res && res.ok) {
      state.cloudOtpPending = false;
      state.forceReauthSignIn = false;
      state.accountError = null;
      state.accountDraft.password = "";
      h5ApplySignedInResult(res, { isCloud: true, email: state.cloudOtpEmail, computerName });
      showToast(res.warning || "Cloud account activated");
      h5RenderAccountSurfaces({ full: true });
      try { await refreshSettingsData(); } catch (err) {}
      loadUsage(false, false);
      if (res.syncStarted) {
        setTimeout(() => {
          if (!state.demo && apiHas("get_settings_data")) refreshSettingsData();
        }, 1600);
      }
      return;
    }
    state.accountError = threw
      ? { code: "HUB-501", message: "Verification failed." }
      : h5NormalizeErr(res, "Verification failed.");
    h5RenderAccountSurfaces({ stageChanged: false });
    return;
  }

  const email = (document.getElementById(idUser)?.value ?? state.accountDraft.email ?? "").trim();
  const password = document.getElementById(idPass)?.value ?? state.accountDraft.password ?? "";
  const setupToken = document.getElementById(idSetup)?.value ?? "";
  state.accountDraft = { email, password, computerName };

  if (!email) {
    state.accountError = { code: "AUTH-106", message: "Enter a valid email address." };
    h5RenderAccountSurfaces({ stageChanged: false });
    return;
  }
  if (state.accountAuthMode === "register" && password.length < 12) {
    state.accountError = { code: "AUTH-105", message: "Use a password of at least 12 characters." };
    h5RenderAccountSurfaces({ stageChanged: false });
    return;
  }
  if (!password) {
    state.accountError = { code: "AUTH-101", message: "That email and password don't match." };
    h5RenderAccountSurfaces({ stageChanged: false });
    return;
  }

  state.accountBusy = true;
  state.accountError = null;
  h5RenderAccountSurfaces({ stageChanged: false });

  if (isCloud && state.accountAuthMode === "register") {
    let res = null;
    let threw = false;
    try {
      res = await window.pywebview.api.cloud_register_start(email, password);
    } catch (err) {
      threw = true;
    } finally {
      state.accountBusy = false;
    }
    if (!threw && res && res.ok) {
      state.cloudOtpPending = true;
      state.cloudOtpEmail = res.email || email;
      state.accountDraft.password = "";
      showToast("Check your email for a 6-digit verification code");
      h5RenderAccountSurfaces({ stageChanged: true });
      return;
    }
    state.accountError = threw
      ? { code: "HUB-501", message: "Could not start registration." }
      : h5NormalizeErr(res, "Could not start registration.");
    h5RenderAccountSurfaces({ stageChanged: false });
    return;
  }

  let res = null;
  let threw = false;
  try {
    if (isCloud) {
      res = await window.pywebview.api.cloud_login(email, password, computerName);
    } else if (state.accountAuthMode === "register") {
      res = await window.pywebview.api.create_account(email, password, computerName, setupToken, customUrl);
    } else {
      res = await window.pywebview.api.sign_in(email, password, computerName, customUrl);
    }
  } catch (err) {
    threw = true;
  } finally {
    state.accountBusy = false;
  }
  if (!threw && res && res.ok) {
    state.forceReauthSignIn = false;
    state.accountError = null;
    state.accountDraft.password = "";
    h5ApplySignedInResult(res, { isCloud, email, computerName });
    showToast(res.warning || (state.accountAuthMode === "register" ? "Account created" : "Signed in"));
    h5RenderAccountSurfaces({ full: true });
    try { await refreshSettingsData(); } catch (err) {}
    loadUsage(false, false);
    if (res.syncStarted) {
      setTimeout(() => {
        if (!state.demo && apiHas("get_settings_data")) refreshSettingsData();
      }, 1600);
    }
  } else {
    state.accountError = threw
      ? { code: "HUB-501", message: "Sign-in failed." }
      : h5NormalizeErr(res, "Sign-in failed.");
    h5RenderAccountSurfaces({ stageChanged: false });
  }
};

window.h5SignOut = async function() {
  if (!apiHas("sign_out") || state.signOutBusy) return;
  state.signOutBusy = true;
  state.accountError = null;
  if (!h5PatchSignedIn("err")) h5RenderAccountSurfaces({ full: true });
  const getActiveSignOutBtn = () => (state.settingsOpen && state.settingsTab === "computers")
    ? (document.getElementById("h5SignOutBtn") || document.getElementById("ob_h5SignOutBtn"))
    : (document.getElementById("ob_h5SignOutBtn") || document.getElementById("h5SignOutBtn"));
  const signOutBtn = getActiveSignOutBtn();
  if (signOutBtn) { signOutBtn.disabled = true; signOutBtn.textContent = "Signing out…"; }
  let res = null;
  let threw = false;
  try {
    res = await window.pywebview.api.sign_out();
  } catch (err) {
    threw = true;
  } finally {
    state.signOutBusy = false;
    state.accountBusy = false;
  }
  if (!threw && res && (res.ok || res.code === "NET-001")) {
    state.forceReauthSignIn = false;
    state.changePwOpen = false;
    state.changePwError = null;
    state.cloudEmailOpen = false;
    state.cloudEmailError = null;
    state.cloudDeleteOpen = false;
    state.cloudDeleteError = null;
    state.cloudResetOpen = false;
    state.cloudResetStep = "request";
    state.cloudResetError = null;
    state.cloudOtpPending = false;
    state.cloudOtpEmail = "";
    state.cloudPairCodeIssued = null;
    state.cloudPairCopied = false;
    state.removeConfirmId = null;
    state.accountError = res.ok ? null : h5SignOutHubNotToldErr();
    state.accountDraft.password = "";
    if (state.settingsData) {
      state.settingsData.hasOwnerSession = false;
      state.settingsData.accountEmail = "";
      if (state.settingsData.setup) {
        state.settingsData.setup.account = {};
      }
      state.settingsData.machines = [];
    }
    h5ClearStaleSyncErrors({ standalone: true });
    if (state.onboarding && state.onboarding.data) {
      const nextOb = Object.assign({}, state.onboarding.data, {
        hubConnected: false,
        hasOwnerSession: false,
        accountEmail: "",
        machines: [],
        syncState: { status: "idle", code: null, message: null },
      });
      if (nextOb.setup && typeof nextOb.setup === "object") {
        const nextObSpoke = nextOb.setup.spokeConfig && typeof nextOb.setup.spokeConfig === "object"
          ? Object.assign({}, nextOb.setup.spokeConfig, { enabled: false, hasOwnerSession: false, hubConfigured: false })
          : nextOb.setup.spokeConfig;
        if (nextObSpoke && typeof nextObSpoke === "object") delete nextObSpoke.ownerSessionExpiresAt;
        nextOb.setup = Object.assign({}, nextOb.setup, {
          account: {},
          ...(nextObSpoke !== undefined ? { spokeConfig: nextObSpoke } : {}),
        });
      }
      state.onboarding.data = nextOb;
      state.onboarding.sig = onboardingSig(state.onboarding.data);
    }
    if (res.ok) showToast("Signed out");
    h5RenderAccountSurfaces({ full: true });
    try { await refreshSettingsData(); } catch (err) {}
    loadUsage(false, false);
  } else {
    state.accountError = threw
      ? { code: "HUB-501", message: "Could not sign out." }
      : h5NormalizeErr(res, "Could not sign out.");
    const curBtn = getActiveSignOutBtn() || signOutBtn;
    if (curBtn) { curBtn.disabled = false; curBtn.textContent = "Sign out"; }
    if (!h5PatchSignedIn("err")) h5RenderAccountSurfaces({ full: true });
  }
};

window.h5ToggleChangePassword = function() {
  const next = !state.changePwOpen;
  state.changePwOpen = next;
  state.changePwError = null;
  if (next) {
    if (state.cloudEmailOpen) { state.cloudEmailOpen = false; state.cloudEmailError = null; h5PatchSignedIn("email"); }
    if (state.cloudDeleteOpen) { state.cloudDeleteOpen = false; state.cloudDeleteError = null; h5PatchSignedIn("delete"); }
  }
  if (!h5PatchSignedIn("pw")) h5RenderComputersTabIfOpen();
};

window.h5SubmitChangePassword = async function() {
  if (!apiHas("change_password") || state.changePwBusy) return;
  const curPass = document.getElementById("h5CurPass")?.value || "";
  const newPass = document.getElementById("h5NewPass")?.value || "";
  const confirmPass = document.getElementById("h5ConfirmPass")?.value ?? newPass;
  if (!curPass) {
    state.changePwError = { code: "AUTH-101", message: "Enter your current password." };
    if (!h5PatchSignedIn("pw-err")) h5RenderComputersTabIfOpen();
    return;
  }
  if (newPass.length < 12) {
    state.changePwError = { code: "AUTH-105", message: "Use a password of at least 12 characters." };
    if (!h5PatchSignedIn("pw-err")) h5RenderComputersTabIfOpen();
    return;
  }
  if (newPass !== confirmPass) {
    state.changePwError = { code: "AUTH-105", message: "New passwords don't match." };
    if (!h5PatchSignedIn("pw-err")) h5RenderComputersTabIfOpen();
    return;
  }
  state.changePwBusy = true;
  state.changePwError = null;
  if (!h5PatchSignedIn("pw-err")) h5RenderComputersTabIfOpen();
  try {
    const res = await window.pywebview.api.change_password(curPass, newPass);
    state.changePwBusy = false;
    if (res && res.ok) {
      state.changePwOpen = false;
      state.changePwError = null;
      showToast("Password updated");
      if (!h5PatchSignedIn("pw")) h5RenderComputersTabIfOpen();
    } else {
      state.changePwError = h5NormalizeErr(res, "Could not update password.");
      if (!h5PatchSignedIn("pw-err")) h5RenderComputersTabIfOpen();
    }
  } catch (err) {
    state.changePwBusy = false;
    state.changePwError = { code: "HUB-501", message: "Could not update password." };
    if (!h5PatchSignedIn("pw-err")) h5RenderComputersTabIfOpen();
  }
};

window.h5AskRemoveComputer = function(id) {
  state.removeConfirmId = String(id || "");
  if (!h5PatchSignedIn("machines")) h5RenderComputersTabIfOpen();
};

window.h5CancelRemoveComputer = function() {
  state.removeConfirmId = null;
  if (!h5PatchSignedIn("machines")) h5RenderComputersTabIfOpen();
};

window.h5ConfirmRemoveComputer = async function(id) {
  const mid = String(id || "").trim();
  if (!mid || !apiHas("remove_computer") || state.removeBusyId) return;
  state.removeBusyId = mid;
  state.accountError = null;
  if (!h5PatchSignedIn("machines")) h5RenderComputersTabIfOpen();
  try {
    const res = await window.pywebview.api.remove_computer(mid);
    state.removeBusyId = null;
    state.removeConfirmId = null;
    if (res && res.ok) {
      let nextMachines = null;
      if (Array.isArray(res.machines)) {
        nextMachines = res.machines;
        if (state.settingsData) state.settingsData.machines = res.machines;
      } else {
        await refreshSettingsData();
        if (state.settingsData && Array.isArray(state.settingsData.machines)) {
          nextMachines = state.settingsData.machines;
        }
      }
      if (Array.isArray(nextMachines) && state.onboarding && state.onboarding.data) {
        state.onboarding.data = Object.assign({}, state.onboarding.data, { machines: nextMachines });
        state.onboarding.sig = onboardingSig(state.onboarding.data);
        if (!state.report || !getNormalizedProviders(state.report).length) {
          rebuildOnboarding({ force: true });
        }
      }
      showToast("Computer removed");
      if (!h5PatchSignedIn("machines")) h5RenderComputersTabIfOpen();
    } else {
      state.accountError = h5NormalizeErr(res, "Could not remove computer.");
      if (!h5PatchSignedIn("machines")) h5RenderComputersTabIfOpen();
    }
  } catch (err) {
    state.removeBusyId = null;
    state.removeConfirmId = null;
    state.accountError = { code: "HUB-501", message: "Could not remove computer." };
    if (!h5PatchSignedIn("machines")) h5RenderComputersTabIfOpen();
  }
};

window.submitAccountEmail = async function() {
  if (!apiAvailable() || state.accountBusy) return;
  const email = document.getElementById("migrateEmailInput")?.value.trim() || "";
  const password = document.getElementById("migrateEmailPassword")?.value || "";
  if (!email || !password) { showToast("Enter your email address and current password"); return; }
  const btn = document.getElementById("saveEmailBtn");
  if (btn) { btn.disabled = true; btn.textContent = "Saving…"; }
  try {
    const res = await window.pywebview.api.set_account_email(email, password);
    if (res && res.ok) {
      showToast("Account email saved");
      await refreshSettingsData();
    } else {
      if (btn) { btn.disabled = false; btn.textContent = "Save email"; }
      showToast((res && res.error) || "Could not save account email");
    }
  } catch (err) {
    if (btn) { btn.disabled = false; btn.textContent = "Save email"; }
    showToast("Could not save account email");
  }
};

window.dismissEmailPrompt = async function() {
  if (!apiAvailable()) return;
  try {
    const res = await window.pywebview.api.dismiss_email_prompt();
    if (res && res.ok) {
      await refreshSettingsData();
    }
  } catch (err) {}
};
