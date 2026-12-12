"""One operating-system lock per database file, for the steps that must not interleave across processes.

The desktop, its tracker and the collector can start together on the same file. Three things go
wrong when their start-up steps interleave, and each is a lock held by the wrong number of
processes rather than a SQLite problem:

* two processes both probe a damaged file and both restore it, the second restore replacing a
  database the first had already repaired and written to;
* a process finds the file another one has just created, before that one installed the schema, and
  refuses to start;
* two migrations run at once.

``exclusive`` is held across the probe, the restore and the schema creation or upgrade of the first
``initialize`` in a process, so whoever waits looks at the file only after the holder is done. The
lock is an ordinary byte-range lock on a sidecar file: the operating system drops it when the holder
exits or is killed, so a crash cannot leave it held. Within a process it is re-entrant.
"""

from __future__ import annotations

import errno
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SUFFIX = ".init.lock"
# The file BURNRATE keeps beside a database that is not part of it; anything that lists or removes a
# database's files has to know it. It is never removed while a process may hold or wait for it: on
# POSIX that would split the next lock onto another file.
OWN_SIDECAR_SUFFIXES = (SUFFIX,)
TIMEOUT_SECONDS = 600.0
FIRST_CREATE_SECONDS = 30.0

_GUARD = threading.Lock()
_STATES: dict[str, _State] = {}


class _State:
    """The lock as one process holds it: shared by its threads, so a thread never waits for a thread."""

    def __init__(self) -> None:
        self.mutex = (
            threading.Lock()
        )  # held only while the operating-system lock is taken or dropped
        self.depth = 0
        self.handle = None


def _key(db_path: Path) -> str:
    return os.path.normcase(str(Path(db_path).resolve()))


# EACCES / EDEADLK(36): what the C runtime's byte-range locking reports for "another process holds it".
# A Win32 error code, when the exception carries one, is exact: only ERROR_LOCK_VIOLATION is contention
# (ERROR_ACCESS_DENIED, 5, is a permission problem and must surface at once).
_CRT_CONTENTION = {errno.EACCES, errno.EDEADLK, 36}
_WIN32_LOCK_VIOLATION = 33


def _try_lock(handle) -> bool:
    """True when the lock was taken, False when another process holds it; any other failure raises."""
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except OSError as exc:
        winerror = getattr(exc, "winerror", None)
        if winerror is not None:
            contended = winerror == _WIN32_LOCK_VIOLATION
        else:
            contended = exc.errno in _CRT_CONTENTION or exc.errno == errno.EAGAIN
        if contended:
            return False
        raise OSError(
            exc.errno,
            f"cannot take the start-up lock {handle.name}: {exc.strerror or exc}",
        ) from exc
    return True


def _unlock(handle) -> None:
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


def is_held(db_path: Path) -> bool:
    """True when a process holds the database's start-up lock right now.

    ``initialize`` holds it from the corruption probe to the end of the schema work, so
    a held lock means a process really is initializing or upgrading this file. The probe
    takes the same byte range non-blocking and drops it again at once: ``exclusive`` and
    ``_take`` retry every 20 ms for up to ``TIMEOUT_SECONDS``, so a lock held for the few
    microseconds between ``_try_lock`` and ``_unlock`` cannot make ``initialize`` fail.

    A caller reads this as "starting", never as "busy": it is a read-only observation.
    """
    path = Path(db_path)
    if str(path) == ":memory:":
        return False
    lock_path = Path(f"{path}{SUFFIX}")
    try:
        if lock_path.stat().st_size == 0:
            # A holder writes one byte before taking the lock, so an empty file is free.
            return False
        handle = open(lock_path, "r+b")  # noqa: SIM115 - always closed in finally
    except OSError:
        return False
    try:
        try:
            took = _try_lock(handle)
        except OSError:
            return False
        if not took:
            return True
        _unlock(handle)
        return False
    finally:
        handle.close()


@contextmanager
def exclusive(db_path: Path, *, timeout: float | None = None):
    """Hold the database's start-up lock. Waits for another process; raises ``TimeoutError`` if it never frees.

    Threads of one process share it (a thread that arrives while another holds it goes straight
    in): the in-process steps already have their own locks, and a thread that holds some other
    lock of this application while it calls ``initialize`` must never be made to wait for a thread
    that needs that lock to finish (see the lock-order test in test_db_rw_wal_recovery).
    """
    path = Path(db_path)
    if str(path) == ":memory:":
        yield
        return
    key = _key(path)
    with _GUARD:
        state = _STATES.setdefault(key, _State())
    limit = TIMEOUT_SECONDS if timeout is None else timeout
    deadline = time.monotonic() + limit
    # Another thread of this process may be waiting for the operating-system lock: that wait is part
    # of this caller's own time budget.
    if not state.mutex.acquire(timeout=max(0.0, limit)):
        raise TimeoutError(
            f"another thread has been taking the start-up lock of {path.name} for {limit:.0f} s"
        )
    try:
        if state.depth == 0:
            state.handle = _take(path, max(0.0, deadline - time.monotonic()))
        state.depth += 1
    finally:
        state.mutex.release()
    try:
        yield
    finally:
        with state.mutex:
            state.depth -= 1
            if state.depth == 0:
                handle, state.handle = state.handle, None
                _unlock(handle)
                handle.close()


def _take(path: Path, limit: float):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = f"{path}{SUFFIX}"
    try:
        handle = open(lock_path, "a+b")  # noqa: SIM115 - closed by the caller, or here on failure
    except OSError as exc:
        raise OSError(
            exc.errno,
            f"cannot create or open the start-up lock file {lock_path}: {exc.strerror or exc}",
        ) from exc
    try:
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + limit
        while not _try_lock(handle):
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"another process has held the start-up lock of {path.name} for {limit:.0f} s"
                )
            time.sleep(0.02)
    except BaseException:
        handle.close()
        raise
    return handle


_FIRST_CREATE: dict[str, threading.Lock] = {}


def _owned_handle(path: Path):
    """The first-create mutex serializes changes to the receipt after the lock byte."""
    if str(path) == ":memory:":
        return None
    key = _key(path)
    with _GUARD:
        state = _STATES.get(key)
    return state.handle if state is not None and state.depth else None


def _creation_id(path: Path) -> bytes:
    info = path.stat()
    if not info.st_ino:
        return b""
    return f"create-v1:{info.st_dev}:{info.st_ino}".encode("ascii")


def mark_creating(path: Path) -> None:
    """Identify a new empty file before SQLite can leave a header without a schema.

    Only an initializer holding the startup lock may leave this receipt. The
    lock file already outlives process crashes. Byte zero stays reserved for
    the OS lock. No path or application data is stored on the sidecar.
    """
    handle = _owned_handle(path)
    if handle is None:
        return
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if path.stat().st_size:
            raise FileExistsError("Database appeared during first creation") from None
    else:
        os.close(fd)
    receipt = _creation_id(path)
    if receipt:
        handle.seek(1)
        existing = handle.read(128)
        # Two first-openers can both append the initial zero before one
        # obtains the lock. Only that padding or our receipt may be replaced.
        if existing.strip(b"\0") and not existing.startswith(b"create-v1:"):
            raise RuntimeError("Unrecognized database creation receipt")
        handle.truncate(1)
        handle.write(receipt)
        handle.flush()
        os.fsync(handle.fileno())


def interrupted_creation(path: Path) -> bool:
    """Require both ownership of the OS lock and an exact match to the empty file."""
    handle = _owned_handle(path)
    if handle is None:
        return False
    expected = _creation_id(path)
    handle.seek(1)
    return bool(expected) and handle.read(128) == expected


def finish_creation(path: Path) -> None:
    handle = _owned_handle(path)
    if handle is not None and interrupted_creation(path):
        handle.truncate(1)
        handle.flush()


@contextmanager
def first_create(db_path: Path, *, timeout: float = FIRST_CREATE_SECONDS):
    """The threads of this process take turns creating or migrating one database.

    Taken only when a database is not yet current, so ordinary calls never meet it. A thread that
    waits here re-inspects the file afterwards (it is usually done by then). Unlike the start-up
    lock this one is exclusive between threads, which is safe only because it is held for the
    schema work alone and a waiter gives up after ``timeout`` instead of waiting for ever.
    """
    path = Path(db_path)
    if str(path) == ":memory:":
        yield
        return
    key = _key(path)
    with _GUARD:
        lock = _FIRST_CREATE.setdefault(key, threading.Lock())
    if not lock.acquire(timeout=timeout):
        raise TimeoutError(
            f"another thread has been creating or migrating {path.name} for {timeout:.0f} s"
        )
    try:
        yield
    finally:
        lock.release()
