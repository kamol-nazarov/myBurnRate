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

DWMWA_SYSTEMBACKDROP_TYPE = 38
DWMSBT_ACRYLIC = 3
WM_NCACTIVATE = 0x0086
WM_NCDESTROY = 0x0082
SUBCLASS_ID = 0x42524E47  # "BRNG"
#: Frame margins pywebview sets for a shadowed frameless window.
SHADOW_MARGIN = 1
#: How long a caller off the UI thread waits for the UI thread to finish.
UI_TIMEOUT = 5.0


def state_dict(enabled: bool, supported: bool, active: bool, reason: str = "") -> dict:
    """The glass state object shared by Python and the page."""
    return {
        "enabled": bool(enabled),
        "supported": bool(supported),
        "active": bool(active),
        "reason": reason,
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
    """Everything native for glass on one window.

    ``apply`` and ``remove`` do their work on the form's UI thread and wait for
    it (bounded), so they may be called from any thread. ``active`` is True from
    the moment ``apply`` succeeds until ``remove`` or ``dispose``.
    """

    def __init__(self, window, hwnd_getter: Callable[[], int]) -> None:
        self._window = window
        self._hwnd_getter = hwnd_getter
        self._lock = threading.Lock()
        self._active = False
        self._api: _Win32 | None = None
        self._callback = None  # the subclass procedure must outlive the window
        self._subclassed_hwnd = 0
        self._saved_backdrop: int | None = None
        self._saved_background = None
        self._pref_handler = None

    @property
    def active(self) -> bool:
        return self._active

    # -- public ------------------------------------------------------------

    def apply(self, fallback_background: str, hwnd: int | None = None) -> bool:
        """Turn glass on (idempotent: a repeat call re-asserts it). True on success.

        On failure the window is put back to ``fallback_background`` (``#RRGGBB``),
        so a half-applied glass never stays on screen.
        """

        def work(handle: int) -> bool:
            try:
                return self._apply(handle)
            except Exception:
                LOGGER.warning("Glass could not be applied", exc_info=True)
                self._remove(handle, fallback_background)
                return False

        return self._on_ui(work, hwnd)

    def remove(self, background: str, hwnd: int | None = None) -> bool:
        """Turn glass off and give the form ``background`` (a ``#RRGGBB`` colour)."""
        return self._on_ui(lambda handle: self._remove(handle, background), hwnd)

    def dispose(self) -> None:
        """Drop the hook and the event handler. Safe when the window is gone."""
        try:
            self._on_ui(lambda handle: self._unhook(handle), None, timeout=2.0)
        except Exception:
            LOGGER.debug("Glass dispose skipped", exc_info=True)
        self._active = False

    # -- thread plumbing ---------------------------------------------------

    def _on_ui(
        self, work: Callable[[int], bool], hwnd: int | None, timeout: float = UI_TIMEOUT
    ) -> bool:
        if sys.platform != "win32":
            return False
        handle = int(hwnd or self._hwnd_getter() or 0)
        if not handle:
            return False
        native = getattr(self._window, "native", None)
        outcome: list[bool] = [False]
        done = threading.Event()

        def run() -> None:
            try:
                with self._lock:
                    outcome[0] = bool(work(handle))
            except Exception:
                LOGGER.warning("Glass change failed", exc_info=True)
                outcome[0] = False
            finally:
                done.set()

        run_on_ui(native, run)
        if not done.wait(timeout):
            LOGGER.warning("Glass change timed out waiting for the UI thread")
            return False
        return outcome[0]

    # -- on the UI thread --------------------------------------------------

    def _win32(self) -> _Win32:
        if self._api is None:
            self._api = _Win32()
        return self._api

    def _apply(self, hwnd: int) -> bool:
        api = self._win32()
        native = self._window.native
        import System.Drawing  # type: ignore[import-not-found]

        webview = getattr(native, "webview", None)
        if webview is not None and not self._active:
            self._saved_background = webview.DefaultBackgroundColor
        if self._saved_backdrop is None:
            self._saved_backdrop = api.get_dword(hwnd, DWMWA_SYSTEMBACKDROP_TYPE)
        if webview is not None:
            webview.DefaultBackgroundColor = System.Drawing.Color.Transparent
        native.BackColor = System.Drawing.Color.Black
        if api.extend_frame(hwnd, -1) != 0:
            raise OSError("DwmExtendFrameIntoClientArea failed")
        if api.set_dword(hwnd, DWMWA_SYSTEMBACKDROP_TYPE, DWMSBT_ACRYLIC) != 0:
            raise OSError("DwmSetWindowAttribute(system backdrop) failed")
        self._hook(hwnd)
        self._watch_system_changes()
        self._active = True
        LOGGER.info("Glass window applied")
        return True

    def _remove(self, hwnd: int, background: str) -> bool:
        api = self._win32()
        native = self._window.native
        import System.Drawing  # type: ignore[import-not-found]

        self._unhook(hwnd)
        api.set_dword(
            hwnd,
            DWMWA_SYSTEMBACKDROP_TYPE,
            self._saved_backdrop if self._saved_backdrop is not None else 0,
        )
        api.extend_frame(hwnd, SHADOW_MARGIN)
        native.BackColor = System.Drawing.ColorTranslator.FromHtml(background)
        webview = getattr(native, "webview", None)
        if webview is not None and self._saved_background is not None:
            webview.DefaultBackgroundColor = self._saved_background
        self._saved_background = None
        self._saved_backdrop = None
        # Let DWM re-read the frame: SWP_NOMOVE | NOSIZE | NOZORDER | NOACTIVATE | FRAMECHANGED
        api.user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0037)
        try:
            native.Invalidate(True)
        except Exception:
            LOGGER.debug("Glass invalidate skipped", exc_info=True)
        if self._active:
            LOGGER.info("Glass window removed")
        self._active = False
        return True

    def _hook(self, hwnd: int) -> None:
        """Answer "inactive" frame notifications as "active" (see module doc)."""
        api = self._win32()
        if self._subclassed_hwnd == hwnd and self._callback is not None:
            self._send_frame_state(hwnd, True)
            return
        self._unhook(hwnd)

        def procedure(window, message, wparam, lparam, _subclass_id, _data):
            try:
                if message == WM_NCACTIVATE and (wparam & 0xFFFFFFFF) == 0:
                    wparam = 1
                elif message == WM_NCDESTROY:
                    api.comctl32.RemoveWindowSubclass(
                        window, self._callback, SUBCLASS_ID
                    )
                    self._subclassed_hwnd = 0
            except Exception:  # always fall through to the original procedure
                LOGGER.debug("Glass window procedure error", exc_info=True)
            return api.comctl32.DefSubclassProc(window, message, wparam, lparam)

        self._callback = api.SubclassProc(procedure)
        if not api.comctl32.SetWindowSubclass(hwnd, self._callback, SUBCLASS_ID, 0):
            self._callback = None
            raise OSError("SetWindowSubclass failed")
        self._subclassed_hwnd = hwnd
        self._send_frame_state(hwnd, True)

    def _unhook(self, hwnd: int) -> None:
        api = self._api
        self._stop_watching()
        if api is None or not self._subclassed_hwnd or self._callback is None:
            return
        target = self._subclassed_hwnd
        self._subclassed_hwnd = 0
        try:
            api.comctl32.RemoveWindowSubclass(target, self._callback, SUBCLASS_ID)
        except Exception:
            LOGGER.debug("Glass unhook skipped", exc_info=True)
            return
        self._send_frame_state(target, api.is_foreground(target))

    def _send_frame_state(self, hwnd: int, active: bool) -> None:
        api = self._win32()
        api.user32.SendMessageW(hwnd, WM_NCACTIVATE, 1 if active else 0, 0)

    def _watch_system_changes(self) -> None:
        """pywebview re-sets the backdrop to Mica or none on every system
        preference change; set ours again right after it."""
        if self._pref_handler is not None:
            return
        try:
            from Microsoft.Win32 import SystemEvents  # type: ignore[import-not-found]

            def on_change(_sender, _args) -> None:
                if self._active and self._subclassed_hwnd and self._api is not None:
                    self._api.set_dword(
                        self._subclassed_hwnd,
                        DWMWA_SYSTEMBACKDROP_TYPE,
                        DWMSBT_ACRYLIC,
                    )

            self._pref_handler = on_change
            SystemEvents.UserPreferenceChanged += on_change
        except Exception:
            self._pref_handler = None
            LOGGER.debug("Glass could not watch system changes", exc_info=True)

    def _stop_watching(self) -> None:
        handler, self._pref_handler = self._pref_handler, None
        if handler is None:
            return
        try:
            from Microsoft.Win32 import SystemEvents  # type: ignore[import-not-found]

            SystemEvents.UserPreferenceChanged -= handler
        except Exception:
            LOGGER.debug("Glass could not stop watching system changes", exc_info=True)
