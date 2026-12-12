"""Regression tests for v0.6.18 RAM optimizations across desktop, collector, SQLite, and Hub."""

from __future__ import annotations

import enum
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from spend_app import db
from spend_app.adapters import antigravity_local, traycer_local
from spend_app.native_memory import (
    DEFAULT_WEBVIEW2_BROWSER_ARGS,
    LOW_MEMORY_ENV,
    WEBVIEW2_ARGS_ENV,
    WebViewMemoryManager,
    configure_webview2_browser_args,
)
from spend_app.tab_window import SurfaceController, TabHost

ROOT = Path(__file__).resolve().parents[1]


def test_collector_worker_runs_local_pass_without_web_or_http_imports(tmp_path: Path) -> None:
    """CollectorWorker must never pull FastAPI, Starlette, Pydantic, APScheduler, or httpx."""
    script = f"""
import os, sys
from pathlib import Path
os.environ["SPEND_DATABASE_PATH"] = {str(tmp_path / "spend.db")!r}
os.environ["BURNRATE_DATA_ROOT"] = {str(tmp_path)!r}
os.environ["HOME"] = {str(tmp_path)!r}
os.environ["USERPROFILE"] = {str(tmp_path)!r}
os.environ["APPDATA"] = {str(tmp_path / "AppData" / "Roaming")!r}
os.environ["LOCALAPPDATA"] = {str(tmp_path / "AppData" / "Local")!r}
for _override in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "GROK_HOME"):
    os.environ.pop(_override, None)
from spend_app.config import load_settings
from spend_app.pricing import PricingEngine
from spend_app import collector

settings = load_settings()
pricing = PricingEngine.load(settings.pricing_path)
reply = collector.run_local_pass(settings, pricing)
assert reply["errors"] == [], reply["errors"]
heavy = [
    m for m in ("httpx", "fastapi", "starlette", "pydantic", "uvicorn", "apscheduler", "spend_app.scheduler")
    if m in sys.modules
]
assert heavy == [], f"Unexpected heavy imports in CollectorWorker: {{heavy}}"
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_gui_host_modules_do_not_import_fastapi_or_pydantic() -> None:
    """The desktop WebView host talks over localhost HTTP and must not load FastAPI/Pydantic."""
    script = """
import sys
import spend_app.wealthfront_window
import spend_app.wealthfront.host
import spend_app.tab_window
heavy = [
    m for m in ("fastapi", "starlette", "pydantic", "uvicorn", "apscheduler", "spend_app.scheduler")
    if m in sys.modules
]
assert heavy == [], f"Unexpected heavy imports in GUI host: {heavy}"
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_providers_lazy_ingest_does_not_eagerly_import_admin_adapters() -> None:
    script = """
import sys
from spend_app import providers
local_keys = [s.key for s in providers.REGISTRY.local_ingest()]
admin_keys = [s.key for s in providers.REGISTRY.admin_ingest()]
assert "codex_local" in local_keys
assert "openai_admin" in admin_keys
assert "spend_app.adapters.openai_admin" not in sys.modules
assert "spend_app.adapters.anthropic_admin" not in sys.modules
assert "httpx" not in sys.modules
spec = providers.REGISTRY.get("openai_admin")
fn = spec.ingest
from spend_app.adapters import openai_admin
assert fn is openai_admin.ingest
assert providers.ingest_openai_admin is openai_admin.ingest
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_connection_secrets_lazy_httpx_preserves_monkeypatch() -> None:
    script = """
import sys
import spend_app.connection_secrets as cs
assert "httpx" not in sys.modules
assert cs.httpx.Client is not None
assert "httpx" in sys.modules
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_configure_webview2_browser_args_merges_without_clobbering() -> None:
    env: dict[str, str] = {}
    merged = configure_webview2_browser_args(env)
    for flag in DEFAULT_WEBVIEW2_BROWSER_ARGS:
        assert flag in merged
    # Idempotent
    assert configure_webview2_browser_args(env) == merged

    # Preserves user-supplied --js-flags without duplicating it
    custom = {WEBVIEW2_ARGS_ENV: "--js-flags=--max-old-space-size=256 --custom-flag"}
    merged_custom = configure_webview2_browser_args(custom)
    assert "--js-flags=--max-old-space-size=256" in merged_custom
    assert "--js-flags=--max-old-space-size=128" not in merged_custom
    assert "--disable-extensions" in merged_custom

    # Opt-out respected
    disabled = {LOW_MEMORY_ENV: "0", WEBVIEW2_ARGS_ENV: "--keep-only"}
    assert configure_webview2_browser_args(disabled) == "--keep-only"


class _MemLevel(enum.IntEnum):
    Normal = 0
    Low = 1


class _FakeCoreWebView2:
    def __init__(self) -> None:
        self.MemoryUsageTargetLevel = _MemLevel.Normal
        self.IsSuspended = False
        self.suspend_calls = 0
        self.resume_calls = 0

    def TrySuspendAsync(self) -> None:
        self.suspend_calls += 1
        self.IsSuspended = True

    def Resume(self) -> None:
        self.resume_calls += 1
        self.IsSuspended = False


class _ManualTimer:
    def __init__(self, delay: float, fn) -> None:
        self.delay = delay
        self.fn = fn
        self.daemon = False
        self.started = False
        self.cancelled = False

    def start(self) -> None:
        self.started = True

    def cancel(self) -> None:
        self.cancelled = True

    def fire(self) -> None:
        if not self.cancelled:
            self.fn()


def test_webview_memory_manager_low_target_suspend_resume_and_cancel() -> None:
    core = _FakeCoreWebView2()
    native = SimpleNamespace(webview=SimpleNamespace(CoreWebView2=core))
    hidden = [False]
    timers: list[_ManualTimer] = []

    def make_timer(delay, fn):
        t = _ManualTimer(delay, fn)
        timers.append(t)
        return t

    ui_calls = [0]

    def run_on_ui(_native, fn):
        ui_calls[0] += 1
        fn()
        return True

    mgr = WebViewMemoryManager(
        label="main",
        suspend_delay_seconds=8.0,
        run_on_ui_fn=run_on_ui,
        is_hidden_fn=lambda: hidden[0],
        enabled=True,
        timer_factory=make_timer,
    )
    assert mgr.attach(native) is True
    # Do not lower a visible surface or mix explicit targets with suspension.
    assert core.MemoryUsageTargetLevel == _MemLevel.Normal
    assert ui_calls[0] == 0
    hidden[0] = True
    assert mgr.schedule_suspend(native)
    timers.pop().fire()
    assert core.MemoryUsageTargetLevel == _MemLevel.Low
    assert not mgr.is_suspended and core.suspend_calls == 0
    hidden[0] = False
    mgr.resume(native)
    assert core.MemoryUsageTargetLevel == _MemLevel.Normal
    # Older WebView2 runtimes have only the suspend/resume pair.
    del core.MemoryUsageTargetLevel

    # Hide and cancel before timer fires -> never suspends
    hidden[0] = True
    assert mgr.schedule_suspend(native) is True
    assert len(timers) == 1 and timers[0].started is True
    hidden[0] = False
    assert mgr.resume(native) is False  # was not suspended yet
    assert timers[0].cancelled is True
    timers[0].fire()
    assert core.suspend_calls == 0

    # Hide and let timer fire -> suspends cleanly
    hidden[0] = True
    assert mgr.schedule_suspend(native) is True
    timers[-1].fire()
    assert core.suspend_calls == 1
    assert mgr.is_suspended is True

    # Show -> resumes cleanly
    hidden[0] = False
    assert mgr.resume(native) is True
    assert core.resume_calls == 1
    assert mgr.is_suspended is False

    # Race: window becomes visible right before timer fires -> does not suspend
    hidden[0] = True
    assert mgr.schedule_suspend(native) is True
    hidden[0] = False
    timers[-1].fire()
    assert core.suspend_calls == 1
    assert mgr.is_suspended is False

    mgr.dispose()


def test_tab_host_defers_push_while_suspended_and_flushes_on_show() -> None:
    class FakeStore:
        def read(self):
            return {}

        def update(self, _patch):
            pass

    class FakeWindow:
        def __init__(self, core) -> None:
            self.native = SimpleNamespace(webview=SimpleNamespace(CoreWebView2=core))
            self.calls: list[object] = []

        def show(self) -> None:
            self.calls.append("show")

        def hide(self) -> None:
            self.calls.append("hide")

        def evaluate_js(self, script: str) -> None:
            self.calls.append(("js", script))

        def destroy(self) -> None:
            self.calls.append("destroy")

    core = _FakeCoreWebView2()
    del core.MemoryUsageTargetLevel  # exercise the asynchronous fallback
    win = FakeWindow(core)
    timers: list[_ManualTimer] = []
    host = TabHost(win, store=FakeStore(), persist=False)
    host.memory_manager = WebViewMemoryManager(
        label="tab",
        suspend_delay_seconds=1.0,
        is_hidden_fn=lambda: not host.quitting and not host.visible,
        enabled=True,
        timer_factory=lambda d, fn: (timers.append(_ManualTimer(d, fn)) or timers[-1]),
    )
    host.hide()
    assert len(timers) == 1
    timers[0].fire()
    assert host.memory_manager.is_suspended is True

    # Push while suspended buffers without evaluating JS
    host.push({"state": "ready", "revision": 7})
    assert not any(isinstance(c, tuple) and c[0] == "js" for c in win.calls)

    # Show resumes WebView2 and flushes deferred payload
    host.show()
    for t in threading.enumerate():
        if t.name == "burnrate-tab-push":
            t.join(2)
    assert host.memory_manager.is_suspended is False
    assert core.resume_calls == 1
    js_calls = [c[1] for c in win.calls if isinstance(c, tuple) and c[0] == "js"]
    assert js_calls and '"revision": 7' in js_calls[-1]
    host.destroy()


def test_surface_controller_polls_tab_only_while_tab_visible_and_main_hidden() -> None:
    class FakeMain:
        def __init__(self) -> None:
            self.visible = True

        def is_visible(self) -> bool:
            return self.visible

        def show(self) -> None:
            self.visible = True

        def hide(self) -> None:
            self.visible = False

        def can_hide_to_tray(self) -> bool:
            return True

        def quit(self) -> None:
            pass

    class FakeTab:
        def __init__(self) -> None:
            self.visible = False

        def is_shown(self) -> bool:
            return self.visible

        def show(self, *, activate: bool = True, strict: bool = False) -> None:
            self.visible = True

        def hide(self) -> None:
            self.visible = False

        def destroy(self) -> None:
            self.visible = False

    class FakeBridge:
        def __init__(self) -> None:
            self.surface = "full"
            self._period = "today"
            self._published_usage_machine = "all"
            self.fetches: list[tuple[str, str, bool]] = []
            self.fetched_event = threading.Event()

        def _remember_surface(self, surface: str) -> None:
            self.surface = surface

        def fetch_usage(self, period: str, machine: str, restart: bool) -> dict:
            self.fetches.append((period, machine, restart))
            self.fetched_event.set()
            return {"ok": True}

    main = FakeMain()
    tab = FakeTab()
    bridge = FakeBridge()
    ctl = SurfaceController(main, tab, bridge, None, tab_poll_interval=0.05)
    try:
        ctl.show_tab()
        assert ctl.flush(2.0)
        assert bridge.fetched_event.wait(1.5), "Expected background tab poller to refresh while main is hidden"

        # Switching back to full window stops background tab poller
        ctl.show_full()
        assert ctl.flush(2.0)
        time.sleep(0.12)
        count_after_full = len(bridge.fetches)
        time.sleep(0.15)
        assert len(bridge.fetches) == count_after_full
    finally:
        ctl.shutdown()


def test_traycer_and_antigravity_in_memory_caches_are_bounded() -> None:
    traycer_local.reset_projection_cache()
    assert traycer_local.MAX_PROJECTION_CACHE_ENTRIES == 64
    assert antigravity_local.MAX_TRAJECTORY_SIGNATURES == 4096


def test_sqlite_connections_cap_cache_size_and_maintenance_shrinks(tmp_path: Path) -> None:
    db_path = tmp_path / "spend.db"
    db.initialize(db_path)
    with db.connect(db_path) as conn:
        cache_size = int(conn.execute("PRAGMA cache_size").fetchone()[0])
        assert cache_size == -2000
    with db.connect_readonly(db_path) as conn:
        cache_size_ro = int(conn.execute("PRAGMA cache_size").fetchone()[0])
        assert cache_size_ro == -2000
    res = db.maintenance_checkpoint_and_optimize(db_path)
    assert res["ok"] is True


def test_docker_and_compose_include_malloc_tuning() -> None:
    for rel in ("Dockerfile", "deploy/hub/compose.yaml", "deploy/cloud/compose.yaml"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "MALLOC_ARENA_MAX" in text, f"{rel} missing MALLOC_ARENA_MAX"
        assert "MALLOC_TRIM_THRESHOLD_" in text, f"{rel} missing MALLOC_TRIM_THRESHOLD_"


def test_ui_gates_polling_on_document_hidden_and_refreshes_on_visibilitychange() -> None:
    html = (ROOT / "spend_app" / "wealthfront_ui.html").read_text(encoding="utf-8")
    # Polling still stops while the page is hidden; the newer-database handoff adds a
    # second gate so a window showing the restart state stops polling as well.
    assert "if (!document.hidden && !upgradeStateLatched()) loadUsage(false, false, { background: true });" in html
    assert 'document.addEventListener("visibilitychange"' in html
