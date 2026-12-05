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


__all__ = ["_wf_attr"]
