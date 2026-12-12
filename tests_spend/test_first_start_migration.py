"""The first start after a schema upgrade must not be killed by the window.

``service.serve()`` binds the port and writes ``run/burnrate.port`` and
``run/burnrate.pid`` before uvicorn loads the app; the 13->14 upgrade then runs
inside ``initialize()`` with no HTTP answer. The desktop health check times out
after 2 s, and treating that timeout as "another service is on the port" killed
the child mid-upgrade and walked the fallback ports forever.

"Starting" is only believed when the work is really in progress: the service
holds the database's start-up lock (``spend_app.db_lock``) or the stored schema
is older than this build's. A service that hung for any other reason keeps the
old fallback and restart behaviour.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from spend_app import db, db_lock, native_desktop, service
from spend_app.native_desktop import DesktopError, NativeClient
from tests_spend.test_api import make_settings

ROOT = Path(__file__).resolve().parents[1]
# Captured before any test replaces `subprocess.Popen`: monkeypatch would otherwise nest.
REAL_POPEN = subprocess.Popen

# A stub service: it binds the port, writes the ownership files exactly like
# ``service.serve()``, holds the database start-up lock while it "upgrades", and
# only then answers /healthz. The lock is what the real ``initialize()`` holds.
# The stub appends timestamped step markers to a progress file beside itself
# (STUB_PROGRESS_NAME, keep the two in sync) so a hung stub names its last
# finished step in _start_detection_report instead of timing out silently.
STUB_PROGRESS_NAME = "stub-progress.log"
STUB_SERVICE = '''
import json, os, socketserver, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_PROGRESS = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "stub-progress.log"
)


def _mark(step):
    try:
        with open(_PROGRESS, "a", encoding="utf-8") as stream:
            stream.write(f"{time.time():.3f} {step}\\n")
    except OSError:
        pass


sys.path.insert(0, os.environ["BURNRATE_TEST_REPO"])
from spend_app import db_lock, service
from spend_app.error_codes import HUB_PROTOCOL_VERSION

_mark("imported")

port = int(sys.argv[sys.argv.index("--port") + 1])
delay = float(os.environ.get("BURNRATE_TEST_START_DELAY", "0"))
post_lock_delay = float(os.environ.get("BURNRATE_TEST_POST_LOCK_DELAY", "0"))
exit_after_lock = os.environ.get("BURNRATE_TEST_EXIT_AFTER_LOCK", "0") == "1"
hold_lock = os.environ.get("BURNRATE_TEST_HOLD_LOCK", "1") == "1"
database = os.environ["SPEND_DATABASE_PATH"]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(
            {
                "application": "burnrate",
                "status": "ok",
                "pid": os.getpid(),
                "protocolVersion": HUB_PROTOCOL_VERSION,
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _Server(ThreadingHTTPServer):
    # HTTPServer.server_bind() calls socket.getfqdn(host), a reverse-DNS
    # lookup that can take tens of seconds on CI runners before the stub
    # ever writes its ownership files. This stub never needs a resolved
    # server name, so bind exactly like HTTPServer but without getfqdn.
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


service.ensure_directories()
_mark("ensure_directories done")
server = _Server(("127.0.0.1", port), Handler)
_mark("server bound")
service.write_port(port)
_mark("port written")
service.write_pid()
_mark("pid written")
if hold_lock:
    with db_lock.exclusive(database):
        _mark("lock taken")
        time.sleep(delay)
    if post_lock_delay > 0:
        time.sleep(post_lock_delay)
    if exit_after_lock:
        os._exit(1)
else:
    time.sleep(delay)
server.serve_forever()
'''


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _wait_for(predicate, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _start_detection_report(
    settings,
    port: int,
    *,
    client: NativeClient | None = None,
    proc=None,
    progress_path=None,
) -> str:
    """Every step of the verified-starting-service chain, for a failure message.

    Read-only and never raises: each probe is recorded on its own so the
    broken step is visible instead of masked by a secondary error. Built
    only when a wait has already timed out, so a passing test never pays
    for it and never sees it.
    """
    lines: list[str] = [f"start-detection chain (port={port}):"]

    def probe(label: str, fn) -> None:
        try:
            value = fn()
        except BaseException as exc:  # noqa: BLE001 - diagnostics must not raise
            value = f"<raised {exc!r}>"
        lines.append(f"  {label}: {value!r}")

    run_dir = settings.database_path.parent / "run"
    pid_path = run_dir / service.PID_NAME
    port_path = run_dir / service.PORT_NAME

    probe("sys.platform", lambda: sys.platform)
    probe("sys.executable", lambda: sys.executable)
    if proc is not None:
        probe("stub pid", lambda: proc.pid)
        probe("stub poll()", lambda: proc.poll())
    if progress_path is not None:
        probe(
            "stub progress",
            lambda: progress_path.read_text(encoding="utf-8", errors="replace")
            if progress_path.exists()
            else None,
        )
    probe("run dir entries", lambda: sorted(entry.name for entry in run_dir.iterdir()))
    probe(
        "port file raw",
        lambda: port_path.read_bytes() if port_path.exists() else None,
    )
    probe("port file read_port", lambda: service.read_port(port_path))
    probe("pid file raw", lambda: pid_path.read_bytes() if pid_path.exists() else None)
    probe("pid file read_pid", lambda: service.read_pid(pid_path))
    probe("pid file age seconds", lambda: time.time() - pid_path.stat().st_mtime)
    try:
        file_pid = service.read_pid(pid_path)
    except BaseException:  # noqa: BLE001 - diagnostics must not raise
        file_pid = None
    if type(file_pid) is int:

        def kill_zero() -> str:
            os.kill(file_pid, 0)
            return "alive"

        def raw_ps():
            done = subprocess.run(
                ["ps", "-ww", "-p", str(file_pid), "-o", "command="],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return done.returncode, done.stdout, done.stderr

        probe("os.kill(pid, 0)", kill_zero)
        probe("_pid_is_running", lambda: native_desktop._pid_is_running(file_pid))
        probe(
            "_read_process_command_line",
            lambda: native_desktop._read_process_command_line(file_pid),
        )
        probe("raw ps -ww -o command= (rc, stdout, stderr)", raw_ps)
        probe(
            "_is_burnrate_service_cmdline",
            lambda: native_desktop._is_burnrate_service_cmdline(
                native_desktop._read_process_command_line(file_pid)
            ),
        )
        probe(
            "_pid_bind_host_allows_ipv4_loopback",
            lambda: native_desktop._pid_bind_host_allows_ipv4_loopback(file_pid),
        )
        probe(
            "_pid_is_verified_burnrate_service",
            lambda: native_desktop._pid_is_verified_burnrate_service(file_pid),
        )
    if client is not None:
        probe(
            "client._verified_starting_pid_on(port)",
            lambda: client._verified_starting_pid_on(port),
        )
        probe(
            "client._service_is_starting_on(port)",
            lambda: client._service_is_starting_on(port),
        )
        probe("client.start_state()", lambda: client.start_state())
    probe("db_lock.is_held", lambda: db_lock.is_held(settings.database_path))
    probe("db.schema_is_behind", lambda: db.schema_is_behind(settings.database_path))
    probe(
        "db.schema_is_behind(require_stored=True)",
        lambda: db.schema_is_behind(settings.database_path, require_stored=True),
    )
    return "\n".join(lines)


def _wait_for_or_explain(predicate, *, timeout: float, report) -> None:
    """Wait for a start-detection predicate; on timeout fail with the chain report."""
    if not _wait_for(predicate, timeout=timeout):
        raise AssertionError(report())


def _write_stub(tmp_path: Path) -> Path:
    # ``spend_app/service.py`` is the script path BURNRATE's own service-cmdline check
    # accepts, so the stub is identified exactly like the real service is.
    folder = tmp_path / "spend_app"
    folder.mkdir(parents=True, exist_ok=True)
    stub = folder / "service.py"
    stub.write_text(STUB_SERVICE, encoding="utf-8")
    return stub


def _is_service_spawn(cmd) -> bool:
    """True for the one command these tests stub: the client's service spawn."""
    return (
        isinstance(cmd, (list, tuple))
        and len(cmd) >= 4
        and cmd[1] == "-I"
        and list(cmd[2:4]) == ["-m", "spend_app.service"]
    )


def _stub_command(cmd: list[str], stub: Path, port: int) -> list[str]:
    """Keep the spawn exactly as the client built it, only swapping the module.

    Any other command passes through unchanged: on macOS the product reads
    a pid's command line with ``ps`` through ``subprocess.run``, which
    reaches the ``Popen`` stub below, and the real ``ps`` must still run.
    """
    cmd = list(cmd)
    if _is_service_spawn(cmd):
        return [cmd[0], "-I", str(stub), "--port", str(port)]
    return cmd


def _stub_env(tmp_path: Path) -> dict[str, str]:
    return dict(
        os.environ,
        BURNRATE_TEST_REPO=str(ROOT),
        BURNRATE_DATA_ROOT=str(tmp_path / "data"),
        SPEND_DATABASE_PATH=str(tmp_path / "data" / "spend.db"),
    )


@pytest.fixture()
def stub_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BURNRATE_TEST_REPO", str(ROOT))
    monkeypatch.delenv("BURNRATE_PORT", raising=False)
    monkeypatch.delenv("BURNRATE_DATA_ROOT", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return tmp_path


def test_slow_first_start_waits_for_its_own_child_and_spawns_once(
    tmp_path: Path, stub_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T1: a real child that answers after more than 2 s is waited for, not killed."""
    settings = make_settings(tmp_path / "data" / "spend.db")
    stub = _write_stub(tmp_path)
    port = _free_port()
    monkeypatch.setenv("BURNRATE_TEST_START_DELAY", "3")
    spawns: list[list[str]] = []

    def popen(cmd, **kwargs):
        if _is_service_spawn(cmd):
            spawns.append(list(cmd))
        return REAL_POPEN(_stub_command(list(cmd), stub, port), **kwargs)

    monkeypatch.setattr(native_desktop.subprocess, "Popen", popen)
    client = NativeClient(settings, port=port, allow_port_fallback=True)
    try:
        started = time.monotonic()
        client.ensure_service()
        elapsed = time.monotonic() - started
    finally:
        client._terminate_spawned_child()

    assert len(spawns) == 1, spawns
    assert client.port == port, "must not move to a fallback port"
    assert elapsed >= 3.0, f"health answered in {elapsed:.2f}s, the stub delay was 3s"
    assert spawns[0][spawns[0].index("--port") + 1] == str(port)


def test_a_second_window_waits_for_the_starting_service(
    tmp_path: Path, stub_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1/R3: a client that did not spawn the service waits for it too, and never spawns."""
    settings = make_settings(tmp_path / "data" / "spend.db")
    stub = _write_stub(tmp_path)
    port = _free_port()
    monkeypatch.setenv("BURNRATE_TEST_START_DELAY", "3")
    spawns: list[list[str]] = []

    def popen(cmd, **kwargs):
        if _is_service_spawn(cmd):
            spawns.append(list(cmd))
        return REAL_POPEN(_stub_command(list(cmd), stub, port), **kwargs)

    monkeypatch.setattr(native_desktop.subprocess, "Popen", popen)
    first = NativeClient(settings, port=port, allow_port_fallback=True)
    second = NativeClient(settings, port=port, allow_port_fallback=True)
    worker = threading.Thread(target=first.ensure_service)
    try:
        worker.start()
        _wait_for_or_explain(
            lambda: first._service_is_starting_on(port),
            timeout=20,
            report=lambda: _start_detection_report(
                settings,
                port,
                client=first,
                progress_path=stub.parent / STUB_PROGRESS_NAME,
            ),
        )
        started = time.monotonic()
        second.ensure_service()
        elapsed = time.monotonic() - started
        worker.join(timeout=30)
    finally:
        # Let ensure_service finish first: terminating its child from
        # under it leaves the worker polling a cleared process.
        worker.join(timeout=35)
        first._terminate_spawned_child()

    assert not worker.is_alive()
    assert len(spawns) == 1, spawns
    assert second.port == port
    assert elapsed >= 1.0, "the second window answered before the service did"


def test_start_state_reports_updating_only_when_the_schema_is_behind(
    tmp_path: Path, stub_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1: the update wording comes from stored state, never from elapsed time."""
    monkeypatch.setenv("BURNRATE_TEST_START_DELAY", "3")

    def observe(database: Path) -> tuple[list[dict], bool]:
        settings = make_settings(database)
        stub = _write_stub(database.parent)
        port = _free_port()
    
        def popen(cmd, **kwargs):
            return REAL_POPEN(_stub_command(list(cmd), stub, port), **kwargs)

        monkeypatch.setattr(native_desktop.subprocess, "Popen", popen)
        client = NativeClient(settings, port=port, allow_port_fallback=True)
        outcome: dict = {}

        def run() -> None:
            try:
                client.ensure_service()
                outcome["ok"] = True
            except BaseException as exc:  # noqa: BLE001 - reported by the assertion
                outcome["error"] = repr(exc)

        worker = threading.Thread(target=run)
        seen: list[dict] = []
        try:
            worker.start()
            _wait_for_or_explain(
                lambda: bool(client.start_state().get("waiting")) or not worker.is_alive(),
                timeout=20,
                report=lambda: _start_detection_report(
                    settings,
                    port,
                    client=client,
                    progress_path=stub.parent / STUB_PROGRESS_NAME,
                ),
            )
            seen.append(client.start_state())
            worker.join(timeout=30)
        finally:
            # Let ensure_service finish first: terminating its child from
            # under it leaves the worker polling a cleared process.
            worker.join(timeout=35)
            client._terminate_spawned_child()
        assert outcome.get("ok") is True, outcome
        return seen, bool(seen and seen[0].get("updating"))

    # E4: a missing database (fresh install) is waiting, never "updating".
    fresh_waiting, updating_when_missing = observe(tmp_path / "fresh" / "spend.db")
    assert fresh_waiting[0]["waiting"] is True
    assert updating_when_missing is False

    # Existing schema-13 database: waiting and updating.
    behind_db = tmp_path / "behind" / "spend.db"
    _make_v13_database(behind_db, rows=100)
    behind, updating_when_behind = observe(behind_db)
    assert behind[0]["waiting"] is True
    assert updating_when_behind is True

    current = tmp_path / "current" / "spend.db"
    current.parent.mkdir(parents=True, exist_ok=True)
    db.initialize(current)
    assert db.schema_is_behind(current) is False
    waiting, updating_when_current = observe(current)
    assert waiting[0]["waiting"] is True
    assert updating_when_current is False


def test_schema_is_behind_distinguishes_fresh_install_from_upgrade(tmp_path: Path) -> None:
    """E4: protective starting signal counts missing/empty DBs; updating requires older stored schema."""
    missing = tmp_path / "missing.db"
    assert db.schema_is_behind(missing) is True
    assert db.schema_is_behind(missing, require_stored=True) is False

    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    assert db.schema_is_behind(empty) is True
    assert db.schema_is_behind(empty, require_stored=True) is False

    v13 = tmp_path / "v13.db"
    _make_v13_database(v13, rows=10)
    assert db.schema_is_behind(v13) is True
    assert db.schema_is_behind(v13, require_stored=True) is True

    v14 = tmp_path / "v14.db"
    db.initialize(v14)
    assert db.schema_is_behind(v14) is False
    assert db.schema_is_behind(v14, require_stored=True) is False

    newer = tmp_path / "newer.db"
    db.initialize(newer)
    with sqlite3.connect(newer) as conn:
        conn.execute(
            "UPDATE app_meta SET value=? WHERE key='schema_version'",
            (str(db.SCHEMA_VERSION + 1),),
        )
    assert db.schema_is_behind(newer) is False
    assert db.schema_is_behind(newer, require_stored=True) is False


def test_a_verified_service_without_startup_work_keeps_today_fallback(
    tmp_path: Path, stub_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3: a verified listener that is not upgrading anything must not be waited for."""
    settings = make_settings(tmp_path / "data" / "spend.db")
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    db.initialize(settings.database_path)
    stub = _write_stub(tmp_path)
    port = _free_port()
    env = dict(
        _stub_env(tmp_path),
        BURNRATE_TEST_START_DELAY="30",
        BURNRATE_TEST_HOLD_LOCK="0",
    )
    running = subprocess.Popen(
        [sys.executable, "-I", str(stub), "--port", str(port)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    fallback_port = _free_port()
    monkeypatch.setattr(native_desktop, "FALLBACK_PORT_START", fallback_port)
    monkeypatch.setattr(native_desktop, "FALLBACK_PORT_END", fallback_port)
    monkeypatch.setattr(
        NativeClient,
        "_is_loopback_port_available",
        staticmethod(lambda candidate: candidate == fallback_port),
    )
    monkeypatch.setenv("BURNRATE_TEST_START_DELAY", "0")
    spawns: list[list[str]] = []

    def popen(cmd, **kwargs):
        if _is_service_spawn(cmd):
            spawns.append(list(cmd))
        return REAL_POPEN(_stub_command(list(cmd), stub, fallback_port), **kwargs)

    monkeypatch.setattr(native_desktop.subprocess, "Popen", popen)
    run_dir = settings.database_path.parent / "run"
    client = NativeClient(settings, port=port, allow_port_fallback=True)
    starting_pid = None
    try:
        _wait_for_or_explain(
            lambda: service.read_pid(run_dir / service.PID_NAME) is not None,
            timeout=20,
            report=lambda: _start_detection_report(
                settings,
                port,
                client=client,
                proc=running,
                progress_path=stub.parent / STUB_PROGRESS_NAME,
            ),
        )
        starting_pid = service.read_pid(run_dir / service.PID_NAME)
        assert service.read_port(run_dir / service.PORT_NAME) == port
        assert native_desktop._pid_is_verified_burnrate_service(starting_pid), (
            _start_detection_report(
                settings,
                port,
                client=client,
                proc=running,
                progress_path=stub.parent / STUB_PROGRESS_NAME,
            )
        )
        assert db_lock.is_held(settings.database_path) is False
        assert db.schema_is_behind(settings.database_path) is False
        # Verified listener, no start-up work: not "starting", so today's fallback runs.
        assert client._service_is_starting_on(port) is False
        client.ensure_service()
        assert client.port == fallback_port
        assert len(spawns) == 1
    finally:
        client._terminate_spawned_child()
        fallback_pid = service.read_pid(run_dir / service.PID_NAME)
        if fallback_pid is not None and fallback_pid != starting_pid:
            native_desktop._terminate_verified_pid(fallback_pid, timeout=5.0)
        if starting_pid is not None:
            native_desktop._terminate_verified_pid(starting_pid, timeout=5.0)
        running.kill()
        running.wait(timeout=30)


def test_slow_foreign_listener_still_falls_back(
    tmp_path: Path, stub_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T2: a listener that is not our verified child is still treated as foreign."""
    settings = make_settings(tmp_path / "data" / "spend.db")
    stub = _write_stub(tmp_path)
    monkeypatch.setenv("BURNRATE_TEST_START_DELAY", "0")
    fallback_port = _free_port()
    monkeypatch.setattr(native_desktop, "FALLBACK_PORT_START", fallback_port)
    monkeypatch.setattr(native_desktop, "FALLBACK_PORT_END", fallback_port)
    monkeypatch.setattr(
        NativeClient,
        "_is_loopback_port_available",
        staticmethod(lambda candidate: candidate == fallback_port),
    )

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    foreign_port = listener.getsockname()[1]
    spawns: list[list[str]] = []

    def popen(cmd, **kwargs):
        if _is_service_spawn(cmd):
            spawns.append(list(cmd))
        return REAL_POPEN(_stub_command(list(cmd), stub, fallback_port), **kwargs)

    monkeypatch.setattr(native_desktop.subprocess, "Popen", popen)
    client = NativeClient(settings, port=foreign_port, allow_port_fallback=True)
    try:
        client.ensure_service()
    finally:
        listener.close()
        client._terminate_spawned_child()

    assert len(spawns) == 1, spawns
    assert client.port == fallback_port
    assert spawns[0][spawns[0].index("--port") + 1] == str(fallback_port)


def test_a_live_pid_file_for_a_non_burnrate_process_is_not_a_starting_service(
    tmp_path: Path, stub_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh pid/port file only counts when the process is a verified BURNRATE service."""
    settings = make_settings(tmp_path / "data" / "spend.db")
    port = _free_port()
    run_dir = settings.database_path.parent / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    service.write_port(port, run_dir / service.PORT_NAME)
    sleeper = subprocess.Popen(
        [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        service.write_pid(run_dir / service.PID_NAME)
        # The pid file names this live process, not the sleeper.
        client = NativeClient(settings, port=port, allow_port_fallback=True)
        assert client._service_is_starting_on(port) is False
        (run_dir / service.PID_NAME).write_text(str(sleeper.pid), encoding="ascii")
        assert client._service_is_starting_on(port) is False
    finally:
        sleeper.kill()
        sleeper.wait(timeout=30)


def test_health_check_reads_the_key_the_service_just_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first start creates the local key after the upgrade; a keyless request must retry."""
    from spend_app.error_codes import HUB_PROTOCOL_VERSION
    from spend_app.local_access import read_local_key as real_read_local_key

    settings = make_settings(tmp_path / "data" / "spend.db")
    run_dir = settings.database_path.parent / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    service.write_port(port, run_dir / service.PORT_NAME)
    service.write_pid(run_dir / service.PID_NAME)

    class Response:
        def __init__(self, status, payload):
            self.status_code = status
            self._payload = payload

        def json(self):
            return self._payload

    payload = {
        "application": "burnrate",
        "status": "ok",
        "pid": 4242,
        "protocolVersion": HUB_PROTOCOL_VERSION,
    }

    class KeyClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            auth = (kwargs.get("headers") or {}).get("Authorization")
            if "?supervisor=1" in url:
                if auth != "Bearer k1":
                    return Response(401, {})
                return Response(200, payload)
            if url.endswith("/healthz"):
                return Response(200, {"application": "burnrate", "status": "ok"})
            if url.endswith("/api/hub/info"):
                return Response(
                    200, {"service": "burnrate", "protocolVersion": HUB_PROTOCOL_VERSION}
                )
            raise AssertionError(url)

    monkeypatch.setattr(native_desktop.httpx, "Client", KeyClient)
    monkeypatch.setattr(native_desktop, "_pid_is_verified_burnrate_service", lambda _pid: True)
    monkeypatch.setattr(native_desktop, "_pid_bind_host_allows_ipv4_loopback", lambda _pid: True)
    keys = iter([None, "k1"])
    monkeypatch.setattr(
        "spend_app.local_access.read_local_key", lambda _db: next(keys, "k1")
    )
    assert real_read_local_key is not None
    client = NativeClient(settings, port=port)
    assert client._health_check(port) is True

    # A listener that keeps refusing without its own key stays foreign.
    monkeypatch.setattr(
        "spend_app.local_access.read_local_key", lambda _db: None
    )
    with pytest.raises(DesktopError, match="Another service"):
        client._health_check(port)


def test_401_retry_never_sends_bearer_to_non_burnrate_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E1: a listener answering 401 to everything must never receive Authorization on retry."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from spend_app.local_access import ensure_local_key, key_path

    settings = make_settings(tmp_path / "data" / "spend.db")
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    received: list[tuple[str, str | None]] = []

    class Foreign401Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append((self.path, self.headers.get("Authorization")))
            # Simulate the key file appearing after the initial keyless probe.
            if not key_path(settings.database_path).exists():
                ensure_local_key(settings.database_path)
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Foreign401Handler)
    server.daemon_threads = True
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = NativeClient(settings, port=port)
    try:
        # 1) No ownership files: neither _read_supervisor_pid nor _health_check_pid sends Bearer.
        assert client._read_supervisor_pid(port) is None
        assert received, "expected at least one request"
        assert all(auth is None for _, auth in received), received

        received.clear()
        key_path(settings.database_path).unlink(missing_ok=True)
        with pytest.raises(DesktopError, match="Another service"):
            client._health_check_pid(port)
        assert received, "expected at least one request"
        assert all(auth is None for _, auth in received), received

        # 2) Even if pid/port files look verified, the unauthenticated BURNRATE probe
        # fails on the 401 /healthz answer so Authorization is still never sent.
        run_dir = settings.database_path.parent / "run"
        run_dir.mkdir(parents=True, exist_ok=True)
        service.write_port(port, run_dir / service.PORT_NAME)
        (run_dir / service.PID_NAME).write_text("4242", encoding="ascii")
        monkeypatch.setattr(native_desktop, "_pid_is_verified_burnrate_service", lambda pid: pid == 4242)
        monkeypatch.setattr(native_desktop, "_pid_bind_host_allows_ipv4_loopback", lambda pid: pid == 4242)
        monkeypatch.setattr(
            native_desktop,
            "_windows_pid_listens_on_ipv4_loopback_port",
            lambda pid, p: pid == 4242 and p == port,
        )

        received.clear()
        key_path(settings.database_path).unlink(missing_ok=True)
        assert client._read_supervisor_pid(port) is None
        assert received and all(auth is None for _, auth in received), received

        received.clear()
        key_path(settings.database_path).unlink(missing_ok=True)
        with pytest.raises(DesktopError, match="Another service"):
            client._health_check_pid(port)
        assert received and all(auth is None for _, auth in received), received
    finally:
        server.shutdown()
        server.server_close()


def test_401_retry_happy_path_real_listener_returns_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E1 happy path: our verified service creates the key late, one retry returns pid."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from spend_app.error_codes import HUB_PROTOCOL_VERSION
    from spend_app.local_access import ensure_local_key, key_path

    settings = make_settings(tmp_path / "data" / "spend.db")
    run_dir = settings.database_path.parent / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    received: list[tuple[str, str | None]] = []
    expected_key = {"value": None}

    class OwnServiceHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            auth = self.headers.get("Authorization")
            received.append((self.path, auth))
            if self.path == "/healthz":
                body = json.dumps({"application": "burnrate", "status": "ok"}).encode()
                status = 200
            elif self.path == "/api/hub/info":
                body = json.dumps(
                    {"service": "burnrate", "protocolVersion": HUB_PROTOCOL_VERSION}
                ).encode()
                status = 200
            elif self.path == "/healthz?supervisor=1":
                if expected_key["value"] is None:
                    expected_key["value"] = ensure_local_key(settings.database_path)
                    body = b""
                    status = 401
                elif auth == f"Bearer {expected_key['value']}":
                    body = json.dumps(
                        {
                            "application": "burnrate",
                            "status": "ok",
                            "pid": 4242,
                            "protocolVersion": HUB_PROTOCOL_VERSION,
                        }
                    ).encode()
                    status = 200
                else:
                    body = b""
                    status = 401
            else:
                body = b""
                status = 404
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), OwnServiceHandler)
    server.daemon_threads = True
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    service.write_port(port, run_dir / service.PORT_NAME)
    (run_dir / service.PID_NAME).write_text("4242", encoding="ascii")
    monkeypatch.setattr(native_desktop, "_pid_is_verified_burnrate_service", lambda pid: pid == 4242)
    monkeypatch.setattr(native_desktop, "_pid_bind_host_allows_ipv4_loopback", lambda pid: pid == 4242)
    monkeypatch.setattr(
        native_desktop,
        "_windows_pid_listens_on_ipv4_loopback_port",
        lambda pid, p: pid == 4242 and p == port,
    )
    client = NativeClient(settings, port=port)
    try:
        assert client._read_supervisor_pid(port) == 4242
        supervisor_auths = [
            auth for path, auth in received if path == "/healthz?supervisor=1"
        ]
        assert supervisor_auths == [None, f"Bearer {expected_key['value']}"]

        received.clear()
        expected_key["value"] = None
        key_path(settings.database_path).unlink(missing_ok=True)
        assert client._health_check_pid(port) == 4242
        supervisor_auths = [
            auth for path, auth in received if path == "/healthz?supervisor=1"
        ]
        assert supervisor_auths == [None, f"Bearer {expected_key['value']}"]
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# The start-up lock is the signal, and probing it must be harmless
# ---------------------------------------------------------------------------


def test_lock_probe_sees_a_held_startup_lock(tmp_path: Path) -> None:
    path = tmp_path / "spend.db"
    db.initialize(path)
    assert db_lock.is_held(path) is False
    with db_lock.exclusive(path):
        assert db_lock.is_held(path) is True
    assert db_lock.is_held(path) is False
    assert db_lock.is_held(tmp_path / "missing.db") is False


def test_lock_probe_cannot_break_a_starting_service(tmp_path: Path) -> None:
    """A probe holds the same byte range for microseconds; ``initialize`` just retries."""
    path = tmp_path / "spend.db"
    _make_v13_database(path, rows=2000)
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", "from pathlib import Path; import sys; from spend_app.db import initialize; initialize(Path(sys.argv[1]))", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    probes: list[bool] = []
    try:
        # Hold the lock while the child wants it, then release: it retries every 20 ms.
        with db_lock.exclusive(path):
            time.sleep(0.3)
        deadline = time.monotonic() + 60
        while child.poll() is None and time.monotonic() < deadline:
            probes.append(db_lock.is_held(path))
            time.sleep(0.02)
        code = child.wait(timeout=60)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=30)
    assert code == 0, child.stderr.read().decode("utf-8", "replace")
    assert probes, "the probe never ran while the child was initializing"
    assert _schema_version(path) == db.SCHEMA_VERSION


def test_lock_probe_closes_handle_on_every_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E3: db_lock.is_held must close its file handle even if _try_lock raises."""
    import builtins

    path = tmp_path / "spend.db"
    db.initialize(path)
    with db_lock.exclusive(path):
        pass
    lock_file = Path(f"{path}{db_lock.SUFFIX}")
    assert lock_file.exists()

    opened: list = []
    real_open = builtins.open

    def tracking_open(file, mode="r", *args, **kwargs):
        handle = real_open(file, mode, *args, **kwargs)
        if Path(file) == lock_file and mode == "r+b":
            opened.append(handle)
        return handle

    monkeypatch.setattr(builtins, "open", tracking_open)

    # 1) Lock free (_try_lock returns True)
    assert db_lock.is_held(path) is False
    assert len(opened) == 1 and opened[-1].closed

    # 2) Lock held (_try_lock returns False)
    with db_lock.exclusive(path):
        assert db_lock.is_held(path) is True
        assert len(opened) == 2 and opened[-1].closed

    # 3) _try_lock raises OSError
    monkeypatch.setattr(
        db_lock, "_try_lock", lambda _handle: (_ for _ in ()).throw(OSError("probe error"))
    )
    assert db_lock.is_held(path) is False
    assert len(opened) == 3 and opened[-1].closed

    # On Windows, an unclosed handle blocks unlinking the lock file.
    lock_file.unlink()
    assert not lock_file.exists()


# ---------------------------------------------------------------------------
# T3: killing the service during the 13->14 upgrade is safe
# ---------------------------------------------------------------------------

SLOW_INIT = '''
import os, sys, time
sys.path.insert(0, os.environ["BURNRATE_TEST_REPO"])
from pathlib import Path
from spend_app import db

marker = Path(sys.argv[2])
original = db.migrate_release_a


def slow_step(connection):
    # Stand-in for a big database: hold the upgrade transaction open so the test
    # can kill this process in the middle of the 13->14 schema work.
    marker.write_text("in", encoding="ascii")
    time.sleep(30)
    return original(connection)


db.migrate_release_a = slow_step
db.initialize(Path(sys.argv[1]))
print("done", flush=True)
'''


def _schema_version(path: Path) -> int:
    with sqlite3.connect(path) as connection:
        return int(
            connection.execute(
                "SELECT value FROM app_meta WHERE key='schema_version'"
            ).fetchone()[0]
        )


def _quick_check(path: Path) -> str:
    with sqlite3.connect(path) as connection:
        return connection.execute("PRAGMA quick_check").fetchone()[0]


IDENTITY_KEYS = (
    "SELECT COUNT(*) FROM app_meta WHERE key LIKE 'usage.identity.v1:%'"
    " OR key LIKE 'usage.alias.v1:%'"
)


def _make_v13_database(path: Path, rows: int = 4000) -> list[str]:
    """A schema-13 database: identity records in app_meta, no usage_keys table."""
    path.parent.mkdir(parents=True, exist_ok=True)
    db.initialize(path)
    keys = []
    with sqlite3.connect(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        batch = []
        for index in range(rows):
            digest = f"{index:064x}"
            if index % 3:
                key = f"usage.identity.v1:claude:{digest}"
                value = json.dumps({"at": "2026-12-01T00:00:00Z", "value": digest})
            else:
                key = f"usage.alias.v1:codex:{digest}"
                value = json.dumps({"at": "2026-12-01T00:00:00Z"})
            keys.append(key)
            batch.append((key, value))
        connection.executemany("INSERT INTO app_meta(key, value) VALUES(?, ?)", batch)
        for marker in (
            db.USAGE_KEYS_MARKER,
            db.USAGE_KEYS_COMPACT_MARKER,
            db.USAGE_KEYS_COMPACT_CURSOR_KEY,
            db.USAGE_KEYS_COMPACT_RECLAIMED_KEY,
            db.USAGE_KEYS_COMPACT_ATTEMPT_KEY,
        ):
            connection.execute("DELETE FROM app_meta WHERE key=?", (marker,))
        connection.execute("DROP TABLE IF EXISTS usage_keys")
        connection.execute("UPDATE app_meta SET value='13' WHERE key='schema_version'")
    return keys


def test_killing_the_upgrade_keeps_schema_13_and_the_next_start_migrates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6: a service killed inside ``initialize()`` leaves 13 plus a healthy file."""
    monkeypatch.setenv("BURNRATE_TEST_REPO", str(ROOT))
    path = tmp_path / "spend.db"
    marker = tmp_path / "inside-upgrade"
    keys = _make_v13_database(path)
    assert _schema_version(path) == 13

    child = subprocess.Popen(
        [sys.executable, "-I", "-c", SLOW_INIT, str(path), str(marker)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(os.environ),
    )
    try:
        assert _wait_for(marker.is_file), "the child never entered the upgrade"
    finally:
        child.kill()
        child.wait(timeout=30)

    assert _schema_version(path) == 13
    assert _quick_check(path) == "ok"
    with sqlite3.connect(path) as connection:
        assert connection.execute(IDENTITY_KEYS).fetchone()[0] == len(keys)

    # The next start finishes the upgrade on its own.
    db._clear_database_caches(path)
    db.initialize(path)
    assert _schema_version(path) == db.SCHEMA_VERSION
    assert _quick_check(path) == "ok"
    assert db.migrate_usage_keys_step(path, limit=10000) == len(keys)
    with sqlite3.connect(path) as connection:
        assert connection.execute(IDENTITY_KEYS).fetchone()[0] == 0
        moved = connection.execute("SELECT COUNT(*) FROM usage_keys").fetchone()[0]
    assert moved == len(keys)


def test_a_failed_upgrade_batch_rolls_back_every_row(tmp_path: Path) -> None:
    """The batch that moves identity records commits rows and deletes together."""
    path = tmp_path / "spend.db"
    keys = _make_v13_database(path, rows=600)
    calls = {"n": 0}
    real_encode = db.encode_usage_value

    def failing_encode(value):
        calls["n"] += 1
        if calls["n"] == 5:
            raise RuntimeError("simulated crash mid-batch")
        return real_encode(value)

    original = db.encode_usage_value
    db.encode_usage_value = failing_encode
    try:
        with pytest.raises(RuntimeError):
            db.migrate_usage_keys_step(path, limit=100)
    finally:
        db.encode_usage_value = original

    assert _schema_version(path) == 13
    assert _quick_check(path) == "ok"
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM usage_keys").fetchone()[0] == 0
        assert connection.execute(IDENTITY_KEYS).fetchone()[0] == len(keys)

    db._clear_database_caches(path)
    assert db.migrate_usage_keys_step(path, limit=10000) == len(keys)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM usage_keys").fetchone()[0] == len(keys)


# ---------------------------------------------------------------------------
# R3: the old 45 s attempt deadline must not abandon our own starting child
# ---------------------------------------------------------------------------


def test_a_first_start_more_than_45_seconds_keeps_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path / "data" / "spend.db")
    clock = [1000.0]
    monkeypatch.setattr(native_desktop.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(native_desktop.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    class SlowProc:
        pid = 4321

        def poll(self):
            return None

    spawns: list[list[str]] = []

    def popen(cmd, **kwargs):
        spawns.append(list(cmd))
        return SlowProc()

    def health(_port):
        clock[0] += 2.0  # every attempt spends the 2 s health timeout
        return clock[0] - 1000.0 >= 50.0

    monkeypatch.setattr(native_desktop.subprocess, "Popen", popen)
    monkeypatch.setattr(NativeClient, "_adopt_recorded_port", lambda self: False)
    # Not starting before the spawn (the entry check must not short-circuit), starting
    # while the spawned child is alive: that is what a first start looks like.
    monkeypatch.setattr(NativeClient, "_service_is_starting_on", lambda self, port: bool(spawns))
    client = NativeClient(settings, port=17331, allow_port_fallback=True)
    monkeypatch.setattr(client, "_health_check", health)

    client.ensure_service()
    assert client.port == 17331
    assert len(spawns) == 1
    assert clock[0] - 1000.0 >= 50.0


# ---------------------------------------------------------------------------
# R4: the watchdog must not restart a service that is really starting
# ---------------------------------------------------------------------------


def _watchdog_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    schema: int,
    lock: bool,
    pid_age_seconds: float = 0.0,
) -> dict:
    from spend_app import watchdog

    data_root = tmp_path / "data"
    (data_root / "run").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(data_root))
    monkeypatch.delenv("SPEND_DATABASE_PATH", raising=False)
    monkeypatch.delenv("BURNRATE_PORT", raising=False)
    database = data_root / "spend.db"
    db.initialize(database)
    if schema != db.SCHEMA_VERSION:
        with sqlite3.connect(database) as connection:
            connection.execute(
                "UPDATE app_meta SET value=? WHERE key='schema_version'", (str(schema),)
            )
    service.write_port(17331)
    service.write_pid()
    if pid_age_seconds:
        old = time.time() - pid_age_seconds
        os.utime(data_root / "run" / service.PID_NAME, (old, old))
    monkeypatch.setattr(native_desktop, "_pid_is_verified_burnrate_service", lambda _pid: True)
    monkeypatch.setattr(native_desktop, "_pid_bind_host_allows_ipv4_loopback", lambda _pid: True)
    monkeypatch.setattr(
        native_desktop, "_windows_pid_listens_on_ipv4_loopback_port", lambda _pid, _port: True
    )
    restarts: list[int] = []

    def restart():
        restarts.append(1)
        return True, "restarted"

    def check() -> dict:
        outcome = watchdog.check_once(
            port=17331,
            sleep=lambda _seconds: None,
            probe_fn=lambda port, token=None: (False, "down (ReadTimeout)"),
            restart_fn=restart,
        )
        return {"outcome": outcome, "restarts": len(restarts)}

    if lock:
        with db_lock.exclusive(database):
            return check()
    return check()


def test_watchdog_leaves_a_service_that_is_upgrading_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Schema behind (upgrade pending) and the lock held: starting.
    assert _watchdog_case(tmp_path, monkeypatch, schema=db.SCHEMA_VERSION - 1, lock=True) == {
        "outcome": "starting",
        "restarts": 0,
    }
    # Current schema but the lock held: initialize is still running.
    assert _watchdog_case(
        tmp_path / "lock-only", monkeypatch, schema=db.SCHEMA_VERSION, lock=True
    ) == {"outcome": "starting", "restarts": 0}
    # Schema behind, lock not yet taken: an upgrade is pending.
    assert _watchdog_case(
        tmp_path / "behind", monkeypatch, schema=db.SCHEMA_VERSION - 1, lock=False
    ) == {"outcome": "starting", "restarts": 0}


def test_watchdog_still_restarts_a_service_that_is_not_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No lock, schema current: a hung service keeps today's restart."""
    assert _watchdog_case(tmp_path, monkeypatch, schema=db.SCHEMA_VERSION, lock=False) == {
        "outcome": "restarted",
        "restarts": 1,
    }
    # A stale pid file is never a start, even while a lock is held elsewhere.
    assert _watchdog_case(
        tmp_path / "old",
        monkeypatch,
        schema=db.SCHEMA_VERSION - 1,
        lock=True,
        pid_age_seconds=3600,
    ) == {"outcome": "restarted", "restarts": 1}


# ---------------------------------------------------------------------------
# E2: settle period between "upgrade finished" and "health answers"
# ---------------------------------------------------------------------------


def test_spawn_settle_survives_gap_after_lock_release(
    tmp_path: Path, stub_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2(a): after lock release + schema 14, health delay > 2.25s stays on 1 spawn and port."""
    settings = make_settings(tmp_path / "data" / "spend.db")
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    db.initialize(settings.database_path)
    stub = _write_stub(tmp_path)
    port = _free_port()
    monkeypatch.setenv("BURNRATE_TEST_START_DELAY", "2.5")
    monkeypatch.setenv("BURNRATE_TEST_POST_LOCK_DELAY", "2.5")
    spawns: list[list[str]] = []

    def popen(cmd, **kwargs):
        if _is_service_spawn(cmd):
            spawns.append(list(cmd))
        return REAL_POPEN(_stub_command(list(cmd), stub, port), **kwargs)

    monkeypatch.setattr(native_desktop.subprocess, "Popen", popen)
    client = NativeClient(settings, port=port, allow_port_fallback=True)
    try:
        started = time.monotonic()
        client.ensure_service()
        elapsed = time.monotonic() - started
    finally:
        client._terminate_spawned_child()

    assert len(spawns) == 1, spawns
    assert client.port == port
    assert elapsed >= 4.5


def test_spawn_settle_survives_gap_past_shrunk_overall_deadline(
    tmp_path: Path, stub_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2(b): start-up longer than overall_deadline + post-lock gap stays healthy."""
    settings = make_settings(tmp_path / "data" / "spend.db")
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    db.initialize(settings.database_path)
    stub = _write_stub(tmp_path)
    port = _free_port()
    monkeypatch.setattr(native_desktop, "SERVICE_START_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setenv("BURNRATE_TEST_START_DELAY", "3.0")
    monkeypatch.setenv("BURNRATE_TEST_POST_LOCK_DELAY", "2.5")
    spawns: list[list[str]] = []

    def popen(cmd, **kwargs):
        if _is_service_spawn(cmd):
            spawns.append(list(cmd))
        return REAL_POPEN(_stub_command(list(cmd), stub, port), **kwargs)

    monkeypatch.setattr(native_desktop.subprocess, "Popen", popen)
    client = NativeClient(settings, port=port, allow_port_fallback=True)
    try:
        started = time.monotonic()
        client.ensure_service()
        elapsed = time.monotonic() - started
    except DesktopError as exc:
        raise AssertionError(
            "ensure_service gave up waiting for its starting child:\n"
            + _start_detection_report(
                settings,
                port,
                client=client,
                progress_path=stub.parent / STUB_PROGRESS_NAME,
            )
        ) from exc
    finally:
        client._terminate_spawned_child()

    assert len(spawns) == 1, spawns
    assert client.port == port
    assert elapsed >= 5.0


def test_entry_wait_survives_gap_without_spawning(
    tmp_path: Path, stub_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2(c): _wait_for_starting_service across the post-lock gap returns True and spawns nothing."""
    settings = make_settings(tmp_path / "data" / "spend.db")
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    db.initialize(settings.database_path)
    stub = _write_stub(tmp_path)
    port = _free_port()
    env = dict(
        _stub_env(tmp_path),
        BURNRATE_TEST_START_DELAY="1.5",
        BURNRATE_TEST_POST_LOCK_DELAY="2.5",
    )
    proc = REAL_POPEN(
        [sys.executable, "-I", str(stub), "--port", str(port)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    spawns: list[list[str]] = []

    def _no_spawn(cmd, **kwargs):
        # Record (and fail the spawns == [] assert) only a service spawn;
        # anything else, like the macOS ``ps`` probe, must really run.
        if _is_service_spawn(cmd):
            spawns.append(list(cmd))
            return REAL_POPEN(_stub_command(list(cmd), stub, port), **kwargs)
        return REAL_POPEN(cmd, **kwargs)

    monkeypatch.setattr(native_desktop.subprocess, "Popen", _no_spawn)
    client = NativeClient(settings, port=port, allow_port_fallback=True)
    try:
        _wait_for_or_explain(
            lambda: client._service_is_starting_on(port),
            timeout=20,
            report=lambda: _start_detection_report(
                settings,
                port,
                client=client,
                proc=proc,
                progress_path=stub.parent / STUB_PROGRESS_NAME,
            ),
        )
        started = time.monotonic()
        assert client._wait_for_starting_service(port) is True
        elapsed = time.monotonic() - started
        assert elapsed >= 3.0
        assert spawns == []
    finally:
        proc.kill()
        proc.wait(timeout=30)


def test_settle_ends_immediately_when_starting_pid_dies(
    tmp_path: Path, stub_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2: if the identified starting PID dies during settle, today's behaviour resumes at once."""
    settings = make_settings(tmp_path / "data" / "spend.db")
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    db.initialize(settings.database_path)
    stub = _write_stub(tmp_path)
    port = _free_port()

    # 1) _wait_for_starting_service returns False at once when the PID dies mid-settle.
    env = dict(
        _stub_env(tmp_path),
        BURNRATE_TEST_START_DELAY="1.5",
        BURNRATE_TEST_POST_LOCK_DELAY="20.0",
    )
    proc = REAL_POPEN(
        [sys.executable, "-I", str(stub), "--port", str(port)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    client = NativeClient(settings, port=port, allow_port_fallback=True)
    result: dict = {}

    def waiter() -> None:
        result["value"] = client._wait_for_starting_service(port)

    worker = threading.Thread(target=waiter)
    try:
        _wait_for_or_explain(
            lambda: client._service_is_starting_on(port),
            timeout=20,
            report=lambda: _start_detection_report(
                settings,
                port,
                client=client,
                proc=proc,
                progress_path=stub.parent / STUB_PROGRESS_NAME,
            ),
        )
        worker.start()
        assert _wait_for(lambda: not client._service_is_starting_on(port), timeout=20)
        killed_at = time.monotonic()
        proc.kill()
        proc.wait(timeout=30)
        worker.join(timeout=10)
        end_elapsed = time.monotonic() - killed_at
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
    assert not worker.is_alive()
    assert result.get("value") is False
    assert end_elapsed < 5.0, f"settle waited {end_elapsed:.2f}s after PID died"

    # 2) Spawn loop also ends at once rather than waiting 30 s when the child dies mid-settle.
    port2 = _free_port()
    fallback_port = _free_port()
    monkeypatch.setattr(native_desktop, "FALLBACK_PORT_START", fallback_port)
    monkeypatch.setattr(native_desktop, "FALLBACK_PORT_END", fallback_port)
    monkeypatch.setattr(native_desktop, "SERVICE_START_TIMEOUT_SECONDS", 3.0)
    monkeypatch.setenv("BURNRATE_TEST_START_DELAY", "1.5")
    monkeypatch.setenv("BURNRATE_TEST_POST_LOCK_DELAY", "2.5")
    monkeypatch.setenv("BURNRATE_TEST_EXIT_AFTER_LOCK", "1")
    monkeypatch.setattr(
        native_desktop.subprocess,
        "Popen",
        lambda cmd, **kw: REAL_POPEN(_stub_command(list(cmd), stub, port2), **kw),
    )
    client2 = NativeClient(settings, port=port2, allow_port_fallback=True)
    started = time.monotonic()
    with pytest.raises(DesktopError):
        client2.ensure_service()
    spawn_elapsed = time.monotonic() - started
    assert spawn_elapsed < 8.0, f"settle waited {spawn_elapsed:.2f}s after child died"


def test_watchdog_settles_across_gap_and_restarts_if_pid_dies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2(e): watchdog.check_once settles across the post-lock gap for the same PID."""
    from spend_app import watchdog

    data_root = tmp_path / "data"
    (data_root / "run").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(data_root))
    monkeypatch.delenv("SPEND_DATABASE_PATH", raising=False)
    monkeypatch.delenv("BURNRATE_PORT", raising=False)
    database = data_root / "spend.db"
    db.initialize(database)
    service.write_port(17331)
    service.write_pid()

    pid_alive = {"value": True}
    monkeypatch.setattr(
        native_desktop,
        "_pid_is_verified_burnrate_service",
        lambda _pid: pid_alive["value"],
    )
    monkeypatch.setattr(native_desktop, "_pid_bind_host_allows_ipv4_loopback", lambda _pid: True)
    monkeypatch.setattr(
        native_desktop, "_windows_pid_listens_on_ipv4_loopback_port", lambda _pid, _port: True
    )

    clock = [100.0]
    monkeypatch.setattr(watchdog.time, "monotonic", lambda: clock[0])

    def fake_sleep(seconds: float) -> None:
        clock[0] += seconds

    # Case 1: lock held at probe 1, released during sleep(CONFIRM_DELAY_SECONDS),
    # probe 2 hits the gap (False), probe 3 during settle answers healthy -> recovered!
    probe_calls = {"n": 0}
    restarts: list[int] = []

    def probe_gap(_port, token=None):
        probe_calls["n"] += 1
        if probe_calls["n"] == 1:
            return False, "down (TimeoutError)"
        if probe_calls["n"] == 2:
            return False, "down (TimeoutError)"
        return True, "ok"

    monkeypatch.setattr(
        db_lock, "is_held", lambda _p: probe_calls["n"] == 1
    )
    outcome = watchdog.check_once(
        port=17331,
        sleep=fake_sleep,
        probe_fn=probe_gap,
        restart_fn=lambda: (restarts.append(1) or True, "restarted"),
    )
    assert outcome == "recovered"
    assert restarts == []
    assert probe_calls["n"] == 3

    # Case 2: PID dies during settle -> restarts immediately.
    probe_calls["n"] = 0
    restarts.clear()
    clock[0] = 100.0

    def probe_dead(_port, token=None):
        probe_calls["n"] += 1
        if probe_calls["n"] == 2:
            pid_alive["value"] = False
        return False, "down (ConnectionRefusedError)"

    outcome2 = watchdog.check_once(
        port=17331,
        sleep=fake_sleep,
        probe_fn=probe_dead,
        restart_fn=lambda: (restarts.append(1) or True, "restarted"),
    )
    assert outcome2 == "restarted"
    assert len(restarts) == 1

    # Case 3: PID stays alive, settle expires with no health -> restarts after settle.
    probe_calls["n"] = 0
    restarts.clear()
    pid_alive["value"] = True
    clock[0] = 100.0
    outcome3 = watchdog.check_once(
        port=17331,
        sleep=fake_sleep,
        probe_fn=lambda _p, token=None: (
            probe_calls.__setitem__("n", probe_calls["n"] + 1) or False,
            "down (TimeoutError)",
        ),
        restart_fn=lambda: (restarts.append(1) or True, "restarted"),
    )
    assert outcome3 == "restarted"
    assert len(restarts) == 1
    assert clock[0] >= 100.0 + watchdog.START_SETTLE_SECONDS


@pytest.mark.skipif(os.name != "nt", reason="PowerShell runtime script is Windows-only")
def test_ps1_wait_burnrate_health_settles_across_lock_release_gap(
    tmp_path: Path,
) -> None:
    """E2(d): Wait-BurnrateHealth survives lock release + short health gap for the same PID."""
    import shutil

    shell = shutil.which("powershell") or shutil.which("pwsh")
    if not shell:
        pytest.skip("PowerShell is not available")
    runtime = (ROOT / "scripts" / "BurnrateRuntime.ps1").read_text(encoding="utf-8")
    run_dir = tmp_path / "data" / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "burnrate.pid").write_text("4242\n", encoding="ascii")
    py_exe = str(tmp_path / "pythonw.exe")
    Path(py_exe).touch()

    harness = runtime + r"""
$script:BurnrateStartupSettleSeconds = 6
$script:pollTick = 0
$script:lockReleasedAt = 2
$script:healthAt = 4
$script:pidAlive = $true
function Get-BurnrateListeners {
    if ($script:pidAlive) {
        [pscustomobject]@{ OwningProcess = 4242; LocalAddress = '127.0.0.1'; LocalPort = [int]$script:BurnratePort }
    }
}
function Get-CimInstance {
    param($ClassName, $Filter)
    if ($script:pidAlive) {
        [pscustomobject]@{
            ProcessId = 4242
            CreationDate = [DateTime]::Now
            ExecutablePath = $env:BR_TEST_EXE
            CommandLine = ('"' + $env:BR_TEST_EXE + '" -I -m spend_app.service --port ' + $script:BurnratePort)
        }
    }
}
function Test-BurnrateLockHeld {
    param([string]$LockPath)
    return ($script:pollTick -le $script:lockReleasedAt)
}
function Test-BurnrateHealth {
    $script:pollTick++
    return ($script:pollTick -ge $script:healthAt)
}
Wait-BurnrateHealth -Seconds 1
Write-Output ("SETTLED:" + $script:pollTick)

# Now verify that if the starting PID disappears during settle, it throws promptly.
$script:pollTick = 0
$script:healthAt = 999
$script:pidAlive = $true
function Test-BurnrateHealth {
    $script:pollTick++
    if ($script:pollTick -ge 3) { $script:pidAlive = $false }
    return $false
}
try {
    Wait-BurnrateHealth -Seconds 1
    throw 'Expected timeout after PID disappeared'
} catch {
    Write-Output ("DIED:" + $script:pollTick + ":" + $_.Exception.Message)
}
"""
    script_path = tmp_path / "test_wait.ps1"
    script_path.write_text(harness, encoding="utf-8")
    env = {
        **os.environ,
        "BURNRATE_DATA_ROOT": str(tmp_path / "data"),
        "BURNRATE_PORT": "17499",
        "BURNRATE_PYTHON": py_exe,
        "BR_TEST_EXE": py_exe,
    }
    completed = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(script_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    assert any(line == "SETTLED:4" for line in lines), lines
    assert any(line.startswith("DIED:3:Timed out waiting") for line in lines), lines
