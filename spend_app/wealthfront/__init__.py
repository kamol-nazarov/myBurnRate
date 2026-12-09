"""Decomposed desktop WebView host submodules for ``spend_app.wealthfront_window``."""

from __future__ import annotations

import sys
from typing import Any


def _wf_attr(name: str, default: Any) -> Any:
    """Resolve ``name`` through ``spend_app.wealthfront_window`` when loaded.

    Tests monkeypatch attributes on ``spend_app.wealthfront_window`` directly;
    routing cross-module lookups through this helper preserves interception
    without introducing circular imports.
    """
    mod = sys.modules.get("spend_app.wealthfront_window")
    if mod is None:
        return default
    return getattr(mod, name, default)


def _win32_dll(name: str, *, use_last_error: bool = True):
    """Return ``(dll, is_private)``, respecting unit tests that fake ``ctypes.windll``."""
    import ctypes

    windll = getattr(ctypes, "windll", None)
    loader = getattr(ctypes, "LibraryLoader", None)
    if windll is not None and (loader is None or not isinstance(windll, loader)):
        return getattr(windll, name), False
    return ctypes.WinDLL(name, use_last_error=use_last_error), True


def _user32_specs():
    import ctypes as c
    from ctypes import wintypes as w

    ptr = c.c_ssize_t
    return {
        "SetWindowPos": ([w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int, w.UINT], w.BOOL),
        "GetWindowLongW": ([w.HWND, c.c_int], w.LONG),
        "SetWindowLongW": ([w.HWND, c.c_int, w.LONG], w.LONG),
        "SetLayeredWindowAttributes": ([w.HWND, w.COLORREF, c.c_ubyte, w.DWORD], w.BOOL),
        "IsWindowVisible": ([w.HWND], w.BOOL),
        "IsIconic": ([w.HWND], w.BOOL),
        "IsZoomed": ([w.HWND], w.BOOL),
        "IsWindow": ([w.HWND], w.BOOL),
        "ShowWindow": ([w.HWND, c.c_int], w.BOOL),
        "SendMessageW": ([w.HWND, w.UINT, w.WPARAM, w.LPARAM], ptr),
        "PostMessageW": ([w.HWND, w.UINT, w.WPARAM, w.LPARAM], w.BOOL),
        "GetForegroundWindow": ([], w.HWND),
        "SetForegroundWindow": ([w.HWND], w.BOOL),
        "FindWindowW": ([w.LPCWSTR, w.LPCWSTR], w.HWND),
        "GetClassNameW": ([w.HWND, w.LPWSTR, c.c_int], c.c_int),
        "GetWindowRect": ([w.HWND, c.POINTER(w.RECT)], w.BOOL),
        "GetCursorPos": ([c.POINTER(w.POINT)], w.BOOL),
        "GetAsyncKeyState": ([c.c_int], c.c_short),
        "SetWindowRgn": ([w.HWND, c.c_void_p, w.BOOL], c.c_int),
        "RegisterHotKey": ([w.HWND, c.c_int, w.UINT, w.UINT], w.BOOL),
        "UnregisterHotKey": ([w.HWND, c.c_int], w.BOOL),
        "ReleaseCapture": ([], w.BOOL),
        "GetParent": ([w.HWND], w.HWND),
        "CallWindowProcW": ([c.c_void_p, w.HWND, w.UINT, w.WPARAM, w.LPARAM], ptr),
        "DefWindowProcW": ([w.HWND, w.UINT, w.WPARAM, w.LPARAM], ptr),
        "MonitorFromWindow": ([w.HWND, w.DWORD], w.HANDLE),
    }


def bind_user32_prototypes(user32, *names: str) -> None:
    """Attach explicit 64-bit Win32 prototypes for ``names`` on a private ``user32`` handle."""
    specs = _user32_specs()
    for name in names:
        argtypes, restype = specs[name]
        fn = getattr(user32, name)
        fn.argtypes = argtypes
        fn.restype = restype


def win32_user32(*names: str):
    """Return a ``user32`` handle, binding 64-bit prototypes when private."""
    user32, is_private = _win32_dll("user32")
    if is_private and names:
        bind_user32_prototypes(user32, *names)
    return user32


def bind_comctl32_subclass(comctl32):
    """Configure ``comctl32`` subclass prototypes and return the ``SubclassProc`` type."""
    import ctypes
    from ctypes import wintypes

    subclass_proc = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t,
        wintypes.HWND,
        ctypes.c_uint,
        wintypes.WPARAM,
        wintypes.LPARAM,
        ctypes.c_size_t,
        ctypes.c_size_t,
    )
    comctl32.SetWindowSubclass.argtypes = [
        wintypes.HWND,
        subclass_proc,
        ctypes.c_size_t,
        ctypes.c_size_t,
    ]
    comctl32.SetWindowSubclass.restype = wintypes.BOOL
    comctl32.RemoveWindowSubclass.argtypes = [
        wintypes.HWND,
        subclass_proc,
        ctypes.c_size_t,
    ]
    comctl32.RemoveWindowSubclass.restype = wintypes.BOOL
    comctl32.DefSubclassProc.argtypes = [
        wintypes.HWND,
        ctypes.c_uint,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    comctl32.DefSubclassProc.restype = ctypes.c_ssize_t
    return subclass_proc


__all__ = [
    "_wf_attr",
    "_win32_dll",
    "bind_comctl32_subclass",
    "bind_user32_prototypes",
    "win32_user32",
]
