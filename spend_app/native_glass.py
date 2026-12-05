"""Optional glass look for the main window: real Windows Acrylic blur.

The page paints a translucent tint; Windows supplies the blur behind it. Turning
it on takes four steps, all measured on a copy of this window:

1. The WebView2 control and the form stop painting an opaque background
   (``DefaultBackgroundColor`` transparent, ``BackColor`` black).
2. The DWM frame is extended over the whole client area.
3. The system backdrop is set to Acrylic (``DWMWA_SYSTEMBACKDROP_TYPE`` = 3).
4. A window subclass keeps the frame "active", because DWM turns the blur flat
   grey the moment a window loses the focus.

Turning it off undoes each step. Do not use ``transparent=True`` on the pywebview
window and do not use ``SetWindowCompositionAttribute``: neither works on this
stack. Library handles here are private ``WinDLL`` objects on purpose: setting
``argtypes`` on the shared ``ctypes.windll.dwmapi`` breaks pywebview's own
shadow call.
"""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable

from spend_app.native_tray import run_on_ui

LOGGER = logging.getLogger(__name__)

#: The first Windows 11 build with the Acrylic system backdrop (22H2).
MIN_BUILD = 22621
PERSONALIZE_KEY = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"

REASON_NOT_WINDOWS = "not-windows"
REASON_TOO_OLD = "windows-too-old"
REASON_TRANSPARENCY_OFF = "transparency-off"
REASON_APPLY_FAILED = "apply-failed"
#: Enabled and supported, but the change is still queued on the UI thread.
REASON_PENDING = "pending"

DWMWA_SYSTEMBACKDROP_TYPE = 38
DWMSBT_ACRYLIC = 3
WM_NCACTIVATE = 0x0086
WM_NCDESTROY = 0x0082
SUBCLASS_ID = 0x42524E47  # "BRNG"
#: Frame margins pywebview sets for a shadowed frameless window.
SHADOW_MARGIN = 1
#: How long a caller off the UI thread waits for the UI thread to finish.
UI_TIMEOUT = 5.0


def state_dict(
    enabled: bool,
    supported: bool,
    active: bool,
    reason: str = "",
    rev: int = 0,
) -> dict:
    """The glass state object shared by Python and the page. ``rev`` only grows
    for the life of the process, so the page can drop an older state that
    arrives after a newer one."""
    return {
        "enabled": bool(enabled),
        "supported": bool(supported),
        "active": bool(active),
        "reason": reason,
        "rev": int(rev),
    }


def _windows_build() -> int:
    return int(sys.getwindowsversion().build)  # type: ignore[attr-defined]


def _transparency_enabled() -> bool:
    """Windows' "Transparency effects" switch. A missing value counts as on."""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PERSONALIZE_KEY) as key:
            return winreg.QueryValueEx(key, "EnableTransparency")[0] != 0
    except OSError:
        return True


def check_support(
    *,
    platform: str | None = None,
    build: int | None = None,
    transparency: bool | None = None,
) -> tuple[bool, str]:
    """``(supported, reason)``; ``reason`` is empty when supported.

    The keyword arguments replace the real platform, Windows build and the
    transparency-effects switch, so tests never touch the registry.
    """
    if (platform if platform is not None else sys.platform) != "win32":
        return False, REASON_NOT_WINDOWS
    try:
        current = build if build is not None else _windows_build()
    except (AttributeError, OSError, ValueError):
        return False, REASON_TOO_OLD
    if current < MIN_BUILD:
        return False, REASON_TOO_OLD
    try:
        on = transparency if transparency is not None else _transparency_enabled()
    except ImportError:
        on = True
    if not on:
        return False, REASON_TRANSPARENCY_OFF
    return True, ""


class _Win32:
    """The few user32/dwmapi/comctl32 calls glass needs, on private handles."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self.ctypes = ctypes
        self.wintypes = wintypes
        self.user32 = ctypes.WinDLL("user32")
        self.dwmapi = ctypes.WinDLL("dwmapi")
        self.comctl32 = ctypes.WinDLL("comctl32")

        class Margins(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_int),
                ("right", ctypes.c_int),
                ("top", ctypes.c_int),
                ("bottom", ctypes.c_int),
            ]

        self.Margins = Margins
        self.SubclassProc = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t,
            wintypes.HWND,
            ctypes.c_uint,
            wintypes.WPARAM,
            wintypes.LPARAM,
            ctypes.c_size_t,
            ctypes.c_size_t,
        )
        dwm = self.dwmapi
        dwm.DwmSetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        dwm.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwm.DwmGetWindowAttribute.restype = ctypes.c_long
        dwm.DwmExtendFrameIntoClientArea.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(Margins),
        ]
        dwm.DwmExtendFrameIntoClientArea.restype = ctypes.c_long
        self.user32.SendMessageW.argtypes = [
            wintypes.HWND,
            ctypes.c_uint,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        self.user32.SendMessageW.restype = ctypes.c_ssize_t
        self.user32.GetForegroundWindow.restype = ctypes.c_void_p
        self.user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        self.user32.SetWindowPos.restype = wintypes.BOOL
        cc = self.comctl32
        cc.SetWindowSubclass.argtypes = [
            wintypes.HWND,
            self.SubclassProc,
            ctypes.c_size_t,
            ctypes.c_size_t,
        ]
        cc.SetWindowSubclass.restype = wintypes.BOOL
        cc.RemoveWindowSubclass.argtypes = [
            wintypes.HWND,
            self.SubclassProc,
            ctypes.c_size_t,
        ]
        cc.RemoveWindowSubclass.restype = wintypes.BOOL
        cc.DefSubclassProc.argtypes = [
            wintypes.HWND,
            ctypes.c_uint,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        cc.DefSubclassProc.restype = ctypes.c_ssize_t

    def set_dword(self, hwnd: int, attribute: int, value: int) -> int:
        number = self.ctypes.c_int(value)
        return int(
            self.dwmapi.DwmSetWindowAttribute(
                hwnd, attribute, self.ctypes.byref(number), self.ctypes.sizeof(number)
            )
        )

    def get_dword(self, hwnd: int, attribute: int) -> int | None:
        number = self.ctypes.c_int(0)
        result = self.dwmapi.DwmGetWindowAttribute(
            hwnd, attribute, self.ctypes.byref(number), self.ctypes.sizeof(number)
        )
        return int(number.value) if result == 0 else None

    def extend_frame(self, hwnd: int, margin: int) -> int:
        margins = self.Margins(margin, margin, margin, margin)
        return int(
            self.dwmapi.DwmExtendFrameIntoClientArea(hwnd, self.ctypes.byref(margins))
        )

    def is_foreground(self, hwnd: int) -> bool:
        return int(self.user32.GetForegroundWindow() or 0) == int(hwnd)


class GlassController:
    """Everything native for glass on one window, and the one record of whether
    glass is on it (``active``) or the last attempt failed (``failed``).

    ``apply`` and ``remove`` do their work on the form's UI thread and wait for
    it (bounded), so they may be called from any thread. The work records its
    own outcome, so a caller that stopped waiting is never left guessing:
    ``on_late_change`` is called from the UI thread when work finishes after its
    caller gave up.

    ``native_backdrop`` returns the backdrop value pywebview would set for the
    current system theme; "off" puts that back. ``api_factory`` is the Win32
    wrapper (replaced in tests).
    """

    def __init__(
        self,
        window,
        hwnd_getter: Callable[[], int],
        *,
        native_backdrop: Callable[[], int] | None = None,
        on_late_change: Callable[[], None] | None = None,
        api_factory: Callable[[], _Win32] | None = None,
    ) -> None:
        self._window = window
        self._hwnd_getter = hwnd_getter
        self._native_backdrop = native_backdrop or (lambda: 0)
        self._on_late_change = on_late_change
        self._api_factory = api_factory or _Win32
        self._lock = threading.RLock()
        self._active = False
        self._failed = False
        self._api: _Win32 | None = None
        # One thunk for the life of the controller: Windows may still be
        # executing it while we remove it (the "off" work arrives as a posted
        # message on the very window we subclass), so it is never freed.
        self._thunk = None
        self._subclassed_hwnd = 0
        self._pending = 0
        self._pending_lock = threading.Lock()
        self._disposed = False
        self._saved_background = None
        self._pref_handler = None

    @property
    def active(self) -> bool:
        return self._active

    @property
    def failed(self) -> bool:
        """The last attempt to apply glass failed (and nothing succeeded since)."""
        return self._failed

    @property
    def pending(self) -> bool:
        """An apply or remove timed out and is still queued on the UI thread."""
        return self._pending > 0

    def reset_failure(self) -> None:
        self._failed = False

    # -- public ------------------------------------------------------------

    def apply(self, fallback_background: str, hwnd: int | None = None) -> bool | None:
        """Turn glass on (idempotent: a repeat call re-asserts it).

        True on success, False on failure, None when the UI thread did not answer
        in time (the work still runs and ``on_late_change`` follows). On failure the
        window is put back to ``fallback_background`` (``#RRGGBB``).
        """

        def work(handle: int) -> bool:
            try:
                self._apply(handle)
            except Exception:
                LOGGER.warning("Glass could not be applied", exc_info=True)
                self._failed = True
                self._remove(handle, fallback_background)
                return False
            self._failed = False
            return True

        return self._on_ui(work, hwnd)

    def remove(self, background: str, hwnd: int | None = None) -> bool | None:
        """Turn glass off and give the form ``background`` (a ``#RRGGBB`` colour).

        Every step is tried even if one fails. ``active`` only becomes False when
        all of them worked, so a half-removed glass is reported as it is.
        """

        def work(handle: int) -> bool:
            self._failed = False
            return self._remove(handle, background)

        return self._on_ui(work, hwnd)

    def reassert_backdrop(self) -> bool:
        """Set Acrylic again (pywebview resets it on system changes). Any thread."""
        if not self._active or not self._subclassed_hwnd or self._api is None:
            return False
        return (
            self._api.set_dword(
                self._subclassed_hwnd, DWMWA_SYSTEMBACKDROP_TYPE, DWMSBT_ACRYLIC
            )
            == 0
        )

    def watch(self, callback: Callable[[], None]) -> None:
        """Call ``callback`` after pywebview's own handler on every Windows
        preference change (theme, transparency effects, ...). Idempotent."""
        if self._pref_handler is not None:
            return
        try:
            from Microsoft.Win32 import SystemEvents  # type: ignore[import-not-found]

            def handler(_sender, _args) -> None:
                try:
                    callback()
                except Exception:
                    LOGGER.warning("Glass system-change handler failed", exc_info=True)

            self._pref_handler = handler
            SystemEvents.UserPreferenceChanged += handler
        except Exception:
            self._pref_handler = None
            LOGGER.debug("Glass could not watch system changes", exc_info=True)

    def unwatch(self) -> None:
        handler, self._pref_handler = self._pref_handler, None
        if handler is None:
            return
        try:
            from Microsoft.Win32 import SystemEvents  # type: ignore[import-not-found]

            SystemEvents.UserPreferenceChanged -= handler
        except Exception:
            LOGGER.debug("Glass could not stop watching system changes", exc_info=True)

    def dispose(self) -> None:
        """Drop the event handler and the window hook. Safe when the window is gone."""
        with self._pending_lock:
            self._disposed = True
        self.unwatch()
        unhook_result: bool | None = False
        try:
            unhook_result = self._on_ui(self._unhook, None, timeout=2.0)
        except Exception:
            LOGGER.debug("Glass dispose skipped", exc_info=True)
        if unhook_result is False:
            self._subclassed_hwnd = 0
        self._active = False
        # Queued work that will never run (the form is going away) must not
        # leave the controller "pending" for ever.
        with self._pending_lock:
            self._pending = 0

    # -- thread plumbing ---------------------------------------------------

    def _on_ui(
        self,
        work: Callable[[int], bool | None],
        hwnd: int | None,
        timeout: float = UI_TIMEOUT,
    ) -> bool | None:
        if sys.platform != "win32":
            return False
        handle = int(hwnd or self._hwnd_getter() or 0)
        if not handle:
            return False
        native = getattr(self._window, "native", None)
        gate = threading.Lock()
        state = {"finished": False, "abandoned": False, "ok": False}
        done = threading.Event()

        def run() -> None:
            ok = False
            try:
                with self._lock:
                    ok = bool(work(handle))
            except Exception:
                LOGGER.warning("Glass change failed", exc_info=True)
            with gate:
                state["ok"] = ok
                state["finished"] = True
                late = state["abandoned"]
            done.set()
            disposed = False
            if late:
                with self._pending_lock:
                    self._pending = max(0, self._pending - 1)
                    disposed = self._disposed
            if late and not disposed and self._on_late_change is not None:
                try:
                    self._on_late_change()
                except Exception:
                    LOGGER.debug("Glass late-change callback failed", exc_info=True)

        try:
            scheduled = run_on_ui(native, run)
        except Exception:
            LOGGER.debug("Glass UI dispatch failed", exc_info=True)
            return False
        if scheduled is False:
            return False
        if not done.wait(timeout):
            with gate:
                if not state["finished"]:
                    state["abandoned"] = True
                    with self._pending_lock:
                        self._pending += 1
                    LOGGER.warning("Glass change is waiting on the UI thread")
                    return None
        return state["ok"]

    # -- on the UI thread --------------------------------------------------

    def _win32(self) -> _Win32:
        if self._api is None:
            self._api = self._api_factory()
        return self._api

    def _apply(self, hwnd: int) -> None:
        api = self._win32()
        native = self._window.native
        import System.Drawing  # type: ignore[import-not-found]

        webview = getattr(native, "webview", None)
        if webview is not None and not self._active:
            self._saved_background = webview.DefaultBackgroundColor
        if webview is not None:
            webview.DefaultBackgroundColor = System.Drawing.Color.Transparent
        native.BackColor = System.Drawing.Color.Black
        if api.extend_frame(hwnd, -1) != 0:
            raise OSError("DwmExtendFrameIntoClientArea failed")
        if api.set_dword(hwnd, DWMWA_SYSTEMBACKDROP_TYPE, DWMSBT_ACRYLIC) != 0:
            raise OSError("DwmSetWindowAttribute(system backdrop) failed")
        self._hook(hwnd)
        self._active = True
        LOGGER.info("Glass window applied")

    def _remove(self, hwnd: int, background: str) -> bool:
        api = self._win32()
        native = self._window.native
        failures: list[str] = []

        def step(name: str, action: Callable[[], object]) -> None:
            try:
                action()
            except Exception:
                failures.append(name)
                LOGGER.warning("Glass removal step failed: %s", name, exc_info=True)

        def dwm(name: str, result: int) -> None:
            if result != 0:
                raise OSError(f"{name} returned {result:#x}")

        def restore_colours() -> None:
            import System.Drawing  # type: ignore[import-not-found]

            native.BackColor = System.Drawing.ColorTranslator.FromHtml(background)
            webview = getattr(native, "webview", None)
            if webview is not None and self._saved_background is not None:
                webview.DefaultBackgroundColor = self._saved_background

        step("unhook", lambda: self._unhook(hwnd))
        step(
            "backdrop",
            lambda: dwm(
                "backdrop",
                api.set_dword(
                    hwnd, DWMWA_SYSTEMBACKDROP_TYPE, int(self._native_backdrop())
                ),
            ),
        )
        step("frame", lambda: dwm("frame", api.extend_frame(hwnd, SHADOW_MARGIN)))
        step("colours", restore_colours)
        try:
            # Let DWM re-read the frame: SWP_NOMOVE | NOSIZE | NOZORDER | NOACTIVATE | FRAMECHANGED.
            # Cosmetic: a form that is going away may refuse it.
            api.user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0037)
            native.Invalidate(True)
        except Exception:
            LOGGER.debug("Glass repaint skipped", exc_info=True)
        if failures:
            return False
        self._saved_background = None
        if self._active:
            LOGGER.info("Glass window removed")
        self._active = False
        return True

    def _hook(self, hwnd: int) -> None:
        """Answer "inactive" frame notifications as "active" (see module doc)."""
        api = self._win32()
        if self._subclassed_hwnd == hwnd:
            self._send_frame_state(hwnd, True)
            return
        self._unhook(hwnd)
        if self._thunk is None:
            self._thunk = api.SubclassProc(self._frame_procedure)
        if not api.comctl32.SetWindowSubclass(hwnd, self._thunk, SUBCLASS_ID, 0):
            raise OSError("SetWindowSubclass failed")
        self._subclassed_hwnd = hwnd
        self._send_frame_state(hwnd, True)

    def _frame_procedure(
        self, window, message, wparam, lparam, _subclass_id, _data
    ) -> int:
        """The window subclass: WM_NCACTIVATE(FALSE) becomes TRUE, everything else
        passes through, and no error ever stops the message reaching Windows."""
        api = self._api
        try:
            if message == WM_NCACTIVATE and (wparam & 0xFFFFFFFF) == 0:
                wparam = 1
            elif message == WM_NCDESTROY and self._subclassed_hwnd:
                api.comctl32.RemoveWindowSubclass(window, self._thunk, SUBCLASS_ID)
                self._subclassed_hwnd = 0
        except Exception:  # always fall through to the original procedure
            LOGGER.debug("Glass window procedure error", exc_info=True)
        return api.comctl32.DefSubclassProc(window, message, wparam, lparam)

    def _unhook(self, hwnd: int) -> None:
        api = self._api
        if api is None or not self._subclassed_hwnd or self._thunk is None:
            return
        target = self._subclassed_hwnd
        self._subclassed_hwnd = 0
        try:
            removed = bool(
                api.comctl32.RemoveWindowSubclass(target, self._thunk, SUBCLASS_ID)
            )
        except Exception:
            removed = False
            LOGGER.debug("Glass unhook failed", exc_info=True)
        if not removed:
            return  # the shared thunk stays alive either way
        self._send_frame_state(target, api.is_foreground(target))

    def _send_frame_state(self, hwnd: int, active: bool) -> None:
        api = self._win32()
        api.user32.SendMessageW(hwnd, WM_NCACTIVATE, 1 if active else 0, 0)
