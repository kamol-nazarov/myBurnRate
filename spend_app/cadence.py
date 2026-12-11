"""Which local sources the next scheduled pass runs.

Every local source used to run on every 15-second pass although, on a busy
computer, under 3% of source runs wrote a row. Each source, and each extra
profile lane, now runs at the cadence its own activity justifies:

    active  wrote rows in the last 10 minutes            every pass
    recent  wrote rows within 24 hours                   every 60 seconds
    idle    no rows for 24 hours, not detected,
            or skipped for missing configuration         every 5 minutes

The first pass after a start runs everything, and so does the pass after a
user asks for a refresh. A source returns to active on the pass after it
writes. A failed run is not activity: a source that keeps failing retries on
the cadence of its last successful write.

The scheduler owns one ``SourceCadence`` and asks it to plan each pass. The
state is in memory, so it is lost with the process, which only means the next
start runs everything once. The freshness readers need the same intervals to
judge a source, so the pass also stores them in ``app_meta`` (``KEY``).
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from spend_app.config import LOCAL_INGEST_INTERVAL_SECONDS

ACTIVE_WINDOW_SECONDS = 10 * 60
RECENT_WINDOW_SECONDS = 24 * 60 * 60
RECENT_INTERVAL_SECONDS = 60
IDLE_INTERVAL_SECONDS = 5 * 60
TIERS = ("active", "recent", "idle")
KEY = "ingest.cadence.v1"


@dataclass(frozen=True)
class PlannedPass:
    """What one pass was asked to run."""

    at: float
    sources: tuple[str, ...]
    due: tuple[str, ...]
    deferred: tuple[str, ...]
    intervals: dict[str, int]
    tiers: dict[str, str]
    forced: bool

    def tier_counts(self) -> dict[str, int]:
        return {tier: sum(1 for value in self.tiers.values() if value == tier) for tier in TIERS}


class SourceCadence:
    """Decides which sources each scheduled pass runs. One instance per scheduler."""

    def __init__(self, *, clock=None, pass_seconds: int = LOCAL_INGEST_INTERVAL_SECONDS) -> None:
        # The monotonic clock the tiers are measured on; tests replace it.
        self.clock = clock or time.monotonic
        self.pass_seconds = max(1, int(pass_seconds))
        self._lock = threading.Lock()
        # The first pass after a start runs every source.
        self._forced = True
        # key -> (monotonic time of its last run, of its last run that wrote rows)
        self._runs: dict[str, tuple[float, float | None]] = {}
        self._intervals: dict[str, int] = {}
        self._saved: dict[str, int] | None = None

    def request_refresh(self) -> None:
        """A user asked for a refresh: every source runs on the next pass."""
        with self._lock:
            self._forced = True

    def plan(self, sources, lanes=()) -> PlannedPass:
        """The sources and profile lanes the pass starting now runs, and why the rest wait."""
        with self._lock:
            now = self.clock()
            forced, self._forced = self._forced, False
            due: list[str] = []
            deferred: list[str] = []
            intervals: dict[str, int] = {}
            tiers: dict[str, str] = {}
            for key in (*sources, *lanes):
                interval, tier = self._schedule(key, now)
                intervals[key], tiers[key] = interval, tier
                ran = self._runs.get(key)
                # A run is never more than one interval late: passes start a little apart.
                if forced or ran is None or now - ran[0] >= interval - self.pass_seconds / 2:
                    due.append(key)
                else:
                    deferred.append(key)
            self._intervals = {key: intervals[key] for key in sources}
            return PlannedPass(
                at=now,
                sources=tuple(sources),
                due=tuple(due),
                deferred=tuple(deferred),
                intervals=intervals,
                tiers=tiers,
                forced=forced,
            )

    def observe(self, planned: PlannedPass, results: dict) -> None:
        """The pass ran: every due key ran, and ``results[key]["written"]`` says which wrote rows."""
        with self._lock:
            for key in planned.due:
                summary = results.get(key)
                wrote = summary.get("written") if isinstance(summary, dict) else 0
                previous = self._runs.get(key)
                self._runs[key] = (
                    planned.at,
                    planned.at if wrote else previous[1] if previous else None,
                )

    def interval(self, key: str) -> int | None:
        """Seconds between runs of ``key`` as the last pass scheduled it."""
        return self._intervals.get(key)

    def flush(self, database_path) -> bool:
        """Store the sources' intervals for the freshness readers once they change.

        False when they could not be written, so the next pass tries again.
        """
        with self._lock:
            intervals, saved = dict(self._intervals), self._saved
        if intervals == saved or not save(database_path, intervals):
            return intervals == saved
        with self._lock:
            self._saved = intervals
        return True

    def _schedule(self, key: str, now: float) -> tuple[int, str]:
        ran = self._runs.get(key)
        if ran is None:
            return self.pass_seconds, "active"
        wrote = ran[1]
        if wrote is not None and now - wrote <= ACTIVE_WINDOW_SECONDS:
            return self.pass_seconds, "active"
        if wrote is not None and now - wrote <= RECENT_WINDOW_SECONDS:
            return RECENT_INTERVAL_SECONDS, "recent"
        return IDLE_INTERVAL_SECONDS, "idle"


def save(database_path, intervals: dict[str, int]) -> bool:
    """Write the intervals down. Best effort: a database that is not there yet has nothing to read."""
    path = Path(database_path)
    if not path.is_file():
        return True
    from spend_app.db import connect

    try:
        with connect(path) as connection:
            connection.execute(
                "INSERT INTO app_meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (KEY, json.dumps({"v": 1, "interval": intervals}, sort_keys=True)),
            )
    except Exception:
        return False
    return True


def intervals(connection) -> dict[str, int]:
    """Seconds between runs of each source, as the local pass last scheduled it.

    Empty before the first pass stored them, for a database without the
    table, or for a connection that cannot answer.
    """
    try:
        row = connection.execute("SELECT value FROM app_meta WHERE key=?", (KEY,)).fetchone()
    except Exception:
        return {}
    return decode(row[0] if isinstance(row, (tuple, list)) else row["value"]) if row is not None else {}


def decode(raw) -> dict[str, int]:
    try:
        state = json.loads(raw) if isinstance(raw, str) else None
        stored = state["interval"] if isinstance(state, dict) and state.get("v") == 1 else None
        if not isinstance(stored, dict):
            return {}
        return {str(key): int(value) for key, value in stored.items() if type(value) is int and value > 0}
    except (TypeError, ValueError):
        return {}
