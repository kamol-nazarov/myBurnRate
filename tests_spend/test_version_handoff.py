"""A newer BURNRATE version upgraded the database: one warning, no traceback, clean handoff.

On 2026-12-09 an older collector kept running against a database a newer version had
migrated. Every scheduler job logged a traceback every few seconds and every freshness
read answered 500. These tests pin the handoff instead: the first reader to notice
records it once, stops the scheduler, answers 503 with one stable code, refuses further
writes, and the service exits with its own status.
"""

from __future__ import annotations

import atexit
import logging
import threading
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from spend_app import schema_handoff, service
from spend_app.api import create_app
from spend_app.config import Settings
from spend_app.db import connect, initialize
from spend_app.scheduler import CollectionScheduler, underlying_job_func
from spend_app.schema_handoff import DatabaseUpgradedError
from tests_spend.local_client_fixture import local_client

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_HANDOFF_LOGGER = "burnrate.handoff"


@pytest.fixture(autouse=True)
def forget_handoffs():
    schema_handoff.reset()
    yield
    schema_handoff.reset()


def make_settings(database: Path) -> Settings:
    return Settings(
        database_path=database,
        pricing_path=ROOT / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40_000,
    )


def upgraded_database(tmp_path: Path, *, behind_by: int = 1) -> tuple[Path, int, int]:
    """A real database whose recorded schema is ``behind_by`` versions past this code."""
    from spend_app.db import SCHEMA_VERSION

    tmp_path.mkdir(parents=True, exist_ok=True)
    database = tmp_path / "spend.db"
    initialize(database)
    newer = SCHEMA_VERSION + behind_by
    with connect(database) as connection:
        connection.execute(
            "UPDATE app_meta SET value=? WHERE key='schema_version'", (str(newer),)
        )
    return database, newer, SCHEMA_VERSION


def handoff_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == SCHEMA_HANDOFF_LOGGER and record.levelno == logging.WARNING
    ]


def tracebacks(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.exc_info is not None]


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def handoff_log():
    """Records from the handoff logger itself.

    The service closes every root handler before it starts uvicorn, which takes
    pytest's caplog handler with it; a handler on our own logger survives that.
    """
    logger = logging.getLogger(SCHEMA_HANDOFF_LOGGER)
    handler = _CaptureHandler()
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler.records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


def warnings_in(records: list[logging.LogRecord]) -> list[logging.LogRecord]:
    return [
        record
        for record in records
        if record.name == SCHEMA_HANDOFF_LOGGER and record.levelno == logging.WARNING
    ]


# ---------------------------------------------------------------------------
# 1. One WARNING, no traceback, and no writes once the database moved on
# ---------------------------------------------------------------------------


def test_initialize_reports_the_upgrade_once_and_refuses_further_writes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    database, newer, supported = upgraded_database(tmp_path)

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(DatabaseUpgradedError) as first,
    ):
        initialize(database)

    assert first.value.database_version == newer
    assert first.value.supported_version == supported
    # Still the message older callers and logs already match.
    assert "newer schema" in str(first.value)
    warnings = handoff_warnings(caplog)
    assert len(warnings) == 1, [record.getMessage() for record in warnings]
    assert "was upgraded by a newer version" in warnings[0].getMessage()
    assert str(newer) in warnings[0].getMessage()
    assert warnings[0].exc_info is None
    assert tracebacks(caplog) == []
    assert schema_handoff.is_upgraded(database) is True

    # The next caller is told the same thing without a second WARNING.
    with pytest.raises(DatabaseUpgradedError):
        initialize(database)
    assert len(handoff_warnings(caplog)) == 1

    # Old code must never store rows into a database a newer version owns.
    with pytest.raises(DatabaseUpgradedError), connect(database):
        pass


def test_an_unrelated_database_is_untouched_by_another_handoff(
    tmp_path: Path,
) -> None:
    upgraded, _, _ = upgraded_database(tmp_path / "upgraded")
    healthy = tmp_path / "healthy" / "spend.db"
    initialize(healthy)

    with pytest.raises(DatabaseUpgradedError):
        initialize(upgraded)

    assert schema_handoff.is_upgraded(upgraded) is True
    assert schema_handoff.is_upgraded(healthy) is False
    with connect(healthy) as connection:
        assert connection.execute("SELECT 1").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# 2. Every scheduler job stops, and none of them logs a traceback
# ---------------------------------------------------------------------------


def test_scheduler_jobs_stop_quietly_when_the_job_meets_the_newer_schema(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    database, newer, supported = upgraded_database(tmp_path)
    ran: list[str] = []

    def poll_quotas() -> None:
        raise DatabaseUpgradedError(newer, supported, path=database)

    def poll_activity() -> None:
        ran.append("activity")

    scheduler = CollectionScheduler(database_path=database)
    scheduler.add_job(poll_quotas, "interval", seconds=15, id="quota-poll")
    scheduler.add_job(poll_activity, "interval", seconds=4, id="activity")

    with caplog.at_level(logging.WARNING):
        scheduler.get_job("quota-poll").func()  # must not raise

    assert ran == []
    assert scheduler.collection_stopping.is_set()
    # Every scheduled job is gone, not merely paused.
    assert scheduler.get_jobs() == []
    assert len(handoff_warnings(caplog)) == 1
    assert tracebacks(caplog) == []
    assert [
        record for record in caplog.records if record.levelno >= logging.ERROR
    ] == []


def test_a_later_resume_cannot_revive_jobs_after_the_newer_schema_stop(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Another maintenance step pauses and resumes the scheduler; the handoff must survive it."""
    from apscheduler.schedulers.base import STATE_PAUSED, STATE_RUNNING, STATE_STOPPED

    database, newer, supported = upgraded_database(tmp_path)
    ran: list[str] = []

    def poll_quotas() -> None:
        raise DatabaseUpgradedError(newer, supported, path=database)

    def poll_activity() -> None:
        ran.append("activity")

    scheduler = CollectionScheduler(database_path=database)
    scheduler.add_job(poll_quotas, "interval", seconds=15, id="quota-poll")
    scheduler.add_job(poll_activity, "interval", seconds=4, id="activity")
    with caplog.at_level(logging.WARNING):
        scheduler.get_job("quota-poll").func()

    # WS2's reclaim pauses and resumes around its work. resume() from PAUSED is
    # exactly the call that would revive a paused scheduler, so nothing may be left
    # to revive: the handoff removed the jobs, it did not park them.
    scheduler._event = (
        threading.Event()
    )  # what start() would create; no loop thread here
    scheduler.state = STATE_PAUSED
    scheduler.resume()
    assert scheduler.state == STATE_RUNNING
    assert scheduler._pending_jobs == []
    assert scheduler.get_jobs() == []

    # Even a job added after the resume cannot run.
    scheduler.state = STATE_STOPPED  # this scheduler has no started jobstores
    scheduler.add_job(poll_activity, "interval", seconds=4, id="activity")
    assert scheduler.get_job("activity").func() is None
    assert ran == []

    # A queued submission is still dropped without an APScheduler submit error.
    class DummyJob:
        id = "dummy"
        _jobstore_alias = "default"

    scheduler._executor._do_submit_job(DummyJob(), [])
    assert ran == []


def test_scheduler_swallows_an_aggregated_job_failure_that_only_reports_the_upgrade(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Collectors report a failed source as their own error; that must stay quiet too."""
    database, newer, supported = upgraded_database(tmp_path)

    def local_ingest_jobs() -> None:
        error = DatabaseUpgradedError(newer, supported, path=database)
        schema_handoff.record(error, database)
        raise RuntimeError("1 ingest job(s) failed") from error

    scheduler = CollectionScheduler(database_path=database)
    scheduler.add_job(local_ingest_jobs, "interval", seconds=15, id="local-ingest")

    with caplog.at_level(logging.WARNING):
        scheduler.get_job("local-ingest").func()

    assert scheduler.collection_stopping.is_set()
    assert len(handoff_warnings(caplog)) == 1
    assert tracebacks(caplog) == []
    assert [
        record for record in caplog.records if record.levelno >= logging.ERROR
    ] == []


def test_scheduler_jobs_are_registered_with_their_real_function(tmp_path: Path) -> None:
    """The guard wraps jobs; inspection still finds the function the job runs."""
    database, _, _ = upgraded_database(tmp_path)

    def poll_quotas() -> None:  # pragma: no cover - never called
        pass

    scheduler = CollectionScheduler(database_path=database)
    scheduler.add_job(poll_quotas, "interval", seconds=15, id="quota-poll")
    assert underlying_job_func(scheduler.get_job("quota-poll").func) is poll_quotas


def test_a_real_job_failure_is_still_raised_and_logged(tmp_path: Path) -> None:
    def broken() -> None:
        raise RuntimeError("a genuine collector fault")

    scheduler = CollectionScheduler(database_path=tmp_path / "spend.db")
    scheduler.add_job(broken, "interval", seconds=15, id="local-ingest")
    with pytest.raises(RuntimeError, match="genuine collector fault"):
        scheduler.get_job("local-ingest").func()
    assert not scheduler.collection_stopping.is_set()
    assert not schema_handoff.is_upgraded()


def test_the_executor_drops_a_queued_job_without_a_submit_error_after_the_handoff(
    tmp_path: Path,
) -> None:
    """APScheduler logs a submit failure with a traceback; the handoff must not cause one."""
    database, newer, supported = upgraded_database(tmp_path)
    scheduler = CollectionScheduler(database_path=database)
    scheduler.collection_stopping.set()
    scheduler._executor.stop_accepting()

    class DummyJob:
        id = "dummy"
        _jobstore_alias = "default"

    schema_handoff.record(
        DatabaseUpgradedError(newer, supported, path=database), database
    )
    scheduler._executor._do_submit_job(
        DummyJob(), []
    )  # silently dropped, no RuntimeError

    assert scheduler._active_jobs == 0


# ---------------------------------------------------------------------------
# 3. The API answers 503 with one stable code, never a 500 traceback
# ---------------------------------------------------------------------------


def _app_on_healthy_database(database: Path) -> TestClient:
    initialize(database)
    app = create_app(make_settings(database), enable_scheduler=False)
    return local_client(app, database)


def test_api_answers_503_with_the_stable_code_instead_of_a_500(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    database = tmp_path / "spend.db"
    client = _app_on_healthy_database(database)
    with connect(database) as connection:
        from spend_app.db import SCHEMA_VERSION

        connection.execute(
            "UPDATE app_meta SET value=? WHERE key='schema_version'",
            (str(SCHEMA_VERSION + 1),),
        )

    with caplog.at_level(logging.WARNING):
        # The request that first meets the newer schema: handled, not an ASGI traceback.
        first = client.get("/api/spend/freshness")
        # Every later call is answered from the recorded handoff, before any DB work.
        second = client.get("/api/spend/freshness")
        third = client.get("/api/connections")

    for response in (first, second, third):
        assert response.status_code == 503
        assert (
            response.json()["error"]["code"] == schema_handoff.ERROR_CODE == "APP-904"
        )
        assert response.headers["Cache-Control"] == "no-store"
    assert first.json()["error"]["message"].startswith("BURNRATE was updated")

    assert len(handoff_warnings(caplog)) == 1
    assert tracebacks(caplog) == []
    assert [
        record for record in caplog.records if record.levelno >= logging.ERROR
    ] == []


def test_healthz_still_answers_while_the_api_is_handing_over(
    tmp_path: Path,
) -> None:
    database = tmp_path / "spend.db"
    client = _app_on_healthy_database(database)
    error = DatabaseUpgradedError(99, 98, path=database)
    schema_handoff.record(error, database)

    assert client.get("/api/spend/freshness").status_code == 503
    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"


# ---------------------------------------------------------------------------
# 4. The service stops answering and exits with its own status
# ---------------------------------------------------------------------------


def _sandboxed_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data = tmp_path / "data"
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(data))
    monkeypatch.setenv("BURNRATE_PORT", "17334")
    monkeypatch.setattr(service, "acquire_mutex", lambda _name=None: object())
    monkeypatch.setattr(service, "release_mutex", lambda _mutex: None)
    monkeypatch.setattr(
        service, "configure_logging", lambda: data / "logs" / "dashboard.log"
    )
    monkeypatch.setattr(atexit, "register", lambda _fn: None)
    return data


def test_service_stops_the_server_on_a_handoff_and_exits_with_the_distinct_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handoff_log
) -> None:
    database, newer, supported = upgraded_database(tmp_path)
    _sandboxed_service(tmp_path, monkeypatch)
    servers = []

    class FakeConfig:
        def __init__(self, app, **_kwargs):
            self.app = app

    class FakeServer:
        def __init__(self, config):
            self.config = config
            self.should_exit = False
            servers.append(self)

        def run(self, sockets=None) -> None:
            # A scheduler job meets the newer schema while the server is up.
            schema_handoff.record(
                DatabaseUpgradedError(newer, supported, path=database), database
            )
            assert self.should_exit is True

    monkeypatch.setattr(service, "_is_real_uvicorn_run", lambda _mod: True)
    monkeypatch.setattr(service, "bind_listen_sockets", lambda _host, _port: [])
    monkeypatch.setattr(uvicorn, "Config", FakeConfig)
    monkeypatch.setattr(uvicorn, "Server", FakeServer)

    status = service.serve(host="127.0.0.1", port=17334)

    assert servers and servers[0].should_exit is True
    assert status == schema_handoff.EXIT_CODE == 75
    assert status not in {0, 1, 2}
    assert len(warnings_in(handoff_log)) == 1
    assert [record for record in handoff_log if record.exc_info is not None] == []


def test_service_exits_with_the_handoff_status_when_start_up_meets_the_newer_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handoff_log
) -> None:
    database, newer, supported = upgraded_database(tmp_path)
    _sandboxed_service(tmp_path, monkeypatch)

    def fake_run(*_args, **_kwargs) -> None:
        raise DatabaseUpgradedError(newer, supported, path=database)

    monkeypatch.setattr(uvicorn, "run", fake_run)

    assert service.serve(host="127.0.0.1", port=17334) == schema_handoff.EXIT_CODE

    assert len(warnings_in(handoff_log)) == 1
    assert [record for record in handoff_log if record.exc_info is not None] == []
    assert not service.pid_file().exists()
    assert not service.port_file().exists()


# ---------------------------------------------------------------------------
# 5. The desktop start path maps a service that exits 75 to APP-904
# ---------------------------------------------------------------------------


def _exiting_service_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A NativeClient whose spawned service exits with the handoff status at once."""
    import httpx

    from spend_app import native_desktop

    data = tmp_path / "data"
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(data))
    database = data / "spend.db"
    initialize(database)
    settings = make_settings(database)
    spawned: list[list[str]] = []

    class NoServiceHttpClient:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, _url, **_kwargs):
            raise httpx.ConnectError("no service")

    class ExitedService:
        def poll(self) -> int:
            return schema_handoff.EXIT_CODE

        def wait(self, timeout=None) -> int:
            return schema_handoff.EXIT_CODE

        def terminate(self) -> None:
            pass

    def fake_popen(command, **_kwargs):
        spawned.append(list(command))
        return ExitedService()

    monkeypatch.setattr(native_desktop.httpx, "Client", NoServiceHttpClient)
    monkeypatch.setattr(native_desktop.subprocess, "Popen", fake_popen)
    client = native_desktop.NativeClient(settings, port=17331, allow_port_fallback=True)
    return native_desktop, client, spawned


def test_ensure_service_maps_a_service_that_exits_75_to_app_904(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    native_desktop, client, spawned = _exiting_service_client(tmp_path, monkeypatch)

    with pytest.raises(native_desktop.DesktopError) as raised:
        client.ensure_service()

    assert raised.value.code == "APP-904"
    assert (
        "updated" in str(raised.value).lower()
        and "restart" in str(raised.value).lower()
    )
    # One spawn, no fallback port, no respawn.
    assert len(spawned) == 1
    assert client.port == 17331
    assert client.process is None


def test_restart_service_returns_app_904_when_the_service_exits_75(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, client, spawned = _exiting_service_client(tmp_path, monkeypatch)

    result = client.restart_service()

    assert result["ok"] is False
    assert result["code"] == "APP-904"
    assert "restart" in result["error"].lower()
    assert len(spawned) == 1
    assert client.port == 17331


def test_window_stops_starting_the_service_once_it_was_upgraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After APP-904 every poll reports it without spawning or touching the network."""
    from spend_app.wealthfront_window import DesktopBridge

    _, client, spawned = _exiting_service_client(tmp_path / "start", monkeypatch)
    bridge = DesktopBridge(client, preferences=tmp_path / "prefs.json")
    bridge._database_upgraded = True

    first = bridge.fetch_usage("today", "all")
    second = bridge.fetch_usage("today", "all")

    for result in (first, second):
        assert result["ok"] is False
        assert result["code"] == "APP-904"
        assert "restart" in result["error"].lower()
    assert spawned == []
    assert bridge._service_ready is False


# ---------------------------------------------------------------------------
# 6. The window shows a plain restart state, not an error banner
# ---------------------------------------------------------------------------


def test_window_shows_the_restart_state_for_app_904(tmp_path: Path) -> None:
    from tests_spend.test_page_math import run_page

    result = run_page(
        tmp_path,
        """
      state.report = { totals: {} };
      showLoadError({ code: 'APP-904', error: 'BURNRATE was updated — restart to continue. Error APP-904' }, 'Fallback');
      const banner = document.getElementById('errorBanner');
      const out = {
        hidden: banner.hidden,
        upgraded: banner.classList.contains('is-upgraded'),
        html: banner.innerHTML,
        stale: document.getElementById('sectionStack').classList.contains('is-stale'),
      };
      clearUpgradeState();
      clearLoadError();
      out.cleared = banner.hidden === true && !banner.classList.contains('is-upgraded');
      showLoadError({ code: 'NET-001', error: 'Can\\'t reach your hub.' }, 'Fallback');
      const errorBanner = document.getElementById('errorBanner');
      out.errorStyleRestored = !errorBanner.classList.contains('is-upgraded');
      out.errorHasCode = errorBanner.innerHTML.includes('NET-001');
      return out;
    """,
    )

    assert result["hidden"] is False
    assert result["upgraded"] is True
    assert "BURNRATE was updated" in result["html"]
    # Plain state: no code chip, no "showing the last known values", no action button.
    assert "<code>" not in result["html"]
    assert "<small>" not in result["html"]
    assert "<button" not in result["html"]
    assert result["stale"] is False
    assert result["cleared"] is True
    # A normal fault still gets the error banner with its code.
    assert result["errorStyleRestored"] is True
    assert result["errorHasCode"] is True


def test_window_restart_state_is_sticky_through_the_service_going_away(
    tmp_path: Path,
) -> None:
    """The service exits ~1 s after the first 503; the next poll fails with no response.

    That network failure (and any later APP-901) must not replace the plain restart
    state with an error banner or a "Restart service" button.
    """
    from tests_spend.test_page_math import run_page

    result = run_page(
        tmp_path,
        """
      state.report = { totals: {} };
      showLoadError({ code: 'APP-904', error: 'BURNRATE was updated — restart to continue. Error APP-904' }, 'Fallback');
      // The service is gone: a thrown transport error, then a no-response result.
      showLoadError(null, 'Could not refresh usage');
      showLoadError({ code: '', error: 'Could not refresh usage' }, 'Fallback');
      // Worst case: the window asks an older/misidentified service and gets APP-901.
      showLoadError({ code: 'APP-901', error: 'Service down' }, 'Fallback');
      clearLoadError();
      const banner = document.getElementById('errorBanner');
      const out = {
        visible: banner.hidden === false,
        upgraded: banner.classList.contains('is-upgraded'),
        html: banner.innerHTML,
        latched: typeof upgradeStateLatched === 'function' && upgradeStateLatched(),
      };
      // Only a live answer from a newer service ends the state.
      clearUpgradeState();
      out.cleared = !upgradeStateLatched();
      clearLoadError();
      out.hiddenAfterClear = banner.hidden === true;
      return out;
    """,
    )

    assert result["visible"] is True
    assert result["upgraded"] is True
    assert result["latched"] is True
    assert "BURNRATE was updated" in result["html"]
    assert "<button" not in result["html"]
    assert "APP-901" not in result["html"]
    assert "<code>" not in result["html"]
    assert "<small>" not in result["html"]
    assert result["cleared"] is True
    assert result["hiddenAfterClear"] is True


# ---------------------------------------------------------------------------
# 7. Scheduled tasks run the installed runtime, not the working directory
# ---------------------------------------------------------------------------


def test_watchdog_and_dashboard_tasks_isolate_python_from_the_working_directory() -> (
    None
):
    script = (ROOT / "scripts" / "BurnrateRuntime.ps1").read_text(encoding="utf-8")

    watchdog_action = [
        line.strip()
        for line in script.splitlines()
        if "New-ScheduledTaskAction" in line and "BurnrateWatchdogModule" in line
    ]
    assert len(watchdog_action) == 1
    assert "-I -m $($script:BurnrateWatchdogModule)" in watchdog_action[0]

    argument_list = script.split("function Get-BurnrateArgumentList", 1)[1]
    argument_list = argument_list.split("\n}", 1)[0]
    assert "'-I'," in argument_list
    assert argument_list.index("'-I'") < argument_list.index("'-m'")


def test_service_spawn_from_the_desktop_isolates_python() -> None:
    source = (ROOT / "spend_app" / "native_desktop.py").read_text(encoding="utf-8")
    marker = source.index('"spend_app.service",')
    window = source[max(0, marker - 400) : marker]
    assert '"-I",' in window
    assert window.rindex('"-I",') < window.rindex('"-m",')


def test_desktop_launches_isolate_python_from_the_working_directory() -> None:
    script = (ROOT / "scripts" / "BurnrateRuntime.ps1").read_text(encoding="utf-8")
    launches = [
        line.strip()
        for line in script.splitlines()
        if "spend_app.native_desktop" in line
    ]
    assert launches, "the desktop launch command lines must still be found"
    for line in launches:
        # The shortcut and Start-BurnrateDesktopWindow both start the window from the
        # working directory; -I keeps a checkout there out of sys.path.
        assert "-I -m spend_app.native_desktop" in line, line
