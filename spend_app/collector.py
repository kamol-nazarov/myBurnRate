"""Local collection in its own process.

Reading transcripts is CPU-heavy pure Python. Run on the web server's threads,
a long pass starved the HTTP server: setup and HUD requests waited up to a
minute, and the watchdog restarted a service that was only busy. The scheduler
still lives in the web process; each local pass is handed to a long-lived
worker process and awaited there. The worker keeps the collectors' caches warm
between passes. The web process keeps everything that touches its own memory:
quota lane nudges, the Hub proxy cache, live-update events and the heartbeat.

Enabled by the windowless service (``BURNRATE_COLLECTOR_PROCESS=1``); tests and
the CLI keep collecting in-process.

The scheduler decides which sources and profile lanes a pass runs (see
``spend_app.cadence``) and names them in the request; the worker runs those.
"""

from __future__ import annotations

import logging
import multiprocessing
import os
import sys
import threading
import time

ENV_FLAG = "BURNRATE_COLLECTOR_PROCESS"
# A first read of a large history can take many minutes; a pass that has not
# answered after this long is killed and the worker restarted.
PASS_TIMEOUT_SECONDS = 60 * 60

LOG = logging.getLogger("burnrate.collector")


class CollectorStopped(RuntimeError):
    """Collection was cancelled because the owning application is stopping."""


def enabled() -> bool:
    return os.getenv(ENV_FLAG, "").strip().lower() in {"1", "true", "yes"}


def run_local_pass(settings, pricing, *, only=None) -> dict:
    """One local collection pass; runs in the worker (or in-process for tests).

    ``only`` names the sources and profile lanes the scheduler found due; None runs every one.
    """
    from spend_app.db import compact_usage_keys_steps, migrate_usage_keys_step
    from spend_app.ingest_runner import run_ingest_specs
    from spend_app.providers import REGISTRY
    from spend_app.session_state import migrate_step

    scheduler_mod = sys.modules.get("spend_app.scheduler")
    runner = (
        getattr(scheduler_mod, "_run_ingest_specs", None)
        if scheduler_mod is not None
        else None
    )
    if not callable(runner):
        runner = run_ingest_specs

    timings: dict[str, float] = {}
    results: dict[str, dict] = {}
    lane_results: dict[str, dict] = {}
    errors: list[str] = []
    try:
        # Moves identity records out of app_meta in small steps until done.
        migrate_usage_keys_step(settings.database_path)
    except Exception as exc:
        errors.append(f"identity migration step failed ({type(exc).__name__})")
    try:
        # Re-encodes identity records into the compact v2 codec within a
        # per-pass time budget (each step releases the write lock).
        compact_usage_keys_steps(settings.database_path)
    except Exception as exc:
        errors.append(f"usage key compaction failed ({type(exc).__name__})")
    try:
        # Compresses the per-session dedup state that is still stored as text.
        migrate_step(settings.database_path)
    except Exception as exc:
        errors.append(f"session state migration step failed ({type(exc).__name__})")
    run_profile_pass(settings, pricing, timings, results, errors, only=only, lane_results=lane_results)
    try:
        runner(
            [
                (spec, {})
                for spec in REGISTRY
                if spec.kind in {"local", "manual"} and (only is None or spec.key in only)
            ],
            settings, pricing, timings=timings, results=results, side_effects=False,
        )
    except Exception as exc:
        errors.append(str(exc) or type(exc).__name__)
    return {"timings": timings, "results": results, "lanes": lane_results, "errors": errors}


def run_profile_pass(settings, pricing, timings: dict, results: dict, errors: list, *,
                     only=None, lane_results: dict | None = None) -> None:
    """Usage from enabled non-default provider profiles (before the default collectors).

    With ``only``, just the profile lanes it names run, and ``lane_results`` says what each wrote.
    """
    import time

    from spend_app.adapters import profiles_local
    from spend_app.ingest_runner import usage_writes

    if only is not None:
        # Registry keys never contain the provider/profile separator.
        if not any(":" in key for key in only):
            return
        try:
            due_lanes = [
                profile for profile in profiles_local.lanes(settings.database_path)
                if profiles_local.lane_key(profile) in only
            ]
        except Exception:
            due_lanes = []  # unreadable settings: nothing can be matched to a lane this pass
        if not due_lanes:
            return
    began = time.perf_counter()
    try:
        if only is None:
            result = profiles_local.ingest(database_path=settings.database_path, pricing=pricing)
        else:
            result = profiles_local.ingest(
                database_path=settings.database_path, pricing=pricing,
                only=only, lane_results=lane_results, known=due_lanes,
            )
        written = usage_writes(result)
        results[profiles_local.NAME] = {"written": written, "status": result.get("status")}
    except Exception as exc:
        errors.append(f"extra profile collection failed ({type(exc).__name__})")
    finally:
        timings[profiles_local.NAME] = time.perf_counter() - began


def _trim_process_memory() -> None:
    """Reclaim Python cyclic garbage and unused OS pages (Linux glibc / Windows working set)."""
    import gc

    gc.collect()
    if os.name == "posix" and os.uname().sysname.lower() == "linux":
        try:
            import ctypes

            libc = ctypes.CDLL("libc.so.6")
            libc.malloc_trim(0)
        except Exception:
            pass
    elif os.name == "nt":
        try:
            import ctypes

            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.SetProcessWorkingSetSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t]
            k32.SetProcessWorkingSetSize.restype = ctypes.c_int
            k32.SetProcessWorkingSetSize(k32.GetCurrentProcess(), ctypes.c_size_t(-1), ctypes.c_size_t(-1))
        except Exception:
            pass


_WORKER_TRIM_PASS_INTERVAL = 20
_WORKER_TRIM_WRITTEN_THRESHOLD = 500


def _worker_main(connection, settings) -> None:
    import logging.handlers

    from spend_app.pricing import PricingEngine

    try:
        from spend_app.redact import RedactingFormatter, install_log_redaction

        settings.logs_path.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            settings.logs_path / "collector.log", maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8")
        handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logging.basicConfig(level=logging.WARNING, handlers=[handler], force=True)
        install_log_redaction()
    except Exception:
        pass
    pricing = PricingEngine.load(settings.pricing_path)
    passes = 0
    while True:
        try:
            message = connection.recv()
        except (EOFError, OSError):
            return  # the web process ended
        if not isinstance(message, dict):
            return
        op = message.get("op")
        if op == "pass":
            passes += 1
            only = message.get("only")
            try:
                from spend_app.ingest import scheduled_pass

                with scheduled_pass():
                    # A pass without a list runs everything, as the CLI and the tests call it.
                    reply = (
                        run_local_pass(settings, pricing)
                        if only is None
                        else run_local_pass(settings, pricing, only=only)
                    )
            except Exception as exc:  # never leave the web process waiting
                reply = {"timings": {}, "results": {}, "lanes": {}, "errors": [f"collector pass failed ({type(exc).__name__})"]}
            written_total = sum(
                int(item.get("written") or 0)
                for item in (reply.get("results") or {}).values()
                if isinstance(item, dict)
            )
            if passes % _WORKER_TRIM_PASS_INTERVAL == 0 or written_total >= _WORKER_TRIM_WRITTEN_THRESHOLD:
                _trim_process_memory()
        elif op == "reload_pricing":
            try:
                fresh = PricingEngine.load(settings.pricing_path)
                if not fresh.prices:
                    reply = {"ok": False, "error": "Pricing rate cards could not be loaded."}
                else:
                    pricing.replace_with(fresh)
                    reply = {"ok": True, "priceCount": len(pricing.prices)}
            except Exception as exc:
                reply = {"ok": False, "error": f"pricing reload failed ({type(exc).__name__})"}
        else:
            return
        try:
            connection.send(reply)
        except (EOFError, OSError):
            return


class CollectorWorker:
    """A long-lived worker process that runs local passes on request."""

    def __init__(self, settings) -> None:
        self._settings = settings
        self._context = multiprocessing.get_context("spawn")
        self._process = None
        self._connection = None
        # Serialize passes separately from lifecycle changes: shutdown must
        # never need the lock held while a worker is answering a request.
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._stopping = threading.Event()
        self._pricing_reload_needed = threading.Event()

    def _ensure(self):
        with self._state_lock:
            if self._stopping.is_set():
                raise CollectorStopped("Collector is stopped")
            if self._process is not None and self._process.is_alive():
                return self._connection
            self._dispose(self._connection, self._process)
            self._process, self._connection = None, None
            parent, child = self._context.Pipe()
            process = self._context.Process(
                target=_worker_main, args=(child, self._settings), name="burnrate-collector", daemon=True)
            try:
                process.start()
            except BaseException:
                parent.close()
                raise
            finally:
                child.close()
            self._process, self._connection = process, parent
            LOG.info("collector worker started (pid %s)", process.pid)
            return parent

    @staticmethod
    def _dispose(connection, process) -> None:
        if process is not None:
            if process.is_alive():
                process.kill()
            process.join(timeout=5)
        if connection is not None:
            try:
                connection.close()
            except OSError:
                pass

    def _close(self, expected_connection=None) -> None:
        with self._state_lock:
            if expected_connection is not None and self._connection is not expected_connection:
                return
            connection, process = self._connection, self._process
            self._process, self._connection = None, None
        self._dispose(connection, process)

    def _exchange_locked(self, connection, payload: dict, *, timeout: float, label: str) -> dict:
        if self._stopping.is_set():
            raise CollectorStopped("Collector is stopped")
        connection.send(payload)
        deadline = time.monotonic() + float(timeout)
        while True:
            if self._stopping.is_set():
                raise CollectorStopped("Collector is stopped")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"collector {label} did not finish within {int(timeout)} s")
            if connection.poll(min(remaining, 0.1)):
                break
        if self._stopping.is_set():
            raise CollectorStopped("Collector is stopped")
        return connection.recv()

    def reload_pricing(self, timeout: float = 15.0) -> dict:
        """Reload pricing in a live worker process, restarting it if IPC fails or times out."""
        if self._stopping.is_set():
            return {"ok": False, "stopped": True}
        acquire_timeout = min(max(0.1, float(timeout)), 5.0)
        if not self._lock.acquire(timeout=acquire_timeout):
            self._pricing_reload_needed.set()
            return {"ok": True, "deferred": True}
        try:
            self._pricing_reload_needed.clear()
            if self._stopping.is_set():
                return {"ok": False, "stopped": True}
            with self._state_lock:
                connection = (
                    self._connection
                    if self._process is not None and self._process.is_alive()
                    else None
                )
            if connection is None:
                return {"ok": True, "restarted": False, "workerActive": False}
            try:
                reply = self._exchange_locked(
                    connection,
                    {"op": "reload_pricing"},
                    timeout=timeout,
                    label="pricing reload",
                )
                if isinstance(reply, dict) and reply.get("ok") is True:
                    return {**reply, "restarted": False}
            except CollectorStopped:
                self._close(connection)
                return {"ok": False, "stopped": True}
            except (EOFError, OSError, TimeoutError):
                pass
            LOG.warning("collector worker pricing reload failed; restarting worker")
            self._close(connection)
            if self._stopping.is_set():
                return {"ok": False, "stopped": True}
            try:
                self._ensure()
            except CollectorStopped:
                return {"ok": False, "stopped": True}
            return {"ok": True, "restarted": True}
        finally:
            self._lock.release()

    def run_pass(self, timeout: float = PASS_TIMEOUT_SECONDS, *, only=None) -> dict:
        """Run one pass. ``only`` names the sources and profile lanes to run; None runs every one."""
        payload = {"op": "pass", "only": None if only is None else sorted(only)}
        with self._lock:
            with self._state_lock:
                was_alive = self._process is not None and self._process.is_alive()
            connection = self._ensure()
            if self._pricing_reload_needed.is_set():
                self._pricing_reload_needed.clear()
                if was_alive:
                    try:
                        reload_reply = self._exchange_locked(
                            connection,
                            {"op": "reload_pricing"},
                            timeout=min(15.0, float(timeout)),
                            label="pricing reload",
                        )
                        reloaded = isinstance(reload_reply, dict) and reload_reply.get("ok") is True
                    except CollectorStopped:
                        self._close(connection)
                        raise
                    except (EOFError, OSError, TimeoutError):
                        reloaded = False
                    if not reloaded:
                        LOG.warning("deferred collector pricing reload failed; restarting worker")
                        self._close(connection)
                        connection = self._ensure()
            try:
                return self._exchange_locked(connection, payload, timeout=timeout, label="pass")
            except (EOFError, OSError, TimeoutError, CollectorStopped):
                # A dead or stuck worker is replaced on the next pass.
                self._close(connection)
                raise

    def stop(self) -> None:
        self._stopping.set()
        self._close()
