"""Win32 layered-window auto-fade controller for frameless desktop windows."""

from __future__ import annotations

import logging
import sys
import threading
import time
from typing import TYPE_CHECKING

from spend_app.wealthfront import _wf_attr

if TYPE_CHECKING:
    from spend_app.wealthfront_window import DesktopBridge

LOGGER = logging.getLogger("spend_app.wealthfront_window")


class Win32Fade:
    """The few user32 calls the fader makes, behind one seam so tests can fake them."""

    LWA_ALPHA = 0x02
    WS_EX_LAYERED = 0x00080000
    GWL_EXSTYLE = -20

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._wintypes = wintypes
        windll = getattr(ctypes, "windll", None)
        loader = getattr(ctypes, "LibraryLoader", None)
        if windll is not None and (loader is None or not isinstance(windll, loader)):
            self._u = windll.user32
            return
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.IsWindow.argtypes = [wintypes.HWND]
        u.IsWindow.restype = wintypes.BOOL
        u.IsIconic.argtypes = [wintypes.HWND]
        u.IsIconic.restype = wintypes.BOOL
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsWindowVisible.restype = wintypes.BOOL
        u.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        u.GetCursorPos.restype = wintypes.BOOL
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetWindowRect.restype = wintypes.BOOL
        u.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u.GetAsyncKeyState.restype = ctypes.c_short
        u.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        u.GetWindowLongW.restype = wintypes.LONG
        u.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
        u.SetWindowLongW.restype = wintypes.LONG
        u.SetLayeredWindowAttributes.argtypes = [
            wintypes.HWND,
            wintypes.COLORREF,
            ctypes.c_ubyte,
            wintypes.DWORD,
        ]
        u.SetLayeredWindowAttributes.restype = wintypes.BOOL
        self._u = u

    def is_window(self, hwnd: int) -> bool:
        return bool(self._u.IsWindow(hwnd))

    def is_iconic(self, hwnd: int) -> bool:
        return bool(self._u.IsIconic(hwnd))

    def is_visible(self, hwnd: int) -> bool:
        return bool(self._u.IsWindowVisible(hwnd))

    def cursor_pos(self):
        point = self._wintypes.POINT()
        if not self._u.GetCursorPos(self._ctypes.byref(point)):
            return None
        return point.x, point.y

    def window_rect(self, hwnd: int):
        rect = self._wintypes.RECT()
        if not self._u.GetWindowRect(hwnd, self._ctypes.byref(rect)):
            return None
        return rect.left, rect.top, rect.right, rect.bottom

    def left_button_down(self) -> bool:
        return bool(self._u.GetAsyncKeyState(0x01) & 0x8000)

    def ensure_layered(self, hwnd: int) -> bool:
        try:
            style = self._u.GetWindowLongW(hwnd, self.GWL_EXSTYLE)
            if not (style & self.WS_EX_LAYERED):
                self._u.SetWindowLongW(hwnd, self.GWL_EXSTYLE, style | self.WS_EX_LAYERED)
            return bool(self._u.SetLayeredWindowAttributes(hwnd, 0, 255, self.LWA_ALPHA))
        except OSError:
            return False

    def set_alpha(self, hwnd: int, alpha: int) -> None:
        self._u.SetLayeredWindowAttributes(hwnd, 0, max(0, min(255, int(alpha))), self.LWA_ALPHA)


class FadeTarget:
    """One window the opacity controller fades.

    ``hit_test(point)`` says whether the cursor is over the window's visible
    part (default: its rectangle plus a 4 px margin); ``hold()`` keeps it
    opaque for reasons the cursor cannot tell (a hover card, keyboard focus);
    ``leave_delay`` is how long it stays opaque after the cursor leaves.
    """

    def __init__(self, hwnd_getter, *, hit_test=None, hold=None, leave_delay: float = 0.16,
                 follows_ui_busy: bool = True) -> None:
        self.hwnd_getter = hwnd_getter
        self.hit_test = hit_test
        self.hold = hold
        self.leave_delay = leave_delay
        self.follows_ui_busy = follows_ui_busy
        self.layered_hwnd = 0
        self.alpha = 255.0
        self.shown = False
        self.last_inside_at = 0.0
        self.dragging = False
        self.awake_until = 0.0


class WindowOpacityController:
    """Fades the app's frameless windows when the cursor leaves them (Auto-fade).

    One loop serves every window (the full window and the tab), so there is a
    single set of rules and a single owner of the layered-window calls.
    """

    MARGIN = 4
    FLOOR = 46.0
    CEILING = 235.0

    def __init__(self, bridge: DesktopBridge, hwnd_getter, *, api=None) -> None:
        self._bridge = bridge
        self._api = api
        self._stop = _wf_attr("threading", threading).Event()
        self._thread: threading.Thread | None = None
        # The main window stays opaque while glass is on it: fading the whole
        # window to the idle opacity would wash the blur out. The tab is
        # unaffected, and Auto-fade resumes the moment glass is off.
        self._targets: list[FadeTarget] = [
            FadeTarget(hwnd_getter, hold=self._glass_holds_opaque)
        ]

    def _glass_holds_opaque(self) -> bool:
        return bool(getattr(self._bridge, "glass_active", False))

    @property
    def main(self) -> FadeTarget:
        return self._targets[0]

    def add_target(self, target: FadeTarget) -> FadeTarget:
        self._targets.append(target)
        return target

    def wake(self, seconds: float = 2.5, target: FadeTarget | None = None) -> None:
        """Hold full opacity for a moment, e.g. right after a tray click shows
        the window while the cursor is still over the taskbar."""
        until = _wf_attr("time", time).monotonic() + seconds
        for item in ([target] if target is not None else self._targets[:1]):
            item.awake_until = until

    def start(self) -> None:
        if sys.platform != "win32" or self._thread is not None:
            return
        self._thread = _wf_attr("threading", threading).Thread(
            target=self._run, name="burnrate-opacity", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _win32(self):
        if self._api is None:
            self._api = _wf_attr("Win32Fade", Win32Fade)()
        return self._api

    def _inside(self, target: FadeTarget, api, point) -> bool:
        if target.hit_test is not None:
            return bool(target.hit_test(point))
        rect = api.window_rect(int(target.hwnd_getter() or 0))
        if rect is None:
            return False
        margin = self.MARGIN
        return (rect[0] - margin) <= point[0] <= (rect[2] + margin) and (
            rect[1] - margin
        ) <= point[1] <= (rect[3] + margin)

    def tick_target(self, target: FadeTarget, now: float) -> bool:
        """One pass for one window; True while it is still mid-fade."""
        api = self._win32()
        hwnd = int(target.hwnd_getter() or 0)
        if not hwnd or not api.is_window(hwnd):
            return False
        if api.is_iconic(hwnd) or not api.is_visible(hwnd):
            # Minimized, or hidden to the tray: nothing to fade, no layered
            # calls against a window that is not on screen, and the next time
            # it appears it starts fully opaque.
            target.shown = False
            return False
        if target.layered_hwnd != hwnd:
            if not api.ensure_layered(hwnd):
                return False
            target.layered_hwnd = hwnd
            target.alpha = 255.0
        if not target.shown:
            target.shown = True
            target.alpha = 255.0
            target.last_inside_at = now
            api.set_alpha(hwnd, 255)

        held = bool(target.hold()) if target.hold is not None else False
        if held:
            target.last_inside_at = now  # the fade delay starts when the hold ends
        hovered = True
        point = api.cursor_pos()
        if point is not None:
            inside = self._inside(target, api, point)
            left_down = api.left_button_down()
            if inside and left_down:
                target.dragging = True
            elif not left_down:
                target.dragging = False
            if inside or target.dragging:
                target.last_inside_at = now
                hovered = True
            else:
                hovered = (now - target.last_inside_at) < target.leave_delay

        auto_fade, idle_opacity, ui_busy = self._bridge.opacity_state()
        if (
            not auto_fade
            or (ui_busy and target.follows_ui_busy)
            or hovered
            or held
            or now < target.awake_until
        ):
            goal = 255.0
        else:
            goal = max(self.FLOOR, min(self.CEILING, round(idle_opacity * 255.0)))

        diff = goal - target.alpha
        if abs(diff) >= 0.75:
            # Snappy fade-in on hover (~130ms), silky fade-out on leave (~250ms)
            rate = 0.30 if diff > 0 else 0.15
            step = diff * rate
            if abs(step) < 1.1:
                target.alpha = goal
            else:
                target.alpha += step
            try:
                api.set_alpha(hwnd, max(35, min(255, round(target.alpha))))
            except OSError:
                pass
            return True
        if target.alpha != goal:
            target.alpha = goal
            try:
                api.set_alpha(hwnd, round(goal))
            except OSError:
                pass
        return False

    def tick(self, now: float | None = None) -> float:
        """One pass over every window; returns how long to sleep before the next."""
        now = _wf_attr("time", time).monotonic() if now is None else now
        fading = False
        for target in list(self._targets):
            try:
                fading = self.tick_target(target, now) or fading
            except OSError:
                LOGGER.debug("Fade pass skipped", exc_info=True)
        return 0.016 if fading else 0.055

    def _run(self) -> None:
        try:
            import ctypes  # noqa: F401 -- Win32Fade needs it; stop quietly where it is missing
        except ImportError:
            return
        while not self._stop.is_set():
            self._stop.wait(self.tick())
