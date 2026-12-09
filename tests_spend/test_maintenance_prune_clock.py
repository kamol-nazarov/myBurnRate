"""Maintenance prunes stay off the first pass of a service session, and still happen across restarts."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from spend_app import scheduler
from spend_app.db import connect, initialize


def _journal_rows(path: Path) -> int:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute("SELECT count(*) FROM usage_changes").fetchone()[0]


def _add_superseded_changes(path: Path, raw_id: str, times: int) -> None:
    with connect(path) as connection:
        connection.executemany("INSERT INTO usage_changes(raw_id) VALUES(?)", [(raw_id,)] * times)


def test_the_first_pass_of_a_session_never_prunes(tmp_path):
    path = tmp_path / "spend.db"
    initialize(path)
    _add_superseded_changes(path, "a", 50)
    clock = scheduler.PruneClock()
    assert clock.after_pass(path, 0.0, now_wall=1_000.0) is False
    assert _journal_rows(path) == 50
    assert clock.after_pass(path, 15.0, now_wall=1_015.0) is True  # overdue: nothing stored yet
    assert _journal_rows(path) == 1


def test_a_service_restarted_every_minute_still_prunes_on_the_interval(tmp_path):
    """Thirty three-pass sessions, a minute apart: the journal never grows without bound."""
    path = tmp_path / "spend.db"
    initialize(path)
    wall = 10_000.0
    prunes = 0
    largest = 0
    for session in range(30):
        clock = scheduler.PruneClock()
        _add_superseded_changes(path, f"raw-{session % 3}", 40)
        largest = max(largest, _journal_rows(path))
        for n in range(3):
            prunes += clock.after_pass(path, now_mono=n * 15.0, now_wall=wall + n * 15.0)
        wall += 60.0  # the next start comes a minute later: well under the 300 s interval
    # 30 minutes of sessions at one prune per 300 s is six prunes (the first at once), not thirty and not zero.
    assert 5 <= prunes <= 7
    assert largest <= 40 * 6 + 3  # at most about one interval of churn waits for the next prune
    assert _journal_rows(path) <= 40 * 6 + 3


def test_a_session_that_pruned_recently_waits_out_the_rest_of_the_interval(tmp_path):
    path = tmp_path / "spend.db"
    initialize(path)
    scheduler.run_maintenance_prunes(path, now=5_000.0)
    assert scheduler.prune_wait_seconds(path, now=5_100.0) == scheduler.PRUNE_INTERVAL_SECONDS - 100.0
    clock = scheduler.PruneClock()
    clock.after_pass(path, 0.0, now_wall=5_100.0)
    assert clock.after_pass(path, 15.0, now_wall=5_115.0) is False
    # Later in the same session, once the interval has passed, it runs.
    assert clock.after_pass(path, 15.0 + 190.0, now_wall=5_305.0) is True


def test_missing_unreadable_or_future_stored_times_count_as_overdue(tmp_path):
    path = tmp_path / "spend.db"
    initialize(path)
    assert scheduler.prune_wait_seconds(path, now=9_000.0) == 0.0  # nothing stored
    for value in ("not a number", "99999999999999"):
        with connect(path) as connection:
            connection.execute(
                "INSERT INTO app_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (scheduler.PRUNE_KEY, value),
            )
        assert scheduler.prune_wait_seconds(path, now=9_000.0) == 0.0
    assert scheduler.prune_wait_seconds(tmp_path / "missing.db", now=9_000.0) == 0.0
