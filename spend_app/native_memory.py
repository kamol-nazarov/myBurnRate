"""WebView2 memory-reduction hooks for Windows desktop windows.

Keeps the UI responsive when open while releasing idle Chromium renderer
memory when windows are hidden (tray mode or inactive surface):

1. ``configure_webview2_browser_args`` appends conservative Chromium flags to
   ``WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS`` before WebView2 initialization.
2. ``WebViewMemoryManager`` lowers the memory target for a hidden surface.
   Runtimes without that API use verified asynchronous suspension instead.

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
DEFAULT_SUSPEND_DELAY_SECONDS = 2.0

# Keep the application's small WebViews independent of a full browser profile.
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
    # A compact, mostly static dashboard can use software rendering without
    # keeping a hardware graphics context resident in the background. Respect
    # explicit graphics configuration, including existing Chromium switches.
    graphics = {"--enable-gpu", "--disable-gpu", "--use-angle", "--use-gl",
                "--enable-gpu-rasterization", "--disable-software-rasterizer"}
    if not existing_keys.intersection(graphics) and env.get("BURNRATE_WEBVIEW_GPU") != "1":
        additions.append("--disable-gpu")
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
    """Release unused renderer memory without blocking the WinForms UI thread."""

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
        self._hidden = False
        self._generation = 0
        self._pending = None
        self._control_hidden = False
        self._target_low = False
        self._disposed = False

    @property
    def is_suspended(self) -> bool:
        with self._lock:
            return self._suspended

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

    @staticmethod
    def _target(core, *, low):
        # TrySuspendAsync and Resume manage their own memory targets.
        # Prefer the explicit pair and never combine the two mechanisms.
        try:
            if getattr(core, "MemoryUsageTargetLevel", None) is None:
                return False
            level = _resolve_low_memory_enum(core)
            if level is None:
                return False
            core.MemoryUsageTargetLevel = level if low else getattr(type(level), "Normal", 0)
            return True
        except Exception:
            LOGGER.debug("WebView2 memory target unavailable", exc_info=True)
            return False

    @staticmethod
    def _supports_suspend(core):
        return callable(getattr(core, "TrySuspendAsync", None)) and callable(getattr(core, "Resume", None))

    def attach(self, native) -> bool:
        """Bind a WinForms surface. Its CoreWebView2 can become ready later."""
        if not self._enabled or native is None:
            return False
        with self._lock:
            if self._disposed:
                return False
            if self._native is not native:
                self._cancel_timer_locked()
                self._generation += 1
                self._pending = None
                self._suspended = False
                self._control_hidden = self._target_low = False
                self._native = native
        return True

    def _cancel_timer_locked(self):
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()

    def _still_hidden(self):
        try:
            return self._is_hidden_fn is None or self._is_hidden_fn()
        except Exception:
            return False

    def prepare_hide(self, native) -> None:
        """Hide the child control before its parent changes effective visibility.

        WinForms can report Visible=False via the parent while the native
        WebView2 controller is still visible and refuses TrySuspendAsync.
        """
        if not self.attach(native):
            return

        with self._lock:
            self._hidden = True

        def hide():
            with self._lock:
                if self._disposed or not self._hidden or native is not self._native:
                    return
                control = getattr(native, "webview", None)
                if control is not None and getattr(control, "Visible", False):
                    control.Visible = False
                    self._control_hidden = True

        self._dispatch_ui(native, hide)

    def schedule_suspend(self, native=None) -> bool:
        if native is not None and not self.attach(native):
            return False
        with self._lock:
            if not self._enabled or self._disposed or self._native is None:
                return False
            self._hidden = True
            self._generation += 1
            self._cancel_timer_locked()
            return self._arm(self._generation, 0)

    def _arm(self, generation, attempt):
        # Never wait on a .NET task from the UI thread or keep retrying a
        # refused suspend indefinitely. A new hide gets a fresh retry budget.
        def fire():
            with self._lock:
                if not self._current(generation):
                    return
                self._timer = None
                native = self._native
            self._dispatch_ui(native, lambda: self._suspend(native, generation, attempt))

        delay = self._suspend_delay_seconds if not attempt else float(attempt)
        self._timer = self._timer_factory(delay, fire)
        self._timer.daemon = True
        try:
            self._timer.start()
            return True
        except RuntimeError:
            self._timer = None
            return False

    def _current(self, generation):
        return self._hidden and not self._disposed and self._generation == generation

    def _retry(self, generation, attempt):
        with self._lock:
            if self._current(generation) and attempt < 2 and self._timer is None:
                self._arm(generation, attempt + 1)

    def _suspend(self, native, generation, attempt):
        with self._lock:
            if not self._current(generation) or self._pending is not None:
                return
        if not self._still_hidden():
            self.resume(native)
            return
        try:
            core = _get_core_webview(native)
            if core is None:
                self._retry(generation, attempt)
                return
            if self._target(core, low=True):
                self._target_low = True
                return
            if not self._supports_suspend(core):
                return
            if getattr(core, "IsSuspended", False):
                with self._lock:
                    self._suspended = True
                return
            task = core.TrySuspendAsync()
            with self._lock:
                self._pending = task

            def done():
                self._dispatch_ui(native, lambda: self._complete(native, core, task, generation, attempt))

            if task is None or task.IsCompleted:
                done()
            else:
                from System import Action

                task.GetAwaiter().OnCompleted(Action(done))
        except Exception:
            with self._lock:
                self._pending = None
            LOGGER.debug("WebView2 suspend unavailable (%s)", self._label, exc_info=True)
            self._retry(generation, attempt)

    def _complete(self, native, core, task, generation, attempt):
        with self._lock:
            if self._disposed or native is not self._native or self._pending is not task:
                return
            self._pending = None
            hidden = self._hidden
            current = self._generation
        try:
            success = bool(core.IsSuspended) if task is None else bool(task.GetAwaiter().GetResult())
            if not hidden or not self._still_hidden():
                # The user reopened the surface while suspension was in flight.
                if success or getattr(core, "IsSuspended", False):
                    core.Resume()
                return
            if success and getattr(core, "IsSuspended", True):
                with self._lock:
                    self._suspended = True
                return
        except Exception:
            LOGGER.debug("WebView2 suspend incomplete (%s)", self._label, exc_info=True)
        self._retry(current, attempt if current == generation else 0)

    def resume(self, native=None) -> bool:
        if native is not None and not self.attach(native):
            return False
        with self._lock:
            self._generation += 1
            self._hidden = False
            self._cancel_timer_locked()
            target = self._native
            if self._disposed or target is None:
                return False
            was_suspended = self._suspended
            self._suspended = False
            generation = self._generation

        resumed = [False]

        def wake():
            with self._lock:
                if self._disposed or generation != self._generation:
                    return
            try:
                if self._control_hidden:
                    target.webview.Visible = True
                    self._control_hidden = False
                core = _get_core_webview(target)
                if core is None:
                    return
                if self._target_low:
                    self._target_low = not self._target(core, low=False)
                elif was_suspended or getattr(core, "IsSuspended", False):
                    core.Resume()
                    resumed[0] = True
            except Exception:
                LOGGER.debug("WebView2 resume skipped (%s)", self._label, exc_info=True)

        self._dispatch_ui(target, wake)
        return resumed[0]

    def dispose(self) -> None:
        """Idempotently cancel pending suspend timers and detach native reference."""
        with self._lock:
            self._disposed = True
            self._pending = None
            self._cancel_timer_locked()
            self._suspended = False
            self._native = None
