"""Per-source ingest run records.

Adapters persist rows through ``spend_app.adapters.common``. The scheduler
iterates ``spend_app.providers.REGISTRY`` and wraps each adapter so one
failure cannot abort the rest of the cycle.

A scheduled local pass that changes nothing for a source no longer adds a
row per pass. While ``scheduled_pass`` is in effect, a run that wrote nothing
and ended with the status and error of that source's latest row, a row an
earlier scheduled pass of this process wrote, only moves that row's
``finished_at``: the episode keeps the ``started_at`` of its first run. Readers
get "last attempt" from ``finished_at`` and "since when" from ``started_at``.
Each pass still leaves its own record: a run never folds into a row the same
pass wrote, the CLI and the admin jobs keep one row per run, and no row another
process wrote is ever rewritten.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator

from spend_app.db import collection_schemas, utc_now
from spend_app.redact import redact

_SCHEDULED_PASS: ContextVar[bool] = ContextVar("scheduled_ingest_pass", default=False)
# (database file, source) -> id of the latest row an earlier scheduled pass of this process wrote.
_EARLIER_RUNS: dict[tuple[str, str], int] = {}
# The same for the pass in progress. Its rows become foldable once the pass has finished.
_THIS_PASS: ContextVar[dict | None] = ContextVar("scheduled_ingest_pass_runs", default=None)


@contextmanager
def scheduled_pass() -> Iterator[None]:
    """Mark the runs written inside as belonging to one scheduled local pass."""
    token = _SCHEDULED_PASS.set(True)
    pushed = _THIS_PASS.get() is None
    written_token = _THIS_PASS.set({}) if pushed else None
    try:
        with collection_schemas():
            yield
    finally:
        if pushed:
            _EARLIER_RUNS.update(_THIS_PASS.get())
            _THIS_PASS.reset(written_token)
        _SCHEDULED_PASS.reset(token)


def reset_state() -> None:
    """Forget which rows this process wrote (tests)."""
    _EARLIER_RUNS.clear()


def _foldable(source: str) -> bool:
    # Sync receipts keep their own history and are not written by a local pass.
    return _SCHEDULED_PASS.get() and not source.startswith("sync:")


def _database_file(connection: sqlite3.Connection) -> str | None:
    row = connection.execute("PRAGMA database_list").fetchone()
    # An in-memory database has no file to tell apart from another one.
    return os.path.normcase(os.path.abspath(row[2])) if row is not None and row[2] else None


@dataclass
class IngestRun:
    connection: sqlite3.Connection
    source: str
    id: int
    events_written: int = 0
    started_at: str | None = None
    usage_rows_changed: int | None = None

    @classmethod
    def start(cls, connection: sqlite3.Connection, source: str) -> "IngestRun":
        started_at = utc_now()
        cursor = connection.execute(
            "INSERT INTO ingest_runs(source, started_at, status, events_written) VALUES(?, ?, 'running', 0)",
            (source, started_at),
        )
        return cls(connection=connection, source=source, id=int(cursor.lastrowid), started_at=started_at)

    def finish(self, *, status: str, error: str | None = None) -> None:
        clean_error = redact(error, 1000) if error is not None else None
        finished_at = utc_now()
        database = _database_file(self.connection) if _foldable(self.source) else None
        own = _EARLIER_RUNS.get((database, self.source)) if database is not None else None
        if (own is not None and not self.events_written and not self.usage_rows_changed
                and self._repeats(own, status, clean_error)):
            self.connection.execute("DELETE FROM ingest_runs WHERE id=?", (self.id,))
            self.connection.execute("UPDATE ingest_runs SET finished_at=? WHERE id=?", (finished_at, own))
            self.id = own
            return
        self.connection.execute(
            "UPDATE ingest_runs SET finished_at=?, status=?, events_written=?, error=?, usage_rows_changed=? WHERE id=?",
            (finished_at, status, self.events_written, clean_error, self.usage_rows_changed, self.id),
        )
        if database is not None:
            _THIS_PASS.get()[(database, self.source)] = self.id

    def _repeats(self, own: int, status: str, clean_error: str | None) -> bool:
        """True when this run says exactly what our latest row, still the source's latest, says."""
        latest = self.connection.execute(
            "SELECT id, status, error, events_written, usage_rows_changed FROM ingest_runs "
            "WHERE source=? AND id<>? ORDER BY id DESC LIMIT 1",
            (self.source, self.id),
        ).fetchone()
        return (
            latest is not None
            and latest[0] == own
            and latest[1] == status
            and latest[2] == clean_error
            and not latest[3]
            and not latest[4]
        )
