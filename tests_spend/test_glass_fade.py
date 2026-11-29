"""Auto-fade and glass: the main window holds opaque while glass is on it."""

import types

from spend_app.wealthfront_window import (
    DesktopBridge,
    FadeTarget,
    WindowOpacityController,
)
from tests_spend.test_tab_fade_drag import IDLE, FakeApi, FakeBridge, inside_strip

TAB = 7


class GlassBridge(FakeBridge):
    def __init__(self, glass_active):
        super().__init__(auto_fade=True)
        self.glass_active = glass_active


def settle(controller, targets, start=0.0, seconds=4.0):
    now = start
    while now < start + seconds:
        for target in targets:
            controller.tick_target(target, now)
        now += 0.016
    return now


def rig(bridge):
    api = FakeApi()
    api.rects[1] = (0, 0, 400, 400)
    api.cursor = (3000, 3000)  # the pointer is nowhere near either window
    controller = WindowOpacityController(bridge, lambda: 1, api=api)
    tab = controller.add_target(
        FadeTarget(
            lambda: TAB, hit_test=inside_strip, follows_ui_busy=False, leave_delay=1.5
        )
    )
    return controller, tab


def test_main_window_fades_when_glass_is_off():
    controller, tab = rig(GlassBridge(False))
    settle(controller, [controller.main, tab])
    assert controller.main.alpha == IDLE


def test_main_window_stays_opaque_while_glass_is_active_but_the_tab_still_fades():
    controller, tab = rig(GlassBridge(True))
    settle(controller, [controller.main, tab])
    assert controller.main.alpha == 255
    assert tab.alpha == IDLE


def test_autofade_resumes_when_glass_goes_off_without_touching_the_saved_setting():
    bridge = GlassBridge(True)
    controller, _tab = rig(bridge)
    now = settle(controller, [controller.main])
    assert controller.main.alpha == 255
    bridge.glass_active = False
    settle(controller, [controller.main], start=now)
    assert controller.main.alpha == IDLE
    assert bridge.opacity_state()[0] is True  # autoFade preference untouched


def test_desktop_bridge_glass_active_reads_the_controller(tmp_path):
    bridge = DesktopBridge(object(), preferences=tmp_path / "prefs.json", demo=True)
    assert bridge.glass_active is False
    controller = types.SimpleNamespace(active=True, failed=False)
    bridge._attach_host(types.SimpleNamespace(glass=controller))
    assert bridge.glass_active is True
    controller.active = False
    assert bridge.glass_active is False
    assert bridge.opacity_state()[0] is True  # saved autoFade default is unchanged
