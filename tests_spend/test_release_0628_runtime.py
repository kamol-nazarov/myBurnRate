"""Native and scheduler resource changes must retain collection and recovery."""

import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from spend_app.cadence import SourceCadence
from spend_app.native_memory import WebViewMemoryManager
from spend_app.tab_window import TabHost
from spend_app.wealthfront.account_bridge import _AccountBridgeMixin
from tests_spend.test_ram_optimization import _FakeCoreWebView2, _ManualTimer, _MemLevel


def test_stable_watched_transcripts_only_after_healthy_noops():
    now = [0]
    cadence = SourceCadence(clock=lambda: now[0])
    keys = ("codex_local", "claude_local", "codex_local:work", "opencode_local")

    def plan(t, changed=(), quiet=keys):
        now[0] = t
        return cadence.plan(keys, changed=changed, quiet=quiet)

    def observe(p, written=0, status="success"):
        cadence.observe(p, {k: dict(written=written, status=status) for k in p.due})

    observe(plan(0), 1)
    for tick in (15, 30):
        p = plan(tick)
        assert p.due == keys
        observe(p)
    assert plan(45).due == keys[2:]
    assert plan(60, changed={"codex_local"}).due == (keys[0], *keys[2:])
    assert plan(75, quiet=()).due == keys
    observe(plan(75), status="failed")
    assert plan(90).due == keys
    observe(plan(90), status="partial")
    assert plan(105).due == keys
    observe(plan(105))
    observe(plan(120))
    assert plan(135).due == keys[2:]
    assert plan(180).due == keys
    cadence.request_refresh()
    assert plan(181).due == keys


def test_quiet_requires_every_handle_and_rearms_after_failure(tmp_path, monkeypatch):
    from spend_app import source_signals as sig

    targets = [
        sig.Target("codex_local", tmp_path / name, True, (1, i), (0, 0))
        for i, name in enumerate(("sessions", "archive"))
    ]

    class Signal:
        def __init__(self, path):
            self.broken = False

        def take(self):
            if self.broken:
                raise OSError()
            return False

        def close(self):
            pass

    monkeypatch.setattr(sig, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(sig, "_DirectorySignal", Signal)
    s = sig.SourceSignals()
    assert not s.poll(targets) and not s.quiet
    assert not s.poll(targets) and s.quiet == {"codex_local"}
    next(iter(s._signals.values())).broken = True
    assert not s.poll(targets) and not s.quiet
    assert not s.poll(targets) and not s.quiet
    assert not s.poll(targets) and s.quiet
    assert not s.poll(targets[:1]) and not s.quiet
    s.close()
    assert not s.quiet


class Task:
    def __init__(self, core):
        self.core = core
        self.IsCompleted = False
        self.calls = []

    def GetAwaiter(self):
        return self

    def OnCompleted(self, callback):
        self.calls.append(callback)

    def GetResult(self):
        assert self.IsCompleted, "never wait for Windows on the UI thread"
        return self.core.IsSuspended

    def finish(self, ok):
        self.IsCompleted = True
        self.core.IsSuspended = ok
        for call in self.calls:
            call()


@pytest.fixture
def manager(monkeypatch):
    timers = []
    core = _FakeCoreWebView2()
    del core.MemoryUsageTargetLevel
    control = SimpleNamespace(CoreWebView2=core, Visible=True)
    native = SimpleNamespace(webview=control)
    monkeypatch.setitem(sys.modules, "System", SimpleNamespace(Action=lambda f: f))
    core.TrySuspendAsync = lambda: core.task
    core.task = Task(core)
    mgr = WebViewMemoryManager(
        enabled=True,
        is_hidden_fn=lambda: not control.Visible,
        timer_factory=lambda t, fn: timers.append(_ManualTimer(t, fn)) or timers[-1],
    )
    mgr.attach(native)
    mgr.prepare_hide(native)
    mgr.schedule_suspend(native)
    yield mgr, core, native, timers
    mgr.dispose()


def test_completion_after_show_cannot_suspend_visible_page(manager):
    mgr, core, native, timers = manager
    timers[0].fire()
    assert not mgr.is_suspended and not native.webview.Visible
    mgr.resume(native)
    assert native.webview.Visible
    core.task.finish(True)
    assert not mgr.is_suspended and not core.IsSuspended and core.resume_calls == 1


def test_refused_suspend_is_retried_then_resumed(manager):
    mgr, core, native, timers = manager
    timers[0].fire()
    core.task.finish(False)
    assert not mgr.is_suspended and len(timers) == 2
    core.task = Task(core)
    timers[1].fire()
    core.task.finish(True)
    assert mgr.is_suspended
    assert mgr.resume(native) and native.webview.Visible
    assert not core.IsSuspended


def test_fallback_target_returns_to_normal(manager):
    mgr, core, native, timers = manager
    core.MemoryUsageTargetLevel = _MemLevel.Normal
    core.TrySuspendAsync = None
    timers[0].fire()
    assert core.MemoryUsageTargetLevel == _MemLevel.Low
    mgr.resume()
    assert core.MemoryUsageTargetLevel == _MemLevel.Normal


def test_surface_replaced_or_disposed_with_pending_callback(manager):
    mgr, core, native, timers = manager
    timers[0].fire()
    mgr.dispose()
    core.task.finish(True)
    assert not mgr.is_suspended and not mgr.schedule_suspend(native)


def test_hidden_pill_keeps_latest_and_coalesces_visible_pushes():
    calls = []
    busy = threading.Event()
    release = threading.Event()

    def evaluate(script):
        calls.append(script)
        if len(calls) == 1:
            busy.set()
            release.wait(3)

    win = SimpleNamespace(evaluate_js=evaluate, show=lambda: None, hide=lambda: None)
    tab = TabHost(win, store=SimpleNamespace(read=lambda: {}), persist=False)
    tab.fit = lambda: None
    tab.hide_taskbar_button = lambda: None
    for revision in range(10):
        tab.push({"revision": revision})
    assert not calls
    tab.show()
    assert busy.wait(2)
    try:
        for revision in (12, 13, 11):
            tab.push({"revision": revision})
    finally:
        release.set()
    for thread in threading.enumerate():
        if thread.name == "burnrate-tab-push":
            thread.join(2)
    assert (
        len(calls) == 2 and '"revision": 9' in calls[0] and '"revision": 13' in calls[1]
    )
    tab.dispose()


@pytest.mark.parametrize(
    "code,stamp,err,expected",
    [
        ("NET-001", "00:00:02", None, "ok"),
        ("NET-001", "00:00:01", None, "error"),
        ("NET-001", "00:00:00", None, "error"),
        ("NET-001", "00:00:02", "hub_rejected", "error"),
        ("AUTH-107", "00:00:02", None, "error"),
        ("SYNC-201", "00:00:02", None, "ok"),
    ],
)
def test_cloud_requires_newer_success(code, stamp, err, expected):
    bridge = SimpleNamespace(
        _demo=False,
        _local_machine_id=lambda: "local",
        _owner_session_status=lambda: {},
        _get_machine_token=lambda: None,
        _owner_session_expires_at=None,
        _get_owner_session_token=lambda: None,
        _default_computer_name=lambda: "test",
        _resolve_hub_origin=lambda: (None, None),
        _owner_session_lock=threading.Lock(),
        _sync_status="error",
        _sync_error_code=code,
        _sync_error_message="Offline",
        _sync_error_at="2026-12-12T00:00:01Z",
    )
    setup = {
        "spokeConfig": {
            "enabled": True,
            "lastSyncAt": "2026-12-12T" + stamp + "Z",
            "lastSyncError": err,
        }
    }
    out = _AccountBridgeMixin._enrich_account_payload(
        bridge, {"setup": setup}, fetch_remote_machines=False
    )
    assert out["syncState"]["status"] == expected
    assert out["syncState"]["code"] == (None if expected == "ok" else code)


def test_cloud_banner_recovers_only_on_new_evidence():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is unavailable")
    script = Path(__file__).resolve().parents[1] / "spend_app/ui/js/60_h5_cloud.js"
    harness = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const badge = { textContent: 'Sync issue', classList: {replace(a,b) {this.result=b;}} };
const detail = { innerHTML: 'previous error' };
const card = { querySelector(s) { return s.includes('badge') ? badge : detail; } };
const state = { settingsData: {
  setup:{spokeConfig:{enabled:true, lastSyncError:'hub_unreachable',
    lastSyncAt:'2026-12-12T10:00:00Z'}},
  syncState:{code:'NET-001',status:'error',failedAt:'2026-12-12T10:01:00Z'},
}};
const ctx = { window:{},state,esc:s=>s,document:{getElementById:id=>card} };
vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'), ctx);
let banner=ctx.h5RenderErrBanner({message:"Can't reach your hub. Error NET-001",code:"NET-001"},{allowSyncActions:true});
assert.equal(banner.match(/NET-001/g).length,1);
assert.ok(banner.includes('Retry sync now'));
const next={role:'spoke',lastSyncAt:'2026-12-12T10:02:00Z',pendingEvents:0};
for (const invalid of [{role:'local'},{lastSyncAt:'bad'},{lastSyncAt:'2026-12-12T10:00:59Z'},
       {lastError:'hub_rejected'},{circuitOpen:true},{failing:true},{usageRefused:true}]) {
  ctx.reconcileCloudSync({...next,...invalid});
  assert.equal(badge.textContent,'Sync issue');
  assert.equal(state.settingsData.syncState.status,'error');
}
state.settingsData.syncState.code='AUTH-107';
ctx.reconcileCloudSync(next);
assert.equal(state.settingsData.syncState.status,'error');
state.settingsData.syncState.code='NET-001';
ctx.reconcileCloudSync(next);
assert.equal(badge.textContent,'Syncing');
assert.equal(detail.innerHTML,'');
assert.equal(state.settingsData.syncState.status,'ok');
assert.equal(state.settingsData.setup.spokeConfig.lastSyncError,null);
"""
    result = subprocess.run(
        [node, "-e", harness, str(script)], capture_output=True, text=True, timeout=15
    )
    assert result.returncode == 0, result.stderr


def test_graphics_defaults_respect_existing_settings():
    from spend_app.native_memory import (
        WEBVIEW2_ARGS_ENV,
        configure_webview2_browser_args,
    )

    assert "--disable-gpu" in configure_webview2_browser_args({}).split()
    assert "--disable-gpu" not in configure_webview2_browser_args(
        {"BURNRATE_WEBVIEW_GPU": "1"}
    )
    for flag in (
        "--enable-gpu",
        "--use-angle=d3d11",
        "--use-gl=desktop",
        "--disable-software-rasterizer",
    ):
        env = {WEBVIEW2_ARGS_ENV: flag}
        args = configure_webview2_browser_args(env)
        assert flag in args and "--disable-gpu" not in args.split()
        assert configure_webview2_browser_args(env) == args


def test_wake_before_queued_child_hide_is_safe():
    dispatched = []
    native = SimpleNamespace(
        webview=SimpleNamespace(Visible=True, CoreWebView2=_FakeCoreWebView2())
    )
    manager = WebViewMemoryManager(
        enabled=True, run_on_ui_fn=lambda native, fn: dispatched.append(fn)
    )
    manager.prepare_hide(native)
    manager.resume(native)
    for fn in reversed(dispatched):
        fn()
    assert native.webview.Visible
    manager.dispose()
