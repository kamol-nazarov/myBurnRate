"""Which processes have the database open, and whether the last shutdown was verified clean.

``initialize`` used to run a whole-file ``PRAGMA quick_check`` in every process
start. That scan grows with the file (about 8 s at 1M events), yet it only
matters after a shutdown that may have left damage. This module records, in a
sidecar directory next to the database, enough to tell the two apart:

``<db>.lifecycle/``
    ``lock``         one byte, locked while a process reads or edits the records.
    ``<pid>-<stamp>.lease``
                     one per live process that opened the database. It is removed
                     by a normal exit; a lease whose process is gone marks a crash.
    ``clean.json``   written by the LAST process to exit, after a full WAL
                     checkpoint: the app and schema version plus a fingerprint of
                     the database files. The first process to open the database
                     deletes it, so it can never outlive a later write.
    ``verified.json`` when a whole-file check last passed.
    ``corrupt.json`` the background check found damage; writes stop until recovery.

A start may skip the blocking check only when no lease is dead, no damage is
recorded, and either ``clean.json`` still matches the files on disk (and the
last full check is recent), or every live peer itself started from a verified
state. Everything else (an upgrade, a missing or unreadable record, files that
changed, a crashed process) counts as uncertain and runs the full check.

Nothing here imports ``spend_app.db``; the check itself is passed in.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

SUFFIX = ".lifecycle"
LOCK_TIMEOUT_SECONDS = 10.0
# Even on a chain of clean shutdowns, a whole-file check at least this often.
MAX_UNVERIFIED_SECONDS = 7 * 24 * 3600
_STILL_ACTIVE = 259


class DatabaseRepairingError(RuntimeError):
    """The database failed its integrity check; it is read-only until it is repaired."""


# ---------------------------------------------------------------- processes


def process_stamp(pid: int) -> str | None:
    """A token that is the same for one process's whole life, or None when ``pid`` is not running."""
    if type(pid) is not int or pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            # Access denied means it is running; anything else means it is not.
            return "?" if ctypes.get_last_error() == 5 else None
        try:
            code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
                return None
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not kernel32.GetProcessTimes(
                handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)
            ):
                return "?"
            return str((created.dwHighDateTime << 32) | created.dwLowDateTime)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    except OSError:
        return None
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            tail = handle.read().rsplit(b")", 1)[1].split()
        return tail[19].decode("ascii")  # starttime, field 22
    except (OSError, IndexError, ValueError):
        return "?"


def _same_process(recorded_pid: int, recorded_stamp: str) -> bool:
    current = process_stamp(recorded_pid)
    if current is None:
        return False
    return current == recorded_stamp or "?" in (current, recorded_stamp)


# --------------------------------------------------------------------- files


def directory(db_path: Path) -> Path:
    return Path(f"{db_path}{SUFFIX}")


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, value: dict) -> None:
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


def _unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


@contextmanager
def _locked(folder: Path, timeout: float = LOCK_TIMEOUT_SECONDS, name: str = "lock"):
    """Hold a lock byte in the folder. Dies with the process, so a crash never leaves it held."""
    folder.mkdir(parents=True, exist_ok=True)
    handle = open(folder / name, "a+b")  # noqa: SIM115 - released in finally
    try:
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("lifecycle lock busy") from None
                time.sleep(0.02)
        try:
            yield
        finally:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        handle.close()


def fingerprint(db_path: Path) -> dict | None:
    """What the database files look like now; None when that cannot be told."""
    try:
        stat = db_path.stat()
        with open(db_path, "rb") as handle:
            first_page = handle.read(4096)
        wal = Path(f"{db_path}-wal")
        wal_size = wal.stat().st_size if wal.exists() else 0
        if Path(f"{db_path}-journal").exists():
            return None
    except OSError:
        return None
    return {
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "wal": wal_size,
        "head": hashlib.sha1(first_page).hexdigest(),
    }


def _versions() -> dict:
    from spend_app import __version__
    from spend_app.db import SCHEMA_VERSION

    return {"version": __version__, "schema": SCHEMA_VERSION}


# ------------------------------------------------------------------ sessions


@dataclass
class Decision:
    """What a start may do about the whole-file check, and why."""

    blocking: bool
    reason: str
    dead_leases: tuple[Path, ...] = field(default_factory=tuple)


@dataclass
class _Session:
    folder: Path
    lease: Path
    started_clean: bool = False
    verified: bool = False  # a whole-file check passed in this process's lifetime
    background_started: bool = False


_SESSIONS: dict[str, _Session] = {}
_SESSIONS_LOCK = threading.Lock()
_BEGIN_LOCK = threading.Lock()  # threads of one process start together (service lifespan and scheduler)
_ATEXIT_REGISTERED = False
# Set by tests that kill a child process instead of exiting it.
DISABLE_ATEXIT_ENV = "BURNRATE_LIFECYCLE_NO_ATEXIT"


_KEYS: dict[str, str] = {}


def _key(db_path: Path) -> str:
    """The path's identity. ``resolve`` is a syscall on Windows and ``connect`` asks on every open."""
    text = str(db_path)
    key = _KEYS.get(text)
    if key is None:
        key = _KEYS[text] = os.path.normcase(str(Path(db_path).resolve()))
    return key


def _peers(folder: Path) -> tuple[list[dict], list[Path]]:
    """Live leases and dead lease files, ignoring this process's own."""
    live: list[dict] = []
    dead: list[Path] = []
    own = os.getpid()
    for lease in sorted(folder.glob("*.lease")):
        record = _read_json(lease)
        pid = record.get("pid") if record else None
        stamp = record.get("stamp") if record else None
        if type(pid) is not int or type(stamp) is not str:
            dead.append(lease)  # unreadable: cannot be vouched for
        elif pid == own and stamp == process_stamp(own):
            continue
        elif _same_process(pid, stamp):
            live.append(record)
        else:
            dead.append(lease)
    return live, dead


def begin(db_path: Path) -> Decision:
    """Register this process as a user of the database and decide about the blocking check.

    The lease is written before ``clean.json`` is read, both under the folder
    lock, so a process that is exiting either finishes before this runs (and
    its record is judged against the files) or sees this lease and writes none.
    """
    db_path = Path(db_path)
    key = _key(db_path)
    with _BEGIN_LOCK:
        return _begin_locked(db_path, key)


def _begin_locked(db_path: Path, key: str) -> Decision:
    with _SESSIONS_LOCK:
        known = _SESSIONS.get(key)
    if known is not None:
        return Decision(known.started_clean is False, "already open in this process")
    folder = directory(db_path)
    try:
        with _locked(folder):
            stamp = process_stamp(os.getpid()) or "?"
            lease = folder / f"{os.getpid()}-{stamp}.lease"
            versions = _versions()
            record = {"pid": os.getpid(), "stamp": stamp, "clean": False, **versions}
            _write_json(lease, record)
            decision = _decide(db_path, folder)
            record["clean"] = not decision.blocking
            _write_json(lease, record)
            if not decision.blocking and decision.reason in {"no database yet"}:
                _write_json(folder / "verified.json", {"at": time.time()})
    except (OSError, TimeoutError) as exc:
        # Cannot read or write the records: uncertain by definition.
        return Decision(True, f"lifecycle records unavailable: {exc}")
    with _SESSIONS_LOCK:
        _SESSIONS[key] = _Session(folder, lease, started_clean=not decision.blocking)
    _register_atexit()
    return decision


def _decide(db_path: Path, folder: Path) -> Decision:
    live, dead = _peers(folder)
    clean_path = folder / "clean.json"
    clean = _read_json(clean_path)
    _unlink(clean_path)  # the claim: no later start can see this record
    if dead:
        return Decision(True, "a process did not exit cleanly", tuple(dead))
    if (folder / "corrupt.json").exists():
        return Decision(True, "damage was recorded")
    if not db_path.exists() or db_path.stat().st_size == 0:
        return Decision(False, "no database yet")
    verified = _read_json(folder / "verified.json") or {}
    age = time.time() - float(verified.get("at") or 0)
    if not 0 <= age <= MAX_UNVERIFIED_SECONDS:
        return Decision(True, "no recent full check")
    if clean is not None:
        if {k: clean.get(k) for k in _versions()} != _versions():
            return Decision(True, "version changed since the last shutdown")
        if clean.get("files") != fingerprint(db_path):
            return Decision(True, "database files changed since the last shutdown")
        return Decision(False, "verified clean shutdown")
    if live and all(peer.get("clean") for peer in live):
        return Decision(False, "a live peer started from a verified state")
    return Decision(True, "no clean shutdown record")


def checked(db_path: Path, decision: Decision | None = None, *, repaired: bool = False) -> None:
    """A whole-file check just passed, or (``repaired``) a recovery made the database whole."""
    folder = directory(Path(db_path))
    try:
        with _locked(folder):
            _write_json(folder / "verified.json", {"at": time.time()})
            if repaired:
                _unlink(folder / "corrupt.json")
                clear_halt(db_path)
            for lease in decision.dead_leases if decision else ():
                _unlink(lease)
            with _SESSIONS_LOCK:
                session = _SESSIONS.get(_key(db_path))
            if session is not None:
                session.started_clean = True
                session.verified = True
                record = _read_json(session.lease)
                if record is not None:
                    _write_json(session.lease, {**record, "clean": True})
    except (OSError, TimeoutError):
        pass


def end(db_path: Path) -> None:
    """Leave the database. The last process out, after a full checkpoint, records a clean shutdown."""
    db_path = Path(db_path)
    with _SESSIONS_LOCK:
        session = _SESSIONS.pop(_key(db_path), None)
    if session is None:
        return
    if not db_path.is_file() or not session.folder.is_dir():
        return  # the database (or its whole folder) is gone; there is nothing to record
    try:
        with _locked(session.folder, timeout=3.0):
            _unlink(session.lease)
            live, dead = _peers(session.folder)
            if live or dead or (session.folder / "corrupt.json").exists():
                return
            if not _checkpoint(db_path):
                return
            files = fingerprint(db_path)
            if files is None or files["wal"] != 0:
                return
            _write_json(session.folder / "clean.json", {**_versions(), "files": files, "at": time.time()})
    except (OSError, TimeoutError):
        return


def _checkpoint(db_path: Path) -> bool:
    """Move the whole WAL into the main file and leave no WAL behind. True when it is empty."""
    if not db_path.is_file():
        return False
    try:
        connection = sqlite3.connect(db_path, timeout=2.0)
        try:
            row = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return False
    return row is not None and int(row[0]) == 0


def _end_all() -> None:
    with _SESSIONS_LOCK:
        paths = [session.folder for session in _SESSIONS.values()]
    for folder in paths:
        end(Path(str(folder)[: -len(SUFFIX)]))


def _register_atexit() -> None:
    global _ATEXIT_REGISTERED
    if _ATEXIT_REGISTERED or os.environ.get(DISABLE_ATEXIT_ENV):
        return
    _ATEXIT_REGISTERED = True
    atexit.register(_end_all)


# ------------------------------------------------------- damage found mid-run

_HALTED: set[str] = set()
_HALT_CACHE: dict[str, tuple[float, bool]] = {}
_HALT_RECHECK_SECONDS = 1.0


def halted(db_path: Path) -> bool:
    """True while this database must not be written. Costs one stat per second per path."""
    key = _key(db_path)
    if key in _HALTED:
        return True
    now = time.monotonic()
    seen = _HALT_CACHE.get(key)
    if seen is not None and now - seen[0] < _HALT_RECHECK_SECONDS:
        return seen[1]
    present = (directory(Path(db_path)) / "corrupt.json").exists()
    _HALT_CACHE[key] = (now, present)
    return present


def mark_corrupt(db_path: Path, reason: str) -> None:
    key = _key(db_path)
    _HALTED.add(key)
    folder = directory(Path(db_path))
    try:
        folder.mkdir(parents=True, exist_ok=True)
        _write_json(folder / "corrupt.json", {"at": time.time(), "by": os.getpid(), "reason": reason[:300]})
    except OSError:
        pass  # the in-process halt still holds


def clear_halt(db_path: Path) -> None:
    _HALTED.discard(_key(db_path))
    _HALT_CACHE.pop(_key(db_path), None)


def require_writable(db_path: Path) -> None:
    if halted(db_path):
        raise DatabaseRepairingError("The database is being repaired; writes resume when it is done.")


# Set when this process should shut down gracefully (the service watches it).
EXIT_REQUESTED = threading.Event()


def start_background_check(db_path: Path, probe: Callable[[Path], bool]) -> threading.Thread | None:
    """Start the deferred whole-file check once, if this start skipped the blocking one.

    The service calls this after its first collection pass, so the scan never
    competes with that pass for the disk. Damage found halts writes and asks the
    service to exit; the desktop's normal restart path starts it again, and that
    start runs the full blocking check and repair.
    """
    with _SESSIONS_LOCK:
        session = _SESSIONS.get(_key(db_path))
        if session is None or session.verified or session.background_started:
            return None
        session.background_started = True
    return background_check(db_path, probe, on_corrupt=EXIT_REQUESTED.set)


def background_check(
    db_path: Path,
    probe: Callable[[Path], bool],
    *,
    on_corrupt: Callable[[], None] | None = None,
) -> threading.Thread:
    """Run the whole-file check on a low-priority thread. One process per database does it at a time.

    ``probe`` returns True when the database is damaged (``db._probe_database_corrupt``).
    """
    db_path = Path(db_path)
    folder = directory(db_path)

    def _run() -> None:
        _lower_priority()
        try:
            with _locked(folder, timeout=0.0, name="check.lock"):
                if probe(db_path):
                    mark_corrupt(db_path, "the background integrity check failed")
                    if on_corrupt is not None:
                        on_corrupt()
                else:
                    checked(db_path)
        except (OSError, TimeoutError):
            return  # another process is checking, or the records are unavailable
        except Exception:  # noqa: BLE001 - a failed probe must never take the service down
            logging.getLogger(__name__).warning("Background integrity check failed to run", exc_info=True)

    thread = threading.Thread(target=_run, name="burnrate-integrity-check", daemon=True)
    thread.start()
    return thread


def _lower_priority() -> None:
    try:
        if os.name == "nt":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            # THREAD_MODE_BACKGROUND_BEGIN lowers this thread's CPU, I/O and memory priority.
            kernel32.SetThreadPriority(kernel32.GetCurrentThread(), 0x00010000)
        else:
            os.nice(10)
    except (OSError, AttributeError):
        pass
