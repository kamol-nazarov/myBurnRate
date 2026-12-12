"""Frameless Windows 11 WebView2 host for BURNRATE's Wealthfront iOS desktop UI."""

from __future__ import annotations

import importlib
import json
import logging
import math
import queue
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

from spend_app import __version__, native_geometry, native_glass, native_hotkey, native_recovery
from spend_app.codex_speed import configured_codex_speed
from spend_app.error_codes import format_error
from spend_app.native_activation import ActivationListener, signal_running_instance
from spend_app.native_alerts import QuotaWatcher
from spend_app.native_autoupdate import UpdateChecker
from spend_app.native_desktop import (
    PERIOD_LABELS,
    DemoClient,
    DesktopError,
    NativeClient,
    SourceMutation,
)
from spend_app.native_links import is_allowed_external_url
from spend_app.native_onboarding import build_onboarding_data, build_setup_scan_data
from spend_app.native_prefs import PreferenceStore, store_for
from spend_app.native_tray import TrayController, run_on_ui
from spend_app.tab_window import (
    PILL_LIMIT_KEY,
    SURFACE_KEY,
    SURFACES,
    SurfaceController,
    TabBridge,
    TabHost,
    TabModel,
    load_tab_html,
    normalize_pill_limit,
)

LOGGER = logging.getLogger(__name__)

from spend_app.wealthfront.account_bridge import _AccountBridgeMixin
from spend_app.wealthfront.clipboard import (  # noqa: F401
    _demo_activity,
    _demo_freshness,
    _demo_health,
    _demo_week_share,
    _find_icon,
    _paeth_predictor,
    _png_to_cf_dib,
    _write_win32_clipboard,
)
from spend_app.wealthfront.fade import (  # noqa: F401
    FadeTarget,
    Win32Fade,
    WindowOpacityController,
)
from spend_app.wealthfront.host import (  # noqa: F401
    _DESKTOP_LOG_MARK,
    TAB_WINDOW_TITLE,
    WindowHost,
    _focus_existing_window,
    _pid_is_alive,
    _remove_tree,
    configure_desktop_logging,
    run_webview,
    sweep_stale_webview_sessions,
)
from spend_app.wealthfront.ops_bridge import _OpsBridgeMixin
from spend_app.wealthfront.providers import (  # noqa: F401
    ANALYTICS_WINDOWS,
    EDGE_HITS,
    _clean_window_label,
    _default_provider_rank,
    merge_provider_entries,
    normalize_analytics_window,
    period_for_analytics_window,
)
from spend_app.wealthfront.theme import (  # noqa: F401
    DARK_BACKGROUND,
    DARK_BORDER,
    HOST_PAGE_METHODS,
    LIGHT_BACKGROUND,
    LIGHT_BORDER,
    _apply_win11_chrome,
    _set_theme_chrome,
    _set_window_topmost,
    apply_glass_pref,
    apply_theme_pref,
    background_for,
    embedded_font_css,
    glass_for_first_paint,
    load_ui_html,
    normalize_theme,
    open_in_browser,
    resolve_dark,
    system_prefers_dark,
)

SERVICE_ALERT_RECHECK_SECONDS = 300.0


class DesktopBridge(_AccountBridgeMixin, _OpsBridgeMixin):
    """In-process Python bridge exposed to the local WebView2 UI."""

    def __init__(
        self,
        client: NativeClient | DemoClient,
        *,
        preferences: Path | None = None,
        demo: bool = False,
        smoke_test: bool = False,
        vault=None,
    ) -> None:
        self._client = client
        self._preferences = preferences
        self._smoke_test = smoke_test
        self._vault = vault
        self._owner_session_lock = threading.RLock()
        self._owner_session: str | None = None
        self._owner_session_expires_at: str | None = None
        self._owner_session_gen: int | None = None
        self._machine_token: str | None = None
        self._machine_token_gen: int | None = None
        self._sync_status: str = "idle"
        self._sync_error_at: str | None = None
        self._sync_error_code: str | None = None
        self._sync_error_message: str | None = None
        self._sync_gen: int = 0
        # (checked_at, owned); None = never checked. A 0.0 timestamp would
        # read as fresh on a machine that booted within the recheck window.
        self._service_alerts: tuple[float, bool] | None = None
        self._last_update_info: dict | None = None
        self._health_cache: tuple[float, dict | None] | None = None
        self._prefs: PreferenceStore = store_for(preferences)
        self._demo = demo
        self._window = None
        self._hwnd = 0
        self._service_ready = demo
        # Set once the service reports APP-904: stop trying to start it again.
        self._database_upgraded = False
        self._lock = threading.Lock()
        self._mutations: dict[str, SourceMutation] = {}
        self._ui_busy = False
        self._host: WindowHost | None = None
        self._tray_available = False
        self._effective_dark: bool | None = None

        saved = self._read_preferences()
        period = saved.get("period", "today")
        self._period = period if period in PERIOD_LABELS else "today"
        self._topmost = bool(saved.get("topmost", False))
        self._auto_fade = bool(saved.get("autoFade", True))
        self._glass_enabled = bool(saved.get("glassWindow", False))
        # One lock for every change of glass state (bridge threads, the window
        # events and the system-change handler); the controller owns the state.
        self._glass_lock = threading.RLock()
        self._glass_rev = 0
        raw_opacity = saved.get("idleOpacity", 0.38)
        try:
            parsed_opacity = float(raw_opacity)
        except (TypeError, ValueError):
            parsed_opacity = 0.38
        self._idle_opacity = (
            max(0.20, min(0.85, parsed_opacity))
            if math.isfinite(parsed_opacity)
            else 0.38
        )
        raw_order = saved.get("providerOrder")
        self._provider_order: list[str] = (
            [str(k) for k in raw_order if isinstance(k, str) and k.strip()]
            if isinstance(raw_order, list)
            else []
        )
        self._theme = normalize_theme(saved.get("theme"))
        self._close_to_tray = bool(saved.get("closeToTray", True))
        self._close_to_tab = bool(saved.get("closeToTab", True))
        self._hide_from_taskbar = bool(saved.get("hideFromTaskbar", False))
        self._low_quota_alerts = bool(saved.get("lowQuotaAlerts", True))
        self._analytics_window = normalize_analytics_window(saved.get("analyticsWindow") or self._period)
        # Which window was last up. The old in-page mini bar becomes the tab.
        surface = str(saved.get(SURFACE_KEY) or "").strip().lower()
        if surface not in SURFACES:
            surface = "tab" if saved.get("hudMini") else "full"
        self._surface = surface
        if "hudMini" in saved:
            self._prefs.update({SURFACE_KEY: surface, "hudMini": None})
        self._pill_limit = normalize_pill_limit(saved.get(PILL_LIMIT_KEY))
        self._tab_model = TabModel(pill_limit=self._pill_limit)
        self._quota_auth_scope: tuple | None = None
        self._quota_capacity: dict[tuple[str, str], list[dict]] = {}
        self._published_usage_machine: str | None = None
        self._surfaces: SurfaceController | None = None
        self._hotkey: native_hotkey.HotkeyController | None = None
        self._quick_peek_hotkey: str = native_hotkey.normalize_shortcut(
            saved.get(native_hotkey.PREF_KEY)
        )
        # How many fetch_usage calls are running; the tab waits on this rather
        # than starting a refresh of its own.
        self._refresh_state = threading.Lock()
        self._bounded_read_lock = threading.Lock()
        self._refreshes_running = 0
        self._usage_request = 0
        self._refresh_idle = threading.Event()
        self._refresh_idle.set()
        self._page_call_lock = threading.Lock()
        self._page_call_queue: queue.Queue[tuple[str, str] | None] | None = None
        self._page_call_worker: threading.Thread | None = None
        self._page_call_stopped = False
        raw_density = str(saved.get("hudDensity") or "compact").strip().lower()
        self._hud_density = raw_density if raw_density in {"compact", "comfortable"} else "compact"
        if not self._demo:
            self._migrate_legacy_secrets()

    def _attach(self, window, hwnd_getter) -> None:
        self._window = window
        self._hwnd_getter = hwnd_getter

    def _attach_host(self, host: WindowHost) -> None:
        self._host = host

    def _attach_surfaces(self, surfaces: SurfaceController) -> None:
        self._surfaces = surfaces

    def _attach_hotkey(self, controller: native_hotkey.HotkeyController | None) -> None:
        self._hotkey = controller

    @property
    def surface(self) -> str:
        return self._surface

    @property
    def effective_dark(self) -> bool | None:
        return self._effective_dark

    def _remember_surface(self, surface: str) -> None:
        if surface in SURFACES and surface != self._surface:
            self._surface = surface
            self._prefs.update({SURFACE_KEY: surface})

    def opacity_state(self) -> tuple[bool, float, bool]:
        # Pinning controls z-order; fading is an independent preference.
        return (self._auto_fade, self._idle_opacity, self._ui_busy)

    @property
    def theme(self) -> str:
        return self._theme

    @property
    def close_to_tray(self) -> bool:
        return self._close_to_tray

    @property
    def close_to_tab(self) -> bool:
        return self._close_to_tab

    @property
    def hide_from_taskbar(self) -> bool:
        return self._hide_from_taskbar

    @property
    def low_quota_alerts(self) -> bool:
        return self._low_quota_alerts

    @property
    def demo(self) -> bool:
        return self._demo

    def _set_tray_available(self, available: bool) -> None:
        self._tray_available = bool(available)

    def _read_preferences(self) -> dict:
        return self._prefs.read()

    def _write_preferences(self) -> None:
        # Merges into the shared store so the geometry and alert-state writers
        # (and keys this build does not know) are never overwritten.
        self._prefs.update(
            {
                "period": self._period,
                "topmost": self._topmost,
                "autoFade": self._auto_fade,
                "glassWindow": self._glass_enabled,
                "idleOpacity": round(self._idle_opacity, 2),
                "providerOrder": self._provider_order,
                "theme": self._theme,
                "closeToTray": self._close_to_tray,
                "closeToTab": self._close_to_tab,
                "hideFromTaskbar": self._hide_from_taskbar,
                "lowQuotaAlerts": self._low_quota_alerts,
                "analyticsWindow": self._analytics_window,
                "hudMini": None,
                SURFACE_KEY: self._surface,
                PILL_LIMIT_KEY: self._pill_limit,
                "hudDensity": self._hud_density,
            }
        )

    def get_initial_state(self) -> dict:
        return {
            "period": self._period,
            "analyticsWindow": self._analytics_window,
            "topmost": self._topmost,
            "autoFade": self._auto_fade,
            "glass": self.glass_state(),
            "idleOpacity": round(self._idle_opacity, 2),
            "providerOrder": list(self._provider_order),
            "demo": self._demo,
            "theme": self._theme,
            "closeToTray": self._close_to_tray,
            "closeToTab": self._close_to_tab,
            "hideFromTaskbar": self._hide_from_taskbar,
            "lowQuotaAlerts": self._low_quota_alerts,
            "trayAvailable": self._tray_available,
            "version": __version__,
            "update": self.update_summary(),
            "hudMini": False,
            "surface": self._surface,
            PILL_LIMIT_KEY: self._pill_limit,
            "hudDensity": self._hud_density,
            "quickPeekHotkey": self.hotkey_state(),
        }

    # -- theme -------------------------------------------------------------

    def set_theme(self, theme: str) -> dict:
        self._theme = normalize_theme(theme)
        self._write_preferences()
        # The page reports the effective result next; until then keep the
        # window chrome in step with what the choice resolves to.
        if self._host is not None:
            self._host.apply_theme(resolve_dark(self._theme))
        return {"ok": True, "theme": self._theme}

    def publish_effective_theme(self, dark: bool) -> dict:
        if not isinstance(dark, bool):
            return {"ok": False}
        return self._report_effective_theme(dark)

    def _report_effective_theme(self, dark: bool) -> dict:
        self._effective_dark = dark
        if self._host is not None:
            self._host.apply_theme(self._effective_dark)
        self._tab_model.refresh()
        return {"ok": True}

    # -- tray / lifecycle --------------------------------------------------

    def set_close_to_tray(self, enabled: bool) -> dict:
        self._close_to_tray = bool(enabled)
        self._write_preferences()
        return {"ok": True, "closeToTray": self._close_to_tray}

    def set_close_to_tab(self, enabled: bool) -> dict:
        self._close_to_tab = bool(enabled)
        self._write_preferences()
        return {"ok": True, "closeToTab": self._close_to_tab}

    def set_hide_from_taskbar(self, enabled: bool) -> dict:
        self._hide_from_taskbar = bool(enabled)
        self._write_preferences()
        if self._host is not None:
            self._host.apply_taskbar_visibility(not self._hide_from_taskbar)
        return {"ok": True, "hideFromTaskbar": self._hide_from_taskbar}

    def set_low_quota_alerts(self, enabled: bool) -> dict:
        self._low_quota_alerts = bool(enabled)
        self._write_preferences()
        if not self._demo:
            # One switch for the user: mirror it to the service notifier's
            # plan-window kinds. Best effort; the native preference is saved.
            try:
                self._client.request(
                    "/api/setup/notifications",
                    {
                        "kinds": {
                            "threshold": self._low_quota_alerts,
                            "dry": self._low_quota_alerts,
                        }
                    },
                )
                self._service_alerts = None  # force a re-ask
            except Exception:
                LOGGER.debug("Service notification mirror skipped", exc_info=True)
        return {"ok": True, "lowQuotaAlerts": self._low_quota_alerts}

    def _service_owns_plan_alerts(self) -> bool:
        """Whether the service notifier raises plan-window alerts right now.

        Asked of ``GET /api/setup/notifications`` and cached briefly: it is
        cheap, but the answer can change (service restarted, toasts enabled).
        A failed or unavailable answer means this window alerts as the fallback.
        """
        if self._demo:
            return False
        cached = self._service_alerts
        if (
            cached is not None
            and time.monotonic() - cached[0] < SERVICE_ALERT_RECHECK_SECONDS
        ):
            return cached[1]
        try:
            data = self._client.request("/api/setup/notifications")
            owned = bool(isinstance(data, dict) and data.get("available") is True)
        except Exception:  # noqa: BLE001 -- any failure means fallback
            owned = False
        self._service_alerts = (time.monotonic(), owned)
        return owned

    def open_external(self, url: str) -> dict:
        """Open a pinned-repository https URL in the default browser."""
        if self._smoke_test:
            return {"ok": False, "error": "Links are disabled in the smoke test."}
        if not is_allowed_external_url(url):
            return {"ok": False, "error": "That link is not allowed."}
        try:
            opened = open_in_browser(url)
        except Exception:
            LOGGER.debug("Opening a link failed", exc_info=True)
            return {"ok": False, "error": "Could not open the browser."}
        if not opened:
            return {"ok": False, "error": "Could not open the browser."}
        return {"ok": True}

    def quit_app(self) -> dict:
        if self._host is not None:
            self._host.quit()
        elif self._window is not None:
            self._window.destroy()
        return {"ok": True}

    # -- host -> page ------------------------------------------------------

    _PAGE_CALL_INIT_LOCK = threading.Lock()

    def _page_call_state_lock(self) -> threading.Lock:
        lock = getattr(self, "_page_call_lock", None)
        if lock is not None:
            return lock
        with DesktopBridge._PAGE_CALL_INIT_LOCK:
            lock = getattr(self, "_page_call_lock", None)
            if lock is None:
                lock = threading.Lock()
                self._page_call_lock = lock
                self._page_call_queue = None
                self._page_call_worker = None
                self._page_call_stopped = False
            return lock

    def _stop_page_worker(self) -> None:
        """Stop the serialized host->page worker and drop any queued scripts."""
        lock = self._page_call_state_lock()
        with lock:
            self._page_call_stopped = True
            work = self._page_call_queue
            if work is not None:
                while True:
                    try:
                        work.get_nowait()
                        work.task_done()
                    except queue.Empty:
                        break
                work.put(None)

    def _enqueue_page_call(self, method: str, script: str) -> None:
        lock = self._page_call_state_lock()
        with lock:
            if getattr(self, "_page_call_stopped", False):
                return
            if self._page_call_queue is None:
                self._page_call_queue = queue.Queue()
            work = self._page_call_queue
            work.put((method, script))
            if self._page_call_worker is None or not self._page_call_worker.is_alive():

                def drain() -> None:
                    while True:
                        try:
                            item = work.get(timeout=2.0)
                        except queue.Empty:
                            with lock:
                                if work.empty():
                                    if self._page_call_worker is threading.current_thread():
                                        self._page_call_worker = None
                                    return
                            continue
                        try:
                            if item is None or getattr(self, "_page_call_stopped", False):
                                return
                            call_method, call_script = item
                            win = self._window
                            if win is not None:
                                win.evaluate_js(call_script)
                        except Exception as exc:  # noqa: BLE001 -- the page may be gone already
                            LOGGER.debug("Host call %s skipped: %s", call_method, exc)
                        finally:
                            work.task_done()

                worker = threading.Thread(target=drain, name="burnrate-host-call", daemon=True)
                worker.start()
                self._page_call_worker = worker

    def call_page(self, method: str, *args) -> None:
        """Fire-and-forget ``window.burnrateHost.<method>(...)`` in FIFO order.

        Guarded so a page without the hook (or still loading) is a no-op.
        ``evaluate_js`` must not run on the WinForms UI thread, so this never
        blocks the caller and serializes calls through one worker thread to
        preserve ordering without spawning a thread per chunk.
        """
        if method not in HOST_PAGE_METHODS or self._window is None:
            return
        call = ", ".join(json.dumps(arg) for arg in args)
        script = (
            f"window.burnrateHost && window.burnrateHost.{method} && "
            f"window.burnrateHost.{method}({call})"
        )
        self._enqueue_page_call(method, script)

    # -- updates -----------------------------------------------------------

    @staticmethod
    def _update_module():
        try:
            return importlib.import_module("spend_app.native_update")
        except ImportError:
            return None

    def update_summary(self) -> dict:
        fallback = {"kind": "source", "current": __version__, "canAutoUpdate": False}
        module = self._update_module()
        if module is None or not hasattr(module, "update_status"):
            return fallback
        try:
            status = module.update_status()
        except Exception:
            LOGGER.debug("Update status unavailable", exc_info=True)
            return fallback
        if not isinstance(status, dict):
            return fallback
        kind = status.get("kind")
        return {
            "kind": kind if kind in {"installer", "portable", "source", "wheel"} else "source",
            "current": str(status.get("current") or __version__),
            "canAutoUpdate": bool(status.get("canAutoUpdate")),
            **({"lastError": str(status["lastError"])} if status.get("lastError") else {}),
        }

    def check_for_update(self) -> dict:
        unavailable = {
            "ok": False,
            "error": "Updates are not available in this build.",
            "current": __version__,
            "available": False,
            "version": "",
            "notes": "",
            "pageUrl": "",
            "canInstall": False,
        }
        module = self._update_module()
        if module is None or not hasattr(module, "check_for_update"):
            return unavailable
        try:
            info = module.check_for_update(timeout=10.0)
        except Exception as exc:  # noqa: BLE001 -- shown as text
            return {**unavailable, "error": str(exc) or "Could not check for updates."}
        if not isinstance(info, dict):
            return {**unavailable, "error": "Could not check for updates."}
        result = {
            "ok": info.get("ok", True) is not False,
            "current": str(info.get("current") or __version__),
            "available": bool(info.get("available")),
            "version": str(info.get("version") or ""),
            "notes": str(info.get("notes") or ""),
            "pageUrl": str(info.get("pageUrl") or ""),
            "canInstall": bool(info.get("canInstall")),
        }
        if info.get("error"):
            result["ok"] = False
            result["error"] = str(info["error"])
        self._last_update_info = dict(result)
        return result

    @staticmethod
    def _progress_payload(args: tuple, kwargs: dict) -> dict:
        raw = args[0] if args and isinstance(args[0], dict) else kwargs
        phase = (
            raw.get("phase")
            or raw.get("state")
            or (args[0] if args and isinstance(args[0], str) else "downloading")
        )
        percent = raw.get("percent")
        if percent is None and len(args) > 1:
            percent = args[1]
        if (
            isinstance(percent, bool)
            or not isinstance(percent, (int, float))
            or not math.isfinite(percent)
        ):
            percent = None
        return {"phase": str(phase), "percent": percent}

    def install_update(self) -> dict:
        module = self._update_module()
        if module is None or not hasattr(module, "install_update"):
            return {"ok": False, "error": "Updates are not available in this build."}

        def progress(*args, **kwargs) -> None:
            # setUpdate always receives a check_for_update-shaped dict; progress
            # rides along under its own key.
            base = self._last_update_info or {
                "ok": True,
                "current": __version__,
                "available": True,
                "version": "",
                "notes": "",
                "pageUrl": "",
                "canInstall": True,
            }
            self.call_page(
                "setUpdate",
                {**base, "progress": self._progress_payload(args, kwargs)},
            )

        try:
            outcome = module.install_update(progress=progress)
        except Exception as exc:  # noqa: BLE001 -- shown as text
            return {"ok": False, "error": str(exc) or "Could not install the update."}
        if outcome is False or (
            isinstance(outcome, dict) and outcome.get("ok") is False
        ):
            error = outcome.get("error") if isinstance(outcome, dict) else ""
            return {"ok": False, "error": str(error or "Could not install the update.")}
        # The installer replaces this process: leave once the reply is sent.
        threading.Timer(0.4, self.quit_app).start()
        return {"ok": True, "restarting": True}

    # -- onboarding --------------------------------------------------------

    def get_onboarding_data(self) -> dict:
        try:
            data = build_onboarding_data(self._client, demo=self._demo)
            return self._enrich_account_payload(data, fetch_remote_machines=False)
        except Exception:
            LOGGER.debug("Onboarding data failed", exc_info=True)
            return {
                "ok": False,
                "error": "Could not read connections.",
                "tools": [],
                "apiSources": [],
                "hubConnected": False,
            }

    # -- alerts ------------------------------------------------------------

    def _fetch_alert_providers(self) -> list[dict] | None:
        """Merged providers for the alert watcher; ``None`` while unavailable.

        Reads only the quota capacity feed: alerts need remaining percentages
        and balances, not token telemetry, and must not start the service.
        """
        if self._demo:
            return None
        try:
            hud = self._client.request(
                "/api/spend/hud?" + urlencode({"machine": "all"})
            )
        except (DesktopError, OSError, RuntimeError, ValueError):
            return None
        return merge_provider_entries({"tools": []}, hud=hud)

    def save_period(self, period: str) -> dict:
        if period in PERIOD_LABELS:
            self._period = period
            self._write_preferences()
        return {"ok": True}

    def save_provider_order(self, order: list[str]) -> dict:
        if isinstance(order, list):
            cleaned: list[str] = []
            seen: set[str] = set()
            for item in order:
                key = str(item or "").strip()
                if key and key not in seen:
                    seen.add(key)
                    cleaned.append(key)
            self._provider_order = cleaned
            self._write_preferences()
        return {"ok": True, "providerOrder": list(self._provider_order)}

    def set_topmost(self, enabled: bool) -> dict:
        requested = bool(enabled)
        if self._window is not None:
            try:
                _set_window_topmost(self._window, self._hwnd_getter, requested)
            except (OSError, AttributeError, RuntimeError) as exc:
                LOGGER.debug("Topmost update skipped: %s", exc)
                return {
                    "ok": False,
                    "topmost": self._topmost,
                    "error": "Could not change the window pin.",
                }
        self._topmost = requested
        self._write_preferences()
        return {"ok": True, "topmost": self._topmost}

    def set_auto_fade(self, enabled: bool) -> dict:
        self._auto_fade = bool(enabled)
        self._write_preferences()
        return {"ok": True, "autoFade": self._auto_fade}

    @property
    def glass_enabled(self) -> bool:
        return self._glass_enabled

    @property
    def glass_lock(self) -> threading.RLock:
        return self._glass_lock

    def _glass_controller(self):
        return getattr(self._host, "glass", None)

    @property
    def glass_active(self) -> bool:
        """Glass is on the main window right now (the fade loop reads this)."""
        controller = self._glass_controller()
        return bool(controller is not None and controller.active)

    def glass_state(self) -> dict:
        """The glass state object: preference, support, what the window shows now.

        ``active`` and the failure flag are the controller's own record, so the
        page, the fade hold and the theme repaint can never disagree.
        """
        # ``rev`` is taken under the lock that serialises glass changes, so a
        # state computed later always has a higher one (the page drops stale ones).
        with self._glass_lock:
            self._glass_rev += 1
            supported, reason = native_glass.check_support()
            controller = self._glass_controller()
            active = bool(supported and controller is not None and controller.active)
            failed = bool(controller is not None and controller.failed)
            pending = bool(controller is not None and controller.pending)
            if supported and self._glass_enabled and not active:
                if failed:
                    reason = native_glass.REASON_APPLY_FAILED
                elif pending:
                    reason = native_glass.REASON_PENDING
            return native_glass.state_dict(
                self._glass_enabled, supported, active, reason, self._glass_rev
            )

    def set_glass_window(self, enabled: bool) -> dict:
        with self._glass_lock:
            self._glass_enabled = bool(enabled)
            self._write_preferences()
            if self._host is not None:
                self._host.set_glass(self._glass_enabled)
            return {"ok": True, "glass": self.glass_state()}

    def set_idle_opacity(self, opacity: float) -> dict:
        try:
            val = float(opacity)
        except (TypeError, ValueError):
            val = 0.38
        if math.isfinite(val):
            self._idle_opacity = max(0.20, min(0.85, val))
            self._write_preferences()
        return {"ok": True, "idleOpacity": round(self._idle_opacity, 2)}

    def set_pill_limit(self, value: str | None = None) -> dict:
        self._pill_limit = normalize_pill_limit(value)
        self._write_preferences()
        self._tab_model.set_pill_limit(self._pill_limit)
        if self._window is not None:
            self._enqueue_page_call(
                "syncPillLimitFromHost",
                f"window.syncPillLimitFromHost && window.syncPillLimitFromHost({json.dumps(self._pill_limit)})",
            )
        return {"ok": True, "pillLimit": self._pill_limit}

    def set_ui_busy(self, busy: bool) -> dict:
        self._ui_busy = bool(busy)
        return {"ok": True}

    def _safe_snapshot(self, period: str, machine: str) -> dict | None:
        try:
            return self._client.snapshot(period, machine)
        except (DesktopError, OSError, RuntimeError, ValueError, KeyError, TypeError):
            return None

    def _safe_request(
        self, path: str, body: dict | None = None, *, client=None
    ) -> dict | None:
        target = self._client if client is None else client
        try:
            res = target.request(path, body)
            return res if isinstance(res, dict) else None
        except (DesktopError, OSError, RuntimeError, ValueError, KeyError, TypeError):
            return None

    def fetch_usage(
        self, period: str = "today", machine: str = "all", restart: bool = False
    ) -> dict:
        with self._refresh_state:
            self._usage_request += 1
            request = self._usage_request
            self._refreshes_running += 1
            self._refresh_idle.clear()
        try:
            return self._fetch_usage(period, machine, restart, request)
        finally:
            with self._refresh_state:
                self._refreshes_running -= 1
                if self._refreshes_running == 0:
                    self._refresh_idle.set()

    def service_start_state(self) -> dict:
        """What the window may say while the tracker is starting (polled by the UI).

        ``updating`` is true only when the desktop has positively identified its own
        service as starting *and* the stored schema is older than this build's, so the
        window never calls an ordinary slow load an update.
        """
        state_fn = getattr(self._client, "start_state", None)
        if not callable(state_fn):
            return {"waiting": False, "updating": False}
        state = state_fn()
        if not isinstance(state, dict):
            return {"waiting": False, "updating": False}
        return {
            "waiting": bool(state.get("waiting")),
            "updating": bool(state.get("updating")),
        }

    def _wait_for_refresh(self, timeout: float) -> bool:
        """Block until no refresh is running (True), or ``timeout`` passes (False)."""
        return self._refresh_idle.wait(timeout)

    def _local_spoke_sync_meta(self, report: dict) -> dict | None:
        """Read lightweight local spoke sync metadata without blocking healthy polls."""
        db_path = self._db_path()
        if self._demo or db_path is None or not db_path.is_file():
            return None
        from spend_app.connection_secrets import MACHINE_TOKEN_VAULT_REF, read_vault_secret
        from spend_app.db import connect_readonly
        from spend_app.hub_origin import hub_origin
        from spend_app.setup_wizard import (
            _safe_resolve_hub_url,
            normalize_spoke_sync_error,
            read_setup_state,
        )
        from spend_app.sync import pending_sync_summary
        from spend_app.sync_backoff import spoke_sync_backoff_status, token_fingerprint

        try:
            with connect_readonly(db_path, busy_timeout_ms=1000) as conn:
                state = read_setup_state(conn)
                role = str(state.get("role") or "local")
                spoke = state.get("spokeConfig") or {}
                if role != "spoke" or not spoke.get("enabled"):
                    return {
                        "role": "local" if role == "spoke" else role,
                        "lastSyncAt": None,
                        "lastError": None,
                        "pendingEvents": 0,
                        "nextRetrySeconds": None,
                        "circuitOpen": False,
                        "failing": False,
                    }
                raw_hub = (
                    str(spoke.get("credentialOrigin") or spoke.get("hubUrl") or "").strip()
                    or _safe_resolve_hub_url()
                )
                resolved_hub = ""
                if raw_hub:
                    try:
                        resolved_hub = hub_origin(raw_hub)
                    except ValueError:
                        resolved_hub = raw_hub.rstrip("/")
                pending_events = int(
                    pending_sync_summary(conn, hub_url=resolved_hub or None).get(
                        "pendingEvents"
                    )
                    or 0
                )
        except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error):
            return None

        last_error = normalize_spoke_sync_error(spoke.get("lastSyncError"))
        tok = ""
        if spoke.get("enabled") and not spoke.get("requiresHubSignIn"):
            tok = str(spoke.get("token") or "").strip()
            if not tok:
                tok = (
                    read_vault_secret(
                        db_path,
                        MACHINE_TOKEN_VAULT_REF,
                        vault=self._resolve_vault(),
                    )
                    or ""
                ).strip()
        if tok:
            backoff = spoke_sync_backoff_status(
                db_path,
                hub_url=resolved_hub or None,
                token_fingerprint=token_fingerprint(tok),
            )
        else:
            backoff = {
                "consecutiveFailures": 0,
                "circuitOpen": False,
                "nextRetryAt": None,
                "nextRetrySeconds": None,
                "lastError": None,
            }
        if last_error is None and backoff.get("lastError") is not None:
            last_error = normalize_spoke_sync_error(backoff["lastError"])
        circuit_open = bool(backoff.get("circuitOpen"))
        failing = bool(last_error) or circuit_open
        sync_meta: dict = {
            "role": "spoke",
            "lastSyncAt": spoke.get("lastSyncAt"),
            "lastError": last_error,
            "pendingEvents": pending_events,
            "nextRetrySeconds": backoff.get("nextRetrySeconds"),
            "circuitOpen": circuit_open,
            "failing": failing,
        }
        # Only query /api/spend/freshness when sync already looks degraded so healthy
        # 15s usage polls incur zero extra HTTP latency.
        if failing or pending_events > 0 or report.get("scope") == "local-fallback":
            fresh = self._safe_request("/api/spend/freshness")
            live_sync = fresh.get("sync") if isinstance(fresh, dict) else None
            if isinstance(live_sync, dict):
                merged = dict(sync_meta)
                for key in (
                    "lastSyncAt",
                    "ageSeconds",
                    "lastError",
                    "pendingEvents",
                    "nextRetryAt",
                    "nextRetrySeconds",
                    "circuitOpen",
                    "failing",
                ):
                    if key in live_sync:
                        merged[key] = live_sync[key]
                sync_meta = merged
        return sync_meta

    def _fetch_usage(
        self, period: str, machine: str, restart: bool, request: int
    ) -> dict:
        use_period = period if period in PERIOD_LABELS else "today"
        use_machine = machine or "all"
        if self._database_upgraded:
            # A newer BURNRATE version owns the database. Every poll reports the same plain
            # state, without spawning a service that would only exit with the handoff status.
            return {"ok": False, "code": "APP-904", "error": format_error("APP-904")}
        auth_scope = self._quota_session_scope()
        with self._lock:
            if auth_scope != self._quota_auth_scope:
                self._quota_auth_scope = auth_scope
                self._quota_capacity.clear()
                self._published_usage_machine = None
            need_ensure = (restart or not self._service_ready) and not self._database_upgraded
        try:
            if need_ensure:
                self._client.ensure_service()
                refreshed_scope = (
                    self._quota_session_scope() if auth_scope is None else auth_scope
                )
                with self._lock:
                    self._service_ready = True
                    if auth_scope is None:
                        auth_scope = refreshed_scope
                        self._quota_auth_scope = auth_scope
            if restart and not self._demo:
                with self._lock:
                    self._health_cache = None
                self._safe_request("/api/spend/quotas/refresh", {})
            query = urlencode({"machine": use_machine})
            if isinstance(self._client, NativeClient) and not self._demo:
                from concurrent.futures import ThreadPoolExecutor

                # Overlap /api/connections (unbounded) while strictly serializing
                # bounded-read endpoints (/api/spend/usage, /hud, /hud/usage) so
                # we never collide with BoundedReadExecutor(max_workers=1).
                with ThreadPoolExecutor(max_workers=1) as pool:
                    fut_conns = pool.submit(self._safe_request, "/api/connections")
                    with self._bounded_read_lock:
                        report = self._client.snapshot(use_period, use_machine)
                        today_report = (
                            report if use_period == "today" else self._safe_snapshot("today", use_machine)
                        )
                        week_report = (
                            report if use_period == "week" else self._safe_snapshot("week", use_machine)
                        )
                        hud = self._safe_request("/api/spend/hud?" + query)
                        hud_usage = self._safe_request("/api/spend/hud/usage?" + query)
                    conns_res = fut_conns.result()
            else:
                with self._bounded_read_lock:
                    report = self._client.snapshot(use_period, use_machine)
                    today_report = (
                        report if use_period == "today" else self._safe_snapshot("today", use_machine)
                    )
                    week_report = (
                        report if use_period == "week" else self._safe_snapshot("week", use_machine)
                    )
                    hud = self._safe_request("/api/spend/hud?" + query)
                    hud_usage = self._safe_request("/api/spend/hud/usage?" + query)
                conns_res = self._safe_request("/api/connections") if not self._demo else None
            connections = (conns_res or {}).get("connections")
            if not isinstance(connections, list):
                connections = None
            if auth_scope != self._quota_session_scope():
                raise DesktopError("Computer connection changed. Refresh to load current usage.")
            with self._lock:
                capacity, quota_status = self._resolve_quota_capacity(
                    use_machine, report.get("scope", ""), hud, can_reuse=auth_scope is not None
                )
                provider_order = list(self._provider_order)
            report["quotaStatus"] = quota_status
            report["providers"] = merge_provider_entries(
                report,
                hud={"capacity": capacity},
                hud_usage=hud_usage,
                today_report=today_report,
                week_report=week_report,
                provider_order=provider_order,
                connections=connections,
                local_machine_id=report.get("localMachineId") or "local",
                machine=use_machine,
            )
            report["providersAuthoritative"] = True
            if not self._demo and (
                use_machine in ("all", report.get("localMachineId") or "local")
                or report.get("scope") == "local-fallback"
            ):
                codex = next((row for row in report["providers"] if row["key"] == "codex"), None)
                if codex is not None:
                    speed = configured_codex_speed(connections)
                    if speed is not None:
                        codex["configuredSpeed"] = speed
            activity = (hud or {}).get("activity")
            report["activity"] = activity if isinstance(activity, list) else (_demo_activity() if self._demo else [])
            today_total = (today_report or {}).get("total")
            if isinstance(today_total, dict):
                report["todayTotal"] = today_total
            if not self._demo and not isinstance(report.get("sync"), dict):
                sync_meta = self._local_spoke_sync_meta(report)
                if sync_meta is not None:
                    report["sync"] = sync_meta
            with self._refresh_state:
                is_latest = request == self._usage_request
            if is_latest:
                with self._lock:
                    self._tab_model.publish_report(report, today_report=today_report)
                    self._published_usage_machine = use_machine
            return {"ok": True, "report": report}
        except DesktopError as exc:
            message, code = str(exc), exc.code
            if code == "APP-901":
                with self._lock:
                    self._service_ready = False
            elif code == "APP-904":
                # A newer version owns the database: this window can only ask for a restart.
                # Remember it so every poll reports the same state instead of respawning a
                # service that would exit with the handoff status again.
                with self._lock:
                    self._service_ready = False
                    self._database_upgraded = True
            error = {"ok": False, "error": message, "code": code}
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            message, code = "Could not refresh usage. Retry shortly.", None
            error = {"ok": False, "error": message}
        with self._refresh_state:
            is_latest = request == self._usage_request
        if is_latest:
            current_scope = self._quota_session_scope()
            with self._lock:
                same_scope = use_machine == self._published_usage_machine and auth_scope == current_scope
                if not same_scope:
                    self._published_usage_machine = None
                self._tab_model.publish_error(message, code, retain_providers=same_scope)
        return error

    def _quota_session_scope(self) -> tuple | None:
        """Use persisted connection metadata so a changed hub cannot inherit capacity."""
        db_path = self._db_path()
        if self._demo or db_path is None:
            return ("local",)
        if not db_path.is_file():
            return None
        from spend_app.config import resolve_hub_url
        from spend_app.db import connect
        from spend_app.setup_wizard import read_setup_state

        try:
            with connect(db_path) as conn:
                state = read_setup_state(conn)
            spoke = state.get("spokeConfig") or {}
            account = state.get("account") or {}
            hub = (resolve_hub_url() or spoke.get("hubUrl")) if spoke.get("enabled") else None
            return (
                state.get("role"),
                hub,
                spoke.get("credentialGeneration"),
                account.get("machineId"),
                account.get("connectedAt"),
            )
        except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error):
            return None

    def _resolve_quota_capacity(
        self, machine: str, scope: str, hud: dict | None, *, can_reuse: bool
    ) -> tuple[list[dict], str]:
        hud = hud or {}
        capacity = hud.get("capacity")
        hud_scope = hud.get("scope")
        if scope == "unavailable":
            return [], "unavailable"
        key = (machine, scope)
        if (
            isinstance(capacity, list)
            and hud.get("ok") is not False
            and (hud_scope == scope or (not hud_scope and scope != "local-fallback"))
        ):
            if can_reuse:
                self._quota_capacity[key] = capacity
            return capacity, "fresh"
        if can_reuse and self._quota_capacity.get(key):
            return self._quota_capacity[key], "stale"
        return [], "unavailable"

    def _clear_quota_cache(self) -> None:
        with self._lock:
            self._quota_capacity.clear()
            self._published_usage_machine = None
            self._tab_model.publish_report({"providers": [], "quotaStatus": "unavailable"})


    # H9 analytics
    def save_analytics_window(self, window: str) -> dict:
        win = normalize_analytics_window(window)
        self._analytics_window = win
        mapped_period = period_for_analytics_window(win)
        if mapped_period in PERIOD_LABELS:
            self._period = mapped_period
        self._write_preferences()
        return {"ok": True, "analyticsWindow": self._analytics_window, "period": self._period}

    def fetch_analytics_summary(
        self, window: str = "1d", tool: str = "all", machine: str = "all",
        include_health: bool = True,
    ) -> dict:
        use_window = normalize_analytics_window(window)
        use_tool = str(tool or "all").strip() or "all"
        use_machine = str(machine or "all").strip() or "all"
        try:
            client = self._ensure_ready()
            query = urlencode(
                {"window": use_window, "tool": use_tool, "machine": use_machine}
            )
            if include_health is False:
                # Spend has its own selected-window coverage. Diagnostics
                # reads historical health separately, when it is opened.
                with self._bounded_read_lock:
                    summary = client.request("/api/spend/summary?" + query)
                health = None
            elif isinstance(client, NativeClient):
                cached_health: dict | None = None
                use_cached_health = False
                now_mono = time.monotonic()
                with self._lock:
                    if self._health_cache is not None and (now_mono - self._health_cache[0]) < 30.0:
                        cached_health = self._health_cache[1]
                        use_cached_health = True
                if use_cached_health:
                    with self._bounded_read_lock:
                        summary = client.request("/api/spend/summary?" + query)
                    health = cached_health
                else:
                    from concurrent.futures import ThreadPoolExecutor

                    # /api/spend/health is unbounded; serialize only /api/spend/summary.
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        fut_health = pool.submit(self._safe_request, "/api/spend/health", client=client)
                        with self._bounded_read_lock:
                            summary = client.request("/api/spend/summary?" + query)
                        health = fut_health.result()
                    if health is not None:
                        with self._lock:
                            self._health_cache = (time.monotonic(), health)
            else:
                with self._bounded_read_lock:
                    summary = client.request("/api/spend/summary?" + query)
                health = self._safe_request("/api/spend/health", client=client)
            return {"ok": True, "summary": summary, "health": health}
        except DesktopError as exc:
            return {"ok": False, "error": str(exc)}
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "error": "Could not load analytics summary."}

    def fetch_entity_detail(
        self, kind: str, key: str, window: str = "1d", machine: str = "all", tool: str = ""
    ) -> dict:
        use_kind = str(kind or "").strip().lower()
        use_key = str(key or "").strip()
        if use_kind not in {"model", "tool"} or not use_key:
            return {"ok": False, "error": "Invalid analytics entity."}
        use_window = normalize_analytics_window(window)
        use_machine = str(machine or "all").strip() or "all"
        use_tool = str(tool or "").strip() if use_kind == "model" else ""
        if use_tool == "all":
            use_tool = ""
        params = {"kind": use_kind, "key": use_key, "window": use_window, "machine": use_machine}
        if use_tool:
            params["tool"] = use_tool
        try:
            client = self._ensure_ready()
            entity = client.request("/api/spend/entity?" + urlencode(params))
            if use_tool and (not isinstance(entity, dict) or entity.get("selectedTool") != use_tool):
                return {"ok": False, "error": "Detail for this tool profile is unavailable."}
            return {"ok": True, "entity": entity}
        except DesktopError as exc:
            return {"ok": False, "error": str(exc)}
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "error": "Could not load detail view."}

    def get_settings_data(self) -> dict:
        try:
            client = self._ensure_ready()
            connections = client.request("/api/connections")
            machines = client.request("/api/machines")
            setup = client.request("/api/setup/state")
            payload = {
                "ok": True,
                "connections": connections.get("connections") or [],
                "machines": machines.get("machines") or [],
                "setup": setup.get("setup") or {},
                "hubAvailable": bool(setup.get("hubAvailable", False)),
            }
            return self._enrich_account_payload(payload, fetch_remote_machines=True)
        except DesktopError as exc:
            out = {"ok": False, "error": str(exc)}
            if getattr(exc, "code", None):
                out["code"] = exc.code
            return out
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {"ok": False, "code": "APP-901", "error": format_error("APP-901")}

    def browse_location(self, kind: str = "") -> str:
        if self._window is None:
            return ""
        prev_busy = self._ui_busy
        self._ui_busy = True
        try:
            import webview

            dialog_type = (
                webview.FileDialog.OPEN
                if kind in {"sqlite", "opencode", "zcode"}
                else webview.FileDialog.FOLDER
            )
            selected = self._window.create_file_dialog(dialog_type)
            if selected and len(selected) > 0:
                return str(selected[0])
        except (OSError, AttributeError, RuntimeError) as exc:
            LOGGER.debug("File dialog skipped: %s", exc)
        finally:
            self._ui_busy = prev_busy
        return ""

    def _fresh_profile_revision(self, source: str, profile: str) -> int | None:
        fresh = self._client.request("/api/connections")
        item = next(
            (
                c
                for c in (fresh.get("connections") or [])
                if c.get("source") == source
            ),
            None,
        )
        if item is None:
            return None
        profiles = item.get("profiles")
        if isinstance(profiles, list):
            prof = next(
                (p for p in profiles if isinstance(p, dict) and p.get("key") == profile),
                None,
            )
            if prof is not None:
                return int(prof.get("revision") or 0)
            if profile != "default":
                return None
        return int(item.get("revision") or 0)

    def _run_connection_mutation(
        self,
        source: str,
        mutation_key: str,
        body: dict,
        *,
        profile: str | None = None,
        retry_409: bool = True,
        fallback_error: str = "Could not update connection.",
    ) -> tuple[dict | None, dict | None]:
        if self._demo:
            return None, {
                "ok": False,
                "error": "Settings changes are disabled in demo mode.",
            }
        mutation = self._mutations.setdefault(
            mutation_key, SourceMutation(self._client)
        )
        affects_capacity = body.get("operation") in {"connect", "disable", "add_profile", "remove_profile"}
        try:
            res = mutation.send(body)
            self._mutations.pop(mutation_key, None)
            if affects_capacity:
                self._clear_quota_cache()
            return (res if isinstance(res, dict) else {}), None
        except DesktopError as exc:
            if retry_409 and exc.status_code == 409 and profile is not None:
                try:
                    fresh_rev = self._fresh_profile_revision(source, profile)
                except DesktopError as reload_exc:
                    self._mutations.pop(mutation_key, None)
                    return None, {"ok": False, "error": str(reload_exc)}
                except (
                    OSError,
                    AttributeError,
                    RuntimeError,
                    ValueError,
                    KeyError,
                    TypeError,
                ) as reload_exc:
                    LOGGER.debug("Optional UI call skipped: %s", reload_exc)
                    fresh_rev = None
                if fresh_rev is not None:
                    retry_body = dict(body)
                    retry_body["revision"] = fresh_rev
                    try:
                        res = mutation.send(retry_body)
                        self._mutations.pop(mutation_key, None)
                        if affects_capacity:
                            self._clear_quota_cache()
                        return (res if isinstance(res, dict) else {}), None
                    except DesktopError as retry_exc:
                        if (
                            retry_exc.status_code is not None
                            and 400 <= retry_exc.status_code < 500
                        ):
                            self._mutations.pop(mutation_key, None)
                        return None, {"ok": False, "error": str(retry_exc)}
                    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                        return None, {"ok": False, "error": fallback_error}
            if exc.status_code is not None and 400 <= exc.status_code < 500:
                self._mutations.pop(mutation_key, None)
            return None, {"ok": False, "error": str(exc)}
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return None, {"ok": False, "error": fallback_error}

    def _mutate_profile(
        self,
        source: str,
        profile: str,
        operation: str,
        revision: int,
        *,
        extra: dict | None = None,
        fallback_error: str,
    ) -> tuple[dict | None, dict | None]:
        target_profile = str(profile or "default")
        body = {
            "source": source,
            "profile": target_profile,
            "operation": operation,
            "revision": int(revision or 0),
            **(extra or {}),
        }
        return self._run_connection_mutation(
            source,
            f"{source}:{target_profile}",
            body,
            profile=target_profile,
            retry_409=True,
            fallback_error=fallback_error,
        )

    def connect_source(
        self,
        source: str,
        is_api: bool,
        value: str,
        revision: int = 0,
        profile: str = "default",
    ) -> dict:
        _res, err = self._mutate_profile(
            source,
            profile,
            "connect",
            revision,
            extra={
                "mode": "api" if is_api else "manual",
                ("secret" if is_api else "location"): value,
            },
            fallback_error="Could not connect source.",
        )
        return err if err is not None else {"ok": True}

    def disconnect_source(
        self, source: str, revision: int = 0, profile: str = "default"
    ) -> dict:
        _res, err = self._mutate_profile(
            source,
            profile,
            "disable",
            revision,
            fallback_error="Could not disconnect source.",
        )
        return err if err is not None else {"ok": True}

    def add_profile(
        self,
        source: str,
        candidate_id: str = "",
        location: str = "",
        name: str = "",
    ) -> dict:
        body: dict = {"source": source, "operation": "add_profile"}
        clean_cand = str(candidate_id or "").strip()
        if clean_cand:
            body["candidateId"] = clean_cand
        else:
            body["location"] = str(location or "")
        clean_name = str(name or "").strip()
        if clean_name:
            body["name"] = clean_name
        res, err = self._run_connection_mutation(
            source,
            f"{source}:add",
            body,
            profile=None,
            retry_409=False,
            fallback_error="Could not add profile.",
        )
        if err is not None:
            return err
        return {"ok": True, "connection": (res or {}).get("connection") or {}}

    def rename_profile(
        self, source: str, profile: str, name: str, revision: int = 0
    ) -> dict:
        res, err = self._mutate_profile(
            source,
            profile,
            "rename_profile",
            revision,
            extra={"name": str(name or "").strip()},
            fallback_error="Could not rename profile.",
        )
        if err is not None:
            return err
        return {"ok": True, "connection": (res or {}).get("connection") or {}}

    def remove_profile(
        self, source: str, profile: str, revision: int = 0
    ) -> dict:
        res, err = self._mutate_profile(
            source,
            profile,
            "remove_profile",
            revision,
            fallback_error="Could not remove profile.",
        )
        if err is not None:
            return err
        return {
            "ok": True,
            "disabled": bool((res or {}).get("disabled")),
            "removed": bool((res or {}).get("removed")),
        }

    def dismiss_candidate(self, source: str, candidate_id: str) -> dict:
        body = {
            "source": source,
            "operation": "dismiss_candidate",
            "candidateId": str(candidate_id or "").strip(),
        }
        res, err = self._run_connection_mutation(
            source,
            f"{source}:dismiss",
            body,
            profile=None,
            retry_409=False,
            fallback_error="Could not dismiss candidate.",
        )
        if err is not None:
            return err
        return {"ok": True, "dismissed": bool((res or {}).get("dismissed", True))}
