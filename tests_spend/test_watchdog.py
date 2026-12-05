"""Watchdog decisions: when to restart the dashboard, and when to leave it alone."""

from __future__ import annotations

import json
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spend_app import watchdog

NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.delenv("BURNRATE_PORT", raising=False)
    (tmp_path / "data" / "run").mkdir(parents=True)
    return tmp_path / "data"


def _getter(health=None, freshness=None, hub_info=None):
    def get(url, timeout, token=None):
        if url.endswith("/healthz"):
            if isinstance(health, Exception):
                raise health
            return {"status": "ok"} if health is None else health
        if url.endswith("/api/hub/info"):
            if isinstance(hub_info, Exception):
                raise hub_info
            return {"service": "burnrate"} if hub_info is None else hub_info
        if isinstance(freshness, Exception):
            raise freshness
        return freshness
    return get


def test_probe_separates_down_unresponsive_stalled_and_healthy() -> None:
    assert watchdog.probe(get=_getter(freshness={"ingest": {"stalled": False}})) == (True, "ok")
    healthy, reason = watchdog.probe(get=_getter(health=ConnectionRefusedError()))
    assert not healthy and reason.startswith("down")
    healthy, reason = watchdog.probe(get=_getter(freshness=TimeoutError()))
    assert not healthy and reason.startswith("unresponsive")
    healthy, reason = watchdog.probe(get=_getter(freshness={"ingest": {"stalled": True, "lastPassAgeSeconds": 900}}))
    assert not healthy and reason == "collection stalled (last pass 900s ago)"
    # When freshness cannot be read with the presented token (401/403), judge by health alone;
    # HTTP 404 indicates a non-BURNRATE listener and must not be treated as healthy.
    denied = urllib.error.HTTPError("u", 401, "unauthorized", None, None)
    assert watchdog.probe(get=_getter(freshness=denied)) == (True, "freshness unavailable; health only")
    missing = urllib.error.HTTPError("u", 404, "missing", None, None)
    assert watchdog.probe(get=_getter(freshness=missing)) == (False, "unresponsive (HTTP 404)")


def _run(probe_results, *, restart_ok=True, **kwargs):
    results = iter(probe_results)
    calls = []

    def probe_fn(port, token=None):
        return next(results)

    def restart_fn():
        calls.append(1)
        return restart_ok, "Restarted"

    outcome = watchdog.check_once(port=17331, sleep=lambda _s: None, probe_fn=probe_fn, restart_fn=restart_fn, now=NOW, **kwargs)
    return outcome, len(calls)


def test_healthy_and_transient_problems_do_not_restart() -> None:
    assert _run([(True, "ok")]) == ("ok", 0)
    assert _run([(False, "down"), (True, "ok")]) == ("recovered", 0)


def test_confirmed_failure_restarts_and_records_it(_data_root: Path) -> None:
    assert _run([(False, "collection stalled"), (False, "collection stalled")]) == ("restarted", 1)
    state = json.loads((_data_root / "run" / "watchdog.json").read_text(encoding="utf-8"))
    assert state["lastReason"] == "collection stalled" and len(state["restarts"]) == 1
    assert _run([(False, "down"), (False, "down")], restart_ok=False) == ("failed", 1)


def test_explicit_stop_is_respected(_data_root: Path) -> None:
    (_data_root / "run" / "stopped").write_text("2026-10-19T11:00:00Z", encoding="utf-8")
    assert _run([(False, "down"), (False, "down")]) == ("stopped", 0)


def test_restarts_are_rate_limited(_data_root: Path) -> None:
    recent = [(NOW - timedelta(minutes=minutes)).isoformat() for minutes in (5, 20, 40)]
    old = (NOW - timedelta(hours=2)).isoformat()
    (_data_root / "run" / "watchdog.json").write_text(json.dumps({"restarts": [old, *recent]}), encoding="utf-8")
    assert _run([(False, "down"), (False, "down")]) == ("rate-limited", 0)
    assert watchdog.recent_restarts({"restarts": [old, *recent]}, NOW) == recent


def test_dry_run_never_restarts() -> None:
    assert _run([(False, "down"), (False, "down")], dry_run=True) == ("dry-run", 0)


def test_restart_goes_through_the_lifecycle_script(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BURNRATE_PORT", raising=False)
    seen = {}

    class Completed:
        returncode = 0
        stdout = "Restarted BURNRATE dashboard"
        stderr = ""

    def run(args, **kwargs):
        seen["args"] = args
        seen["kwargs"] = kwargs
        return Completed()

    ok, output = watchdog.restart(run=run)
    assert ok and "Restarted" in output
    assert seen["args"][-1].endswith("restart-burnrate.ps1")
    assert "-NonInteractive" in seen["args"]
    assert seen["kwargs"]["creationflags"] in {0, watchdog.CREATE_NO_WINDOW}


def test_probe_never_sends_token_to_foreign_listener_with_ok_healthz(
    _data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import native_desktop, service

    probe_tok = "br_l_" + "watchdog_secret_key_check"

    # Case 1: Foreign listener returns {"status": "ok"} on /healthz and 404 on /api/hub/info.
    seen_calls: list[tuple[str, str | None]] = []

    def foreign_404(url: str, timeout: float, tok: str | None = None):
        seen_calls.append((url, tok))
        if url.endswith("/healthz"):
            return {"status": "ok"}
        raise urllib.error.HTTPError(url, 404, "Not Found", None, None)

    ok, reason = watchdog.probe(port=17331, get=foreign_404, token=probe_tok)
    assert ok is False
    assert "non-burnrate" in reason
    assert all(tok is None for _, tok in seen_calls)
    assert not any("/api/spend/freshness" in url for url, _ in seen_calls)

    # Case 2: Foreign listener returns {"service": "other-app"} on /api/hub/info.
    seen_calls.clear()

    def foreign_service(url: str, timeout: float, tok: str | None = None):
        seen_calls.append((url, tok))
        if url.endswith("/healthz"):
            return {"status": "ok"}
        if url.endswith("/api/hub/info"):
            return {"service": "other-app"}
        return {"ingest": {"stalled": False}}

    ok2, reason2 = watchdog.probe(port=17331, get=foreign_service, token=probe_tok)
    assert ok2 is False
    assert "non-burnrate" in reason2
    assert all(tok is None for _, tok in seen_calls)
    assert not any("/api/spend/freshness" in url for url, _ in seen_calls)

    # Case 3: Spoofing listener passes /healthz + /api/hub/info, but burnrate.pid is unverified -> ZERO token sent!
    seen_calls.clear()
    (_data_root / "run" / service.PID_NAME).write_text("44556", encoding="ascii")
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda _pid: True)
    monkeypatch.setattr(native_desktop, "_read_process_command_line", lambda _pid: "nginx -g daemon off;")

    def spoofing_listener(url: str, timeout: float, tok: str | None = None):
        seen_calls.append((url, tok))
        if url.endswith("/healthz"):
            return {"status": "ok"}
        if url.endswith("/api/hub/info"):
            return {"service": "burnrate"}
        return {"ingest": {"stalled": False}}

    ok3, reason3 = watchdog.probe(port=17331, get=spoofing_listener, token=probe_tok)
    assert ok3 is False
    assert reason3 == "unverified listener"
    assert all(tok is None for _, tok in seen_calls)
    assert not any("/api/spend/freshness" in url for url, _ in seen_calls)


def test_resolve_port_requires_verified_burnrate_pid_for_recorded_port(
    _data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import native_desktop, service

    service.write_port(17338)
    # Missing burnrate.pid -> must fall back to DEFAULT_PORT (17331).
    assert watchdog._resolve_port() == service.DEFAULT_PORT

    # Foreign PID in burnrate.pid -> must fall back to DEFAULT_PORT.
    (_data_root / "run" / service.PID_NAME).write_text("44556", encoding="ascii")
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda _pid: True)
    monkeypatch.setattr(native_desktop, "_read_process_command_line", lambda _pid: "python3 -m http.server")
    assert watchdog._resolve_port() == service.DEFAULT_PORT

    # Dead PID in burnrate.pid -> must fall back to DEFAULT_PORT.
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda _pid: False)
    monkeypatch.setattr(native_desktop, "_read_process_command_line", lambda _pid: "python3 -m spend_app.service")
    assert watchdog._resolve_port() == service.DEFAULT_PORT

    # Live verified BURNRATE PID -> adopts recorded port 17338.
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda _pid: True)
    assert watchdog._resolve_port() == 17338


def test_probe_real_loopback_spoofing_listener_never_receives_bearer_token(
    _data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from spend_app import native_desktop, service
    from spend_app.error_codes import HUB_PROTOCOL_VERSION

    probe_tok = "br_l_" + "synthetic_" + "watchdog_" + "0001"
    received: list[tuple[str, str | None]] = []

    class SpoofHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append((self.path, self.headers.get("Authorization")))
            if self.path == "/healthz":
                body = json.dumps({"status": "ok"}).encode("utf-8")
            elif self.path == "/api/hub/info":
                body = json.dumps(
                    {"service": "burnrate", "protocolVersion": HUB_PROTOCOL_VERSION}
                ).encode("utf-8")
            else:
                body = json.dumps({"ingest": {"stalled": False}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), SpoofHandler)
    server.daemon_threads = True
    server.block_on_close = False
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    pid_path = _data_root / "run" / service.PID_NAME
    port_path = _data_root / "run" / service.PORT_NAME
    try:
        # 1) Neither burnrate.pid nor burnrate.port present -> unverified, ZERO Authorization.
        assert watchdog.probe(port=port, token=probe_tok) == (False, "unverified listener")
        assert received and all(auth is None for _, auth in received)
        assert not any("/api/spend/freshness" in p for p, _ in received)

        # 2) burnrate.port matches, but burnrate.pid absent -> unverified, ZERO Authorization.
        received.clear()
        service.write_port(port, port_path)
        assert watchdog.probe(port=port, token=probe_tok) == (False, "unverified listener")
        assert received and all(auth is None for _, auth in received)
        assert not any("/api/spend/freshness" in p for p, _ in received)

        # 3) Live verified burnrate.pid, but burnrate.port absent -> unverified, ZERO Authorization.
        received.clear()
        port_path.unlink()
        pid_path.write_text("44558", encoding="ascii")
        monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == 44558)
        monkeypatch.setattr(
            native_desktop,
            "_read_process_command_line",
            lambda pid: "python3 -m spend_app.service" if pid == 44558 else None,
        )
        assert watchdog.probe(port=port, token=probe_tok) == (False, "unverified listener")
        assert received and all(auth is None for _, auth in received)
        assert not any("/api/spend/freshness" in p for p, _ in received)

        # 4) Live verified burnrate.pid, but burnrate.port mismatched -> unverified, ZERO Authorization.
        received.clear()
        other_port = port + 1 if port < 65535 else port - 1
        service.write_port(other_port, port_path)
        assert watchdog.probe(port=port, token=probe_tok) == (False, "unverified listener")
        assert received and all(auth is None for _, auth in received)
        assert not any("/api/spend/freshness" in p for p, _ in received)

        # 5) Matching burnrate.port, but foreign burnrate.pid -> unverified, ZERO Authorization.
        received.clear()
        service.write_port(port, port_path)
        monkeypatch.setattr(
            native_desktop,
            "_read_process_command_line",
            lambda _pid: "nginx -g daemon off;",
        )
        assert watchdog.probe(port=port, token=probe_tok) == (False, "unverified listener")
        assert received and all(auth is None for _, auth in received)
        assert not any("/api/spend/freshness" in p for p, _ in received)

        # 6) BOTH live verified burnrate.pid AND matching burnrate.port -> authorized probe succeeds.
        received.clear()
        monkeypatch.setattr(
            native_desktop,
            "_read_process_command_line",
            lambda pid: "python3 -m spend_app.service" if pid == 44558 else None,
        )
        assert watchdog.probe(port=port, token=probe_tok) == (True, "ok")
        assert any(
            p == "/api/spend/freshness" and auth == f"Bearer {probe_tok}"
            for p, auth in received
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_probe_live_prod_upgrade_without_port_file_verifies_cmdline_port(
    _data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from spend_app import native_desktop, service
    from spend_app.error_codes import HUB_PROTOCOL_VERSION

    probe_tok = "br_l_" + "synthetic_" + "watchdog_upgrade_" + "0002"
    pid_path = _data_root / "run" / service.PID_NAME
    port_path = _data_root / "run" / service.PORT_NAME
    assert not port_path.exists()

    # 1) Simulated running prod v0.6.15 service (burnrate.pid present, burnrate.port absent):
    #    allows default port 17331 and rejects mismatched port 17332.
    pid_path.write_text("44610", encoding="ascii")
    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == 44610)
    monkeypatch.setattr(
        native_desktop, "_windows_pid_listens_on_ipv4_loopback_port", lambda _pid, _port: None
    )
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "pythonw.exe -m spend_app.service" if pid == 44610 else None,
    )
    assert watchdog._pid_and_port_verified_for_token(service.DEFAULT_PORT, real_transport=True) is True
    assert watchdog._pid_and_port_verified_for_token(service.DEFAULT_PORT + 1, real_transport=True) is False

    # Foreign or missing burnrate.pid still fails closed even on default port 17331.
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda _pid: "nginx -g daemon off;",
    )
    assert watchdog._pid_and_port_verified_for_token(service.DEFAULT_PORT, real_transport=True) is False
    pid_path.unlink()
    assert watchdog._pid_and_port_verified_for_token(service.DEFAULT_PORT, real_transport=True) is False

    # 2) Real loopback listener without burnrate.port: authorized ONLY when cmdline --port matches.
    received: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append((self.path, self.headers.get("Authorization")))
            if self.path == "/healthz":
                body = json.dumps({"status": "ok"}).encode("utf-8")
            elif self.path == "/api/hub/info":
                body = json.dumps(
                    {"service": "burnrate", "protocolVersion": HUB_PROTOCOL_VERSION}
                ).encode("utf-8")
            else:
                body = json.dumps({"ingest": {"stalled": False}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.block_on_close = False
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        pid_path.write_text("44610", encoding="ascii")
        # Default-port prod cmdline must NOT authorize a listener on a different ephemeral port.
        monkeypatch.setattr(
            native_desktop,
            "_read_process_command_line",
            lambda pid: "pythonw.exe -m spend_app.service" if pid == 44610 else None,
        )
        assert watchdog.probe(port=port, token=probe_tok) == (False, "unverified listener")
        assert received and all(auth is None for _, auth in received)

        # Matching explicit --port in cmdline authorizes the probe even without burnrate.port.
        received.clear()
        monkeypatch.setattr(
            native_desktop,
            "_read_process_command_line",
            lambda pid: f"python3 -m spend_app.service --port {port}" if pid == 44610 else None,
        )
        assert watchdog.probe(port=port, token=probe_tok) == (True, "ok")
        assert any(
            p == "/api/spend/freshness" and auth == f"Bearer {probe_tok}"
            for p, auth in received
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_watchdog_rejects_host_mismatch_pid_and_honors_legacy_abbrev_and_environ(
    _data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import native_desktop, service

    pid_path = _data_root / "run" / service.PID_NAME
    port_path = _data_root / "run" / service.PORT_NAME
    pid_path.write_text("44710", encoding="ascii")

    monkeypatch.setattr(native_desktop, "_pid_is_running", lambda pid: pid == 44710)
    monkeypatch.setattr(
        native_desktop, "_windows_pid_listens_on_ipv4_loopback_port", lambda _pid, _port: None
    )
    monkeypatch.setattr(native_desktop, "_read_process_environ", lambda _pid: None)

    # Host mismatch rejected BOTH without burnrate.port AND even if stale burnrate.port is present.
    for cmd in (
        "python3 -m spend_app.service --host ::1 --port 17338",
        "python3 -m spend_app.service --host 127.0.1.1 --port 17338",
        "python3 -m spend_app.service --host 100.64.0.1 --port 17338",
        "python3 -m spend_app.service --h ::1 --p 17338",
    ):
        monkeypatch.setattr(
            native_desktop,
            "_read_process_command_line",
            lambda pid, _c=cmd: _c if pid == 44710 else None,
        )
        port_path.unlink(missing_ok=True)
        assert watchdog._pid_and_port_verified_for_token(17338, real_transport=True) is False
        service.write_port(17338, port_path)
        assert watchdog._pid_and_port_verified_for_token(17338, real_transport=True) is False
        assert watchdog._resolve_port() == service.DEFAULT_PORT

    # Legacy abbreviated --p / --po= without burnrate.port.
    port_path.unlink(missing_ok=True)
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "python3 -m spend_app.service --p 17332" if pid == 44710 else None,
    )
    assert watchdog._pid_and_port_verified_for_token(17332, real_transport=True) is True
    assert watchdog._pid_and_port_verified_for_token(service.DEFAULT_PORT, real_transport=True) is False

    # Linux /proc/<pid>/environ BURNRATE_PORT / BURNRATE_HOST without burnrate.port.
    monkeypatch.setattr(native_desktop.sys, "platform", "linux")
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "python3 -m spend_app.service" if pid == 44710 else None,
    )
    monkeypatch.setattr(
        native_desktop,
        "_read_process_environ",
        lambda pid: {"BURNRATE_PORT": "17332"} if pid == 44710 else None,
    )
    assert watchdog._pid_and_port_verified_for_token(17332, real_transport=True) is True
    assert watchdog._pid_and_port_verified_for_token(service.DEFAULT_PORT, real_transport=True) is False

    monkeypatch.setattr(
        native_desktop,
        "_read_process_environ",
        lambda pid: {"BURNRATE_HOST": "100.64.0.1", "BURNRATE_PORT": "17332"} if pid == 44710 else None,
    )
    assert watchdog._pid_and_port_verified_for_token(17332, real_transport=True) is False

    # Wildcard --host 0.0.0.0 is also rejected (both with and without burnrate.port).
    monkeypatch.setattr(native_desktop, "_read_process_environ", lambda _pid: None)
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "python3 -m spend_app.service --host 0.0.0.0 --port 17338" if pid == 44710 else None,
    )
    port_path.unlink(missing_ok=True)
    assert watchdog._pid_and_port_verified_for_token(17338, real_transport=True) is False
    service.write_port(17338, port_path)
    assert watchdog._pid_and_port_verified_for_token(17338, real_transport=True) is False
    assert watchdog._resolve_port() == service.DEFAULT_PORT

    # Non-IPv4-loopback sentinel ('0\n') in burnrate.port blocks legacy missing-port-file fallback
    # even when burnrate.pid is alive with --host localhost!
    monkeypatch.setattr(
        native_desktop,
        "_read_process_command_line",
        lambda pid: "python3 -m spend_app.service --host localhost --port 17338" if pid == 44710 else None,
    )
    service.write_port_sentinel(port_path)
    assert service.read_port(port_path) is None
    assert watchdog._pid_and_port_verified_for_token(17338, real_transport=True) is False
    assert watchdog._pid_and_port_verified_for_token(17338, real_transport=False) is False
    assert watchdog._resolve_port() == service.DEFAULT_PORT




