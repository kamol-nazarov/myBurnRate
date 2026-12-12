"""Which local sources the next scheduled pass runs.

Every local source used to run on every 15-second pass although, on a busy
computer, under 3% of source runs wrote a row. Each source, and each extra
profile lane, now runs at the cadence its own activity justifies:

    active  wrote rows in the last 10 minutes            every pass while changing
    recent  wrote rows within 24 hours                   every 60 seconds
    idle    no rows for 24 hours, not detected,
            or skipped for missing configuration         every 5 minutes

For primary Codex and Claude transcript folders only, two healthy no-op passes
and a continuously armed quiet directory watcher allow a one-minute
safety interval. A signal, lost watcher or refresh restores the normal check.

The first pass after a start runs everything, and so does the pass after a
user asks for a refresh. A source returns to active on the pass after it
writes. A failed run is not activity: a source that keeps failing retries on
the cadence of its last successful write.

The scheduler owns one ``SourceCadence`` and asks it to plan each pass. The
state is in memory and lost with the process, so a start runs everything once.
It does not forget activity: the first plan reads back when each source last
wrote, so a tool used an hour ago is still read every minute after a restart.
The freshness readers need the same intervals to judge a source, so the pass
also stores them in ``app_meta`` (``KEY``).
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from spend_app.config import LOCAL_INGEST_INTERVAL_SECONDS
from spend_app.timeutil import parse_utc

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

    def __init__(self, *, clock=None, pass_seconds: int = LOCAL_INGEST_INTERVAL_SECONDS, last_writes=None) -> None:
        # The monotonic clock the tiers are measured on; tests replace it.
        self.clock = clock or time.monotonic
        self.pass_seconds = max(1, int(pass_seconds))
        # Read once at the first plan: {key: when it last wrote a row, as a UTC datetime}.
        self.last_writes = last_writes
        self._lock = threading.Lock()
        # The first pass after a start runs every source.
        self._forced = True
        self._seeded = False
        # key -> (monotonic time of its last run, of its last run that wrote rows)
        self._runs: dict[str, tuple[float, float | None]] = {}
        self._quiet_runs: dict[str, int] = {}
        self._intervals: dict[str, int] = {}
        self._saved: dict[str, int] | None = None

    def request_refresh(self) -> None:
        """A user asked for a refresh: every source runs on the next pass."""
        with self._lock:
            self._forced = True

    def plan(self, sources, lanes=(), *, changed=(), quiet=()) -> PlannedPass:
        """The sources and profile lanes the pass starting now runs, and why the rest wait."""
        with self._lock:
            now = self.clock()
            if not self._seeded:
                self._seeded = True
                self._seed(now)
            forced, self._forced = self._forced, False
            due: list[str] = []
            deferred: list[str] = []
            intervals: dict[str, int] = {}
            tiers: dict[str, str] = {}
            keys = (*sources, *lanes)
            self._quiet_runs = {key: self._quiet_runs[key] for key in keys if key in self._quiet_runs}
            for key in keys:
                interval, tier = self._schedule(key, now)
                if forced or key in changed or key not in quiet:
                    self._quiet_runs.pop(key, None)
                elif (tier == "active" and key in {"codex_local", "claude_local"}
                      and self._quiet_runs.get(key, 0) >= 2 and interval < RECENT_INTERVAL_SECONDS):
                    interval, tier = RECENT_INTERVAL_SECONDS, "recent"
                intervals[key], tiers[key] = interval, tier
                ran = self._runs.get(key)
                # A run is never more than one interval late: passes start a little apart.
                # A change is a hint to check one source early. Only a
                # successful write can change its longer-term cadence.
                if forced or key in changed or ran is None or now - ran[0] >= interval - self.pass_seconds / 2:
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
                if not wrote and isinstance(summary, dict) and summary.get("status") == "success":
                    self._quiet_runs[key] = min(2, self._quiet_runs.get(key, 0) + 1)
                else:
                    self._quiet_runs.pop(key, None)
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

    def _seed(self, now: float) -> None:
        """Remember when each key last wrote before this process started.

        That time is moved onto this clock: ``now`` minus how long ago the write was.
        """
        if self.last_writes is None:
            return
        try:
            wrote = self.last_writes() or {}
            moment = datetime.now(UTC)
            for key, last in wrote.items():
                if key not in self._runs:
                    self._runs[key] = (now, now - max(0.0, (moment - last).total_seconds()))
        except Exception:
            pass  # a seed that cannot be read leaves its keys as they were: idle until they write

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


def last_writes(database_path) -> dict[str, datetime]:
    """When each source, and each extra profile lane, last wrote a row: for a start that forgot.

    A run that wrote rows keeps them (folding never touches such a row), so ``ingest_runs`` says
    when a source last wrote. Older collectors recorded zero for runs with only unpriced
    rows, so those rows are read by source as well. A lane's rows carry the lane's own tool
    key. Whatever cannot be read is left out; nothing here raises. Read once, at the first plan.
    """
    from spend_app.db import connect_readonly

    found: dict[str, datetime] = {}

    def keep(key, moment: datetime | None) -> None:
        if moment is not None and (key not in found or moment > found[key]):
            found[key] = moment

    try:
        with connect_readonly(database_path) as connection:
            for source, finished in connection.execute(
                "SELECT source, MAX(finished_at) FROM ingest_runs "
                "WHERE COALESCE(usage_rows_changed,events_written)>0 GROUP BY source"
            ):
                keep(source, parse_utc(finished))
            for source, ingested in connection.execute(
                "SELECT source, MAX(ingested_at) FROM unpriced_usage_events "
                "WHERE raw_id NOT LIKE 'm:%' GROUP BY source"
            ):
                keep(source, parse_utc(ingested))
    except Exception:
        pass  # no database yet, or one that cannot be read: as if nothing had ever been written
    try:
        from spend_app.adapters import profiles_local

        with connect_readonly(database_path) as connection:
            for lane in profiles_local.lanes(database_path):
                for table in ("usage_events", "unpriced_usage_events"):
                    row = connection.execute(
                        f"SELECT MAX(ingested_at) FROM {table} WHERE tool_key=? AND raw_id NOT LIKE 'm:%'",
                        (lane.tool_key,),
                    ).fetchone()
                    keep(profiles_local.lane_key(lane), parse_utc(row[0]) if row else None)
    except Exception:
        pass  # a lane the stored data does not identify starts as if it had never written
    return found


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
