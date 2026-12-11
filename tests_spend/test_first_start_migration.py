"""The first start after a schema upgrade must not be killed by the window.

``service.serve()`` binds the port and writes ``run/burnrate.port`` and
``run/burnrate.pid`` before uvicorn loads the app; the 13->14 upgrade then runs
inside ``initialize()`` with no HTTP answer. The desktop health check times out
after 2 s, and treating that timeout as "another service is on the port" killed
the child mid-upgrade and walked the fallback ports forever.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from spend_app import db, native_desktop, service
from spend_app.native_desktop import NativeClient
from tests_spend.test_api import make_settings

ROOT = Path(__file__).resolve().parents[1]

# A stub service: it binds the port, writes the ownership files exactly like
# ``service.serve()``, then waits before answering /healthz. The wait stands in
# for the schema upgrade that runs between binding and the first answer.
STUB_SERVICE = '''
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.environ["BURNRATE_TEST_REPO"])
from spend_app import service
from spend_app.error_codes import HUB_PROTOCOL_VERSION

port = int(sys.argv[sys.argv.index("--port") + 1])
delay = float(os.environ.get("BURNRATE_TEST_START_DELAY", "0"))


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


service.ensure_directories()
server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
service.write_port(port)
service.write_pid()
time.sleep(delay)
server.serve_forever()
'''


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _write_stub(tmp_path: Path) -> Path:
    # ``spend_app/service.py`` is the script path BURNRATE's own service-cmdline check
    # accepts, so the stub is identified exactly like the real service is.
    folder = tmp_path / "spend_app"
    folder.mkdir(parents=True, exist_ok=True)
    stub = folder / "service.py"
    stub.write_text(STUB_SERVICE, encoding="utf-8")
    return stub


def _stub_command(cmd: list[str], stub: Path, port: int) -> list[str]:
    """Keep the spawn exactly as the client built it, only swapping the module."""
    assert cmd[1] == "-I" and cmd[2:4] == ["-m", "spend_app.service"], cmd
    return [cmd[0], "-I", str(stub), "--port", str(port)]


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
    real_popen = subprocess.Popen

    def popen(cmd, **kwargs):
        spawns.append(list(cmd))
        return real_popen(_stub_command(list(cmd), stub, port), **kwargs)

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
    real_popen = subprocess.Popen

    def popen(cmd, **kwargs):
        spawns.append(list(cmd))
        return real_popen(_stub_command(list(cmd), stub, fallback_port), **kwargs)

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


def _wait_until(predicate, timeout: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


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
        assert _wait_until(marker.is_file), "the child never entered the upgrade"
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
    assert _schema_version(path) == 14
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


def test_a_first_start_more_than_45_seconds_keeps_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3: the old 45 s attempt deadline must not abandon our own starting child."""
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
    monkeypatch.setattr(NativeClient, "_service_is_starting_on", lambda self, port: True)
    client = NativeClient(settings, port=17331, allow_port_fallback=True)
    monkeypatch.setattr(client, "_health_check", health)

    client.ensure_service()
    assert client.port == 17331
    assert len(spawns) == 1
    assert clock[0] - 1000.0 >= 50.0


# ---------------------------------------------------------------------------
# R4: the watchdog must not restart a service that is still starting
# ---------------------------------------------------------------------------


def _watchdog_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, fresh_pid_file: bool = True
) -> dict:
    from spend_app import watchdog

    data_root = tmp_path / "data"
    (data_root / "run").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(data_root))
    monkeypatch.delenv("BURNRATE_PORT", raising=False)
    service.write_port(17331)
    service.write_pid()
    if not fresh_pid_file:
        stale = time.time() - 3600
        os.utime(service.pid_file(), (stale, stale))
    monkeypatch.setattr(native_desktop, "_pid_is_verified_burnrate_service", lambda _pid: True)
    monkeypatch.setattr(native_desktop, "_pid_bind_host_allows_ipv4_loopback", lambda _pid: True)
    monkeypatch.setattr(
        native_desktop, "_windows_pid_listens_on_ipv4_loopback_port", lambda _pid, _port: True
    )
    restarts: list[int] = []

    def restart():
        restarts.append(1)
        return True, "restarted"

    outcome = watchdog.check_once(
        port=17331,
        sleep=lambda _seconds: None,
        probe_fn=lambda port, token=None: (False, "down (ReadTimeout)"),
        restart_fn=restart,
    )
    return {"outcome": outcome, "restarts": len(restarts)}


def test_watchdog_leaves_a_freshly_started_service_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _watchdog_state(tmp_path, monkeypatch)
    assert result == {"outcome": "starting", "restarts": 0}


def test_watchdog_still_restarts_a_service_whose_pid_file_is_old(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _watchdog_state(tmp_path, monkeypatch, fresh_pid_file=False)
    assert result == {"outcome": "restarted", "restarts": 1}
