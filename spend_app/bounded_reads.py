"""Bound expensive read work without borrowing the shared HTTP worker pool."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from concurrent.futures import ThreadPoolExecutor


class ReadCapacityExceeded(Exception):
    """The read worker pool is full or shutting down; callers may retry."""


class BoundedReadExecutor:
    """Run reads on a fixed number of workers, with a bounded wait for a free one.

    With ``max_queued`` of 0 a read is refused at once when every worker is busy.
    Otherwise up to ``max_queued`` admitted reads wait their turn, each for at
    most ``max_wait`` seconds. Only the wait is limited: a read that has started
    is seen through however long it takes.
    """

    def __init__(
        self, max_workers: int = 1, *, max_queued: int = 0, max_wait: float = 0.0
    ):
        if max_workers < 1:
            raise ValueError("max_workers must be positive")
        if max_queued < 0 or max_wait < 0:
            raise ValueError("max_queued and max_wait cannot be negative")
        # A permit covers a read from admission until it finishes or gives up
        # waiting, so running and waiting reads together never exceed the bound.
        self._slots = threading.BoundedSemaphore(max_workers + max_queued)
        self._max_wait = max_wait if max_queued else 0.0
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="spend-read"
        )
        self._state_lock = threading.Lock()
        self._closed = False

    async def run(self, function, *args, **kwargs):
        # Admission is nonblocking and the executor queue is never unbounded.
        context = contextvars.copy_context()
        with self._state_lock:
            if self._closed or not self._slots.acquire(blocking=False):
                raise ReadCapacityExceeded()
            try:
                future = self._executor.submit(context.run, function, *args, **kwargs)
            except BaseException:
                self._slots.release()
                raise
        # Cancellation of the HTTP waiter cannot release a running worker's slot.
        future.add_done_callback(lambda _future: self._slots.release())
        result = asyncio.wrap_future(future)
        if not self._max_wait:
            return await result
        try:
            return await asyncio.wait_for(asyncio.shield(result), self._max_wait)
        except TimeoutError:
            # Cancelling succeeds only while the read still waits for a worker:
            # its place is given back and the caller may retry. All it leaves
            # behind is an empty entry that the worker skips when it gets there.
            if future.cancel():
                raise ReadCapacityExceeded() from None
            return await result
        except asyncio.CancelledError:
            if future.cancelled() and not asyncio.current_task().cancelling():
                # close() dropped the waiting read; this caller was not cancelled.
                raise ReadCapacityExceeded() from None
            # The caller went away: free its place if the read has not started.
            future.cancel()
            raise

    def close(self):
        with self._state_lock:
            self._closed = True
        self._executor.shutdown(wait=True, cancel_futures=True)
