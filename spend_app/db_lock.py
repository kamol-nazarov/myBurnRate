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
# database's files has to know it (see ``unlink_if_free``).
OWN_SIDECAR_SUFFIXES = (SUFFIX,)
TIMEOUT_SECONDS = 600.0
FIRST_CREATE_SECONDS = 30.0

_GUARD = threading.Lock()
_STATES: dict[str, "_State"] = {}


class _State:
    """The lock as one process holds it: shared by its threads, so a thread never waits for a thread."""

    def __init__(self) -> None:
        self.mutex = threading.Lock()  # held only while the operating-system lock is taken or dropped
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
        raise OSError(exc.errno, f"cannot take the start-up lock {handle.name}: {exc.strerror or exc}") from exc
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
    with state.mutex:
        if state.depth == 0:
            state.handle = _take(path, TIMEOUT_SECONDS if timeout is None else timeout)
        state.depth += 1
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
            exc.errno, f"cannot create or open the start-up lock file {lock_path}: {exc.strerror or exc}"
        ) from exc
    try:
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + limit
        while not _try_lock(handle):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"another process has held the start-up lock of {path.name} for {limit:.0f} s")
            time.sleep(0.02)
    except BaseException:
        handle.close()
        raise
    return handle


_FIRST_CREATE: dict[str, threading.Lock] = {}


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
        raise TimeoutError(f"another thread has been creating or migrating {path.name} for {timeout:.0f} s")
    try:
        yield
    finally:
        lock.release()


def unlink_if_free(lock_file: Path, *, patience: float = 0.5) -> bool:
    """Remove a ``<db>.init.lock`` only if no process holds or waits for it (a file unlinked under a
    holder splits the next lock onto a different file). True when it is gone.

    A holder that has just exited, or a scanner that has the file open for a moment, gets ``patience``
    seconds to let go.
    """
    lock_file = Path(lock_file)
    name = lock_file.name
    if not name.endswith(SUFFIX):
        return False
    database = lock_file.with_name(name[: -len(SUFFIX)])
    deadline = time.monotonic() + max(0.0, patience)
    while True:
        try:
            with exclusive(database, timeout=0):
                pass
            lock_file.unlink(missing_ok=True)
            return True
        except (TimeoutError, OSError):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
