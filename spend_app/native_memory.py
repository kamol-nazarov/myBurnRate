"""WebView2 memory-reduction hooks for Windows desktop windows.

Keeps the UI responsive when open while releasing idle Chromium renderer
memory when windows are hidden (tray mode or inactive surface):

1. ``configure_webview2_browser_args`` appends conservative Chromium flags to
   ``WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS`` before WebView2 initialization.
2. ``WebViewMemoryManager`` sets ``CoreWebView2.MemoryUsageTargetLevel = Low``
   and suspends hidden WebView2 instances via ``TrySuspendAsync()`` after a
   short grace delay, immediately calling ``Resume()`` when shown again.

All ``.NET``/WebView2 calls are lazily resolved and injectable so every
transition can be unit-tested on Linux without ``pywebview`` or ``pythonnet``.
"""

from __future__ import annotations

import logging
import os
import shlex
import sys
import threading
from collections.abc import Callable, MutableMapping

LOGGER = logging.getLogger(__name__)

LOW_MEMORY_ENV = "BURNRATE_WEBVIEW_LOW_MEMORY"
WEBVIEW2_ARGS_ENV = "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"
DEFAULT_SUSPEND_DELAY_SECONDS = 8.0

# Conservative Chromium flags that disable unused browser subsystems and cap
# V8's old-space ceiling for BURNRATE's single-page companion UI without
# disabling GPU rendering or hurting interactivity.
DEFAULT_WEBVIEW2_BROWSER_ARGS: tuple[str, ...] = (
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--js-flags=--max-old-space-size=128",
)


def low_memory_enabled(environ: MutableMapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    raw = str(env.get(LOW_MEMORY_ENV, "1")).strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _arg_key(token: str) -> str:
    return token.split("=", 1)[0].strip().lower()


def configure_webview2_browser_args(
    environ: MutableMapping[str, str] | None = None,
) -> str:
    """Ensure ``WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS`` includes safe low-RAM flags.

    Preserves any user-configured arguments and avoids duplicating flags whose
    key (e.g. ``--js-flags`` or ``--disable-sync``) is already present.
    """
    env = os.environ if environ is None else environ
    existing = str(env.get(WEBVIEW2_ARGS_ENV, "")).strip()
    if not low_memory_enabled(env):
        return existing
    try:
        existing_tokens = shlex.split(existing, posix=False) if existing else []
    except ValueError:
        existing_tokens = existing.split() if existing else []
    existing_keys = {_arg_key(tok) for tok in existing_tokens}
    additions = [
        arg for arg in DEFAULT_WEBVIEW2_BROWSER_ARGS if _arg_key(arg) not in existing_keys
    ]
    if not additions:
        return existing
    merged = " ".join([existing, *additions]).strip() if existing else " ".join(additions)
    env[WEBVIEW2_ARGS_ENV] = merged
    return merged


def _resolve_low_memory_enum(core) -> object | None:
    """Resolve ``CoreWebView2MemoryUsageTargetLevel.Low`` safely across .NET & fakes."""
    current = getattr(core, "MemoryUsageTargetLevel", None)
    if current is not None:
        enum_cls = type(current)
        low = getattr(enum_cls, "Low", None)
        if low is not None:
            return low
    if sys.platform == "win32":
        try:
            from Microsoft.Web.WebView2.Core import (  # type: ignore[import-not-found]
                CoreWebView2MemoryUsageTargetLevel,
            )

            return CoreWebView2MemoryUsageTargetLevel.Low
        except (ImportError, AttributeError, RuntimeError):
            LOGGER.debug("CoreWebView2MemoryUsageTargetLevel import unavailable", exc_info=True)
    if isinstance(current, int) and not isinstance(current, bool):
        return 1
    return None


def _get_core_webview(native):
    if native is None:
        return None
    wv = getattr(native, "webview", None)
    if wv is None:
        return None
    return getattr(wv, "CoreWebView2", None)


class WebViewMemoryManager:
    """Manage ``MemoryUsageTargetLevel`` and hide-suspend/show-resume for one window."""

    def __init__(
        self,
        *,
        label: str = "main",
        suspend_delay_seconds: float = DEFAULT_SUSPEND_DELAY_SECONDS,
        run_on_ui_fn: Callable[[object, Callable[[], None]], object] | None = None,
        is_hidden_fn: Callable[[], bool] | None = None,
        enabled: bool | None = None,
        timer_factory: Callable[[float, Callable[[], None]], object] = threading.Timer,
    ) -> None:
        self._label = label
        self._suspend_delay_seconds = max(0.0, float(suspend_delay_seconds))
        self._run_on_ui = run_on_ui_fn
        self._is_hidden_fn = is_hidden_fn
        self._enabled = low_memory_enabled() if enabled is None else bool(enabled)
        self._timer_factory = timer_factory
        self._lock = threading.RLock()
        self._native = None
        self._timer = None
        self._suspended = False
        self._low_memory_applied = False
        self._disposed = False

    @property
    def is_suspended(self) -> bool:
        with self._lock:
            return self._suspended

    @property
    def low_memory_applied(self) -> bool:
        with self._lock:
            return self._low_memory_applied

    def _dispatch_ui(self, native, fn: Callable[[], None]) -> bool:
        if native is None:
            return False
        if self._run_on_ui is not None:
            try:
                dispatched = self._run_on_ui(native, fn)
            except Exception:
                LOGGER.debug("WebView2 memory UI dispatch failed (%s)", self._label, exc_info=True)
                return False
            return dispatched is not False
        fn()
        return True

    def _apply_low_memory_on_ui(self, native) -> bool:
        core = _get_core_webview(native)
        if core is None:
            return False
        low = _resolve_low_memory_enum(core)
        if low is None:
            return False
        try:
            core.MemoryUsageTargetLevel = low
        except Exception:
            LOGGER.debug("Could not set MemoryUsageTargetLevel=Low (%s)", self._label, exc_info=True)
            return False
        with self._lock:
            self._low_memory_applied = True
        return True

    def attach(self, native) -> bool:
        """Record the WinForms host and request ``MemoryUsageTargetLevel = Low``."""
        if not self._enabled or native is None:
            return False
        with self._lock:
            if self._disposed:
                return False
            self._native = native
        applied = [False]

        def _work() -> None:
            applied[0] = self._apply_low_memory_on_ui(native)

        self._dispatch_ui(native, _work)
        return applied[0]

    def _cancel_timer_locked(self) -> None:
        timer, self._timer = self._timer, None
        if timer is not None:
            try:
                timer.cancel()
            except (AttributeError, RuntimeError):
                LOGGER.debug("Suspend timer cancel skipped (%s)", self._label, exc_info=True)

    def _still_hidden(self) -> bool:
        if self._is_hidden_fn is None:
            return True
        try:
            return bool(self._is_hidden_fn())
        except (OSError, AttributeError, RuntimeError):
            return False

    def schedule_suspend(self, native=None) -> bool:
        """Schedule suspending the WebView2 renderer after ``suspend_delay_seconds``."""
        if not self._enabled:
            return False
        with self._lock:
            if self._disposed:
                return False
            if native is not None:
                self._native = native
            target = self._native
            if target is None:
                return False
            self._cancel_timer_locked()
            if self._suspended:
                return True
            timer = self._timer_factory(self._suspend_delay_seconds, self._on_suspend_timer)
            try:
                timer.daemon = True
            except (AttributeError, RuntimeError):
                LOGGER.debug("Could not mark suspend timer daemon (%s)", self._label)
            self._timer = timer
        try:
            timer.start()
        except (AttributeError, RuntimeError):
            with self._lock:
                if self._timer is timer:
                    self._timer = None
            return False
        return True

    def _on_suspend_timer(self) -> None:
        with self._lock:
            self._timer = None
            if self._disposed or self._suspended:
                return
            native = self._native
        if native is None or not self._still_hidden():
            return

        def _suspend_on_ui() -> None:
            with self._lock:
                if self._disposed or self._suspended:
                    return
            if not self._still_hidden():
                return
            self._apply_low_memory_on_ui(native)
            core = _get_core_webview(native)
            if core is None:
                return
            if getattr(core, "IsSuspended", False):
                with self._lock:
                    self._suspended = True
                return
            try_suspend = getattr(core, "TrySuspendAsync", None)
            if not callable(try_suspend):
                return
            try:
                try_suspend()
                with self._lock:
                    self._suspended = True
                LOGGER.debug("Suspended hidden WebView2 (%s)", self._label)
            except Exception:
                LOGGER.debug("WebView2 TrySuspendAsync skipped (%s)", self._label, exc_info=True)

        self._dispatch_ui(native, _suspend_on_ui)

    def resume(self, native=None) -> bool:
        """Cancel any pending suspend and wake a suspended WebView2 immediately."""
        with self._lock:
            self._cancel_timer_locked()
            if native is not None:
                self._native = native
            target = self._native
            was_suspended = self._suspended
            if self._disposed or target is None:
                self._suspended = False
                return False

        resumed = [False]

        def _resume_on_ui() -> None:
            core = _get_core_webview(target)
            if core is None:
                with self._lock:
                    self._suspended = False
                return
            core_suspended = bool(getattr(core, "IsSuspended", False))
            if not was_suspended and not core_suspended:
                with self._lock:
                    self._suspended = False
                return
            resume_fn = getattr(core, "Resume", None)
            if callable(resume_fn):
                try:
                    resume_fn()
                    resumed[0] = True
                    LOGGER.debug("Resumed WebView2 (%s)", self._label)
                except Exception:
                    LOGGER.debug("WebView2 Resume skipped (%s)", self._label, exc_info=True)
            with self._lock:
                self._suspended = False

        self._dispatch_ui(target, _resume_on_ui)
        return resumed[0]

    def dispose(self) -> None:
        """Idempotently cancel pending suspend timers and detach native reference."""
        with self._lock:
            self._disposed = True
            self._cancel_timer_locked()
            self._suspended = False
            self._native = None
