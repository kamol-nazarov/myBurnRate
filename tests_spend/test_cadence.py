"""Adaptive per-source cadence, pass-based liveness, coalesced ingest runs and quiet pass logging.

Every local source used to run on every 15-second pass. These tests drive the
cadence on a fake clock: a source runs on every pass while it writes, once a
minute for a day after its last row, then once every five minutes.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from spend_app import aggregate, cadence, collector, diagnostics, freshness, ingest, plans_value_store, scheduler
from spend_app import db as spend_db
from spend_app.adapters import antigravity_local, profiles_local
from spend_app.adapters.common import UsageRow, failed_result, persist_rows, skipped_result
from spend_app.api import create_app
from spend_app.attention_store import source_facts
from spend_app.config import Settings
from spend_app.connection_api import connection_router
from spend_app.pricing import PricingEngine
from spend_app.support_report import build_report
from tests_spend.local_client_fixture import local_client
from tests_spend.test_p3_profile_collection import _profile_record, _write_claude_transcript, _write_v2_profiles

ROOT = Path(__file__).resolve().parents[1]
PRICING = ROOT / "pricing"
NOW = datetime(2026, 10, 24, 12, tzinfo=UTC)
API_HEADERS = {"X-BURNRATE-Request": "1", "Origin": "http://testserver"}
PASS = 15
IDLE_REASON = "Default local source was not detected. Install or connect this optional harness when needed."
GONE = "Grok usage log is missing or moved."


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _at(seconds: float) -> datetime:
    return NOW + timedelta(seconds=seconds)


def registry_keys() -> list[str]:
    from spend_app.providers import REGISTRY

    return [spec.key for spec in REGISTRY if spec.kind in {"local", "manual"}]


def stored_intervals(database) -> dict[str, int]:
    with spend_db.connect(database) as connection:
        return cadence.intervals(connection)


def settings_for(tmp_path: Path) -> Settings:
    settings = Settings(
        database_path=tmp_path / "spend.db", pricing_path=PRICING, anthropic_admin_key=None,
        openai_admin_key=None, timezone="UTC", cache_hit_threshold=0.75, over_routing_token_ceiling=40000,
        logs_path=tmp_path / "logs",
    )
    spend_db.initialize(settings.database_path)
    return settings


@pytest.fixture(autouse=True)
def isolated_sources(monkeypatch, tmp_path):
    """Read no real tool store, start no scheduler, and begin with no pass or cadence state."""
    from spend_app import providers

    home = tmp_path / "source-home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "CODEX_HOME",
                "CLAUDE_CONFIG_DIR", "GROK_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(home))
    monkeypatch.setattr(providers, "_home", lambda: home)
    monkeypatch.setattr(providers, "grok_coverage_start", lambda *_args: None)

    def no_background_start(*_args, **_kwargs):
        raise AssertionError("Cadence fixtures must not start background schedulers")

    monkeypatch.setattr("apscheduler.schedulers.background.BackgroundScheduler.start", no_background_start)
    for name in ("BURNRATE_COLLECTOR_PROCESS", "BURNRATE_CENTRAL_SERVER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        antigravity_local, "_antigravity_local_connection",
        lambda: (_ for _ in ()).throw(RuntimeError("not running")),
    )
    freshness.reset_state()
    ingest.reset_state()
    yield home
    freshness.reset_state()
    ingest.reset_state()


#---- the decision -----------------------------------------------------------------------------

def driven():
    clock = [1000.0]
    return clock, cadence.SourceCadence(clock=lambda: clock[0])


def step(state, seconds: float, results=None) -> cadence.PlannedPass:
    """One pass ``seconds`` later for two sources; ``results`` says what wrote."""
    clock, cadence_ = state
    clock[0] += seconds
    planned = cadence_.plan(("claude_local", "copilot_local"))
    cadence_.observe(planned, results or {})
    return planned


def test_the_first_pass_runs_every_source_then_each_follows_its_own_writes():
    state = driven()
    _clock, cadence_ = state
    first = cadence_.plan(("claude_local", "copilot_local"))
    assert first.forced and first.due == ("claude_local", "copilot_local")
    cadence_.observe(first, {"claude_local": {"written": 3, "status": "success"}})
    for _ in range(19):  # ten minutes after its last write a source runs on every pass
        planned = step(state, PASS, {"claude_local": {"written": 1}})
        assert planned.due == ("claude_local",)
        assert planned.tiers == {"claude_local": "active", "copilot_local": "idle"}, "one that never wrote waits"
    assert step(state, PASS, {"claude_local": {"written": 1}}).due == ("claude_local", "copilot_local"), "five minutes on"
    assert cadence_.interval("copilot_local") == cadence.IDLE_INTERVAL_SECONDS
    assert cadence_.plan(("claude_local", "copilot_local")).tier_counts() == {"active": 1, "recent": 0, "idle": 1}


def test_tier_transitions_active_to_recent_to_idle_and_back():
    state = driven()
    clock, cadence_ = state
    first = cadence_.plan(("claude_local", "copilot_local"))
    cadence_.observe(first, {"claude_local": {"written": 1}})

    def runs_during(seconds: float) -> int:
        count = 0
        for _ in range(int(seconds // PASS)):
            count += "claude_local" in step(state, PASS).due
        return count

    # It stops writing: ten more minutes of every pass (40), then one run a minute.
    assert runs_during(cadence.ACTIVE_WINDOW_SECONDS + PASS) == 40
    assert cadence_.interval("claude_local") == cadence.RECENT_INTERVAL_SECONDS
    # A day at one run a minute: the first at +11 minutes, then every fourth pass up to exactly +24 h.
    assert runs_during(cadence.RECENT_WINDOW_SECONDS - 41 * PASS) == 1430
    assert runs_during(3600) == 12  # then one run every five minutes
    assert cadence_.interval("claude_local") == cadence.IDLE_INTERVAL_SECONDS
    # The pass after it writes, it is active again.
    for _ in range(40):  # it writes on its next run, up to five minutes away
        planned = step(state, PASS, {"claude_local": {"written": 2}})
        if "claude_local" in planned.due:
            break
    assert planned.tiers["claude_local"] == "idle", "the tier is read before the pass runs"
    following = step(state, PASS)
    assert following.due == ("claude_local",) and following.tiers["claude_local"] == "active"
    assert cadence_.interval("claude_local") == PASS


def test_an_active_source_runs_on_every_pass():
    clock, cadence_ = driven()
    cadence_.observe(cadence_.plan(("claude_local",)), {"claude_local": {"written": 1}})
    due = 0
    for _ in range(240):  # one hour of passes, each writing
        clock[0] += PASS
        planned = cadence_.plan(("claude_local",))
        due += "claude_local" in planned.due
        cadence_.observe(planned, {"claude_local": {"written": 1}})
    assert due == 240


def test_failed_runs_are_not_activity():
    clock, cadence_ = driven()
    cadence_.observe(cadence_.plan(("grok_local",)), {"grok_local": {"written": 0, "status": "failed"}})
    clock[0] += PASS
    planned = cadence_.plan(("grok_local",))
    assert planned.due == () and planned.tiers["grok_local"] == "idle"


def test_a_refresh_runs_every_source_on_the_next_pass_once():
    clock, cadence_ = driven()
    cadence_.observe(cadence_.plan(("claude_local", "copilot_local")), {"claude_local": {"written": 1}})
    clock[0] += PASS
    assert cadence_.plan(("claude_local", "copilot_local")).due == ("claude_local",)
    cadence_.request_refresh()
    planned = cadence_.plan(("claude_local", "copilot_local"))
    assert planned.forced and planned.due == ("claude_local", "copilot_local")
    cadence_.observe(planned, {"claude_local": {"written": 1}})
    clock[0] += PASS
    assert cadence_.plan(("claude_local", "copilot_local")).due == ("claude_local",), "once"


def test_profile_lanes_are_scheduled_each_on_its_own():
    clock, cadence_ = driven()
    work, side = "claude_local:claude-code-work", "claude_local:claude-code-side"
    cadence_.observe(cadence_.plan((), (work, side)), {work: {"written": 2}})
    for _ in range(3):
        clock[0] += PASS
        planned = cadence_.plan((), (work, side))
        assert planned.due == (work,) and planned.tiers == {work: "active", side: "idle"}
        cadence_.observe(planned, {work: {"written": 2}})
    assert cadence_.plan(("copilot_local",), ()).sources == ("copilot_local",)
    assert cadence_.plan(("copilot_local",), (side,)).tier_counts() == {"active": 1, "recent": 0, "idle": 1}


def test_stored_intervals_and_the_thresholds_readers_derive_from_them(tmp_path):
    clock, cadence_ = driven()
    database = tmp_path / "spend.db"
    spend_db.initialize(database)
    cadence_.observe(cadence_.plan(("copilot_local",), ("claude_local:work",)), {})
    assert cadence_.flush(database) is True
    assert stored_intervals(database) == {"copilot_local": PASS}, "a lane is not a source"
    assert cadence_.flush(database) is True and cadence_.flush(tmp_path / "missing.db") is True
    clock[0] += 300
    cadence_.observe(cadence_.plan(("copilot_local",), ()), {})
    assert cadence_.flush(database) and stored_intervals(database) == {"copilot_local": 300}
    with spend_db.connect(database) as connection:
        connection.execute("UPDATE app_meta SET value='not this shape' WHERE key=?", (cadence.KEY,))
        assert cadence.intervals(connection) == {}

    assert diagnostics.collection_stale_after("copilot_local") == 180
    assert diagnostics.collection_stale_after("copilot_local", PASS) == 180
    assert diagnostics.collection_stale_after("copilot_local", cadence.RECENT_INTERVAL_SECONDS) == 180
    assert diagnostics.collection_stale_after("copilot_local", cadence.IDLE_INTERVAL_SECONDS) == 615
    assert diagnostics.collection_stale_after("openai_admin", cadence.IDLE_INTERVAL_SECONDS) == 3600


def _wrote(database, source: str, age_seconds: float, *, events: int = 1, moment: datetime | None = None) -> None:
    """A successful run that wrote ``events`` rows ``age_seconds`` before ``moment`` (now by default)."""
    finished = (moment or datetime.now(UTC)) - timedelta(seconds=age_seconds)
    with spend_db.connect(database) as connection:
        connection.execute(
            "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written) VALUES(?,?,?,'success',?)",
            (source, _iso(finished - timedelta(seconds=2)), _iso(finished), events),
        )


def _restart(database):
    """A scheduler that has just started against ``database``: it remembers only what the rows say."""
    clock = [5000.0]
    return clock, cadence.SourceCadence(clock=lambda: clock[0], last_writes=lambda: cadence.last_writes(database))


class _FixedMeta(type):
    def __instancecheck__(cls, value):
        return isinstance(value, datetime)


def test_a_start_remembers_when_each_source_last_wrote(tmp_path, monkeypatch):
    database = tmp_path / "spend.db"
    spend_db.initialize(database)
    moment = NOW
    for source, age in (("claude_local", 3600), ("codex_local", 600), ("muse_local", 120), ("grok_local", 2 * 86400)):
        _wrote(database, source, age, moment=moment)
    _wrote(database, "copilot_local", 120, events=0, moment=moment)  # a run that wrote nothing is not a write

    class Clock(datetime, metaclass=_FixedMeta):  # the start happens at NOW
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz) if tz else moment

    monkeypatch.setattr(cadence, "datetime", Clock)
    keys = ("claude_local", "codex_local", "muse_local", "grok_local", "copilot_local")
    clock, cadence_ = _restart(database)
    first = cadence_.plan(keys)
    assert first.forced and first.due == keys, "the first pass after a start still runs everything"
    assert first.tiers == {"claude_local": "recent", "codex_local": "active", "muse_local": "active",
                           "grok_local": "idle", "copilot_local": "active"}, "a source seen for the first time runs now"
    cadence_.observe(first, {})  # and nothing new arrives on it
    for _ in range(3):
        clock[0] += PASS
        planned = cadence_.plan(keys)
        assert planned.due == ("muse_local",), "written two minutes ago: every pass"
        assert planned.tiers["copilot_local"] == "idle", "one that never wrote waits five minutes"
        cadence_.observe(planned, {})
    clock[0] += PASS  # a minute after the restart's first pass
    planned = cadence_.plan(keys)
    assert planned.due == ("claude_local", "codex_local", "muse_local"), "used ten minutes or an hour ago: inside a minute"
    cadence_.observe(planned, {})
    for _ in range(15):  # until t+285 s: the two with nothing for over a day keep waiting
        clock[0] += PASS
        planned = cadence_.plan(keys)
        assert "grok_local" not in planned.due and "copilot_local" not in planned.due
        cadence_.observe(planned, {})
    clock[0] += PASS  # five minutes on
    assert set(cadence_.plan(keys).due) == set(keys)


def test_a_seed_that_cannot_be_read_leaves_the_start_as_it_was(tmp_path):
    clock = [5000.0]
    for unreadable in (
        lambda: (_ for _ in ()).throw(RuntimeError("database is locked")),
        lambda: {"claude_local": "yesterday"},
        lambda: None,
        lambda: cadence.last_writes(tmp_path / "missing.db"),
    ):
        cadence_ = cadence.SourceCadence(clock=lambda: clock[0], last_writes=unreadable)
        cadence_.observe(cadence_.plan(("claude_local",)), {})
        clock[0] += PASS
        planned = cadence_.plan(("claude_local",))
        assert planned.due == () and planned.tiers["claude_local"] == "idle"
    assert cadence.last_writes(tmp_path / "missing.db") == {}


def test_a_start_remembers_when_a_profile_lane_last_wrote(tmp_path, isolated_sources):
    home = isolated_sources
    settings = settings_for(tmp_path)
    pricing = PricingEngine.load(PRICING)
    (home / ".claude-work" / "projects").mkdir(parents=True)
    (home / ".claude-side" / "projects").mkdir(parents=True)
    _write_v2_profiles(settings.database_path, {"claude_local": {
        "default": _profile_record("claude_local", "default", home / ".claude" / "projects"),
        "claude-code-work": _profile_record("claude_local", "claude-code-work", home / ".claude-work"),
        "claude-code-side": _profile_record("claude_local", "claude-code-side", home / ".claude-side"),
    }})
    work, side = "claude_local:claude-code-work", "claude_local:claude-code-side"
    persist_rows(database_path=settings.database_path, pricing=pricing, source="claude_local", usage_rows=[
        UsageRow(source="claude_local", tool_key="claude-code-work", model_key="claude-opus-5",
                 occurred_at=datetime.now(UTC) - timedelta(hours=3), session_id="s-work", project=None,
                 input_tokens=100, cached_input_tokens=0, cache_write_tokens=0, cache_write_1h_tokens=0,
                 output_tokens=10, reasoning_tokens=None, cost_usd=None, raw_id="work:1"),
    ])
    with spend_db.connect(settings.database_path) as connection:  # the lane's last row was an hour ago
        connection.execute("UPDATE usage_events SET ingested_at=? WHERE tool_key='claude-code-work'",
                           (_iso(datetime.now(UTC) - timedelta(seconds=3600)),))
    remembered = cadence.last_writes(settings.database_path)
    assert set(remembered) == {"claude_local", work}, "a lane is known by its own tool key; one without rows is not"
    assert abs((datetime.now(UTC) - remembered[work]).total_seconds() - 3600) < 5

    clock, cadence_ = _restart(settings.database_path)
    first = cadence_.plan((), (work, side))
    assert first.due == (work, side) and first.tiers[work] == "recent"
    cadence_.observe(first, {})
    clock[0] += PASS
    planned = cadence_.plan((), (work, side))
    assert planned.due == () and planned.tiers == {work: "recent", side: "idle"}
    clock[0] += 45
    assert cadence_.plan((), (work, side)).due == (work,), "the lane used an hour ago is read inside a minute"


#---- the scheduled pass -----------------------------------------------------------------------

def _quiet_scheduler_parts(monkeypatch):
    """Nothing a pass does after collecting: no sync, no summaries, no maintenance."""
    monkeypatch.setattr("spend_app.setup_wizard.maybe_run_configured_spoke_sync", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(scheduler, "recently_requested_summaries", list)
    monkeypatch.setattr(spend_db, "maintenance_checkpoint_and_optimize", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(spend_db, "maybe_create_verified_backup", lambda *_args, **_kwargs: None)


def _recording_sources(monkeypatch, writes=lambda source, database: 0):
    """Replace the collectors with recorders; ``writes(source, database)`` is what that source writes."""
    passes: list[list[str]] = []

    def runner(jobs, settings, pricing=None, *, timings=None, results=None, **_kwargs):
        passes.append([spec.key for spec, _ in jobs])
        for spec, _kwargs in jobs:
            began = time.perf_counter()
            results[spec.key] = {"written": writes(spec.key, settings.database_path), "status": "success"}
            timings[spec.key] = time.perf_counter() - began

    monkeypatch.setattr(scheduler, "_run_ingest_specs", runner)
    monkeypatch.setattr("spend_app.collector.run_profile_pass", lambda *_args, **_kwargs: None)
    return passes


def _local_job(scheduler_, clock):
    """The scheduler's local pass, driven by ``clock``: advance it, then call the job."""
    scheduler_.cadence.clock = lambda: clock[0]
    return {item.id: item for item in scheduler_.get_jobs()}["local-ingest"]


def _pass(job, clock, seconds: float = PASS) -> None:
    clock[0] += seconds
    job.func()


def test_the_pass_runs_each_source_on_its_own_cadence(tmp_path, monkeypatch):
    _quiet_scheduler_parts(monkeypatch)
    state = {"claude": 5}
    passes = _recording_sources(monkeypatch, lambda source, database: state["claude"] if source == "claude_local" else 0)
    settings = settings_for(tmp_path)
    scheduler_ = scheduler.create_scheduler(settings, PricingEngine.load(settings.pricing_path))
    clock = [5000.0]
    job = _local_job(scheduler_, clock)

    _pass(job, clock, 0)  # the first pass after a start runs everything
    assert set(passes[-1]) == set(registry_keys())
    assert stored_intervals(settings.database_path) == {key: PASS for key in registry_keys()}
    for _ in range(19):  # claude_local writes on every pass and runs on every pass; the rest wrote nothing
        _pass(job, clock)
        assert passes[-1] == ["claude_local"]
    _pass(job, clock)  # five minutes after their only run, the idle sources run again
    assert set(passes[-1]) == set(registry_keys())

    state["claude"] = 0
    for _ in range(40):  # ten more minutes of every pass after its last write
        _pass(job, clock)
        assert "claude_local" in passes[-1]
    _pass(job, clock)
    assert "claude_local" not in passes[-1], "then once a minute"
    assert scheduler_.cadence.interval("claude_local") == cadence.RECENT_INTERVAL_SECONDS
    for _ in range(2):
        _pass(job, clock)
        assert "claude_local" not in passes[-1]
    _pass(job, clock)
    assert passes[-1] == ["claude_local"]
    assert stored_intervals(settings.database_path)["claude_local"] == cadence.RECENT_INTERVAL_SECONDS


def test_a_quiet_day_runs_an_idle_source_twelve_times_an_hour_and_adds_it_no_row(tmp_path):
    """The measured acceptance: a day simulated on the cadence's clock, then the real run writer."""
    database = tmp_path / "spend.db"
    spend_db.initialize(database)

    def day(real_writer: bool) -> tuple[int, int]:
        clock, cadence_ = driven()
        runs = 0
        hours: dict[int, int] = {}
        for index in range(24 * 3600 // PASS):  # one pass every 15 seconds for a day, nothing writing
            clock[0] += PASS
            planned = cadence_.plan(("copilot_local",))
            cadence_.observe(planned, {})
            if "copilot_local" in planned.due:
                runs += 1
                hours[index // (3600 // PASS)] = hours.get(index // (3600 // PASS), 0) + 1
                if real_writer and runs <= 24:  # the first two hours of runs, written for real
                    with ingest.scheduled_pass():
                        skipped_result(database_path=database, source="copilot_local", reason=IDLE_REASON)
        return runs, max(hours.values())

    assert day(real_writer=False) == (288, 12), "against 5,760 when every pass ran it: 12 an hour against 240"
    assert day(real_writer=True) == (288, 12)
    with spend_db.connect(database) as connection:
        rows = connection.execute(
            "SELECT started_at, finished_at FROM ingest_runs WHERE source='copilot_local'"
        ).fetchall()
    assert len(rows) == 1, "24 runs after the first moved the finish of the first run's row"
    assert datetime.fromisoformat(rows[0][1].replace("Z", "+00:00")) > datetime.fromisoformat(rows[0][0].replace("Z", "+00:00"))


def test_after_a_restart_the_pass_still_reads_a_recent_source_every_minute(tmp_path, monkeypatch):
    _quiet_scheduler_parts(monkeypatch)
    passes = _recording_sources(monkeypatch)  # nothing writes in these passes
    settings = settings_for(tmp_path)
    _wrote(settings.database_path, "claude_local", 3600)  # an hour before this start
    scheduler_ = scheduler.create_scheduler(settings, PricingEngine.load(settings.pricing_path))
    clock = [5000.0]
    job = _local_job(scheduler_, clock)
    _pass(job, clock, 0)
    assert set(passes[-1]) == set(registry_keys())
    for _ in range(3):
        _pass(job, clock)
        assert passes[-1] == [], "a tool used an hour ago is not active: it waits a minute, not five"
    _pass(job, clock)
    assert passes[-1] == ["claude_local"], "read within a minute of a restart"
    assert stored_intervals(settings.database_path)["claude_local"] == cadence.RECENT_INTERVAL_SECONDS


def test_a_deferred_source_keeps_its_last_failure_and_does_not_re_log_it(tmp_path, monkeypatch, caplog):
    _quiet_scheduler_parts(monkeypatch)

    def writes(source, database):
        if source == "grok_local":
            failed_result(database_path=database, source=source, reason=GONE)
        return 0

    passes = _recording_sources(monkeypatch, writes)
    settings = settings_for(tmp_path)
    scheduler_ = scheduler.create_scheduler(settings, PricingEngine.load(settings.pricing_path))
    clock = [5000.0]
    job = _local_job(scheduler_, clock)
    caplog.set_level(logging.DEBUG, logger="burnrate.ingest")

    _pass(job, clock, 0)
    assert freshness.heartbeat()["failed"] == ["grok_local"]
    caplog.clear()
    for _ in range(5):
        _pass(job, clock)
        assert "grok_local" not in passes[-1], "a failure is not activity"
    assert freshness.heartbeat()["failed"] == ["grok_local"], "its last outcome stands while it waits"
    assert not [record for record in caplog.records if record.levelno >= logging.INFO], "old news stays quiet"


def test_the_worker_is_asked_for_only_the_sources_the_pass_found_due(tmp_path, monkeypatch):
    _quiet_scheduler_parts(monkeypatch)
    monkeypatch.setenv("BURNRATE_COLLECTOR_PROCESS", "1")
    asked = []

    class Worker:
        def __init__(self, _settings):
            pass

        def stop(self):
            pass

        def run_pass(self, timeout=None, *, only=None):
            asked.append(tuple(only))
            return {
                "timings": {key: 0.7 for key in only if ":" not in key},
                "results": {
                    key: {"written": 5 if key == "claude_local" else 0, "status": "success"}
                    for key in only if ":" not in key
                },
                "lanes": {key: {"written": 0, "status": "success"} for key in only if ":" in key},
                "errors": [],
            }

    monkeypatch.setattr(collector, "CollectorWorker", Worker)
    settings = settings_for(tmp_path)
    scheduler_ = scheduler.create_scheduler(settings, PricingEngine.load(settings.pricing_path))
    clock = [5000.0]
    job = _local_job(scheduler_, clock)

    _pass(job, clock, 0)
    assert asked == [tuple(registry_keys())]
    _pass(job, clock)
    assert asked[-1] == ("claude_local",), "only the source that wrote runs on the next pass"
    assert freshness.heartbeat()["slowest"] == [["claude_local", 0.7]], "a deferred source spent no time"
    for _ in range(19):
        _pass(job, clock)
    assert set(asked[-1]) == set(registry_keys()), "five minutes later the idle ones run again"
    assert stored_intervals(settings.database_path)["copilot_local"] == cadence.IDLE_INTERVAL_SECONDS
    scheduler_.cadence.request_refresh()
    _pass(job, clock)
    assert asked[-1] == tuple(registry_keys())


def test_a_real_worker_pass_runs_only_the_named_sources(tmp_path):
    settings = settings_for(tmp_path)

    def counts():
        with spend_db.connect(settings.database_path) as connection:
            return dict(connection.execute("SELECT source, COUNT(*) FROM ingest_runs GROUP BY source").fetchall())

    worker = collector.CollectorWorker(settings)
    try:
        reply = worker.run_pass(timeout=180, only=["codex_local"])
        assert set(reply["timings"]) == {"codex_local"}, "nothing else was asked of the worker"
        assert reply["lanes"] == {} and "profiles_local" not in reply["timings"]
        first = counts()
        assert set(first) == {"codex_local"}
        reply = worker.run_pass(timeout=180)  # without a list every source runs, as before
        assert "claude_local" in reply["timings"]
        assert counts()["codex_local"] == first["codex_local"], "a run that changed nothing was folded"
    finally:
        worker.stop()


def test_profile_lanes_run_on_their_own_cadence_in_the_pass(tmp_path, monkeypatch, isolated_sources):
    _quiet_scheduler_parts(monkeypatch)
    home = isolated_sources
    settings = settings_for(tmp_path)
    pricing = PricingEngine.load(settings.pricing_path)
    transcript = home / ".claude-work" / "projects" / "app" / "work.jsonl"
    _write_claude_transcript(transcript, session_id="s-work", message_id="m-work")
    (home / ".claude-side" / "projects").mkdir(parents=True)
    _write_v2_profiles(settings.database_path, {"claude_local": {
        "default": _profile_record("claude_local", "default", home / ".claude" / "projects"),
        "claude-code-work": _profile_record("claude_local", "claude-code-work", home / ".claude-work"),
        "claude-code-side": _profile_record("claude_local", "claude-code-side", home / ".claude-side"),
    }})
    work, side = "claude_local:claude-code-work", "claude_local:claude-code-side"
    assert sorted(profiles_local.lane_key(item) for item in profiles_local.lanes(settings.database_path)) == [side, work]

    # The scheduler plans each lane by what that lane wrote (the registry sources are out of this test's way).
    seen = []
    real = profiles_local.ingest

    def recording(*, database_path, pricing, only=None, lane_results=None, known=None):
        seen.append(None if only is None else frozenset(key for key in only if ":" in key))
        return real(database_path=database_path, pricing=pricing, only=only, lane_results=lane_results, known=known)

    monkeypatch.setattr(profiles_local, "ingest", recording)
    monkeypatch.setattr(scheduler, "_run_ingest_specs", lambda *args, **kwargs: None)
    scheduler_ = scheduler.create_scheduler(settings, pricing)
    clock = [5000.0]
    job = _local_job(scheduler_, clock)
    _pass(job, clock, 0)
    assert {work, side} <= seen[-1]
    for _ in range(3):
        _pass(job, clock)
        assert seen[-1] == {work}, "the lane that wrote runs on every pass; the other waits five minutes"
    for _ in range(17):
        _pass(job, clock)
    assert seen[-1] == {work, side}, "five minutes on, the lane that wrote nothing runs again"

    # The pass itself runs just the lanes it is named.
    reply = collector.run_local_pass(settings, pricing, only=[side])
    assert set(reply["lanes"]) == {side} and reply["lanes"][side]["written"] == 0
    _write_claude_transcript(transcript, session_id="s-work", message_id="m-work-2")
    reply = collector.run_local_pass(settings, pricing, only=[work])
    assert reply["lanes"][work]["written"] == 1 and reply["results"]["profiles_local"]["written"] == 1


#---- ingest runs ------------------------------------------------------------------------------

def test_a_scheduled_no_op_run_keeps_the_start_of_its_episode_and_moves_its_finish(tmp_path):
    database = tmp_path / "spend.db"
    spend_db.initialize(database)

    def no_op(source="copilot_local"):
        return skipped_result(database_path=database, source=source, reason=IDLE_REASON)

    def rows():
        with spend_db.connect(database) as connection:
            return [tuple(row) for row in connection.execute(
                "SELECT id, started_at, finished_at, status, events_written, error FROM ingest_runs "
                "WHERE source='copilot_local' ORDER BY id")]

    no_op()
    no_op()  # the CLI and the backfill keep one row per run
    assert len(rows()) == 2
    with ingest.scheduled_pass():  # the first scheduled pass: nothing of an earlier pass to fold into
        no_op()
    episode = rows()[-1]
    assert len(rows()) == 3 and episode[3] == "skipped"
    time.sleep(0.01)
    with ingest.scheduled_pass():  # the next pass changes nothing
        no_op()
    with ingest.scheduled_pass():
        no_op()
    after = rows()
    assert len(after) == 3, "nothing changed: the episode kept its row"
    assert (after[-1][0], after[-1][1]) == (episode[0], episode[1]), "same row, same start"
    assert after[-1][2] > episode[2] and after[-1][3:] == episode[3:], "a later finish, the same outcome"

    ingest.reset_state()  # another process: its runs never fold into a row this one did not write
    with ingest.scheduled_pass():
        no_op()
    assert len(rows()) == 4 and rows()[2] == after[2], "the earlier episode is untouched"
    ingest.reset_state()
    with ingest.scheduled_pass():  # each pass keeps its own record, even when a source reports twice
        no_op()
        no_op()
    assert len(rows()) == 6


def test_a_run_that_wrote_or_changed_its_outcome_starts_a_new_row(tmp_path):
    database = tmp_path / "spend.db"
    spend_db.initialize(database)
    pricing = PricingEngine.load(PRICING)

    def row(raw_id: str) -> UsageRow:
        return UsageRow(source="copilot_local", tool_key="copilot", model_key="gpt-5.6-sol", occurred_at=NOW,
                        session_id=None, project=None, input_tokens=10, cached_input_tokens=0,
                        cache_write_tokens=0, cache_write_1h_tokens=0, output_tokens=2, reasoning_tokens=None,
                        cost_usd=None, raw_id=raw_id)

    def outcome(source="copilot_local"):
        with spend_db.connect(database) as connection:
            return [tuple(item) for item in connection.execute(
                "SELECT status, events_written, error FROM ingest_runs WHERE source=? ORDER BY id", (source,))]

    def passes(*runs):  # each run in a scheduled pass of its own
        for run in runs:
            with ingest.scheduled_pass():
                run()

    passes(
        lambda: skipped_result(database_path=database, source="copilot_local", reason=IDLE_REASON),
        lambda: failed_result(database_path=database, source="copilot_local", reason=GONE),
        lambda: failed_result(database_path=database, source="copilot_local", reason=GONE),  # the same failure again
        lambda: failed_result(database_path=database, source="copilot_local", reason="A different fault."),
        lambda: persist_rows(database_path=database, pricing=pricing, source="copilot_local", usage_rows=[row("copilot:1")]),
        lambda: persist_rows(database_path=database, pricing=pricing, source="copilot_local", usage_rows=[row("copilot:2")]),
    )
    assert outcome() == [
        ("skipped", 0, IDLE_REASON),
        ("failed", 0, GONE),  # the second identical failure moved the first row's finish
        ("failed", 0, "A different fault."),
        ("success", 1, None),
        ("success", 1, None),
    ]
    with ingest.scheduled_pass(), spend_db.connect(database) as connection:  # sync receipts keep every run
        for _ in range(2):
            run = ingest.IngestRun.start(connection, "sync:work")
            run.finish(status="success")
    assert outcome("sync:work") == [("success", 0, None), ("success", 0, None)]


def _seed_success(database, source: str, finished: datetime) -> None:
    with spend_db.connect(database) as connection:
        connection.execute(
            "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written) VALUES(?,?,?,'success',0)",
            (source, _iso(finished - timedelta(seconds=2)), _iso(finished)),
        )


def test_readers_take_the_last_attempt_from_finished_at_and_since_when_from_started_at(tmp_path):
    settings = settings_for(tmp_path)
    pricing = PricingEngine.load(PRICING)
    started, finished = _at(-2 * 86400), _at(-240)  # an episode two days old, last attempted four minutes ago
    for _ in range(2):  # a process past its catch-up passes, which do not report stale sources
        freshness.pass_finished({}, [], 1.0, NOW)

    def with_interval(interval):
        with spend_db.connect(settings.database_path) as connection:
            connection.execute("DELETE FROM ingest_runs")
            connection.execute("DELETE FROM app_meta WHERE key=?", (cadence.KEY,))
            connection.execute(
                "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written) VALUES(?,?,?,'success',0)",
                ("copilot_local", _iso(started), _iso(finished)),
            )
        if interval:
            assert cadence.save(settings.database_path, {"copilot_local": interval})

    with_interval(None)
    assert _copilot_issue(settings) == "stale", "judged against the 15-second pass, as before"
    with_interval(cadence.IDLE_INTERVAL_SECONDS)
    assert _copilot_issue(settings) is None, "not stale while it waits for its five-minute run"
    with spend_db.connect_readonly(settings.database_path) as connection:
        row = next(item for item in diagnostics.source_reports(
            connection, NOW, {}, settings=settings, pricing=pricing) if item["source"] == "copilot_local")
        assert row["lastAttempt"] == _iso(finished) and row["state"] == "healthy"
        health = next(item for item in plans_value_store.load_source_health(connection, as_of=NOW)
                      if item["source"] == "copilot_local")
        assert health["lastAttemptAt"] == _iso(finished) and health["freshness"]["state"] == "recent"
        cleared = next(item for item in source_facts(connection, {}, NOW)
                       if item["evidence"]["source"] == "copilot_local")
        assert cleared["usableUntil"] == _iso(finished + timedelta(seconds=180)), "a success: the ordinary window"
    with spend_db.connect(settings.database_path) as connection:  # its latest run failed four minutes ago
        connection.execute(
            "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written, error) "
            "VALUES(?,?,?,'failed',0,?)", ("copilot_local", _iso(started), _iso(finished), GONE),
        )
        spend_db.prune_ingest_runs(connection)
        kept = connection.execute(
            "SELECT started_at, finished_at FROM ingest_runs WHERE source='copilot_local' AND status='failed'"
        ).fetchone()
    assert tuple(kept) == (_iso(started), _iso(finished)), "the source's latest row survives the prune"
    with spend_db.connect_readonly(settings.database_path) as connection:
        breach = next(item for item in source_facts(connection, {}, NOW)
                      if item["evidence"]["source"] == "copilot_local")
    assert breach["condition"] == "breach"
    assert breach["usableUntil"] == _iso(finished + timedelta(seconds=615)), "a failure stays evidence until a run is overdue"


def _copilot_issue(settings) -> str | None:
    report = freshness.report(settings, NOW)
    return next((issue["state"] for issue in report["issues"] if issue["key"] == "copilot_local"), None)


def test_the_support_report_dates_a_repeated_failure_by_its_last_attempt_and_says_since_when(tmp_path):
    settings = settings_for(tmp_path)
    with spend_db.connect(settings.database_path) as connection:
        for source, started, finished, error in (
            ("grok_local", _at(-2 * 86400), _at(-30), GONE),  # two days of the same failure: one row
            ("codex_local", _at(-5), _at(-3), "A different fault."),
        ):
            connection.execute(
                "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written, error) "
                "VALUES(?,?,?,'failed',0,?)", (source, _iso(started), _iso(finished), error),
            )
    text = build_report(settings, now=NOW, log_dir=tmp_path / "logs")
    failed = text.split("## Recent failed runs (2)")[1].splitlines()
    assert f"- {_iso(_at(-30))} grok_local (since {_iso(_at(-2 * 86400))}): {GONE}" in failed
    assert f"- {_iso(_at(-3))} codex_local: A different fault." in failed


#---- liveness and the data clock --------------------------------------------------------------

def _nav_status(database, now: datetime) -> str:
    return aggregate.aggregate_nav(
        database_path=database, pricing=PricingEngine.load(PRICING), timezone="UTC",
        cadence_seconds=PASS, now=now,
    )["status"]


def test_collection_is_alive_while_its_passes_finish_whatever_the_sources_wrote(tmp_path):
    live, quiet = tmp_path / "live.db", tmp_path / "quiet.db"
    for database in (live, quiet):
        spend_db.initialize(database)
        _seed_success(database, "copilot_local", _at(-600))  # an idle source: its last run was ten minutes ago

    def status(now):
        return _nav_status(live, now), _nav_status(quiet, now)

    assert status(_at(30)) == ("stale", "stale"), "rows alone say both loops stopped ten minutes ago"
    freshness.pass_finished({}, [], 1.0, now=NOW, database_path=live)
    assert status(_at(30)) == ("live", "stale"), "the loop that finishes its passes is alive; rows did not change"
    freshness.pass_finished({}, [], 1.0, now=_at(45), database_path=live)
    assert status(_at(75)) == ("live", "stale")
    assert status(_at(45 + 61))[0] == "stale", "a loop that stops finishing passes is stale within the minute"
    # A pass still running is life too, on the clock it started in.
    freshness.pass_started(live)
    moment = datetime.now(UTC)
    assert freshness.last_pass(live, moment) is not None and moment - freshness.last_pass(live, moment) < timedelta(seconds=5)
    assert freshness.last_pass(quiet, moment) is None, "one loop's passes say nothing about another database"
    assert freshness.heartbeat(moment).keys() == {"lastPassAt", "lastPassAgeSeconds", "lastPassSeconds", "running",
                                                   "runningSeconds", "slowest", "failed", "uptimeSeconds", "passes", "stalled"}


class _ClockMeta(type):
    def __instancecheck__(cls, value):
        return isinstance(value, datetime)


def test_the_data_clock_follows_the_finished_pass_and_keeps_summary_memo_hits(tmp_path, monkeypatch):
    aggregate.reset_memo()
    written, idle = tmp_path / "written.db", tmp_path / "idle.db"
    for database in (written, idle):
        spend_db.initialize(database)
    _seed_success(written, "claude_local", NOW)  # how it was: every pass wrote a successful run
    _seed_success(idle, "claude_local", _at(-600))  # now: the source last ran ten minutes ago
    freshness.pass_finished({}, [], 1.0, now=NOW, database_path=idle)
    current = [NOW]

    class Clock(datetime, metaclass=_ClockMeta):
        @classmethod
        def now(cls, tz=None):
            return current[0].astimezone(tz) if tz else current[0]

    monkeypatch.setattr(aggregate, "datetime", Clock)
    computed = []
    real = aggregate.aggregate_summary

    def counting(**kwargs):
        computed.append(kwargs["now"])
        return real(**kwargs)

    monkeypatch.setattr(aggregate, "aggregate_summary", counting)
    for offset in (5, 30, 59):  # every request between two passes
        current[0] = _at(offset)
        assert aggregate.data_clock(written, PASS) == aggregate.data_clock(idle, PASS) == NOW
        for database in (written, idle):
            aggregate.aggregate_summary_cached(
                database_path=database, pricing=PricingEngine.load(PRICING), window_key="1d", tool="all",
                timezone="UTC", cache_threshold=0.75, cadence_seconds=PASS,
                now=aggregate.data_clock(database, PASS),
            )
    assert computed == [NOW, NOW], "one computation each: the clock is as still as when every pass wrote"
    freshness.pass_finished({}, [], 1.0, now=_at(PASS), database_path=idle)
    current[0] = _at(PASS + 5)
    assert aggregate.data_clock(idle, PASS) == _at(PASS), "and it moves with the next pass"
    current[0] = _at(PASS + 61)
    assert aggregate.data_clock(idle, PASS) == current[0], "a stopped loop falls back to the real clock in a minute"
    assert aggregate.data_clock(idle, PASS, now=_at(PASS + 5)) == _at(PASS + 5), "an injected clock is not moved by a pass"
    aggregate.reset_memo()


#---- logging ----------------------------------------------------------------------------------

def _quiet_plan() -> cadence.PlannedPass:
    return cadence.PlannedPass(
        at=0.0, sources=("copilot_local", "traycer_local"), due=(), deferred=("copilot_local", "traycer_local"),
        intervals={"copilot_local": 300, "traycer_local": 300},
        tiers={"copilot_local": "idle", "traycer_local": "idle"}, forced=False,
    )


def test_quiet_passes_log_at_debug_and_one_summary_every_fifteen_minutes(monkeypatch, caplog):
    clock = [1000.0]
    monkeypatch.setattr(freshness.time, "monotonic", lambda: clock[0])
    freshness.reset_state()
    caplog.set_level(logging.DEBUG, logger="burnrate.ingest")
    for index in range(240):  # one quiet hour, a pass every 15 seconds
        clock[0] = 1000.0 + index * PASS
        freshness.pass_finished({"copilot_local": 0.0}, [], 1.2, written=0, planned=_quiet_plan())
    lines = [record.getMessage() for record in caplog.records if record.levelno >= logging.INFO]
    assert len(lines) == 3, "at most four INFO lines an hour"
    assert [line.split(": ")[1].split(",")[0] for line in lines] == ["61 passes", "60 passes", "60 passes"]
    for line in lines:
        assert "0 rows written, pass p50 1.20s p95 1.20s; sources active 0, recent 0, idle 2; skipped by cadence: " in line
    assert "copilot_local x" in lines[0] and "traycer_local x" in lines[0]
    passes = [record for record in caplog.records if "local ingest pass" in record.getMessage()]
    assert len(passes) == 240 and all(record.levelno == logging.DEBUG for record in passes)


def test_a_pass_that_wrote_was_slow_or_had_a_failure_is_logged_at_info(caplog):
    caplog.set_level(logging.DEBUG, logger="burnrate.ingest")
    ran, waited = ("grok_local",), ("copilot_local",)

    def plan(due, failed):
        return cadence.PlannedPass(at=0.0, sources=("grok_local", "copilot_local"), due=due, deferred=waited,
                                   intervals={}, tiers={}, forced=False)

    def finish(*args, **kwargs):
        freshness.reset_state()
        caplog.clear()
        freshness.pass_finished({}, *args, **kwargs)
        return [record.levelno for record in caplog.records if "local ingest pass" in record.getMessage()]

    assert finish([], 1.0, written=7, planned=plan((), ())) == [logging.INFO], "it wrote rows"
    assert finish([], 5.1, written=0, planned=plan((), ())) == [logging.INFO], "it took over five seconds"
    assert finish(["grok_local"], 1.0, written=0, planned=plan((), ()), errored=True) == [logging.INFO]
    assert finish(["grok_local"], 1.0, written=0, planned=plan(ran, waited)) == [logging.INFO], "a source failed in it"
    assert finish(["copilot_local"], 1.0, written=0, planned=plan(ran, waited)) == [logging.DEBUG], "that failure is old"
    assert finish([], 1.0, written=0, planned=plan((), ())) == [logging.DEBUG]


#---- a user refresh ---------------------------------------------------------------------------

def test_the_refresh_button_and_setup_scan_run_every_source_on_the_next_pass(tmp_path, monkeypatch):
    _quiet_scheduler_parts(monkeypatch)
    passes = _recording_sources(monkeypatch)
    created = []
    real_create = scheduler.create_scheduler
    monkeypatch.setattr("spend_app.api.create_scheduler", lambda *args, **kwargs: created.append(real_create(*args, **kwargs)) or created[-1])
    monkeypatch.setattr("spend_app.quotas.nudge_quota_lanes", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("spend_app.quotas.poll_quotas", lambda **_kwargs: {"polledProviders": []})
    settings = settings_for(tmp_path)
    app = create_app(settings)
    clock = [5000.0]
    job = _local_job(created[0], clock)
    client = local_client(app, settings.database_path)

    _pass(job, clock, 0)
    assert set(passes[-1]) == set(registry_keys())
    _pass(job, clock)
    assert passes[-1] == [], "nothing wrote: every source waits"
    assert client.post("/api/spend/quotas/refresh", headers=API_HEADERS).json()["ok"] is True
    _pass(job, clock)
    assert set(passes[-1]) == set(registry_keys()), "the desktop Refresh button reads every source"
    _pass(job, clock)
    assert passes[-1] == []
    assert client.post("/api/setup/scan", headers=API_HEADERS).json()["ok"] is True
    _pass(job, clock)
    assert set(passes[-1]) == set(registry_keys()), "so does the setup wizard's check again"
    assert len(passes) == 5


def test_saving_or_rechecking_a_connection_runs_every_source_on_the_next_pass(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    forced = []
    monkeypatch.setattr(
        "spend_app.connection_api.Service.mutate",
        lambda self, body, profile=None: {"connection": {"source": body["source"], "revision": 1}, "requestId": body["requestId"]},
    )
    app = FastAPI()
    app.include_router(connection_router(settings, request_collection=lambda: forced.append(1)))
    client = TestClient(app)

    def post(operation: str) -> int:
        return client.post(
            "/api/connections",
            json={"source": "claude_local", "operation": operation, "requestId": str(uuid4()), "revision": 1},
            headers=API_HEADERS,
        ).status_code

    for operation in ("connect", "reconnect", "recheck", "add_profile"):
        assert post(operation) == 200
    assert forced == [1, 1, 1, 1], "saving, adding or rechecking a connection reads every source next"
    for operation in ("disable", "rename_profile", "remove_profile", "dismiss_candidate"):
        assert post(operation) == 200
    assert len(forced) == 4, "disconnecting or tidying up is not a refresh"
