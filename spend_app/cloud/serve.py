"""Graceful pre-drain Uvicorn entrypoint for myBurnRate Cloud.

Marks ``/readyz`` as draining immediately on ``SIGTERM``/``SIGINT`` and waits a
short pre-drain window (``BURNRATE_PRE_DRAIN_SECONDS``, default 5s) before
setting ``should_exit = True`` so Caddy (polling ``/readyz`` every 3s) stops
routing new requests before Uvicorn stops accepting connections.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import threading
import time
from types import FrameType

import uvicorn

LOGGER = logging.getLogger("burnrate.cloud.serve")
PRE_DRAIN_DEFAULT_SECONDS = 5.0
PRE_DRAIN_MAX_SECONDS = 20.0


def pre_drain_seconds() -> float:
    raw = os.getenv("BURNRATE_PRE_DRAIN_SECONDS", "").strip()
    if not raw:
        return PRE_DRAIN_DEFAULT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return PRE_DRAIN_DEFAULT_SECONDS
    if not math.isfinite(value):
        return PRE_DRAIN_DEFAULT_SECONDS
    return min(PRE_DRAIN_MAX_SECONDS, max(0.0, value))


class DrainingServer(uvicorn.Server):
    """Uvicorn Server that enters /readyz draining mode before closing sockets."""

    def __init__(
        self,
        config: uvicorn.Config,
        *,
        pre_drain_seconds: float | None = None,
    ) -> None:
        super().__init__(config)
        self._pre_drain_override = pre_drain_seconds
        self._drain_started = False
        self._drain_deadline: float | None = None
        self._drain_timer: threading.Timer | None = None
        self._drain_handle: asyncio.TimerHandle | None = None

    def _effective_pre_drain_seconds(self) -> float:
        if self._pre_drain_override is not None:
            value = float(self._pre_drain_override)
            if not math.isfinite(value):
                return PRE_DRAIN_DEFAULT_SECONDS
            return min(PRE_DRAIN_MAX_SECONDS, max(0.0, value))
        return pre_drain_seconds()

    def _begin_app_drain(self) -> None:
        candidates = [
            getattr(self.config, "loaded_app", None),
            getattr(self.config, "app", None),
        ]
        seen: set[int] = set()
        while candidates:
            obj = candidates.pop(0)
            if obj is None or id(obj) in seen:
                continue
            seen.add(id(obj))
            state = getattr(obj, "state", None)
            begin = getattr(state, "begin_drain", None)
            if callable(begin):
                begin()
                return
            if state is not None and hasattr(state, "draining"):
                state.draining = True
                return
            inner = getattr(obj, "app", None)
            if inner is not None:
                candidates.append(inner)

    def _cancel_pending_drain_timer(self) -> None:
        self._drain_deadline = None
        timer = self._drain_timer
        self._drain_timer = None
        if timer is not None:
            timer.cancel()
        handle = self._drain_handle
        self._drain_handle = None
        if handle is not None:
            handle.cancel()

    def _trigger_exit(self) -> None:
        self._drain_deadline = None
        self._drain_timer = None
        self._drain_handle = None
        self.should_exit = True

    def _schedule_exit_on_loop(self, delay: float) -> None:
        if self.should_exit:
            return
        LOGGER.info(
            "Pre-drain started; /readyz returning 503 for %.1fs before closing listener",
            delay,
        )
        loop = asyncio.get_running_loop()
        self._drain_handle = loop.call_later(delay, self._trigger_exit)

    async def on_tick(self, counter: int) -> bool:
        if self._drain_deadline is not None and time.monotonic() >= self._drain_deadline:
            self._trigger_exit()
        return await super().on_tick(counter)

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        if self._drain_started or self.should_exit:
            # Second signal cancels the pre-drain wait for immediate graceful/forced exit.
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(self._cancel_pending_drain_timer)
            else:
                self._cancel_pending_drain_timer()
            super().handle_exit(sig, frame)
            return

        self._drain_started = True
        self._begin_app_drain()

        delay = self._effective_pre_drain_seconds()
        if delay <= 0.0:
            super().handle_exit(sig, frame)
            return

        self._captured_signals.append(sig)
        self._drain_deadline = time.monotonic() + delay
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._schedule_exit_on_loop, delay)
        else:
            timer = threading.Timer(delay, self._trigger_exit)
            timer.daemon = True
            self._drain_timer = timer
            timer.start()


def build_server(
    *,
    host: str = "0.0.0.0",
    port: int = 8788,
    timeout_graceful_shutdown: int = 20,
    log_level: str = "info",
    app=None,
) -> DrainingServer:
    if app is None:
        from spend_app.cloud.app import create_cloud_app

        app = create_cloud_app()
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level=log_level,
        timeout_graceful_shutdown=timeout_graceful_shutdown,
    )
    return DrainingServer(config)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run myBurnRate Cloud with graceful /readyz pre-drain.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8788)
    parser.add_argument("--timeout-graceful-shutdown", type=int, default=20)
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)
    server = build_server(
        host=args.host,
        port=args.port,
        timeout_graceful_shutdown=args.timeout_graceful_shutdown,
        log_level=args.log_level,
    )
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
