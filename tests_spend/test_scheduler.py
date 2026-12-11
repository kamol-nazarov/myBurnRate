import inspect
from pathlib import Path

import pytest
from tests_spend.local_client_fixture import local_client

from spend_app.config import (
    ACTIVITY_POLL_SECONDS,
    ADMIN_INGEST_INTERVAL_MINUTES,
    LOCAL_INGEST_INTERVAL_SECONDS,
    QUOTA_POLL_SECONDS,
    Settings,
)
from spend_app.pricing import PricingEngine
from spend_app.providers import PROVIDERS, ProviderSpec, iter_local_ingest
from spend_app.quotas import poll_activity, poll_quotas
from spend_app.scheduler import create_scheduler, underlying_job_func


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolated_scheduler_sources(monkeypatch, tmp_path):
    """Replace source boundaries before constructing provider arguments."""
    from spend_app import providers

    home = tmp_path / "source-home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "CODEX_HOME",
                "CLAUDE_CONFIG_DIR", "GROK_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(home))
    monkeypatch.setattr(providers, "_home", lambda: home)
    # Computing Traycer kwargs must never inspect the operator's Grok log.
    monkeypatch.setattr(providers, "grok_coverage_start", lambda *_args: None)

    def no_background_start(*_args, **_kwargs):
        raise AssertionError("Scheduler fixtures must not start background workers")

    monkeypatch.setattr("apscheduler.schedulers.background.BackgroundScheduler.start", no_background_start)

LOCAL_INGEST_JOB_IDS = ("local-ingest",)
INGEST_JOB_IDS = (*LOCAL_INGEST_JOB_IDS, "provider-admin")
QUOTA_JOB_ID = "quota-poll"
ACTIVITY_JOB_ID = "activity"
SCHEDULER_JOB_IDS = (
    "attention",
    "capacity-forecast",
    "local-ingest",
    "provider-admin",
    "subscriptions",
    "quota-poll",
    "activity",
    "desktop-notifications",
)
LOCAL_INGEST_ALIASES = (
    "codex",
    "claude",
    "traycer",
    "opencode",
    "zcode",
    "grok",
    "antigravity",
    "muse",
)


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        database_path=tmp_path / "spend.db",
        pricing_path=ROOT / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="America/New_York",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40_000,
    )


def make_scheduler(tmp_path: Path):
    return create_scheduler(make_settings(tmp_path), PricingEngine.load(ROOT / "pricing"))


def test_traycer_local_kwargs_read_the_source_home(tmp_path: Path) -> None:
    pricing = PricingEngine.load(ROOT / "pricing")
    jobs = dict((spec.key, kwargs) for spec, kwargs in iter_local_ingest(make_settings(tmp_path), pricing))
    assert jobs["traycer_local"]["grok_covered_from"] is None
    assert str(tmp_path / "source-home") in jobs["traycer_local"]["database_glob"]


def test_local_ingest_is_near_real_time_and_admin_jobs_stay_rate_limited(tmp_path: Path) -> None:
    scheduler = make_scheduler(tmp_path)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    assert set(jobs) == set(SCHEDULER_JOB_IDS)
    intervals = {job_id: int(job.trigger.interval.total_seconds()) for job_id, job in jobs.items()}
    for job_id in LOCAL_INGEST_JOB_IDS:
        assert intervals[job_id] == LOCAL_INGEST_INTERVAL_SECONDS
        assert jobs[job_id].misfire_grace_time >= LOCAL_INGEST_INTERVAL_SECONDS
    assert intervals["provider-admin"] == ADMIN_INGEST_INTERVAL_MINUTES * 60
    assert intervals["subscriptions"] == ADMIN_INGEST_INTERVAL_MINUTES * 60
    assert LOCAL_INGEST_INTERVAL_SECONDS == 15
    assert ADMIN_INGEST_INTERVAL_MINUTES == 15
    assert "cursor-csv" not in jobs


def test_quota_and_activity_jobs_are_independent_interval_jobs(tmp_path: Path) -> None:
    scheduler = make_scheduler(tmp_path)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    quota = jobs[QUOTA_JOB_ID]
    activity = jobs[ACTIVITY_JOB_ID]
    assert int(quota.trigger.interval.total_seconds()) == QUOTA_POLL_SECONDS
    assert int(activity.trigger.interval.total_seconds()) == ACTIVITY_POLL_SECONDS
    assert QUOTA_POLL_SECONDS == 15
    assert ACTIVITY_POLL_SECONDS == 4
    assert quota.max_instances == 1
    assert activity.max_instances == 1
    assert quota.coalesce is True
    assert activity.coalesce is True
    assert underlying_job_func(quota.func) is poll_quotas
    assert underlying_job_func(activity.func) is poll_activity
    database = tmp_path / "spend.db"
    assert quota.kwargs["database_path"] == activity.kwargs["database_path"] == database
    assert quota.kwargs["settings"] == activity.kwargs["settings"] == make_settings(tmp_path)
    assert quota.kwargs["pricing"] is activity.kwargs["pricing"]
    assert isinstance(quota.kwargs["pricing"], PricingEngine)
    assert quota.id != activity.id
    for job_id in LOCAL_INGEST_JOB_IDS:
        job = jobs[job_id]
        assert job.max_instances == 1
        assert job.coalesce is True
        assert int(job.trigger.interval.total_seconds()) == LOCAL_INGEST_INTERVAL_SECONDS


def test_create_scheduler_does_not_invoke_pollers(tmp_path: Path, monkeypatch) -> None:
    def boom(*_args, **_kwargs):
        raise AssertionError("poller must not run during scheduler construction")

    monkeypatch.setattr("spend_app.scheduler.poll_quotas", boom)
    monkeypatch.setattr("spend_app.scheduler.poll_activity", boom)
    make_scheduler(tmp_path)


def _previously_monitored_sources(monkeypatch):
    from spend_app.connections import empty_state
    from spend_app.providers import REGISTRY

    state = empty_state()
    state["legacy"] = [spec.key for spec in REGISTRY.local_ingest()]
    monkeypatch.setattr("spend_app.connections.Store.read", lambda self: state)
    monkeypatch.setattr("spend_app.connections.execute", lambda settings, pricing, spec, ingest, window=None: ingest(database_path=settings.database_path) if spec.key in state["legacy"] else {"status":"skipped"})


def test_local_ingest_job_runs_readers_serially(tmp_path: Path, monkeypatch) -> None:
    _previously_monitored_sources(monkeypatch)
    calls = []

    def recorder(name):
        def run(**_kwargs):
            calls.append(name)
            return {"status": "success"}

        return run

    for name in LOCAL_INGEST_ALIASES:
        monkeypatch.setattr(
            f"spend_app.scheduler.ingest_{name}_local",
            recorder(name),
        )
    scheduler = make_scheduler(tmp_path)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    jobs["local-ingest"].func()
    assert calls == [
        "codex", "claude", "traycer", "opencode", "zcode", "grok", "antigravity", "muse"
    ]


def test_experimental_provider_failure_is_isolated(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []

    def recorder(name, *, fail=False):
        def run(**_kwargs):
            calls.append(name)
            if fail:
                raise RuntimeError(f"{name} exploded")
            return {"status": "success"}

        return run

    for name in LOCAL_INGEST_ALIASES:
        monkeypatch.setattr(
            f"spend_app.scheduler.ingest_{name}_local",
            recorder(name, fail=(name == "grok")),
        )

    def boom(**_kwargs):
        calls.append("injected")
        raise RuntimeError("experimental boom")

    extra = ProviderSpec(
        key="requesty_local",
        ingest_import="tests:boom",
        capabilities=frozenset({"usage"}),
        stability="experimental",
        exactness="unavailable",
        enabled_by_default=False,
        ingest=boom,
        kind="local",
    )
    traycer_at = next(index for index, spec in enumerate(PROVIDERS) if spec.key == "traycer_local")
    monkeypatch.setattr(
        "spend_app.providers.PROVIDERS",
        PROVIDERS[: traycer_at + 1] + (extra,) + PROVIDERS[traycer_at + 1 :],
    )
    # Include the injected reader in this existing-user monitoring fixture.
    _previously_monitored_sources(monkeypatch)
    scheduler = make_scheduler(tmp_path)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    jobs["local-ingest"].func()
    assert calls == [
        "codex",
        "claude",
        "traycer",
        "injected",
        "opencode",
        "zcode",
        "grok",
        "antigravity",
        "muse",
    ]


def test_official_provider_failure_still_runs_remaining(tmp_path: Path, monkeypatch) -> None:
    _previously_monitored_sources(monkeypatch)
    calls: list[str] = []

    def recorder(name, *, fail=False):
        def run(**_kwargs):
            calls.append(name)
            if fail:
                raise RuntimeError(f"{name} exploded")
            return {"status": "success"}

        return run

    for name in LOCAL_INGEST_ALIASES:
        monkeypatch.setattr(
            f"spend_app.scheduler.ingest_{name}_local",
            recorder(name, fail=(name == "claude")),
        )
    scheduler = make_scheduler(tmp_path)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    with pytest.raises(RuntimeError, match="local ingest job"):
        jobs["local-ingest"].func()
    assert calls == [
        "codex",
        "claude",
        "traycer",
        "opencode",
        "zcode",
        "grok",
        "antigravity",
        "muse",
    ]


def test_local_ingest_follows_registry_and_keeps_adapter_signatures() -> None:
    from spend_app.adapters import antigravity_local, claude_local, codex_local, grok_local, muse_local
    from spend_app.providers import CAPABILITIES, EXACTNESS, REGISTRY, STABILITIES

    assert [spec.key for spec in REGISTRY.local_ingest()] == [
        "codex_local",
        "claude_local",
        "traycer_local",
        "opencode_local",
        "zcode_local",
        "grok_local",
        "antigravity_local",
        "muse_local",
        "copilot_local",
        "qoder_local",
        "minimax_local",
    ]
    assert [spec.key for spec in REGISTRY.admin_ingest()] == [
        "openai_admin",
        "anthropic_admin",
    ]
    # Cursor is no longer collected.
    for key in ("cursor_local", "cursor_usage_service", "cursor_admin", "cursor_csv"):
        assert REGISTRY.get(key) is None
    assert CAPABILITIES == frozenset({"usage", "quota", "activity", "admin"})
    assert STABILITIES == frozenset({"official", "experimental"})
    assert EXACTNESS == frozenset({"exact", "derived", "partial", "unavailable"})
    for module, key in (
        (codex_local, "codex_local"),
        (claude_local, "claude_local"),
        (grok_local, "grok_local"),
        (antigravity_local, "antigravity_local"),
        (muse_local, "muse_local"),
    ):
        spec = REGISTRY.get(key)
        assert spec is not None
        assert spec.ingest is module.ingest
        assert inspect.signature(spec.ingest) == inspect.signature(module.ingest)


def test_scheduled_poller_jobs_pass_database_path(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple[str, dict]] = []

    def fake_quotas(**kwargs):
        calls.append(("quota", kwargs))
        return {"written": 0}

    def fake_activity(**kwargs):
        calls.append(("activity", kwargs))
        return {"seen": 0}

    monkeypatch.setattr("spend_app.scheduler.poll_quotas", fake_quotas)
    monkeypatch.setattr("spend_app.scheduler.poll_activity", fake_activity)
    scheduler = make_scheduler(tmp_path)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    assert calls == []
    jobs[QUOTA_JOB_ID].func(**jobs[QUOTA_JOB_ID].kwargs)
    jobs[ACTIVITY_JOB_ID].func(**jobs[ACTIVITY_JOB_ID].kwargs)
    database = tmp_path / "spend.db"
    assert [name for name, _kwargs in calls] == ["quota", "activity"]
    assert all(kwargs["database_path"] == database for _name, kwargs in calls)
    assert all(kwargs["settings"] == make_settings(tmp_path) for _name, kwargs in calls)
    assert calls[0][1]["pricing"] is calls[1][1]["pricing"]


def test_disabled_scheduler_does_not_call_pollers(tmp_path: Path, monkeypatch) -> None:
    from spend_app.api import create_app

    calls: list[str] = []

    def fake_quotas(**_kwargs):
        calls.append("quota")
        return {}

    def fake_activity(**_kwargs):
        calls.append("activity")
        return {}

    monkeypatch.setattr("spend_app.scheduler.poll_quotas", fake_quotas)
    monkeypatch.setattr("spend_app.scheduler.poll_activity", fake_activity)
    settings = make_settings(tmp_path)
    client = local_client(create_app(settings, enable_scheduler=False), settings.database_path)
    assert client.get("/api/spend/summary").status_code == 200
    assert calls == []
