"""Tests for the optional native glass (Windows Acrylic) window feature.

Completely hermetic: no real window, no real registry, and no real DWM calls.
"""

from __future__ import annotations

import itertools
import json
import sys
import threading
import time
import types

import pytest

from spend_app import native_geometry, native_glass
from spend_app import wealthfront_window as host_module
from spend_app.native_desktop import DemoClient
from spend_app.native_prefs import PreferenceStore, store_for
from spend_app.wealthfront_window import (
    DARK_BACKGROUND,
    HOST_PAGE_METHODS,
    LIGHT_BACKGROUND,
    DesktopBridge,
    WindowHost,
    apply_glass_pref,
    glass_for_first_paint,
    load_ui_html,
)


@pytest.fixture(autouse=True)
def _hermetic_host_win32(monkeypatch):
    """Keep all WindowHost/DesktopBridge tests free of real DWM and registry calls."""
    monkeypatch.setattr(host_module, "_set_theme_chrome", lambda *_a, **_k: None)
    monkeypatch.setattr(host_module, "system_prefers_dark", lambda: False)


class FakeGlass:
    """In-memory replacement for native_glass.GlassController."""

    def __init__(
        self,
        *,
        apply_ok: bool = True,
        active: bool = False,
        failed: bool = False,
        pending: bool = False,
        event_log: list[tuple[str, object]] | None = None,
    ) -> None:
        self.apply_ok = apply_ok
        self.active = active
        self.failed = failed
        self.pending = pending
        self.calls: list[tuple[str, object]] = []
        self.event_log = event_log
        self.watched_callback = None

    def reset_failure(self) -> None:
        self.calls.append(("reset_failure", None))
        self.failed = False

    def apply(self, background: str, hwnd: int | None = None) -> bool:
        self.calls.append(("apply", background))
        if self.event_log is not None:
            self.event_log.append(("apply", background))
        if self.apply_ok:
            self.active = True
            self.failed = False
            return True
        self.active = False
        self.failed = True
        return False

    def remove(self, background: str, hwnd: int | None = None) -> bool:
        self.calls.append(("remove", background))
        if self.event_log is not None:
            self.event_log.append(("remove", background))
        self.active = False
        self.failed = False
        return True

    def reassert_backdrop(self) -> bool:
        self.calls.append(("reassert_backdrop", None))
        if self.event_log is not None:
            self.event_log.append(("reassert_backdrop", None))
        return self.active

    def watch(self, callback) -> None:
        self.calls.append(("watch", callback))
        self.watched_callback = callback

    def unwatch(self) -> None:
        self.calls.append(("unwatch", None))
        self.watched_callback = None

    def dispose(self) -> None:
        self.calls.append(("dispose", None))
        self.watched_callback = None
        self.active = False


class FakeHandle:
    def __init__(self, value: int = 1234) -> None:
        self._value = value

    def ToInt64(self) -> int:
        return self._value


class FakeWebView:
    def __init__(self, default_bg: object = "orig-webview-bg") -> None:
        self.DefaultBackgroundColor = default_bg


class FakeNative:
    def __init__(self, hwnd: int = 1234, *, with_webview: bool = True) -> None:
        self.Handle = FakeHandle(hwnd)
        self.IsDisposed = False
        self.IsHandleCreated = True
        self.InvokeRequired = False
        self.BackColor = "initial"
        self.webview = FakeWebView() if with_webview else None
        self.invalidated: list[bool] = []
        self.invalidate_error: Exception | None = None

    def Invalidate(self, children: bool = False) -> None:
        self.invalidated.append(children)
        if self.invalidate_error is not None:
            raise self.invalidate_error


class FakeWindow:
    def __init__(
        self,
        *,
        with_native: bool = True,
        hwnd: int = 1234,
        with_webview: bool = True,
    ) -> None:
        self.calls: list[str] = []
        self.native = (
            FakeNative(hwnd=hwnd, with_webview=with_webview) if with_native else None
        )

    def hide(self) -> None:
        self.calls.append("hide")

    def show(self) -> None:
        self.calls.append("show")

    def destroy(self) -> None:
        self.calls.append("destroy")


class FakeTracker:
    def flush(self) -> None:
        pass

    def disable(self) -> None:
        pass


class FakeOpacity:
    def __init__(self) -> None:
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True

    def wake(self) -> None:
        pass


class FakeThunk:
    def __init__(self, fn) -> None:
        self.fn = fn

    def __call__(self, *args):
        return self.fn(*args)


class FakeWin32:
    """Recording fake for native_glass._Win32."""

    def __init__(self) -> None:
        self.user32_calls: list[tuple[str, tuple]] = []
        self.comctl32_calls: list[tuple[str, tuple]] = []
        self.dword_sets: list[tuple[int, int, int]] = []
        self.dword_gets: list[tuple[int, int]] = []
        self.extend_calls: list[tuple[int, int]] = []
        self.foreground_calls: list[int] = []
        self.thunk_creations = 0

        self.set_subclass_ok = True
        self.remove_subclass_ok = True
        self.remove_subclass_error: Exception | None = None
        self.extend_frame_rc: int | dict[int, int] = 0
        self.set_dword_rc = 0
        self.get_dword_value: int | None = 1
        self.foreground = True
        self.def_proc_return = 42

        outer = self

        class User32:
            @staticmethod
            def SetWindowPos(*args):
                outer.user32_calls.append(("SetWindowPos", args))
                return 1

            @staticmethod
            def SendMessageW(*args):
                outer.user32_calls.append(("SendMessageW", args))
                return 0

        class Comctl32:
            @staticmethod
            def SetWindowSubclass(*args):
                outer.comctl32_calls.append(("SetWindowSubclass", args))
                return outer.set_subclass_ok

            @staticmethod
            def RemoveWindowSubclass(*args):
                outer.comctl32_calls.append(("RemoveWindowSubclass", args))
                if outer.remove_subclass_error is not None:
                    raise outer.remove_subclass_error
                return outer.remove_subclass_ok

            @staticmethod
            def DefSubclassProc(*args):
                outer.comctl32_calls.append(("DefSubclassProc", args))
                return outer.def_proc_return

        self.user32 = User32()
        self.comctl32 = Comctl32()

    def SubclassProc(self, fn) -> FakeThunk:
        self.thunk_creations += 1
        return FakeThunk(fn)

    def set_dword(self, hwnd: int, attribute: int, value: int) -> int:
        self.dword_sets.append((hwnd, attribute, value))
        return self.set_dword_rc

    def get_dword(self, hwnd: int, attribute: int) -> int | None:
        self.dword_gets.append((hwnd, attribute))
        return self.get_dword_value

    def extend_frame(self, hwnd: int, margin: int) -> int:
        self.extend_calls.append((hwnd, margin))
        if isinstance(self.extend_frame_rc, dict):
            return self.extend_frame_rc.get(margin, 0)
        return self.extend_frame_rc

    def is_foreground(self, hwnd: int) -> bool:
        self.foreground_calls.append(hwnd)
        return self.foreground


class FakeEventHook:
    def __init__(self) -> None:
        self.handlers: list = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        self.handlers.remove(handler)
        return self


def install_fake_dotnet(monkeypatch) -> tuple[list[str], FakeEventHook]:
    seen_html: list[str] = []

    class Color:
        Transparent = "color:Transparent"
        Black = "color:Black"

    class Translator:
        @staticmethod
        def FromHtml(color: str) -> str:
            seen_html.append(color)
            return f"color:{color}"

    drawing = types.ModuleType("System.Drawing")
    drawing.Color = Color
    drawing.ColorTranslator = Translator
    system = types.ModuleType("System")
    system.Drawing = drawing

    event_hook = FakeEventHook()

    class SystemEvents:
        UserPreferenceChanged = event_hook

    win32_ns = types.ModuleType("Microsoft.Win32")
    win32_ns.SystemEvents = SystemEvents
    microsoft = types.ModuleType("Microsoft")
    microsoft.Win32 = win32_ns

    monkeypatch.setitem(sys.modules, "System", system)
    monkeypatch.setitem(sys.modules, "System.Drawing", drawing)
    monkeypatch.setitem(sys.modules, "Microsoft", microsoft)
    monkeypatch.setitem(sys.modules, "Microsoft.Win32", win32_ns)
    return seen_html, event_hook


def make_host(
    tmp_path,
    *,
    glass: FakeGlass | None = None,
    with_native: bool = True,
    replace_glass: bool = True,
) -> tuple[DesktopBridge, WindowHost, FakeWindow, object]:
    prefs = tmp_path / "native-window.json"
    bridge = DesktopBridge(DemoClient(), preferences=prefs, demo=True)
    window = FakeWindow(with_native=with_native)
    host = WindowHost(
        window,
        bridge,
        [1234],
        opacity=FakeOpacity(),
        tracker=FakeTracker(),
        saved_geometry=None,
        tray_enabled=False,
        alerts_enabled=False,
        updates_enabled=False,
        store=PreferenceStore(prefs),
        icon_path=None,
    )
    if replace_glass:
        host.glass = glass if glass is not None else FakeGlass()
    bridge._attach_host(host)
    return bridge, host, window, host.glass


# --- support & state dict ----------------------------------------------------


def test_state_dict_shapes_and_coerces_values():
    assert native_glass.state_dict(1, 1, 0) == {
        "enabled": True,
        "supported": True,
        "active": False,
        "reason": "",
        "rev": 0,
    }
    assert native_glass.state_dict(
        True, False, False, native_glass.REASON_NOT_WINDOWS, rev=7
    ) == {
        "enabled": True,
        "supported": False,
        "active": False,
        "reason": "not-windows",
        "rev": 7,
    }
    assert native_glass.REASON_NOT_WINDOWS == "not-windows"
    assert native_glass.REASON_TOO_OLD == "windows-too-old"
    assert native_glass.REASON_TRANSPARENCY_OFF == "transparency-off"
    assert native_glass.REASON_APPLY_FAILED == "apply-failed"
    assert native_glass.REASON_PENDING == "pending"


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (
            {"platform": "linux", "build": 26100, "transparency": True},
            (False, "not-windows"),
        ),
        (
            {"platform": "darwin", "build": 26100, "transparency": True},
            (False, "not-windows"),
        ),
        (
            {"platform": "win32", "build": 22620, "transparency": True},
            (False, "windows-too-old"),
        ),
        (
            {"platform": "win32", "build": 19045, "transparency": False},
            (False, "windows-too-old"),
        ),
        (
            {"platform": "win32", "build": 22621, "transparency": False},
            (False, "transparency-off"),
        ),
        ({"platform": "win32", "build": 22621, "transparency": True}, (True, "")),
        ({"platform": "win32", "build": 26100, "transparency": True}, (True, "")),
    ],
)
def test_check_support_handles_platform_build_and_transparency(kwargs, expected):
    assert native_glass.check_support(**kwargs) == expected


def test_check_support_handles_unreadable_windows_build(monkeypatch):
    def boom() -> int:
        raise OSError("no version")

    monkeypatch.setattr(native_glass, "_windows_build", boom)
    assert native_glass.check_support(platform="win32", transparency=True) == (
        False,
        "windows-too-old",
    )


def test_transparency_registry_values_including_none_and_missing(monkeypatch):
    class FakeKey:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    fake_winreg = types.ModuleType("winreg")
    fake_winreg.HKEY_CURRENT_USER = object()
    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)

    for value, expected_supported, expected_reason in (
        (0, False, "transparency-off"),
        (1, True, ""),
        (None, True, ""),
    ):
        fake_winreg.OpenKey = lambda *_a, **_k: FakeKey()
        fake_winreg.QueryValueEx = lambda *_a, v=value: (v, 4)
        assert native_glass.check_support(platform="win32", build=22621) == (
            expected_supported,
            expected_reason,
        )

    def missing_key(*_a, **_k):
        raise FileNotFoundError("no personalize key")

    fake_winreg.OpenKey = missing_key
    assert native_glass.check_support(platform="win32", build=22621) == (True, "")

    monkeypatch.setitem(sys.modules, "winreg", None)
    assert native_glass.check_support(platform="win32", build=22621) == (True, "")


# --- real GlassController ----------------------------------------------------


class _WindowsSys:
    """`sys` as native_glass sees it on Windows; all else is the real module."""

    platform = "win32"

    def __getattr__(self, name):
        return getattr(sys, name)


def _make_controller(
    monkeypatch,
    *,
    hwnd: int = 777,
    native_backdrop=None,
    on_late_change=None,
    defer_ui: bool = False,
):
    seen_html, event_hook = install_fake_dotnet(monkeypatch)
    fake_api = FakeWin32()
    # The controller is inert off Windows. These tests drive it against the fake
    # Win32 layer, so they must behave the same on the Linux and macOS CI jobs:
    # native_glass sees a Windows `sys`, while the real `sys.platform` (and with
    # it pytest and every other module) is left alone.
    monkeypatch.setattr(native_glass, "sys", _WindowsSys())
    deferred: list = []
    if defer_ui:
        monkeypatch.setattr(
            native_glass, "run_on_ui", lambda _n, fn: deferred.append(fn)
        )
    else:
        monkeypatch.setattr(native_glass, "run_on_ui", lambda _n, fn: fn())
    window = FakeWindow(hwnd=hwnd)
    controller = native_glass.GlassController(
        window,
        lambda: hwnd,
        native_backdrop=native_backdrop,
        on_late_change=on_late_change,
        api_factory=lambda: fake_api,
    )
    return controller, window, fake_api, seen_html, event_hook, deferred


def test_controller_apply_and_repeat_apply_preserve_original_webview_bg_and_reuse_thunk(
    monkeypatch,
):
    late_calls: list[str] = []
    controller, window, api, _html, _events, _deferred = _make_controller(
        monkeypatch, on_late_change=lambda: late_calls.append("late")
    )

    assert controller.apply(DARK_BACKGROUND) is True
    assert controller.active is True
    assert controller.failed is False
    assert controller._thunk is not None
    first_thunk = controller._thunk
    assert window.native.webview.DefaultBackgroundColor == "color:Transparent"
    assert window.native.BackColor == "color:Black"
    assert api.extend_calls == [(777, -1)]
    assert api.dword_sets == [
        (777, native_glass.DWMWA_SYSTEMBACKDROP_TYPE, native_glass.DWMSBT_ACRYLIC)
    ]
    assert api.comctl32_calls == [
        ("SetWindowSubclass", (777, first_thunk, native_glass.SUBCLASS_ID, 0))
    ]
    assert api.user32_calls == [
        ("SendMessageW", (777, native_glass.WM_NCACTIVATE, 1, 0))
    ]

    # Repeat apply must not overwrite the saved original DefaultBackgroundColor.
    assert controller.apply(DARK_BACKGROUND) is True
    assert controller.active is True
    assert len(api.comctl32_calls) == 1  # already hooked on same hwnd
    assert late_calls == []  # did not time out -> no late notification

    assert controller.remove(LIGHT_BACKGROUND) is True
    assert window.native.webview.DefaultBackgroundColor == "orig-webview-bg"
    assert controller._thunk is first_thunk

    # Second apply after remove reuses the exact same lifetime thunk object.
    api.comctl32_calls.clear()
    assert controller.apply(DARK_BACKGROUND) is True
    assert api.thunk_creations == 1
    assert api.comctl32_calls == [
        ("SetWindowSubclass", (777, first_thunk, native_glass.SUBCLASS_ID, 0))
    ]
    assert api.comctl32_calls[0][1][1] is first_thunk


def test_controller_remove_undoes_all_steps_and_uses_native_backdrop(monkeypatch):
    controller, window, api, seen_html, _events, _deferred = _make_controller(
        monkeypatch, native_backdrop=lambda: 2
    )
    assert controller.apply(DARK_BACKGROUND) is True
    thunk = controller._thunk
    api.user32_calls.clear()
    api.comctl32_calls.clear()
    api.dword_sets.clear()
    api.extend_calls.clear()
    api.foreground = False

    assert controller.remove(LIGHT_BACKGROUND) is True
    assert controller.active is False
    assert controller.failed is False
    assert controller._thunk is thunk
    assert api.comctl32_calls[0][0] == "RemoveWindowSubclass"
    assert api.dword_sets == [(777, native_glass.DWMWA_SYSTEMBACKDROP_TYPE, 2)]
    assert api.extend_calls == [(777, native_glass.SHADOW_MARGIN)]
    assert seen_html == [LIGHT_BACKGROUND]
    assert window.native.BackColor == f"color:{LIGHT_BACKGROUND}"
    assert window.native.webview.DefaultBackgroundColor == "orig-webview-bg"
    assert (
        "SendMessageW",
        (777, native_glass.WM_NCACTIVATE, 0, 0),
    ) in api.user32_calls
    assert ("SetWindowPos", (777, None, 0, 0, 0, 0, 0x0037)) in api.user32_calls
    assert window.native.invalidated == [True]


def test_controller_apply_failure_rolls_back_and_sets_failed(monkeypatch):
    controller, window, api, seen_html, _events, _deferred = _make_controller(
        monkeypatch
    )
    api.extend_frame_rc = {-1: 1, native_glass.SHADOW_MARGIN: 0}

    assert controller.apply(LIGHT_BACKGROUND) is False
    assert controller.failed is True
    assert controller.active is False
    assert seen_html == [LIGHT_BACKGROUND]
    assert window.native.BackColor == f"color:{LIGHT_BACKGROUND}"
    assert window.native.webview.DefaultBackgroundColor == "orig-webview-bg"
    assert api.extend_calls == [(777, -1), (777, native_glass.SHADOW_MARGIN)]


def test_controller_remove_partial_dwm_failure_keeps_active_true_and_runs_other_steps(
    monkeypatch,
):
    controller, window, api, seen_html, _events, _deferred = _make_controller(
        monkeypatch, native_backdrop=lambda: 1
    )
    assert controller.apply(DARK_BACKGROUND) is True
    api.comctl32_calls.clear()
    api.dword_sets.clear()
    api.extend_calls.clear()
    api.user32_calls.clear()

    # Failing extend_frame return code fails the frame step, keeping active=True,
    # while unhook, backdrop, colours, and repaint still execute.
    api.extend_frame_rc = {native_glass.SHADOW_MARGIN: 1}
    assert controller.remove(LIGHT_BACKGROUND) is False
    assert controller.active is True
    assert any(name == "RemoveWindowSubclass" for name, _ in api.comctl32_calls)
    assert api.dword_sets == [(777, native_glass.DWMWA_SYSTEMBACKDROP_TYPE, 1)]
    assert api.extend_calls == [(777, native_glass.SHADOW_MARGIN)]
    assert seen_html == [LIGHT_BACKGROUND]
    assert ("SetWindowPos", (777, None, 0, 0, 0, 0, 0x0037)) in api.user32_calls
    assert window.native.invalidated == [True]

    # Failing set_dword return code during remove also counts as failure.
    assert controller.apply(DARK_BACKGROUND) is True
    api.extend_frame_rc = 0
    api.set_dword_rc = 1
    assert controller.remove(LIGHT_BACKGROUND) is False
    assert controller.active is True


def test_controller_remove_repaint_is_best_effort(monkeypatch):
    controller, window, api, seen_html, _events, _deferred = _make_controller(
        monkeypatch, native_backdrop=lambda: 1
    )
    assert controller.apply(DARK_BACKGROUND) is True
    api.comctl32_calls.clear()
    api.dword_sets.clear()
    api.extend_calls.clear()

    window.native.invalidate_error = RuntimeError("repaint boom")
    assert controller.remove(LIGHT_BACKGROUND) is True
    assert controller.active is False
    assert seen_html == [LIGHT_BACKGROUND]
    assert window.native.BackColor == f"color:{LIGHT_BACKGROUND}"
    assert window.native.webview.DefaultBackgroundColor == "orig-webview-bg"
    assert api.dword_sets == [(777, native_glass.DWMWA_SYSTEMBACKDROP_TYPE, 1)]
    assert api.extend_calls == [(777, native_glass.SHADOW_MARGIN)]


def test_controller_frame_procedure_rewrites_ncactivate_and_handles_ncdestroy_and_errors(
    monkeypatch,
):
    controller, _window, api, _html, _events, _deferred = _make_controller(monkeypatch)
    assert controller.apply(DARK_BACKGROUND) is True
    thunk = controller._thunk
    assert thunk is not None
    api.comctl32_calls.clear()

    # WM_NCACTIVATE with wparam=0 becomes 1
    res = controller._frame_procedure(
        777, native_glass.WM_NCACTIVATE, 0, 99, native_glass.SUBCLASS_ID, 0
    )
    assert res == api.def_proc_return
    assert api.comctl32_calls[-1] == (
        "DefSubclassProc",
        (777, native_glass.WM_NCACTIVATE, 1, 99),
    )

    # wparam=1 and other messages pass through unchanged
    controller._frame_procedure(
        777, native_glass.WM_NCACTIVATE, 1, 0, native_glass.SUBCLASS_ID, 0
    )
    assert api.comctl32_calls[-1] == (
        "DefSubclassProc",
        (777, native_glass.WM_NCACTIVATE, 1, 0),
    )
    controller._frame_procedure(777, 0x000F, 5, 6, native_glass.SUBCLASS_ID, 0)
    assert api.comctl32_calls[-1] == ("DefSubclassProc", (777, 0x000F, 5, 6))

    # Exception inside RemoveWindowSubclass still falls through to DefSubclassProc
    api.remove_subclass_error = RuntimeError("comctl32 exploded")
    res_err = controller._frame_procedure(
        777, native_glass.WM_NCDESTROY, 0, 0, native_glass.SUBCLASS_ID, 0
    )
    assert res_err == api.def_proc_return
    assert api.comctl32_calls[-1] == (
        "DefSubclassProc",
        (777, native_glass.WM_NCDESTROY, 0, 0),
    )
    assert controller._thunk is thunk

    # WM_NCDESTROY removes subclass with shared thunk and clears _subclassed_hwnd
    # without dropping _thunk.
    api.remove_subclass_error = None
    api.remove_subclass_ok = True
    controller._frame_procedure(
        777, native_glass.WM_NCDESTROY, 0, 0, native_glass.SUBCLASS_ID, 0
    )
    assert controller._thunk is thunk
    assert controller._subclassed_hwnd == 0
    assert any(
        name == "RemoveWindowSubclass"
        and args == (777, thunk, native_glass.SUBCLASS_ID)
        for name, args in api.comctl32_calls
    )

    # Re-hook reuses thunk and WM_NCDESTROY keeps thunk even if RemoveWindowSubclass returns False.
    controller._hook(777)
    assert controller._thunk is thunk
    api.remove_subclass_ok = False
    controller._frame_procedure(
        777, native_glass.WM_NCDESTROY, 0, 0, native_glass.SUBCLASS_ID, 0
    )
    assert controller._subclassed_hwnd == 0
    assert controller._thunk is thunk


def test_controller_unhook_failure_keeps_shared_thunk_and_skips_frame_state(
    monkeypatch,
):
    controller, _window, api, _html, _events, _deferred = _make_controller(monkeypatch)
    assert controller.apply(DARK_BACKGROUND) is True
    thunk = controller._thunk
    api.remove_subclass_ok = False
    api.user32_calls.clear()

    controller._unhook(777)
    assert controller._thunk is thunk
    assert controller._subclassed_hwnd == 0
    assert api.user32_calls == []  # did not send frame state when unhook failed


def test_controller_timeout_sets_pending_and_notifies_once_on_late_completion(
    monkeypatch,
):
    late_calls: list[bool] = []
    controller, _window, _api, _html, _events, deferred = _make_controller(
        monkeypatch,
        defer_ui=True,
        on_late_change=lambda: late_calls.append(controller.active),
    )
    monkeypatch.setattr(native_glass.GlassController._on_ui, "__defaults__", (0.02,))

    assert controller.pending is False
    assert controller.apply(DARK_BACKGROUND) is None
    assert len(deferred) == 1
    assert controller.pending is True
    assert controller.active is False
    assert late_calls == []

    # Running the deferred work later clears pending, updates state, and triggers on_late_change once.
    deferred[0]()
    assert controller.pending is False
    assert controller.active is True
    assert controller.failed is False
    assert late_calls == [True]


def test_controller_deferred_apply_then_queued_remove_ends_removed_in_fifo_order(
    monkeypatch,
):
    late_calls: list[tuple[bool, bool]] = []
    controller, window, _api, _html, _events, deferred = _make_controller(
        monkeypatch,
        defer_ui=True,
        on_late_change=lambda: late_calls.append(
            (controller.active, controller.pending)
        ),
    )
    monkeypatch.setattr(native_glass.GlassController._on_ui, "__defaults__", (0.02,))

    assert controller.apply(DARK_BACKGROUND) is None
    assert controller.pending is True
    assert controller.remove(LIGHT_BACKGROUND) is None
    assert controller.pending is True
    assert len(deferred) == 2

    # Run deferred work in FIFO order: apply then remove.
    deferred[0]()
    assert controller.active is True
    assert controller.pending is True

    deferred[1]()
    assert controller.active is False
    assert controller.pending is False
    assert controller.failed is False
    assert window.native.BackColor == f"color:{LIGHT_BACKGROUND}"
    assert window.native.webview.DefaultBackgroundColor == "orig-webview-bg"
    assert len(late_calls) == 2


def test_controller_watch_unwatch_and_dispose_with_zero_hwnd(monkeypatch):
    controller, _window, _api, _html, event_hook, _deferred = _make_controller(
        monkeypatch, hwnd=0
    )
    seen: list[str] = []

    def flaky_callback() -> None:
        seen.append("called")
        if len(seen) == 1:
            raise RuntimeError("boom inside callback")

    controller.watch(flaky_callback)
    controller.watch(flaky_callback)  # idempotent
    assert len(event_hook.handlers) == 1

    # Handler swallows callback exceptions.
    event_hook.handlers[0](None, None)
    event_hook.handlers[0](None, None)
    assert seen == ["called", "called"]

    controller.unwatch()
    assert event_hook.handlers == []

    # dispose() with hwnd 0 still unwatches.
    controller.watch(flaky_callback)
    assert len(event_hook.handlers) == 1
    controller.dispose()
    assert event_hook.handlers == []
    assert controller.active is False


def test_controller_dispose_resets_pending(monkeypatch):
    controller, _window, _api, _html, _events, deferred = _make_controller(
        monkeypatch, defer_ui=True
    )
    monkeypatch.setattr(native_glass.GlassController._on_ui, "__defaults__", (0.02,))

    assert controller.apply(DARK_BACKGROUND) is None
    assert len(deferred) == 1
    assert controller.pending is True

    controller.dispose()
    assert controller.pending is False
    assert controller.active is False


def test_controller_reassert_backdrop_only_acts_while_active(monkeypatch):
    controller, _window, api, _html, _events, _deferred = _make_controller(monkeypatch)
    assert controller.reassert_backdrop() is False
    assert api.dword_sets == []

    assert controller.apply(DARK_BACKGROUND) is True
    api.dword_sets.clear()
    assert controller.reassert_backdrop() is True
    assert api.dword_sets == [
        (777, native_glass.DWMWA_SYSTEMBACKDROP_TYPE, native_glass.DWMSBT_ACRYLIC)
    ]

    api.set_dword_rc = 1
    assert controller.reassert_backdrop() is False


def test_glass_controller_without_handle_is_inert():
    controller = native_glass.GlassController(FakeWindow(), lambda: 0)
    assert controller.active is False
    assert controller.failed is False
    assert controller.pending is False
    assert controller.apply(DARK_BACKGROUND) is False
    assert controller.remove(LIGHT_BACKGROUND) is False
    controller.dispose()
    assert controller.active is False


# --- DesktopBridge -----------------------------------------------------------


def test_bridge_glass_preference_defaults_persists_and_preserves_siblings(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(native_glass, "check_support", lambda: (True, ""))
    prefs = tmp_path / "native-window.json"
    prefs.write_text(
        json.dumps({"autoFade": False, "futureKey": {"a": 1}}), encoding="utf-8"
    )
    store = store_for(prefs)
    store.update({"window": {"x": 10}})

    bridge = DesktopBridge(DemoClient(), preferences=prefs, demo=True)
    assert bridge.glass_enabled is False
    assert bridge.glass_active is False
    initial_glass = bridge.get_initial_state()["glass"]
    assert initial_glass == {
        "enabled": False,
        "supported": True,
        "active": False,
        "reason": "",
        "rev": 1,
    }

    res = bridge.set_glass_window(True)
    assert res == {
        "ok": True,
        "glass": {
            "enabled": True,
            "supported": True,
            "active": False,
            "reason": "",
            "rev": 2,
        },
    }
    assert res["glass"]["rev"] > initial_glass["rev"]
    saved = json.loads(prefs.read_text(encoding="utf-8"))
    assert saved["glassWindow"] is True
    assert saved["autoFade"] is False
    assert saved["futureKey"] == {"a": 1}
    assert saved["window"] == {"x": 10}

    reloaded = DesktopBridge(DemoClient(), preferences=prefs, demo=True)
    assert reloaded.glass_enabled is True
    assert reloaded.get_initial_state()["glass"]["enabled"] is True


def test_bridge_glass_state_reads_controller_and_clamps_when_unsupported(
    tmp_path, monkeypatch
):
    support = [True, ""]
    monkeypatch.setattr(native_glass, "check_support", lambda: tuple(support))
    bridge, host, _window, fake_glass = make_host(tmp_path)

    bridge._glass_enabled = True
    fake_glass.active = False
    fake_glass.failed = True
    assert bridge.glass_active is False
    s1 = bridge.glass_state()
    assert s1 == {
        "enabled": True,
        "supported": True,
        "active": False,
        "reason": "apply-failed",
        "rev": 1,
    }

    fake_glass.active = True
    fake_glass.failed = False
    assert bridge.glass_active is True
    s2 = bridge.glass_state()
    assert s2["active"] is True
    assert s2["rev"] > s1["rev"]

    support[:] = [False, "transparency-off"]
    s3 = bridge.glass_state()
    assert s3 == {
        "enabled": True,
        "supported": False,
        "active": False,
        "reason": "transparency-off",
        "rev": 3,
    }
    assert s3["rev"] > s2["rev"]
    assert host.glass is fake_glass


def test_bridge_set_glass_window_serialises_concurrent_calls(tmp_path, monkeypatch):
    monkeypatch.setattr(native_glass, "check_support", lambda: (True, ""))
    prefs = tmp_path / "native-window.json"
    bridge = DesktopBridge(DemoClient(), preferences=prefs, demo=True)

    probe_lock = threading.Lock()
    state = {"in_flight": 0, "max_concurrent": 0, "order": []}
    controller = FakeGlass()

    class SerialStubHost:
        def __init__(self) -> None:
            self.glass = controller

        def set_glass(self, enabled: bool) -> None:
            with probe_lock:
                state["in_flight"] += 1
                state["max_concurrent"] = max(
                    state["max_concurrent"], state["in_flight"]
                )
            try:
                time.sleep(0.03)
                if enabled:
                    controller.apply(LIGHT_BACKGROUND)
                else:
                    controller.remove(LIGHT_BACKGROUND)
                with probe_lock:
                    state["order"].append(enabled)
            finally:
                with probe_lock:
                    state["in_flight"] -= 1

    bridge._attach_host(SerialStubHost())
    barrier = threading.Barrier(2)
    results: dict[bool, dict] = {}

    def worker(enabled: bool) -> None:
        barrier.wait(timeout=2.0)
        results[enabled] = bridge.set_glass_window(enabled)

    t_on = threading.Thread(target=worker, args=(True,))
    t_off = threading.Thread(target=worker, args=(False,))
    t_on.start()
    t_off.start()
    t_on.join(timeout=3.0)
    t_off.join(timeout=3.0)

    assert state["max_concurrent"] == 1
    assert len(state["order"]) == 2
    first, last = state["order"][0], state["order"][-1]
    assert bridge.glass_enabled is last
    assert controller.active is last
    final_state = bridge.glass_state()
    assert final_state["enabled"] == final_state["active"] == last
    assert json.loads(prefs.read_text(encoding="utf-8"))["glassWindow"] is last
    assert (
        results[first]["glass"]["rev"]
        < results[last]["glass"]["rev"]
        < final_state["rev"]
    )
    assert {k: v for k, v in results[last]["glass"].items() if k != "rev"} == {
        k: v for k, v in final_state.items() if k != "rev"
    }


def test_bridge_glass_rev_is_strictly_increasing_and_unique_under_concurrency(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(native_glass, "check_support", lambda: (True, ""))
    bridge, _host, _window, _glass = make_host(tmp_path)

    r_init = bridge.get_initial_state()["glass"]["rev"]
    r_toggle = bridge.set_glass_window(True)["glass"]["rev"]
    r_after = bridge.glass_state()["rev"]
    assert 0 < r_init < r_toggle < r_after

    worker_count = 6
    calls_per_worker = 15
    barrier = threading.Barrier(worker_count)
    per_thread_revs: list[list[int]] = [[] for _ in range(worker_count)]

    def worker(idx: int) -> None:
        barrier.wait(timeout=2.0)
        for step in range(calls_per_worker):
            if step % 3 == 0:
                rev = bridge.set_glass_window(step % 2 == 0)["glass"]["rev"]
            else:
                rev = bridge.glass_state()["rev"]
            per_thread_revs[idx].append(rev)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(worker_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    all_revs: list[int] = []
    for revs in per_thread_revs:
        assert len(revs) == calls_per_worker
        assert all(a < b for a, b in itertools.pairwise(revs))
        all_revs.extend(revs)

    assert len(set(all_revs)) == worker_count * calls_per_worker
    assert min(all_revs) > r_after

    toggle_res = bridge.set_glass_window(False)
    after_toggle = bridge.glass_state()
    assert after_toggle["rev"] > toggle_res["glass"]["rev"] > max(all_revs)


def test_bridge_glass_state_pending_reason_precedence_and_controller_timeout_transition(
    tmp_path, monkeypatch
):
    support = [True, ""]
    monkeypatch.setattr(native_glass, "check_support", lambda: tuple(support))
    bridge, _host, _window, fake_glass = make_host(tmp_path / "fake")

    # Enabled + supported + pending + not active + not failed -> "pending".
    bridge._glass_enabled = True
    fake_glass.active = False
    fake_glass.failed = False
    fake_glass.pending = True
    assert bridge.glass_state()["reason"] == "pending"

    # Failed wins over pending.
    fake_glass.failed = True
    assert bridge.glass_state()["reason"] == "apply-failed"

    # Unsupported keeps its own reason even when pending is True.
    fake_glass.failed = False
    support[:] = [False, "transparency-off"]
    assert bridge.glass_state()["reason"] == "transparency-off"

    # Disabled keeps an empty reason even when pending is True.
    support[:] = [True, ""]
    bridge._glass_enabled = False
    assert bridge.glass_state()["reason"] == ""

    # End-to-end with a real GlassController timing out on UI thread, then completing.
    bridge_r, host_r, _w_r, _fake_r = make_host(tmp_path / "real")
    pushed: list[tuple[str, tuple]] = []
    pushed_ev = threading.Event()

    def record_push(method: str, *args) -> None:
        pushed.append((method, args))
        pushed_ev.set()

    bridge_r.call_page = record_push
    controller, _ctrl_win, _api, _html, _events, deferred = _make_controller(
        monkeypatch,
        hwnd=1234,
        defer_ui=True,
        on_late_change=host_r.push_glass_async,
    )
    host_r.glass = controller
    monkeypatch.setattr(native_glass.GlassController._on_ui, "__defaults__", (0.02,))

    res = bridge_r.set_glass_window(True)
    assert res["glass"]["enabled"] is True
    assert res["glass"]["supported"] is True
    assert res["glass"]["active"] is False
    assert res["glass"]["reason"] == "pending"
    assert len(deferred) == 1

    deferred[0]()
    assert controller.pending is False
    assert controller.active is True
    assert pushed_ev.wait(timeout=2.0)

    after = bridge_r.glass_state()
    assert after["enabled"] is True
    assert after["supported"] is True
    assert after["active"] is True
    assert after["reason"] == ""
    assert after["rev"] > pushed[-1][1][0]["rev"] > res["glass"]["rev"]


# --- WindowHost --------------------------------------------------------------


def test_host_set_glass_supported_success_and_disable_including_pending(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(host_module.native_glass, "check_support", lambda: (True, ""))
    bridge, host, _window, fake_glass = make_host(tmp_path)
    bridge.set_theme("dark")

    res_on = bridge.set_glass_window(True)
    assert ("apply", DARK_BACKGROUND) in fake_glass.calls
    assert fake_glass.watched_callback == host._on_system_change
    assert fake_glass.active is True
    assert res_on["glass"] == {
        "enabled": True,
        "supported": True,
        "active": True,
        "reason": "",
        "rev": 1,
    }

    bridge.set_theme("light")
    res_off = bridge.set_glass_window(False)
    assert ("unwatch", None) in fake_glass.calls
    assert ("reset_failure", None) in fake_glass.calls
    assert ("remove", LIGHT_BACKGROUND) in fake_glass.calls
    assert fake_glass.watched_callback is None
    assert fake_glass.active is False
    assert res_off["glass"] == {
        "enabled": False,
        "supported": True,
        "active": False,
        "reason": "",
        "rev": 2,
    }

    # Disabling while already inactive and not pending does not call remove again.
    call_count = len(fake_glass.calls)
    host.set_glass(False)
    assert fake_glass.calls[call_count:] == [
        ("unwatch", None),
        ("reset_failure", None),
    ]

    # Disabling while pending=True and active=False must still call remove.
    fake_glass.pending = True
    fake_glass.active = False
    call_count = len(fake_glass.calls)
    host.set_glass(False)
    assert fake_glass.calls[call_count:] == [
        ("unwatch", None),
        ("reset_failure", None),
        ("remove", LIGHT_BACKGROUND),
    ]


def test_host_set_glass_apply_failure_records_apply_failed_and_clears_on_off(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(host_module.native_glass, "check_support", lambda: (True, ""))
    bridge, host, _window, fake_glass = make_host(
        tmp_path, glass=FakeGlass(apply_ok=False)
    )
    bridge.set_theme("light")

    res = bridge.set_glass_window(True)
    assert ("apply", LIGHT_BACKGROUND) in fake_glass.calls
    assert fake_glass.active is False
    assert fake_glass.failed is True
    assert res == {
        "ok": True,
        "glass": {
            "enabled": True,
            "supported": True,
            "active": False,
            "reason": "apply-failed",
            "rev": 1,
        },
    }
    assert host.bridge.glass_active is False

    res_off = bridge.set_glass_window(False)
    assert fake_glass.failed is False
    assert res_off["glass"]["reason"] == ""
    assert res_off["glass"]["rev"] > res["glass"]["rev"]


def test_host_set_glass_unsupported_never_calls_apply(tmp_path, monkeypatch):
    monkeypatch.setattr(
        host_module.native_glass,
        "check_support",
        lambda: (False, "windows-too-old"),
    )
    bridge, host, _window, fake_glass = make_host(tmp_path)

    res = bridge.set_glass_window(True)
    assert [c[0] for c in fake_glass.calls] == ["watch", "reset_failure"]
    assert res["glass"] == {
        "enabled": True,
        "supported": False,
        "active": False,
        "reason": "windows-too-old",
        "rev": 1,
    }

    # If glass was somehow active when support vanished, set_glass(True) removes it.
    fake_glass.active = True
    bridge.set_theme("dark")
    host.set_glass(True)
    assert ("remove", DARK_BACKGROUND) in fake_glass.calls
    assert fake_glass.active is False


def test_host_sync_glass_after_system_change_reasserts_backdrop_and_chrome_using_app_theme(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(host_module.native_glass, "check_support", lambda: (True, ""))
    monkeypatch.setattr(host_module, "system_prefers_dark", lambda: True)
    chrome_calls: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        host_module,
        "_set_theme_chrome",
        lambda hwnd, dark: chrome_calls.append((hwnd, dark)),
    )
    bridge, host, _window, fake_glass = make_host(tmp_path)
    pushed: list[tuple[str, tuple]] = []
    bridge.call_page = lambda method, *args: pushed.append((method, args))

    bridge.set_theme("light")
    bridge.set_glass_window(True)
    fake_glass.calls.clear()
    chrome_calls.clear()

    # App theme is light even though system_prefers_dark() is True -> dark=False.
    host._sync_glass_after_system_change()
    assert fake_glass.calls == [("reassert_backdrop", None)]
    assert chrome_calls == [(1234, False)]
    assert pushed == []

    # effective_dark overrides bridge.theme.
    bridge.publish_effective_theme(True)
    chrome_calls.clear()
    host._sync_glass_after_system_change()
    assert chrome_calls == [(1234, True)]


def test_host_set_glass_and_system_change_set_tint_before_apply_and_handle_transitions(
    tmp_path, monkeypatch
):
    support = [True, ""]
    monkeypatch.setattr(
        host_module.native_glass, "check_support", lambda: tuple(support)
    )
    monkeypatch.setattr(host_module, "system_prefers_dark", lambda: True)

    events: list[tuple[str, object]] = []
    monkeypatch.setattr(
        host_module,
        "_set_theme_chrome",
        lambda hwnd, dark: events.append(("chrome", (hwnd, dark))),
    )
    bridge, host, _window, fake_glass = make_host(
        tmp_path, glass=FakeGlass(event_log=events)
    )
    pushed: list[tuple[str, tuple]] = []
    bridge.call_page = lambda method, *args: pushed.append((method, args))
    # App is explicitly Light while Windows system theme is Dark.
    bridge.set_theme("light")
    events.clear()

    # Pref disabled -> _sync_glass_after_system_change is a no-op.
    host._sync_glass_after_system_change()
    assert events == [] and fake_glass.calls == [] and pushed == []

    # 1. set_glass(True) sets chrome with app theme (dark=False) BEFORE apply().
    bridge.set_glass_window(True)
    assert events == [("chrome", (1234, False)), ("apply", LIGHT_BACKGROUND)]
    assert fake_glass.active is True
    events.clear()
    fake_glass.calls.clear()
    pushed.clear()

    # Support lost while active -> remove with theme background and push setGlass.
    support[:] = [False, "transparency-off"]
    host._sync_glass_after_system_change()
    assert fake_glass.calls == [("remove", LIGHT_BACKGROUND)]
    assert fake_glass.active is False
    assert pushed == [
        (
            "setGlass",
            (
                {
                    "enabled": True,
                    "supported": False,
                    "active": False,
                    "reason": "transparency-off",
                    "rev": 2,
                },
            ),
        )
    ]

    # 2. Support returns while enabled, not active, not pending, not failed ->
    # chrome with app theme (dark=False) BEFORE apply(), then push setGlass.
    events.clear()
    fake_glass.calls.clear()
    pushed.clear()
    support[:] = [True, ""]
    host._sync_glass_after_system_change()
    assert events == [("chrome", (1234, False)), ("apply", LIGHT_BACKGROUND)]
    assert fake_glass.active is True
    assert pushed == [
        (
            "setGlass",
            (
                {
                    "enabled": True,
                    "supported": True,
                    "active": True,
                    "reason": "",
                    "rev": 3,
                },
            ),
        )
    ]

    # 3. Active + supported -> reassert_backdrop and _set_theme_chrome(1234, False).
    events.clear()
    fake_glass.calls.clear()
    pushed.clear()
    host._sync_glass_after_system_change()
    assert events == [("reassert_backdrop", None), ("chrome", (1234, False))]
    assert pushed == []

    # Failed -> no re-apply loop on subsequent system changes.
    fake_glass.active = False
    fake_glass.failed = True
    events.clear()
    fake_glass.calls.clear()
    pushed.clear()
    host._sync_glass_after_system_change()
    assert events == [] and fake_glass.calls == [] and pushed == []


def test_host_on_system_change_offloads_to_thread_without_blocking_on_glass_lock(
    tmp_path, monkeypatch
):
    support = [True, ""]
    monkeypatch.setattr(
        host_module.native_glass, "check_support", lambda: tuple(support)
    )
    bridge, host, _window, fake_glass = make_host(tmp_path)
    bridge.set_theme("dark")
    bridge.set_glass_window(True)
    fake_glass.calls.clear()

    # Transition support so _sync_glass_after_system_change visibly calls remove().
    support[:] = [False, "transparency-off"]
    synced = threading.Event()
    worker_names: list[str] = []
    orig_sync = host._sync_glass_after_system_change

    def wrapped_sync() -> None:
        worker_names.append(threading.current_thread().name)
        try:
            orig_sync()
        finally:
            synced.set()

    monkeypatch.setattr(host, "_sync_glass_after_system_change", wrapped_sync)

    lock_held = threading.Event()
    release_lock = threading.Event()

    def hold_glass_lock() -> None:
        with bridge.glass_lock:
            lock_held.set()
            release_lock.wait(timeout=3.0)

    holder = threading.Thread(target=hold_glass_lock)
    holder.start()
    assert lock_held.wait(timeout=2.0)

    try:
        start = time.monotonic()
        host._on_system_change()
        elapsed = time.monotonic() - start
        assert elapsed < 0.5
        # Worker cannot run the body while the lock is held.
        assert fake_glass.calls == []
    finally:
        release_lock.set()
        holder.join(timeout=2.0)

    assert synced.wait(timeout=2.0)
    assert worker_names == ["burnrate-glass-sync"]
    assert ("remove", DARK_BACKGROUND) in fake_glass.calls


def test_host_sync_glass_after_system_change_returns_early_when_quitting(
    tmp_path, monkeypatch
):
    def forbidden_support():
        raise AssertionError("check_support must not run when quitting")

    monkeypatch.setattr(host_module.native_glass, "check_support", forbidden_support)
    bridge, host, _window, fake_glass = make_host(tmp_path / "already")
    pushed: list[tuple[str, tuple]] = []
    bridge.call_page = lambda method, *args: pushed.append((method, args))
    bridge._glass_enabled = True
    host.quitting = True

    host._sync_glass_after_system_change()
    assert fake_glass.calls == []
    assert pushed == []

    # Quitting becomes True while waiting on glass_lock -> inner guard exits cleanly.
    bridge2, host2, _window2, fake_glass2 = make_host(tmp_path / "race")
    pushed2: list[tuple[str, tuple]] = []
    bridge2.call_page = lambda method, *args: pushed2.append((method, args))
    bridge2._glass_enabled = True
    host2.quitting = False

    worker = threading.Thread(target=host2._sync_glass_after_system_change)
    with bridge2.glass_lock:
        worker.start()
        time.sleep(0.03)
        host2.quitting = True
    worker.join(timeout=2.0)
    assert not worker.is_alive()
    assert fake_glass2.calls == []
    assert pushed2 == []


def test_host_push_glass_async_uses_daemon_thread_and_does_not_block_on_glass_lock(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(host_module.native_glass, "check_support", lambda: (True, ""))
    bridge, host, _window, fake_glass = make_host(tmp_path)
    bridge._glass_enabled = True
    fake_glass.active = True

    pushed: list[tuple[str, tuple]] = []
    thread_meta: list[tuple[str, bool]] = []
    pushed_ev = threading.Event()

    def record_call(method: str, *args) -> None:
        t = threading.current_thread()
        thread_meta.append((t.name, t.daemon))
        pushed.append((method, args))
        pushed_ev.set()

    bridge.call_page = record_call

    lock_held = threading.Event()
    release_lock = threading.Event()

    def hold_lock() -> None:
        with bridge.glass_lock:
            lock_held.set()
            release_lock.wait(timeout=3.0)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert lock_held.wait(timeout=2.0)

    try:
        start = time.monotonic()
        host.push_glass_async()
        elapsed = time.monotonic() - start
        assert elapsed < 0.5
        assert pushed == []
    finally:
        release_lock.set()
        holder.join(timeout=2.0)

    assert pushed_ev.wait(timeout=2.0)
    assert thread_meta == [("burnrate-glass-push", True)]
    assert len(pushed) == 1
    assert pushed[0][0] == "setGlass"
    state = pushed[0][1][0]
    assert state["enabled"] is True
    assert state["supported"] is True
    assert state["active"] is True
    assert state["reason"] == ""
    assert isinstance(state["rev"], int) and state["rev"] >= 1


def test_host_wires_real_controller_callbacks_and_native_backdrop(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(host_module.native_glass, "check_support", lambda: (True, ""))
    bridge, host, _window, real_glass = make_host(tmp_path, replace_glass=False)
    pushed: list[tuple[str, tuple]] = []
    pushed_ev = threading.Event()

    def record_push(method: str, *args) -> None:
        pushed.append((method, args))
        pushed_ev.set()

    bridge.call_page = record_push

    assert isinstance(real_glass, native_glass.GlassController)
    assert real_glass._on_late_change == host.push_glass_async

    monkeypatch.setattr(host_module, "system_prefers_dark", lambda: True)
    assert real_glass._native_backdrop() == 2
    monkeypatch.setattr(host_module, "system_prefers_dark", lambda: False)
    assert real_glass._native_backdrop() == 1

    bridge._glass_enabled = True
    real_glass._active = True
    real_glass._on_late_change()
    assert pushed_ev.wait(timeout=2.0)
    assert pushed == [
        (
            "setGlass",
            (
                {
                    "enabled": True,
                    "supported": True,
                    "active": True,
                    "reason": "",
                    "rev": 1,
                },
            ),
        )
    ]


def test_host_apply_theme_skips_backcolor_while_glass_active_and_restores_when_off(
    tmp_path, monkeypatch
):
    chrome_calls: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        host_module,
        "_set_theme_chrome",
        lambda hwnd, dark: chrome_calls.append((hwnd, dark)),
    )
    seen_html, _events = install_fake_dotnet(monkeypatch)
    _bridge, host, window, fake_glass = make_host(tmp_path)

    fake_glass.active = True
    host.apply_theme(True)
    host.apply_theme(False)
    assert window.native.BackColor == "initial"
    assert seen_html == []
    assert chrome_calls == [(1234, True), (1234, False)]

    fake_glass.active = False
    host.apply_theme(True)
    assert window.native.BackColor == f"color:{DARK_BACKGROUND}"
    host.apply_theme(False)
    assert window.native.BackColor == f"color:{LIGHT_BACKGROUND}"
    assert seen_html == [DARK_BACKGROUND, LIGHT_BACKGROUND]


def test_host_on_before_show_and_on_shown_glass_lifecycle(tmp_path, monkeypatch):
    support = [True, ""]
    monkeypatch.setattr(
        host_module.native_glass, "check_support", lambda: tuple(support)
    )
    monkeypatch.setattr(host_module, "_apply_win11_chrome", lambda *_a, **_k: 1234)
    monkeypatch.setattr(native_geometry, "apply_default_size", lambda _native: None)
    monkeypatch.setattr(WindowHost, "_install_form_hooks", lambda self, _native: None)
    monkeypatch.setattr(host_module.native_recovery.PowerResumeWatcher, "start", lambda self: False)
    monkeypatch.setattr(host_module.native_hotkey.HotkeyController, "attach", lambda self, _native: None)

    # Disabled -> neither on_before_show nor on_shown touches glass or pushes setGlass.
    bridge_off, host_off, _w_off, glass_off = make_host(tmp_path / "off")
    pushed_off: list[tuple[str, tuple]] = []
    bridge_off.call_page = lambda m, *a: pushed_off.append((m, a))
    host_off.on_before_show()
    host_off.on_shown()
    assert glass_off.calls == [] and pushed_off == []
    host_off.shutdown()

    # Enabled & supported -> on_before_show applies once; on_shown pushes without re-applying.
    bridge_on, host_on, _w_on, glass_on = make_host(tmp_path / "on")
    pushed_on: list[tuple[str, tuple]] = []
    bridge_on.call_page = lambda m, *a: pushed_on.append((m, a))
    bridge_on._glass_enabled = True
    bridge_on.set_theme("dark")
    host_on.on_before_show()
    assert ("apply", DARK_BACKGROUND) in glass_on.calls
    assert glass_on.active is True

    glass_on.calls.clear()
    host_on.on_shown()
    assert glass_on.calls == []  # already active -> no duplicate apply
    assert pushed_on == [
        (
            "setGlass",
            (
                {
                    "enabled": True,
                    "supported": True,
                    "active": True,
                    "reason": "",
                    "rev": 1,
                },
            ),
        )
    ]
    host_on.shutdown()

    # Enabled & not yet active (e.g. skipped before_show) -> on_shown applies then pushes.
    bridge_late, host_late, _w_late, glass_late = make_host(tmp_path / "late")
    pushed_late: list[tuple[str, tuple]] = []
    bridge_late.call_page = lambda m, *a: pushed_late.append((m, a))
    bridge_late._glass_enabled = True
    host_late.on_shown()
    assert ("apply", LIGHT_BACKGROUND) in glass_late.calls
    assert pushed_late[-1][1][0]["active"] is True
    host_late.shutdown()

    # Failed before show -> on_shown does not retry apply, still pushes failure state.
    bridge_fail, host_fail, _w_fail, glass_fail = make_host(
        tmp_path / "fail", glass=FakeGlass(failed=True)
    )
    pushed_fail: list[tuple[str, tuple]] = []
    bridge_fail.call_page = lambda m, *a: pushed_fail.append((m, a))
    bridge_fail._glass_enabled = True
    host_fail.on_shown()
    assert glass_fail.calls == []
    assert pushed_fail == [
        (
            "setGlass",
            (
                {
                    "enabled": True,
                    "supported": True,
                    "active": False,
                    "reason": "apply-failed",
                    "rev": 1,
                },
            ),
        )
    ]
    host_fail.shutdown()


def test_host_shutdown_disposes_glass(tmp_path, monkeypatch):
    monkeypatch.setattr(host_module.native_glass, "check_support", lambda: (True, ""))
    bridge, host, _window, fake_glass = make_host(tmp_path)
    bridge.set_glass_window(True)
    host.shutdown()
    assert ("dispose", None) in fake_glass.calls
    assert fake_glass.active is False


# --- HTML attribute, first-paint helper & page method whitelist --------------


def test_glass_for_first_paint_requires_enabled_and_supported(tmp_path, monkeypatch):
    support = [True, ""]
    monkeypatch.setattr(
        host_module.native_glass, "check_support", lambda: tuple(support)
    )
    bridge = DesktopBridge(DemoClient(), preferences=tmp_path / "p.json", demo=True)
    assert glass_for_first_paint(bridge) is False

    bridge._glass_enabled = True
    assert glass_for_first_paint(bridge) is True

    support[:] = [False, "windows-too-old"]
    assert glass_for_first_paint(bridge) is False


def test_apply_glass_pref_and_load_ui_html_and_whitelist():
    page = '<html lang="en" data-glass="off"><div data-glass="off"></div>'
    assert apply_glass_pref(page, False) == page

    stamped = apply_glass_pref(page, True)
    assert stamped.count('data-glass="on"') == 1
    assert '<div data-glass="off">' in stamped

    plain = "<html><body>no attr</body></html>"
    assert apply_glass_pref(plain, True) == plain
    assert apply_glass_pref(plain, False) == plain

    default_html = load_ui_html("system")
    default_tag = "<html" + default_html.split("<html", 1)[1].split(">", 1)[0] + ">"
    assert 'data-glass="off"' in default_tag
    assert 'data-glass="on"' not in default_tag

    glass_html = load_ui_html("dark", glass=True)
    glass_tag = "<html" + glass_html.split("<html", 1)[1].split(">", 1)[0] + ">"
    assert 'data-theme-pref="dark"' in glass_tag
    assert 'data-glass="on"' in glass_tag
    assert 'data-glass="off"' not in glass_tag

    assert "setGlass" in HOST_PAGE_METHODS
