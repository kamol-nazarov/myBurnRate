from __future__ import annotations

import functools
import logging
import math
import os
import queue
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from apscheduler.executors.base import BaseExecutor, run_job
from apscheduler.schedulers import SchedulerNotRunningError
from apscheduler.schedulers.base import STATE_RUNNING
from apscheduler.schedulers.background import BackgroundScheduler

from spend_app import schema_handoff
from spend_app.aggregate import aggregate_summary_cached, data_clock, recently_requested_summaries
from spend_app.config import Settings
from spend_app.db import connect, connect_readonly, initialize, prune_ingest_runs
from spend_app.freshness import pass_finished, pass_started
from spend_app.pricing import PricingEngine
from spend_app.providers import (
    ProviderSpec,
    REGISTRY,
    ingest_anthropic_admin,
    ingest_antigravity_local,
    ingest_claude_local,
    ingest_codex_local,
    ingest_copilot_local,
    ingest_grok_local,
    ingest_minimax_local,
    ingest_muse_local,
    ingest_opencode_local,
    ingest_openai_admin,
    ingest_qoder_local,
    ingest_traycer_local,
    ingest_zcode_local,
    iter_admin_ingest,
    iter_local_ingest,
)
from spend_app.quotas import nudge_quota_lanes, poll_activity, poll_quotas
from spend_app.subscriptions import materialize_subscription_days

# Re-exported so existing tests can monkeypatch scheduler.ingest_* aliases.
# The local/admin loops resolve these at call time via scheduler_alias
_ = (
    ingest_anthropic_admin,
    ingest_antigravity_local,
    ingest_claude_local,
    ingest_codex_local,
    ingest_grok_local,
    ingest_opencode_local,
    ingest_openai_admin,
    ingest_traycer_local,
    ingest_zcode_local,
)


_ = (
    ingest_copilot_local,
    ingest_minimax_local,
    ingest_muse_local,
    ingest_qoder_local,
)

_SOURCE_TO_QUOTA_PROVIDER: dict[str, str] = {
    "codex_local": "codex",
    "claude_local": "claude-code",
    "antigravity_local": "antigravity",
    "grok_local": "grok",
    "opencode_local": "opencode",
    "muse_local": "muse",
}


logger = logging.getLogger(__name__)
MAINTENANCE_INTERVAL_SECONDS = 900.0


def _failed_sources(database_path, keys) -> list[str]:
    """Sources in this pass whose latest recorded run failed."""
    if not keys:
        return []
    try:
        with connect_readonly(database_path) as connection:
            return [
                key for key in keys
                if (connection.execute(
                    "SELECT status FROM ingest_runs WHERE source=? ORDER BY id DESC LIMIT 1", (key,)
                ).fetchone() or ["skipped"])[0] == "failed"
            ]
    except Exception:
        return []


def _ingest_callable(spec: ProviderSpec):
    alias = spec.scheduler_alias
    if alias:
        fn = globals().get(alias)
        if fn is not None:
            return fn
    return spec.ingest


def underlying_job_func(func):
    """The job function itself, without ``CollectionScheduler``'s handoff guard."""
    return getattr(func, "_burnrate_original_job", func)


def _after_source_written(source: str, settings) -> None:
    """Web-process follow-up for a source that just wrote new usage."""
    quota_provider = _SOURCE_TO_QUOTA_PROVIDER.get(source)
    if quota_provider:
        nudge_quota_lanes(settings.database_path, quota_provider)
    from spend_app.sync import STREAM_BROKER, expire_hub_proxy_cache
    expire_hub_proxy_cache()
    STREAM_BROKER.publish({"type": "ingest", "source": source})


def _on_source_written(source: str, settings, pricing) -> None:
    from spend_app.setup_wizard import maybe_run_configured_spoke_sync

    _after_source_written(source, settings)
    maybe_run_configured_spoke_sync(settings, pricing)


def _run_ingest_specs(jobs: list[tuple[ProviderSpec, dict]], settings=None, pricing=None, window=None, timings=None,
                      results: dict | None = None, side_effects: bool = True) -> None:
    """Run collectors in order. ``results`` receives each source's written counts.

    ``side_effects=False`` (the collector worker) leaves the follow-ups that
    touch web-process memory to the caller, which applies them from ``results``.
    """
    from spend_app.ingest_runner import run_ingest_specs

    run_ingest_specs(
        jobs,
        settings=settings,
        pricing=pricing,
        window=window,
        timings=timings,
        results=results,
        side_effects=side_effects,
        resolve_ingest=_ingest_callable,
        on_source_written=_on_source_written,
    )


class HistoryDemand:
    """Nudge collection sooner while a dashboard or HUD is being used.

    Collection itself is unconditional: a pass runs every interval whether or
    not anyone is watching, and each adapter skips unchanged inputs cheaply.
    Viewer activity only pulls the next pass forward so a freshly opened HUD
    does not wait for the interval. A dead poller therefore can no longer stop
    collection — it can only stop the nudges.
    """

    def __init__(self, *, clock=time.monotonic, ttl_seconds=120):
        self._clock = clock
        self._ttl = ttl_seconds
        self._until = float("-inf")
        self._lock = threading.Lock()

    def active(self) -> bool:
        with self._lock:
            return self._clock() < self._until

    def touch(self) -> bool:
        with self._lock:
            now = self._clock()
            activated = now >= self._until
            self._until = now + self._ttl
            return activated


class _BoundedDaemonExecutor(BaseExecutor):
    """APScheduler executor backed by daemon worker threads (never blocks Python atexit)."""

    def __init__(
        self,
        *,
        max_workers: int = 10,
        on_enter=None,
        on_exit=None,
        stopping: threading.Event | None = None,
        handoff_active=None,
    ):
        super().__init__()
        self._max_workers = max(1, int(max_workers))
        self._on_enter = on_enter
        self._on_exit = on_exit
        self._stopping = stopping
        self._handoff_active = handoff_active
        self._queue: queue.SimpleQueue[tuple | None] = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self._pool_lock = threading.Lock()
        self._accepting = True
        self._shutting_down = False
        self._drop_pending = False
        self._in_flight = 0

    def stop_accepting(self) -> None:
        """Atomically block any further job admission before pause/drain begins."""
        with self._pool_lock:
            self._accepting = False

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            job, jobstore_alias, run_times, logger_name = item
            try:
                if self._drop_pending:
                    with self._lock:
                        self._instances[job.id] = max(0, self._instances[job.id] - 1)
                        if self._instances[job.id] == 0:
                            self._instances.pop(job.id, None)
                    if self._on_exit is not None:
                        self._on_exit()
                    continue
                try:
                    events = run_job(job, jobstore_alias, run_times, logger_name)
                except BaseException as exc:
                    self._run_job_error(job.id, exc, exc.__traceback__)
                else:
                    self._run_job_success(job.id, events)
            finally:
                with self._pool_lock:
                    self._in_flight = max(0, self._in_flight - 1)

    def _do_submit_job(self, job, run_times) -> None:
        with self._pool_lock:
            if (
                self._shutting_down
                or not self._accepting
                or (self._stopping is not None and self._stopping.is_set())
            ):
                if self._handoff_active is not None and self._handoff_active():
                    # A newer version owns the database: dropping the queued job IS the
                    # handoff. Raising here would make APScheduler log a traceback.
                    return
                raise RuntimeError("Executor is stopping; refusing new job")
            if self._on_enter is not None:
                self._on_enter()
            self._in_flight += 1
            self._queue.put((job, job._jobstore_alias, run_times, self._logger.name))
            if self._in_flight > len(self._threads) and len(self._threads) < self._max_workers:
                idx = len(self._threads) + 1
                thread = threading.Thread(
                    target=self._worker_loop,
                    name=f"burnrate-sched-{idx}",
                    daemon=True,
                )
                self._threads.append(thread)
                thread.start()

    def _run_job_success(self, job_id, events) -> None:
        try:
            super()._run_job_success(job_id, events)
        finally:
            if self._on_exit is not None:
                self._on_exit()

    def _run_job_error(self, job_id, exc, traceback=None) -> None:
        try:
            super()._run_job_error(job_id, exc, traceback=traceback)
        finally:
            if self._on_exit is not None:
                self._on_exit()

    def shutdown(self, wait: bool = True) -> None:
        with self._pool_lock:
            self._accepting = False
            if not wait:
                self._drop_pending = True
            if not self._shutting_down:
                self._shutting_down = True
                threads = list(self._threads)
                for _ in threads:
                    self._queue.put(None)
            else:
                threads = list(self._threads)
        if wait:
            for thread in threads:
                thread.join()


class CollectionScheduler(BackgroundScheduler):
    """Own the collector for the same lifetime as its scheduled jobs."""

    # Set by create_scheduler: the SourceCadence deciding which sources each pass runs.
    cadence = None
    source_signals = None

    def __init__(self, *, worker=None, database_path=None):
        self._jobs_lock = threading.Lock()
        self._active_jobs = 0
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._shutdown_lock = threading.Lock()
        self._shutdown_started = False
        self._shutdown_done = threading.Event()
        self.collection_stopping = threading.Event()
        self._reclaim_we_paused = False
        executor = _BoundedDaemonExecutor(
            max_workers=10,
            on_enter=self._job_started,
            on_exit=self._job_finished,
            stopping=self.collection_stopping,
            handoff_active=lambda: schema_handoff.is_upgraded(database_path),
        )
        self._executor = executor
        super().__init__(timezone="UTC", executors={"default": executor})
        self.collector_worker = worker
        self.database_path = database_path

    def add_job(self, func, *args, **kwargs):
        """Register every job behind the newer-database guard.

        A job that finds the database upgraded by a newer BURNRATE version must
        end quietly: the guard records the handoff (one WARNING), stops admitting
        jobs and returns instead of letting APScheduler log a traceback every
        interval. See spend_app.schema_handoff.
        """
        return super().add_job(self._guarded_job(func), *args, **kwargs)

    def _guarded_job(self, func):
        if not callable(func) or getattr(func, "_burnrate_original_job", None):
            return func

        @functools.wraps(func)
        def guarded(*args, **kwargs):
            if schema_handoff.is_upgraded(self.database_path):
                return None
            try:
                return func(*args, **kwargs)
            except schema_handoff.DatabaseUpgradedError as exc:
                schema_handoff.record(exc, self.database_path)
                self._stop_for_handoff()
                return None
            except BaseException:
                if schema_handoff.is_upgraded(self.database_path):
                    # This job only failed because it met the upgraded database (a
                    # collector that reports the failure as its own error, say).
                    self._stop_for_handoff()
                    return None
                raise

        guarded._burnrate_original_job = func
        return guarded

    def _stop_for_handoff(self) -> None:
        """Stop this process's scheduled work for good.

        ``collection_stopping`` and the executor's closed door already refuse new
        work, and the jobs themselves are removed so a later ``resume()`` (another
        maintenance step pauses and resumes the scheduler) has nothing to revive.
        The holdoff is the process lifetime, not a pause.
        """
        self.collection_stopping.set()
        if self.source_signals is not None:
            self.source_signals.close()
        try:
            self._executor.stop_accepting()
        except Exception:
            logger.debug("Scheduler executor stop during handoff failed", exc_info=True)
        try:
            self.remove_all_jobs()
        except Exception:
            logger.debug("Scheduler job removal during handoff failed", exc_info=True)
        try:
            if self.running:
                self.pause()
        except Exception:
            logger.debug("Scheduler pause during handoff failed", exc_info=True)

    def _job_started(self) -> None:
        with self._jobs_lock:
            self._active_jobs += 1
            self._idle_event.clear()

    def _job_finished(self) -> None:
        with self._jobs_lock:
            self._active_jobs = max(0, self._active_jobs - 1)
            if self._active_jobs == 0:
                self._idle_event.set()

    def pause_for_reclaim(self, timeout: float = 15.0) -> str:
        """Pause every job and wait for running ones other than the caller to finish.

        Used around the one-shot VACUUM space reclaim from inside the
        local-ingest job: APScheduler stops submitting new job runs while
        paused, and the executor's active count then drains to just the
        maintenance job itself. Returns ``"drained"`` when the reclaim may
        proceed, else ``"already_paused"`` (someone else paused or stopped
        this scheduler first), ``"stopping"`` (shutdown owns the pause),
        or ``"drain_timeout"``. Only a scheduler observed running is paused
        here, and only that pause is ever resumed (see
        ``resume_after_reclaim``): a reclaim never un-pauses a scheduler it
        did not pause.
        """
        if self.collection_stopping.is_set():
            return "stopping"
        if self.state != STATE_RUNNING:
            return "already_paused"
        try:
            self.pause()
        except SchedulerNotRunningError:
            return "already_paused"
        self._reclaim_we_paused = True
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            if self.collection_stopping.is_set():
                # Shutdown is taking over and owns the pause from here.
                self._reclaim_we_paused = False
                return "stopping"
            with self._jobs_lock:
                active = self._active_jobs
            if active <= 1:
                return "drained"
            if time.monotonic() >= deadline:
                return "drain_timeout"
            time.sleep(0.05)

    def resume_after_reclaim(self) -> None:
        """Resume only if this scheduler paused itself for the reclaim.

        A pause owned by anyone else (an already-paused scheduler, or
        shutdown in progress) is left exactly as found.
        """
        if not self._reclaim_we_paused:
            return
        self._reclaim_we_paused = False
        if self.collection_stopping.is_set():
            return
        try:
            self.resume()
        except SchedulerNotRunningError:
            pass

    def shutdown(self, wait=True, *, timeout: float | None = None):
        # Stop admission atomically BEFORE pause() and drain so APScheduler's
        # _main_loop cannot submit new jobs while we wait on _idle_event.
        self.collection_stopping.set()
        if self.source_signals is not None:
            self.source_signals.close()
        self._executor.stop_accepting()
        is_owner = False
        with self._shutdown_lock:
            if not self._shutdown_started:
                self._shutdown_started = True
                is_owner = True
        if not is_owner:
            if wait:
                if timeout is None:
                    self._shutdown_done.wait()
                else:
                    wait_timeout = max(0.0, float(timeout))
                    if math.isfinite(wait_timeout):
                        self._shutdown_done.wait(timeout=wait_timeout)
                    else:
                        self._shutdown_done.wait()
            return
        try:
            if self.running:
                try:
                    self.pause()
                except SchedulerNotRunningError:
                    pass
            jobstores_lock = getattr(self, "_jobstores_lock", None)
            if jobstores_lock is not None:
                with jobstores_lock:
                    pass
            try:
                if self.collector_worker is not None:
                    self.collector_worker.stop()
            finally:
                try:
                    if self.running:
                        if wait and timeout is not None:
                            wait_timeout = max(0.0, float(timeout))
                            if not math.isfinite(wait_timeout):
                                super().shutdown(wait=True)
                            else:
                                if not self._idle_event.wait(timeout=wait_timeout):
                                    logger.warning(
                                        "Scheduler shutdown timed out after %.1fs with %d active job(s)",
                                        wait_timeout,
                                        self._active_jobs,
                                    )
                                super().shutdown(wait=False)
                        else:
                            super().shutdown(wait=wait)
                except SchedulerNotRunningError:
                    pass
                finally:
                    db_path = getattr(self, "database_path", None)
                    if db_path is not None and self._idle_event.is_set():
                        try:
                            from spend_app.db import maintenance_checkpoint_and_optimize

                            maintenance_checkpoint_and_optimize(
                                db_path, mode="PASSIVE", busy_timeout_ms=1000
                            )
                        except Exception:
                            logger.warning("SQLite shutdown checkpoint failed", exc_info=True)
        finally:
            self._shutdown_done.set()


PRUNE_INTERVAL_SECONDS = 300.0
PRUNE_KEY = "maintenance.last_prune.v1"


def prune_wait_seconds(database_path, *, now: float | None = None) -> float:
    """Seconds until the maintenance prunes are due; 0 when they are overdue.

    The time of the last prune is stored in the database, so a service that restarts
    more often than the interval still prunes. A missing, unreadable or future time counts as overdue.
    """
    current = time.time() if now is None else now
    try:
        with connect_readonly(database_path) as connection:
            row = connection.execute("SELECT value FROM app_meta WHERE key=?", (PRUNE_KEY,)).fetchone()
        stored = float(row[0])
        if not math.isfinite(stored) or not math.isfinite(current):
            return 0.0
        age = current - stored
    except (TypeError, ValueError, IndexError, OSError, sqlite3.Error):
        return 0.0
    if age < 0 or age >= PRUNE_INTERVAL_SECONDS:
        return 0.0
    return PRUNE_INTERVAL_SECONDS - age


def run_maintenance_prunes(database_path, *, now: float | None = None) -> None:
    from spend_app.db import (
        prune_automatic_backups,
        prune_quotas,
        prune_retention_tables,
        prune_usage_changes,
    )

    with connect(database_path) as connection:
        prune_ingest_runs(connection)
        prune_quotas(connection)
        prune_usage_changes(connection)
        prune_retention_tables(connection)
        connection.execute(
            "INSERT INTO app_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (PRUNE_KEY, repr(time.time() if now is None else now)),
        )
    prune_automatic_backups(Path(database_path).parent / "backups")


class PruneClock:
    """When a service session runs the maintenance prunes: never on its first pass.

    From the second pass on, a prune runs if the stored time of the last one is overdue, and the
    clock then waits for the interval. A restart does not reset it, so a service restarted every
    few minutes still prunes.
    """

    def __init__(self) -> None:
        self.passes = 0
        self.next_check_mono = 0.0

    def after_pass(self, database_path, now_mono: float, *, now_wall: float | None = None) -> bool:
        """Call once per finished pass; True when the prunes ran."""
        self.passes += 1
        if self.passes < 2 or now_mono < self.next_check_mono:
            return False
        try:
            wait = prune_wait_seconds(database_path, now=now_wall)
            ran = wait <= 0
            if ran:
                run_maintenance_prunes(database_path, now=now_wall)
                wait = PRUNE_INTERVAL_SECONDS
        except Exception:
            self.next_check_mono = now_mono + PRUNE_INTERVAL_SECONDS
            raise
        self.next_check_mono = now_mono + wait
        return ran


def _run_usage_keys_reclaim(scheduler, database_path) -> bool:
    """Run the usage_keys space reclaim under a scheduler pause, when due.

    Pauses ALL scheduler jobs (not just collection) and drains running ones
    first. A scheduler already paused by someone else, or shutting down,
    is left exactly as found and the reclaim is refused (one INFO line;
    the reclaim attempt throttle in db is not charged). Returns True only
    when the reclaim actually ran.
    """
    from spend_app.db import maybe_reclaim_space, usage_keys_reclaim_due

    if not usage_keys_reclaim_due(database_path):
        return False
    outcome = scheduler.pause_for_reclaim()
    try:
        if outcome != "drained":
            logger.info("usage_keys reclaim deferred (%s)", outcome)
            return False
        maybe_reclaim_space(database_path)
        return True
    finally:
        scheduler.resume_after_reclaim()


def create_scheduler(settings: Settings, pricing: PricingEngine, *, history_active=None) -> BackgroundScheduler:
    # ``history_active`` is accepted for compatibility; collection no longer
    # waits on viewers (see HistoryDemand).
    from spend_app import collector
    from spend_app.cadence import SourceCadence, last_writes
    from spend_app.source_signals import SourceSignals
    # The windowless service reads transcripts in a worker process so a long
    # pass cannot starve the web server (see spend_app.collector).
    worker = collector.CollectorWorker(settings) if collector.enabled() else None
    scheduler = CollectionScheduler(worker=worker, database_path=settings.database_path)
    scheduler.source_signals = signals = SourceSignals()
    # Which sources each pass runs. API handlers reach it through the scheduler (a refresh).
    # A start reads back when each source last wrote, so a tool used an hour ago is not left idle.
    scheduler.cadence = cadence = SourceCadence(
        pass_seconds=settings.local_ingest_interval_seconds,
        last_writes=lambda: last_writes(settings.database_path),
    )
    last_maintenance_mono = float("-inf")
    in_process_passes = 0
    # Maintenance prunes scan whole tables (the usage_changes journal alone is 0.6 s at 1M events),
    # so they stay off the first pass after a start: the earliest is the second pass. When the
    # last one is older than the interval (it is stored, so frequent restarts do not forget it)
    # it runs then, and on the interval after that.
    prune_clock: PruneClock | None = None

    local_ingest_interval = {
        "seconds": settings.local_ingest_interval_seconds,
        "coalesce": True,
        "max_instances": 1,
        "misfire_grace_time": max(5, settings.local_ingest_interval_seconds * 2),
    }

    def local_plan():
        """Registry sources, and the extra profile lanes by their cadence keys."""
        from spend_app.adapters import profiles_local

        sources = tuple(spec.key for spec in REGISTRY if spec.kind in {"local", "manual"})
        try:
            profiles = profiles_local.lanes(settings.database_path)
        except Exception:
            profiles = []  # unreadable settings: no lane can be matched this pass
        lanes = [profiles_local.lane_key(profile) for profile in profiles]
        changed = signals.take_changes(settings, profiles)
        return cadence.plan(sources, lanes, changed=changed, quiet=signals.quiet)

    def local_ingest_jobs() -> None:
        nonlocal last_maintenance_mono, in_process_passes, prune_clock
        if scheduler.collection_stopping.is_set():
            return
        # Collection is not gated on viewers: an unwatched machine keeps its
        # usage current (adapters skip unchanged inputs), and the heartbeat
        # keeps reporting truthfully so the watchdog still restarts a
        # genuinely stuck loop. A viewer that stops polling can no longer
        # freeze the numbers.
        is_central = os.getenv("BURNRATE_CENTRAL_SERVER", "").strip().lower() in {"1", "true", "yes"}
        from spend_app.sync import STREAM_BROKER
        from spend_app.setup_wizard import maybe_run_configured_spoke_sync

        errors: list[BaseException] = []
        timings: dict[str, float] = {}
        results: dict[str, dict] = {}
        # What the pass that ran wrote, by source and by profile lane; None when no pass ran.
        observed: dict[str, dict] | None = None
        began = time.perf_counter()
        pass_started(settings.database_path)
        # Every source runs on the first pass and after a refresh. Afterwards each one runs at
        # the cadence its own writes justify, so a quiet store is read every five minutes.
        planned = cadence.plan((), ()) if is_central else local_plan()
        if not is_central and not planned.due and worker is not None:
            # No IPC or worker wake-up for a heartbeat-only pass. The parent
            # still records freshness, syncs, runs maintenance and publishes.
            observed = {}
        elif not is_central and worker is not None:
            try:
                reply = worker.run_pass(only=planned.due)
                timings.update(reply.get("timings") or {})
                results.update(reply.get("results") or {})
                for source, summary in (reply.get("results") or {}).items():
                    if summary.get("written"):
                        try:
                            _after_source_written(source, settings)
                        except Exception:
                            pass
                if reply.get("errors"):
                    errors.append(RuntimeError("; ".join(reply["errors"])))
                observed = {**results, **(reply.get("lanes") or {})}
            except Exception as exc:
                errors.append(exc)
        elif not is_central:
            from spend_app.ingest import scheduled_pass

            lane_results: dict[str, dict] = {}
            with scheduled_pass():
                try:
                    from spend_app.db import compact_usage_keys_steps, migrate_usage_keys_step

                    migrate_usage_keys_step(settings.database_path)
                    compact_usage_keys_steps(settings.database_path)
                except Exception as exc:
                    errors.append(exc)
                try:
                    from spend_app.session_state import migrate_step

                    # Compresses the per-session dedup state that is still stored as text.
                    migrate_step(settings.database_path)
                except Exception as exc:
                    errors.append(exc)
                from spend_app.collector import run_profile_pass
                profile_errors: list[str] = []
                run_profile_pass(
                    settings, pricing, timings, results, profile_errors,
                    only=planned.due, lane_results=lane_results,
                )
                errors.extend(RuntimeError(message) for message in profile_errors)
                try:
                    _run_ingest_specs(
                        [
                            (spec, {})
                            for spec in REGISTRY
                            if spec.kind in {"local", "manual"} and spec.key in planned.due
                        ],
                        settings,
                        pricing,
                        timings=timings,
                        results=results,
                    )
                except Exception as exc:
                    errors.append(exc)
            # The runner isolates source failures, so every due source ran unless the pass itself gave up.
            observed = {**results, **lane_results}
        if observed is not None:
            cadence.observe(planned, observed)
            cadence.flush(settings.database_path)
        # A deferred source was not attempted: it spent no time and its last outcome still stands.
        for key in planned.deferred:
            if key in planned.sources:
                timings[key] = 0.0
        if scheduler.collection_stopping.is_set():
            return
        written = sum(int(summary.get("written") or 0) for summary in results.values() if isinstance(summary, dict))
        pass_finished(
            timings,
            _failed_sources(settings.database_path, timings),
            time.perf_counter() - began,
            database_path=settings.database_path,
            written=written,
            planned=planned,
            errored=bool(errors),
        )
        now_mono = time.monotonic()
        try:
            if prune_clock is None:
                prune_clock = PruneClock()
            prune_clock.after_pass(settings.database_path, now_mono)
        except Exception as exc:
            errors.append(exc)
        if not is_central and worker is None:
            in_process_passes += 1
            if in_process_passes == 1 or in_process_passes % collector._WORKER_TRIM_PASS_INTERVAL == 0:
                collector._trim_process_memory()
        if now_mono - last_maintenance_mono >= MAINTENANCE_INTERVAL_SECONDS:
            last_maintenance_mono = now_mono
            try:
                from spend_app.db import maintenance_checkpoint_and_optimize

                maintenance_checkpoint_and_optimize(settings.database_path, mode="PASSIVE")
            except Exception:
                logger.warning("Periodic SQLite WAL checkpoint/optimize failed", exc_info=True)
            try:
                from spend_app.db import maybe_create_verified_backup

                maybe_create_verified_backup(settings.database_path)
            except Exception:
                logger.warning("Periodic verified SQLite backup failed", exc_info=True)
            try:
                # Hub safety net: the central server runs no local passes, so
                # its (usually empty) compaction completes from here.
                from spend_app.db import compact_usage_keys_steps

                compact_usage_keys_steps(settings.database_path)
            except Exception:
                logger.warning("Periodic usage_keys compaction failed", exc_info=True)
            try:
                _run_usage_keys_reclaim(scheduler, settings.database_path)
            except Exception:
                logger.warning("Periodic usage_keys space reclaim failed", exc_info=True)
                try:
                    scheduler.resume_after_reclaim()
                except Exception:
                    pass
        if not is_central:
            maybe_run_configured_spoke_sync(settings, pricing)
        STREAM_BROKER.publish({"type": "ingest"})
        queue_warm_summaries()
        if errors:
            raise RuntimeError(f"{len(errors)} local ingest job(s) failed") from errors[0]

    def queue_warm_summaries() -> None:
        # Optional, replaceable work on the scheduler's bounded executor.
        # Never queue history simply because this computer is a hub.
        if os.getenv("BURNRATE_SUMMARY_PREWARM", "1") == "0" or os.getenv("BURNRATE_USAGE_ONLY") == "1":
            return
        pending = [item for item in recently_requested_summaries()
                   if item[0] in {"15m", "30m", "1h", "3h", "6h", "12h", "1d", "1w"}][:2]
        if not pending or scheduler.collection_stopping.is_set():
            return
        try:
            scheduler.add_job(
                lambda: warm_summaries(pending), "date", id="summary-prewarm",
                replace_existing=True, max_instances=1,
                misfire_grace_time=max(1, settings.local_ingest_interval_seconds),
            )
        except Exception:
            logger.debug("Skipping optional summary warm-up", exc_info=True)

    def warm_summaries(pending) -> None:
        clock = data_clock(settings.database_path, settings.local_ingest_interval_seconds)
        for window_key, tool in pending:
            if scheduler.collection_stopping.is_set():
                return
            try:
                aggregate_summary_cached(
                    database_path=settings.database_path,
                    pricing=pricing,
                    window_key=window_key,
                    tool=tool,
                    timezone=settings.timezone,
                    cache_threshold=settings.cache_hit_threshold,
                    cadence_seconds=settings.local_ingest_interval_seconds,
                    now=clock,
                )
            except Exception:
                continue

    scheduler.add_job(
        local_ingest_jobs,
        "interval",
        **local_ingest_interval,
        id="local-ingest",
        next_run_time=datetime.now(UTC) + timedelta(seconds=1),
    )

    def admin_jobs() -> None:
        if os.getenv("BURNRATE_CENTRAL_SERVER", "").strip().lower() in {"1", "true", "yes"}:
            return
        from spend_app.adapters.report_pages import reporting_window
        start, end = reporting_window(datetime.now(UTC))
        _run_ingest_specs([(spec, {}) for spec in REGISTRY.admin_ingest()], settings, pricing, {"start": start, "end": end})

    scheduler.add_job(
        admin_jobs,
        "interval",
        minutes=settings.admin_ingest_interval_minutes,
        id="provider-admin",
        coalesce=True,
        max_instances=1,
    )

    # The native usage utility needs collection and multi-computer sync only.
    # Existing deployments retain their configured dashboard/HUD jobs.
    if os.getenv("BURNRATE_USAGE_ONLY") == "1":
        return scheduler

    def subscription_job() -> None:
        initialize(settings.database_path)
        # Calendar decisions use the CONFIGURED timezone, never the system
        # date (Release A C15/A02).
        from zoneinfo import ZoneInfo

        from spend_app.timeutil import month_start as _month_start

        now_utc = datetime.now(UTC)
        today = now_utc.astimezone(ZoneInfo(settings.timezone)).date()
        month_begin = _month_start(now_utc, ZoneInfo(settings.timezone)).astimezone(ZoneInfo(settings.timezone)).date()
        with connect(settings.database_path) as connection:
            materialize_subscription_days(
                connection,
                start=month_begin,
                end=today + timedelta(days=40),
            )

    scheduler.add_job(
        subscription_job,
        "interval",
        minutes=settings.admin_ingest_interval_minutes,
        id="subscriptions",
        coalesce=True,
        max_instances=1,
    )

    poller_opts = {"coalesce": True, "max_instances": 1}
    scheduler.add_job(
        poll_quotas,
        "interval",
        seconds=settings.quota_poll_seconds,
        kwargs={"database_path": settings.database_path, "settings": settings, "pricing": pricing},
        id="quota-poll",
        next_run_time=datetime.now(UTC) + timedelta(seconds=3),
        misfire_grace_time=max(15, settings.quota_poll_seconds * 2),
        **poller_opts,
    )
    scheduler.add_job(
        poll_activity,
        "interval",
        seconds=settings.activity_poll_seconds,
        kwargs={"database_path": settings.database_path, "settings": settings, "pricing": pricing},
        id="activity",
        next_run_time=datetime.now(UTC) + timedelta(seconds=1),
        misfire_grace_time=max(10, settings.activity_poll_seconds * 2),
        **poller_opts,
    )
    from spend_app.attention_store import register
    register(scheduler, settings, pricing)
    from spend_app.capacity_forecast import register_forecast
    register_forecast(scheduler, settings)
    from spend_app import notify
    notify.register(scheduler, settings)
    return scheduler
