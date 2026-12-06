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


__all__ = ["_wf_attr", "_win32_dll"]
