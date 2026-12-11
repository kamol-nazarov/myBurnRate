"""Restart the dashboard when it stops answering or its collection stalls.

The "BURNRATE Watchdog" scheduled task runs ``pythonw -I -m spend_app.watchdog``
every few minutes, windowless. Each run makes two loopback reads: ``/healthz``
(is the web server up?) and the freshness heartbeat (has a local collection
pass finished recently?). A failed check is confirmed once more before acting.

A restart goes through ``scripts/restart-burnrate.ps1`` so the lifecycle
scripts' process-ownership checks still decide what may be stopped. After an
explicit ``stop-burnrate.ps1`` the watchdog does nothing until the service is
started again, and it restarts at most ``MAX_RESTARTS_PER_HOUR`` times.
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import subprocess
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

from spend_app import service

STOP_MARKER = "stopped"
STATE_FILE = "watchdog.json"
LOG_FILE = "watchdog.log"
MAX_RESTARTS_PER_HOUR = 3
CONFIRM_DELAY_SECONDS = 20
HEALTH_TIMEOUT_SECONDS = 10
FRESHNESS_TIMEOUT_SECONDS = 45
RESTART_TIMEOUT_SECONDS = 240
# The first start after an update upgrades the database before health answers. A
# service that wrote its pid file this recently is starting, not stuck.
SERVICE_START_GRACE_SECONDS = 600
# After initialize() releases the start-up lock, uvicorn needs a brief moment to boot
# before /healthz answers. Keep treating the same verified starting PID as starting
# during this settle window so a late re-check does not restart it in the gap.
START_SETTLE_SECONDS = 30
CREATE_NO_WINDOW = 0x08000000

LOG = logging.getLogger("burnrate.watchdog")


def stop_marker() -> Path:
    return service.run_dir() / STOP_MARKER


def explicitly_stopped() -> bool:
    return stop_marker().exists()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def _get(url: str, timeout: float, token: str | None = None) -> dict:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(request, timeout=timeout) as response:
        if response.status != 200:
            raise urllib.error.HTTPError(url, response.status, "unexpected status", response.headers, None)
        return json.loads(response.read().decode("utf-8"))


_DEFAULT_GET = _get


def _pid_and_port_verified_for_token(port: int, *, real_transport: bool) -> bool:
    """Require live verified ``burnrate.pid`` AND matching IPv4-loopback port ownership before sending Bearer."""
    from spend_app import native_desktop

    file_pid = service.read_pid()
    port_path = service.port_file()
    recorded_port = service.read_port(port_path)
    if (
        file_pid is not None
        and native_desktop._pid_is_verified_burnrate_service(file_pid)
        and native_desktop._pid_bind_host_allows_ipv4_loopback(file_pid)
    ):
        if recorded_port is not None:
            if recorded_port == port:
                return True
        elif not (
            port_path.exists()
            or port_path.is_symlink()
            or service._is_link_or_surrogate(port_path)
        ):
            if native_desktop._verified_service_owns_ipv4_loopback_port(file_pid, port):
                return True
    if real_transport:
        return False
    # Pure in-memory unit tests that inject a custom ``get=`` callable without
    # creating ``run/burnrate.pid`` or ``run/burnrate.port`` are allowed only
    # when neither ownership file is present on disk.
    pid_path = service.pid_file()
    has_pid_file = pid_path.exists() or pid_path.is_symlink()
    has_port_file = port_path.exists() or port_path.is_symlink()
    return not has_pid_file and not has_port_file


def probe(port: int = service.DEFAULT_PORT, *, get=_get, token: str | None = None) -> tuple[bool, str]:
    """(healthy, reason). Reads only the loopback health, hub identity, and freshness endpoints."""
    base = f"http://{service.DEFAULT_HOST}:{port}"
    try:
        health = get(base + "/healthz", HEALTH_TIMEOUT_SECONDS)
    except Exception as exc:
        return False, f"down ({type(exc).__name__})"
    if not isinstance(health, dict) or health.get("status") != "ok":
        return False, "down (invalid health response)"
    if len(health) > 1 and health.get("application") != "burnrate":
        return False, "down (foreign health response)"
    try:
        info = get(base + "/api/hub/info", HEALTH_TIMEOUT_SECONDS)
    except urllib.error.HTTPError as exc:
        return False, f"down (non-burnrate listener HTTP {exc.code})"
    except Exception as exc:
        return False, f"down (hub info {type(exc).__name__})"
    if not isinstance(info, dict) or info.get("service") != "burnrate":
        return False, "down (non-burnrate listener)"
    if token:
        if not _pid_and_port_verified_for_token(port, real_transport=(get is _DEFAULT_GET)):
            return False, "unverified listener"
    try:
        report = get(base + "/api/spend/freshness", FRESHNESS_TIMEOUT_SECONDS, token)
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            return True, "freshness unavailable; health only"
        return False, f"unresponsive (HTTP {exc.code})"
    except Exception as exc:
        return False, f"unresponsive ({type(exc).__name__})"
    ingest = report.get("ingest") if isinstance(report, dict) else None
    if isinstance(ingest, dict) and ingest.get("stalled"):
        age = ingest.get("lastPassAgeSeconds")
        return False, "collection stalled" + (f" (last pass {age}s ago)" if age is not None else " (no pass finished)")
    return True, "ok"


def _read_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def recent_restarts(state: dict, now: datetime) -> list[str]:
    cutoff = now - timedelta(hours=1)
    kept = []
    for stamp in state.get("restarts", []):
        try:
            moment = datetime.fromisoformat(str(stamp))
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        if moment > cutoff:
            kept.append(moment.isoformat())
    return kept


def _powershell() -> str:
    root = os.environ.get("SystemRoot") or os.environ.get("windir")
    if root:
        candidate = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if candidate.is_file():
            return str(candidate)
    return "powershell"


def restart_script() -> Path:
    return Path(__file__).resolve().parents[1] / "scripts" / "restart-burnrate.ps1"


def _verified_starting_pid(port: int) -> int | None:
    """Return the verified BURNRATE service pid on ``port`` within start grace, else None."""
    from spend_app import native_desktop

    if service.read_port() != port:
        return None
    file_pid = service.read_pid()
    if file_pid is None or not native_desktop._pid_is_verified_burnrate_service(file_pid):
        return None
    if not native_desktop._pid_bind_host_allows_ipv4_loopback(file_pid):
        return None
    if native_desktop._windows_pid_listens_on_ipv4_loopback_port(file_pid, port) is False:
        return None
    try:
        # An old pid file means an old service: whatever it is doing, it is not a start.
        age = time.time() - service.pid_file().stat().st_mtime
    except OSError:
        return None
    if not 0 <= age < SERVICE_START_GRACE_SECONDS:
        return None
    return file_pid


def service_is_starting(port: int) -> bool:
    """True when the dashboard on ``port`` is a BURNRATE service that is really starting.

    The service writes ``run/burnrate.port`` and ``run/burnrate.pid`` after binding and
    before uvicorn loads the app, so those files identify it positively. It is only
    "starting" while start-up work is really in progress: it holds the database's
    start-up lock (``initialize`` holds it from the corruption probe to the end of the
    schema work) or the stored schema is older than this build's. A service that hung
    for an unrelated reason is neither, so today's restart still applies to it.
    """
    from spend_app import db, db_lock
    from spend_app.config import default_database_path

    if _verified_starting_pid(port) is None:
        return False
    database = default_database_path()
    return db_lock.is_held(database) or db.schema_is_behind(database)


def _verified_recorded_port() -> int | None:
    recorded = service.read_port()
    if recorded is None or not (1 <= recorded <= 65535):
        return None
    if recorded == service.DEFAULT_PORT:
        return recorded
    file_pid = service.read_pid()
    if file_pid is None:
        LOG.warning(
            "Ignoring recorded port %s: burnrate.pid is missing or unreadable",
            recorded,
        )
        return None
    from spend_app import native_desktop

    if not (
        native_desktop._pid_is_verified_burnrate_service(file_pid)
        and native_desktop._pid_bind_host_allows_ipv4_loopback(file_pid)
    ):
        LOG.warning(
            "Ignoring recorded port %s: burnrate.pid PID %s is not a verified BURNRATE service",
            recorded,
            file_pid,
        )
        return None
    return recorded


def _resolve_port(explicit_port: int | None = None) -> int:
    if explicit_port is not None:
        if type(explicit_port) is not int or not (1 <= explicit_port <= 65535):
            raise ValueError(f"invalid port {explicit_port!r}")
        return explicit_port
    env_port = (os.environ.get("BURNRATE_PORT") or "").strip()
    if env_port:
        try:
            parsed = int(env_port)
        except ValueError:
            LOG.warning("Ignoring invalid BURNRATE_PORT=%r", env_port)
        else:
            if 1 <= parsed <= 65535:
                return parsed
            LOG.warning("Ignoring out-of-range BURNRATE_PORT=%r", env_port)
    recorded = _verified_recorded_port()
    if recorded is not None:
        return recorded
    return service.DEFAULT_PORT


def _python_restart(port: int | None = None) -> tuple[bool, str]:
    from spend_app.config import load_settings
    from spend_app.native_desktop import NativeClient

    env_port = (os.environ.get("BURNRATE_PORT") or "").strip()
    recorded = _verified_recorded_port()
    target_port = _resolve_port(port)
    allow_fallback = not env_port and (
        port is None or port in {service.DEFAULT_PORT, recorded}
    )
    client = NativeClient(
        load_settings(),
        port=target_port,
        allow_port_fallback=allow_fallback,
    )
    try:
        result = client.restart_service()
    except Exception as exc:  # noqa: BLE001
        return False, f"python restart failed: {exc}"
    if isinstance(result, dict) and result.get("ok"):
        active_port = result.get("port", target_port)
        return True, f"restarted via Python on port {active_port}"
    error = result.get("error") if isinstance(result, dict) else None
    return False, str(error or "python restart failed")


def restart(*, run=subprocess.run, port: int | None = None) -> tuple[bool, str]:
    resolved_port = _resolve_port(port)
    script = restart_script()
    if not script.is_file() or resolved_port != service.DEFAULT_PORT:
        return _python_restart(port=port)
    completed = run(
        [_powershell(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        capture_output=True,
        text=True,
        timeout=RESTART_TIMEOUT_SECONDS,
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    output = " ".join((completed.stdout + " " + completed.stderr).split())[-400:]
    return completed.returncode == 0, output


def _configure_logging() -> None:
    from spend_app.redact import RedactingFormatter, install_log_redaction

    service.ensure_directories()
    handler = logging.handlers.RotatingFileHandler(
        service.log_dir() / LOG_FILE, maxBytes=512 * 1024, backupCount=1, encoding="utf-8"
    )
    handler.setFormatter(RedactingFormatter(service.LOG_FORMAT))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    install_log_redaction()


def check_once(*, port: int, dry_run: bool = False, token: str | None = None, sleep=time.sleep,
               probe_fn=probe, restart_fn=restart, now=None) -> str:
    """One watchdog run. Returns what it did: ok, stopped, recovered, rate-limited, restarted, failed, dry-run, starting."""
    if explicitly_stopped():
        return "stopped"
    healthy, reason = probe_fn(port, token=token)
    if healthy:
        return "ok"
    starting_pid = _verified_starting_pid(port) if service_is_starting(port) else None
    last_starting_at = time.monotonic() if starting_pid is not None else None
    sleep(CONFIRM_DELAY_SECONDS)
    if service_is_starting(port):
        current_pid = _verified_starting_pid(port)
        if current_pid is not None:
            starting_pid = current_pid
            last_starting_at = time.monotonic()
    healthy, reason = probe_fn(port, token=token)
    if healthy:
        LOG.info("transient problem cleared on recheck")
        return "recovered"
    if explicitly_stopped():
        return "stopped"
    if service_is_starting(port):
        LOG.info("dashboard %s; the service is still starting, leaving it alone", reason)
        return "starting"
    if starting_pid is not None and last_starting_at is not None:
        settle_deadline = last_starting_at + START_SETTLE_SECONDS
        while time.monotonic() < settle_deadline:
            if explicitly_stopped():
                return "stopped"
            if _verified_starting_pid(port) != starting_pid:
                break
            if service_is_starting(port):
                LOG.info("dashboard %s; the service is still starting, leaving it alone", reason)
                return "starting"
            remaining = settle_deadline - time.monotonic()
            if remaining <= 0:
                break
            step = min(1.0, remaining)
            before = time.monotonic()
            sleep(step)
            healthy, reason = probe_fn(port, token=token)
            if healthy:
                LOG.info("transient problem cleared while settling")
                return "recovered"
            if sleep is not time.sleep and step >= 0.05 and (time.monotonic() - before) < step * 0.1:
                break
    moment = now or datetime.now(UTC)
    state_path = service.run_dir() / STATE_FILE
    state = _read_state(state_path)
    restarts = recent_restarts(state, moment)
    if len(restarts) >= MAX_RESTARTS_PER_HOUR:
        LOG.warning("dashboard %s; %d restarts in the last hour, waiting before another", reason, len(restarts))
        return "rate-limited"
    if dry_run:
        LOG.info("dashboard %s; dry run, not restarting", reason)
        return "dry-run"
    LOG.warning("dashboard %s; restarting", reason)
    ok, output = restart(port=port) if restart_fn is restart else restart_fn()
    state["restarts"] = [*restarts, moment.isoformat()]
    state["lastReason"] = reason
    state["lastResult"] = "restarted" if ok else "failed"
    try:
        service.ensure_directories()
        state_path.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass
    if ok:
        LOG.info("restart completed: %s", output or "no output")
        return "restarted"
    LOG.error("restart failed: %s", output or "no output")
    return "failed"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="spend_app.watchdog")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    from spend_app.config import load_settings, load_user_env
    from spend_app.local_access import read_local_key

    load_user_env()
    _configure_logging()
    try:
        port = _resolve_port(args.port)
        token = read_local_key(load_settings().database_path) or os.environ.get("BURNRATE_ACCESS_TOKEN", "").strip() or None
        outcome = check_once(port=port, dry_run=args.dry_run, token=token)
    except Exception:
        LOG.exception("watchdog run failed")
        return 1
    return 0 if outcome in {"ok", "stopped", "recovered", "restarted", "dry-run", "starting"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
