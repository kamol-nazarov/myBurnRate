"""Tests for Wave 2A desktop self-healing: port fallback, verified-PID restart,
watchdog fallback, Windows sleep/wake watcher, and WebView2 crash recovery."""

from __future__ import annotations

import atexit
import logging
import os
import sys
import threading
import time
import types
from pathlib import Path

import httpx
import pytest

from spend_app import connection_paths, native_desktop, service, tab_window, watchdog
from spend_app.error_codes import HUB_PROTOCOL_VERSION
from spend_app.native_desktop import (
    DemoClient,
    DesktopError,
    NativeClient,
    _is_burnrate_service_cmdline,
)
from spend_app.native_recovery import PowerResumeWatcher, WebViewCrashGuard
from spend_app.tab_window import TabHost, TabModel
from tests_spend.test_api import make_settings


def _wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _safe_symlink(link: Path, target: Path, *, target_is_directory: bool = False) -> bool:
    """Create a symlink or return False on Windows without symlink privileges."""
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
        return True
    except OSError:
        return False


class _Response:
    def __init__(self, status: int = 200, payload=None):
        self.status_code = status
        self._payload = payload
        self.is_success = 200 <= status < 300

    def json(self):
        return self._payload


class _DotNetEvent:
    """Minimal .NET event double supporting +=, -=, and fire()."""

    def __init__(self) -> None:
        self.handlers: list = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        if handler in self.handlers:
            self.handlers.remove(handler)
        return self

    def fire(self, sender, args) -> None:
        for handler in list(self.handlers):
            handler(sender, args)


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


# ---------------------------------------------------------------------------
# 1. service.write_port / read_port / serve() lifecycle
# ---------------------------------------------------------------------------


def test_service_write_and_read_port_atomic_and_validated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(tmp_path / "data"))
    assert service.port_file() == tmp_path / "data" / "run" / "burnrate.port"
    assert service.read_port() is None

    written = service.write_port(17335)
    assert written == service.port_file()
    assert service.read_port() == 17335
    # Atomic replace leaves no temp files behind.
    leftovers = list(written.parent.glob(".burnrate-port-*.tmp"))
    assert leftovers == []

    # Invalid ports raise on write.
    for bad in (0, -1, 65536, True, False, "17331", None):
        with pytest.raises(ValueError):
            service.write_port(bad)  # type: ignore[arg-type]

    # Corrupt / out-of-range / non-ASCII contents return None on read.
    for content in ("", "abc", "0", "65536", "-5", "17331\n17332", "\xff\xfe"):
        target = tmp_path / "corrupt.port"
        if isinstance(content, str) and content == "\xff\xfe":
            target.write_bytes(b"\xff\xfe")
        else:
            target.write_text(content, encoding="utf-8")
        assert service.read_port(target) is None


def test_service_port_file_rejects_symlinks_and_surrogates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_target = tmp_path / "outside.txt"
    real_target.write_text("17331\n", encoding="ascii")

    # Symlink file target is rejected on both read and write (when OS allows creating symlinks).
    link_file = tmp_path / "burnrate.port"
    if _safe_symlink(link_file, real_target):
        assert service.read_port(link_file) is None
        with pytest.raises(PermissionError):
            service.write_port(17339, link_file)
        assert real_target.read_text(encoding="ascii") == "17331\n"

    # Symlink parent directory is rejected on both read and write.
    real_dir = tmp_path / "real_run"
    real_dir.mkdir()
    (real_dir / "burnrate.port").write_text("17334\n", encoding="ascii")
    link_dir = tmp_path / "link_run"
    if _safe_symlink(link_dir, real_dir, target_is_directory=True):
        assert service.read_port(link_dir / "burnrate.port") is None
        with pytest.raises(PermissionError):
            service.write_port(17338, link_dir / "burnrate.port")

    # Surrogate reparse point (simulated on Linux via monkeypatch) is rejected.
    ordinary = tmp_path / "ordinary.port"
    service.write_port(17336, ordinary)
    assert service.read_port(ordinary) == 17336
    monkeypatch.setattr(
        connection_paths,
        "is_name_surrogate",
        lambda p: Path(p) == ordinary,
    )
    assert service.read_port(ordinary) is None
    with pytest.raises(PermissionError):
        service.write_port(17337, ordinary)


def test_service_serve_writes_port_updates_env_and_cleans_up_only_matching_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered_cleanups: list = []
    released_mutexes: list = []
    observed_while_running: dict = {}

    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("BURNRATE_PORT", "17331")
    monkeypatch.setattr(service, "acquire_mutex", lambda _name=None: object())
    monkeypatch.setattr(service, "release_mutex", lambda mutex: released_mutexes.append(mutex))
    monkeypatch.setattr(
        service, "configure_logging", lambda: tmp_path / "data" / "logs" / "dashboard.log"
    )
    monkeypatch.setattr(atexit, "register", lambda fn: registered_cleanups.append(fn))

    def fake_uvicorn_run(*_a, **_kw) -> None:
        observed_while_running["env_port"] = os.environ["BURNRATE_PORT"]
        observed_while_running["read_port"] = service.read_port()
        observed_while_running["pid_text"] = service.pid_file().read_text(encoding="utf-8")

    monkeypatch.setattr("uvicorn.run", fake_uvicorn_run)

    # Normal run writes pid/port while running and cleans both + releases mutex once in finally:.
    assert service.serve(host="127.0.0.1", port=17334) == 0
    assert observed_while_running == {
        "env_port": "17334",
        "read_port": 17334,
        "pid_text": str(os.getpid()),
    }
    assert not service.pid_file().exists()
    assert not service.port_file().exists()
    assert len(released_mutexes) == 1
    # Calling registered atexit cleanup afterwards is idempotent (no double-close).
    assert len(registered_cleanups) == 1
    registered_cleanups[0]()
    assert len(released_mutexes) == 1

    # When another PID takes ownership of burnrate.pid during run, cleanup must NOT delete pid or port file.
    def overwrite_pid(*_a, **_kw) -> None:
        service.pid_file().write_text(str(os.getpid() + 9999), encoding="utf-8")

    monkeypatch.setattr("uvicorn.run", overwrite_pid)
    assert service.serve(host="127.0.0.1", port=17334) == 0
    assert service.pid_file().exists()
    assert service.port_file().exists()

    # When our PID matches but burnrate.port belongs to a different port, cleanup must NOT unlink port_path.
    def overwrite_port(*_a, **_kw) -> None:
        service.write_port(17339)

    monkeypatch.setattr("uvicorn.run", overwrite_port)
    assert service.serve(host="127.0.0.1", port=17334) == 0
    assert not service.pid_file().exists()
    assert service.read_port() == 17339

    # Even if uvicorn.run raises, finally: cleans up and releases mutex once.
    before_releases = len(released_mutexes)

    def boom(*_a, **_kw) -> None:
        raise RuntimeError("uvicorn failed")

    monkeypatch.setattr("uvicorn.run", boom)
    with pytest.raises(RuntimeError, match="uvicorn failed"):
        service.serve(host="127.0.0.1", port=17334)
    assert len(released_mutexes) == before_releases + 1
    registered_cleanups[-1]()
    assert len(released_mutexes) == before_releases + 1


# ---------------------------------------------------------------------------
# 2. NativeClient.ensure_service dynamic port discovery & fallback
# ---------------------------------------------------------------------------


def test_ensure_service_explicit_port_still_refuses_foreign_without_spawning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path / "spend.db")
    service.write_port(17335, tmp_path / "run" / service.PORT_NAME)

    class ForeignClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            return _Response(200, {"service": "foreign-app"})

    monkeypatch.setattr(native_desktop.httpx, "Client", ForeignClient)
    monkeypatch.setattr(
        native_desktop.subprocess,
        "Popen",
        lambda *a, **kw: pytest.fail("must not spawn when allow_port_fallback=False"),
    )

    client = NativeClient(settings, port=17331)
    assert client.allow_port_fallback is False
    with pytest.raises(DesktopError, match="Another service"):
        client.ensure_service()
    assert client.port == 17331


@pytest.mark.parametrize("primary_mode", ["connect_error", "foreign"])
def test_ensure_service_fallback_adopts_live_recorded_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, primary_mode: str
) -> None:
    settings = make_settings(tmp_path / "spend.db")
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    service.write_port(17336, run_dir / service.PORT_NAME)
    (run_dir / service.PID_NAME).write_text("4321", encoding="ascii")
    probed_urls: list[str] = []

    class RoutingClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            probed_urls.append(url)
            if ":17331/" in url:
                if primary_mode == "connect_error":
                    raise httpx.ConnectError("not listening on default port")
                return _Response(200, {"service": "other-app"})
            if ":17336/api/hub/info" in url:
                return _Response(
                    200,
                    {"service": "burnrate", "protocolVersion": HUB_PROTOCOL_VERSION},
                )
            if ":17336/" in url:
                return _Response(
                    200,
                    {
                        "application": "burnrate",
                        "status": "ok",
                        "pid": 4321,
                        "protocolVersion": HUB_PROTOCOL_VERSION,
                    },
                )
            raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(native_desktop.httpx, "Client", RoutingClient)
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == 4321)
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "python3 -m spend_app.service --port 17336" if pid == 4321 else None,
    )
    monkeypatch.setattr(
        native_desktop.subprocess,
        "Popen",
        lambda *a, **kw: pytest.fail("must adopt recorded live port without spawning"),
    )

    client = NativeClient(settings, port=17331, allow_port_fallback=True)
    client._session_token = "stale-session"
    client.ensure_service()

    assert client.port == 17336
    assert client.base_url == "http://127.0.0.1:17336"
    assert client._session_token is None
    assert any(":17336/healthz?supervisor=1" in u for u in probed_urls)


def test_ensure_service_fallback_scans_and_spawns_on_available_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path / "spend.db")
    spawned: list[tuple[list[str], dict]] = []

    # Hermetically mark 17332 occupied so fallback scan must skip it without binding host ports.
    monkeypatch.setattr(
        NativeClient,
        "_is_loopback_port_available",
        staticmethod(lambda port: port != 17332),
    )

    class FallbackHttpClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            if ":17331/" in url:
                return _Response(200, {"service": "foreign-occupant"})
            return _Response(
                200,
                {
                    "application": "burnrate",
                    "status": "ok",
                    "pid": 7777,
                    "protocolVersion": HUB_PROTOCOL_VERSION,
                },
            )

    class DummyProc:
        def poll(self):
            return None

    def fake_popen(cmd, **kwargs):
        spawned.append((list(cmd), dict(kwargs.get("env") or {})))
        return DummyProc()

    monkeypatch.setattr(native_desktop.httpx, "Client", FallbackHttpClient)
    monkeypatch.setattr(native_desktop.subprocess, "Popen", fake_popen)

    client = NativeClient(settings, port=17331, allow_port_fallback=True)
    client._session_token = "old-token"
    client.ensure_service()

    assert client.port == 17333
    assert 17333 <= client.port <= 17350
    assert client.base_url == f"http://127.0.0.1:{client.port}"
    assert client._session_token is None
    assert len(spawned) == 1
    cmd, env = spawned[0]
    assert str(client.port) in cmd
    assert env["BURNRATE_PORT"] == str(client.port)


@pytest.mark.parametrize(
    ("payload", "expected_code"),
    [
        ({"application": "burnrate", "status": "ok", "pid": 4321}, "APP-901"),
        (
            {
                "application": "burnrate",
                "status": "ok",
                "pid": 4321,
                "protocolVersion": HUB_PROTOCOL_VERSION - 1,
            },
            "APP-901",
        ),
        (
            {
                "application": "burnrate",
                "status": "ok",
                "pid": 4321,
                "protocolVersion": HUB_PROTOCOL_VERSION + 1,
            },
            "APP-902",
        ),
    ],
)
def test_ensure_service_fallback_never_bypasses_protocol_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: dict, expected_code: str
) -> None:
    settings = make_settings(tmp_path / "spend.db")
    service.write_port(17337, tmp_path / "run" / service.PORT_NAME)

    class MismatchClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            return _Response(200, payload)

    monkeypatch.setattr(native_desktop.httpx, "Client", MismatchClient)
    monkeypatch.setattr(
        native_desktop.subprocess,
        "Popen",
        lambda *a, **kw: pytest.fail("must not spawn on APP-901/APP-902"),
    )

    client = NativeClient(settings, port=17331, allow_port_fallback=True)
    with pytest.raises(DesktopError) as exc_info:
        client.ensure_service()
    assert exc_info.value.code == expected_code
    assert client.port == 17331


def test_native_desktop_main_sets_allow_port_fallback_only_when_port_implicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    settings = make_settings(tmp_path / "spend.db")
    seen_clients: list[NativeClient] = []

    fake_webview_errors = types.ModuleType("webview.errors")
    fake_webview_errors.WebViewException = RuntimeError
    fake_webview = types.ModuleType("webview")
    fake_webview.errors = fake_webview_errors
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setitem(sys.modules, "webview.errors", fake_webview_errors)

    import spend_app.wealthfront_window as wf

    def fake_run_webview(client, **_kwargs):
        seen_clients.append(client)
        return 0

    monkeypatch.setattr(wf, "run_webview", fake_run_webview)
    monkeypatch.setattr(native_desktop, "load_user_env", lambda: None)
    monkeypatch.delenv("BURNRATE_TK_FALLBACK", raising=False)
    monkeypatch.delenv("BURNRATE_PORT", raising=False)

    # Implicit port -> allow_port_fallback=True
    assert native_desktop.main(settings=settings, demo=False, port=None) == 0
    assert seen_clients[-1].port == 17331
    assert seen_clients[-1].allow_port_fallback is True

    # Explicit --port -> allow_port_fallback=False
    assert native_desktop.main(settings=settings, demo=False, port=17331) == 0
    assert seen_clients[-1].port == 17331
    assert seen_clients[-1].allow_port_fallback is False

    # Explicit BURNRATE_PORT -> allow_port_fallback=False
    monkeypatch.setenv("BURNRATE_PORT", "17401")
    assert native_desktop.main(settings=settings, demo=False, port=None) == 0
    assert seen_clients[-1].port == 17401
    assert seen_clients[-1].allow_port_fallback is False


# ---------------------------------------------------------------------------
# 3. NativeClient.restart_service verified-PID ownership & DemoClient
# ---------------------------------------------------------------------------


def test_cmdline_matcher_accepts_burnrate_service_and_rejects_unrelated() -> None:
    assert _is_burnrate_service_cmdline("pythonw.exe -m spend_app.service --port 17331")
    assert _is_burnrate_service_cmdline("/usr/bin/python3 -m spend_app.service --port 17334")
    assert _is_burnrate_service_cmdline("/usr/bin/python3.12 -u -mspend_app.service")
    assert _is_burnrate_service_cmdline("/usr/bin/python3 -um spend_app.service --port 17331")
    assert _is_burnrate_service_cmdline("/usr/bin/python3 -Bm spend_app.service")
    assert _is_burnrate_service_cmdline("/usr/bin/python3 -Oum spend_app.service")
    assert _is_burnrate_service_cmdline("/usr/bin/python3 -umspend_app.service")
    assert _is_burnrate_service_cmdline("/usr/bin/python3 -uW ignore -m spend_app.service")
    assert _is_burnrate_service_cmdline("/usr/bin/python3 -Xutf8 -um spend_app serve")
    assert _is_burnrate_service_cmdline("python3 /home/dev/repo/spend_app/service.py --port 17331")
    assert _is_burnrate_service_cmdline(
        r'"C:\Users\dev\AppData\Local\Programs\BURNRATE\BURNRATE.exe" --service --port 17331'
    )
    assert _is_burnrate_service_cmdline("burnrate serve --port 17331")
    assert _is_burnrate_service_cmdline("python -m spend_app serve --port 17331")

    for unrelated in (
        None,
        "",
        "notepad.exe",
        "vim spend_app/service.py",
        "git diff spend_app/service.py",
        "rg -m spend_app.service",
        "/usr/bin/python3 -m http.server 17331",
        "/usr/bin/python3 -m pytest spend_app/service.py",
        "/usr/bin/python3 -c 'import spend_app.service'",
        "/usr/bin/python3 -uc 'import spend_app.service'",
        '/usr/bin/python3 -uc "spend_app/service.py"',
        "/usr/bin/python3 -Bc 'spend_app/service.py'",
        "/usr/bin/python3 -um http.server 17331",
        "/usr/bin/python3 other.py spend_app/service.py",
        "BURNRATE.exe",
        "BURNRATE.exe --demo --port 17331",
        "BURNRATE.exe --demo serve",
        "myburnrate.exe --service --port 17331",
        "burnrate-helper.exe serve",
        "otherapp.exe --service --port 17331",
        "python watch.py --check spend_app.api:app",
    ):
        assert not _is_burnrate_service_cmdline(unrelated), unrelated


def test_restart_service_refuses_to_kill_unrelated_or_self_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    settings = make_settings(tmp_path / "spend.db")
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True)
    pid_path = run_dir / service.PID_NAME

    killed: list[int] = []
    ensured: list[bool] = []
    live_pid_box = [54321]

    class LiveSupervisorClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            return _Response(
                200,
                {
                    "application": "burnrate",
                    "status": "ok",
                    "pid": live_pid_box[0],
                    "protocolVersion": HUB_PROTOCOL_VERSION,
                },
            )

    monkeypatch.setattr(native_desktop.httpx, "Client", LiveSupervisorClient)
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "notepad.exe" if pid == 54321 else None,
    )
    monkeypatch.setattr(
        native_desktop,
        "_terminate_verified_pid",
        lambda pid, **_kw: killed.append(pid) or True,
    )

    client = NativeClient(settings, port=17331)
    monkeypatch.setattr(client, "ensure_service", lambda: ensured.append(True))

    # A LIVE health_pid resolving to an unrelated process refuses without killing.
    with caplog.at_level(logging.WARNING, logger="spend_app.native_desktop"):
        result = client.restart_service()
    assert result["ok"] is False
    assert "refusing" in result["error"].lower()
    assert killed == []
    assert ensured == []
    assert any("Refusing to terminate PID 54321" in r.getMessage() for r in caplog.records)

    # A LIVE health_pid matching current process PID or PID 1 also refuses without killing.
    for forbidden_pid in (os.getpid(), 1):
        live_pid_box[0] = forbidden_pid
        res = client.restart_service()
        assert res["ok"] is False
        assert killed == []
        assert ensured == []

    # Contrast: a STALE burnrate.pid (service is down, no live health_pid) pointing to
    # a recycled unrelated PID, os.getpid(), PID 1, or ACCESS_DENIED must WARN and SKIP
    # terminating rather than bricking restart!
    class DownClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            raise httpx.ConnectError("down")

    monkeypatch.setattr(native_desktop.httpx, "Client", DownClient)
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda _pid: True)
    for stale_pid, cmd in (
        (54321, "notepad.exe"),
        (os.getpid(), "python3"),
        (1, "/sbin/init"),
        (65432, None),  # ACCESS_DENIED live process
    ):
        pid_path.write_text(f"{stale_pid}\n", encoding="ascii")
        monkeypatch.setattr(
            native_desktop,
            "_read_process_command_line",
            lambda _pid, _cmd=cmd: _cmd,
        )
        caplog.clear()
        ensured.clear()
        with caplog.at_level(logging.WARNING, logger="spend_app.native_desktop"):
            res = client.restart_service()
        assert res == {"ok": True, "port": 17331}
        assert killed == []
        assert ensured == [True]
        assert any("Ignoring stale burnrate.pid" in r.getMessage() for r in caplog.records)


def test_restart_service_terminates_verified_pid_clears_state_and_ensures_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path / "spend.db")
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True)
    (run_dir / service.PID_NAME).write_text("42420\n", encoding="ascii")
    stopped_marker = run_dir / "stopped"
    stopped_marker.write_text("2026-10-19T00:00:00Z", encoding="utf-8")

    # Even a protocol-mismatched BURNRATE supervisor response provides a candidate PID.
    class MismatchHealthClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            return _Response(
                200,
                {
                    "application": "burnrate",
                    "status": "ok",
                    "pid": 42420,
                    "protocolVersion": HUB_PROTOCOL_VERSION - 1,
                },
            )

    terminated: list[int] = []
    ensured: list[int] = []

    monkeypatch.setattr(native_desktop.httpx, "Client", MismatchHealthClient)
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "pythonw.exe -m spend_app.service --port 17331" if pid == 42420 else None,
    )
    monkeypatch.setattr(
        native_desktop,
        "_terminate_verified_pid",
        lambda pid, **_kw: terminated.append(pid) or True,
    )

    client = NativeClient(settings, port=17331)
    client._session_token = "cached-session-token"
    monkeypatch.setattr(client, "ensure_service", lambda: ensured.append(client.port))

    result = client.restart_service()
    assert result == {"ok": True, "port": 17331}
    assert terminated == [42420]
    assert ensured == [17331]
    assert client._session_token is None
    assert not stopped_marker.exists()


def test_demo_client_restart_service_is_disabled() -> None:
    result = DemoClient().restart_service()
    assert result == {
        "ok": False,
        "error": "Service restart is disabled in demo mode.",
    }


# ---------------------------------------------------------------------------
# 4. watchdog port discovery & Python fallback restart
# ---------------------------------------------------------------------------


def test_watchdog_main_uses_recorded_port_when_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.delenv("BURNRATE_PORT", raising=False)
    service.write_port(17338)
    service.pid_file().write_text("44556", encoding="ascii")
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == 44556)
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "python3 -m spend_app.service --port 17338" if pid == 44556 else None,
    )

    seen_ports: list[int] = []
    monkeypatch.setattr("spend_app.config.load_user_env", lambda: None)
    monkeypatch.setattr(watchdog, "_configure_logging", lambda: None)
    monkeypatch.setattr(
        watchdog,
        "check_once",
        lambda *, port, dry_run=False, token=None: seen_ports.append(port) or "ok",
    )

    assert watchdog.main([]) == 0
    assert seen_ports == [17338]

    # Explicit --port overrides burnrate.port.
    assert watchdog.main(["--port", "17444"]) == 0
    assert seen_ports[-1] == 17444

    # BURNRATE_PORT overrides burnrate.port when --port is omitted.
    monkeypatch.setenv("BURNRATE_PORT", "17455")
    assert watchdog.main([]) == 0
    assert seen_ports[-1] == 17455


def test_watchdog_restart_falls_back_to_python_when_ps1_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.delenv("BURNRATE_PORT", raising=False)
    service.write_port(17339)
    service.pid_file().write_text("44557", encoding="ascii")
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == 44557)
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "python3 -m spend_app.service --port 17339" if pid == 44557 else None,
    )
    monkeypatch.setattr(watchdog, "restart_script", lambda: tmp_path / "missing-restart.ps1")

    called: list[tuple[int, bool]] = []

    def fake_restart_service(self: NativeClient) -> dict:
        called.append((self.port, self.allow_port_fallback))
        return {"ok": True, "port": self.port}

    monkeypatch.setattr(NativeClient, "restart_service", fake_restart_service)

    ok, output = watchdog.restart()
    assert ok is True
    assert "17339" in output
    assert called == [(17339, True)]

    # Propagates failure error message cleanly.
    monkeypatch.setattr(
        NativeClient,
        "restart_service",
        lambda self: {"ok": False, "error": "refused unverified pid"},
    )
    ok, output = watchdog.restart()
    assert ok is False
    assert "refused unverified pid" in output


# ---------------------------------------------------------------------------
# 5. PowerResumeWatcher
# ---------------------------------------------------------------------------


def test_power_resume_watcher_filters_debounces_runs_off_thread_and_disposes() -> None:
    clock = _FakeClock(start=0.0)
    events = types.SimpleNamespace(PowerModeChanged=_DotNetEvent())
    modes = types.SimpleNamespace(Resume="Resume", Suspend="Suspend", StatusChange="StatusChange")

    caller_thread = threading.current_thread().ident
    invocations: list[tuple[int | None, str]] = []
    fired = threading.Event()

    def on_resume() -> None:
        invocations.append((threading.current_thread().ident, threading.current_thread().name))
        fired.set()

    watcher = PowerResumeWatcher(
        on_resume,
        debounce_seconds=3.0,
        clock=clock,
        system_events=events,
        power_modes=modes,
    )
    assert watcher.start() is True
    assert len(events.PowerModeChanged.handlers) == 1

    # Ignore Suspend and StatusChange.
    events.PowerModeChanged.fire(None, types.SimpleNamespace(Mode=modes.Suspend))
    events.PowerModeChanged.fire(None, types.SimpleNamespace(Mode=modes.StatusChange))
    time.sleep(0.05)
    assert invocations == []

    # First Resume fires immediately on a daemon worker thread (even at t=0.0!).
    events.PowerModeChanged.fire(None, types.SimpleNamespace(Mode=modes.Resume))
    assert fired.wait(2.0)
    assert len(invocations) == 1
    assert invocations[0][0] != caller_thread
    assert invocations[0][1] == "burnrate-power-resume"

    # Rapid back-to-back Resume within 3s is debounced.
    fired.clear()
    clock.advance(1.5)
    events.PowerModeChanged.fire(None, types.SimpleNamespace(Mode=modes.Resume))
    time.sleep(0.05)
    assert len(invocations) == 1

    # After debounce window passes, another Resume fires.
    clock.advance(2.0)  # total elapsed 3.5s >= 3.0s
    events.PowerModeChanged.fire(None, types.SimpleNamespace(Mode="Resume"))
    assert fired.wait(2.0)
    assert len(invocations) == 2

    # Dispose unsubscribes idempotently and prevents further callbacks.
    watcher.dispose()
    watcher.dispose()
    assert events.PowerModeChanged.handlers == []
    clock.advance(10.0)
    events.PowerModeChanged.fire(None, types.SimpleNamespace(Mode=modes.Resume))
    time.sleep(0.05)
    assert len(invocations) == 2


def test_power_resume_watcher_returns_false_on_non_windows_without_injection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("spend_app.native_recovery.sys.platform", "linux")
    watcher = PowerResumeWatcher(lambda: None)
    assert watcher.start() is False
    watcher.dispose()


# ---------------------------------------------------------------------------
# 6. WebViewCrashGuard
# ---------------------------------------------------------------------------


def test_webview_crash_guard_immediate_attach_rate_limits_and_disposes() -> None:
    clock = _FakeClock(start=10.0)
    caller_thread = threading.current_thread().ident
    recovered: list[tuple[str, int | None, str]] = []
    event_lock = threading.Lock()

    def on_recover(kind: str) -> None:
        with event_lock:
            recovered.append(
                (kind, threading.current_thread().ident, threading.current_thread().name)
            )

    core = types.SimpleNamespace(ProcessFailed=_DotNetEvent())
    wv = types.SimpleNamespace(
        CoreWebView2=core,
        CoreWebView2InitializationCompleted=_DotNetEvent(),
    )
    native = types.SimpleNamespace(webview=wv)

    guard = WebViewCrashGuard(
        on_recover=on_recover,
        max_recoveries=3,
        window_seconds=60.0,
        clock=clock,
    )
    assert guard.attach(native) is True
    assert len(core.ProcessFailed.handlers) == 1
    assert len(wv.CoreWebView2InitializationCompleted.handlers) == 1

    # 1st, 2nd, 3rd failures within 60s trigger recovery off-thread.
    for idx, kind in enumerate(("RenderProcessExited", "BrowserProcessExited", "RenderProcessUnresponsive"), start=1):
        clock.advance(5.0)
        core.ProcessFailed.fire(core, types.SimpleNamespace(ProcessFailedKind=kind))
        assert _wait_for(lambda expected=idx: len(recovered) == expected)
        assert guard.recovery_count == idx
        assert guard.exhausted is False

    assert all(tid != caller_thread and name == "burnrate-webview-recover" for _, tid, name in recovered)
    assert [k for k, _, _ in recovered] == [
        "RenderProcessExited",
        "BrowserProcessExited",
        "RenderProcessUnresponsive",
    ]

    # 4th failure within 60s is suppressed and marks exhausted=True.
    clock.advance(5.0)  # t=30.0 (first was at t=15.0)
    core.ProcessFailed.fire(core, types.SimpleNamespace(ProcessFailedKind="RenderProcessExited"))
    time.sleep(0.05)
    assert guard.recovery_count == 3
    assert guard.exhausted is True
    assert len(recovered) == 3

    # Once 60s elapses past the 1st failure (t=75.0 >= 15.0 + 60.0), recovery is allowed again.
    clock.advance(45.0)  # t=75.0
    core.ProcessFailed.fire(core, types.SimpleNamespace(ProcessFailedKind="GpuProcessExited"))
    assert _wait_for(lambda: len(recovered) == 4)
    assert guard.recovery_count == 4
    assert guard.exhausted is False
    assert recovered[-1][0] == "GpuProcessExited"

    # Dispose idempotently unsubscribes both events.
    guard.dispose()
    guard.dispose()
    assert core.ProcessFailed.handlers == []
    assert wv.CoreWebView2InitializationCompleted.handlers == []


def test_webview_crash_guard_delayed_init_and_fake_window_safety() -> None:
    recovered: list[str] = []
    guard = WebViewCrashGuard(on_recover=recovered.append)

    # Safe on None or fake natives without webview.
    assert guard.attach(None) is False
    assert guard.attach(object()) is False

    # Delayed CoreWebView2InitializationCompleted attaches ProcessFailed once ready.
    wv = types.SimpleNamespace(
        CoreWebView2=None,
        CoreWebView2InitializationCompleted=_DotNetEvent(),
    )
    native = types.SimpleNamespace(webview=wv)
    assert guard.attach(native) is True
    assert len(wv.CoreWebView2InitializationCompleted.handlers) == 1

    # Failed init does nothing.
    wv.CoreWebView2InitializationCompleted.fire(wv, types.SimpleNamespace(IsSuccess=False))

    # Successful init subscribes ProcessFailed on the newly created CoreWebView2.
    core = types.SimpleNamespace(ProcessFailed=_DotNetEvent())
    wv.CoreWebView2 = core
    wv.CoreWebView2InitializationCompleted.fire(wv, types.SimpleNamespace(IsSuccess=True))
    assert len(core.ProcessFailed.handlers) == 1

    core.ProcessFailed.fire(core, types.SimpleNamespace(ProcessFailedKind="FrameRenderProcessExited"))
    assert _wait_for(lambda: recovered == ["FrameRenderProcessExited"])

    guard.dispose()
    assert core.ProcessFailed.handlers == []
    assert wv.CoreWebView2InitializationCompleted.handlers == []


# ---------------------------------------------------------------------------
# 7. TabHost crash guard integration & dispose()
# ---------------------------------------------------------------------------


def test_tab_host_crash_guard_reloads_html_repushes_state_and_disposes() -> None:
    class FakeStore:
        def update(self, changes):
            pass

        def read(self):
            return {}

    core = types.SimpleNamespace(ProcessFailed=_DotNetEvent())
    wv = types.SimpleNamespace(
        CoreWebView2=core,
        CoreWebView2InitializationCompleted=_DotNetEvent(),
    )
    native = types.SimpleNamespace(webview=wv)

    loaded_html: list[str] = []
    js_calls: list[str] = []
    destroyed: list[bool] = []
    loaded_event = _DotNetEvent()

    class FakeTabWindow:
        def __init__(self) -> None:
            self.native = native
            self.events = types.SimpleNamespace(loaded=loaded_event)

        def load_html(self, html: str) -> None:
            loaded_html.append(html)

        def evaluate_js(self, script: str) -> None:
            js_calls.append(script)

        def destroy(self) -> None:
            destroyed.append(True)

    model = TabModel()
    model.publish_report({"providers": []})
    latest_payload = model.payload(dark=True)

    host = TabHost(
        FakeTabWindow(),
        store=FakeStore(),
        persist=False,
        html_loader=lambda: "<html><body>tab-reloaded</body></html>",
    )
    # Trigger loaded event -> attaches crash_guard.
    loaded_event.fire(None, None)
    assert len(core.ProcessFailed.handlers) == 1

    # Push a payload so TabHost holds the latest TabModel state.
    host.push(latest_payload)
    assert _wait_for(lambda: len(js_calls) == 1)
    js_calls.clear()

    # Simulate WebView2 renderer crash -> reloads tab HTML and re-pushes payload.
    core.ProcessFailed.fire(core, types.SimpleNamespace(ProcessFailedKind="RenderProcessExited"))
    assert _wait_for(lambda: len(loaded_html) == 1 and len(js_calls) == 1)
    assert loaded_html[0] == "<html><body>tab-reloaded</body></html>"
    assert "burnrateTab.update" in js_calls[0]
    assert '"state": "empty"' in js_calls[0]

    # TabHost.dispose() unsubscribes WebView2 events cleanly.
    host.dispose()
    assert core.ProcessFailed.handlers == []
    assert wv.CoreWebView2InitializationCompleted.handlers == []
    assert loaded_event.handlers == []

    # TabHost.shutdown() destroys the window and keeps crash guard disposed.
    host.shutdown()
    assert host.quitting is True
    assert destroyed == [True]
    assert tab_window.TAB_HEIGHT == 40


def test_tab_host_on_before_show_attaches_and_uses_on_reflow_on_crash() -> None:
    class FakeStore:
        def update(self, changes):
            pass

        def read(self):
            return {}

    core = types.SimpleNamespace(ProcessFailed=_DotNetEvent())
    wv = types.SimpleNamespace(
        CoreWebView2=core,
        CoreWebView2InitializationCompleted=_DotNetEvent(),
    )
    native = types.SimpleNamespace(webview=wv)

    loaded_html: list[str] = []
    reflowed: list[str] = []

    class FakeTabWindow:
        def __init__(self) -> None:
            self.native = native

        def load_html(self, html: str) -> None:
            loaded_html.append(html)

        def evaluate_js(self, script: str) -> None:
            pass

        def destroy(self) -> None:
            pass

    host = TabHost(
        FakeTabWindow(),
        store=FakeStore(),
        persist=False,
        html_loader=lambda: "<html>tab-before-show</html>",
    )
    host.on_reflow = lambda: reflowed.append(threading.current_thread().name)
    host.on_before_show(on_close_request=lambda: None, dark=True)
    assert len(core.ProcessFailed.handlers) == 1

    core.ProcessFailed.fire(core, types.SimpleNamespace(ProcessFailedKind="BrowserProcessExited"))
    assert _wait_for(lambda: len(loaded_html) == 1 and len(reflowed) == 1)
    assert loaded_html == ["<html>tab-before-show</html>"]
    assert reflowed == ["burnrate-webview-recover"]

    host.dispose()
    assert core.ProcessFailed.handlers == []


def test_restart_service_handles_stale_dead_pid_and_ignores_symlinked_stopped_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path / "spend.db")
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True)
    (run_dir / service.PID_NAME).write_text("987654\n", encoding="ascii")

    outside = tmp_path / "outside-keep.txt"
    outside.write_text("do-not-delete", encoding="utf-8")
    stopped_link = run_dir / "stopped"
    has_symlink = _safe_symlink(stopped_link, outside)

    class DownClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            raise httpx.ConnectError("down")

    ensured: list[bool] = []
    monkeypatch.setattr(native_desktop.httpx, "Client", DownClient)
    monkeypatch.setattr(native_desktop, "_read_process_command_line", lambda _pid: None)
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda _pid: False)

    client = NativeClient(settings, port=17331)
    monkeypatch.setattr(client, "ensure_service", lambda: ensured.append(True))

    result = client.restart_service()
    assert result == {"ok": True, "port": 17331}
    assert ensured == [True]
    # Symlinked stopped marker must never be unlinked or followed.
    assert outside.exists()
    if has_symlink:
        assert stopped_link.is_symlink()


def test_desktop_bridge_restart_service_propagates_unverified_pid_refusal(
    tmp_path: Path,
) -> None:
    from spend_app.wealthfront_window import DesktopBridge

    class RefusingClient:
        port = 17331
        settings = make_settings(tmp_path / "spend.db")

        def ensure_service(self) -> None:
            raise AssertionError("ensure_service must not run when restart_service refuses")

        def restart_service(self) -> dict:
            return {"ok": False, "error": "Refused to stop unverified process.", "code": "APP-901"}

    bridge = DesktopBridge(RefusingClient(), demo=False)
    bridge._service_ready = True
    res = bridge.restart_service()
    assert res["ok"] is False
    assert res["code"] == "APP-901"
    assert "unverified" in (res["error"] or "")
    assert bridge._service_ready is False


def test_window_host_wires_power_resume_and_webview_crash_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import native_geometry
    from spend_app.native_prefs import PreferenceStore
    from spend_app.wealthfront.fade import WindowOpacityController
    from spend_app.wealthfront.host import WindowHost
    from spend_app.wealthfront_window import DesktopBridge

    settings = make_settings(tmp_path / "spend.db")
    ensured: list[bool] = []
    api_calls: list[tuple[str, dict | None]] = []
    refreshed: list[bool] = []
    loaded_html: list[str] = []

    class FakeClient:
        port = 17331

        def __init__(self) -> None:
            self.settings = settings

        def ensure_service(self) -> None:
            ensured.append(True)

        def request(self, path: str, body: dict | None = None) -> dict:
            api_calls.append((path, body))
            return {"ok": True}

    core = types.SimpleNamespace(ProcessFailed=_DotNetEvent())
    core_after_reload = types.SimpleNamespace(ProcessFailed=_DotNetEvent())
    native = types.SimpleNamespace(
        webview=types.SimpleNamespace(
            CoreWebView2=core,
            CoreWebView2InitializationCompleted=_DotNetEvent(),
        ),
    )

    class FakeWindow:
        def __init__(self) -> None:
            self.native = native

        def load_html(self, html: str) -> None:
            # Simulate a fresh CoreWebView2 instance created during reload.
            native.webview.CoreWebView2 = core_after_reload
            loaded_html.append(html)

    prefs_path = tmp_path / "prefs.json"
    store = PreferenceStore(prefs_path)
    bridge = DesktopBridge(FakeClient(), demo=False, preferences=prefs_path)
    opacity = WindowOpacityController(
        bridge,
        lambda: 0,
        api=types.SimpleNamespace(set_alpha=lambda *a, **k: None),
    )
    tracker = native_geometry.GeometryTracker(store, lambda: 0)
    host = WindowHost(
        FakeWindow(),
        bridge,
        [0],
        opacity=opacity,
        tracker=tracker,
        saved_geometry=None,
        tray_enabled=False,
        alerts_enabled=False,
        updates_enabled=False,
        store=store,
        icon_path=None,
    )
    monkeypatch.setattr(host, "refresh_page", lambda: refreshed.append(True))
    monkeypatch.setattr(host, "_sync_glass_after_system_change", lambda: None)
    monkeypatch.setattr("spend_app.wealthfront_window.load_ui_html", lambda *a, **k: "<html>reloaded</html>")

    # Power resume ensures service, marks bridge ready, posts /api/sync/backoff/reset, and refreshes UI.
    assert bridge._service_ready is False
    host._on_power_resume()
    assert ensured == [True]
    assert bridge._service_ready is True
    assert ("/api/sync/backoff/reset", {}) in api_calls
    assert refreshed == [True]

    # Attach crash guard and simulate a ProcessFailed event on the main WebView2.
    assert host.crash_guard.attach(native) is True
    core.ProcessFailed.fire(None, types.SimpleNamespace(ProcessFailedKind="RenderProcessExited"))
    assert _wait_for(lambda: loaded_html == ["<html>reloaded</html>"] and len(refreshed) == 2)
    # Crash guard must re-attach to the newly loaded CoreWebView2 instance.
    assert len(core_after_reload.ProcessFailed.handlers) == 1

    # Shutdown cleanly disposes both recovery controllers.
    host.shutdown()
    assert core.ProcessFailed.handlers == []
    assert core_after_reload.ProcessFailed.handlers == []


# ---------------------------------------------------------------------------
# Round 1 Fix Agent C regression tests
# ---------------------------------------------------------------------------


def test_adopt_recorded_port_does_not_leak_access_key_to_foreign_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app.local_access import ensure_local_key

    settings = make_settings(tmp_path / "spend.db")
    secret_key = ensure_local_key(settings.database_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True)
    service.write_port(17338, run_dir / service.PORT_NAME)
    (run_dir / service.PID_NAME).write_text("44556", encoding="ascii")

    seen_requests: list[tuple[str, dict]] = []

    class SpyClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            seen_requests.append((url, dict(kwargs.get("headers") or {})))
            if url.endswith("/healthz"):
                return _Response(200, {"status": "ok"})
            if url.endswith("/api/hub/info"):
                return _Response(404, {"detail": "not found"})
            return _Response(200, {"application": "burnrate", "pid": 44556})

    monkeypatch.setattr(native_desktop.httpx, "Client", SpyClient)
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda _pid: True)
    monkeypatch.setattr(native_desktop, "_read_process_command_line", lambda _pid: "nginx -g daemon off;")

    client = NativeClient(settings, port=17331)

    # Case 1: burnrate.pid points to an unrelated process -> ZERO HTTP requests and ZERO Bearer.
    assert client._adopt_recorded_port() is False
    assert seen_requests == []

    # Case 2: burnrate.pid absent -> ZERO HTTP requests and ZERO Bearer (never adopt port without PID).
    (run_dir / service.PID_NAME).unlink()
    assert client._adopt_recorded_port() is False
    assert seen_requests == []

    # Case 3: burnrate.pid verified, listener returns {"status": "ok"} on /healthz but fails /api/hub/info
    # -> rejected with ZERO Authorization headers sent!
    (run_dir / service.PID_NAME).write_text("44556", encoding="ascii")
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "python3 -m spend_app.service" if pid == 44556 else "python -m http.server",
    )
    assert client._adopt_recorded_port() is False
    assert [u for u, _ in seen_requests] == [
        "http://127.0.0.1:17338/healthz",
        "http://127.0.0.1:17338/api/hub/info",
    ]
    assert all("Authorization" not in hdrs for _, hdrs in seen_requests)
    assert client.port == 17331

    # Case 4: Verified burnrate.pid + valid /healthz & /api/hub/info, but supervisor reports foreign PID -> rejected!
    seen_requests.clear()

    class MixedClient(SpyClient):
        def get(self, url, **kwargs):
            seen_requests.append((url, dict(kwargs.get("headers") or {})))
            if url.endswith("/healthz"):
                return _Response(200, {"status": "ok"})
            if url.endswith("/api/hub/info"):
                return _Response(
                    200, {"service": "burnrate", "protocolVersion": HUB_PROTOCOL_VERSION}
                )
            return _Response(
                200,
                {
                    "application": "burnrate",
                    "status": "ok",
                    "protocolVersion": HUB_PROTOCOL_VERSION,
                    "pid": 99001,
                },
            )

    monkeypatch.setattr(native_desktop.httpx, "Client", MixedClient)
    assert client._adopt_recorded_port() is False
    assert "Authorization" not in seen_requests[0][1]
    assert "Authorization" not in seen_requests[1][1]
    assert seen_requests[2][0] == "http://127.0.0.1:17338/healthz?supervisor=1"
    assert seen_requests[2][1].get("Authorization") == f"Bearer {secret_key}"
    assert client.port == 17331

    # Case 5: Valid BURNRATE cmdline passes all checks and adopts recorded port.
    seen_requests.clear()
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda _pid: "python3 -m spend_app.service",
    )
    assert client._adopt_recorded_port() is True
    assert client.port == 17338


def test_terminate_verified_pid_posix_sigkill_escalation_and_reverify_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import signal

    monkeypatch.setattr(native_desktop.sys, "platform", "linux")
    signals_sent: list[tuple[int, int]] = []
    alive = [True]

    def fake_kill(pid: int, sig: int) -> None:
        signals_sent.append((pid, sig))
        if sig == getattr(signal, "SIGKILL", 9):
            alive[0] = False

    monkeypatch.setattr(native_desktop.os, "kill", fake_kill)
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda _pid: alive[0])
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda _pid: "python3 -m spend_app.service",
    )
    monkeypatch.setattr(native_desktop.time, "sleep", lambda _s: None)

    now = [0.0]

    def stepping_monotonic() -> float:
        now[0] += 2.6
        return now[0]

    monkeypatch.setattr(native_desktop.time, "monotonic", stepping_monotonic)

    stopped = native_desktop._terminate_verified_pid(77123, timeout=10.0)
    assert stopped is True
    assert signals_sent == [(77123, signal.SIGTERM), (77123, getattr(signal, "SIGKILL", 9))]

    # If the PID was recycled to an unrelated process before SIGKILL, refuse SIGKILL.
    signals_sent.clear()
    alive[0] = True
    now[0] = 0.0
    cmdlines = iter(["python3 -m spend_app.service", "vim notes.txt"])
    monkeypatch.setattr(native_desktop, "_read_process_command_line", lambda _pid: next(cmdlines))

    stopped2 = native_desktop._terminate_verified_pid(77124, timeout=10.0)
    assert stopped2 is False
    assert signals_sent == [(77124, signal.SIGTERM)]


def test_native_client_spawn_env_fallback_toctou_retry_and_request_origin_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app.local_access import ensure_local_key

    settings = make_settings(tmp_path / "data" / "spend.db")
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    ensure_local_key(settings.database_path)

    spawned_envs: list[dict[str, str]] = []
    spawned_ports: list[int] = []
    attempt = [0]
    occupied_ports: set[int] = set()

    class FakeProc:
        def __init__(self, alive: bool) -> None:
            self._alive = alive

        def poll(self):
            return None if self._alive else 1

    def fake_popen(cmd, **kwargs):
        env = dict(kwargs.get("env") or {})
        spawned_envs.append(env)
        p = int(env["BURNRATE_PORT"])
        spawned_ports.append(p)
        attempt[0] += 1
        if attempt[0] == 1:
            # Simulate another process grabbing candidate 17332 in the TOCTOU window.
            occupied_ports.add(p)
            return FakeProc(alive=False)
        return FakeProc(alive=True)

    monkeypatch.setattr(native_desktop.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        NativeClient,
        "_is_loopback_port_available",
        staticmethod(lambda p: p in {17332, 17333} and p not in occupied_ports),
    )
    monkeypatch.setattr(native_desktop.time, "sleep", lambda _s: None)

    client = NativeClient(settings, port=17331, allow_port_fallback=True)

    def fake_health_check(port: int) -> bool:
        if port == 17331:
            raise DesktopError("Another service is using BURNRATE's local port.")
        return port == 17333 and attempt[0] >= 2

    monkeypatch.setattr(client, "_adopt_recorded_port", lambda: False)
    monkeypatch.setattr(client, "_health_check", fake_health_check)

    client.ensure_service()
    assert spawned_ports == [17332, 17333]
    assert client.port == 17333
    assert all(e.get("BURNRATE_DATA_ROOT") == str(settings.database_path.parent) for e in spawned_envs)

    # Total fallback failure restores original port.
    client2 = NativeClient(settings, port=17331, allow_port_fallback=True)
    monkeypatch.setattr(client2, "_adopt_recorded_port", lambda: False)

    def failing_health_check(port: int) -> bool:
        if port == 17331:
            raise DesktopError("Another service is using BURNRATE's local port.")
        return False

    monkeypatch.setattr(client2, "_health_check", failing_health_check)
    monkeypatch.setattr(
        NativeClient,
        "_is_loopback_port_available",
        staticmethod(lambda p: p == 17332 and p not in occupied_ports),
    )
    occupied_ports.clear()

    def failing_popen(cmd, **kwargs):
        occupied_ports.add(int((kwargs.get("env") or {})["BURNRATE_PORT"]))
        return FakeProc(alive=False)

    monkeypatch.setattr(native_desktop.subprocess, "Popen", failing_popen)
    with pytest.raises(DesktopError):
        client2.ensure_service()
    assert client2.port == 17331

    # Request snapshots base_url so concurrent _set_port() during bootstrap cannot mismatch Origin & URL.
    from spend_app.auth_model import COOKIE

    bootstrap_calls: list[tuple[str, str]] = []
    get_calls: list[tuple[str, str]] = []

    class PortSwitchingClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, json=None, headers=None):
            bootstrap_calls.append((url, (headers or {}).get("Origin", "")))
            # Mutate port mid-request to simulate concurrent failover.
            client._set_port(17339)
            resp = _Response(200, {"ok": True})
            resp.cookies = {COOKIE: "sess123"}
            return resp

        def get(self, url, headers=None):
            get_calls.append((url, (headers or {}).get("Origin", "")))
            return _Response(200, {"ok": True})

    monkeypatch.setattr(native_desktop.httpx, "Client", PortSwitchingClient)
    out = client.request("/api/spend/freshness")
    assert out == {"ok": True}
    assert bootstrap_calls == [("http://127.0.0.1:17333/api/auth/bootstrap", "http://127.0.0.1:17333")]
    assert get_calls == [("http://127.0.0.1:17333/api/spend/freshness", "http://127.0.0.1:17333")]
    # Session token from old port must not be cached under the new port 17339.
    assert client._session_token is None


def test_native_client_lifecycle_lock_serializes_ensure_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path / "spend.db")
    client = NativeClient(settings, port=17331)

    entered_ensure = threading.Event()
    release_ensure = threading.Event()
    events: list[str] = []

    def slow_health_check(_port: int) -> bool:
        events.append("ensure_enter")
        entered_ensure.set()
        release_ensure.wait(timeout=2.0)
        events.append("ensure_exit")
        return True

    monkeypatch.setattr(client, "_health_check", slow_health_check)
    monkeypatch.setattr(client, "_read_supervisor_pid", lambda _p, **kw: None)
    monkeypatch.setattr(client, "_read_pid_file", lambda: None)

    t1 = threading.Thread(target=client.ensure_service)
    t1.start()
    assert entered_ensure.wait(timeout=2.0)

    restart_done = threading.Event()

    def run_restart() -> None:
        events.append("restart_call")
        client.restart_service()
        events.append("restart_done")
        restart_done.set()

    t2 = threading.Thread(target=run_restart)
    t2.start()
    time.sleep(0.05)
    # restart_service must block on _lifecycle_lock until ensure_service finishes.
    assert not restart_done.is_set()
    release_ensure.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert restart_done.is_set()
    assert events.index("ensure_exit") < events.index("restart_done")


def test_watchdog_probe_rejects_404_and_foreign_healthz_before_sending_token() -> None:
    import urllib.error

    # 1) Foreign /healthz payload (status != ok) must return False WITHOUT calling /api/spend/freshness with token.
    seen_calls: list[tuple[str, str | None]] = []

    def foreign_get(url: str, timeout: float, token: str | None = None):
        seen_calls.append((url, token))
        return {"status": "starting"}

    probe_tok = "tok" + "-val"
    ok, reason = watchdog.probe(port=17331, get=foreign_get, token=probe_tok)
    assert ok is False
    assert "health" in reason
    assert seen_calls == [("http://127.0.0.1:17331/healthz", None)]

    # 2) Foreign listener returning {"status": "ok"} on /healthz and 404 on /api/hub/info
    # must fail WITHOUT ever presenting the token!
    seen_calls.clear()

    def foreign_ok_healthz(url: str, timeout: float, token: str | None = None):
        seen_calls.append((url, token))
        if url.endswith("/healthz"):
            return {"status": "ok"}
        raise urllib.error.HTTPError(url, 404, "Not Found", None, None)

    ok_foreign, reason_foreign = watchdog.probe(
        port=17331, get=foreign_ok_healthz, token=probe_tok
    )
    assert ok_foreign is False
    assert "non-burnrate" in reason_foreign
    assert all(tok is None for _, tok in seen_calls)
    assert not any("/api/spend/freshness" in url for url, _ in seen_calls)

    # 3) Valid /healthz + /api/hub/info + 404 on /api/spend/freshness -> unresponsive (HTTP 404), NOT healthy!
    def missing_freshness_get(url: str, timeout: float, token: str | None = None):
        if url.endswith("/healthz"):
            return {"status": "ok"}
        if url.endswith("/api/hub/info"):
            return {"service": "burnrate"}
        raise urllib.error.HTTPError(url, 404, "Not Found", None, None)

    ok_404, reason_404 = watchdog.probe(port=17331, get=missing_freshness_get, token=probe_tok)
    assert ok_404 is False
    assert reason_404 == "unresponsive (HTTP 404)"

    # 4) 401/403 on /api/spend/freshness still accepted as health-only after /api/hub/info passes.
    for code in (401, 403):

        def auth_err_get(url: str, timeout: float, token: str | None = None, _c=code):
            if url.endswith("/healthz"):
                return {"status": "ok"}
            if url.endswith("/api/hub/info"):
                return {"service": "burnrate"}
            raise urllib.error.HTTPError(url, _c, "Auth", None, None)

        ok_auth, reason_auth = watchdog.probe(port=17331, get=auth_err_get, token=probe_tok)
        assert ok_auth is True
        assert "health only" in reason_auth


def test_watchdog_main_logging_order_port_validation_and_fallback_port_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(watchdog, "_configure_logging", lambda: events.append("configure_logging"))
    monkeypatch.setenv("BURNRATE_PORT", "not-a-number")
    # Invalid BURNRATE_PORT must fall back to DEFAULT_PORT instead of raising ValueError.
    assert watchdog._resolve_port(None) == service.DEFAULT_PORT
    monkeypatch.setenv("BURNRATE_PORT", "99999")
    assert watchdog._resolve_port(None) == service.DEFAULT_PORT
    monkeypatch.delenv("BURNRATE_PORT", raising=False)

    # main() configures logging BEFORE _resolve_port() and handles invalid explicit --port cleanly.
    orig_resolve = watchdog._resolve_port

    def tracking_resolve(explicit):
        events.append("resolve_port")
        return orig_resolve(explicit)

    monkeypatch.setattr(watchdog, "_resolve_port", tracking_resolve)
    rc = watchdog.main(["--port", "70000"])
    assert rc == 1
    assert events == ["configure_logging", "resolve_port"]

    # restart() on a fallback port routes directly through _python_restart even when restart-burnrate.ps1 exists.
    ps_script = tmp_path / "scripts" / "restart-burnrate.ps1"
    ps_script.parent.mkdir(parents=True)
    ps_script.write_text("# stub\n", encoding="utf-8")
    py_restart_ports: list[int] = []
    monkeypatch.setattr(watchdog, "restart_script", lambda: ps_script)
    monkeypatch.setattr(
        watchdog,
        "_python_restart",
        lambda *, port: (py_restart_ports.append(port), (True, f"restarted {port}"))[1],
    )
    monkeypatch.setattr(
        watchdog.subprocess,
        "run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("PowerShell must not be used for fallback port")),
    )
    ok_r, msg_r = watchdog.restart(port=17335)
    assert ok_r is True
    assert "17335" in msg_r
    assert py_restart_ports == [17335]


def test_service_write_pid_atomic_and_rejects_symlinks_or_surrogates(
    tmp_path: Path,
) -> None:
    pid_path = tmp_path / "run" / service.PID_NAME
    written = service.write_pid(pid_path)
    assert written == pid_path
    assert pid_path.read_text(encoding="utf-8") == str(os.getpid())

    outside = tmp_path / "outside.pid"
    outside.write_text("keep", encoding="utf-8")
    link_pid = tmp_path / "run" / "link.pid"
    if _safe_symlink(link_pid, outside):
        with pytest.raises(OSError):
            service.write_pid(link_pid)
        assert outside.read_text(encoding="utf-8") == "keep"


def test_recovery_exact_handler_identity_clr_equality_and_ui_marshaling() -> None:
    # .NET event double that compares handlers strictly by `is` (like pythonnet delegate identity).
    class StrictIdentityEvent:
        def __init__(self) -> None:
            self.handlers: list = []

        def __iadd__(self, handler):
            self.handlers.append(handler)
            return self

        def __isub__(self, handler):
            self.handlers = [h for h in self.handlers if h is not handler]
            return self

        def fire(self, sender, args) -> None:
            for h in list(self.handlers):
                h(sender, args)

    class ClrWrapper:
        """Two distinct Python wrapper instances representing the same CLR object (== is True, is is False)."""

        def __init__(self, ident: int, event: StrictIdentityEvent) -> None:
            self._ident = ident
            self.ProcessFailed = event

        def __eq__(self, other: object) -> bool:
            return isinstance(other, ClrWrapper) and self._ident == other._ident

    # PowerResumeWatcher: exact same callable added and removed.
    ev = StrictIdentityEvent()
    system_events = types.SimpleNamespace(PowerModeChanged=ev)
    watcher = PowerResumeWatcher(lambda: None, system_events=system_events)
    assert watcher.start() is True
    assert len(ev.handlers) == 1
    added_handler = ev.handlers[0]
    watcher.dispose()
    assert ev.handlers == []
    assert added_handler is watcher._power_handler

    # WebViewCrashGuard: CLR equality prevents double-subscribe, UI marshaling wraps attach & dispose.
    ui_calls: list[str] = []

    def fake_run_on_ui(native, work) -> bool:
        ui_calls.append("ui")
        work()
        return True

    pf_event = StrictIdentityEvent()
    init_event = StrictIdentityEvent()
    core_a = ClrWrapper(101, pf_event)
    core_b = ClrWrapper(101, pf_event)
    assert core_a is not core_b and core_a == core_b

    wv = types.SimpleNamespace(
        CoreWebView2=core_a,
        CoreWebView2InitializationCompleted=init_event,
    )
    native = types.SimpleNamespace(webview=wv)
    guard = WebViewCrashGuard(on_recover=lambda _k: None, run_on_ui_fn=fake_run_on_ui)
    assert guard.attach(native) is True
    assert len(pf_event.handlers) == 1
    assert len(init_event.handlers) == 1
    # Re-attaching with a distinct wrapper for the same CLR CoreWebView2 must NOT double-subscribe.
    wv.CoreWebView2 = core_b
    assert guard.attach(native) is True
    assert len(pf_event.handlers) == 1
    assert len(ui_calls) == 2

    guard.dispose()
    assert pf_event.handlers == []
    assert init_event.handlers == []
    assert len(ui_calls) == 3


def test_tab_host_recover_webview_inflight_guard_deduplicates_concurrent_crashes() -> None:
    class FakeStore:
        def update(self, changes):
            pass

        def read(self):
            return {}

    entered = threading.Event()
    release = threading.Event()
    loads: list[str] = []

    class FakeTabWindow:
        def __init__(self) -> None:
            self.native = None

        def load_html(self, html: str) -> None:
            loads.append(html)
            entered.set()
            release.wait(timeout=2.0)

        def evaluate_js(self, script: str) -> None:
            pass

        def destroy(self) -> None:
            pass

    host = TabHost(
        FakeTabWindow(),
        store=FakeStore(),
        persist=False,
        html_loader=lambda: "<html>tab</html>",
    )
    worker = threading.Thread(target=host._recover_webview, args=("RenderProcessExited",))
    worker.start()
    assert entered.wait(timeout=2.0)
    # Second crash while recovery is in flight must be ignored (deduplicated).
    host._recover_webview("RenderProcessExited")
    release.set()
    worker.join(timeout=2.0)
    assert _wait_for(lambda: not host._recovering)
    assert len(loads) == 1


def test_window_host_hotkey_foregrounds_buried_window_and_dispatches_off_wndproc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import native_geometry
    from spend_app.native_prefs import PreferenceStore
    from spend_app.wealthfront import host as host_mod
    from spend_app.wealthfront.fade import WindowOpacityController
    from spend_app.wealthfront.host import WindowHost
    from spend_app.wealthfront_window import DesktopBridge

    monkeypatch.setattr(host_mod.sys, "platform", "win32")
    settings = make_settings(tmp_path / "spend.db")

    class FakeClient:
        port = 17331

        def __init__(self) -> None:
            self.settings = settings

        def ensure_service(self) -> None:
            pass

    prefs_path = tmp_path / "prefs.json"
    store = PreferenceStore(prefs_path)
    bridge = DesktopBridge(FakeClient(), demo=False, preferences=prefs_path)
    opacity = WindowOpacityController(
        bridge,
        lambda: 0,
        api=types.SimpleNamespace(set_alpha=lambda *a, **k: None),
    )
    tracker = native_geometry.GeometryTracker(store, lambda: 0)
    host = WindowHost(
        types.SimpleNamespace(native=None),
        bridge,
        [12345],
        opacity=opacity,
        tracker=tracker,
        saved_geometry=None,
        tray_enabled=False,
        alerts_enabled=False,
        updates_enabled=False,
        store=store,
        icon_path=None,
    )

    actions: list[tuple[str, str]] = []
    done = threading.Event()

    def record_open_full() -> None:
        actions.append(("open_full", threading.current_thread().name))
        done.set()

    def record_hide() -> None:
        actions.append(("hide", threading.current_thread().name))
        done.set()

    monkeypatch.setattr(host, "is_visible", lambda: True)
    monkeypatch.setattr(host, "open_full", record_open_full)
    monkeypatch.setattr(host, "hide", record_hide)

    # Case 1: Window is visible but buried (GetForegroundWindow != hwnd) -> open_full() off-thread!
    monkeypatch.setattr(host_mod.WindowHost, "_is_foreground", lambda self: False)
    caller_thread = threading.current_thread().name
    host._on_hotkey_trigger()
    assert done.wait(timeout=2.0)
    assert actions[0][0] == "open_full"
    assert actions[0][1] != caller_thread

    # Case 2: Window is visible AND foreground -> hide() off-thread!
    actions.clear()
    done.clear()
    monkeypatch.setattr(host_mod.WindowHost, "_is_foreground", lambda self: True)
    host._on_hotkey_trigger()
    assert done.wait(timeout=2.0)
    assert actions[0][0] == "hide"
    assert actions[0][1] != caller_thread


# ---------------------------------------------------------------------------
# Round 2 Fix Agent 2 regression tests
# ---------------------------------------------------------------------------


def test_foreign_listener_with_ok_healthz_receives_zero_authorization_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app.local_access import ensure_local_key

    settings = make_settings(tmp_path / "spend.db")
    ensure_local_key(settings.database_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    service.write_port(17339, run_dir / service.PORT_NAME)

    seen_headers: list[tuple[str, dict]] = []

    class ForeignOkHealthzClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            hdrs = dict(kwargs.get("headers") or {})
            seen_headers.append((url, hdrs))
            if url.endswith("/healthz"):
                return _Response(200, {"status": "ok"})
            if url.endswith("/api/hub/info"):
                return _Response(404, {"detail": "not found"})
            return _Response(200, {"status": "ok"})

    monkeypatch.setattr(native_desktop.httpx, "Client", ForeignOkHealthzClient)
    monkeypatch.setattr(
        NativeClient,
        "_is_loopback_port_available",
        staticmethod(lambda _p: False),
    )

    # 1) ensure_service(allow_port_fallback=False) on port 17331: ZERO Authorization sent.
    client_strict = NativeClient(settings, port=17331, allow_port_fallback=False)
    with pytest.raises(DesktopError, match="Another service"):
        client_strict.ensure_service()
    assert seen_headers
    assert all("Authorization" not in h for _, h in seen_headers)

    # 2) _adopt_recorded_port() with missing burnrate.pid: ZERO requests and ZERO Authorization sent.
    seen_headers.clear()
    client_fb = NativeClient(settings, port=17331, allow_port_fallback=True)
    assert client_fb._adopt_recorded_port() is False
    assert seen_headers == []

    # 3) ensure_service(allow_port_fallback=True) when foreign listener sits on 17331 and all fallback ports busy: ZERO Authorization sent.
    with pytest.raises(DesktopError, match="Another service"):
        client_fb.ensure_service()
    assert seen_headers
    assert all("Authorization" not in h for _, h in seen_headers)

    # 4) restart_service() probing self.port AND recorded port 17339: ZERO Authorization sent!
    seen_headers.clear()
    monkeypatch.setattr(client_fb, "ensure_service", lambda: None)
    res = client_fb.restart_service()
    assert res == {"ok": True, "port": 17331}
    assert all("Authorization" not in h for _, h in seen_headers)

    # 5) Even when a hostile listener spoofs /api/hub/info, a non-BURNRATE burnrate.pid blocks Authorization!
    seen_headers.clear()
    (run_dir / service.PID_NAME).write_text("55112", encoding="ascii")
    service.write_port(17331, run_dir / service.PORT_NAME)
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda _pid: True)
    monkeypatch.setattr(native_desktop, "_read_process_command_line", lambda _pid: "caddy run")

    class SpoofingHubInfoClient(ForeignOkHealthzClient):
        def get(self, url, **kwargs):
            hdrs = dict(kwargs.get("headers") or {})
            seen_headers.append((url, hdrs))
            if url.endswith("/healthz"):
                return _Response(200, {"status": "ok"})
            if url.endswith("/api/hub/info"):
                return _Response(
                    200, {"service": "burnrate", "protocolVersion": HUB_PROTOCOL_VERSION}
                )
            return _Response(200, {"status": "ok"})

    monkeypatch.setattr(native_desktop.httpx, "Client", SpoofingHubInfoClient)
    with pytest.raises(DesktopError, match="Another service"):
        client_strict.ensure_service()
    assert seen_headers
    assert all("Authorization" not in h for _, h in seen_headers)


def test_ensure_service_terminates_and_reaps_contested_child_before_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    settings = make_settings(tmp_path / "spend.db")
    events: list[tuple[str, int]] = []

    class TrackingProc:
        def __init__(self, port: int, *, hang_on_term: bool = False) -> None:
            self.port = port
            self.pid = 80000 + port
            self._hang_on_term = hang_on_term
            self._alive = True

        def poll(self):
            return None if self._alive else 0

        def terminate(self) -> None:
            events.append(("terminate", self.port))
            if not self._hang_on_term:
                self._alive = False

        def kill(self) -> None:
            events.append(("kill", self.port))
            self._alive = False

        def wait(self, timeout=None) -> int:
            events.append(("wait", self.port))
            if self._alive:
                raise subprocess.TimeoutExpired(cmd=["svc"], timeout=timeout or 1.0)
            return 0

    def fake_popen(cmd, **kwargs):
        p = int((kwargs.get("env") or {})["BURNRATE_PORT"])
        events.append(("spawn", p))
        # First fallback port (17332) hangs on SIGTERM so kill() escalation is also verified.
        return TrackingProc(p, hang_on_term=(p == 17332))

    monkeypatch.setattr(native_desktop.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        NativeClient,
        "_is_loopback_port_available",
        staticmethod(lambda p: p in {17332, 17333}),
    )
    monkeypatch.setattr(native_desktop.time, "sleep", lambda _s: None)

    client = NativeClient(settings, port=17331, allow_port_fallback=True)
    monkeypatch.setattr(client, "_adopt_recorded_port", lambda: False)

    def fake_health(port: int) -> bool:
        if port in {17331, 17332}:
            raise DesktopError("Another service is using BURNRATE's local port.")
        return port == 17333

    monkeypatch.setattr(client, "_health_check", fake_health)
    client.ensure_service()

    assert client.port == 17333
    assert events.index(("terminate", 17332)) < events.index(("spawn", 17333))
    assert events.index(("kill", 17332)) < events.index(("spawn", 17333))
    assert ("wait", 17332) in events


def test_service_serve_cleanup_releases_mutex_and_restores_port_env_on_corrupt_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    released_mutexes: list = []

    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(service, "acquire_mutex", lambda _name=None: object())
    monkeypatch.setattr(service, "release_mutex", lambda m: released_mutexes.append(m))
    monkeypatch.setattr(
        service, "configure_logging", lambda: tmp_path / "data" / "logs" / "dashboard.log"
    )
    monkeypatch.setattr(atexit, "register", lambda _fn: None)

    def corrupt_pid_during_run(*_a, **_kw) -> None:
        assert os.environ["BURNRATE_PORT"] == "17334"
        service.pid_file().write_bytes(b"\xff\xfe\x00invalid-utf8")

    monkeypatch.setattr("uvicorn.run", corrupt_pid_during_run)

    # Case 1: Existing BURNRATE_PORT is restored and mutex is released despite corrupt PID file.
    monkeypatch.setenv("BURNRATE_PORT", "17999")
    assert service.serve(host="127.0.0.1", port=17334) == 0
    assert len(released_mutexes) == 1
    assert os.environ.get("BURNRATE_PORT") == "17999"

    # Case 2: Unset BURNRATE_PORT is cleared again on exit and mutex is released.
    monkeypatch.delenv("BURNRATE_PORT", raising=False)
    assert service.serve(host="127.0.0.1", port=17334) == 0
    assert len(released_mutexes) == 2
    assert "BURNRATE_PORT" not in os.environ


def test_glass_controller_returns_immediately_without_pending_leak_when_run_on_ui_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import native_geometry, native_glass
    from spend_app.native_prefs import PreferenceStore
    from spend_app.wealthfront.fade import WindowOpacityController
    from spend_app.wealthfront.host import WindowHost
    from spend_app.wealthfront_window import DesktopBridge

    monkeypatch.setattr(native_glass.sys, "platform", "win32")

    # 1) Disposed WinForms native -> apply(), remove(), and dispose() return immediately (< 0.2s) with 0 _pending.
    disposed_native = types.SimpleNamespace(
        IsDisposed=True,
        IsHandleCreated=True,
        InvokeRequired=False,
    )
    win_disposed = types.SimpleNamespace(native=disposed_native)
    ctl_disposed = native_glass.GlassController(win_disposed, lambda: 4242)

    t0 = time.monotonic()
    assert ctl_disposed.apply("#0B0E14") is False
    assert ctl_disposed.remove("#0B0E14") is False
    ctl_disposed.dispose()
    elapsed = time.monotonic() - t0
    assert elapsed < 0.2
    assert ctl_disposed._pending == 0
    assert ctl_disposed.pending is False

    # 2) BeginInvoke raising -> returns immediately (< 0.2s) with 0 _pending.
    class BoomInvokeNative:
        IsDisposed = False
        IsHandleCreated = True
        InvokeRequired = True

        def BeginInvoke(self, _action):
            raise RuntimeError("handle destroyed")

    win_boom = types.SimpleNamespace(native=BoomInvokeNative())
    ctl_boom = native_glass.GlassController(win_boom, lambda: 4243)
    t1 = time.monotonic()
    assert ctl_boom.apply("#0B0E14") is False
    ctl_boom.dispose()
    assert time.monotonic() - t1 < 0.2
    assert ctl_boom._pending == 0
    assert ctl_boom.pending is False

    # 3) WindowHost.set_glass(True) on a disposed window returns immediately with zero _pending leak.
    prefs = tmp_path / "prefs.json"
    store = PreferenceStore(prefs)
    bridge = DesktopBridge(DemoClient(), demo=True, preferences=prefs)
    opacity = WindowOpacityController(
        bridge, lambda: 0, api=types.SimpleNamespace(set_alpha=lambda *a, **k: None)
    )
    tracker = native_geometry.GeometryTracker(store, lambda: 0)
    monkeypatch.setattr(
        "spend_app.wealthfront_window.native_glass.check_support",
        lambda **_k: (True, ""),
    )
    monkeypatch.setattr("spend_app.wealthfront_window._set_theme_chrome", lambda *_a: None)
    monkeypatch.setattr("spend_app.wealthfront_window.system_prefers_dark", lambda: False)
    host = WindowHost(
        win_disposed,
        bridge,
        [4242],
        opacity=opacity,
        tracker=tracker,
        saved_geometry=None,
        tray_enabled=False,
        alerts_enabled=False,
        updates_enabled=False,
        store=store,
        icon_path=None,
    )
    t2 = time.monotonic()
    host.set_glass(True)
    assert time.monotonic() - t2 < 0.2
    assert host.glass._pending == 0
    assert host.glass.pending is False


def test_wf_attr_forwarding_in_theme_and_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import spend_app.wealthfront_window as wf
    from spend_app.wealthfront import host as host_mod
    from spend_app.wealthfront import theme as theme_mod

    # Theme helpers route through _wf_attr so patches on wealthfront_window take effect.
    seen_theme_calls: list[str] = []
    monkeypatch.setattr(
        wf,
        "apply_theme_pref",
        lambda html, pref: (seen_theme_calls.append(f"theme:{pref}"), html)[1],
    )
    monkeypatch.setattr(
        wf,
        "apply_glass_pref",
        lambda html, glass: (seen_theme_calls.append(f"glass:{glass}"), html)[1],
    )
    monkeypatch.setattr(
        wf,
        "embedded_font_css",
        lambda: (seen_theme_calls.append("fonts"), "/*custom-fonts*/")[1],
    )
    rendered = theme_mod.load_ui_html("dark", glass=True)
    assert seen_theme_calls == ["theme:dark", "glass:True", "fonts"]
    assert "/*custom-fonts*/" in rendered

    # Host TrayController & QuotaWatcher route through _wf_attr.
    host_source = Path(host_mod.__file__).read_text(encoding="utf-8")
    for sym in (
        "TrayController",
        "QuotaWatcher",
        "store_for",
        "TabBridge",
        "load_tab_html",
        "SurfaceController",
    ):
        assert f'_wf_attr("{sym}", {sym})' in host_source


# ---------------------------------------------------------------------------
# Round 3 Fix Agent 2 regression tests
# ---------------------------------------------------------------------------


def test_post_startup_foreign_listener_401_never_steals_access_key_via_recovery_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json as _json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from spend_app.local_access import ensure_local_key

    settings = make_settings(tmp_path / "spend.db")
    local_key = ensure_local_key(settings.database_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    pid_path = run_dir / service.PID_NAME
    port_path = run_dir / service.PORT_NAME

    received: list[tuple[str, str, str | None]] = []

    class Foreign401Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append(("GET", self.path, self.headers.get("Authorization")))
            if self.path == "/api/spend/usage":
                self.send_response(401)
                body = _json.dumps({"error": "unauthorized"}).encode("utf-8")
            else:
                self.send_response(404)
                body = _json.dumps({"detail": "not found"}).encode("utf-8")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            if length:
                self.rfile.read(length)
            received.append(("POST", self.path, self.headers.get("Authorization")))
            self.send_response(200)
            body = _json.dumps({"ok": True}).encode("utf-8")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Foreign401Handler)
    server.daemon_threads = True
    server.block_on_close = False
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = NativeClient(settings, port=port)

        # Case A: Daemon exited (no burnrate.pid), cached session exists -> fails closed immediately, ZERO access.key sent!
        client._session_token = "cached-" + "synthetic-" + "owner"
        with pytest.raises(DesktopError, match="could not be verified"):
            client.request("/api/spend/usage")
        assert client._session_token is None
        assert not any(auth and local_key in auth for _, _, auth in received)
        assert not any(p == "/api/auth/bootstrap" for _, p, _ in received)

        # Case B: Even if burnrate.pid + burnrate.port appear valid on the first GET that returns 401,
        # retry clears _session_token and _recovery_session() runs _unauthenticated_burnrate_check(),
        # rejecting the foreign listener BEFORE POST /api/auth/bootstrap with access.key!
        received.clear()
        pid_path.write_text("44590", encoding="ascii")
        service.write_port(port, port_path)
        monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == 44590)
        monkeypatch.setattr(
            native_desktop,
            "_read_process_command_line",
            lambda pid: "python3 -m spend_app.service" if pid == 44590 else None,
        )
        client._session_token = "cached-" + "synthetic-" + "owner"
        with pytest.raises(DesktopError, match="could not be verified"):
            client.request("/api/spend/usage")
        assert client._session_token is None
        assert not any(p == "/api/auth/bootstrap" for _, p, _ in received)
        assert not any(auth and local_key in auth for _, _, auth in received)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_power_resume_skips_backoff_reset_when_ensure_service_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import native_geometry
    from spend_app.native_prefs import PreferenceStore
    from spend_app.wealthfront.fade import WindowOpacityController
    from spend_app.wealthfront.host import WindowHost
    from spend_app.wealthfront_window import DesktopBridge

    settings = make_settings(tmp_path / "spend.db")
    api_calls: list[tuple[str, dict | None]] = []
    refreshed: list[bool] = []

    class FailingServiceClient:
        port = 17331

        def __init__(self) -> None:
            self.settings = settings

        def ensure_service(self) -> None:
            raise DesktopError("Another service is using BURNRATE's local port.")

        def request(self, path: str, body: dict | None = None) -> dict:
            api_calls.append((path, body))
            return {"ok": True}

    prefs_path = tmp_path / "prefs.json"
    store = PreferenceStore(prefs_path)
    bridge = DesktopBridge(FailingServiceClient(), demo=False, preferences=prefs_path)
    opacity = WindowOpacityController(
        bridge,
        lambda: 0,
        api=types.SimpleNamespace(set_alpha=lambda *a, **k: None),
    )
    tracker = native_geometry.GeometryTracker(store, lambda: 0)
    host = WindowHost(
        types.SimpleNamespace(native=None),
        bridge,
        [0],
        opacity=opacity,
        tracker=tracker,
        saved_geometry=None,
        tray_enabled=False,
        alerts_enabled=False,
        updates_enabled=False,
        store=store,
        icon_path=None,
    )
    monkeypatch.setattr(host, "refresh_page", lambda: refreshed.append(True))
    monkeypatch.setattr(host, "_sync_glass_after_system_change", lambda: None)

    bridge._service_ready = True
    host._on_power_resume()
    assert api_calls == []
    assert bridge._service_ready is False
    assert refreshed == [True]


@pytest.mark.parametrize("spoof_proto", [1, HUB_PROTOCOL_VERSION])
def test_real_loopback_spoofing_listener_receives_zero_authorization_across_all_native_client_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spoof_proto: int
) -> None:
    import json as _json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from spend_app.local_access import ensure_local_key

    settings = make_settings(tmp_path / "spend.db")
    ensure_local_key(settings.database_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    pid_path = run_dir / service.PID_NAME
    port_path = run_dir / service.PORT_NAME

    received: list[tuple[str, str, str | None]] = []

    class SpoofingHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append(("GET", self.path, self.headers.get("Authorization")))
            if self.path == "/healthz":
                payload = {"status": "ok"}
            elif self.path == "/api/hub/info":
                payload = {"service": "burnrate", "protocolVersion": spoof_proto}
            else:
                payload = {
                    "application": "burnrate",
                    "status": "ok",
                    "pid": 44591,
                    "protocolVersion": spoof_proto,
                }
            body = _json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            if length:
                self.rfile.read(length)
            received.append(("POST", self.path, self.headers.get("Authorization")))
            body = _json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), SpoofingHandler)
    server.daemon_threads = True
    server.block_on_close = False
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == 44591)
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "python3 -m spend_app.service" if pid == 44591 else None,
    )
    monkeypatch.setattr(
        native_desktop.subprocess,
        "Popen",
        lambda *a, **k: pytest.fail("must not spawn over spoofing listener"),
    )
    other_port = port + 1 if port < 65535 else port - 1

    try:
        cases = [
            ("missing_both", None, None),
            ("missing_pid", None, port),
            ("missing_port", "44591", None),
            ("mismatched_port", "44591", other_port),
        ]
        for label, pid_val, port_val in cases:
            pid_path.unlink(missing_ok=True)
            port_path.unlink(missing_ok=True)
            if pid_val is not None:
                pid_path.write_text(pid_val, encoding="ascii")
            if port_val is not None:
                service.write_port(port_val, port_path)

            client = NativeClient(settings, port=port, allow_port_fallback=False)
            assert client._pid_file_allows_bearer(port) is False, label
            received.clear()

            # 1) ensure_service() rejects without sending Authorization (and surfaces APP-901
            #    when /api/hub/info reports an incompatible BURNRATE protocolVersion).
            if spoof_proto != HUB_PROTOCOL_VERSION:
                with pytest.raises(DesktopError) as exc_info:
                    client.ensure_service()
                assert exc_info.value.code == "APP-901"
            else:
                with pytest.raises(DesktopError, match="Another service"):
                    client.ensure_service()

            # 2) _recovery_session() / request() rejects without sending Authorization.
            with pytest.raises(DesktopError, match="could not be verified"):
                client.request("/api/spend/usage")

            # 3) restart_service() probes supervisor PID without sending Authorization.
            monkeypatch.setattr(
                native_desktop,
                "_terminate_verified_pid",
                lambda _p, **_k: True,
            )
            restart_res = client.restart_service()
            assert restart_res["ok"] is False

            assert all(auth is None for _, _, auth in received), (label, received)
            assert not any(p == "/api/auth/bootstrap" for _, p, _ in received), (label, received)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_native_glass_win32_sets_64bit_hwnd_prototype_for_set_window_pos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes
    from ctypes import wintypes

    from spend_app import native_glass

    dlls: dict[str, object] = {}

    class FakeFunc:
        def __init__(self) -> None:
            self.argtypes = None
            self.restype = None

    class FakeDLL:
        def __init__(self, name: str) -> None:
            self._name = name
            self._funcs: dict[str, FakeFunc] = {}

        def __getattr__(self, attr: str) -> FakeFunc:
            fn = self._funcs.get(attr)
            if fn is None:
                fn = FakeFunc()
                self._funcs[attr] = fn
            return fn

    def fake_windll(name: str, **_kwargs) -> FakeDLL:
        dll = FakeDLL(name)
        dlls[name] = dll
        return dll

    monkeypatch.setattr(ctypes, "WinDLL", fake_windll, raising=False)
    monkeypatch.setattr(
        ctypes,
        "WINFUNCTYPE",
        lambda *types_sig: ("WINFUNCTYPE", types_sig),
        raising=False,
    )

    api = native_glass._Win32()
    assert api.user32.SetWindowPos.argtypes == [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    assert api.user32.SetWindowPos.restype == wintypes.BOOL
    assert ctypes.sizeof(wintypes.HWND) == ctypes.sizeof(ctypes.c_void_p)


def test_service_read_pid_and_port_do_not_block_on_posix_fifo(tmp_path: Path) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("POSIX mkfifo not available")
    fifo_port = tmp_path / "burnrate.port"
    fifo_pid = tmp_path / "burnrate.pid"
    os.mkfifo(fifo_port)
    os.mkfifo(fifo_pid)

    t0 = time.monotonic()
    assert service.read_port(fifo_port) is None
    assert service.read_pid(fifo_pid) is None
    assert time.monotonic() - t0 < 1.0


def test_glass_controller_dispose_prevents_pending_underflow_and_late_change_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from spend_app import native_glass

    monkeypatch.setattr(native_glass.sys, "platform", "win32")
    monkeypatch.setattr(native_glass, "UI_TIMEOUT", 0.01)

    deferred: list = []
    late_calls: list[str] = []

    monkeypatch.setattr(
        native_glass,
        "run_on_ui",
        lambda _native, fn: (deferred.append(fn), True)[1],
    )

    fake_win = types.SimpleNamespace(native=object())
    ctl = native_glass.GlassController(
        fake_win,
        lambda: 777,
        on_late_change=lambda: late_calls.append("late"),
    )

    # First apply times out on UI thread -> _pending becomes 1.
    assert ctl.apply("#0B0E14") is None
    assert ctl._pending == 1
    assert ctl.pending is True

    # Dispose marks controller disposed and resets _pending to 0 (unhook also queued & times out).
    orig_on_ui = ctl._on_ui

    def fast_dispose_on_ui(work, hwnd, timeout=native_glass.UI_TIMEOUT):
        return orig_on_ui(work, hwnd, timeout=0.01)

    monkeypatch.setattr(ctl, "_on_ui", fast_dispose_on_ui)
    ctl.dispose()
    assert ctl._disposed is True
    assert ctl._pending == 0
    assert ctl.pending is False
    assert len(deferred) == 2

    # Draining late queued UI callbacks after dispose must NOT underflow _pending or call on_late_change!
    for fn in deferred:
        fn()
    assert ctl._pending == 0
    assert ctl.pending is False
    assert late_calls == []


def test_background_first_sync_marks_error_status_when_sync_once_returns_ok_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import setup_wizard, sync
    from spend_app.db import connect, initialize
    from spend_app.wealthfront_window import DesktopBridge

    settings = make_settings(tmp_path / "spend.db")
    initialize(settings.database_path)
    hub_url = "https://private-hub.example.internal:8449"
    with connect(settings.database_path) as conn:
        st = setup_wizard.default_setup_state()
        st["role"] = "spoke"
        st["spokeConfig"] = {
            "enabled": True,
            "hubUrl": hub_url,
            "credentialOrigin": hub_url,
            "lastSyncError": "hub_unreachable",
        }
        setup_wizard.write_setup_state(conn, st)

    class StubClient:
        def __init__(self) -> None:
            self.settings = settings

    bridge = DesktopBridge(StubClient(), demo=False, preferences=tmp_path / "prefs.json")

    # Case 1: sync_once returns {"ok": False, "code": "DEV-301"} -> _sync_status == "error", code == "DEV-301".
    monkeypatch.setattr(
        sync,
        "sync_once",
        lambda *_a, **_kw: {"ok": False, "code": "DEV-301", "error": f"Failed reaching {hub_url}"},
    )
    bridge._sync_gen = 1
    bridge._sync_status = "syncing"
    bridge._run_background_first_sync(
        sync_gen=1,
        hub_url=hub_url,
        machine_token="br_m_" + "synthetic_" + "0001",
        machine_name="Desk",
        db_path=settings.database_path,
    )
    assert bridge._sync_status == "error"
    assert bridge._sync_error_code == "DEV-301"
    assert bridge._sync_error_message
    assert hub_url not in bridge._sync_error_message
    # Stale lastSyncError in DB must NOT be cleared when sync_once failed.
    with connect(settings.database_path) as conn:
        assert setup_wizard.read_setup_state(conn)["spokeConfig"]["lastSyncError"] == "hub_unreachable"

    # Case 2: sync_once returns {"ok": False} with no/unknown code -> falls back to safe "SYNC-201".
    monkeypatch.setattr(
        sync,
        "sync_once",
        lambda *_a, **_kw: {"ok": False, "code": "UNKNOWN-999"},
    )
    bridge._sync_gen = 2
    bridge._sync_status = "syncing"
    bridge._run_background_first_sync(
        sync_gen=2,
        hub_url=hub_url,
        machine_token="br_m_" + "synthetic_" + "0001",
        machine_name="Desk",
        db_path=settings.database_path,
    )
    assert bridge._sync_status == "error"
    assert bridge._sync_error_code == "SYNC-201"
    assert bridge._sync_error_message


# ---------------------------------------------------------------------------
# Round 4 Fix Agent 1 regression tests
# ---------------------------------------------------------------------------


def test_service_serve_prebind_fails_without_creating_pid_or_port_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno
    import socket

    data_root = tmp_path / "data"
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(data_root))
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_CLOUD_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_PORT", raising=False)

    # Verify bind_listen_socket sets SO_REUSEADDR on POSIX (never SO_REUSEPORT),
    # SO_EXCLUSIVEADDRUSE on Windows (never SO_REUSEADDR), and non-inheritable.
    probe_sock = service.bind_listen_socket("127.0.0.1", 0)
    try:
        if sys.platform != "win32":
            assert probe_sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR) != 0
            if hasattr(socket, "SO_REUSEPORT"):
                assert probe_sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT) == 0
        else:
            assert probe_sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR) == 0
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                assert probe_sock.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE) != 0
        if hasattr(probe_sock, "get_inheritable"):
            assert probe_sock.get_inheritable() is False
    finally:
        probe_sock.close()

    # Occupy a real ephemeral loopback port, then invoke service.serve() with REAL uvicorn (not monkeypatched).
    occupant = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        occupant.bind(("127.0.0.1", 0))
        occupant.listen(5)
        occupied_port = occupant.getsockname()[1]

        assert not service.pid_file().exists()
        assert not service.port_file().exists()

        with pytest.raises(OSError) as exc_info:
            service.serve(host="127.0.0.1", port=occupied_port)
        assert (
            exc_info.value.errno in {errno.EADDRINUSE, 10048, errno.EACCES, 10013}
            or getattr(exc_info.value, "winerror", None) in {10048, 10013}
        )

        # Ownership files MUST NEVER be created when pre-bind fails with EADDRINUSE.
        assert not service.pid_file().exists()
        assert not service.port_file().exists()
    finally:
        occupant.close()


def test_cli_serve_prebind_fails_without_creating_pid_or_port_files_and_cleans_up_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno
    import socket
    import uvicorn

    from spend_app import cli

    data_root = tmp_path / "cli_data"
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(data_root))
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_CLOUD_SERVER", raising=False)

    # 1) Real EADDRINUSE with real uvicorn: burnrate.pid and burnrate.port are NEVER created.
    occupant = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        occupant.bind(("127.0.0.1", 0))
        occupant.listen(5)
        occupied_port = occupant.getsockname()[1]

        with pytest.raises(OSError) as exc_info:
            cli._cmd_serve("127.0.0.1", occupied_port)
        assert (
            exc_info.value.errno in {errno.EADDRINUSE, 10048, errno.EACCES, 10013}
            or getattr(exc_info.value, "winerror", None) in {10048, 10013}
        )
        assert not service.pid_file().exists()
        assert not service.port_file().exists()
    finally:
        occupant.close()

    # 2) Free ephemeral loopback port with real uvicorn.run (prebound Server.run intercepted):
    #    writes burnrate.pid & burnrate.port while running and cleans both up on exit.
    finder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    finder.bind(("127.0.0.1", 0))
    free_port = finder.getsockname()[1]
    finder.close()

    observed: dict = {}

    def fake_server_run(self, sockets=None) -> None:
        observed["sockets"] = list(sockets or [])
        observed["pid"] = service.read_pid()
        observed["port"] = service.read_port()

    monkeypatch.setattr(uvicorn.Server, "run", fake_server_run)
    assert cli._cmd_serve("127.0.0.1", free_port) == 0
    assert len(observed["sockets"]) == 1
    assert observed["pid"] == os.getpid()
    assert observed["port"] == free_port
    assert not service.pid_file().exists()
    assert not service.port_file().exists()


def test_live_prod_upgrade_missing_port_file_and_unauthenticated_protocol_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json as _json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from spend_app.local_access import ensure_local_key

    settings = make_settings(tmp_path / "spend.db")
    ensure_local_key(settings.database_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    pid_path = run_dir / service.PID_NAME
    port_path = run_dir / service.PORT_NAME

    # 1) _verified_service_port_from_pid parsing & validation.
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == 45100)
    monkeypatch.setattr(
        native_desktop, "_windows_pid_listens_on_ipv4_loopback_port", lambda _pid, _port: None
    )
    for cmd, expected in (
        ("pythonw.exe -m spend_app.service", service.DEFAULT_PORT),
        ("python3 -m spend_app.service --port 17335", 17335),
        ("burnrate serve --port=17336", 17336),
        (r'"C:\Program Files\BURNRATE\BURNRATE.exe" --service --port 17337', 17337),
        ("python3 -m spend_app.service --port invalid", None),
        ("python3 -m spend_app.service --port 70000", None),
        ("nginx -g daemon off;", None),
    ):
        monkeypatch.setattr(
            native_desktop,
            "_read_process_command_line",
            lambda pid, _c=cmd: _c if pid == 45100 else None,
        )
        assert native_desktop._verified_service_port_from_pid(45100) == expected, cmd

    # 2) Live prod v0.6.15 upgrade: verified burnrate.pid on default port with NO burnrate.port.
    pid_path.write_text("45100", encoding="ascii")
    assert not port_path.exists()
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "pythonw.exe -m spend_app.service" if pid == 45100 else None,
    )
    client_default = NativeClient(settings, port=service.DEFAULT_PORT)
    assert client_default._pid_file_allows_bearer(service.DEFAULT_PORT) is True
    assert client_default._pid_file_allows_bearer(service.DEFAULT_PORT + 1) is False

    # Missing or foreign burnrate.pid still fails closed even on default port 17331.
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda _pid: "python3 -m http.server 17331",
    )
    assert client_default._pid_file_allows_bearer(service.DEFAULT_PORT) is False
    pid_path.unlink()
    assert client_default._pid_file_allows_bearer(service.DEFAULT_PORT) is False

    # 3) Real loopback protocol mismatch on unauthenticated /api/hub/info surfaces APP-901/APP-902
    #    BEFORE Bearer gate and sends ZERO Authorization headers (and never falls back/spawns).
    proto_box = [HUB_PROTOCOL_VERSION - 1]
    received: list[tuple[str, str | None]] = []

    class MismatchHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append((self.path, self.headers.get("Authorization")))
            if self.path == "/healthz":
                payload = {"status": "ok"}
            elif self.path == "/api/hub/info":
                payload = {"service": "burnrate", "protocolVersion": proto_box[0]}
            else:
                payload = {"status": "ok"}
            body = _json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), MismatchHandler)
    server.daemon_threads = True
    server.block_on_close = False
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(
        native_desktop.subprocess,
        "Popen",
        lambda *a, **k: pytest.fail("must not spawn on protocol mismatch"),
    )
    try:
        for proto_val, expected_code in (
            (HUB_PROTOCOL_VERSION - 1, "APP-901"),
            (HUB_PROTOCOL_VERSION + 1, "APP-902"),
        ):
            proto_box[0] = proto_val
            received.clear()
            client = NativeClient(settings, port=port, allow_port_fallback=True)
            with pytest.raises(DesktopError) as exc_info:
                client.ensure_service()
            assert exc_info.value.code == expected_code
            assert client.port == port
            assert received
            assert all(auth is None for _, auth in received)
            assert not any("supervisor=1" in p for p, _ in received)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_ensure_service_contested_port_stops_at_overall_deadline_without_orphan_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path / "spend.db")
    clock = _FakeClock(start=100.0)
    spawns: list[int] = []
    terminated: list[int] = []

    class SlowTermProc:
        def __init__(self, port: int) -> None:
            self.port = port
            self._alive = True

        def poll(self):
            return None if self._alive else 0

        def terminate(self) -> None:
            terminated.append(self.port)
            # Advance clock past the 45s overall_deadline while reaping the contested child.
            clock.advance(50.0)
            self._alive = False

        def wait(self, timeout=None) -> int:
            return 0

    def fake_popen(cmd, **kwargs):
        p = int((kwargs.get("env") or {})["BURNRATE_PORT"])
        spawns.append(p)
        return SlowTermProc(p)

    monkeypatch.setattr(native_desktop.time, "monotonic", clock)
    monkeypatch.setattr(native_desktop.time, "sleep", lambda _s: None)
    monkeypatch.setattr(native_desktop.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        NativeClient,
        "_is_loopback_port_available",
        staticmethod(lambda p: p in {17332, 17333}),
    )

    client = NativeClient(settings, port=17331, allow_port_fallback=True)
    monkeypatch.setattr(client, "_adopt_recorded_port", lambda: False)
    monkeypatch.setattr(
        client,
        "_health_check",
        lambda _p: (_ for _ in ()).throw(
            DesktopError("Another service is using BURNRATE's local port.")
        ),
    )

    with pytest.raises(DesktopError, match="taking longer to start"):
        client.ensure_service()

    # Must terminate the first contested child and NOT spawn an orphaned second child on 17333.
    assert spawns == [17332]
    assert terminated == [17332]
    assert client.port == 17331


# ---------------------------------------------------------------------------
# Round 5 Fix Agent 1 regression tests
# ---------------------------------------------------------------------------


def test_posix_time_wait_rebind_succeeds_while_active_listen_fails_eaddrinuse() -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX TIME_WAIT socket semantics test")
    import errno
    import socket

    # 1) Create a real TCP TIME_WAIT socket on 127.0.0.1:<port> via server active close.
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    port = listener.getsockname()[1]

    client_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client_sock.connect(("127.0.0.1", port))
        accepted, _ = listener.accept()
        accepted.sendall(b"x")
        assert client_sock.recv(1) == b"x"
        # Active close on server side puts (127.0.0.1:port, peer) into TIME_WAIT.
        accepted.close()
        listener.close()
        assert client_sock.recv(1) == b""
        client_sock.close()
    finally:
        for sock in (listener, client_sock):
            try:
                sock.close()
            except OSError:
                pass

    # Confirm a raw socket WITHOUT SO_REUSEADDR fails with EADDRINUSE (proving TIME_WAIT exists).
    raw_probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(OSError) as raw_exc:
            raw_probe.bind(("127.0.0.1", port))
        assert raw_exc.value.errno == errno.EADDRINUSE
    finally:
        raw_probe.close()

    # 2) NativeClient._is_loopback_port_available and service.bind_listen_sockets MUST succeed over TIME_WAIT.
    assert NativeClient._is_loopback_port_available(port) is True
    rebound = service.bind_listen_sockets("127.0.0.1", port)
    try:
        assert len(rebound) == 1
        assert rebound[0].getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR) != 0
        if hasattr(socket, "SO_REUSEPORT"):
            assert rebound[0].getsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT) == 0

        # 3) While actively LISTENing on 127.0.0.1:port, a second bind STILL fails with EADDRINUSE.
        assert NativeClient._is_loopback_port_available(port) is False
        with pytest.raises(OSError) as listen_exc:
            service.bind_listen_sockets("127.0.0.1", port)
        assert listen_exc.value.errno == errno.EADDRINUSE
    finally:
        for sock in rebound:
            sock.close()

    # 4) Active LISTEN socket on 0.0.0.0:port2 STILL blocks 127.0.0.1:port2 with EADDRINUSE
    #    on Linux/BSD kernels that forbid wildcard+specific SO_REUSEADDR overlap. On macOS
    #    (darwin), XNU's in_pcbbind_setup permits a same-UID specific bind alongside a wildcard
    #    SO_REUSEADDR listener; desktop Bearer ownership is protected instead by refusing to
    #    treat 0.0.0.0 as an IPv4-loopback owner.
    if sys.platform != "darwin":
        wildcard = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        wildcard.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            wildcard.bind(("0.0.0.0", 0))
            wildcard.listen(5)
            wport = wildcard.getsockname()[1]
            assert NativeClient._is_loopback_port_available(wport) is False
            with pytest.raises(OSError) as wc_exc:
                service.bind_listen_sockets("127.0.0.1", wport)
            assert wc_exc.value.errno == errno.EADDRINUSE
        finally:
            wildcard.close()


def test_bind_listen_sockets_dual_stack_localhost_brackets_dedup_and_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno
    import socket

    # 1) sockets_bind_ipv4_loopback helper across 127.0.0.1, 0.0.0.0, 127.0.1.1, and [::1].
    v4_socks = service.bind_listen_sockets("127.0.0.1", 0)
    try:
        assert service.sockets_bind_ipv4_loopback(v4_socks) is True
    finally:
        for s in v4_socks:
            s.close()

    wc_socks = service.bind_listen_sockets("0.0.0.0", 0)
    try:
        assert service.sockets_bind_ipv4_loopback(wc_socks) is False
    finally:
        for s in wc_socks:
            s.close()

    try:
        alt_v4 = service.bind_listen_sockets("127.0.1.1", 0)
    except OSError:
        alt_v4 = []
    if alt_v4:
        try:
            assert service.sockets_bind_ipv4_loopback(alt_v4) is False
        finally:
            for s in alt_v4:
                s.close()

    ipv6_available = True
    try:
        v6_socks = service.bind_listen_sockets("[::1]", 0)
    except OSError:
        ipv6_available = False
        v6_socks = []
    if ipv6_available:
        try:
            assert len(v6_socks) == 1
            assert v6_socks[0].family == socket.AF_INET6
            if hasattr(socket, "IPV6_V6ONLY"):
                assert v6_socks[0].getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) != 0
            assert service.sockets_bind_ipv4_loopback(v6_socks) is False
        finally:
            for s in v6_socks:
                s.close()

        # 2) Dual-stack localhost with duplicate getaddrinfo entries binds BOTH ::1 and 127.0.0.1 cleanly.
        finder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        finder.bind(("127.0.0.1", 0))
        dual_port = finder.getsockname()[1]
        finder.close()

        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda _h, p, *_a, **_kw: [
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", p, 0, 0)),
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", p, 0, 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p)),
            ],
        )
        dual_socks = service.bind_listen_sockets("localhost", dual_port)
        try:
            assert len(dual_socks) == 2
            families = {s.family for s in dual_socks}
            assert families == {socket.AF_INET, socket.AF_INET6}
            assert service.sockets_bind_ipv4_loopback(dual_socks) is True
            for s in dual_socks:
                if s.family == socket.AF_INET6 and hasattr(socket, "IPV6_V6ONLY"):
                    assert s.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) != 0
                if hasattr(s, "get_inheritable"):
                    assert s.get_inheritable() is False
        finally:
            for s in dual_socks:
                s.close()

        # 3) Partial failure rollback: if the 2nd address fails with EADDRINUSE, the 1st socket is closed!
        occupant = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            occupant.bind(("127.0.0.1", 0))
            occupant.listen(5)
            blocked_port = occupant.getsockname()[1]

            created: list[socket.socket] = []
            real_socket_cls = socket.socket

            def tracking_socket(*args, **kwargs):
                sock = real_socket_cls(*args, **kwargs)
                created.append(sock)
                return sock

            monkeypatch.setattr(socket, "socket", tracking_socket)
            with pytest.raises(OSError) as exc_info:
                service.bind_listen_sockets("localhost", blocked_port)
            assert (
                exc_info.value.errno in {errno.EADDRINUSE, 10048, errno.EACCES, 10013}
                or getattr(exc_info.value, "winerror", None) in {10048, 10013}
            )
            assert len(created) == 2
            assert all(s.fileno() == -1 for s in created)
        finally:
            occupant.close()


def test_host_mismatch_does_not_publish_port_file_and_verified_pid_rejects_non_ipv4_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket
    import uvicorn

    from spend_app import cli

    data_root = tmp_path / "host_mismatch"
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(data_root))
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_CLOUD_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_PORT", raising=False)
    monkeypatch.setattr(
        service, "configure_logging", lambda: data_root / "logs" / "dashboard.log"
    )

    # 1) service.serve() on non-IPv4-loopback hosts overwrites any stale burnrate.port with the
    #    non-IPv4-loopback sentinel ('0') so read_port() returns None (blocking legacy missing-port-file
    #    Bearer fallback) and cleans up the sentinel on exit (monkeypatched uvicorn.run path).
    seen_port_while_running: list[tuple[bool, int | None, bool]] = []
    monkeypatch.setattr(
        "uvicorn.run",
        lambda *_a, **_kw: seen_port_while_running.append(
            (service.port_file().exists(), service.read_port(), service._is_port_sentinel())
        ),
    )

    service.write_port(17331)
    assert service.port_file().exists()
    assert service.serve(host="::1", port=17331) == 0
    assert seen_port_while_running == [(True, None, True)]
    assert not service.port_file().exists()

    # Same for 127.0.1.1, hub RFC1918/Tailscale 100.64.0.1, and wildcard 0.0.0.0.
    service.write_port(17331)
    seen_port_while_running.clear()
    assert service.serve(host="127.0.1.1", port=17331) == 0
    assert seen_port_while_running == [(True, None, True)]
    assert not service.port_file().exists()

    monkeypatch.setenv("BURNRATE_CENTRAL_SERVER", "1")
    service.write_port(17331)
    seen_port_while_running.clear()
    assert service.serve(host="100.64.0.1", port=17331) == 0
    assert seen_port_while_running == [(True, None, True)]
    assert not service.port_file().exists()

    monkeypatch.setenv("BURNRATE_HUB_ALLOW_PUBLIC", "1")
    service.write_port(17331)
    seen_port_while_running.clear()
    assert service.serve(host="0.0.0.0", port=17331) == 0
    assert seen_port_while_running == [(True, None, True)]
    assert not service.port_file().exists()
    monkeypatch.delenv("BURNRATE_HUB_ALLOW_PUBLIC", raising=False)
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)

    # 2) cli._cmd_serve(host="::1") and host="127.0.1.1" do NOT publish burnrate.pid or burnrate.port.
    cli_seen: list[tuple[bool, bool]] = []
    monkeypatch.setattr(
        "uvicorn.run",
        lambda *_a, **_kw: cli_seen.append(
            (service.pid_file().exists(), service.port_file().exists())
        ),
    )
    assert cli._cmd_serve("::1", 17331) == 0
    assert cli._cmd_serve("127.0.1.1", 17331) == 0
    assert cli_seen == [(False, False), (False, False)]
    assert not service.pid_file().exists()
    assert not service.port_file().exists()

    # 3) Real prebound path for service.serve(host="::1") and IPv6-only localhost in cli._cmd_serve:
    monkeypatch.undo()
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(data_root))
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_CLOUD_SERVER", raising=False)
    monkeypatch.setattr(
        service, "configure_logging", lambda: data_root / "logs" / "dashboard.log"
    )
    ipv6_ok = True
    try:
        probe_v6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        probe_v6.bind(("::1", 0))
        v6_port = probe_v6.getsockname()[1]
        probe_v6.close()
    except OSError:
        ipv6_ok = False
        v6_port = 0

    if ipv6_ok:
        observed_v6: dict = {}
        v6_client = NativeClient(make_settings(data_root / "spend.db"), port=v6_port)

        def fake_server_run(self, sockets=None) -> None:
            observed_v6["sockets"] = list(sockets or [])
            observed_v6["port_exists"] = service.port_file().exists()
            observed_v6["read_port"] = service.read_port()
            observed_v6["is_sentinel"] = service._is_port_sentinel()
            observed_v6["pid_exists"] = service.pid_file().exists()
            observed_v6["allows_bearer"] = v6_client._pid_file_allows_bearer(v6_port)

        monkeypatch.setattr(uvicorn.Server, "run", fake_server_run)
        service.write_port(v6_port)
        assert service.serve(host="::1", port=v6_port) == 0
        assert len(observed_v6["sockets"]) == 1
        assert observed_v6["port_exists"] is True
        assert observed_v6["read_port"] is None
        assert observed_v6["is_sentinel"] is True
        assert observed_v6["pid_exists"] is True
        assert observed_v6["allows_bearer"] is False
        assert not service.port_file().exists()
        assert not service.pid_file().exists()

        # cli._cmd_serve("localhost", v6_port) when localhost resolves ONLY to ::1 -> never publishes pid/port.
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda _h, p, *_a, **_kw: [
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", p, 0, 0)),
            ],
        )
        observed_v6.clear()
        assert cli._cmd_serve("localhost", v6_port) == 0
        assert observed_v6["pid_exists"] is False
        assert observed_v6["port_exists"] is False

    # 4) _verified_service_port_from_pid() rejects --host ::1, --host 127.0.1.1, --host 100.64.0.1,
    #    and --host 0.0.0.0, and accepts ONLY --host 127.0.0.1 / localhost.
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == 45210)
    monkeypatch.setattr(native_desktop, "_read_process_environ", lambda _pid: None)
    for cmd, expected in (
        ("python3 -m spend_app.service --host ::1", None),
        ("python3 -m spend_app.service --host=[::1] --port 17331", None),
        ("python3 -m spend_app.service --host 127.0.1.1 --port 17331", None),
        ("python3 -m spend_app.service --host 100.64.0.1 --port 17331", None),
        ("python3 -m spend_app.service --host 0.0.0.0 --port 17336", None),
        ("python3 -m spend_app.service --host 127.0.0.1 --port 17334", 17334),
        ("python3 -m spend_app.service --host localhost --port 17335", 17335),
    ):
        monkeypatch.setattr(
            native_desktop,
            "_read_process_command_line",
            lambda pid, _c=cmd: _c if pid == 45210 else None,
        )
        assert native_desktop._verified_service_port_from_pid(45210) == expected, cmd

    # NativeClient._pid_file_allows_bearer() also rejects host-mismatched PID even if burnrate.port exists.
    settings = make_settings(data_root / "spend.db")
    (data_root / "run").mkdir(parents=True, exist_ok=True)
    (data_root / "run" / service.PID_NAME).write_text("45210", encoding="ascii")
    service.write_port(17331, data_root / "run" / service.PORT_NAME)
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "python3 -m spend_app.service --host ::1 --port 17331" if pid == 45210 else None,
    )
    client = NativeClient(settings, port=17331)
    assert client._pid_file_allows_bearer(17331) is False


def test_cli_serve_respects_existing_service_mutex_without_clobbering_pid_or_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket
    import uvicorn

    from spend_app import cli

    data_root = tmp_path / "cli_mutex_data"
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(data_root))
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_CLOUD_SERVER", raising=False)

    # Simulate a running background spend_app.service holding the real service mutex.
    existing_mutex = service.acquire_mutex(service.mutex_name())
    assert existing_mutex is not False
    service.write_port(17331)
    service.pid_file().write_text("44777", encoding="ascii")

    finder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    finder.bind(("127.0.0.1", 0))
    free_port = finder.getsockname()[1]
    finder.close()

    observed: dict = {}

    def fake_server_run(self, sockets=None) -> None:
        observed["sockets"] = list(sockets or [])
        observed["pid_during"] = service.read_pid()
        observed["port_during"] = service.read_port()

    monkeypatch.setattr(uvicorn.Server, "run", fake_server_run)
    try:
        assert cli._cmd_serve("127.0.0.1", free_port) == 0
        assert len(observed["sockets"]) == 1
        # Existing service's burnrate.pid and burnrate.port MUST be untouched during AND after cli._cmd_serve!
        assert observed["pid_during"] == 44777
        assert observed["port_during"] == 17331
        assert service.read_pid() == 44777
        assert service.read_port() == 17331

        # Also verify defensive handling if acquire_mutex returns None.
        monkeypatch.setattr(service, "acquire_mutex", lambda _name=None: None)
        observed.clear()
        assert cli._cmd_serve("127.0.0.1", free_port) == 0
        assert observed["pid_during"] == 44777
        assert observed["port_during"] == 17331
        assert service.read_pid() == 44777
        assert service.read_port() == 17331
    finally:
        service.release_mutex(existing_mutex)


def test_service_and_cli_serve_write_port_before_pid_and_unlink_pid_before_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket
    import uvicorn

    from spend_app import cli

    data_root = tmp_path / "order_data"
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(data_root))
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_CLOUD_SERVER", raising=False)
    monkeypatch.setattr(
        service, "configure_logging", lambda: data_root / "logs" / "dashboard.log"
    )

    events: list[str] = []
    real_write_port = service.write_port
    real_write_pid = service.write_pid
    real_unlink = Path.unlink

    def spy_write_port(port: int, path: Path | None = None) -> Path:
        events.append("write_port")
        return real_write_port(port, path)

    def spy_write_pid(path: Path | None = None) -> Path:
        events.append("write_pid")
        return real_write_pid(path)

    def spy_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == service.PID_NAME:
            events.append("unlink_pid")
        elif self.name == service.PORT_NAME:
            events.append("unlink_port")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(service, "write_port", spy_write_port)
    monkeypatch.setattr(service, "write_pid", spy_write_pid)
    monkeypatch.setattr(Path, "unlink", spy_unlink)
    monkeypatch.setattr(uvicorn.Server, "run", lambda self, sockets=None: events.append("run"))

    finder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    finder.bind(("127.0.0.1", 0))
    free_port = finder.getsockname()[1]
    finder.close()

    # 1) service.serve()
    assert service.serve(host="127.0.0.1", port=free_port) == 0
    assert events == ["write_port", "write_pid", "run", "unlink_pid", "unlink_port"]

    # 2) cli._cmd_serve()
    events.clear()
    assert cli._cmd_serve("127.0.0.1", free_port) == 0
    assert events == ["write_port", "write_pid", "run", "unlink_pid", "unlink_port"]


def test_argparse_no_abbrev_and_verified_port_abbreviations_environ_and_windows_tcp_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes
    import socket
    import struct

    from spend_app import cli

    # 1) service.parse_args() and cli._main() reject flag prefix abbreviations.
    for bad_argv in (["--p", "17332"], ["--po=17332"], ["--h", "127.0.0.1"]):
        with pytest.raises(SystemExit) as exc_info:
            service.parse_args(bad_argv)
        assert exc_info.value.code == 2

    for bad_cli_argv in (
        ["burnrate", "--ver"],
        ["burnrate", "serve", "--p", "17332"],
        ["burnrate", "serve", "--ho=127.0.0.1"],
    ):
        monkeypatch.setattr("sys.argv", bad_cli_argv)
        with pytest.raises(SystemExit) as exc_info:
            cli._main()
        assert exc_info.value.code == 2

    # 2) _verified_service_port_from_pid() handles legacy argparse prefix abbreviations.
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == 45300)
    monkeypatch.setattr(native_desktop, "_read_process_environ", lambda _pid: None)
    for cmd, expected in (
        ("python3 -m spend_app.service --p 17332", 17332),
        ("python3 -m spend_app.service --po=17332", 17332),
        ("python3 -m spend_app.service --por 17333", 17333),
        ("python3 -m spend_app.service --h ::1", None),
        ("python3 -m spend_app.service --ho=127.0.1.1", None),
        ("python3 -m spend_app.service --hos 100.64.0.1", None),
        ("python3 -m spend_app.service --h 127.0.0.1 --p 17334", 17334),
    ):
        monkeypatch.setattr(
            native_desktop,
            "_read_process_command_line",
            lambda pid, _c=cmd: _c if pid == 45300 else None,
        )
        assert native_desktop._verified_service_port_from_pid(45300) == expected, cmd

    # 3) Linux /proc/<pid>/environ inspection for BURNRATE_PORT and BURNRATE_HOST.
    monkeypatch.undo()
    monkeypatch.setattr(native_desktop.sys, "platform", "linux")
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == 45301)
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "python3 -m spend_app.service" if pid == 45301 else None,
    )
    env_file = tmp_path / "proc_environ"
    monkeypatch.setattr(native_desktop, "_proc_environ_path", lambda _pid: env_file)

    env_file.write_bytes(b"PATH=/usr/bin\x00BURNRATE_PORT=17332\x00HOME=/tmp\x00")
    assert native_desktop._verified_service_port_from_pid(45301) == 17332

    env_file.write_bytes(b"BURNRATE_HOST=100.64.0.1\x00BURNRATE_PORT=17332\x00")
    assert native_desktop._verified_service_port_from_pid(45301) is None

    env_file.write_bytes(b"BURNRATE_HOST=127.0.0.1\x00BURNRATE_PORT=17338\x00")
    assert native_desktop._verified_service_port_from_pid(45301) == 17338

    env_file.write_bytes(b"BURNRATE_PORT=not-a-number\x00")
    assert native_desktop._verified_service_port_from_pid(45301) is None

    # CLI flags override /proc/<pid>/environ values.
    env_file.write_bytes(b"BURNRATE_HOST=100.64.0.1\x00BURNRATE_PORT=17332\x00")
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "python3 -m spend_app.service --host 127.0.0.1 --port 17339" if pid == 45301 else None,
    )
    assert native_desktop._verified_service_port_from_pid(45301) == 17339

    # Missing /proc/<pid>/environ (OSError) falls back cleanly to DEFAULT_PORT.
    env_file.unlink()
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "python3 -m spend_app.service" if pid == 45301 else None,
    )
    assert native_desktop._verified_service_port_from_pid(45301) == service.DEFAULT_PORT

    # 4) Windows GetExtendedTcpTable verification via private ctypes.WinDLL("iphlpapi").
    monkeypatch.setattr(native_desktop.sys, "platform", "win32")

    def _pack_tcp_table(rows: list[tuple[int, str, int, int]]) -> bytes:
        out = bytearray(struct.pack("<I", len(rows)))
        for state, ip_str, port_num, owner_pid in rows:
            addr_u32 = int.from_bytes(socket.inet_aton(ip_str), byteorder=sys.byteorder)
            port_u32 = socket.htons(port_num) | 0xCAFE0000
            out.extend(struct.pack("<6I", state, addr_u32, port_u32, 0, 0, owner_pid))
        return bytes(out)

    table_blob = _pack_tcp_table(
        [
            (2, "127.0.0.1", 17335, 45400),
            (2, "0.0.0.0", 17336, 45401),
            (2, "127.0.1.1", 17337, 45402),
            (2, "100.64.0.1", 17338, 45403),
        ]
    )
    dll_calls: list[str] = []

    class FakeGetTable:
        def __init__(self) -> None:
            self.argtypes = None
            self.restype = None
            self.calls = 0

        def __call__(self, buf, size_ptr, _order, af, table_class, _reserved):
            assert af == 2
            assert table_class == 3
            self.calls += 1
            size_obj = size_ptr._obj
            if buf is None:
                # First call asks for size; return slightly small to exercise retry loop too.
                size_obj.value = max(4, len(table_blob) - 4)
                return 122  # ERROR_INSUFFICIENT_BUFFER
            if len(buf) < len(table_blob):
                size_obj.value = len(table_blob)
                return 122
            ctypes.memmove(buf, table_blob, len(table_blob))
            return 0

    class FakeIphlpapi:
        def __init__(self) -> None:
            self.GetExtendedTcpTable = FakeGetTable()

    def fake_windll(name: str, **_kwargs):
        dll_calls.append(name)
        assert name == "iphlpapi"
        return FakeIphlpapi()

    monkeypatch.setattr(ctypes, "WinDLL", fake_windll, raising=False)
    assert native_desktop._windows_pid_listens_on_ipv4_loopback_port(45400, 17335) is True
    assert native_desktop._windows_pid_listens_on_ipv4_loopback_port(45400, 17331) is False
    # Wildcard 0.0.0.0 is strictly rejected (only explicit 127.0.0.1 is authorized).
    assert native_desktop._windows_pid_listens_on_ipv4_loopback_port(45401, 17336) is False
    assert native_desktop._windows_pid_listens_on_ipv4_loopback_port(45402, 17337) is False
    assert native_desktop._windows_pid_listens_on_ipv4_loopback_port(45403, 17338) is False
    assert dll_calls and all(n == "iphlpapi" for n in dll_calls)

    # End-to-end Windows v0.6.15 BURNRATE_PORT-only service (no --port flag, no burnrate.port):
    # authorizes actual port 17335 and refuses guessing 17331!
    settings = make_settings(tmp_path / "win_data" / "spend.db")
    win_run = tmp_path / "win_data" / "run"
    win_run.mkdir(parents=True, exist_ok=True)
    (win_run / service.PID_NAME).write_text("45400", encoding="ascii")
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == 45400)
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "pythonw.exe -m spend_app.service" if pid == 45400 else None,
    )
    win_client = NativeClient(settings, port=17335)
    assert win_client._pid_file_allows_bearer(17335) is True
    assert win_client._pid_file_allows_bearer(17331) is False


def test_service_and_cli_serve_catch_keyboard_interrupt_and_clean_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket
    import uvicorn

    from spend_app import cli

    data_root = tmp_path / "sigint_data"
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(data_root))
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_CLOUD_SERVER", raising=False)
    monkeypatch.setattr(
        service, "configure_logging", lambda: data_root / "logs" / "dashboard.log"
    )

    captured_sockets: list[socket.socket] = []

    def interrupt_run(self, sockets=None) -> None:
        captured_sockets.extend(sockets or [])
        raise KeyboardInterrupt

    monkeypatch.setattr(uvicorn.Server, "run", interrupt_run)

    finder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    finder.bind(("127.0.0.1", 0))
    free_port = finder.getsockname()[1]
    finder.close()

    # 1) service.serve() catches KeyboardInterrupt, returns 0, closes sockets, removes files & releases mutex.
    assert service.serve(host="127.0.0.1", port=free_port) == 0
    assert captured_sockets and all(s.fileno() == -1 for s in captured_sockets)
    assert not service.pid_file().exists()
    assert not service.port_file().exists()

    # 2) cli._cmd_serve() catches KeyboardInterrupt, returns 0, closes sockets, removes files & releases mutex.
    captured_sockets.clear()
    assert cli._cmd_serve("127.0.0.1", free_port) == 0
    assert captured_sockets and all(s.fileno() == -1 for s in captured_sockets)
    assert not service.pid_file().exists()
    assert not service.port_file().exists()

    # Verify mutex was actually released by acquiring it cleanly.
    check_mutex = service.acquire_mutex(service.mutex_name())
    assert check_mutex is not False
    service.release_mutex(check_mutex)


# ---------------------------------------------------------------------------
# Round 6 Fix Agent 1 regression tests
# ---------------------------------------------------------------------------


def test_ipv6_only_localhost_service_writes_sentinel_and_blocks_legacy_bearer_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket
    import uvicorn

    from spend_app import watchdog

    data_root = tmp_path / "ipv6_only_localhost"
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(data_root))
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_CLOUD_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_PORT", raising=False)
    monkeypatch.setattr(
        service, "configure_logging", lambda: data_root / "logs" / "dashboard.log"
    )

    # write_port(0) must still raise ValueError, while write_port_sentinel() writes '0\n'.
    with pytest.raises(ValueError):
        service.write_port(0)
    sentinel_path = service.write_port_sentinel(tmp_path / "standalone.port")
    assert sentinel_path.read_text(encoding="ascii") == "0\n"
    assert service.read_port(sentinel_path) is None
    assert service._is_port_sentinel(sentinel_path) is True

    # Simulate service.serve(host="localhost", port=test_port) where ONLY ::1 binds
    # (so sockets_bind_ipv4_loopback returns False).
    test_port = 17344
    fake_pid = 45510
    settings = make_settings(data_root / "spend.db")
    client = NativeClient(settings, port=test_port)

    class _StubV6Socket:
        family = socket.AF_INET6

        def __init__(self) -> None:
            self.closed = False

        def getsockname(self):
            return ("::1", test_port, 0, 0)

        def close(self) -> None:
            self.closed = True

    stub_sock = _StubV6Socket()
    monkeypatch.setattr(service, "bind_listen_sockets", lambda _h, _p: [stub_sock])
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == fake_pid)
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: (
            f"python3 -m spend_app.service --host localhost --port {test_port}"
            if pid == fake_pid
            else None
        ),
    )
    monkeypatch.setattr(native_desktop, "_read_process_environ", lambda _pid: None)
    monkeypatch.setattr(
        native_desktop, "_windows_pid_listens_on_ipv4_loopback_port", lambda _pid, _port: None
    )

    observed: dict = {}

    def fake_server_run(self, sockets=None) -> None:
        observed["port_exists"] = service.port_file().exists()
        observed["port_raw"] = service.port_file().read_text(encoding="ascii")
        observed["read_port"] = service.read_port()
        observed["pid_exists"] = service.pid_file().exists()

        # Substitute a verified non-self BURNRATE PID running --host localhost --port <test_port>.
        # With the sentinel '0\n' in burnrate.port, BOTH NativeClient and watchdog MUST fail closed
        # instead of falling back to the legacy v0.6.15 missing-port-file path!
        real_pid_text = service.pid_file().read_text(encoding="ascii")
        try:
            service.pid_file().write_text(str(fake_pid), encoding="ascii")
            observed["client_allows_with_sentinel"] = client._pid_file_allows_bearer(test_port)
            observed["watchdog_allows_real"] = watchdog._pid_and_port_verified_for_token(
                test_port, real_transport=True
            )
            observed["watchdog_allows_mock"] = watchdog._pid_and_port_verified_for_token(
                test_port, real_transport=False
            )
            # Contrast: if burnrate.port were absent (legacy v0.6.15), fallback would authorize.
            service.port_file().unlink()
            observed["client_allows_legacy_no_port"] = client._pid_file_allows_bearer(test_port)
            service.write_port_sentinel()
        finally:
            service.pid_file().write_text(real_pid_text, encoding="ascii")

    monkeypatch.setattr(uvicorn.Server, "run", fake_server_run)
    assert service.serve(host="localhost", port=test_port) == 0

    assert stub_sock.closed is True
    assert observed["port_exists"] is True
    assert observed["port_raw"] == "0\n"
    assert observed["read_port"] is None
    assert observed["pid_exists"] is True
    assert observed["client_allows_with_sentinel"] is False
    assert observed["watchdog_allows_real"] is False
    assert observed["watchdog_allows_mock"] is False
    assert observed["client_allows_legacy_no_port"] is True
    # Sentinel and PID files are both cleaned up on exit.
    assert not service.pid_file().exists()
    assert not service.port_file().exists()


def test_windows_exclusiveaddruse_all_binds_and_tcp_table_specific_beats_wildcard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes
    import socket
    import struct

    # 1) On Windows (sys.platform == "win32"), bind_listen_sockets sets SO_EXCLUSIVEADDRUSE=1
    #    (never SO_REUSEADDR) on ALL binds: loopback, 0.0.0.0 wildcard, and 100.64.0.1 CGNAT.
    recorded_opts: list[tuple[str, list[tuple[int, int, int]]]] = []
    FAKE_EXCLUSIVE = 0xFFFFFFFB

    class FakeWinSocket:
        def __init__(self, family: int, socktype: int) -> None:
            self.family = family
            self.socktype = socktype
            self.opts: list[tuple[int, int, int]] = []
            self.bound_addr: tuple | None = None
            self.closed = False

        def setsockopt(self, level: int, optname: int, value: int) -> None:
            self.opts.append((level, optname, value))

        def bind(self, addr: tuple) -> None:
            self.bound_addr = addr

        def listen(self, _backlog: int) -> None:
            return

        def set_inheritable(self, _inheritable: bool) -> None:
            return

        def getsockname(self) -> tuple:
            assert self.bound_addr is not None
            return self.bound_addr

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(service.sys, "platform", "win32")
    monkeypatch.setattr(socket, "SO_EXCLUSIVEADDRUSE", FAKE_EXCLUSIVE, raising=False)
    monkeypatch.setattr(socket, "socket", FakeWinSocket)

    for target_host in ("127.0.0.1", "0.0.0.0", "100.64.0.1"):
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda _h, p, *_a, _ip=target_host, **_kw: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (_ip, p)),
            ],
        )
        socks = service.bind_listen_sockets(target_host, 17345)
        try:
            assert len(socks) == 1
            recorded_opts.append((target_host, list(socks[0].opts)))
            assert (socket.SOL_SOCKET, FAKE_EXCLUSIVE, 1) in socks[0].opts
            assert all(opt != socket.SO_REUSEADDR for _lvl, opt, _val in socks[0].opts)
            expected_loopback = target_host == "127.0.0.1"
            assert service.sockets_bind_ipv4_loopback(socks) is expected_loopback
        finally:
            for s in socks:
                s.close()
    assert [h for h, _ in recorded_opts] == ["127.0.0.1", "0.0.0.0", "100.64.0.1"]

    # 2) Windows GetExtendedTcpTable scans the ENTIRE snapshot before deciding:
    #    (pid, 0.0.0.0:P) appearing BEFORE (attacker_pid, 127.0.0.1:P) MUST return False!
    monkeypatch.undo()
    monkeypatch.setattr(native_desktop.sys, "platform", "win32")

    def _pack_tcp_table(rows: list[tuple[int, str, int, int]]) -> bytes:
        out = bytearray(struct.pack("<I", len(rows)))
        for state, ip_str, port_num, owner_pid in rows:
            addr_u32 = int.from_bytes(socket.inet_aton(ip_str), byteorder=sys.byteorder)
            port_u32 = socket.htons(port_num)
            out.extend(struct.pack("<6I", state, addr_u32, port_u32, 0, 0, owner_pid))
        return bytes(out)

    table_blob = _pack_tcp_table(
        [
            # Service PID 45600 on 0.0.0.0:17336 appears BEFORE attacker PID 45699 on 127.0.0.1:17336!
            (2, "0.0.0.0", 17336, 45600),
            (2, "127.0.0.1", 17336, 45699),
            # Service PID 45601 on 127.0.0.1:17337 appears BEFORE attacker PID 45699 also on 127.0.0.1:17337!
            (2, "127.0.0.1", 17337, 45601),
            (2, "127.0.0.1", 17337, 45699),
            # Exclusive service PID 45602 on 127.0.0.1:17338 (no rival).
            (2, "127.0.0.1", 17338, 45602),
            # Uncontested legacy wildcard PID 45603 on 0.0.0.0:17339 (no rival on 127.0.0.1:17339).
            (2, "0.0.0.0", 17339, 45603),
        ]
    )

    class FakeGetTable:
        def __init__(self) -> None:
            self.argtypes = None
            self.restype = None

        def __call__(self, buf, size_ptr, _order, af, table_class, _reserved):
            assert af == 2 and table_class == 3
            size_obj = size_ptr._obj
            if buf is None or len(buf) < len(table_blob):
                size_obj.value = len(table_blob)
                return 122
            ctypes.memmove(buf, table_blob, len(table_blob))
            return 0

    class FakeIphlpapi:
        def __init__(self) -> None:
            self.GetExtendedTcpTable = FakeGetTable()

    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **_kw: FakeIphlpapi(), raising=False)

    assert native_desktop._windows_pid_listens_on_ipv4_loopback_port(45600, 17336) is False
    assert native_desktop._windows_pid_listens_on_ipv4_loopback_port(45601, 17337) is False
    assert native_desktop._windows_pid_listens_on_ipv4_loopback_port(45602, 17338) is True
    # Wildcard 0.0.0.0 is strictly rejected even without a rival in the TCP table snapshot.
    assert native_desktop._windows_pid_listens_on_ipv4_loopback_port(45603, 17339) is False

    # Even with uncontested 0.0.0.0 in the TCP table, --host 0.0.0.0 is rejected by policy.
    settings = make_settings(tmp_path / "win_wc" / "spend.db")
    (tmp_path / "win_wc" / "run").mkdir(parents=True, exist_ok=True)
    (tmp_path / "win_wc" / "run" / service.PID_NAME).write_text("45603", encoding="ascii")
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == 45603)
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "pythonw.exe -m spend_app.service --host 0.0.0.0 --port 17339" if pid == 45603 else None,
    )
    assert NativeClient(settings, port=17339)._pid_file_allows_bearer(17339) is False


def test_service_mutex_name_normalizes_default_data_root_and_preserves_custom_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import config

    base_app_data = tmp_path / "AppData"
    default_root = base_app_data / config.APP_DIR_NAME
    custom_root = tmp_path / "CustomRoot"

    monkeypatch.setenv("LOCALAPPDATA", str(base_app_data))
    monkeypatch.delenv("BURNRATE_DATA_ROOT", raising=False)
    unset_mutex = service.mutex_name()
    assert unset_mutex == service.MUTEX_NAME

    # Whitespace-only BURNRATE_DATA_ROOT equals unset mutex.
    monkeypatch.setenv("BURNRATE_DATA_ROOT", "   ")
    assert service.mutex_name() == unset_mutex

    # Explicit BURNRATE_DATA_ROOT pointing at platform default app dir MUST match unset mutex!
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(default_root))
    assert service.mutex_name() == unset_mutex

    # Equivalent unnormalized path (trailing slash + '..' segment) MUST also match unset mutex!
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(default_root / "sub" / "..") + os.sep)
    assert service.mutex_name() == unset_mutex

    # Case-insensitive normalization (Windows os.path.normcase) MUST also match unset mutex!
    monkeypatch.setattr(os.path, "normcase", lambda p: str(p).lower())
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(default_root).lower())
    assert service.mutex_name() == unset_mutex
    monkeypatch.undo()

    # Custom non-default data root STILL gets a distinct hashed suffix.
    monkeypatch.setenv("LOCALAPPDATA", str(base_app_data))
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(custom_root))
    custom_mutex = service.mutex_name()
    assert custom_mutex.startswith(service.MUTEX_NAME + "-")
    assert custom_mutex != unset_mutex

    # Headless/container environment where local_app_data() raises RuntimeError (no HOME):
    # mutex_name() must NOT crash when BURNRATE_DATA_ROOT is explicitly set.
    monkeypatch.setattr(
        config,
        "local_app_data",
        lambda: (_ for _ in ()).throw(RuntimeError("Could not determine home directory.")),
    )
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(custom_root))
    headless_mutex = service.mutex_name()
    assert headless_mutex == custom_mutex

    # Unexpanded '~' in BURNRATE_DATA_ROOT matches config.default_app_dir() (literal path, not expanded).
    monkeypatch.undo()
    monkeypatch.setenv("LOCALAPPDATA", str(Path.home() / ".local" / "share"))
    monkeypatch.setenv("BURNRATE_DATA_ROOT", "~/.local/share/" + config.APP_DIR_NAME)
    assert service.mutex_name() != unset_mutex


def test_bind_listen_sockets_skips_unavailable_address_family_on_multi_address_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno
    import socket

    real_socket_cls = socket.socket

    # 1) getaddrinfo("localhost") returns ::1 + 127.0.0.1; creating AF_INET6 raises EAFNOSUPPORT
    #    (IPv6 disabled kernel) -> bind_listen_sockets skips ::1 and succeeds on 127.0.0.1!
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda _h, p, *_a, **_kw: [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", p, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p)),
        ],
    )

    def v6_eafnosupport_socket(family, socktype, *args, **kwargs):
        if family == socket.AF_INET6:
            raise OSError(errno.EAFNOSUPPORT, "Address family not supported by protocol")
        return real_socket_cls(family, socktype, *args, **kwargs)

    monkeypatch.setattr(socket, "socket", v6_eafnosupport_socket)
    bound = service.bind_listen_sockets("localhost", 0)
    try:
        assert len(bound) == 1
        assert bound[0].family == socket.AF_INET
        assert bound[0].getsockname()[0] == "127.0.0.1"
        assert service.sockets_bind_ipv4_loopback(bound) is True
    finally:
        for s in bound:
            s.close()

    # 2) AF_INET6 socket() succeeds but bind() raises EADDRNOTAVAIL -> closes AF_INET6 socket
    #    and succeeds on 127.0.0.1!
    closed_v6: list[bool] = []

    class FailBindV6Socket:
        family = socket.AF_INET6

        def setsockopt(self, *_a) -> None:
            return

        def bind(self, _addr) -> None:
            raise OSError(errno.EADDRNOTAVAIL, "Cannot assign requested address")

        def close(self) -> None:
            closed_v6.append(True)

    monkeypatch.setattr(
        socket,
        "socket",
        lambda family, socktype, *a, **kw: (
            FailBindV6Socket()
            if family == socket.AF_INET6
            else real_socket_cls(family, socktype, *a, **kw)
        ),
    )
    bound_2 = service.bind_listen_sockets("localhost", 0)
    try:
        assert closed_v6 == [True]
        assert len(bound_2) == 1
        assert bound_2[0].family == socket.AF_INET
        assert bound_2[0].getsockname()[0] == "127.0.0.1"
    finally:
        for s in bound_2:
            s.close()

    # 3) If ALL targets fail with unavailable-family errnos (zero bound), re-raises OSError!
    def all_unavailable_socket(_family, _socktype, *_a, **_kw):
        raise OSError(errno.EPROTONOSUPPORT, "Protocol not supported")

    monkeypatch.setattr(socket, "socket", all_unavailable_socket)
    with pytest.raises(OSError) as zero_exc:
        service.bind_listen_sockets("localhost", 0)
    assert zero_exc.value.errno == errno.EPROTONOSUPPORT

    # 4) Single-target host ("::1") raising EAFNOSUPPORT re-raises immediately.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda _h, p, *_a, **_kw: [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", p, 0, 0)),
        ],
    )
    monkeypatch.setattr(socket, "socket", v6_eafnosupport_socket)
    with pytest.raises(OSError) as single_exc:
        service.bind_listen_sockets("::1", 0)
    assert single_exc.value.errno == errno.EAFNOSUPPORT








