"""Desktop self-healing hooks for Windows sleep/wake and WebView2 crash recovery.

Both helpers lazily touch ``.NET``/Win32 APIs and expose injectable seams so
every behavior can be unit-tested on Linux without ``pywebview`` or ``pythonnet``.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Callable

LOGGER = logging.getLogger(__name__)


def _same_object(left, right) -> bool:
    """Compare CLR/Python object identity, preferring ``is`` and falling back to ``==``."""
    if left is right:
        return True
    if left is None or right is None:
        return False
    try:
        return bool(left == right)
    except Exception:
        return False


class PowerResumeWatcher:
    """Watch ``Microsoft.Win32.SystemEvents.PowerModeChanged`` for sleep/wake resume.

    Debounces bursts of resume notifications and runs ``on_resume`` on a daemon
    worker thread so the ``.NET`` system-events thread is never blocked.
    """

    def __init__(
        self,
        on_resume: Callable[[], None],
        *,
        debounce_seconds: float = 3.0,
        clock: Callable[[], float] = time.monotonic,
        system_events=None,
        power_modes=None,
    ) -> None:
        self._on_resume = on_resume
        self._debounce_seconds = max(0.0, float(debounce_seconds))
        self._clock = clock
        self._system_events = system_events
        self._power_modes = power_modes
        self._lock = threading.RLock()
        self._started = False
        self._disposed = False
        self._last_resume: float | None = None
        self._subscribed_events = None
        # Cache a single bound handler object so pythonnet += and -= match identically.
        self._power_handler = self._handle

    @property
    def active(self) -> bool:
        with self._lock:
            return self._started and not self._disposed

    def start(self) -> bool:
        """Subscribe to power-mode events. Returns ``False`` when unsupported."""
        with self._lock:
            if self._disposed:
                return False
            if self._started:
                return True

            events = self._system_events
            modes = self._power_modes
            if events is None:
                if sys.platform != "win32":
                    return False
                try:
                    from Microsoft.Win32 import (  # type: ignore[import-not-found]
                        PowerModes,
                        SystemEvents,
                    )

                    events = SystemEvents
                    if modes is None:
                        modes = PowerModes
                except Exception:
                    LOGGER.debug("PowerModeChanged unavailable", exc_info=True)
                    return False

            try:
                events.PowerModeChanged += self._power_handler
            except Exception:
                LOGGER.debug("Could not subscribe to PowerModeChanged", exc_info=True)
                return False

            self._subscribed_events = events
            self._power_modes = modes
            self._started = True
            return True

    def _is_resume_event(self, args) -> bool:
        mode = getattr(args, "Mode", None)
        if mode is None:
            return False
        resume_enum = (
            getattr(self._power_modes, "Resume", None)
            if self._power_modes is not None
            else None
        )
        if resume_enum is not None and mode == resume_enum:
            return True
        return str(mode) == "Resume"

    def _handle(self, _sender, args) -> None:
        try:
            if not self._is_resume_event(args):
                return
            with self._lock:
                if self._disposed:
                    return
                now = float(self._clock())
                if (
                    self._last_resume is not None
                    and (now - self._last_resume) < self._debounce_seconds
                ):
                    return
                self._last_resume = now

            def _run() -> None:
                try:
                    self._on_resume()
                except Exception:
                    LOGGER.warning("Power resume callback failed", exc_info=True)

            threading.Thread(
                target=_run,
                name="burnrate-power-resume",
                daemon=True,
            ).start()
        except Exception:
            # Never raise across a .NET event boundary.
            LOGGER.debug("PowerModeChanged handler failed", exc_info=True)

    def dispose(self) -> None:
        """Idempotently unsubscribe from ``SystemEvents.PowerModeChanged``."""
        with self._lock:
            self._disposed = True
            self._started = False
            events, self._subscribed_events = self._subscribed_events, None
            if events is None:
                return
            try:
                events.PowerModeChanged -= self._power_handler
            except Exception:
                LOGGER.debug("PowerModeChanged unsubscribe skipped", exc_info=True)


class WebViewCrashGuard:
    """Subscribe to ``CoreWebView2.ProcessFailed`` and recover within a rate budget.

    Handles both an already-initialized ``CoreWebView2`` and asynchronous
    initialization via ``CoreWebView2InitializationCompleted``. Recovery work
    always runs on a daemon worker thread so the UI/COM callback returns immediately.
    """

    def __init__(
        self,
        *,
        on_recover: Callable[[str], None],
        max_recoveries: int = 3,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        run_on_ui_fn: Callable[[object, Callable[[], None]], object] | None = None,
    ) -> None:
        self._on_recover = on_recover
        self._max_recoveries = max(0, int(max_recoveries))
        self._window_seconds = max(0.0, float(window_seconds))
        self._clock = clock
        self._run_on_ui = run_on_ui_fn
        self._lock = threading.RLock()
        self._disposed = False
        self._native = None
        self._webview = None
        self._core = None
        self._init_subscribed = False
        self._failed_subscribed = False
        self._recovery_timestamps: list[float] = []
        self._recovery_count = 0
        self._exhausted = False
        # Cache exact bound callables so pythonnet += and -= detach the same delegate.
        self._init_handler = self._handle_init
        self._failed_handler = self._handle_failed

    @property
    def recovery_count(self) -> int:
        with self._lock:
            return self._recovery_count

    @property
    def exhausted(self) -> bool:
        with self._lock:
            return self._exhausted

    @property
    def attached(self) -> bool:
        with self._lock:
            return (
                bool(self._failed_subscribed or self._init_subscribed)
                and not self._disposed
            )

    def attach(self, native) -> bool:
        """Attach crash listeners to a WinForms/pywebview native host object."""
        if native is None:
            return False
        with self._lock:
            if self._disposed:
                return False
            self._native = native

        def _do_attach() -> bool:
            with self._lock:
                if self._disposed:
                    return False
                wv = getattr(native, "webview", None)
                if wv is None:
                    return False
                attached_any = False
                try:
                    if self._subscribe_init_locked(wv):
                        attached_any = True
                except Exception:
                    LOGGER.debug("WebView2 init subscription skipped", exc_info=True)
                try:
                    core = getattr(wv, "CoreWebView2", None)
                    if core is not None and self._subscribe_core_locked(core):
                        attached_any = True
                except Exception:
                    LOGGER.debug("WebView2 ProcessFailed subscription skipped", exc_info=True)
                return attached_any

        if self._run_on_ui is not None:
            ran = [False]
            outcome = [False]

            def _wrapped() -> None:
                ran[0] = True
                outcome[0] = _do_attach()

            try:
                dispatched = self._run_on_ui(native, _wrapped)
            except Exception:
                LOGGER.debug("WebViewCrashGuard UI dispatch failed", exc_info=True)
                return False
            if dispatched is False:
                return False
            return outcome[0] if ran[0] else True
        return _do_attach()

    def _subscribe_init_locked(self, wv) -> bool:
        if self._disposed:
            return False
        if self._init_subscribed and _same_object(self._webview, wv):
            return True
        if self._init_subscribed and self._webview is not None and not _same_object(self._webview, wv):
            try:
                self._webview.CoreWebView2InitializationCompleted -= self._init_handler
            except Exception:
                LOGGER.debug("WebView2 old init unsubscribe skipped", exc_info=True)
            self._init_subscribed = False
            self._webview = None
        if getattr(wv, "CoreWebView2InitializationCompleted", None) is None:
            return False
        try:
            wv.CoreWebView2InitializationCompleted += self._init_handler
        except Exception:
            LOGGER.debug("Could not hook CoreWebView2InitializationCompleted", exc_info=True)
            return False
        self._webview = wv
        self._init_subscribed = True
        return True

    def _subscribe_core_locked(self, core) -> bool:
        if core is None or self._disposed:
            return False
        if self._failed_subscribed and _same_object(self._core, core):
            return True
        if self._failed_subscribed and self._core is not None and not _same_object(self._core, core):
            try:
                self._core.ProcessFailed -= self._failed_handler
            except Exception:
                LOGGER.debug("WebView2 old ProcessFailed unsubscribe skipped", exc_info=True)
            self._failed_subscribed = False
            self._core = None
        if getattr(core, "ProcessFailed", None) is None:
            return False
        try:
            core.ProcessFailed += self._failed_handler
        except Exception:
            LOGGER.debug("Could not hook CoreWebView2.ProcessFailed", exc_info=True)
            return False
        self._core = core
        self._failed_subscribed = True
        return True

    def _handle_init(self, sender, args) -> None:
        try:
            with self._lock:
                if self._disposed:
                    return
                if getattr(args, "IsSuccess", True) is False:
                    return
                wv = self._webview
                candidate = (
                    sender if getattr(sender, "CoreWebView2", None) is not None else wv
                )
                core = getattr(candidate, "CoreWebView2", None) if candidate is not None else None
                if core is not None:
                    self._subscribe_core_locked(core)
        except Exception:
            LOGGER.debug("CoreWebView2InitializationCompleted handler failed", exc_info=True)

    def _handle_failed(self, _sender, args) -> None:
        try:
            kind = str(getattr(args, "ProcessFailedKind", "unknown"))
            with self._lock:
                if self._disposed:
                    return
                now = float(self._clock())
                cutoff = now - self._window_seconds
                self._recovery_timestamps = [
                    ts for ts in self._recovery_timestamps if ts > cutoff
                ]
                if len(self._recovery_timestamps) >= self._max_recoveries:
                    self._exhausted = True
                    LOGGER.error(
                        "WebView2 ProcessFailed (%s) suppressed: recovery limit reached (%d/%ds)",
                        kind,
                        self._max_recoveries,
                        int(self._window_seconds),
                    )
                    return
                self._exhausted = False
                self._recovery_timestamps.append(now)
                self._recovery_count += 1
                count = self._recovery_count

            LOGGER.warning(
                "WebView2 ProcessFailed (%s); scheduling recovery #%d",
                kind,
                count,
            )

            def _run() -> None:
                try:
                    self._on_recover(kind)
                except Exception:
                    LOGGER.warning("WebView2 recovery callback failed", exc_info=True)

            threading.Thread(
                target=_run,
                name="burnrate-webview-recover",
                daemon=True,
            ).start()
        except Exception:
            # Never raise across a COM/UI callback.
            LOGGER.debug("ProcessFailed handler failed", exc_info=True)

    def dispose(self) -> None:
        """Idempotently unsubscribe all WebView2 recovery handlers."""
        with self._lock:
            self._disposed = True
            core = self._core if self._failed_subscribed else None
            wv = self._webview if self._init_subscribed else None
            native = self._native
            self._core = None
            self._webview = None
            self._native = None
            self._failed_subscribed = False
            self._init_subscribed = False
        if core is None and wv is None:
            return

        def _do_detach() -> None:
            if core is not None:
                try:
                    core.ProcessFailed -= self._failed_handler
                except Exception:
                    LOGGER.debug("WebView2 ProcessFailed unsubscribe skipped", exc_info=True)
            if wv is not None:
                try:
                    wv.CoreWebView2InitializationCompleted -= self._init_handler
                except Exception:
                    LOGGER.debug("WebView2 init unsubscribe skipped", exc_info=True)

        if self._run_on_ui is not None and native is not None:
            try:
                dispatched = self._run_on_ui(native, _do_detach)
                if dispatched is not False:
                    return
            except Exception:
                LOGGER.debug("WebViewCrashGuard UI dispose dispatch skipped", exc_info=True)
        _do_detach()
