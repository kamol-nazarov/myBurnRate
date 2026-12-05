"""WebView2 WindowHost lifecycle, desktop logging, session cleanup, and entry point."""

from __future__ import annotations

import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from spend_app import (
    native_geometry,
    native_glass,
    native_hotkey,
    native_memory,
    native_recovery,
)
from spend_app.native_activation import ActivationListener, signal_running_instance
from spend_app.native_alerts import QuotaWatcher
from spend_app.native_autoupdate import UpdateChecker
from spend_app.native_desktop import DemoClient, NativeClient
from spend_app.native_prefs import PreferenceStore, store_for
from spend_app.native_tray import TrayController, run_on_ui
from spend_app.tab_window import (
    TAB_HEIGHT,
    TAB_PREFERENCE_KEY,
    SurfaceController,
    TabBridge,
    TabHost,
    load_tab_html,
)
from spend_app.wealthfront import _wf_attr
from spend_app.wealthfront.clipboard import _find_icon
from spend_app.wealthfront.fade import FadeTarget, WindowOpacityController
from spend_app.wealthfront.theme import (
    _apply_win11_chrome,
    _set_theme_chrome,
    background_for,
    glass_for_first_paint,
    load_ui_html,
    resolve_dark,
    system_prefers_dark,
)

if TYPE_CHECKING:
    from spend_app.wealthfront_window import DesktopBridge

LOGGER = logging.getLogger("spend_app.wealthfront_window")

TRAY_HINT_KEY = "trayHintShown"
TAB_WINDOW_TITLE = "BURNRATE tab"
#: How long the tab stays opaque after the pointer leaves it (Auto-fade).
TAB_FADE_DELAY = 1.5
TAB_LIGHT_BACKGROUND = "#FFFFFF"
TAB_DARK_BACKGROUND = "#131823"


def _win32_user32():
    """Return a private ``user32`` WinDLL handle with explicit 64-bit HWND prototypes."""
    import ctypes
    from ctypes import wintypes

    # Preserve compatibility with Windows unit tests that monkeypatch ctypes.windll.
    windll = getattr(ctypes, "windll", None)
    loader = getattr(ctypes, "LibraryLoader", None)
    if windll is not None and loader is not None and not isinstance(windll, loader):
        return windll.user32

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wintypes.LONG
    user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
    user32.SetWindowLongW.restype = wintypes.LONG
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    return user32


def _win32_kernel32():
    """Return a private ``kernel32`` WinDLL handle with explicit 64-bit HANDLE prototypes."""
    import ctypes
    from ctypes import wintypes

    windll = getattr(ctypes, "windll", None)
    loader = getattr(ctypes, "LibraryLoader", None)
    if windll is not None and loader is not None and not isinstance(windll, loader):
        return windll.kernel32

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _focus_existing_window(title: str) -> bool:
    """Bring a running BURNRATE window forward, un-hiding it from the tray.

    The running process is asked to open its full window through its own
    surface controller (it remembers which window is up); only a running build
    without that listener falls back to poking the windows directly.
    """
    if sys.platform != "win32":
        return False
    if _wf_attr("signal_running_instance", signal_running_instance)():
        return True
    try:
        import ctypes

        user32 = _win32_user32()
        hwnd = user32.FindWindowW(None, title)
        if hwnd:
            cls = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls, len(cls))
            if cls.value == "Windows.Internal.Shell.TabProxyWindow":
                return False
            tab_hwnd = user32.FindWindowW(None, _wf_attr("TAB_WINDOW_TITLE", TAB_WINDOW_TITLE))
            if tab_hwnd:
                user32.GetClassNameW(tab_hwnd, cls, len(cls))
                if cls.value != "Windows.Internal.Shell.TabProxyWindow":
                    user32.ShowWindow(tab_hwnd, 0)  # SW_HIDE: the full window takes over
            if not user32.IsWindowVisible(hwnd):
                user32.ShowWindow(hwnd, 5)  # SW_SHOW: it was hidden to the tray
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            return True
    except (OSError, AttributeError):
        return False
    return False


class WindowHost:
    """Window lifecycle shared by the X button, Alt+F4, the tray and shutdown.

    All of pywebview's WinForms calls that touch the form go through its own
    ``Invoke``, so these methods are safe from the JS bridge, the tray (UI
    thread) and worker threads alike.
    """

    def __init__(
        self,
        window,
        bridge: DesktopBridge,
        hwnd_box: list[int],
        *,
        opacity: WindowOpacityController,
        tracker: native_geometry.GeometryTracker,
        saved_geometry: dict | None,
        tray_enabled: bool,
        alerts_enabled: bool,
        updates_enabled: bool = False,
        store: PreferenceStore,
        icon_path: Path | None,
    ) -> None:
        self.window = window
        self.bridge = bridge
        self.hwnd_box = hwnd_box
        self.opacity = opacity
        self.tracker = tracker
        self.tray: TrayController | None = None
        self.watcher: QuotaWatcher | None = None
        self.quitting = False
        self._saved_geometry = saved_geometry
        self._plan: native_geometry.RestorePlan | None = None
        self._tray_enabled = tray_enabled
        self._alerts_enabled = alerts_enabled
        self._updates_enabled = updates_enabled
        self.updater: UpdateChecker | None = None
        self._store = store
        self._icon_path = icon_path
        self._quit_lock = _wf_attr("threading", threading).Lock()
        self.glass = _wf_attr("native_glass", native_glass).GlassController(
            window,
            lambda: self.hwnd,
            native_backdrop=lambda: 2 if _wf_attr("system_prefers_dark", system_prefers_dark)() else 1,
            on_late_change=self.push_glass_async,
        )
        self._glass_supported: bool | None = None
        #: Set by ``run_webview`` once the tab window exists.
        self.surfaces: SurfaceController | None = None
        self.hotkey = _wf_attr("native_hotkey", native_hotkey).HotkeyController(
            store=store,
            on_trigger=self._on_hotkey_trigger,
        )
        if hasattr(bridge, "_attach_hotkey"):
            bridge._attach_hotkey(self.hotkey)
        recovery_mod = _wf_attr("native_recovery", native_recovery)
        self.power_resume = recovery_mod.PowerResumeWatcher(self._on_power_resume)
        self.crash_guard = recovery_mod.WebViewCrashGuard(
            on_recover=self._on_webview_crash,
            run_on_ui_fn=_wf_attr("run_on_ui", run_on_ui),
        )
        self.memory_manager = native_memory.WebViewMemoryManager(
            label="main",
            run_on_ui_fn=_wf_attr("run_on_ui", run_on_ui),
            is_hidden_fn=lambda: not self.quitting and not self.is_visible(),
        )

    # -- state -------------------------------------------------------------

    @property
    def hwnd(self) -> int:
        return int(self.hwnd_box[0] or 0)

    def tray_ready(self) -> bool:
        return self.tray is not None and self.tray.available

    def can_hide_to_tray(self) -> bool:
        """Close hides (rather than quits) only for a real, tray-backed run.

        Demo quits on close so sample windows are never stranded in the tray.
        """
        return (
            not self.quitting
            and not self.bridge.demo
            and self.bridge.close_to_tray
            and self.tray_ready()
        )

    def is_visible(self) -> bool:
        if sys.platform != "win32" or not self.hwnd:
            return False
        try:
            user32 = _win32_user32()
            return bool(
                user32.IsWindowVisible(self.hwnd) and not user32.IsIconic(self.hwnd)
            )
        except (OSError, AttributeError):
            return False

    def _is_foreground(self) -> bool:
        if sys.platform != "win32" or not self.hwnd:
            return False
        try:
            user32 = _win32_user32()
            return int(user32.GetForegroundWindow() or 0) == self.hwnd
        except (OSError, AttributeError):
            return True

    # -- show / hide / quit ------------------------------------------------

    def show(self) -> None:
        if self.memory_manager is not None:
            try:
                self.memory_manager.resume(getattr(self.window, "native", None))
            except Exception:
                LOGGER.debug("Main WebView2 resume skipped", exc_info=True)
        try:
            self.window.show()
            if sys.platform == "win32" and self.hwnd:
                user32 = _win32_user32()
                if user32.IsIconic(self.hwnd):
                    user32.ShowWindow(self.hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(self.hwnd)
        except Exception:
            LOGGER.debug("Show skipped", exc_info=True)
        self.opacity.wake()

    def hide(self) -> None:
        self.tracker.flush()  # last chance: a hidden window is never saved
        try:
            self.window.hide()
        except Exception:
            LOGGER.debug("Hide skipped", exc_info=True)
        if self.memory_manager is not None and not self.quitting:
            try:
                self.memory_manager.schedule_suspend(getattr(self.window, "native", None))
            except Exception:
                LOGGER.debug("Main WebView2 suspend schedule skipped", exc_info=True)

    def open_full(self) -> None:
        """Bring up the full window, putting the tab away."""
        if self.surfaces is not None:
            self.surfaces.show_full()
        else:
            self.show()

    def show_tab(self) -> None:
        if self.surfaces is not None:
            self.surfaces.show_tab()

    def toggle(self) -> None:
        if self.surfaces is not None:
            self.surfaces.toggle()
        elif self.is_visible():
            self.hide()
        else:
            self.show()

    def _on_hotkey_trigger(self) -> None:
        if self.quitting:
            return
        # If the main window is on screen but buried behind another app, bring it
        # forward instead of hiding it. Always dispatch off _window_proc.
        buried = (
            sys.platform == "win32"
            and bool(self.hwnd)
            and self.is_visible()
            and not self._is_foreground()
        )
        if buried:
            if self.surfaces is not None:
                self.open_full()
            else:
                _wf_attr("threading", threading).Thread(
                    target=self.open_full,
                    name="burnrate-hotkey-action",
                    daemon=True,
                ).start()
            return
        if self.surfaces is not None:
            self.surfaces.toggle()
        else:
            _wf_attr("threading", threading).Thread(
                target=self.toggle,
                name="burnrate-hotkey-action",
                daemon=True,
            ).start()

    def close(self) -> bool:
        """X button / ``close_window``: True when the window was hidden."""
        if self.can_hide_to_tray():
            self.hide_for_close()
            return True
        self.quit()
        return False

    def hide_for_close(self) -> None:
        """Hide because the user closed the window.

        When ``close_to_tab`` is enabled and the floating tab surface is
        available, shrink to the desktop pill so the taskbar icon closes while
        BURNRATE stays visible on the desktop. Otherwise hide to the tray and
        hint once why it lives on.
        """
        if self.bridge.close_to_tab and self.surfaces is not None:
            self.surfaces.show_tab()
            return
        self.hide()
        self._show_tray_hint()

    def apply_taskbar_visibility(self, show_in_taskbar: bool) -> None:
        """Show or hide the full window's Windows taskbar button without
        recreating the WinForms handle (which would abort WebView2).
        """
        if sys.platform != "win32" or not self.hwnd:
            return
        try:
            user32 = _win32_user32()
            gwl_exstyle, tool_window, app_window = -20, 0x00000080, 0x00040000
            style = user32.GetWindowLongW(self.hwnd, gwl_exstyle)
            desired = (
                (style & ~tool_window) | app_window
                if show_in_taskbar
                else (style | tool_window) & ~app_window
            )
            if desired == style:
                return
            was_visible = bool(user32.IsWindowVisible(self.hwnd))
            if was_visible:
                user32.ShowWindow(self.hwnd, 0)  # SW_HIDE so Explorer refreshes taskbar
            user32.SetWindowLongW(self.hwnd, gwl_exstyle, desired)
            # SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED
            user32.SetWindowPos(self.hwnd, 0, 0, 0, 0, 0, 0x0037)
            if was_visible:
                user32.ShowWindow(self.hwnd, 4)  # SW_SHOWNOACTIVATE
        except (OSError, AttributeError):
            LOGGER.debug("Could not update taskbar visibility", exc_info=True)

    def _show_tray_hint(self) -> None:
        if self.bridge.demo or not self._tray_enabled or self.tray is None:
            return
        if self._store.read().get(TRAY_HINT_KEY):
            return
        self._store.update({TRAY_HINT_KEY: True})  # persist first: never repeats
        self.tray.notify(
            "BURNRATE is still running",
            "It keeps tracking in the notification area. Right-click the icon to quit.",
        )

    def quit(self) -> None:
        """Exit cleanly: save, stop workers, remove the tray icon, close."""
        with self._quit_lock:
            if self.quitting:
                return
            self.quitting = True
        _wf_attr("threading", threading).Thread(
            target=self._finish_quit, name="burnrate-quit", daemon=True
        ).start()

    def _finish_quit(self) -> None:
        self.tracker.flush()
        self._stop_workers()
        self._shutdown_surfaces()
        try:
            self.window.destroy()
        except Exception:
            LOGGER.debug("Destroy skipped", exc_info=True)

    def _shutdown_surfaces(self) -> None:
        """Drop queued transitions and destroy the tab (idempotent). Every way of
        closing the full window ends here, so the tab can never be orphaned."""
        if self.surfaces is not None:
            self.surfaces.shutdown()

    def _stop_workers(self) -> None:
        self.tracker.disable()
        if self.surfaces is not None:
            self.surfaces.tab.tracker.flush()
            self.surfaces.tab.tracker.disable()
        self.opacity.stop()
        if self.watcher is not None:
            self.watcher.stop()
        if self.updater is not None:
            self.updater.stop()
        self.bridge._stop_page_worker()

    def shutdown(self) -> None:
        """Idempotent final cleanup, also reached when the window died early."""
        self.quitting = True
        self._stop_workers()
        self._shutdown_surfaces()
        self.glass.dispose()
        if self.hotkey is not None:
            self.hotkey.dispose()
        if self.power_resume is not None:
            self.power_resume.dispose()
        if self.crash_guard is not None:
            self.crash_guard.dispose()
        if self.memory_manager is not None:
            self.memory_manager.dispose()
        if self.tray is not None:
            self.tray.dispose()

    def _on_power_resume(self) -> None:
        """Recover service, sync backoff, UI refresh, and glass state after OS wake."""
        if self.quitting:
            return
        client = getattr(self.bridge, "_client", None)
        if not self.bridge.demo and client is not None:
            service_ok = False
            try:
                client.ensure_service()
            except Exception:
                LOGGER.debug("Post-wake service probe failed", exc_info=True)
                lock = getattr(self.bridge, "_lock", None)
                if lock is not None:
                    with lock:
                        self.bridge._service_ready = False
                else:
                    self.bridge._service_ready = False
            else:
                service_ok = True
                lock = getattr(self.bridge, "_lock", None)
                if lock is not None:
                    with lock:
                        self.bridge._service_ready = True
                else:
                    self.bridge._service_ready = True
            if service_ok:
                request_fn = getattr(client, "request", None)
                if callable(request_fn):
                    try:
                        request_fn("/api/sync/backoff/reset", {})
                    except Exception:
                        LOGGER.debug("Post-wake sync backoff reset skipped", exc_info=True)
        try:
            self._sync_glass_after_system_change()
        except Exception:
            LOGGER.debug("Post-wake glass sync skipped", exc_info=True)
        self.refresh_page()

    def _on_webview_crash(self, kind: str) -> None:
        """Reload main WebView2 HTML and re-apply glass chrome after ProcessFailed."""
        if self.quitting:
            return
        LOGGER.warning("Main WebView2 process failed (%s); reloading UI", kind)
        try:
            html = _wf_attr("load_ui_html", load_ui_html)(
                self.bridge.theme,
                glass=bool(self.bridge.glass_enabled and self.glass_wanted()),
            )
            self.window.load_html(html)
        except Exception:
            LOGGER.debug("Main WebView2 reload failed", exc_info=True)
            return
        if self.crash_guard is not None:
            try:
                self.crash_guard.attach(getattr(self.window, "native", None))
            except Exception:
                LOGGER.debug("Post-crash WebView2 guard re-attach skipped", exc_info=True)
        if self.memory_manager is not None:
            try:
                self.memory_manager.attach(getattr(self.window, "native", None))
            except Exception:
                LOGGER.debug("Post-crash WebView2 memory attach skipped", exc_info=True)
        if self.bridge.glass_enabled:
            try:
                self.set_glass(True)
            except Exception:
                LOGGER.debug("Post-crash glass reapply skipped", exc_info=True)
        self.refresh_page()

    # -- glass -------------------------------------------------------------

    def _current_dark(self) -> bool:
        dark = self.bridge.effective_dark
        return _wf_attr("resolve_dark", resolve_dark)(self.bridge.theme) if dark is None else dark

    def _current_background(self) -> str:
        """The solid form colour for the theme in force right now."""
        return _wf_attr("background_for", background_for)(self._current_dark())

    def glass_wanted(self) -> bool:
        """The preference is on and this PC can show glass right now."""
        return self.bridge.glass_enabled and _wf_attr("native_glass", native_glass).check_support()[0]

    def push_glass(self) -> None:
        """Tell the page what the window really is (no request from it)."""
        self.bridge.call_page("setGlass", self.bridge.glass_state())

    def push_glass_async(self) -> None:
        """``push_glass`` from a thread that must not wait for the glass lock
        (the UI thread, after late work)."""
        _wf_attr("threading", threading).Thread(
            target=self.push_glass, name="burnrate-glass-push", daemon=True
        ).start()

    def set_glass(self, enabled: bool) -> None:
        """Apply or remove glass to match ``enabled``. The controller records
        the outcome; ``bridge.glass_state()`` reads it. Any thread except one the
        UI thread is waiting on."""
        with self.bridge.glass_lock:
            if enabled:
                self.glass.watch(self._on_system_change)
                self._glass_supported = _wf_attr("native_glass", native_glass).check_support()[0]
                if self._glass_supported:
                    # While glass was off nothing kept the title-bar mode (which
                    # sets Acrylic's tint) in step with the app theme.
                    _wf_attr("_set_theme_chrome", _set_theme_chrome)(self.hwnd, self._current_dark())
                    self.glass.apply(self._current_background())
                    if self.glass.failed:
                        LOGGER.warning(
                            "Glass window could not be applied: %s",
                            _wf_attr("native_glass", native_glass).REASON_APPLY_FAILED,
                        )
                    return
            else:
                self.glass.unwatch()
            self.glass.reset_failure()
            # A timed-out apply may still be queued: remove runs after it.
            if self.glass.active or self.glass.pending:
                self.glass.remove(self._current_background())

    def _on_system_change(self) -> None:
        """A Windows setting changed (this runs after pywebview's own handler,
        which has just reset the title-bar mode and backdrop from the system
        theme). The work goes to a worker: the event is raised on a thread the UI
        thread may be waiting on, and the glass lock can be held by a caller
        that waits for the UI thread."""
        _wf_attr("threading", threading).Thread(
            target=self._sync_glass_after_system_change,
            name="burnrate-glass-sync",
            daemon=True,
        ).start()

    def _sync_glass_after_system_change(self) -> None:
        if self.quitting:
            return  # the form may already be disposed
        with self.bridge.glass_lock:
            if self.quitting or not self.bridge.glass_enabled:
                return
            supported = _wf_attr("native_glass", native_glass).check_support()[0]
            changed = supported != self._glass_supported
            self._glass_supported = supported
            if not supported and self.glass.active:
                self.glass.remove(self._current_background())
                changed = True
            elif (
                supported
                and not self.glass.active
                and not self.glass.pending
                and not self.glass.failed
            ):
                _wf_attr("_set_theme_chrome", _set_theme_chrome)(self.hwnd, self._current_dark())
                self.glass.apply(self._current_background())
                changed = True
            elif supported and self.glass.active:
                # Acrylic's tint follows the title-bar mode: use the app's theme.
                self.glass.reassert_backdrop()
                _wf_attr("_set_theme_chrome", _set_theme_chrome)(self.hwnd, self._current_dark())
            if changed:
                self.push_glass()

    # -- page <-> host -----------------------------------------------------

    def refresh_page(self) -> None:
        self.bridge.call_page("refresh")

    def open_settings(self, tab: str | None = None) -> None:
        self.open_full()
        self.bridge.call_page("openSettings", tab)

    def apply_theme(self, dark: bool) -> None:
        """Recolour the frame, hairline border and form background for ``dark``."""
        _wf_attr("_set_theme_chrome", _set_theme_chrome)(self.hwnd, dark)
        native = getattr(self.window, "native", None)
        if native is None:
            return

        def recolour() -> None:
            import System.Drawing  # type: ignore[import-not-found]

            # Glass needs the form black; the theme colour comes back with glass off.
            if self.glass.active:
                return
            native.BackColor = System.Drawing.ColorTranslator.FromHtml(
                _wf_attr("background_for", background_for)(dark)
            )

        _wf_attr("run_on_ui", run_on_ui)(native, recolour)

    # -- pywebview events --------------------------------------------------

    def on_before_show(self) -> None:
        """Runs on the form's UI thread, after construction and before ``Show``."""
        native = self.window.native
        try:
            self.hwnd_box[0] = int(native.Handle.ToInt64())
        except (AttributeError, OSError, RuntimeError):
            return
        # Themed chrome before the first paint, inline on this (UI) thread.
        _wf_attr("_apply_win11_chrome", _apply_win11_chrome)(
            self.window, self._icon_path, _wf_attr("resolve_dark", resolve_dark)(self.bridge.theme)
        )
        if self.bridge.glass_enabled:
            # Before the first paint, so a saved glass window never flashes solid.
            self.set_glass(True)
        if self.bridge.hide_from_taskbar:
            self.apply_taskbar_visibility(False)
        if self._saved_geometry is not None:
            try:
                plan = native_geometry.plan_restore(
                    native_geometry.parse_saved(self._saved_geometry),
                    native_geometry.enum_monitors(),
                    native_geometry.window_dpi(self.hwnd),
                )
                native_geometry.apply_before_show(native, plan)
                self._plan = plan
            except Exception:
                LOGGER.warning("Could not restore the window position", exc_info=True)
        if self._plan is None:
            try:
                native_geometry.apply_default_size(native)
            except Exception:
                LOGGER.debug("Could not set the default window size", exc_info=True)
        if self._tray_enabled:
            self._create_tray(native)
        self._install_form_hooks(native)
        if self.hotkey is not None:
            try:
                self.hotkey.attach(native)
            except Exception:
                LOGGER.debug("Quick-peek hotkey attach skipped", exc_info=True)
        if self.crash_guard is not None:
            try:
                self.crash_guard.attach(native)
            except Exception:
                LOGGER.debug("Main WebView2 crash guard attach skipped", exc_info=True)
        if self.memory_manager is not None:
            try:
                self.memory_manager.attach(native)
            except Exception:
                LOGGER.debug("Main WebView2 memory manager attach skipped", exc_info=True)

    def _create_tray(self, native) -> None:
        tooltip = "BURNRATE" + (" · Sample data" if self.bridge.demo else "")
        tray = _wf_attr("TrayController", TrayController)(
            native,
            self._icon_path,
            on_toggle=self.toggle,
            on_show=self.open_full,
            on_tab=self.show_tab,
            on_refresh=self.refresh_page,
            on_settings=self.open_settings,
            on_quit=self.quit,
            tooltip=tooltip,
        )
        if tray.create():
            LOGGER.info("Notification-area icon created")
            self.tray = tray
            self.bridge._set_tray_available(True)

    def _install_form_hooks(self, native) -> None:
        import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

        # WinForms reports a WM_CLOSE sent by another process (the taskbar's
        # Close window, Task Manager) as TaskManagerClosing, so both count as the
        # user closing the window. Shutdown, app exit and owner closes do not.
        user_closing = (
            WinForms.CloseReason.UserClosing,
            WinForms.CloseReason.TaskManagerClosing,
        )

        def on_closing(_sender, args) -> None:
            # Only a user close (X, Alt+F4, taskbar) may hide to the tray;
            # Windows shutdown and application exit must go through.
            LOGGER.debug(
                "Closing: reason=%s hide=%s", args.CloseReason, self.can_hide_to_tray()
            )
            if args.CloseReason in user_closing and self.can_hide_to_tray():
                args.Cancel = True
                self.hide_for_close()
                return
            self.quitting = True
            self.tracker.flush()  # still visible here: the last rectangle
            self._stop_workers()
            self._shutdown_surfaces()  # the tab goes with the window

        def on_closed(_sender, _args) -> None:
            # On the UI thread, so the icon is removed before the loop exits.
            if self.tray is not None:
                self.tray.dispose()

        native.FormClosing += on_closing
        native.FormClosed += on_closed

    def on_shown(self) -> None:
        self.hwnd_box[0] = _wf_attr("_apply_win11_chrome", _apply_win11_chrome)(
            self.window, self._icon_path, _wf_attr("resolve_dark", resolve_dark)(self.bridge.theme)
        )
        self._settle_geometry()
        if self.bridge.glass_enabled:
            if self.glass_wanted() and not self.glass.active and not self.glass.failed:
                self.set_glass(True)
            # The page was served as glass; tell it what the window really is.
            self.push_glass()
        if self._alerts_enabled and self.tray_ready() and self.watcher is None:
            self.watcher = _wf_attr("QuotaWatcher", QuotaWatcher)(
                self.bridge._fetch_alert_providers,
                self._store,
                self._notify,
                self.tray.set_tooltip,
                alerts_enabled=lambda: self.bridge.low_quota_alerts,
                plan_windows_service_owned=self.bridge._service_owns_plan_alerts,
            )
            self.watcher.start()
        if self._updates_enabled and self.updater is None:
            self.updater = _wf_attr("UpdateChecker", UpdateChecker)(
                status=self.bridge.update_summary,
                check=self.bridge.check_for_update,
                store=self._store,
                push=lambda result: self.bridge.call_page("setUpdate", result),
                notify=self._notify_update,
            )
            self.updater.start()
        if self.power_resume is not None:
            try:
                self.power_resume.start()
            except Exception:
                LOGGER.debug("Power resume watcher start skipped", exc_info=True)
        native = getattr(self.window, "native", None)
        if self.crash_guard is not None and native is not None:
            try:
                self.crash_guard.attach(native)
            except Exception:
                LOGGER.debug("Main WebView2 crash guard attach skipped", exc_info=True)
        if self.memory_manager is not None and native is not None:
            try:
                self.memory_manager.attach(native)
            except Exception:
                LOGGER.debug("Main WebView2 memory manager attach skipped", exc_info=True)

    def _notify_update(self, version: str) -> None:
        if self.tray is not None:
            self.tray.notify(
                f"BURNRATE {version} is available",
                "Open Settings to install it. Nothing installs until you choose to.",
                on_click=lambda: self.open_settings("general"),
            )

    def _notify(self, item: dict) -> None:
        if self.tray is not None:
            self.tray.notify(
                item["title"], item["message"], critical=item["level"] == "critical"
            )

    def _settle_geometry(self) -> None:
        """Re-assert the restored rectangle if WinForms moved or rescaled it
        while first showing (the pre-show placement is the normal path)."""
        plan = self._plan
        if plan is None or sys.platform != "win32" or not self.hwnd:
            return
        current = native_geometry.window_rect(self.hwnd)
        if current is None:
            return
        wanted_position = plan.position or (current.left, current.top)
        if (current.left, current.top, current.width, current.height) != (
            *wanted_position,
            plan.width,
            plan.height,
        ):
            try:
                user32 = _win32_user32()
                user32.SetWindowPos(
                    self.hwnd,
                    0,
                    wanted_position[0],
                    wanted_position[1],
                    plan.width,
                    plan.height,
                    0x0004 | 0x0010,  # SWP_NOZORDER | SWP_NOACTIVATE
                )
            except (OSError, AttributeError):
                LOGGER.debug("Could not settle window geometry", exc_info=True)


def _remove_tree(path: Path, attempts: int = 16, pause: float = 0.25) -> bool:
    """Delete the per-run WebView2 profile. Its helper processes release their
    files a moment after the window closes, so retry briefly before giving up."""
    for attempt in range(attempts):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return True
        if attempt + 1 < attempts:
            _wf_attr("time", time).sleep(pause)
    return False


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = _win32_kernel32()
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            # Error 5 (ACCESS_DENIED) means a live protected process exists.
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def sweep_stale_webview_sessions(
    cache_root: Path | None = None,
    *,
    current_pid: int | None = None,
    is_alive=None,
) -> int:
    """Remove orphaned ``pid-*`` WebView2 profile folders left behind after crashes."""
    root = Path(cache_root) if cache_root is not None else Path(_wf_attr("tempfile", tempfile).gettempdir()) / "burnrate-wv2-sessions"
    if not root.is_dir():
        return 0
    alive_check = is_alive or _wf_attr("_pid_is_alive", _pid_is_alive)
    keep_pid = os.getpid() if current_pid is None else int(current_pid)
    removed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.startswith("pid-"):
            continue
        suffix = entry.name[4:]
        if not suffix.isdigit():
            continue
        pid = int(suffix)
        if pid == keep_pid:
            continue
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
        except OSError:
            continue
        if alive_check(pid):
            continue
        if _wf_attr("_remove_tree", _remove_tree)(entry, attempts=2, pause=0.05):
            removed += 1
    return removed


DESKTOP_LOG_NAME = "desktop.log"
_DESKTOP_LOG_MARK = "_burnrate_desktop_log"


def configure_desktop_logging(logs_dir: Path | None = None) -> Path | None:
    """Write the desktop app's own log (warnings, window transitions) to
    ``desktop.log`` next to the service's ``dashboard.log``, redacted like it.

    pythonw has no console, so without this a failure in the window code
    leaves no trace. Idempotent; returns the log path (``None`` if unwritable).
    """
    import logging.handlers

    from spend_app.config import default_logs_path
    from spend_app.redact import HubUrlRedactingFilter, RedactingFormatter, install_log_redaction

    try:
        directory = Path(logs_dir) if logs_dir is not None else default_logs_path()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / DESKTOP_LOG_NAME
        logger = logging.getLogger("spend_app")
        for handler in list(logger.handlers):
            if getattr(handler, _DESKTOP_LOG_MARK, False):
                logger.removeHandler(handler)
                handler.close()
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=512_000, backupCount=3, encoding="utf-8"
        )
        setattr(handler, _DESKTOP_LOG_MARK, True)
        handler.setFormatter(
            RedactingFormatter("%(asctime)s %(levelname)s %(name)s %(message)s")
        )
        handler.addFilter(HubUrlRedactingFilter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        webview_logger = logging.getLogger("pywebview")
        if not any(getattr(h, _DESKTOP_LOG_MARK, False) for h in webview_logger.handlers):
            webview_handler = logging.handlers.RotatingFileHandler(
                path, maxBytes=512_000, backupCount=3, encoding="utf-8"
            )
            setattr(webview_handler, _DESKTOP_LOG_MARK, True)
            webview_handler.setFormatter(
                RedactingFormatter("%(asctime)s %(levelname)s %(name)s %(message)s")
            )
            webview_handler.addFilter(HubUrlRedactingFilter())
            webview_handler.setLevel(logging.WARNING)
            webview_logger.addHandler(webview_handler)
        install_log_redaction()
        return path
    except OSError:
        return None


def run_webview(
    client: NativeClient | DemoClient,
    *,
    preferences: Path | None = None,
    demo: bool = False,
    smoke_test: bool = False,
) -> int:
    """Run the window. ``preferences`` is the one switch for persistence: demo
    passes ``None`` (nothing saved); a test may pass a temporary file."""
    import webview

    webview.settings["ALLOW_FILE_URLS"] = False

    if not demo and not smoke_test and _wf_attr("_focus_existing_window", _focus_existing_window)("BURNRATE"):
        return 0
    if not demo and not smoke_test:
        _wf_attr("configure_desktop_logging", configure_desktop_logging)()

    bridge_cls = _wf_attr("DesktopBridge", None)
    if bridge_cls is None:
        from spend_app.wealthfront_window import DesktopBridge as bridge_cls
    bridge = bridge_cls(
        client, preferences=preferences, demo=demo, smoke_test=smoke_test
    )
    store = _wf_attr("store_for", store_for)(preferences)
    html = _wf_attr("load_ui_html", load_ui_html)(
        bridge.theme, glass=_wf_attr("glass_for_first_paint", glass_for_first_paint)(bridge)
    )
    title = "BURNRATE" + (" · Sample data" if demo else "")
    window = webview.create_window(
        title,
        html=html,
        js_api=bridge,
        width=native_geometry.DEFAULT_SIZE[0],
        height=native_geometry.DEFAULT_SIZE[1],
        min_size=native_geometry.MIN_SIZE,
        frameless=True,
        easy_drag=False,
        on_top=bridge._topmost,
        hidden=bridge.surface == "tab" and not smoke_test,
        background_color=_wf_attr("background_for", background_for)(
            _wf_attr("resolve_dark", resolve_dark)(bridge.theme)
        ),
    )
    # The tab: a second frameless, always-on-top window, created hidden and
    # shown only by "Shrink to tab" (or a launch that remembers the tab).
    tab_bridge = _wf_attr("TabBridge", TabBridge)(bridge, bridge._tab_model)
    tab_window_obj = webview.create_window(
        _wf_attr("TAB_WINDOW_TITLE", TAB_WINDOW_TITLE),
        html=_wf_attr("load_tab_html", load_tab_html)(bridge.theme),
        js_api=tab_bridge,
        width=272,
        height=TAB_HEIGHT,
        min_size=(120, TAB_HEIGHT),
        resizable=False,
        frameless=True,
        easy_drag=False,
        on_top=True,
        hidden=True,
        # No DWM frame: the tab cuts its own rounded shape with a window region.
        shadow=False,
        background_color=TAB_DARK_BACKGROUND
        if _wf_attr("resolve_dark", resolve_dark)(bridge.theme)
        else TAB_LIGHT_BACKGROUND,
    )

    hwnd_box = [0]
    bridge._attach(window, lambda: hwnd_box[0])
    opacity_ctl = _wf_attr("WindowOpacityController", WindowOpacityController)(bridge, lambda: hwnd_box[0])
    persist = preferences is not None and not smoke_test
    tracker = native_geometry.GeometryTracker(store, lambda: hwnd_box[0])
    if not persist:
        tracker.disable()
    host = _wf_attr("WindowHost", WindowHost)(
        window,
        bridge,
        hwnd_box,
        opacity=opacity_ctl,
        tracker=tracker,
        saved_geometry=store.read().get(native_geometry.PREFERENCE_KEY)
        if persist
        else None,
        tray_enabled=not smoke_test,
        alerts_enabled=not smoke_test and not demo,
        updates_enabled=not smoke_test and not demo,
        store=store,
        icon_path=_wf_attr("_find_icon", _find_icon)(),
    )
    bridge._attach_host(host)
    tab_host = _wf_attr("TabHost", TabHost)(
        tab_window_obj,
        store=store,
        icon_path=_wf_attr("_find_icon", _find_icon)(),
        persist=persist,
    )
    surfaces = _wf_attr("SurfaceController", SurfaceController)(host, tab_host, bridge, store)
    # The tab fades with the same Auto-fade rules as the full window, driven by the
    # one controller: it is "hovered" while the cursor is over the strip or its
    # card, and stays opaque while a card is open or the keyboard focus is in it.
    fade_target = opacity_ctl.add_target(
        _wf_attr("FadeTarget", FadeTarget)(
            lambda: tab_host.hwnd,
            hit_test=tab_host.contains_screen_point,
            hold=tab_host.holds_opaque,
            leave_delay=TAB_FADE_DELAY,
            follows_ui_busy=False,
        )
    )
    tab_host.on_shown = lambda: opacity_ctl.wake(2.5, fade_target)
    host.surfaces = surfaces
    bridge._attach_surfaces(surfaces)
    tab_bridge._attach_controller(surfaces)
    saved_tab = store.read().get(TAB_PREFERENCE_KEY) if persist else None

    def push_tab() -> None:
        payload = tab_bridge._build_payload()
        tab_host.set_base(payload["layout"]["width"], revision=payload["revision"])
        tab_host.push(payload)

    bridge._tab_model.subscribe(push_tab)
    tab_host.on_reflow = push_tab  # a new monitor or DPI means a new width budget
    # A second launch asks this process (not the raw windows) to open the full one.
    def on_second_launch() -> None:
        LOGGER.info("A second launch asked this process to open the full window")
        surfaces.show_full()

    activation = _wf_attr("ActivationListener", ActivationListener)(on_second_launch)
    if not demo and not smoke_test:
        activation.start()
    result = [0]

    def on_shown():
        host.on_shown()
        if not smoke_test:
            opacity_ctl.start()
            # Off the event thread: showing the tab waits for its own page.
            _wf_attr("threading", threading).Thread(
                target=surfaces.restore_on_launch, name="burnrate-surface", daemon=True
            ).start()

    def on_tab_before_show():
        tab_host.on_before_show(
            on_close_request=surfaces.close_tab, dark=_wf_attr("resolve_dark", resolve_dark)(bridge.theme)
        )
        tab_host.restore_position(saved_tab)

    def on_tab_moved(*_position):
        tab_host.tracker.notify_changed()
        tab_host.check_budget()
        tab_host.note_moved()

    def on_moved(*_position):
        tracker.notify_changed()

    def on_resized(*_size):
        tracker.notify_changed()

    def on_closed():
        opacity_ctl.stop()

    def on_loaded():
        if not hwnd_box[0]:
            hwnd_box[0] = _wf_attr("_apply_win11_chrome", _apply_win11_chrome)(
                window, _wf_attr("_find_icon", _find_icon)(), _wf_attr("resolve_dark", resolve_dark)(bridge.theme)
            )
        if not smoke_test:
            opacity_ctl.start()
            return

        def verify():
            deadline = _wf_attr("time", time).monotonic() + 8.0
            ok = False
            while _wf_attr("time", time).monotonic() < deadline:
                try:
                    count = window.evaluate_js(
                        "document.querySelectorAll('#providerList .provider-item').length"
                    )
                    hero = window.evaluate_js(
                        "document.getElementById('heroValue')?.textContent || ''"
                    )
                    font_ok = window.evaluate_js(
                        "document.fonts.check('700 30px \"Inter\"')"
                    )
                    if (
                        isinstance(count, int)
                        and count >= 8
                        and hero.startswith("$")
                        and font_ok
                    ):
                        ok = True
                        break
                except (OSError, AttributeError, RuntimeError) as exc:
                    LOGGER.debug("Optional UI call skipped: %s", exc)
                _wf_attr("time", time).sleep(0.15)
            if ok:
                try:
                    # The second window must exist and have loaded its page.
                    ok = len(webview.windows) == 2 and bool(
                        tab_window_obj.evaluate_js("!!document.getElementById('tab')")
                    )
                except (OSError, AttributeError, RuntimeError, ValueError):
                    ok = False
            if ok:
                try:
                    window.resize(*native_geometry.MIN_SIZE)
                    _wf_attr("time", time).sleep(0.15)
                    count_after = window.evaluate_js(
                        "document.querySelectorAll('#providerList .provider-item').length"
                    )
                    ok = isinstance(count_after, int) and count_after >= 8
                except (OSError, AttributeError, RuntimeError, ValueError):
                    ok = False
            result[0] = 0 if ok else 1
            host.quitting = True  # a direct destroy must never be cancelled
            tab_host.destroy()
            window.destroy()

        _wf_attr("threading", threading).Thread(target=verify, daemon=True).start()

    window.events.before_show += host.on_before_show
    tab_window_obj.events.before_show += on_tab_before_show
    tab_window_obj.events.moved += on_tab_moved
    window.events.shown += on_shown
    window.events.loaded += on_loaded
    window.events.closed += on_closed
    window.events.moved += on_moved
    window.events.resized += on_resized

    cache_root = Path(_wf_attr("tempfile", tempfile).gettempdir()) / "burnrate-wv2-sessions"
    cache_root.mkdir(parents=True, exist_ok=True)
    _wf_attr("sweep_stale_webview_sessions", sweep_stale_webview_sessions)(cache_root)
    if not demo and not smoke_test:
        try:
            from spend_app.config import default_app_dir
            from spend_app.native_update import Updater

            Updater.cleanup_stale_wheel_jobs(default_app_dir() / "updates")
        except Exception:
            pass
    storage_dir = cache_root / f"pid-{os.getpid()}"
    storage_dir.mkdir(parents=True, exist_ok=True)

    gui_backend = "edgechromium" if sys.platform == "win32" else None
    if sys.platform == "win32":
        native_memory.configure_webview2_browser_args()
    try:
        webview.start(
            gui=gui_backend,
            private_mode=False,
            storage_path=str(storage_dir),
        )
    finally:
        activation.stop()
        host.shutdown()
        _wf_attr("_remove_tree", _remove_tree)(storage_dir)
    return result[0]
