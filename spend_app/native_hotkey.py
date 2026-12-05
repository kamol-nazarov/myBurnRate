"""Optional global Quick-Peek hotkey for the native Windows desktop window.

Modeled on ``spend_app.native_glass``'s Win32 seam: private ``ctypes.WinDLL``
handles (never mutating global ``ctypes.windll.*``), a single ``WINFUNCTYPE``
subclass thunk kept alive for the controller's lifetime, and UI-thread dispatch
for ``RegisterHotKey`` / ``UnregisterHotKey`` / ``SetWindowSubclass``.
"""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable

from spend_app.native_prefs import PreferenceStore
from spend_app.native_tray import run_on_ui

LOGGER = logging.getLogger(__name__)

PREF_KEY = "quickPeekHotkey"
DEFAULT_SHORTCUT = "off"

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

VK_B = 0x42
WM_HOTKEY = 0x0312
WM_NCDESTROY = 0x0082
ERROR_HOTKEY_ALREADY_REGISTERED = 1409

HOTKEY_ID = 0x4252
SUBCLASS_ID = 0x42524E48  # "BRNH" (distinct from native_glass.SUBCLASS_ID = "BRNG")
UI_TIMEOUT = 5.0

CONFLICT_ERROR = "Shortcut is already used by another app."

PRESETS: tuple[dict[str, str], ...] = (
    {"id": "off", "label": "Disabled"},
    {"id": "ctrl+alt+b", "label": "Ctrl+Alt+B"},
    {"id": "ctrl+shift+b", "label": "Ctrl+Shift+B"},
    {"id": "win+alt+b", "label": "Win+Alt+B"},
)

_PRESET_SPECS: dict[str, tuple[int, int] | None] = {
    "off": None,
    "ctrl+alt+b": (MOD_CONTROL | MOD_ALT, VK_B),
    "ctrl+shift+b": (MOD_CONTROL | MOD_SHIFT, VK_B),
    "win+alt+b": (MOD_WIN | MOD_ALT, VK_B),
}


def presets_list() -> list[dict[str, str]]:
    """Fresh copy of the allowlisted quick-peek shortcut presets."""
    return [dict(item) for item in PRESETS]


def normalize_shortcut(value: object) -> str:
    """Normalize a preset id against the allowlist (unknown values become ``"off"``)."""
    if not isinstance(value, str):
        return DEFAULT_SHORTCUT
    parts = [part.strip().lower() for part in value.strip().split("+") if part.strip()]
    candidate = "+".join(parts)
    return candidate if candidate in _PRESET_SPECS else DEFAULT_SHORTCUT


def _extract_hwnd(native: object) -> int:
    if native is None or isinstance(native, bool):
        return 0
    if isinstance(native, int):
        return int(native)
    try:
        handle = getattr(native, "Handle", None)
        if handle is not None:
            if hasattr(handle, "ToInt64"):
                return int(handle.ToInt64())
            if isinstance(handle, int) and not isinstance(handle, bool):
                return int(handle)
        raw = getattr(native, "hwnd", 0)
        return int(raw or 0)
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return 0


class _Win32:
    """Private user32/comctl32 handles for RegisterHotKey and window subclassing."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("Global hotkeys are only supported on Windows.")
        import ctypes
        from ctypes import wintypes

        self.ctypes = ctypes
        self.wintypes = wintypes
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.comctl32 = ctypes.WinDLL("comctl32", use_last_error=True)

        self.SubclassProc = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t,
            wintypes.HWND,
            ctypes.c_uint,
            wintypes.WPARAM,
            wintypes.LPARAM,
            ctypes.c_size_t,
            ctypes.c_size_t,
        )

        self.user32.RegisterHotKey.argtypes = [
            wintypes.HWND,
            ctypes.c_int,
            wintypes.UINT,
            wintypes.UINT,
        ]
        self.user32.RegisterHotKey.restype = wintypes.BOOL
        self.user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user32.UnregisterHotKey.restype = wintypes.BOOL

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

    def set_last_error(self, code: int) -> None:
        self.ctypes.set_last_error(int(code))

    def get_last_error(self) -> int:
        return int(self.ctypes.get_last_error() or 0)


_ACTIVE_THUNKS: set = set()
_ACTIVE_THUNKS_LOCK = threading.Lock()


class HotkeyController:
    """Manages one allowlisted global quick-peek hotkey bound to a native HWND."""

    PREF_KEY = PREF_KEY
    PRESETS = PRESETS
    normalize_shortcut = staticmethod(normalize_shortcut)

    def __init__(
        self,
        *,
        store: PreferenceStore,
        on_trigger: Callable[[], None],
        api_factory: Callable[[], _Win32] = _Win32,
        run_on_ui_fn: Callable[[object, Callable[[], None]], object] | None = None,
        platform_name: str | None = None,
    ) -> None:
        self._store = store
        self._on_trigger = on_trigger
        self._api_factory = api_factory or _Win32
        self._run_on_ui = run_on_ui_fn or run_on_ui
        self._platform_name = platform_name

        self._lock = threading.RLock()
        self._native = None
        self._hwnd = 0
        self._api: _Win32 | None = None
        # Kept alive for the controller's lifetime and in _ACTIVE_THUNKS while hooked.
        self._thunk = None
        self._subclassed_hwnd = 0
        self._registered_hwnd = 0
        self._registered = False
        self._conflict = False
        self._error: str | None = None
        self._disposed = False
        self._cleanup_pending = False
        self._gen = 0

        saved = self._store.read() if self._store is not None else {}
        self._shortcut = normalize_shortcut(saved.get(PREF_KEY))

    def _is_supported(self) -> bool:
        plat = self._platform_name if self._platform_name is not None else sys.platform
        return plat == "win32"

    def _win32(self) -> _Win32:
        if self._api is None:
            self._api = self._api_factory()
        return self._api

    def state(self) -> dict:
        with self._lock:
            return {
                "ok": bool(self._error is None or self._conflict),
                "supported": self._is_supported(),
                "enabled": self._shortcut != DEFAULT_SHORTCUT,
                "shortcut": self._shortcut,
                "registered": bool(self._registered),
                "conflict": bool(self._conflict),
                "presets": presets_list(),
                "error": self._error,
            }

    def attach(self, native: object) -> dict:
        """Bind ``native``, install the window subclass once, and register any saved shortcut."""
        with self._lock:
            self._disposed = False
            self._gen += 1
            gen = self._gen
            self._native = native
            hwnd = _extract_hwnd(native)
            self._hwnd = hwnd
            saved = self._store.read() if self._store is not None else {}
            if PREF_KEY in saved:
                self._shortcut = normalize_shortcut(saved.get(PREF_KEY))
            shortcut = self._shortcut
            if not self._is_supported() or not hwnd:
                self._registered = False
                self._conflict = False
                self._error = None
                return self.state()

        def work() -> None:
            if self._disposed or self._gen != gen:
                return
            if self._subclassed_hwnd and self._subclassed_hwnd != hwnd:
                self._unregister_locked()
                self._unhook_locked()
            if not self._ensure_subclass_locked(hwnd):
                return
            if shortcut != DEFAULT_SHORTCUT:
                self._unregister_locked()
                self._register_locked(hwnd, shortcut)
            else:
                self._unregister_locked()
                self._conflict = False
                self._error = None

        self._run_on_ui_sync(work)
        return self.state()

    def set_shortcut(self, shortcut: str) -> dict:
        """Persist ``shortcut`` and (re)register or unregister the global hotkey on the UI thread."""
        normalized = normalize_shortcut(shortcut)
        with self._lock:
            self._gen += 1
            gen = self._gen
            self._shortcut = normalized
            if self._store is not None:
                self._store.update({PREF_KEY: normalized})
            if not self._is_supported():
                self._registered = False
                self._conflict = False
                self._error = None
                return self.state()
            if not self._hwnd or self._disposed:
                self._registered = False
                self._conflict = False
                self._error = None
                return self.state()
            hwnd = self._hwnd

        def work() -> None:
            if self._disposed or self._gen != gen:
                return
            self._unregister_locked()
            self._conflict = False
            self._error = None
            if normalized == DEFAULT_SHORTCUT:
                return
            if self._ensure_subclass_locked(hwnd):
                self._register_locked(hwnd, normalized)

        self._run_on_ui_sync(work)
        return self.state()

    def dispose(self) -> None:
        """Idempotently unregister any active hotkey and remove the window subclass."""
        with self._lock:
            if self._disposed and (
                self._cleanup_pending
                or (not self._registered_hwnd and not self._subclassed_hwnd)
            ):
                return
            self._disposed = True
            self._gen += 1
            needs_cleanup = bool(self._registered_hwnd or self._subclassed_hwnd)
            native = self._native

        status: str | None = None
        ran = [False]
        if needs_cleanup and self._is_supported():

            def cleanup() -> None:
                ran[0] = True
                self._cleanup_pending = False
                self._unregister_locked()
                self._unhook_locked()

            try:
                status = self._run_on_ui_sync_status(
                    cleanup,
                    native_override=native,
                    timeout=2.0,
                    record_error=False,
                )
            except Exception:
                LOGGER.debug("Hotkey dispose skipped", exc_info=True)

        with self._lock:
            self._registered = False
            cleanup_timed_out = status == "timeout" and not ran[0]
            if cleanup_timed_out:
                # Keep _registered_hwnd and _subclassed_hwnd intact so the queued
                # UI-thread cleanup() still calls UnregisterHotKey / RemoveWindowSubclass.
                self._cleanup_pending = True
            else:
                self._cleanup_pending = False
                self._registered_hwnd = 0
                self._subclassed_hwnd = 0
            self._hwnd = 0
            self._native = None

    # -- UI thread plumbing ------------------------------------------------

    def _run_on_ui_sync_status(
        self,
        work: Callable[[], None],
        *,
        native_override: object = None,
        timeout: float | None = None,
        record_error: bool = True,
    ) -> str:
        wait_timeout = UI_TIMEOUT if timeout is None else timeout
        native = native_override if native_override is not None else self._native
        done = threading.Event()

        def run() -> None:
            try:
                with self._lock:
                    work()
            except Exception:
                LOGGER.warning("Hotkey UI work failed", exc_info=True)
            finally:
                done.set()

        if native is None:
            run()
            return "ok"

        try:
            dispatched = self._run_on_ui(native, run)
        except Exception:
            LOGGER.warning("Hotkey UI dispatch raised", exc_info=True)
            dispatched = False

        if dispatched is False:
            done.set()
            if record_error:
                with self._lock:
                    self._registered = False
                    self._conflict = False
                    self._error = "Window is not ready to update the quick-peek shortcut."
            return "not_dispatched"

        if not done.wait(wait_timeout):
            if record_error:
                with self._lock:
                    self._conflict = False
                    self._error = "Timed out updating quick-peek shortcut."
            LOGGER.warning("Hotkey update timed out waiting for the UI thread")
            return "timeout"
        return "ok"

    def _run_on_ui_sync(
        self,
        work: Callable[[], None],
        *,
        native_override: object = None,
        timeout: float | None = None,
        record_error: bool = True,
    ) -> bool:
        return (
            self._run_on_ui_sync_status(
                work,
                native_override=native_override,
                timeout=timeout,
                record_error=record_error,
            )
            == "ok"
        )

    # -- Win32 internals (UI thread, under self._lock) ---------------------

    def _ensure_subclass_locked(self, hwnd: int) -> bool:
        if self._subclassed_hwnd == hwnd and self._thunk is not None:
            return True
        try:
            api = self._win32()
            if self._thunk is None:
                self._thunk = api.SubclassProc(self._window_proc)
            with _ACTIVE_THUNKS_LOCK:
                _ACTIVE_THUNKS.add(self._thunk)
            if not api.comctl32.SetWindowSubclass(hwnd, self._thunk, SUBCLASS_ID, 0):
                with _ACTIVE_THUNKS_LOCK:
                    _ACTIVE_THUNKS.discard(self._thunk)
                self._error = "Could not attach shortcut handler to window."
                return False
            self._subclassed_hwnd = hwnd
            return True
        except Exception:
            if self._thunk is not None:
                with _ACTIVE_THUNKS_LOCK:
                    _ACTIVE_THUNKS.discard(self._thunk)
            LOGGER.warning("Hotkey subclass attach failed", exc_info=True)
            self._error = "Could not attach shortcut handler to window."
            return False

    def _register_locked(self, hwnd: int, shortcut: str) -> None:
        spec = _PRESET_SPECS.get(shortcut)
        if spec is None:
            self._registered = False
            self._registered_hwnd = 0
            self._conflict = False
            self._error = None
            return
        modifiers, vk = spec
        try:
            api = self._win32()
            if hasattr(api, "set_last_error"):
                api.set_last_error(0)
            ok = bool(
                api.user32.RegisterHotKey(hwnd, HOTKEY_ID, modifiers | MOD_NOREPEAT, vk)
            )
            if ok:
                self._registered = True
                self._registered_hwnd = hwnd
                self._conflict = False
                self._error = None
                return
            err = int(api.get_last_error() or 0) if hasattr(api, "get_last_error") else 0
            self._registered = False
            self._registered_hwnd = 0
            if err == ERROR_HOTKEY_ALREADY_REGISTERED:
                self._conflict = True
                self._error = CONFLICT_ERROR
            else:
                self._conflict = False
                self._error = "Could not register the quick-peek shortcut."
        except Exception:
            LOGGER.warning("RegisterHotKey failed", exc_info=True)
            self._registered = False
            self._registered_hwnd = 0
            self._conflict = False
            self._error = "Could not register the quick-peek shortcut."

    def _unregister_locked(self) -> None:
        api = self._api
        target = self._registered_hwnd
        self._registered = False
        self._registered_hwnd = 0
        if api is None or not target:
            return
        try:
            api.user32.UnregisterHotKey(target, HOTKEY_ID)
        except Exception:
            LOGGER.debug("UnregisterHotKey failed", exc_info=True)

    def _unhook_locked(self) -> None:
        api = self._api
        target = self._subclassed_hwnd
        self._subclassed_hwnd = 0
        if api is None or not target or self._thunk is None:
            return
        removed = False
        try:
            removed = bool(
                api.comctl32.RemoveWindowSubclass(target, self._thunk, SUBCLASS_ID)
            )
        except Exception:
            LOGGER.debug("Hotkey RemoveWindowSubclass failed", exc_info=True)
        if removed:
            with _ACTIVE_THUNKS_LOCK:
                _ACTIVE_THUNKS.discard(self._thunk)

    def _window_proc(
        self, window, message, wparam, lparam, _subclass_id, _data
    ) -> int:
        api = self._api
        try:
            if message == WM_HOTKEY and (int(wparam) & 0xFFFFFFFF) == HOTKEY_ID:
                self._on_trigger()
            elif message == WM_NCDESTROY:
                with self._lock:
                    if self._registered_hwnd:
                        target = self._registered_hwnd
                        self._registered = False
                        self._registered_hwnd = 0
                        try:
                            api.user32.UnregisterHotKey(target, HOTKEY_ID)
                        except Exception:
                            LOGGER.debug(
                                "Hotkey unregister on destroy failed", exc_info=True
                            )
                    if self._subclassed_hwnd:
                        self._subclassed_hwnd = 0
                        try:
                            api.comctl32.RemoveWindowSubclass(
                                window, self._thunk, SUBCLASS_ID
                            )
                        except Exception:
                            LOGGER.debug(
                                "Hotkey unhook on destroy failed", exc_info=True
                            )
                    if self._thunk is not None:
                        with _ACTIVE_THUNKS_LOCK:
                            _ACTIVE_THUNKS.discard(self._thunk)
                    self._hwnd = 0
        except Exception:
            LOGGER.debug("Hotkey window procedure error", exc_info=True)
        return api.comctl32.DefSubclassProc(window, message, wparam, lparam)
