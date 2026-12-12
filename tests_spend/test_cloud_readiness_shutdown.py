"""Tests for Cloud /readyz readiness probe, graceful shutdown drain, and deploy configs."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from spend_app import api, cli, service
from spend_app.cloud import app as cloud_app_mod
from spend_app.cloud.app import create_cloud_app
from spend_app.cloud.auth_store import CloudAuthStore
from tests_spend.memory_email_sender import MemoryEmailSender
from spend_app.cloud.tenant import TenantManager
from spend_app.config import ROOT, Settings
from spend_app.db import initialize
from spend_app.scheduler import CollectionScheduler

DEPLOY_CLOUD = ROOT / "deploy" / "cloud"
FIXED_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _settings(tmp_path: Path, name: str = "spend.db") -> Settings:
    return Settings(
        database_path=tmp_path / name,
        pricing_path=ROOT / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40_000,
    )


def _make_cloud_app(tmp_path: Path, *, enable_purge_loop: bool = False):
    cloud_root = tmp_path / "cloud"
    store = CloudAuthStore(cloud_root / "auth.db")
    tenants = TenantManager(cloud_root)
    mailer = MemoryEmailSender()
    app = create_cloud_app(
        _settings(tmp_path),
        data_root=cloud_root,
        auth_store=store,
        tenant_manager=tenants,
        email_sender=mailer,
        now=FIXED_NOW,
        enable_purge_loop=enable_purge_loop,
    )
    return app, store, tenants, cloud_root


def test_readyz_returns_200_with_security_headers_and_zero_users_dir_side_effects(tmp_path: Path) -> None:
    app, _store, _tenants, cloud_root = _make_cloud_app(tmp_path)
    users_dir = cloud_root / "users"
    assert not users_dir.exists()

    with TestClient(app) as client:
        resp = client.get("/readyz")
        assert resp.status_code == 200
        assert resp.json() == {
            "status": "ready",
            "mode": "cloud",
            "checks": {"authDb": "ok", "storage": "ok"},
        }
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("referrer-policy") == "no-referrer"
        assert resp.headers.get("x-frame-options") == "DENY"
        assert "default-src 'none'" in (resp.headers.get("content-security-policy") or "")

        # /readyz MUST NOT create files or subdirectories under users/
        assert not users_dir.exists()

        # /healthz remains unchanged
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"status": "ok", "mode": "cloud"}


def test_readyz_rejects_untrusted_host_header(tmp_path: Path) -> None:
    app, _store, _tenants, _cloud_root = _make_cloud_app(tmp_path)
    with TestClient(app) as client:
        resp = client.get("/readyz", headers={"Host": "evil.attacker.invalid"})
        assert resp.status_code == 403
        body = resp.json()
        assert body["error"]["code"] == "NET-002"
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.headers.get("x-content-type-options") == "nosniff"


def test_readyz_returns_503_when_draining(tmp_path: Path) -> None:
    app, _store, _tenants, _cloud_root = _make_cloud_app(tmp_path)
    with TestClient(app) as client:
        assert app.state.draining is False
        assert client.get("/readyz").status_code == 200

        app.state.begin_drain()
        assert app.state.draining is True
        resp = client.get("/readyz")
        assert resp.status_code == 503
        assert resp.json() == {"status": "draining", "mode": "cloud"}
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.headers.get("x-frame-options") == "DENY"


def test_readyz_returns_503_when_bounded_reads_closed(tmp_path: Path) -> None:
    app, _store, _tenants, _cloud_root = _make_cloud_app(tmp_path)
    with TestClient(app) as client:
        app.state.bounded_reads.close()
        resp = client.get("/readyz")
        assert resp.status_code == 503
        assert resp.json() == {
            "status": "not_ready",
            "mode": "cloud",
            "checks": {"executor": "closed"},
        }
        assert resp.headers.get("cache-control") == "no-store"


def test_readyz_returns_503_on_auth_db_failure_without_leaking_paths_or_tracebacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, store, _tenants, cloud_root = _make_cloud_app(tmp_path)

    def broken_connect(*, write: bool = False, busy_timeout_ms: int | None = None):
        raise sqlite3.OperationalError(f"disk I/O error at {cloud_root / 'auth.db'}")

    monkeypatch.setattr(store, "_connect", broken_connect)
    with TestClient(app) as client:
        resp = client.get("/readyz")
        assert resp.status_code == 503
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.json() == {
            "status": "not_ready",
            "mode": "cloud",
            "checks": {"authDb": "error", "storage": "ok"},
        }
        raw = resp.text
        assert str(cloud_root) not in raw
        assert "disk I/O error" not in raw
        assert "Traceback" not in raw


def test_readyz_returns_503_on_corrupt_or_missing_auth_db(tmp_path: Path) -> None:
    app, store, _tenants, _cloud_root = _make_cloud_app(tmp_path)
    with TestClient(app) as client:
        # Corrupt auth.db
        store.path.write_bytes(b"corrupted-not-a-sqlite-header")
        resp = client.get("/readyz")
        assert resp.status_code == 503
        assert resp.json() == {
            "status": "not_ready",
            "mode": "cloud",
            "checks": {"authDb": "error", "storage": "ok"},
        }

        # Missing auth.db must return 503 and NOT recreate an empty file
        store.path.unlink()
        resp_missing = client.get("/readyz")
        assert resp_missing.status_code == 503
        assert resp_missing.json() == {
            "status": "not_ready",
            "mode": "cloud",
            "checks": {"authDb": "error", "storage": "ok"},
        }
        assert not store.path.exists()


def test_readyz_returns_503_on_missing_or_unwritable_storage_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _store, tenants, _cloud_root = _make_cloud_app(tmp_path)
    with TestClient(app) as client:
        # Unwritable root via os.access
        real_access = os.access
        monkeypatch.setattr(
            cloud_app_mod.os,
            "access",
            lambda p, mode: False if Path(p) == tenants.root else real_access(p, mode),
        )
        resp = client.get("/readyz")
        assert resp.status_code == 503
        assert resp.json() == {
            "status": "not_ready",
            "mode": "cloud",
            "checks": {"authDb": "ok", "storage": "error"},
        }
        assert str(tenants.root) not in resp.text

        # Missing directory
        monkeypatch.setattr(cloud_app_mod.os, "access", real_access)
        tenants.root = tmp_path / "does-not-exist-storage-root"
        resp_missing = client.get("/readyz")
        assert resp_missing.status_code == 503
        assert resp_missing.json() == {
            "status": "not_ready",
            "mode": "cloud",
            "checks": {"authDb": "ok", "storage": "error"},
        }
        assert "does-not-exist-storage-root" not in resp_missing.text


def test_cloud_lifespan_drains_in_flight_request_and_checkpoints_auth_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, store, _tenants, _cloud_root = _make_cloud_app(tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()

    @app.get("/api/test-slow-read")
    async def _slow_route():
        entered.set()
        await release.wait()
        return {"ok": True}

    # Add an allowlisted public route bypass for the test via an authenticated session
    _, code = store.start_registration("drain@example.com", "strong-drain-password-123")
    assert code is not None
    verified = store.verify_registration("drain@example.com", code, computer_name="Drain-PC")
    token = verified["sessionToken"]

    wal_pragmas: list[str] = []
    real_connect = sqlite3.connect

    class _RecordingConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        @property
        def row_factory(self):
            return self._inner.row_factory

        @row_factory.setter
        def row_factory(self, value) -> None:
            self._inner.row_factory = value

        @property
        def in_transaction(self) -> bool:
            return self._inner.in_transaction

        def execute(self, sql: str, *args, **kwargs):
            wal_pragmas.append(sql)
            return self._inner.execute(sql, *args, **kwargs)

        def close(self) -> None:
            self._inner.close()

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    def spy_connect(database, *args, **kwargs):
        return _RecordingConn(real_connect(database, *args, **kwargs))

    monkeypatch.setenv("BURNRATE_SHUTDOWN_DRAIN_SECONDS", "5.0")

    async def exercise() -> None:
        lifespan_cm = app.router.lifespan_context(app)
        await lifespan_cm.__aenter__()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            slow_task = asyncio.create_task(
                client.get(
                    "/api/test-slow-read",
                    headers={"Authorization": f"Bearer {token}"},
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            assert not app.state._idle_event.is_set()

            # Begin lifespan teardown while the slow request is active
            monkeypatch.setattr(cloud_app_mod.sqlite3, "connect", spy_connect)
            shutdown_task = asyncio.create_task(lifespan_cm.__aexit__(None, None, None))
            await asyncio.sleep(0.05)

            # App is draining, /readyz immediately reports 503 draining without deadlocking drain,
            # and bounded_reads is NOT closed yet because the in-flight request hasn't finished.
            assert app.state.draining is True
            assert not shutdown_task.done()
            assert app.state.bounded_reads._closed is False

            ready_during_drain = await client.get("/readyz")
            assert ready_during_drain.status_code == 503
            assert ready_during_drain.json() == {"status": "draining", "mode": "cloud"}
            assert ready_during_drain.headers.get("cache-control") == "no-store"

            # Release the in-flight request; shutdown should now finish cleanly.
            release.set()
            slow_resp = await asyncio.wait_for(slow_task, timeout=2.0)
            assert slow_resp.status_code == 200
            assert slow_resp.json() == {"ok": True}

            await asyncio.wait_for(shutdown_task, timeout=2.0)
            assert app.state._idle_event.is_set()
            assert app.state.bounded_reads._closed is True

    asyncio.run(exercise())
    assert any("PRAGMA wal_checkpoint(PASSIVE)" in stmt for stmt in wal_pragmas)


def test_cloud_lifespan_drain_respects_timeout_and_swallows_checkpoint_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, store, _tenants, _cloud_root = _make_cloud_app(tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()

    @app.get("/api/test-stuck-request")
    async def _stuck_route():
        entered.set()
        await release.wait()
        return {"ok": True}

    _, code = store.start_registration("timeout@example.com", "strong-timeout-pass-123")
    assert code is not None
    verified = store.verify_registration("timeout@example.com", code, computer_name="Timeout-PC")
    token = verified["sessionToken"]

    monkeypatch.setenv("BURNRATE_SHUTDOWN_DRAIN_SECONDS", "0.15")

    async def exercise() -> None:
        lifespan_cm = app.router.lifespan_context(app)
        await lifespan_cm.__aenter__()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            stuck_task = asyncio.create_task(
                client.get(
                    "/api/test-stuck-request",
                    headers={"Authorization": f"Bearer {token}"},
                )
            )
            try:
                await asyncio.wait_for(entered.wait(), timeout=2.0)
                monkeypatch.setattr(
                    cloud_app_mod.sqlite3,
                    "connect",
                    lambda *_a, **_kw: (_ for _ in ()).throw(
                        sqlite3.OperationalError("simulated checkpoint error")
                    ),
                )
                started = time.monotonic()
                await asyncio.wait_for(lifespan_cm.__aexit__(None, None, None), timeout=2.0)
                elapsed = time.monotonic() - started
                assert elapsed >= 0.1
                assert elapsed < 1.5
                assert app.state.draining is True
                assert app.state.bounded_reads._closed is True
            finally:
                release.set()
                await asyncio.wait_for(stuck_task, timeout=2.0)

    asyncio.run(exercise())


def test_local_api_bounded_scheduler_shutdown_preserves_order_and_falls_back_on_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BURNRATE_CLOUD_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.setenv("BURNRATE_SCHEDULER_SHUTDOWN_SECONDS", "0.15")

    calls: list[str] = []
    block_wait_true = threading.Event()

    class HangingScheduler:
        def __init__(self) -> None:
            self.collector_worker = None

        def start(self) -> None:
            pass

        def shutdown(self, wait: bool = True) -> None:
            if wait:
                calls.append("worker:wait_true")
                block_wait_true.wait(timeout=5.0)
            else:
                calls.append("worker:wait_false")

    scheduler = HangingScheduler()
    monkeypatch.setattr(api, "create_scheduler", lambda *_args, **_kwargs: scheduler)
    original_close = api.BoundedReadExecutor.close

    def tracked_close(self):
        calls.append("reads")
        original_close(self)

    monkeypatch.setattr(api.BoundedReadExecutor, "close", tracked_close)

    settings = _settings(tmp_path, "local_hang.db")
    initialize(settings.database_path)
    app = api.create_app(settings, enable_scheduler=True)
    app.state._resource_stack.callback(lambda: calls.append("resources"))

    try:
        started = time.monotonic()
        with TestClient(app) as client:
            assert client.get("/healthz").json() == {"status": "ok"}
            assert client.get("/readyz").status_code == 404
        elapsed = time.monotonic() - started
    finally:
        block_wait_true.set()

    assert elapsed < 1.5
    assert calls == ["worker:wait_true", "worker:wait_false", "reads", "resources"]


def test_local_api_real_collection_scheduler_hang_fallback_still_tears_down_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BURNRATE_CLOUD_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.setenv("BURNRATE_SCHEDULER_SHUTDOWN_SECONDS", "0.15")

    job_entered = threading.Event()
    job_release = threading.Event()
    order: list[str] = []

    class Worker:
        def stop(self) -> None:
            if "worker" not in order:
                order.append("worker")

    scheduler = CollectionScheduler(worker=Worker())

    def slow_job() -> None:
        job_entered.set()
        job_release.wait(timeout=5.0)

    monkeypatch.setattr(api, "create_scheduler", lambda *_args, **_kwargs: scheduler)
    original_close = api.BoundedReadExecutor.close

    def tracked_close(self):
        order.append("reads")
        original_close(self)

    monkeypatch.setattr(api.BoundedReadExecutor, "close", tracked_close)

    settings = _settings(tmp_path, "local_real_hang.db")
    initialize(settings.database_path)
    app = api.create_app(settings, enable_scheduler=True)
    app.state._resource_stack.callback(lambda: order.append("resources"))

    try:
        with TestClient(app):
            scheduler.add_job(slow_job, id="hanging-test-job")
            assert job_entered.wait(timeout=2.0)
            started = time.monotonic()
        elapsed = time.monotonic() - started
    finally:
        job_release.set()

    assert elapsed < 1.5
    assert scheduler.collection_stopping.is_set()
    assert order == ["worker", "reads", "resources"]


def test_cli_and_service_pass_timeout_graceful_shutdown_25(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict = {}

    def fake_run(*args, **kwargs):
        captured["args"] = args
        captured.update(kwargs)

    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_TRUSTED_PROXIES", raising=False)
    monkeypatch.setattr("uvicorn.run", fake_run)

    assert cli._cmd_serve("127.0.0.1", 17331) == 0
    assert captured["timeout_graceful_shutdown"] == 25

    captured.clear()
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(service, "acquire_mutex", lambda _name=None: None)
    monkeypatch.setattr(service, "release_mutex", lambda _mutex: None)
    monkeypatch.setattr(service, "configure_logging", lambda: tmp_path / "logs" / "dashboard.log")
    assert service.serve(host="127.0.0.1", port=17331) == 0
    assert captured["timeout_graceful_shutdown"] == 25


def test_cloud_compose_and_caddyfile_configure_readyz_and_graceful_shutdown() -> None:
    compose_raw = (DEPLOY_CLOUD / "compose.yaml").read_text(encoding="utf-8")
    compose = yaml.safe_load(compose_raw)
    caddy = (DEPLOY_CLOUD / "Caddyfile").read_text(encoding="utf-8")

    hub = compose["services"]["cloud-hub"]
    assert hub["stop_grace_period"] == "45s"
    cmd = [str(item) for item in hub["command"]]
    assert "spend_app.cloud.serve" in cmd
    idx = cmd.index("--timeout-graceful-shutdown")
    assert cmd[idx + 1] == "20"

    assert 'BURNRATE_CLOUD_SERVER: "1"' in compose_raw
    assert 'BURNRATE_CENTRAL_SERVER: "0"' in compose_raw
    assert "cloud_data:/data\n" in compose_raw
    assert "pids_limit:" in compose_raw
    assert "mem_limit:" in compose_raw
    assert "/tmp" in compose_raw
    assert "ports:" not in compose_raw.split("caddy:")[0]

    hc_test = " ".join(hub["healthcheck"]["test"])
    assert "http://127.0.0.1:8788/readyz" in hc_test
    assert "/healthz" not in hc_test

    assert compose["services"]["caddy"]["depends_on"]["cloud-hub"]["condition"] == "service_healthy"
    assert compose["services"]["litestream"]["depends_on"]["cloud-hub"]["condition"] == "service_healthy"

    assert "reverse_proxy cloud-hub:8788" in caddy
    assert "health_uri /readyz" in caddy
    assert "health_interval 3s" in caddy
    assert "health_timeout 2s" in caddy
    assert "Host {$BURNRATE_CLOUD_DOMAIN}" in caddy


def test_head_readyz_and_head_healthz_return_200_and_503_when_draining(tmp_path: Path) -> None:
    app, _store, _tenants, _cloud_root = _make_cloud_app(tmp_path)
    with TestClient(app) as client:
        h_health = client.head("/healthz")
        assert h_health.status_code == 200
        assert h_health.headers.get("x-content-type-options") == "nosniff"

        h_ready = client.head("/readyz")
        assert h_ready.status_code == 200
        assert h_ready.headers.get("cache-control") == "no-store"
        assert h_ready.headers.get("x-frame-options") == "DENY"

        app.state.begin_drain()
        h_ready_draining = client.head("/readyz")
        assert h_ready_draining.status_code == 503
        assert h_ready_draining.headers.get("cache-control") == "no-store"

        # Liveness probe stays 200 during drain
        assert client.head("/healthz").status_code == 200


def test_readyz_passes_short_busy_timeout_to_auth_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, store, _tenants, _cloud_root = _make_cloud_app(tmp_path)

    # Directly verify busy_timeout PRAGMA honors optional busy_timeout_ms
    with store._connect(write=False, busy_timeout_ms=1500) as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1500
    with store._connect(write=False) as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 15000

    seen_timeouts: list[int | None] = []
    real_connect = store._connect

    def spy_connect(*, write: bool = False, busy_timeout_ms: int | None = None):
        seen_timeouts.append(busy_timeout_ms)
        return real_connect(write=write, busy_timeout_ms=busy_timeout_ms)

    monkeypatch.setattr(store, "_connect", spy_connect)
    with TestClient(app) as client:
        resp = client.get("/readyz")
        assert resp.status_code == 200
    assert seen_timeouts == [1500]


def test_cloud_draining_rejects_new_non_probe_requests_while_allowing_in_flight_to_finish(
    tmp_path: Path,
) -> None:
    app, store, _tenants, _cloud_root = _make_cloud_app(tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()

    @app.get("/api/test-inflight-drain")
    async def _inflight():
        entered.set()
        await release.wait()
        return {"ok": True}

    _, code = store.start_registration("inflight@example.com", "strong-inflight-pass-123")
    assert code is not None
    token = store.verify_registration("inflight@example.com", code, computer_name="Box")["sessionToken"]

    async def exercise() -> None:
        lifespan_cm = app.router.lifespan_context(app)
        await lifespan_cm.__aenter__()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            in_flight_task = asyncio.create_task(
                client.get("/api/test-inflight-drain", headers={"Authorization": f"Bearer {token}"})
            )
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            assert not app.state._idle_event.is_set()

            app.state.begin_drain()

            # New non-probe requests are rejected immediately with 503 + Retry-After: 5
            r_info = await client.get("/api/hub/info")
            assert r_info.status_code == 503
            assert r_info.json() == {"status": "draining", "mode": "cloud"}
            assert r_info.headers.get("retry-after") == "5"
            assert r_info.headers.get("cache-control") == "no-store"
            assert r_info.headers.get("x-frame-options") == "DENY"

            r_api = await client.get(
                "/api/test-inflight-drain",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r_api.status_code == 503
            assert r_api.headers.get("retry-after") == "5"

            # Probes still operate as expected
            assert (await client.get("/healthz")).status_code == 200
            assert (await client.get("/readyz")).status_code == 503

            # Already-admitted in-flight request finishes cleanly and sets _idle_event
            release.set()
            done = await asyncio.wait_for(in_flight_task, timeout=2.0)
            assert done.status_code == 200
            assert done.json() == {"ok": True}
            assert app.state._idle_event.is_set()

        await asyncio.wait_for(lifespan_cm.__aexit__(None, None, None), timeout=2.0)

    asyncio.run(exercise())


def test_cloud_lifespan_bounds_stuck_bounded_reads_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _store, _tenants, _cloud_root = _make_cloud_app(tmp_path)
    monkeypatch.setenv("BURNRATE_SHUTDOWN_DRAIN_SECONDS", "0.1")

    entered = threading.Event()
    release = threading.Event()
    checkpoint_called = False
    real_connect = sqlite3.connect

    def spy_connect(database, *args, **kwargs):
        nonlocal checkpoint_called
        checkpoint_called = True
        return real_connect(database, *args, **kwargs)

    def stuck_read() -> None:
        entered.set()
        release.wait(timeout=10.0)

    async def exercise() -> None:
        lifespan_cm = app.router.lifespan_context(app)
        await lifespan_cm.__aenter__()
        read_task = asyncio.create_task(app.state.bounded_reads.run(stuck_read))
        await asyncio.to_thread(entered.wait, 2.0)
        monkeypatch.setattr(cloud_app_mod.sqlite3, "connect", spy_connect)
        started = time.monotonic()
        try:
            await asyncio.wait_for(lifespan_cm.__aexit__(None, None, None), timeout=2.0)
            elapsed = time.monotonic() - started
            assert elapsed < 1.5
            assert app.state.bounded_reads._closed is True
        finally:
            release.set()
            try:
                await asyncio.wait_for(read_task, timeout=2.0)
            except Exception:
                pass

    asyncio.run(exercise())
    assert checkpoint_called is True


def test_draining_server_handle_exit_triggers_begin_drain_before_should_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import signal

    import uvicorn
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    from spend_app.cloud import serve as cloud_serve

    # Validate BURNRATE_PRE_DRAIN_SECONDS parsing, clamping, and non-finite fallback
    for bad in ("inf", "-inf", "nan", "NaN", "bogus"):
        monkeypatch.setenv("BURNRATE_PRE_DRAIN_SECONDS", bad)
        assert cloud_serve.pre_drain_seconds() == cloud_serve.PRE_DRAIN_DEFAULT_SECONDS
    monkeypatch.setenv("BURNRATE_PRE_DRAIN_SECONDS", "-5")
    assert cloud_serve.pre_drain_seconds() == 0.0
    monkeypatch.setenv("BURNRATE_PRE_DRAIN_SECONDS", "999")
    assert cloud_serve.pre_drain_seconds() == cloud_serve.PRE_DRAIN_MAX_SECONDS
    monkeypatch.delenv("BURNRATE_PRE_DRAIN_SECONDS", raising=False)

    app, _store, _tenants, _cloud_root = _make_cloud_app(tmp_path)
    events: list[str] = []
    real_begin = app.state.begin_drain

    def tracked_begin() -> None:
        events.append("begin_drain")
        real_begin()

    app.state.begin_drain = tracked_begin

    config = uvicorn.Config(app, host="127.0.0.1", port=0, timeout_graceful_shutdown=20)
    # Simulate Uvicorn proxy header middleware wrapping loaded_app
    config.loaded_app = ProxyHeadersMiddleware(app, trusted_hosts="*")
    server = cloud_serve.DrainingServer(config, pre_drain_seconds=0.12)

    assert app.state.draining is False
    assert server.should_exit is False

    server.handle_exit(signal.SIGTERM, None)
    # Immediately flips /readyz to draining BEFORE setting should_exit
    assert events == ["begin_drain"]
    assert app.state.draining is True
    assert server.should_exit is False

    deadline = time.monotonic() + 1.5
    while not server.should_exit and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.should_exit is True

    # Second signal during pre-drain immediately aborts the delay and sets should_exit
    app2, _, _, _ = _make_cloud_app(tmp_path / "second")
    server2 = cloud_serve.DrainingServer(
        uvicorn.Config(app2, host="127.0.0.1", port=0),
        pre_drain_seconds=10.0,
    )
    server2.handle_exit(signal.SIGTERM, None)
    assert app2.state.draining is True
    assert server2.should_exit is False
    server2.handle_exit(signal.SIGTERM, None)
    assert server2.should_exit is True


def test_non_finite_shutdown_timeouts_fall_back_to_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for raw in ("inf", "-inf", "+inf", "nan", "NaN", "not-a-float"):
        monkeypatch.setenv("BURNRATE_SHUTDOWN_DRAIN_SECONDS", raw)
        assert cloud_app_mod._drain_timeout_seconds() == cloud_app_mod.DRAIN_TIMEOUT_SECONDS
        monkeypatch.setenv("BURNRATE_SCHEDULER_SHUTDOWN_SECONDS", raw)
        assert api._scheduler_shutdown_timeout_seconds() == api.SCHEDULER_SHUTDOWN_TIMEOUT_SECONDS


def test_collection_scheduler_bounded_shutdown_hung_job_is_idempotent_and_skips_racing_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import spend_app.db as db_mod

    db_path = tmp_path / "sched_hung.db"
    initialize(db_path)

    checkpoints: list[Path] = []
    worker_stops: list[int] = []

    def spy_checkpoint(path, **_kwargs):
        checkpoints.append(Path(path))

    monkeypatch.setattr(db_mod, "maintenance_checkpoint_and_optimize", spy_checkpoint)

    class Worker:
        def stop(self) -> None:
            worker_stops.append(1)

    entered = threading.Event()
    release = threading.Event()

    def hung_job() -> None:
        entered.set()
        release.wait(timeout=10.0)

    scheduler = CollectionScheduler(worker=Worker(), database_path=db_path)
    scheduler.start()
    try:
        scheduler.add_job(hung_job, id="hung-shutdown-test")
        assert entered.wait(timeout=2.0)

        started = time.monotonic()
        scheduler.shutdown(wait=True, timeout=0.05)
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        assert scheduler.collection_stopping.is_set()
        assert len(worker_stops) == 1
        # Must NOT checkpoint while hung job may still be writing to SQLite
        assert checkpoints == []

        # Second call is strictly idempotent: no SchedulerNotRunningError, no second stop/checkpoint
        scheduler.shutdown(wait=False)
        assert len(worker_stops) == 1
        assert checkpoints == []
    finally:
        release.set()

    # Idle scheduler runs checkpoint exactly once and ignores duplicate shutdown calls
    idle_stops: list[int] = []

    class IdleWorker:
        def stop(self) -> None:
            idle_stops.append(1)

    idle_sched = CollectionScheduler(worker=IdleWorker(), database_path=db_path)
    idle_sched.start()
    idle_sched.shutdown(wait=True, timeout=1.0)
    idle_sched.shutdown(wait=True, timeout=1.0)
    assert len(idle_stops) == 1
    assert checkpoints == [db_path]


def test_pricing_engine_replace_with_is_atomic_under_concurrent_readers_and_rejects_empty(
    tmp_path: Path,
) -> None:
    from decimal import Decimal

    from spend_app import aggregate as agg_mod
    from spend_app.adapters.unchanged import pricing_digest
    from spend_app.pricing import Price, PricingEngine

    effective = datetime(2026, 1, 1, tzinfo=UTC)
    query_ts = datetime(2026, 6, 1, tzinfo=UTC)

    price_a = Price(
        model_key="atomic-model",
        input_per_mtok=Decimal("1.00"),
        cached_input_per_mtok=Decimal("0.10"),
        cache_write_per_mtok=Decimal("1.25"),
        cache_write_1h_per_mtok=None,
        output_per_mtok=Decimal("4.00"),
        long_context_threshold=None,
        long_input_multiplier=Decimal("1"),
        long_output_multiplier=Decimal("1"),
        effective_from=effective,
        effective_to=None,
        source_url="https://developers.openai.com/api/docs/pricing",
        aliases=("atomic-alias",),
        provider="openai",
        is_exact=True,
    )
    price_b = Price(
        model_key="atomic-model",
        input_per_mtok=Decimal("3.00"),
        cached_input_per_mtok=Decimal("0.30"),
        cache_write_per_mtok=Decimal("3.75"),
        cache_write_1h_per_mtok=None,
        output_per_mtok=Decimal("12.00"),
        long_context_threshold=None,
        long_input_multiplier=Decimal("1"),
        long_output_multiplier=Decimal("1"),
        effective_from=effective,
        effective_to=None,
        source_url="https://developers.openai.com/api/docs/pricing",
        aliases=("atomic-alias",),
        provider="openai",
        is_exact=True,
    )

    engine = PricingEngine([price_a])
    engine_a = PricingEngine([price_a])
    engine_b = PricingEngine([price_b])

    # Empty pricing replacement is rejected without touching live engine
    with pytest.raises(ValueError, match="empty"):
        engine.replace_with(PricingEngine([]))
    assert engine.resolve("atomic-model", query_ts) == price_a

    # Concurrent readers never observe torn state across 200 atomic swaps
    stop = threading.Event()
    errors: list[BaseException] = []

    def reader() -> None:
        try:
            while not stop.is_set():
                p1 = engine.resolve("atomic-model", query_ts)
                p2 = engine.resolve("atomic-alias", query_ts)
                if p1 not in (price_a, price_b) or p2 not in (price_a, price_b):
                    raise AssertionError(f"Unexpected torn price: {p1!r}, {p2!r}")
                cost = engine.compute(
                    model_key="atomic-alias",
                    occurred_at=query_ts,
                    input_tokens=1_000_000,
                    cached_input_tokens=0,
                    cache_write_tokens=0,
                    output_tokens=1_000_000,
                )
                if cost not in (Decimal("5.00"), Decimal("15.00")):
                    raise AssertionError(f"Torn computed cost: {cost}")
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=reader, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        for i in range(200):
            engine.replace_with(engine_b if i % 2 == 0 else engine_a)
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=2.0)
    assert errors == []

    # _enrich_one cache is keyed by pricing_digest so replace_with immediately invalidates it
    event = {
        "source": "codex_local",
        "tool_key": "codex",
        "model_key": "atomic-model",
        "occurred_at": "2026-06-01T12:00:00Z",
        "input_tokens": 1_000_000,
        "cached_input_tokens": 0,
        "cache_write_tokens": 0,
        "cache_write_1h_tokens": 0,
        "output_tokens": 1_000_000,
        "telemetry_complete": True,
        "cost_usd": None,
        "computed_cost_usd": None,
    }
    engine.replace_with(engine_a)
    enriched_a = agg_mod._enrich([event], engine)[0]
    assert enriched_a["computed_total"] == Decimal("5.00")

    engine.replace_with(engine_b)
    enriched_b = agg_mod._enrich([event], engine)[0]
    assert enriched_b["computed_total"] == Decimal("15.00")

    # aggregate_health_cached is keyed by pricing_digest, never raw PricingEngine identity
    health_db = tmp_path / "health_digest.db"
    initialize(health_db)
    agg_mod.reset_memo()
    engine.replace_with(engine_a)
    digest_a = pricing_digest(engine)
    agg_mod.aggregate_health_cached(database_path=health_db, now=query_ts, timezone="UTC", pricing=engine)
    engine.replace_with(engine_b)
    digest_b = pricing_digest(engine)
    assert digest_a != digest_b
    agg_mod.aggregate_health_cached(database_path=health_db, now=query_ts, timezone="UTC", pricing=engine)
    health_keys = [k for k in agg_mod._MEMO.get("health", {}) if k[0] == str(health_db)]
    assert {k[3] for k in health_keys} == {digest_a, digest_b}


def test_pricing_refresh_rejects_empty_dir_and_triggers_spoke_sync_when_repriced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    from datetime import timedelta

    from spend_app.db import UnpricedUsageEvent, connect, record_pricing_gap, upsert_unpriced_event
    from tests_spend.local_client_fixture import local_client

    monkeypatch.delenv("BURNRATE_CLOUD_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)

    pricing_dir = tmp_path / "pricing"
    shutil.copytree(ROOT / "pricing", pricing_dir)
    db_path = tmp_path / "pricing_refresh.db"
    initialize(db_path)

    occurred = (FIXED_NOW - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    ingested = FIXED_NOW.isoformat().replace("+00:00", "Z")
    with connect(db_path) as conn:
        upsert_unpriced_event(
            conn,
            UnpricedUsageEvent(
                source="codex_local",
                tool_key="codex",
                model_key="synthetic-refresh-sync-1",
                occurred_at=occurred,
                session_id="sess-refresh",
                project="proj-refresh",
                input_tokens=1_000_000,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=500_000,
                reasoning_tokens=None,
                unclassified_tokens=0,
                telemetry_complete=True,
                cost_usd=None,
                raw_id="evt-refresh-sync-1",
                ingested_at=ingested,
            ),
        )
        record_pricing_gap(
            conn,
            model_key="synthetic-refresh-sync-1",
            source="codex_local",
            occurred_at=occurred,
            raw_id="evt-refresh-sync-1",
        )

    settings = Settings(
        database_path=db_path,
        pricing_path=pricing_dir,
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40_000,
    )
    app = api.create_app(settings, enable_scheduler=False, now=FIXED_NOW)
    authed = local_client(app, db_path)

    # 1. Empty pricing dir must return 500 without wiping live pricing
    backup_dir = tmp_path / "pricing_backup"
    shutil.move(str(pricing_dir), str(backup_dir))
    pricing_dir.mkdir()
    try:
        empty_resp = authed.post(
            "/api/spend/pricing/refresh",
            headers={"X-BURNRATE-Request": "1"},
        )
        assert empty_resp.status_code == 500
        assert empty_resp.json() == {
            "ok": False,
            "error": "Pricing rate cards could not be loaded.",
        }
        # Live pricing is still intact and serves summaries without error
        summary_after_failed = authed.get("/api/spend/summary?window=1d")
        assert summary_after_failed.status_code == 200
    finally:
        shutil.rmtree(pricing_dir)
        shutil.move(str(backup_dir), str(pricing_dir))

    # 2. Adding a new card reprices the row and runs spoke sync BEFORE expire_hub_proxy_cache
    (pricing_dir / "zzz_refresh_sync.yaml").write_text(
        "\n".join(
            [
                "provider: openai",
                "exactness: exact",
                "prices:",
                "  - model_key: synthetic-refresh-sync-1",
                "    input_per_mtok: 2.00",
                "    cached_input_per_mtok: 0.50",
                "    cache_write_per_mtok: 2.00",
                "    output_per_mtok: 8.00",
                "    effective_from: 2026-01-01T00:00:00Z",
                "    source_url: https://developers.openai.com/api/docs/pricing",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    order: list[str] = []
    import spend_app.setup_wizard as setup_wizard_mod
    import spend_app.sync as sync_mod

    real_expire = sync_mod.expire_hub_proxy_cache

    def spy_sync(s, p):
        order.append("spoke_sync")
        assert s is settings
        assert p.resolve("synthetic-refresh-sync-1", FIXED_NOW) is not None
        return {"ok": True}

    def spy_expire():
        order.append("expire_cache")
        real_expire()

    monkeypatch.setattr(setup_wizard_mod, "maybe_run_configured_spoke_sync", spy_sync)
    monkeypatch.setattr(sync_mod, "expire_hub_proxy_cache", spy_expire)

    resp = authed.post(
        "/api/spend/pricing/refresh",
        headers={"X-BURNRATE-Request": "1"},
    )
    assert resp.status_code == 200
    assert resp.json()["repriced"] == 1
    assert order == ["spoke_sync", "expire_cache"]

    # 3. Subsequent refresh with repriced == 0 does NOT call spoke_sync
    order.clear()
    resp2 = authed.post(
        "/api/spend/pricing/refresh",
        headers={"X-BURNRATE-Request": "1"},
    )
    assert resp2.status_code == 200
    assert resp2.json()["repriced"] == 0
    assert order == ["expire_cache"]


# ---------------------------------------------------------------------------
# Round 2 regression tests: report snapshot pinning, CollectorWorker reload,
# CloudAuthStore ?mode=ro & empty /readyz, and scheduler admission/wait races
# ---------------------------------------------------------------------------


def test_report_entrypoints_pin_pricing_snapshot_under_concurrent_replace_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from decimal import Decimal

    from spend_app import aggregate as agg_mod
    from spend_app import hud_data, native_usage, plans_value_store
    from spend_app.db import UsageEvent, connect, upsert_usage_event
    from spend_app.pricing import Price, PricingEngine

    effective = datetime(2026, 1, 1, tzinfo=UTC)
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

    def _make_price(in_rate: str, out_rate: str) -> Price:
        return Price(
            model_key="pin-model",
            input_per_mtok=Decimal(in_rate),
            cached_input_per_mtok=Decimal("0.00"),
            cache_write_per_mtok=Decimal("0.00"),
            cache_write_1h_per_mtok=None,
            output_per_mtok=Decimal(out_rate),
            long_context_threshold=None,
            long_input_multiplier=Decimal("1"),
            long_output_multiplier=Decimal("1"),
            effective_from=effective,
            effective_to=None,
            source_url="https://developers.openai.com/api/docs/pricing",
            aliases=(),
            provider="openai",
            is_exact=True,
        )

    engine_a = PricingEngine([_make_price("2.00", "4.00")])  # 1M in + 1M out = $6.00
    engine_b = PricingEngine([_make_price("20.00", "40.00")])  # 1M in + 1M out = $60.00
    live = PricingEngine([_make_price("2.00", "4.00")])

    db_path = tmp_path / "pin_snapshot.db"
    initialize(db_path)
    with connect(db_path) as conn:
        upsert_usage_event(
            conn,
            UsageEvent(
                source="codex_local",
                tool_key="codex",
                model_key="pin-model",
                occurred_at="2026-06-01T11:00:00Z",
                session_id="pin-sess",
                project="pin-proj",
                input_tokens=1_000_000,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=1_000_000,
                reasoning_tokens=0,
                cost_usd=None,
                computed_cost_usd=6.0,
                raw_id="pin-evt-1",
                ingested_at="2026-06-01T11:01:00Z",
                is_exact=True,
            ),
        )
    settings = _settings(tmp_path, "pin_snapshot.db")

    # 1. native_usage.usage_report: swap live engine right after digest/before compute
    live.replace_with(engine_a)
    agg_mod.reset_memo()
    real_nu_rows = native_usage._rows

    def swap_during_nu_rows(*args, **kwargs):
        live.replace_with(engine_b)
        return real_nu_rows(*args, **kwargs)

    monkeypatch.setattr(native_usage, "_rows", swap_during_nu_rows)
    nu_a = native_usage.usage_report(settings, live, now=now, period="today")
    assert nu_a["total"]["valueUsd"] == pytest.approx(6.0)
    monkeypatch.undo()
    nu_b = native_usage.usage_report(settings, live, now=now, period="today")
    assert nu_b["total"]["valueUsd"] == pytest.approx(60.0)

    # 2. plans_value_store.fetch_plans_value_report: swap live engine before _assemble_report
    live.replace_with(engine_a)
    plans_value_store.clear_plans_value_cache()
    real_assemble = plans_value_store._assemble_report
    observed_in_assemble: list[Decimal] = []

    def swap_during_assemble(*args, **kwargs):
        live.replace_with(engine_b)
        pinned = kwargs["pricing"]
        observed_in_assemble.append(pinned.resolve("pin-model", now).input_per_mtok)
        return real_assemble(*args, **kwargs)

    monkeypatch.setattr(plans_value_store, "_assemble_report", swap_during_assemble)
    plans_value_store.get_plans_value(db_path, settings, live, "this_month", as_of=now)
    assert observed_in_assemble == [Decimal("2.00")]
    monkeypatch.undo()

    # 3. aggregate_nav: swap between _tracked_value and _seven_day_pace
    live.replace_with(engine_a)
    agg_mod.reset_memo()
    real_seven_day = agg_mod._seven_day_pace
    nav_seen_rates: list[Decimal] = []

    def swap_in_seven_day(connection, p_arg, *args, **kwargs):
        live.replace_with(engine_b)
        nav_seen_rates.append(p_arg.resolve("pin-model", now).input_per_mtok)
        return real_seven_day(connection, p_arg, *args, **kwargs)

    monkeypatch.setattr(agg_mod, "_seven_day_pace", swap_in_seven_day)
    nav = agg_mod.aggregate_nav(database_path=db_path, pricing=live, timezone="UTC", now=now)
    assert nav["todayUsd"] == pytest.approx(6.0)
    assert nav_seen_rates == [Decimal("2.00")]
    monkeypatch.undo()

    # 4. aggregate_entity: swap mid-call right after _load_usage_events
    live.replace_with(engine_a)
    agg_mod.reset_memo()
    real_load = agg_mod._load_usage_events

    def swap_in_load(*args, **kwargs):
        live.replace_with(engine_b)
        return real_load(*args, **kwargs)

    monkeypatch.setattr(agg_mod, "_load_usage_events", swap_in_load)
    ent = agg_mod.aggregate_entity(
        database_path=db_path,
        pricing=live,
        kind="tool",
        key="codex",
        window_key="1d",
        timezone="UTC",
        cache_threshold=0.75,
        now=now,
    )
    assert ent["value"] == pytest.approx(6.0)
    monkeypatch.undo()

    # 5. Replace the live engine while the HUD and share card are folding rows.
    # Check the optimized path as well as the original reconciled fallback.
    for name, entry in [("_hud_slice", hud_data.recorded_usage), ("_usage_slices", hud_data.week_card)]:
        with monkeypatch.context() as m:
            live.replace_with(engine_a)
            agg_mod.reset_memo()
            module = hud_data if name == "_hud_slice" else agg_mod
            original = getattr(module, name)
            seen = []

            def replace_live(connection, p_arg, *args, seen=seen, original=original, **kwargs):
                live.replace_with(engine_b)
                seen.append(p_arg.resolve("pin-model", now).input_per_mtok)
                return original(connection, p_arg, *args, **kwargs)

            m.setattr(module, name, replace_live)
            result = entry(settings, live, now=now)
            assert seen and set(seen) == {Decimal("2.00")}
            if name == "_hud_slice":
                assert result["navigation"]["todayUsd"] == pytest.approx(6.0)
                assert result["repos"]["totalUsd"] == pytest.approx(6.0)
            else:
                assert result["usd"] == pytest.approx(6.0)
                assert result["tools"][0]["usd"] == pytest.approx(6.0)

    # Exercise the original usage_projection branch when slices are unavailable.
    monkeypatch.setattr(agg_mod, "_cached_slices", lambda *a, **kw: None)
    live.replace_with(engine_a)
    agg_mod.reset_memo()
    real_proj = agg_mod.usage_projection
    hud_seen_rates: list[Decimal] = []

    def swap_in_proj(connection, p_arg, *args, **kwargs):
        live.replace_with(engine_b)
        hud_seen_rates.append(p_arg.resolve("pin-model", now).input_per_mtok)
        return real_proj(connection, p_arg, *args, **kwargs)

    monkeypatch.setattr(agg_mod, "usage_projection", swap_in_proj)
    rec = hud_data.recorded_usage(settings, live, now=now)
    assert rec["navigation"]["todayUsd"] == pytest.approx(6.0)
    assert hud_seen_rates == [Decimal("2.00")]

    live.replace_with(engine_a)
    agg_mod.reset_memo()
    hud_seen_rates.clear()
    card = hud_data.week_card(settings, live, now=now)
    assert card["usd"] == pytest.approx(6.0)
    assert hud_seen_rates == [Decimal("2.00")]


def test_collector_worker_reload_pricing_updates_worker_and_falls_back_to_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    from datetime import timedelta

    from spend_app.collector import CollectorWorker
    from spend_app.db import UnpricedUsageEvent, connect, record_pricing_gap, upsert_unpriced_event
    from spend_app.pricing import PricingEngine
    from tests_spend.local_client_fixture import local_client

    monkeypatch.delenv("BURNRATE_CLOUD_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)

    pricing_dir = tmp_path / "pricing"
    shutil.copytree(ROOT / "pricing", pricing_dir)
    db_path = tmp_path / "worker_reload.db"
    initialize(db_path)

    occurred = (FIXED_NOW - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    ingested = FIXED_NOW.isoformat().replace("+00:00", "Z")
    with connect(db_path) as conn:
        upsert_unpriced_event(
            conn,
            UnpricedUsageEvent(
                source="codex_local",
                tool_key="codex",
                model_key="synthetic-worker-reload-1",
                occurred_at=occurred,
                session_id="sess-worker",
                project="proj-worker",
                input_tokens=1_000_000,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=500_000,
                reasoning_tokens=None,
                unclassified_tokens=0,
                telemetry_complete=True,
                cost_usd=None,
                raw_id="evt-worker-reload-1",
                ingested_at=ingested,
            ),
        )
        record_pricing_gap(
            conn,
            model_key="synthetic-worker-reload-1",
            source="codex_local",
            occurred_at=occurred,
            raw_id="evt-worker-reload-1",
        )

    settings = Settings(
        database_path=db_path,
        pricing_path=pricing_dir,
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40_000,
    )
    worker = CollectorWorker(settings)
    try:
        # Before spawning worker, reload_pricing succeeds cleanly without forcing spawn
        pre_res = worker.reload_pricing()
        assert pre_res["ok"] is True
        assert pre_res["workerActive"] is False

        # Start the worker process explicitly so it holds the OLD pricing table
        worker._ensure()
        initial_pid = worker._process.pid
        assert initial_pid is not None
        initial_count = len(PricingEngine.load(pricing_dir).prices)

        # Add a new pricing card for synthetic-worker-reload-1
        (pricing_dir / "zzz_worker_reload.yaml").write_text(
            "\n".join(
                [
                    "provider: openai",
                    "exactness: exact",
                    "prices:",
                    "  - model_key: synthetic-worker-reload-1",
                    "    input_per_mtok: 2.00",
                    "    cached_input_per_mtok: 0.50",
                    "    cache_write_per_mtok: 2.00",
                    "    output_per_mtok: 8.00",
                    "    effective_from: 2026-01-01T00:00:00Z",
                    "    source_url: https://developers.openai.com/api/docs/pricing",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # Call POST /api/spend/pricing/refresh with worker attached to app.state
        app = api.create_app(settings, enable_scheduler=False, now=FIXED_NOW)
        app.state.collector_worker = worker
        reload_replies: list[dict] = []
        real_reload = worker.reload_pricing

        def spy_reload(timeout: float = 15.0) -> dict:
            res = real_reload(timeout=timeout)
            reload_replies.append(res)
            return res

        monkeypatch.setattr(worker, "reload_pricing", spy_reload)
        authed = local_client(app, db_path)
        resp = authed.post(
            "/api/spend/pricing/refresh",
            headers={"X-BURNRATE-Request": "1"},
        )
        assert resp.status_code == 200
        assert resp.json()["repriced"] == 1
        assert len(reload_replies) == 1
        assert reload_replies[0]["ok"] is True
        assert reload_replies[0]["restarted"] is False
        assert reload_replies[0]["priceCount"] == initial_count + 1
        # Same worker process stayed alive (no restart needed on healthy IPC)
        assert worker._process is not None and worker._process.pid == initial_pid

        # Promoted row remains in usage_events (not demoted back to unpriced_usage_events)
        with connect(db_path) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM usage_events WHERE raw_id='evt-worker-reload-1'"
            ).fetchone()[0] == 1
            assert conn.execute(
                "SELECT COUNT(*) FROM unpriced_usage_events WHERE raw_id='evt-worker-reload-1'"
            ).fetchone()[0] == 0

        # Fallback restart: if IPC fails/times out, reload_pricing restarts the worker cleanly
        monkeypatch.setattr(
            worker,
            "_exchange_locked",
            lambda *_a, **_k: (_ for _ in ()).throw(TimeoutError("simulated worker hang")),
        )
        restart_res = real_reload(timeout=1.0)
        assert restart_res["ok"] is True
        assert restart_res["restarted"] is True
        assert worker._process is not None and worker._process.is_alive()
        assert worker._process.pid != initial_pid
    finally:
        worker.stop()


def test_cloud_auth_store_readonly_mode_and_readyz_rejects_zero_table_auth_db(
    tmp_path: Path,
) -> None:
    app, store, _tenants, _cloud_root = _make_cloud_app(tmp_path)

    # 1. Read-only connection forbids writes and does NOT create a missing file
    with store._connect(write=False) as conn:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE forbidden_ro_write(id INT)")

    missing_store = CloudAuthStore(tmp_path / "missing_ro" / "auth.db")
    missing_store.path.unlink()
    assert not missing_store.path.exists()
    with pytest.raises(FileNotFoundError):
        with missing_store._connect(write=False):
            pass
    assert not missing_store.path.exists()

    # 2. An empty 0-table SQLite file (count(*) FROM sqlite_master == 0) fails /readyz with 503
    store.path.unlink()
    Path(f"{store.path}-wal").unlink(missing_ok=True)
    Path(f"{store.path}-shm").unlink(missing_ok=True)
    empty_conn = sqlite3.connect(store.path)
    empty_conn.close()
    assert store.path.is_file()

    with TestClient(app) as client:
        resp = client.get("/readyz")
        assert resp.status_code == 503
        assert resp.json() == {
            "status": "not_ready",
            "mode": "cloud",
            "checks": {"authDb": "error", "storage": "ok"},
        }


def test_collection_scheduler_blocks_admission_before_pause_and_second_caller_waits_for_shutdown_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import spend_app.db as db_mod

    db_path = tmp_path / "sched_race.db"
    initialize(db_path)

    # 1. Atomic stopping flag blocks _do_submit_job BEFORE pause()/shutdown() completes
    sched = CollectionScheduler(database_path=db_path)
    sched.collection_stopping.set()
    sched._executor.stop_accepting()

    class _DummyJob:
        id = "dummy"
        _jobstore_alias = "default"

    with pytest.raises(RuntimeError, match="refusing new job"):
        sched._executor._do_submit_job(_DummyJob(), [])
    assert sched._active_jobs == 0
    assert sched._idle_event.is_set()

    # 2. Concurrent second caller to shutdown(wait=True) waits until first caller finishes draining & checkpointing
    checkpoint_entered = threading.Event()
    checkpoint_release = threading.Event()
    checkpoint_finished = threading.Event()
    checkpoint_calls = 0

    def slow_checkpoint(path, **_kwargs):
        nonlocal checkpoint_calls
        checkpoint_calls += 1
        checkpoint_entered.set()
        assert checkpoint_release.wait(timeout=5.0)
        checkpoint_finished.set()

    monkeypatch.setattr(db_mod, "maintenance_checkpoint_and_optimize", slow_checkpoint)

    job_entered = threading.Event()
    job_release = threading.Event()

    def brief_job() -> None:
        job_entered.set()
        job_release.wait(timeout=5.0)

    sched2 = CollectionScheduler(database_path=db_path)
    sched2.start()
    sched2.add_job(brief_job, id="brief-drain-job")
    assert job_entered.wait(timeout=2.0)

    second_returned = threading.Event()
    second_saw_checkpoint_done: list[bool] = []

    def first_caller() -> None:
        sched2.shutdown(wait=True, timeout=2.0)

    def second_caller() -> None:
        assert checkpoint_entered.wait(timeout=2.0)
        sched2.shutdown(wait=True, timeout=2.0)
        second_saw_checkpoint_done.append(checkpoint_finished.is_set())
        second_returned.set()

    t1 = threading.Thread(target=first_caller, daemon=True)
    t2 = threading.Thread(target=second_caller, daemon=True)
    t1.start()
    t2.start()

    try:
        # Release the active job so shutdown proceeds to checkpoint
        job_release.set()
        assert checkpoint_entered.wait(timeout=2.0)
        # While checkpoint is still running, second caller must NOT return early
        time.sleep(0.08)
        assert not second_returned.is_set()
        checkpoint_release.set()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
    finally:
        job_release.set()
        checkpoint_release.set()

    assert not t1.is_alive()
    assert not t2.is_alive()
    assert second_returned.is_set()
    assert second_saw_checkpoint_done == [True]
    assert checkpoint_calls == 1


