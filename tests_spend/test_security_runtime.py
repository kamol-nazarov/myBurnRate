"""Synthetic regression checks: no live database, accounts, or provider calls."""

import asyncio
import contextvars
import threading
from importlib.metadata import version
from pathlib import Path

import httpx
import pytest
from spend_app.bounded_reads import BoundedReadExecutor, ReadCapacityExceeded


def test_cancelled_waiter_retains_capacity_until_worker_finishes():
    async def exercise():
        executor = BoundedReadExecutor()
        started, release = threading.Event(), threading.Event()

        def blocking():
            started.set()
            assert release.wait(5)

        waiter = asyncio.create_task(executor.run(blocking))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            with pytest.raises(ReadCapacityExceeded):
                await executor.run(lambda: None)
        finally:
            release.set()
            await asyncio.to_thread(executor.close)
        with pytest.raises(ReadCapacityExceeded):
            await executor.run(lambda: None)

    asyncio.run(exercise())


def test_context_and_exception_do_not_leak_between_reads(monkeypatch):
    async def exercise():
        executor = BoundedReadExecutor()
        value = contextvars.ContextVar("request", default="unset")
        try:
            value.set("first")
            assert await executor.run(value.get) == "first"
            value.set("second")
            assert await executor.run(value.get) == "second"
            with pytest.raises(ZeroDivisionError):
                await executor.run(lambda: 1 / 0)
            submit = executor._executor.submit
            with monkeypatch.context() as patch:

                def reject(*args, **kwargs):
                    raise RuntimeError("submission rejected")

                patch.setattr(executor._executor, "submit", reject)
                with pytest.raises(RuntimeError):
                    await executor.run(value.get)
            assert executor._executor.submit == submit
            assert await executor.run(lambda: 42) == 42
        finally:
            await asyncio.to_thread(executor.close)

    asyncio.run(exercise())


def test_second_read_waits_its_turn_and_then_runs():
    async def exercise():
        executor = BoundedReadExecutor(max_queued=2, max_wait=5)
        started, release = threading.Event(), threading.Event()
        order = []

        def first():
            started.set()
            assert release.wait(5)
            order.append("first")
            return 1

        def second():
            order.append("second")
            return 2

        try:
            one = asyncio.create_task(executor.run(first))
            assert await asyncio.to_thread(started.wait, 2)
            two = asyncio.create_task(executor.run(second))
            await asyncio.sleep(0.05)
            assert not two.done(), "the second read must wait, not be refused"
            release.set()
            assert await one == 1
            assert await two == 2
            assert order == ["first", "second"]
        finally:
            release.set()
            await asyncio.to_thread(executor.close)

    asyncio.run(exercise())


def test_waiting_reads_are_bounded_in_number_and_in_time():
    async def exercise():
        executor = BoundedReadExecutor(max_queued=1, max_wait=1)
        started, release = threading.Event(), threading.Event()
        ran = []

        def blocking():
            started.set()
            assert release.wait(5)

        try:
            running = asyncio.create_task(executor.run(blocking))
            assert await asyncio.to_thread(started.wait, 2)
            waiting = asyncio.create_task(executor.run(ran.append, "waited"))
            await asyncio.sleep(0.05)
            # The one waiting place is taken, so a third read is refused at once.
            with pytest.raises(ReadCapacityExceeded):
                await executor.run(ran.append, "third")
            assert not waiting.done()
            # The waiting read gives up after max_wait and never runs.
            with pytest.raises(ReadCapacityExceeded):
                await waiting
            # Its place came back: another read can wait, and runs once the worker is free.
            again = asyncio.create_task(executor.run(ran.append, "again"))
            await asyncio.sleep(0.05)
            release.set()
            await running
            await again
            assert ran == ["again"]
        finally:
            release.set()
            await asyncio.to_thread(executor.close)

    asyncio.run(exercise())


def test_started_read_is_seen_through_past_the_wait_limit():
    async def exercise():
        executor = BoundedReadExecutor(max_queued=1, max_wait=0.1)
        started, release = threading.Event(), threading.Event()

        def slow():
            started.set()
            assert release.wait(5)
            return "done"

        try:
            reading = asyncio.create_task(executor.run(slow))
            assert await asyncio.to_thread(started.wait, 2)
            await asyncio.sleep(0.4)
            assert not reading.done(), "only the wait for a worker is limited"
            release.set()
            assert await reading == "done"
        finally:
            release.set()
            await asyncio.to_thread(executor.close)

    asyncio.run(exercise())


def test_caller_that_leaves_while_waiting_frees_its_place():
    async def exercise():
        executor = BoundedReadExecutor(max_queued=1, max_wait=5)
        started, release = threading.Event(), threading.Event()
        ran = []

        def blocking():
            started.set()
            assert release.wait(5)

        try:
            running = asyncio.create_task(executor.run(blocking))
            assert await asyncio.to_thread(started.wait, 2)
            gone = asyncio.create_task(executor.run(ran.append, "gone"))
            await asyncio.sleep(0.05)
            gone.cancel()
            with pytest.raises(asyncio.CancelledError):
                await gone
            stays = asyncio.create_task(executor.run(ran.append, "stays"))
            await asyncio.sleep(0.05)
            assert not stays.done()
            release.set()
            await running
            await stays
            assert ran == ["stays"]
        finally:
            release.set()
            await asyncio.to_thread(executor.close)

    asyncio.run(exercise())


def test_close_refuses_a_waiting_read_without_cancelling_its_caller():
    async def exercise():
        executor = BoundedReadExecutor(max_queued=1, max_wait=5)
        started, release = threading.Event(), threading.Event()
        ran = []

        def blocking():
            started.set()
            assert release.wait(5)

        running = asyncio.create_task(executor.run(blocking))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            waiting = asyncio.create_task(executor.run(ran.append, "never"))
            await asyncio.sleep(0.05)
            closing = asyncio.create_task(asyncio.to_thread(executor.close))
            with pytest.raises(ReadCapacityExceeded):
                await waiting
        finally:
            release.set()
        await running
        await closing
        assert ran == []

    asyncio.run(exercise())


def _synthetic_settings(tmp_path):
    from spend_app.config import Settings

    return Settings(
        database_path=tmp_path / "synthetic.db",
        pricing_path=Path(__file__).resolve().parents[1] / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40000,
    )


def test_hud_usage_asked_while_hud_limits_run_waits_and_is_answered(
    tmp_path, monkeypatch
):
    # What a paired computer does on every refresh: it asks its hub for the HUD
    # limits and the HUD usage back to back. The second used to get 503.
    import spend_app.hud_data as hud
    from spend_app import sync
    from spend_app.api import create_app
    from spend_app.local_access import read_local_key

    settings = _synthetic_settings(tmp_path)
    monkeypatch.setattr(sync, "fetch_from_configured_hub", lambda *a, **kw: None)
    started, release = threading.Event(), threading.Event()

    def slow_snapshot(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return {"synthetic": True}

    monkeypatch.setattr(hud, "live_snapshot", slow_snapshot)
    monkeypatch.setattr(hud, "recorded_usage", lambda *a, **kw: {"recorded": True})
    app = create_app(settings, enable_scheduler=False)
    bearer = "Bearer " + read_local_key(settings.database_path)

    async def exercise():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                headers={"Authorization": bearer},
            ) as client,
        ):
            limits = asyncio.create_task(client.get("/api/spend/hud"))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                usage = asyncio.create_task(client.get("/api/spend/hud/usage"))
                await asyncio.sleep(0.1)
                assert not usage.done(), "hud/usage must wait for the running read"
            finally:
                release.set()
            assert (await limits).status_code == 200
            answered = await usage
            assert answered.status_code == 200
            assert answered.json()["recorded"] is True

    asyncio.run(exercise())


def test_saturated_reads_leave_health_responsive(tmp_path, monkeypatch):
    import spend_app.hud_data as hud
    from spend_app import sync
    from spend_app.api import create_app

    settings = _synthetic_settings(tmp_path)
    monkeypatch.setattr(sync, "fetch_from_configured_hub", lambda *a, **kw: None)
    # Reads that find the slot busy wait this long before they are refused.
    monkeypatch.setattr("spend_app.api.BOUNDED_READ_WAIT_SECONDS", 0.2)
    started, release = threading.Event(), threading.Event()

    def slow_snapshot(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return {"synthetic": True}

    monkeypatch.setattr(hud, "live_snapshot", slow_snapshot)
    app = create_app(settings, enable_scheduler=False)
    from spend_app.local_access import read_local_key

    bearer = "Bearer " + read_local_key(settings.database_path)

    async def exercise():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
            headers={"Authorization": bearer},
        ) as client:
            pending = asyncio.create_task(client.get("/api/spend/hud"))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                health = await asyncio.wait_for(client.get("/healthz"), 1)
                assert health.json() == {"status": "ok"}
                for path in [
                    "/api/spend/hud",
                    "/api/spend/hud/usage",
                    "/api/spend/summary",
                ]:
                    response = await client.get(path)
                    assert response.status_code == 503
                    assert response.headers["retry-after"] == "1"
            finally:
                release.set()
                assert (await pending).status_code == 200

    asyncio.run(exercise())


def test_certificate_floor_and_effective_httpx_trust():
    assert tuple(map(int, version("certifi").split("."))) >= (2026, 10, 23)
    from httpx import create_ssl_context

    subjects = repr([cert["subject"] for cert in create_ssl_context().get_ca_certs()])
    assert "emSign Root CA - G3" not in subjects
