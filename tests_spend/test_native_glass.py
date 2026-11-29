"""Tests for the optional native glass (Windows Acrylic) window feature.

Completely hermetic: no real window, no real registry, and no real DWM calls.
"""

from __future__ import annotations

import json
import sys
import types

import pytest

from spend_app import native_glass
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
    load_ui_html,
)


class FakeGlass:
    """In-memory replacement for native_glass.GlassController."""

    def __init__(self, *, apply_ok: bool = True, active: bool = False) -> None:
        self.apply_ok = apply_ok
        self.active = active
        self.calls: list[tuple[str, str | None]] = []

    def apply(self, background: str, hwnd: int | None = None) -> bool:
        self.calls.append(("apply", background))
        if self.apply_ok:
            self.active = True
            return True
        self.active = False
        return False

    def remove(self, background: str, hwnd: int | None = None) -> bool:
        self.calls.append(("remove", background))
        self.active = False
        return True

    def dispose(self) -> None:
        self.calls.append(("dispose", None))
        self.active = False


class FakeNative:
    def __init__(self) -> None:
        self.IsDisposed = False
        self.IsHandleCreated = True
        self.InvokeRequired = False
        self.BackColor = "initial"


class FakeWindow:
    def __init__(self, *, with_native: bool = True) -> None:
        self.calls: list[str] = []
        self.native = FakeNative() if with_native else None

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


def make_host(
    tmp_path,
    *,
    glass: FakeGlass | None = None,
    with_native: bool = True,
) -> tuple[DesktopBridge, WindowHost, FakeWindow, FakeGlass]:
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
    fake_glass = glass if glass is not None else FakeGlass()
    host.glass = fake_glass
    bridge._attach_host(host)
    return bridge, host, window, fake_glass


def install_fake_system_drawing(monkeypatch) -> list[str]:
    seen_html: list[str] = []

    class Translator:
        @staticmethod
        def FromHtml(color: str) -> str:
            seen_html.append(color)
            return f"color:{color}"

    drawing = types.ModuleType("System.Drawing")
    drawing.ColorTranslator = Translator
    system = types.ModuleType("System")
    system.Drawing = drawing
    monkeypatch.setitem(sys.modules, "System", system)
    monkeypatch.setitem(sys.modules, "System.Drawing", drawing)
    return seen_html


# --- support & state dict ----------------------------------------------------


def test_state_dict_shapes_and_coerces_values():
    assert native_glass.state_dict(1, 1, 0) == {
        "enabled": True,
        "supported": True,
        "active": False,
        "reason": "",
    }
    assert native_glass.state_dict(
        True, False, False, native_glass.REASON_NOT_WINDOWS
    ) == {
        "enabled": True,
        "supported": False,
        "active": False,
        "reason": "not-windows",
    }
    assert native_glass.REASON_NOT_WINDOWS == "not-windows"
    assert native_glass.REASON_TOO_OLD == "windows-too-old"
    assert native_glass.REASON_TRANSPARENCY_OFF == "transparency-off"
    assert native_glass.REASON_APPLY_FAILED == "apply-failed"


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
    assert bridge.get_initial_state()["glass"] == {
        "enabled": False,
        "supported": True,
        "active": False,
        "reason": "",
    }

    res = bridge.set_glass_window(True)
    assert res == {
        "ok": True,
        "glass": {
            "enabled": True,
            "supported": True,
            "active": False,
            "reason": "",
        },
    }
    saved = json.loads(prefs.read_text(encoding="utf-8"))
    assert saved["glassWindow"] is True
    assert saved["autoFade"] is False
    assert saved["futureKey"] == {"a": 1}
    assert saved["window"] == {"x": 10}

    reloaded = DesktopBridge(DemoClient(), preferences=prefs, demo=True)
    assert reloaded.glass_enabled is True
    assert reloaded.get_initial_state()["glass"]["enabled"] is True


def test_bridge_set_glass_window_calls_attached_host_and_tracks_state(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(native_glass, "check_support", lambda: (True, ""))
    seen: list[bool] = []
    bridge = DesktopBridge(DemoClient(), preferences=tmp_path / "prefs.json", demo=True)

    class StubHost:
        def set_glass(self, enabled: bool) -> None:
            seen.append(enabled)
            bridge._note_glass(active=enabled, failed=False)

    bridge._attach_host(StubHost())
    on_res = bridge.set_glass_window(True)
    assert seen == [True]
    assert on_res == {
        "ok": True,
        "glass": {
            "enabled": True,
            "supported": True,
            "active": True,
            "reason": "",
        },
    }
    assert bridge.glass_active is True

    off_res = bridge.set_glass_window(False)
    assert seen == [True, False]
    assert off_res == {
        "ok": True,
        "glass": {
            "enabled": False,
            "supported": True,
            "active": False,
            "reason": "",
        },
    }
    assert bridge.glass_active is False


def test_bridge_glass_state_reflects_apply_failure_and_unsupported_clamping(
    tmp_path, monkeypatch
):
    support = [True, ""]
    monkeypatch.setattr(native_glass, "check_support", lambda: tuple(support))
    bridge = DesktopBridge(DemoClient(), preferences=tmp_path / "prefs.json", demo=True)

    bridge._glass_enabled = True
    bridge._note_glass(active=False, failed=True)
    assert bridge.glass_state() == {
        "enabled": True,
        "supported": True,
        "active": False,
        "reason": "apply-failed",
    }

    bridge._note_glass(active=True, failed=False)
    assert bridge.glass_state()["active"] is True

    support[:] = [False, "transparency-off"]
    assert bridge.glass_state() == {
        "enabled": True,
        "supported": False,
        "active": False,
        "reason": "transparency-off",
    }


# --- WindowHost --------------------------------------------------------------


def test_host_set_glass_supported_success_and_disable(tmp_path, monkeypatch):
    monkeypatch.setattr(host_module.native_glass, "check_support", lambda: (True, ""))
    bridge, host, _window, fake_glass = make_host(tmp_path)
    bridge.set_theme("dark")

    res_on = bridge.set_glass_window(True)
    assert fake_glass.calls == [("apply", DARK_BACKGROUND)]
    assert fake_glass.active is True
    assert res_on["glass"] == {
        "enabled": True,
        "supported": True,
        "active": True,
        "reason": "",
    }

    bridge.set_theme("light")
    res_off = bridge.set_glass_window(False)
    assert fake_glass.calls == [
        ("apply", DARK_BACKGROUND),
        ("remove", LIGHT_BACKGROUND),
    ]
    assert fake_glass.active is False
    assert res_off["glass"] == {
        "enabled": False,
        "supported": True,
        "active": False,
        "reason": "",
    }

    # Disabling while already inactive does not call remove again.
    host.set_glass(False)
    assert fake_glass.calls == [
        ("apply", DARK_BACKGROUND),
        ("remove", LIGHT_BACKGROUND),
    ]


def test_host_set_glass_apply_failure_records_apply_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(host_module.native_glass, "check_support", lambda: (True, ""))
    bridge, host, _window, fake_glass = make_host(
        tmp_path, glass=FakeGlass(apply_ok=False)
    )
    bridge.set_theme("light")

    res = bridge.set_glass_window(True)
    assert fake_glass.calls == [("apply", LIGHT_BACKGROUND)]
    assert fake_glass.active is False
    assert res == {
        "ok": True,
        "glass": {
            "enabled": True,
            "supported": True,
            "active": False,
            "reason": "apply-failed",
        },
    }
    assert host.bridge.glass_active is False


def test_host_set_glass_unsupported_never_calls_apply(tmp_path, monkeypatch):
    monkeypatch.setattr(
        host_module.native_glass,
        "check_support",
        lambda: (False, "windows-too-old"),
    )
    bridge, host, _window, fake_glass = make_host(tmp_path)

    res = bridge.set_glass_window(True)
    assert fake_glass.calls == []
    assert res["glass"] == {
        "enabled": True,
        "supported": False,
        "active": False,
        "reason": "windows-too-old",
    }

    # If glass was somehow active when support vanished, set_glass(True) removes it.
    fake_glass.active = True
    bridge.set_theme("dark")
    host.set_glass(True)
    assert fake_glass.calls == [("remove", DARK_BACKGROUND)]
    assert fake_glass.active is False


def test_host_apply_theme_skips_backcolor_while_glass_active_and_restores_when_off(
    tmp_path, monkeypatch
):
    chrome_calls: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        host_module,
        "_set_theme_chrome",
        lambda hwnd, dark: chrome_calls.append((hwnd, dark)),
    )
    seen_html = install_fake_system_drawing(monkeypatch)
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


def test_host_reassert_glass_and_shutdown_dispose(tmp_path, monkeypatch):
    monkeypatch.setattr(host_module.native_glass, "check_support", lambda: (True, ""))
    bridge, host, _window, fake_glass = make_host(tmp_path)
    bridge.set_theme("dark")

    # Inactive or unwanted -> reassert_glass is a no-op
    host.reassert_glass()
    assert fake_glass.calls == []

    bridge.set_glass_window(True)
    host.reassert_glass()
    assert fake_glass.calls == [("apply", DARK_BACKGROUND), ("apply", DARK_BACKGROUND)]

    host.shutdown()
    assert ("dispose", None) in fake_glass.calls
    assert fake_glass.active is False


# --- HTML attribute & page method whitelist ----------------------------------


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


def test_glass_controller_without_handle_is_inert():
    controller = native_glass.GlassController(FakeWindow(), lambda: 0)
    assert controller.active is False
    assert controller.apply(DARK_BACKGROUND) is False
    assert controller.remove(LIGHT_BACKGROUND) is False
    controller.dispose()
    assert controller.active is False
