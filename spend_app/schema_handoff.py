"""Clean handoff when a newer BURNRATE version has upgraded the database.

A process that finds the database at a schema newer than the one it supports must
not keep working against it.  The older news is not a crash: it is a handoff.  The
first reader to notice records it here, which happens exactly once per process:

* one WARNING, never a traceback;
* the scheduler stops admitting jobs and every running job ends quietly;
* API requests answer ``503`` with the stable code ``APP-904``;
* the windowless service exits with :data:`EXIT_CODE` so a newer desktop or
  supervisor can take over;
* once recorded, ``db.connect`` refuses further writes, so an old process can
  never store rows into a database a newer version owns.

Nothing here imports the database, FastAPI or APScheduler, so every layer can use
it without an import cycle.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path

LOG = logging.getLogger("burnrate.handoff")

# The stable API code for "a newer version upgraded the database" (APP-904 in
# spend_app.error_codes), and the exit status of the service in that state.
ERROR_CODE = "APP-904"
# EX_TEMPFAIL: "try again later". Distinct from 0 (ordinary stop), 1 (crash) and
# 2 (bad usage), so a supervisor can tell this handoff from either.
EXIT_CODE = getattr(os, "EX_TEMPFAIL", 75)

SUPPORTED_MESSAGE = (
    "Database uses a newer schema; upgrade this application before opening it"
)


class DatabaseUpgradedError(RuntimeError):
    """The database was migrated by a newer BURNRATE version than this one.

    Still a ``RuntimeError`` with the original message, so callers and tests that
    already handle the old failure keep working.
    """

    def __init__(
        self,
        database_version: int | None = None,
        supported_version: int | None = None,
        *,
        path: Path | str | None = None,
    ) -> None:
        self.database_version = database_version
        self.supported_version = supported_version
        self.path = None if path is None else str(path)
        super().__init__(SUPPORTED_MESSAGE)


_LOCK = threading.Lock()
# A handoff recorded without a usable path still stops this process's database.
_ANY_PATH = "*"
# Normalised path keys handed over to a newer version. Replaced whole (never
# mutated) so is_upgraded() reads it without a lock.
_UPGRADED: frozenset[str] = frozenset()
_ERRORS: dict[str, DatabaseUpgradedError] = {}
_LISTENERS: list[Callable[[DatabaseUpgradedError], None]] = []


def _path_keys(path: Path | str | None) -> tuple[str, ...]:
    if path is None:
        return (_ANY_PATH,)
    text = os.fspath(path)
    if not text:
        return (_ANY_PATH,)
    keys = {os.path.normcase(text)}
    try:
        keys.add(os.path.normcase(str(Path(text).resolve())))
    except (OSError, RuntimeError):
        pass
    return tuple(keys)


def is_upgraded(path: Path | str | None = None) -> bool:
    """True when this database (or any database, when ``path`` is None) was upgraded."""
    if not _UPGRADED:
        return False
    if path is None:
        return True
    if _ANY_PATH in _UPGRADED:
        return True
    return any(key in _UPGRADED for key in _path_keys(path))


def latched_error(path: Path | str | None = None) -> DatabaseUpgradedError | None:
    """The recorded failure for ``path``, or any recorded one when ``path`` is None."""
    if not _ERRORS:
        return None
    if path is None:
        return next(iter(_ERRORS.values()))
    for key in _path_keys(path):
        found = _ERRORS.get(key)
        if found is not None:
            return found
    return _ERRORS.get(_ANY_PATH)


def record(error: DatabaseUpgradedError, path: Path | str | None = None) -> bool:
    """Latch the handoff and log its one WARNING. True the first time only.

    Safe to call from any thread and any layer: the database probe, the scheduler
    guard and the API handler all report the same failure and only the first call
    does anything.
    """
    global _UPGRADED
    keys = _path_keys(path if path is not None else error.path)
    with _LOCK:
        if set(keys) <= _UPGRADED:
            return False
        for key in keys:
            _ERRORS.setdefault(key, error)
        _UPGRADED = _UPGRADED.union(keys)
        listeners = tuple(_LISTENERS)
    LOG.warning(
        "The BURNRATE database %s was upgraded by a newer version (schema %s; this "
        "version supports %s). Scheduled work is stopping and the app will answer "
        "%s until BURNRATE restarts. Error %s.",
        error.path or "in use",
        error.database_version if error.database_version is not None else "unknown",
        error.supported_version if error.supported_version is not None else "unknown",
        "503",
        ERROR_CODE,
    )
    for listener in listeners:
        try:
            listener(error)
        except Exception:
            LOG.debug("Handoff listener failed", exc_info=True)
    return True


def listen(callback: Callable[[DatabaseUpgradedError], None]) -> Callable[[], None]:
    """Register a handoff listener; returns a function that removes it.

    A listener registered after the handoff runs at once, so a server that starts
    late still stops.
    """
    with _LOCK:
        _LISTENERS.append(callback)
        already = tuple(_ERRORS.values())

    def remove() -> None:
        with _LOCK:
            try:
                _LISTENERS.remove(callback)
            except ValueError:
                pass

    for error in already:
        try:
            callback(error)
        except Exception:
            LOG.debug("Late handoff listener failed", exc_info=True)
    return remove


def refuse_writes(path: Path | str) -> None:
    """Raise :class:`DatabaseUpgradedError` once this database belongs to a newer version.

    Called by ``spend_app.db.connect`` so a process that has seen the newer schema
    cannot keep writing rows into it. A no-op (one global read) until then.
    """
    if not _UPGRADED:
        return
    found = latched_error(path)
    if found is not None:
        # A fresh instance each time: re-raising the recorded one would grow its
        # __traceback__ with every refusal.
        raise DatabaseUpgradedError(
            found.database_version,
            found.supported_version,
            path=found.path,
        )


def reset() -> None:
    """Forget every handoff. Tests only; a real process hands over exactly once."""
    global _UPGRADED
    with _LOCK:
        _UPGRADED = frozenset()
        _ERRORS.clear()
        _LISTENERS.clear()
