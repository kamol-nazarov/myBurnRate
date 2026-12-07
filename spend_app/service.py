"""Windowless BURNRATE dashboard process (pythonw -m spend_app.service).

Scheduled-task autostart launches this module via pythonw so no console
appears. Self-heal is the task RestartCount plus the watchdog task, which
restarts the service when it stops answering or its ingest stalls.
"""

from __future__ import annotations

import argparse
import atexit
import ctypes
import errno
import hashlib
import importlib
import logging
import logging.handlers
import os
import socket
import stat
import sys
import tempfile
from pathlib import Path

from spend_app.exposure import is_loopback_bind_host, trusted_proxies, validate_bind_host

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 17331
DEFAULT_APP = "spend_app.api:app"
MUTEX_NAME = r"Local\BURNRATE-Dashboard"
PID_NAME = "burnrate.pid"
PORT_NAME = "burnrate.port"
ERROR_ALREADY_EXISTS = 183
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
# Per-request and per-job chatter that buried real problems in a 150 MB log.
QUIET_LOGGERS = {
    "httpx": "WARNING",
    "httpcore": "WARNING",
    "apscheduler": "WARNING",
    # "skipped: maximum number of running instances reached" fires every
    # interval while a slow pass overlaps; the ingest timing line covers it.
    "apscheduler.scheduler": "ERROR",
    "apscheduler.executors.default": "WARNING",
}


def data_root() -> Path:
    from spend_app.config import default_app_dir

    return default_app_dir()


def run_dir() -> Path:
    return data_root() / "run"


def log_dir() -> Path:
    return data_root() / "logs"


def pid_file() -> Path:
    return run_dir() / PID_NAME


def port_file() -> Path:
    return run_dir() / PORT_NAME


def ensure_directories() -> None:
    # The desktop points this data root at the database's folder, which may be shared:
    # `burnrate wipe` removes these two there only when the marker proves BURNRATE made them.
    from spend_app.wipe import create_owned_dir

    create_owned_dir(run_dir())
    create_owned_dir(log_dir())
    try:
        from spend_app.local_access import protect_data_tree

        protect_data_tree(data_root() / "spend.db", protect_root=True)
    except OSError:
        if os.name != "nt":
            for folder in (data_root(), run_dir(), log_dir()):
                try:
                    os.chmod(folder, 0o700)
                except OSError:
                    pass


def is_loopback(host: str) -> bool:
    return is_loopback_bind_host(host)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="spend_app.service", allow_abbrev=False)
    parser.add_argument("--host", default=os.environ.get("BURNRATE_HOST", DEFAULT_HOST))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("BURNRATE_PORT", str(DEFAULT_PORT))),
    )
    parser.add_argument("--app", default=DEFAULT_APP)
    return parser.parse_args(argv)


def _normalize_data_root_key(path: Path) -> str:
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        resolved = path
    return os.path.normcase(str(resolved))


def mutex_name(root: Path | None = None) -> str:
    """The default data root's mutex; another root (BURNRATE_DATA_ROOT, or ``root``) gets its own."""
    override = str(root) if root is not None else os.environ.get("BURNRATE_DATA_ROOT", "").strip()
    if not override:
        return MUTEX_NAME
    from spend_app.config import APP_DIR_NAME, local_app_data

    override_key = _normalize_data_root_key(Path(override))
    try:
        default_key = _normalize_data_root_key(local_app_data() / APP_DIR_NAME)
    except (OSError, RuntimeError):
        default_key = None
    if default_key is not None and override_key == default_key:
        return MUTEX_NAME
    digest = hashlib.sha1(override_key.lower().encode("utf-8")).hexdigest()[:12]
    return f"{MUTEX_NAME}-{digest}"


def _lock_file(name: str, folder: Path) -> Path:
    return folder / ("service-" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:12] + ".lock")


def _acquire_lock_file(name: str):
    """The macOS/Linux stand-in for the Windows mutex: an exclusive lock on a run file."""
    import fcntl

    path = _lock_file(name, run_dir())
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    return handle


def release_mutex(mutex) -> None:
    if not mutex:
        return
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle(mutex)
    else:
        mutex.close()


def acquire_mutex(name: str = MUTEX_NAME):
    """A handle while this is the only service for its data root, False when another holds it."""
    if sys.platform != "win32":
        return _acquire_lock_file(name)
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, True, name)
    last_err = ctypes.get_last_error()
    if not handle:
        raise OSError(f"CreateMutexW failed (error {last_err})")
    if last_err == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return False
    return handle


def is_running(root: Path | None = None) -> bool:
    """True while a service holds the single-instance lock for ``root`` (default: this data root).

    False when it cannot tell. Nothing is created: Windows opens the mutex only if it exists, and
    elsewhere the lock file is locked and released only if a service left one.
    """
    name = mutex_name(root)
    if sys.platform == "win32":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        ctypes.set_last_error(0)
        handle = kernel32.OpenMutexW(0x00100000, False, name)  # SYNCHRONIZE
        if not handle:
            # ERROR_ACCESS_DENIED: the mutex exists, held by a process this one may not open.
            return ctypes.get_last_error() == 5
        kernel32.CloseHandle(handle)
        return True
    import fcntl

    folder = Path(root) / "run" if root is not None else run_dir()
    try:
        handle = open(_lock_file(name, folder), "r+", encoding="utf-8")
    except OSError:
        return False
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        handle.close()
    return False


def _is_link_or_surrogate(path: Path) -> bool:
    from spend_app.connection_paths import is_name_surrogate

    try:
        return path.is_symlink() or is_name_surrogate(path)
    except OSError:
        return True


def write_pid(path: Path | None = None) -> Path:
    target = Path(path) if path is not None else pid_file()
    if _is_link_or_surrogate(target.parent):
        raise PermissionError(
            "PID file directory must not be a symlink or reparse point."
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    if _is_link_or_surrogate(target.parent) or _is_link_or_surrogate(target):
        raise PermissionError(
            "PID file path must not be a symlink or reparse point."
        )
    descriptor, tmp_name = tempfile.mkstemp(
        dir=target.parent, prefix=".burnrate-pid-", suffix=".tmp"
    )
    pending = Path(tmp_name)
    try:
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(str(os.getpid()).encode("ascii"))
            stream.flush()
            try:
                os.fsync(descriptor)
            except OSError:
                pass
        os.close(descriptor)
        descriptor = -1
        try:
            from spend_app.local_access import protect_file

            protect_file(pending)
        except OSError:
            pass
        if _is_link_or_surrogate(target.parent) or _is_link_or_surrogate(target):
            raise PermissionError(
                "PID file path must not be a symlink or reparse point."
            )
        pending.replace(target)
        try:
            from spend_app.local_access import protect_file

            protect_file(target)
        except OSError:
            pass
    except BaseException:
        if descriptor != -1:
            try:
                os.close(descriptor)
            except OSError:
                pass
        pending.unlink(missing_ok=True)
        raise
    return target


def _write_port_raw(payload: bytes, path: Path | None = None) -> Path:
    target = Path(path) if path is not None else port_file()
    if _is_link_or_surrogate(target.parent):
        raise PermissionError(
            "Port file directory must not be a symlink or reparse point."
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    if _is_link_or_surrogate(target.parent) or _is_link_or_surrogate(target):
        raise PermissionError(
            "Port file path must not be a symlink or reparse point."
        )
    descriptor, tmp_name = tempfile.mkstemp(
        dir=target.parent, prefix=".burnrate-port-", suffix=".tmp"
    )
    pending = Path(tmp_name)
    try:
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(payload)
            stream.flush()
            try:
                os.fsync(descriptor)
            except OSError:
                pass
        os.close(descriptor)
        descriptor = -1
        try:
            from spend_app.local_access import protect_file

            protect_file(pending)
        except OSError:
            pass
        if _is_link_or_surrogate(target.parent) or _is_link_or_surrogate(target):
            raise PermissionError(
                "Port file path must not be a symlink or reparse point."
            )
        pending.replace(target)
        try:
            from spend_app.local_access import protect_file

            protect_file(target)
        except OSError:
            pass
    except BaseException:
        if descriptor != -1:
            try:
                os.close(descriptor)
            except OSError:
                pass
        pending.unlink(missing_ok=True)
        raise
    return target


def write_port(port: int, path: Path | None = None) -> Path:
    if type(port) is not int or not (1 <= port <= 65535):
        raise ValueError(f"invalid port {port!r}")
    return _write_port_raw(f"{port}\n".encode("ascii"), path)


def write_port_sentinel(path: Path | None = None) -> Path:
    """Write a non-IPv4-loopback sentinel ('0') so clients fail closed instead of falling back."""
    return _write_port_raw(b"0\n", path)


def _read_port_text(path: Path | None = None) -> str | None:
    target = Path(path) if path is not None else port_file()
    if _is_link_or_surrogate(target.parent) or _is_link_or_surrogate(target):
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(target, flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None
            raw = stream.read(32)
    except OSError:
        return None
    try:
        return raw.decode("ascii").strip()
    except UnicodeDecodeError:
        return None


def read_port(path: Path | None = None) -> int | None:
    text = _read_port_text(path)
    if not text or not (text.isascii() and text.isdigit()):
        return None
    port = int(text)
    return port if 1 <= port <= 65535 else None


def _is_port_sentinel(path: Path | None = None) -> bool:
    return _read_port_text(path) == "0"


def read_pid(path: Path | None = None) -> int | None:
    target = Path(path) if path is not None else pid_file()
    if _is_link_or_surrogate(target.parent) or _is_link_or_surrogate(target):
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(target, flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None
            raw = stream.read(64)
    except OSError:
        return None
    try:
        text = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    if not text or not (text.isascii() and text.isdigit()):
        return None
    pid = int(text)
    return pid if pid > 0 else None


def _log_config(log_path: Path) -> dict:
    filename = str(log_path)
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "()": "spend_app.redact.RedactingFormatter",
                "format": LOG_FORMAT,
            },
        },
        "filters": {
            "hub_redact": {"()": "spend_app.redact.HubUrlRedactingFilter"},
        },
        "handlers": {
            "file": {
                "class": "logging.handlers.RotatingFileHandler",
                "filename": filename,
                "formatter": "default",
                "filters": ["hub_redact"],
                "encoding": "utf-8",
                "maxBytes": LOG_MAX_BYTES,
                "backupCount": LOG_BACKUPS,
            },
        },
        "root": {"handlers": ["file"], "level": "INFO"},
        "loggers": {
            "uvicorn": {"handlers": ["file"], "level": "INFO", "propagate": False},
            "uvicorn.error": {"handlers": ["file"], "level": "INFO", "propagate": False},
            "uvicorn.access": {"handlers": ["file"], "level": "WARNING", "propagate": False},
            **{name: {"level": level} for name, level in QUIET_LOGGERS.items()},
        },
    }


def _close_root_handlers() -> None:
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
        try:
            existing.close()
        except Exception:
            pass


def configure_logging() -> Path:
    from spend_app.redact import RedactingFormatter, install_log_redaction

    ensure_directories()
    log_path = log_dir() / "dashboard.log"
    _close_root_handlers()
    handler = logging.handlers.RotatingFileHandler(
        log_path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8"
    )
    handler.setFormatter(RedactingFormatter(LOG_FORMAT))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    install_log_redaction()
    for name, level in QUIET_LOGGERS.items():
        logging.getLogger(name).setLevel(level)
    return log_path


def _clean_host(host: str) -> str:
    cleaned = (host or "").strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1].strip()
    return cleaned


_UNAVAILABLE_ADDR_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "EAFNOSUPPORT", None),
        getattr(errno, "EADDRNOTAVAIL", None),
        getattr(errno, "EPROTONOSUPPORT", None),
        10047,  # WSAEAFNOSUPPORT
        10049,  # WSAEADDRNOTAVAIL
        10043,  # WSAEPROTONOSUPPORT
    )
    if code is not None
)


def _is_unavailable_addr_error(exc: OSError) -> bool:
    return (
        exc.errno in _UNAVAILABLE_ADDR_ERRNOS
        or getattr(exc, "winerror", None) in _UNAVAILABLE_ADDR_ERRNOS
    )


def bind_listen_sockets(host: str, port: int) -> list[socket.socket]:
    """Resolve ``host`` and bind/listen on all resulting TCP addresses before publishing files.

    Uses ``SO_EXCLUSIVEADDRUSE=1`` (never ``SO_REUSEADDR``) on all Windows binds, and
    ``SO_REUSEADDR=1`` (never ``SO_REUSEPORT``) on POSIX so immediate restarts over
    ``TIME_WAIT`` succeed while active ``LISTEN`` sockets still fail with ``EADDRINUSE``.
    Sets ``IPV6_V6ONLY=1`` on ``AF_INET6`` sockets when supported so dual-stack
    ``localhost`` binds both ``::1`` and ``127.0.0.1`` cleanly. When multiple addresses
    resolve (such as ``localhost``), unavailable address families (``EAFNOSUPPORT``,
    ``EADDRNOTAVAIL``, ``EPROTONOSUPPORT``) are skipped as long as at least one target
    binds; real bind conflicts or zero bound addresses close all bound sockets and re-raise.
    """
    cleaned = _clean_host(host)
    if not cleaned:
        raise OSError(f"invalid bind host {host!r}")
    infos = socket.getaddrinfo(
        cleaned,
        port,
        socket.AF_UNSPEC,
        socket.SOCK_STREAM,
        0,
        socket.AI_PASSIVE,
    )
    seen: set[tuple[int, tuple]] = set()
    targets: list[tuple[int, tuple]] = []
    for family, _socktype, _proto, _canonname, sockaddr in infos:
        if family not in {socket.AF_INET, socket.AF_INET6}:
            continue
        key = (family, sockaddr)
        if key in seen:
            continue
        seen.add(key)
        targets.append((family, sockaddr))
    if not targets:
        raise OSError(f"no bindable TCP addresses resolved for {host!r}:{port}")

    bound: list[socket.socket] = []
    skipped_error: OSError | None = None
    allow_skip_unavailable = len(targets) > 1
    try:
        for family, sockaddr in targets:
            sock: socket.socket | None = None
            try:
                sock = socket.socket(family, socket.SOCK_STREAM)
                if sys.platform == "win32":
                    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                else:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if (
                    family == socket.AF_INET6
                    and hasattr(socket, "IPPROTO_IPV6")
                    and hasattr(socket, "IPV6_V6ONLY")
                ):
                    try:
                        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    except OSError:
                        pass
                sock.bind(sockaddr)
                sock.listen(128)
                if hasattr(sock, "set_inheritable"):
                    sock.set_inheritable(False)
            except OSError as exc:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                if allow_skip_unavailable and _is_unavailable_addr_error(exc):
                    if skipped_error is None:
                        skipped_error = exc
                    continue
                raise
            except BaseException:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                raise
            bound.append(sock)
        if not bound:
            if skipped_error is not None:
                raise skipped_error
            raise OSError(f"no bindable TCP addresses resolved for {host!r}:{port}")
        return bound
    except BaseException:
        for existing in bound:
            try:
                existing.close()
            except OSError:
                pass
        raise


def bind_listen_socket(host: str, port: int) -> socket.socket:
    """Bind and listen on a single TCP socket before publishing ownership files."""
    sockets = bind_listen_sockets(host, port)
    primary = sockets[0]
    for extra in sockets[1:]:
        try:
            extra.close()
        except OSError:
            pass
    return primary


def sockets_bind_ipv4_loopback(sockets: list[socket.socket]) -> bool:
    """Return True iff at least one bound socket listens specifically on IPv4 127.0.0.1."""
    for sock in sockets:
        try:
            if (
                sock.family == socket.AF_INET
                and sock.getsockname()[0] == "127.0.0.1"
            ):
                return True
        except OSError:
            continue
    return False


def _is_real_uvicorn_run(uvicorn_mod) -> bool:
    """True when ``uvicorn.run`` is the real uvicorn entrypoint (not monkeypatched by tests)."""
    try:
        uvicorn_main = importlib.import_module("uvicorn.main")
    except Exception:  # noqa: BLE001
        return False
    real_run = getattr(uvicorn_main, "run", None)
    return real_run is not None and getattr(uvicorn_mod, "run", None) is real_run


def serve(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    app: str = DEFAULT_APP,
) -> int:
    from spend_app.config import load_user_env

    load_user_env()
    try:
        host = validate_bind_host(host)
        proxies = trusted_proxies()
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if port <= 0 or port > 65535:
        raise SystemExit(f"invalid port {port}")

    ensure_directories()
    log_path = configure_logging()
    validate_bind_host(host)
    if (
        os.getenv("BURNRATE_CENTRAL_SERVER", "").strip().lower() in {"1", "true", "yes"}
        and not os.getenv("BURNRATE_ACCESS_TOKEN", "").strip()
    ):
        logging.warning(
            "Central server has no BURNRATE_ACCESS_TOKEN: anonymous API access is denied "
            "until an admin token is configured."
        )
    mutex = acquire_mutex(mutex_name())
    if mutex is False:
        logging.info("BURNRATE dashboard already running (mutex %s held)", mutex_name())
        _close_root_handlers()
        return 0

    pid_path: Path | None = None
    port_path: Path | None = None
    wrote_port_sentinel = False
    sockets: list[socket.socket] = []
    cleaned = False
    prev_port_env = os.environ.get("BURNRATE_PORT")
    port_env_set = False

    def _port_file_matches_ours(target: Path) -> bool:
        if _is_link_or_surrogate(target):
            return False
        if wrote_port_sentinel:
            return _is_port_sentinel(target)
        return read_port(target) == port

    def _cleanup() -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        try:
            rdir = run_dir()
            if not _is_link_or_surrogate(rdir):
                if pid_path is not None:
                    if (
                        not _is_link_or_surrogate(pid_path)
                        and read_pid(pid_path) == os.getpid()
                    ):
                        pid_path.unlink(missing_ok=True)
                        try:
                            if port_path is not None and _port_file_matches_ours(port_path):
                                port_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                elif port_path is not None and _port_file_matches_ours(port_path):
                    port_path.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
        finally:
            if port_env_set:
                if prev_port_env is None:
                    os.environ.pop("BURNRATE_PORT", None)
                else:
                    os.environ["BURNRATE_PORT"] = prev_port_env
            release_mutex(mutex)
            try:
                atexit.unregister(_cleanup)
            except Exception:  # noqa: BLE001
                pass

    atexit.register(_cleanup)
    try:
        import uvicorn

        use_prebound = _is_real_uvicorn_run(uvicorn)
        if use_prebound:
            try:
                sockets = bind_listen_sockets(host, port)
            except OSError:
                logging.error("BURNRATE could not bind %s:%s", host, port)
                _close_root_handlers()
                raise
            ipv4_loopback_bound = sockets_bind_ipv4_loopback(sockets)
        else:
            ipv4_loopback_bound = _clean_host(host).lower() in {
                "127.0.0.1",
                "localhost",
            }

        if ipv4_loopback_bound:
            port_path = write_port(port)
            pid_path = write_pid()
        else:
            wrote_port_sentinel = True
            port_path = write_port_sentinel()
            pid_path = write_pid()
        # Run incremental collection on the background scheduler thread by default
        # instead of keeping a second frozen Python process resident 24/7. Users
        # with multi-GB transcript backlogs can still opt in via BURNRATE_COLLECTOR_PROCESS=1.
        os.environ.setdefault("BURNRATE_COLLECTOR_PROCESS", "0")
        # Desktop notifications come from the service (see spend_app.notify);
        # BURNRATE_DESKTOP_NOTIFICATIONS=0 in the per-user .env turns them off.
        os.environ.setdefault("BURNRATE_DESKTOP_NOTIFICATIONS", "1")
        os.environ["BURNRATE_PORT"] = str(port)
        port_env_set = True
        # Running again, by any launcher, ends an explicit stop; the watchdog resumes.
        try:
            rdir = run_dir()
            stopped_path = rdir / "stopped"
            if not _is_link_or_surrogate(rdir) and not _is_link_or_surrogate(stopped_path):
                stopped_path.unlink(missing_ok=True)
        except OSError:
            pass

        # Close the bootstrap RotatingFileHandler before uvicorn's dictConfig opens
        # its own RotatingFileHandler on dashboard.log (prevents WinError 32 on rollover).
        _close_root_handlers()
        uvicorn_kwargs = dict(
            host=host,
            port=port,
            log_config=_log_config(log_path),
            access_log=False,
            proxy_headers=bool(proxies),
            forwarded_allow_ips=list(proxies) if proxies else None,
            timeout_graceful_shutdown=25,
        )
        if use_prebound:
            config = uvicorn.Config(app, **uvicorn_kwargs)
            try:
                uvicorn.Server(config).run(sockets=sockets)
            except KeyboardInterrupt:
                pass
        else:
            uvicorn.run(app, **uvicorn_kwargs)
    finally:
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass
        _cleanup()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    return serve(host=args.host, port=args.port, app=args.app)


if __name__ == "__main__":
    raise SystemExit(main())
