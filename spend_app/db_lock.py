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

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SUFFIX = ".init.lock"
TIMEOUT_SECONDS = 600.0

_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_HELD: dict[str, list] = {}  # key -> [depth, file handle]


def _key(db_path: Path) -> str:
    return os.path.normcase(str(Path(db_path).resolve()))


def _try_lock(handle) -> bool:
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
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
    """Hold the database's start-up lock. Waits for another process; raises ``TimeoutError`` if it never frees."""
    path = Path(db_path)
    if str(path) == ":memory:":
        yield
        return
    key = _key(path)
    with _GUARD:
        thread_lock = _THREAD_LOCKS.setdefault(key, threading.RLock())
    with thread_lock:
        held = _HELD.get(key)
        if held is not None:  # this thread already holds it
            held[0] += 1
            try:
                yield
            finally:
                held[0] -= 1
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(f"{path}{SUFFIX}", "a+b")  # noqa: SIM115 - closed in the finally below
        try:
            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b"\0")
                handle.flush()
            limit = TIMEOUT_SECONDS if timeout is None else timeout
            deadline = time.monotonic() + limit
            while not _try_lock(handle):
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"another process has held the start-up lock of {path.name} for {limit:.0f} s"
                    )
                time.sleep(0.02)
            _HELD[key] = [1, handle]
            try:
                yield
            finally:
                _HELD.pop(key, None)
                _unlock(handle)
        finally:
            handle.close()
