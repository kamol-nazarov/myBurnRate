"""Cross-feature checks for the perf integration: where two accepted changes meet.

Each check pairs changes that were built and accepted on separate branches and so had
never run together on any one of them:

* WS5's version handoff and WS2's space reclaim, on one scheduler and one database;
* WS1b's Claude scan cache and WS4a's standing tally, in one ingest loop;
* WS1a's cadence and coalesced runs, and WS4b's stall and store-gone alerts.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from apscheduler.schedulers.base import STATE_PAUSED, STATE_RUNNING

from spend_app import (
    cadence,
    claude_session_lanes,
    collector,
    db,
    freshness,
    ingest,
    ingest_standing,
    scheduler,
    schema_handoff,
    session_state,
    usage_evidence,
)
from spend_app.adapters import claude_local, profiles_local
from spend_app.adapters.common import skipped_result
from spend_app.db import connect, initialize
from spend_app.scheduler import (
    CollectionScheduler,
    _run_usage_keys_reclaim,
    underlying_job_func,
)
from spend_app.timeutil import iso_utc
from tests_spend.test_claude_scan_cache import Workspace, _record, _reset
from tests_spend.test_session_state import _db, _settings
from tests_spend.test_stall_alerts import (
    NOW,
    add_run,
    add_usage,
    fake_probe,
    iso,
    items,
    seed_config,
    service_for,
)
from tests_spend.test_usage_keys_compact import _eligible_db


@pytest.fixture(autouse=True)
def no_handoff_left_behind():
    """A handoff lasts the life of a process: none may leak into another test."""
    schema_handoff.reset()
    yield
    schema_handoff.reset()


# ---- WS5 x WS2: a version handoff while the space reclaim is due ---------------------


def _meta(path: Path, key: str):
    """One ``app_meta`` value, read directly.

    ``db.connect`` refuses this database once the handoff is latched.
    """
    raw = sqlite3.connect(path)
    try:
        row = raw.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone()
    finally:
        raw.close()
    return None if row is None else row[0]


def _a_newer_version_migrates(path: Path) -> None:
    """What a newer BURNRATE leaves behind: a schema this code does not support."""
    newer = str(db.SCHEMA_VERSION + 1)
    raw = sqlite3.connect(path)
    try:
        raw.execute("UPDATE app_meta SET value=? WHERE key='schema_version'", (newer,))
        raw.commit()
    finally:
        raw.close()


def _running_scheduler(path: Path):
    """A started scheduler whose collection pass opens the database when it runs.

    Returns the scheduler and that pass as the executor runs it: behind WS5's guard.
    """

    def collection_pass() -> None:
        initialize(path)

    scheduler = CollectionScheduler(database_path=path)
    scheduler.start()
    # An hour out: the test decides when this pass runs.
    scheduler.add_job(collection_pass, "interval", seconds=3600, id="local-ingest")
    return scheduler, scheduler.get_job("local-ingest").func


def _still_stopped(scheduler: CollectionScheduler) -> None:
    """WS5's stop is for good, and WS2's resume ends only a pause WS2 took itself."""
    assert scheduler.collection_stopping.is_set()
    assert scheduler.get_jobs() == []
    assert scheduler.state == STATE_PAUSED
    scheduler.resume_after_reclaim()
    assert scheduler.state == STATE_PAUSED


def test_a_handoff_before_the_maintenance_step_leaves_a_due_reclaim_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = _eligible_db(tmp_path, monkeypatch)
    # WS2: compacted, never reclaimed, and worth a VACUUM.
    assert db.usage_keys_reclaim_due(path) is True
    _a_newer_version_migrates(path)
    scheduler, guarded_pass = _running_scheduler(path)
    reclaim, vacuums = db.maybe_reclaim_space, []

    def start_vacuum(candidate) -> None:
        vacuums.append(candidate)

    monkeypatch.setattr(db, "maybe_reclaim_space", start_vacuum)
    try:
        with caplog.at_level(logging.WARNING):
            guarded_pass()  # WS5: the pass met the newer schema and ended quietly
            assert _run_usage_keys_reclaim(scheduler, path) is False
            # With no scheduler involved at all, the reclaim still cannot reach
            # the database.
            refused = reclaim(path)
        assert vacuums == []
        assert refused["ran"] is False
        assert refused["reason"] == "plan_failed:DatabaseUpgradedError"
        # The one-hour retry throttle was not charged, and nothing was reclaimed.
        assert _meta(path, db.USAGE_KEYS_COMPACT_ATTEMPT_KEY) is None
        assert _meta(path, db.USAGE_KEYS_COMPACT_RECLAIMED_KEY) is None
        _still_stopped(scheduler)
        handoffs = [
            record
            for record in caplog.records
            if record.name == "burnrate.handoff" and record.levelno == logging.WARNING
        ]
        assert len(handoffs) == 1
        with_traceback = [
            record for record in caplog.records if record.exc_info is not None
        ]
        assert with_traceback == []
    finally:
        scheduler.shutdown(wait=True, timeout=10)


def test_a_handoff_after_the_due_check_stops_the_reclaim_as_stopping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = _eligible_db(tmp_path, monkeypatch)
    assert db.usage_keys_reclaim_due(path) is True
    scheduler, guarded_pass = _running_scheduler(path)
    due, happened = db.usage_keys_reclaim_due, []

    def due_then_the_schema_moves(candidate) -> bool:
        found = due(candidate)
        # The maintenance step found the reclaim due. Then a newer version
        # migrated the database, and this process's own pass met it.
        _a_newer_version_migrates(path)
        guarded_pass()
        return found

    def start_vacuum(candidate) -> None:
        happened.append("VACUUM")

    monkeypatch.setattr(db, "usage_keys_reclaim_due", due_then_the_schema_moves)
    monkeypatch.setattr(db, "maybe_reclaim_space", start_vacuum)
    try:
        with caplog.at_level(logging.INFO, logger="spend_app.scheduler"):
            assert _run_usage_keys_reclaim(scheduler, path) is False
        assert happened == []
        deferred = [
            record.getMessage()
            for record in caplog.records
            if "usage_keys reclaim deferred" in record.getMessage()
        ]
        assert deferred == ["usage_keys reclaim deferred (stopping)"]
        # WS2's pause answers to WS5's flag.
        assert scheduler.pause_for_reclaim() == "stopping"
        _still_stopped(scheduler)
        assert _meta(path, db.USAGE_KEYS_COMPACT_ATTEMPT_KEY) is None
        assert _meta(path, db.USAGE_KEYS_COMPACT_RECLAIMED_KEY) is None
    finally:
        scheduler.shutdown(wait=True, timeout=10)


def test_a_handoff_during_the_reclaim_is_not_undone_by_its_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one ordering with the VACUUM already begun: the scheduler stays stopped."""
    path = _eligible_db(tmp_path, monkeypatch)
    assert db.usage_keys_reclaim_due(path) is True
    scheduler, guarded_pass = _running_scheduler(path)

    def reclaim(candidate) -> dict:
        # WS2 holds the scheduler paused for the reclaim when another job meets
        # the newer schema.
        _a_newer_version_migrates(path)
        guarded_pass()
        return {"ran": True}

    monkeypatch.setattr(db, "maybe_reclaim_space", reclaim)
    try:
        assert scheduler.state == STATE_RUNNING
        assert _run_usage_keys_reclaim(scheduler, path) is True
        _still_stopped(scheduler)
    finally:
        scheduler.shutdown(wait=True, timeout=10)


# ---- WS1b x WS4a: the Claude scan cache and the standing tally -----------------------


@pytest.fixture
def scanned(tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch):
    """A transcript tree, with a count of what each pass had to do.

    The counts are the folders it listed, the paths it resolved to a cache key, and
    the files it parsed.

    The spies go in before the first pass: WS1b forgets its key index when the
    resolver it knows is replaced, and a rebuilt index would make every path look
    new.
    """
    _reset()
    workspace = Workspace(tmp_path, isolated_home.resolve())
    did = {"listed": [], "resolved": [], "parsed": []}
    list_folder, resolve, parse = (
        claude_local._open_scandir,
        claude_session_lanes.session_id_for_path,
        claude_local.parse_file_with_health,
    )

    def listing(directory):
        did["listed"].append(Path(directory).name)
        return list_folder(directory)

    def resolving(path: Path):
        did["resolved"].append(path.name)
        return resolve(path)

    def parsing(path: Path):
        did["parsed"].append(path.name)
        return parse(path)

    monkeypatch.setattr(claude_local, "_open_scandir", listing)
    monkeypatch.setattr(claude_session_lanes, "session_id_for_path", resolving)
    monkeypatch.setattr(claude_local, "parse_file_with_health", parsing)
    yield workspace, did
    _reset()


def _unreadable_line(path: Path) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write("{not json\n")


def _settled(directory: Path) -> None:
    """Make a folder look a minute old.

    WS1b lists a folder once more when it changed within two seconds of the
    listing, so a folder written a moment ago is read again on the next pass.
    That is not what these tests are about.
    """
    moment = datetime.now(UTC).timestamp() - 60
    os.utime(directory, (moment, moment))


def _standing(workspace: Workspace) -> list[dict]:
    with connect(workspace.database) as connection:
        return ingest_standing.read(connection, "claude_local")


def _tally(workspace: Workspace):
    """The stored tally exactly as written.

    It tells "kept" from "rewritten with the same count".
    """
    with connect(workspace.database) as connection:
        return connection.execute(
            "SELECT value FROM app_meta WHERE key='ingest.standing.v1:claude_local'"
        ).fetchone()[0]


def _two_transcripts(workspace: Workspace) -> tuple[Path, Path]:
    first = workspace.file("proj/a.jsonl", _record("one", 1))
    second = workspace.file("proj/b.jsonl", _record("two", 2))
    for directory in (workspace.projects, workspace.projects / "proj"):
        _settled(directory)
    return first, second


def test_a_cached_quarantined_file_leaves_the_pass_success_and_keeps_its_standing_count(
    scanned,
) -> None:
    workspace, did = scanned
    _first, second = _two_transcripts(workspace)
    _unreadable_line(second)

    first = workspace.run()
    assert first["status"] == "partial"
    assert "claude_partial_source_metadata" in first["issues"]
    assert first["quarantined"] == 1
    # One walk found both files; each path was resolved to a key once, then parsed.
    assert sorted(did["listed"]) == ["proj", "projects"]
    assert sorted(did["resolved"]) == ["a.jsonl", "b.jsonl"]
    assert sorted(did["parsed"]) == ["a.jsonl", "b.jsonl"]
    [item] = _standing(workspace)
    assert (item["kind"], item["count"], item["files"]) == ("quarantined_lines", 1, 1)
    first_seen, tally = item["firstSeenAt"], _tally(workspace)
    done = {name: list(names) for name, names in did.items()}

    # Nothing changed. WS1b answers from its listing and its key index, where a
    # path stays unresolved until a file turns out to need parsing. WS4a skips
    # the quarantined file from the cache.
    again = workspace.run()
    assert again["status"] == "success"
    assert again["issues"] == []
    assert (again["files"], again["filesSkippedUnchanged"]) == (0, 2)
    assert again["quarantined"] == 1  # replayed from the cache, not re-read
    assert did == done  # no folder listed, no path resolved, nothing parsed
    assert _standing(workspace)[0]["firstSeenAt"] == first_seen
    # The count is kept, and the row was not rewritten.
    assert _tally(workspace) == tally


def test_a_new_unreadable_line_is_partial_once_on_a_cached_pass(scanned) -> None:
    workspace, did = scanned
    first, _second = _two_transcripts(workspace)
    assert workspace.run()["status"] == "success"
    assert _standing(workspace) == []
    done = {name: list(names) for name, names in did.items()}
    after = {**done, "parsed": [*done["parsed"], "a.jsonl"]}

    # The file is known to the index; only its bytes are new.
    _unreadable_line(first)
    appended = workspace.run()
    assert appended["status"] == "partial"
    assert "claude_partial_source_metadata" in appended["issues"]
    assert (appended["files"], appended["filesSkippedUnchanged"]) == (1, 1)
    assert did == after  # nothing else: no folder listed, no path resolved
    [item] = _standing(workspace)
    assert (item["kind"], item["count"], item["files"]) == ("quarantined_lines", 1, 1)
    tally = _tally(workspace)

    # The same bytes again: a standing fact now, not a problem this pass met.
    later = workspace.run()
    assert later["status"] == "success"
    assert later["issues"] == []
    assert later["quarantined"] == appended["quarantined"] == 1
    assert (later["files"], later["filesSkippedUnchanged"]) == (0, 2)
    assert _standing(workspace) == [item]  # same count, same first-seen time
    assert _tally(workspace) == tally
    assert did == after  # and again nothing else


# ---- WS1a x WS4b: a source the cadence deferred, and a folded run --------------------

DAY = timedelta(days=1)
NOT_DETECTED = (
    "Default local source was not detected. "
    "Install or connect this optional harness when needed."
)


def test_a_source_the_cadence_deferred_does_not_trip_the_stall_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "spend.db"
    initialize(database)
    seed_config(database, legacy=["codex_local"])
    # One timeline on two clocks: the cadence plans on monotonic seconds, and
    # the alert is judged on the calendar.
    mono, wall = [1000.0], [NOW - 3 * DAY]
    source = "codex_local"
    cadence_ = cadence.SourceCadence(clock=lambda: mono[0])
    attention = service_for(database, wall)

    def next_pass(seconds: float) -> cadence.PlannedPass:
        mono[0] += seconds
        wall[0] += timedelta(seconds=seconds)
        return cadence_.plan((source,))

    # The tool was in use three days ago and wrote rows.
    started = next_pass(0)
    assert started.forced and started.due == (source,)
    cadence_.observe(started, {source: {"written": 1}})
    add_usage(database, source, wall[0], "c1")
    add_run(database, source, "success", wall[0], events=1)

    # A day later the tool is idle, so the cadence reads it every five minutes.
    # This pass wrote nothing.
    idle = next_pass(25 * 3600)
    assert idle.tiers[source] == "idle" and idle.due == (source,)
    cadence_.observe(idle, {})
    add_run(database, source, "success", wall[0])
    attempt = wall[0]

    # Ten seconds later the tool is used again, so its files change after that
    # last attempt.
    newest = attempt + timedelta(seconds=10)
    monkeypatch.setattr(usage_evidence, "probe_source", fake_probe(newest=newest))

    # Until the cadence reads the source again, nothing has looked at the new
    # input, so there is no stall.
    later = 0
    for seconds in (15, 30, 45, 60, 90, 120):
        planned = next_pass(seconds - later)
        later = seconds
        assert planned.deferred == (source,), "not read again before five minutes"
        assert attention.evaluate()
        assert items(attention, "source_stalled") == []
        with connect(database) as connection:
            seen = usage_evidence.evaluate_source(connection, source, now=wall[0])
        assert seen["state"] is None
        assert (seen["last_attempt_at"], seen["newest_input_at"]) == (attempt, newest)

    # Five minutes on, the cadence reads it and it still records nothing. The
    # attempt is now newer than the input: that is the stall, and only now does
    # the alert open.
    planned = next_pass(300 - later)
    assert planned.due == (source,)
    cadence_.observe(planned, {})
    add_run(database, source, "success", wall[0])
    assert attention.evaluate()
    [item] = items(attention, "source_stalled")
    assert item["evidence"]["source"] == source


def test_a_folded_run_keeps_its_start_so_gone_since_does_not_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "spend.db"
    initialize(database)
    seed_config(database, legacy=["traycer_local"])
    monkeypatch.setattr(usage_evidence, "probe_source", fake_probe(exists=False))
    add_run(database, "traycer_local", "success", NOW - 4 * DAY)
    for index, days_ago in enumerate((3, 2, 1)):
        add_usage(database, "traycer_local", NOW - days_ago * DAY, f"g{index}")

    # The store vanished a day ago. Every stamp a run writes comes from this
    # clock.
    first_seen = NOW - DAY + timedelta(minutes=1)
    clock = [first_seen]
    monkeypatch.setattr(ingest, "utc_now", lambda: iso_utc(clock[0]))
    ingest.reset_state()

    def pass_finds_no_store() -> None:
        with ingest.scheduled_pass():
            skipped_result(
                database_path=database, source="traycer_local", reason=NOT_DETECTED
            )

    def episodes() -> list[tuple]:
        with connect(database) as connection:
            return [
                tuple(row)
                for row in connection.execute(
                    "SELECT id, started_at, finished_at FROM ingest_runs "
                    "WHERE source='traycer_local' AND status='skipped' ORDER BY id"
                )
            ]

    pass_finds_no_store()
    first = episodes()[0]
    # An idle source is read every five minutes, and nothing changes.
    for minutes in (6, 11, 16, 21):
        clock[0] = NOW - DAY + timedelta(minutes=minutes)
        pass_finds_no_store()
    # A restart: a new process never folds into a row another one wrote.
    ingest.reset_state()
    for minutes in (26, 31):
        clock[0] = NOW - DAY + timedelta(minutes=minutes)
        pass_finds_no_store()

    rows = episodes()
    assert len(rows) == 2
    assert rows[0][:2] == first[:2]  # same row, same start, through every folded pass
    assert rows[0][2] > first[2]  # only its finish moved
    assert rows[1][1] > rows[0][1]  # the restart began its own episode later

    with connect(database) as connection:
        seen = usage_evidence.evaluate_source(connection, "traycer_local", now=NOW)
    last_attempt = NOW - DAY + timedelta(minutes=31)
    assert seen["state"] == "store_gone"
    # The reader's "last attempt" moved on with every pass ...
    assert seen["last_attempt_at"] == last_attempt
    # ... while the disappearance stays at the first sighting, not the latest finish.
    assert seen["gone_since"] == first_seen

    attention = service_for(database, [NOW])
    assert attention.evaluate()
    [item] = items(attention, "source_store_gone")
    assert item["evidence"]["goneSince"] == iso(first_seen)
    ingest.reset_state()


# ---- WS1a x WS2, WS3: the restructured pass still starts with every step ------------


def test_both_pass_paths_still_start_with_every_migration_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WS1a rebuilt the start of the pass; WS2's and WS3's steps must survive it."""
    settings = _settings(_db(tmp_path / "spend.db"))
    ran: list[str] = []

    def recording(name: str):
        def step(_path, *_args, **_kwargs) -> int:
            ran.append(name)
            return 0

        return step

    for name in ("migrate_usage_keys_step", "compact_usage_keys_steps"):
        monkeypatch.setattr(db, name, recording(name))
    session_state_step = recording("session_state.migrate_step")
    monkeypatch.setattr(session_state, "migrate_step", session_state_step)
    # Nothing is collected: only the order of the steps is under test.
    monkeypatch.setattr(scheduler, "_run_ingest_specs", lambda *_a, **_k: None)
    monkeypatch.setattr(
        profiles_local, "ingest", lambda **_k: {"written": 0, "status": "skipped"}
    )
    steps = [
        "migrate_usage_keys_step",
        "compact_usage_keys_steps",
        "session_state.migrate_step",
    ]

    # The worker path.
    summary = collector.run_local_pass(settings, object())
    assert summary["errors"] == []
    assert ran == steps

    # The in-process path: the real collection job, as the scheduler registered it.
    ran.clear()
    monkeypatch.setattr("spend_app.collector.run_profile_pass", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "spend_app.setup_wizard.maybe_run_configured_spoke_sync", lambda *_a, **_k: None
    )
    monkeypatch.setattr(db, "maintenance_checkpoint_and_optimize", lambda *_a, **_k: {})
    monkeypatch.setattr(db, "maybe_create_verified_backup", lambda *_a, **_k: None)
    instance = scheduler.create_scheduler(settings, object())
    job = {job.id: job for job in instance.get_jobs()}["local-ingest"]
    assert underlying_job_func(job.func) is not job.func  # WS5's guard wraps it
    assert underlying_job_func(job.func).__name__ == "local_ingest_jobs"
    job.func()  # raises when any part of the pass fails
    # WS2's maintenance safety net runs on the first pass as well.
    assert ran == [*steps, "compact_usage_keys_steps"]
    freshness.reset_state()
    ingest.reset_state()
