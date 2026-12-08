from __future__ import annotations

from collections.abc import Callable, Sequence
import concurrent.futures
from concurrent.futures import Future
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import math
import logging
import os
from pathlib import Path
import threading
import time as time_module

from spend_app.db import (
    connect,
    initialize,
    upsert_agent_run,
    upsert_quota,
    utc_now,
)
from spend_app.integration_policy import PolicyDenied
from spend_app.limits import (
    _antigravity_active_sessions,
    _antigravity_limits_uncached,
    _cached,
    _claude_active_sessions,
    _claude_desktop_limits_uncached,
    _claude_from_traycer_result,
    _claude_limits_uncached,
    _codex_active_sessions,
    _codex_limits,
    _deepseek_balance_uncached,
    _grok_active_sessions,
    _grok_limits_uncached,
    _muse_limits_uncached,
    _opencode_go_limits_uncached,
    _openrouter_credits_uncached,
    _traycer_activity,
    _traycer_profile_rate_limits,
    _zai_limits_uncached,
    _zcode_active_sessions,
)


UNAVAILABLE_UNIT = "unavailable"
LABEL_REASON_SEPARATOR = " \u2014 "
WEEKLY_MINUTES = 7 * 24 * 60
AGENT_LIVE_STATE = "live"
AGENT_NO_DATA_STATE = "no_data"
LOG = logging.getLogger("burnrate.quotas")
LIVE_STATE_ALIASES = frozenset({"live", "running"})
QUOTA_LIMIT_ORDER = {
    "claude-code": ("5h", "weekly", "weekly-fable"),
    "antigravity": ("gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly"),
    "opencode": ("5h", "weekly"),
    "muse": ("5h", "weekly"),
    "opencode-go": ("5h", "weekly", "monthly"),
    "openrouter": ("balance",),
}


def _is_codex_profile_key(
    provider_key: object, database_path: Path | str | None = None
) -> bool:
    if not isinstance(provider_key, str) or not provider_key or provider_key == "codex":
        return False
    if provider_key.startswith("codex-"):
        return True
    raw = database_path if database_path is not None else os.environ.get("SPEND_DATABASE_PATH")
    if not raw:
        return False
    db_path = Path(raw)
    try:
        db_path.stat()
    except OSError:
        return False
    try:
        import sqlite3
        from contextlib import closing
        from spend_app import profile_store

        with closing(sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            state = profile_store.load_config_if_present(db)
        if not state:
            return False
        return any(
            profile.key != "default" and (profile.tool_key or profile.key) == provider_key
            for profile in profile_store.profiles(state, provider="codex_local")
        )
    except Exception:
        return False


def _limit_order(provider_key: str) -> tuple[str, ...]:
    # Extra Claude account and OpenCode profile lanes order their windows like the default lane.
    if provider_key not in QUOTA_LIMIT_ORDER:
        from spend_app import claude_accounts, opencode_profiles

        if claude_accounts.is_account_key(provider_key):
            return QUOTA_LIMIT_ORDER["claude-code"]
        if opencode_profiles.is_profile_key(provider_key):
            return QUOTA_LIMIT_ORDER["opencode-go"]
    return QUOTA_LIMIT_ORDER.get(provider_key, ())


PRESSURE_GREEN = "#63c689"
PRESSURE_BLUE = "#78a8f8"
PRESSURE_AMBER = "#d9a441"
PRESSURE_RED = "#dc6c78"

PROVIDER_SOURCES = {
    "codex": "codex_local_telemetry",
    "claude-code": "traycer_profile",
    "grok": "traycer_profile",
    "opencode": "zai_quota_endpoint",
    "muse": "muse_quota_endpoint",
    "opencode-go": "opencode_go_usage_endpoint",
    "openrouter": "openrouter_credits_api",
    "deepseek": "deepseek_balance_api",
    "antigravity": "antigravity_local_rpc",
}
# Lanes that report an account balance from a key connected in BURNRATE.
BALANCE_SOURCES = ("openrouter", "deepseek")

REQUIRED_LIMITS: dict[str, tuple[tuple[str, str], ...]] = {
    "codex": (("weekly", "Codex weekly window"),),
    "claude-code": (("5h", "Claude 5-hour window"), ("weekly", "Claude weekly window")),
    "grok": (("weekly", "Grok Build weekly"),),
    "opencode": (("5h", "Z.AI 5-hour credits"), ("weekly", "Z.AI weekly credits")),
    "muse": (("5h", "Muse Code 5-hour window"), ("weekly", "Muse Code weekly window")),
    "openrouter": (("balance", "OpenRouter funds remaining"),),
    "antigravity": (
        ("gemini-weekly", "Antigravity Gemini models \u00b7 Weekly remaining"),
        ("gemini-5h", "Antigravity Gemini models \u00b7 Five-hour remaining"),
        ("3p-weekly", "Antigravity Claude/GPT models \u00b7 Weekly remaining"),
        ("3p-5h", "Antigravity Claude/GPT models \u00b7 Five-hour remaining"),
    ),
}


@dataclass(frozen=True)
class QuotaSample:
    provider_key: str
    limit_key: str
    label: str
    unit: str
    source: str
    used: float | None = None
    allowance: float | None = None
    pct: float | None = None
    resets_at: str | None = None
    is_payg: bool | None = None
    reason: str | None = None
    # Set when the provider answered 429: seconds the lane must wait (from
    # Retry-After when given). Never persisted; drives the lane back-off.
    throttle_seconds: float | None = None
    # Set when a probe timed out or failed transiently and should enter
    # exponential failure back-off. Never persisted.
    failed: bool = False
    observed_at: str | None = None
    pool_id: str | None = None
    scope: str | None = None


# Per-lane cadence in seconds as (active, idle). A lane is "active" while its
# tool produced a usage event within QUOTA_ACTIVITY_WINDOW_SECONDS. Local
# lanes cost nothing and refresh every tick; external endpoints publish no
# rate limits, so the active cadence caps them at 120 calls per hour and the
# idle cadence at 12.
LANE_CADENCE: dict[str, tuple[int, int]] = {
    "codex": (15, 15),
    "openrouter": (60, 300),
    "deepseek": (60, 300),
    "claude-code": (90, 300),  # 40/h: the OAuth usage endpoint 429s near 120/h with a ~1 h lockout (2026-09-02)
    "opencode": (30, 300),
    "muse": (30, 300),
    "opencode-go": (30, 300),
    "grok": (30, 300),
    "antigravity": (90, 300),
}
QUOTA_ACTIVITY_WINDOW_SECONDS = 300
THROTTLE_BACKOFF_MIN_SECONDS = 60
THROTTLE_BACKOFF_MAX_SECONDS = 3600  # long enough to honour a full-hour Retry-After
THROTTLED_STATUS = 429
FAILURE_BACKOFF_MIN_SECONDS = 30.0
FAILURE_BACKOFF_MAX_SECONDS = 600.0
QUOTA_LANE_TIMEOUT_SECONDS = 20.0
QUOTA_LANE_TIMEOUT_REASON = "Quota poll timed out for this lane; it will retry after backoff."
QUOTA_COLLECTION_FAILED_REASON = "Quota collection failed for this lane; it will retry on the next tick."
# A poll whose readings could not be saved (database locked) is retried this
# soon instead of waiting out the lane's whole interval.
RETRY_AFTER_FAILED_SAVE_SECONDS = 60


def lane_cadence(provider_key: str, cadence: dict[str, tuple[int, int]] | None = None) -> tuple[int, int]:
    from spend_app import claude_accounts, opencode_profiles

    table = LANE_CADENCE if cadence is None else cadence
    if provider_key not in table:
        if claude_accounts.is_account_key(provider_key):
            return table.get(claude_accounts.PRIMARY_KEY, (90, 300))
        if opencode_profiles.is_profile_key(provider_key):
            return table.get(opencode_profiles.PRIMARY_KEY, (30, 300))
        if _is_codex_profile_key(provider_key):
            return table.get("codex", (15, 15))
    return table.get(provider_key, (15, 15))


class QuotaLaneScheduler:
    """Decides per lane whether a tick should poll it, with 429 and failure back-off."""

    def __init__(self, cadence: dict[str, tuple[int, int]] | None = None, *, clock=None) -> None:
        self.cadence = dict(cadence or LANE_CADENCE)
        self._clock = clock or time_module.monotonic
        self._next_due: dict[str, float] = {}
        self._last_polled: dict[str, float] = {}
        self._backoff: dict[str, float] = {}
        self._failure_backoff: dict[str, float] = {}
        self._lock = threading.Lock()

    def lane_cadence(self, provider_key: str) -> tuple[int, int]:
        return lane_cadence(provider_key, self.cadence)

    def due(self, provider_key: str, *, active: bool = False) -> bool:
        active_interval: float | None = None
        if active:
            # Resolve cadence (which may inspect SQLite for custom profile keys)
            # outside self._lock so the lock only guards in-memory state.
            interval, _ = self.lane_cadence(provider_key)
            active_interval = float(interval)
        with self._lock:
            now = self._clock()
            due_at = self._next_due.get(provider_key, float("-inf"))
            if (
                active
                and active_interval is not None
                and provider_key not in self._backoff
                and provider_key not in self._failure_backoff
                and provider_key in self._last_polled
            ):
                due_at = min(due_at, self._last_polled[provider_key] + active_interval)
            return now >= due_at

    def backoff_seconds(self, provider_key: str) -> float:
        with self._lock:
            return self._backoff.get(provider_key, 0.0)

    def failure_backoff_seconds(self, provider_key: str) -> float | None:
        with self._lock:
            return self._failure_backoff.get(provider_key)

    def record_failure(self, provider_key: str, *, active: bool = False) -> float:
        """Apply exponential failure/timeout back-off without touching HTTP 429 back-off."""
        del active  # Reserved for cadence symmetry; failure back-off governs retry delay.
        with self._lock:
            now = self._clock()
            self._last_polled[provider_key] = now
            previous = self._failure_backoff.get(provider_key, 0.0)
            wait = min(
                max(FAILURE_BACKOFF_MIN_SECONDS, previous * 2.0),
                FAILURE_BACKOFF_MAX_SECONDS,
            )
            self._failure_backoff[provider_key] = wait
            self._next_due[provider_key] = now + wait
            return wait

    def record(
        self,
        provider_key: str,
        samples: Sequence[QuotaSample],
        *,
        active: bool,
        failed: bool = False,
    ) -> None:
        active_interval, idle_interval = self.lane_cadence(provider_key)
        interval = float(active_interval if active else idle_interval)
        throttles = [s.throttle_seconds for s in samples if s.throttle_seconds is not None]
        with self._lock:
            now = self._clock()
            self._last_polled[provider_key] = now
            if throttles:
                previous = self._backoff.get(provider_key, 0.0)
                wait = max(max(throttles), previous * 2, THROTTLE_BACKOFF_MIN_SECONDS)
                wait = max(max(throttles), min(wait, THROTTLE_BACKOFF_MAX_SECONDS))
                self._backoff[provider_key] = wait
                self._next_due[provider_key] = now + wait
            elif failed:
                previous = self._failure_backoff.get(provider_key, 0.0)
                wait = min(
                    max(FAILURE_BACKOFF_MIN_SECONDS, previous * 2.0),
                    FAILURE_BACKOFF_MAX_SECONDS,
                )
                self._failure_backoff[provider_key] = wait
                self._next_due[provider_key] = now + wait
            else:
                self._backoff.pop(provider_key, None)
                self._failure_backoff.pop(provider_key, None)
                self._next_due[provider_key] = now + interval

    def retry_soon(self, provider_key: str, seconds: float = RETRY_AFTER_FAILED_SAVE_SECONDS) -> None:
        """Make a lane due again shortly; used when its readings were not saved."""
        with self._lock:
            now = self._clock()
            self._last_polled[provider_key] = now
            self._next_due[provider_key] = now + float(seconds)

    def nudge(
        self,
        provider_key: str | None = None,
        *,
        reset_failure_backoff: bool = False,
    ) -> None:
        if provider_key:
            targets = [provider_key]
        else:
            with self._lock:
                targets = [
                    key
                    for key in dict.fromkeys(
                        [*self.cadence, *self._next_due, *self._last_polled, *self._failure_backoff]
                    )
                    if key
                ]
        # Resolve custom profile checks and lane cadences outside self._lock so
        # SQLite lookups never execute while the scheduler lock is held.
        immediate_keys: set[str] = set()
        active_intervals: dict[str, float] = {}
        for key in targets:
            if key in {"codex", "grok", "antigravity"} or _is_codex_profile_key(key):
                immediate_keys.add(key)
            else:
                active_interval, _ = self.lane_cadence(key)
                active_intervals[key] = float(active_interval)
        with self._lock:
            for key in targets:
                if not key or key in self._backoff:
                    continue
                if reset_failure_backoff:
                    had_failure_backoff = self._failure_backoff.pop(key, None) is not None
                else:
                    if key in self._failure_backoff:
                        # Automatic background nudges preserve exponential failure backoff.
                        continue
                    had_failure_backoff = False
                if had_failure_backoff or key in immediate_keys:
                    self._next_due[key] = float("-inf")
                elif key in self._last_polled:
                    self._next_due[key] = min(
                        self._next_due.get(key, float("-inf")),
                        self._last_polled[key] + active_intervals[key],
                    )


_DATABASE_LANES: dict[str, QuotaLaneScheduler] = {}
_DATABASE_LANES_LOCK = threading.Lock()

_IN_FLIGHT_POLLS: dict[tuple[str, str], tuple[Future, float]] = {}
_IN_FLIGHT_LOCK = threading.Lock()


def _effective_lane_timeout(lane_timeout: float | None) -> float:
    if lane_timeout is not None:
        value = float(lane_timeout)
        if math.isfinite(value) and value > 0:
            return value
    raw = os.getenv("BURNRATE_QUOTA_LANE_TIMEOUT_SECONDS", "").strip()
    if raw:
        try:
            parsed = float(raw)
            if math.isfinite(parsed) and parsed > 0:
                return parsed
        except ValueError:
            pass
    return float(QUOTA_LANE_TIMEOUT_SECONDS)


def _run_collector(collector: Callable[[], Sequence[QuotaSample]]) -> list[QuotaSample]:
    return list(collector())


def _submit_lane(
    flight_key: tuple[str, str],
    collector: Callable[[], Sequence[QuotaSample]],
    *,
    timeout: float = QUOTA_LANE_TIMEOUT_SECONDS,
) -> Future | None:
    """Run ``collector`` on a daemon thread, coalescing healthy in-flight polls.

    If an earlier poll for ``flight_key`` is still running within ``timeout``
    and has not already timed out, return its ``Future`` so overlapping callers
    share the result instead of falsely marking the lane timed out. If it has
    exceeded ``timeout`` or already timed out, return ``None`` without spawning
    a duplicate thread.
    """
    now_mono = time_module.monotonic()
    with _IN_FLIGHT_LOCK:
        existing = _IN_FLIGHT_POLLS.get(flight_key)
        if existing is not None:
            existing_fut, started_mono = existing
            if not existing_fut.done():
                if (
                    not getattr(existing_fut, "_burnrate_timed_out", False)
                    and (now_mono - started_mono) < timeout
                ):
                    return existing_fut
                return None
        future: Future = Future()
        entry = (future, now_mono)
        _IN_FLIGHT_POLLS[flight_key] = entry

    def _cleanup(
        _done_future: Future,
        key: tuple[str, str] = flight_key,
        expected: tuple[Future, float] = entry,
    ) -> None:
        with _IN_FLIGHT_LOCK:
            if _IN_FLIGHT_POLLS.get(key) is expected:
                _IN_FLIGHT_POLLS.pop(key, None)

    future.add_done_callback(_cleanup)

    def _worker() -> None:
        if not future.set_running_or_notify_cancel():
            return
        try:
            result = _run_collector(collector)
        except BaseException as exc:
            future.set_exception(exc)
        else:
            future.set_result(result)

    thread = threading.Thread(
        target=_worker,
        name=f"burnrate-quota-{flight_key[1]}",
        daemon=True,
    )
    try:
        thread.start()
    except BaseException as exc:
        future.set_exception(exc)
    return future


def nudge_quota_lanes(
    database_path: Path | str,
    provider_key: str | None = None,
    *,
    reset_failure_backoff: bool = False,
) -> None:
    """Wake due quota lanes and clear local telemetry caches when new activity/usage lands."""
    try:
        from spend_app import claude_accounts, opencode_profiles
        from spend_app.limits import _CACHE, _CACHE_LOCK

        # Compute all cache keys/prefixes (including any SQLite profile checks)
        # BEFORE acquiring _CACHE_LOCK so the lock only guards in-memory pops.
        exact_keys: list[str] = []
        prefixes: tuple[str, ...] = ()
        if provider_key is None:
            prefixes = ("codex_quota_poll:", "claude_account_poll:", "opencode_go_profile_poll:")
        elif provider_key == "codex" or _is_codex_profile_key(provider_key, database_path):
            prefixes = (f"codex_quota_poll:{provider_key}:",)
        elif claude_accounts.is_account_key(provider_key, database_path):
            exact_keys.append(f"claude_account_poll:{provider_key}")
        elif opencode_profiles.is_profile_key(provider_key, database_path):
            exact_keys.append(f"opencode_go_profile_poll:{provider_key}")
        if (
            provider_key in {None, "claude", "claude-code"}
            or (isinstance(provider_key, str) and provider_key.startswith("claude-code-"))
        ):
            exact_keys.append("claude_quota_poll")
        if provider_key in {None, "grok"}:
            exact_keys.append("grok_quota_poll")
        if provider_key in {None, "antigravity"}:
            exact_keys.append("antigravity_quota_poll")
        if provider_key in {None, "muse"}:
            exact_keys.append("muse_quota_poll")
        if provider_key in {None, "opencode-go"}:
            exact_keys.append("opencode_go_quota_poll")
        if provider_key in {None, "opencode", "zai"}:
            exact_keys.append("zai_quota_poll")
        if provider_key in {None, "deepseek"}:
            exact_keys.append("deepseek_balance_poll")

        with _CACHE_LOCK:
            if prefixes:
                for k in [k for k in _CACHE if k.startswith(prefixes)]:
                    _CACHE.pop(k, None)
            for k in exact_keys:
                _CACHE.pop(k, None)
    except Exception:
        pass
    db_key = str(Path(database_path).resolve())
    with _DATABASE_LANES_LOCK:
        scheduler = _DATABASE_LANES.get(db_key)
    if scheduler is not None:
        scheduler.nudge(provider_key, reset_failure_backoff=reset_failure_backoff)


def _recent_active_tools_and_runs(
    database_path: Path, moment: datetime
) -> tuple[set[str], list[str], set[str], set[str]]:
    """Single read-only lookup of tools, live runs, and extra profile keys."""
    if not database_path.exists():
        return set(), [], set(), set()
    from spend_app import profile_store
    from spend_app.db import connect_readonly
    from spend_app.timeutil import epoch_micros

    since_dt = moment - timedelta(seconds=QUOTA_ACTIVITY_WINDOW_SECONDS)
    since_iso = since_dt.isoformat().replace("+00:00", "Z")
    since_us = epoch_micros(since_dt)
    active_tools: set[str] = set()
    live_run_ids: list[str] = []
    extra_opencode_keys: set[str] = set()
    extra_claude_keys: set[str] = set()
    with connect_readonly(database_path) as connection:
        for table in ("usage_events", "unpriced_usage_events"):
            for (tool_key,) in connection.execute(
                f"SELECT DISTINCT +tool_key FROM {table} "
                "WHERE occurred_epoch_us IS NOT NULL AND occurred_epoch_us >= ?",
                (since_us,),
            ):
                if tool_key:
                    active_tools.add(str(tool_key))
        for (run_id,) in connection.execute(
            "SELECT id FROM agent_runs WHERE lower(state) IN ('live', 'running') AND last_seen_at >= ?",
            (since_iso,),
        ):
            if run_id:
                live_run_ids.append(str(run_id))
        try:
            state = profile_store.load_config_if_present(connection)
        except Exception:
            state = None
        if state:
            for profile in profile_store.profiles(state, provider="opencode_local"):
                if profile.key != "default":
                    extra_opencode_keys.add(profile.tool_key or profile.key)
            for profile in profile_store.profiles(state, provider="claude_local"):
                if profile.key != "default":
                    extra_claude_keys.add(profile.tool_key or profile.key)
    return active_tools, live_run_ids, extra_opencode_keys, extra_claude_keys


def _provider_active_from_snapshot(
    database_path: Path | str,
    provider_key: str,
    *,
    moment: datetime,
    active_tools: set[str],
    live_run_ids: list[str],
    extra_opencode_keys: set[str],
    extra_claude_keys: set[str],
) -> bool:
    from spend_app import claude_accounts, opencode_profiles

    if (
        provider_key not in {opencode_profiles.PRIMARY_KEY, "opencode"}
        and (provider_key.startswith(opencode_profiles.PREFIX) or provider_key in extra_opencode_keys)
    ):
        profile = opencode_profiles.profile_for_key(provider_key, database_path=database_path)
        stamps = []
        for path in ((profile.database, profile.database.with_name(profile.database.name + "-wal")) if profile else ()):
            try:
                stamps.append(path.stat().st_mtime)
            except OSError:
                pass
        modified = max(stamps, default=None)
        if modified is not None and moment.timestamp() - modified <= QUOTA_ACTIVITY_WINDOW_SECONDS:
            return True
    if (
        provider_key != claude_accounts.PRIMARY_KEY
        and (provider_key.startswith(claude_accounts.PREFIX) or provider_key in extra_claude_keys)
    ):
        account = claude_accounts.account_for_key(provider_key, database_path=database_path)
        try:
            modified = account.state_path.stat().st_mtime if account else None
        except OSError:
            modified = None
        if modified is not None and moment.timestamp() - modified <= QUOTA_ACTIVITY_WINDOW_SECONDS:
            return True
    tool_keys = ("opencode", "zcode") if provider_key == "opencode" else (provider_key,)
    if any(tk in active_tools for tk in tool_keys):
        return True
    run_prefixes = {
        "codex": ("codex:",),
        "claude-code": ("claude:",),
        "grok": ("grok:",),
        "opencode": ("zcode:", "opencode:"),
        "antigravity": ("antigravity:",),
    }.get(provider_key, ())
    if run_prefixes and any(rid.startswith(run_prefixes) for rid in live_run_ids):
        return True
    return False


def lane_is_active(database_path: Path | str, provider_key: str, *, now: datetime | None = None) -> bool:
    """True when the lane's tool produced usage or has a live agent within the activity window."""
    moment = now or datetime.now(UTC)
    db_path = Path(database_path)
    active_tools, live_run_ids, extra_opencode_keys, extra_claude_keys = _recent_active_tools_and_runs(db_path, moment)
    return _provider_active_from_snapshot(
        database_path,
        provider_key,
        moment=moment,
        active_tools=active_tools,
        live_run_ids=live_run_ids,
        extra_opencode_keys=extra_opencode_keys,
        extra_claude_keys=extra_claude_keys,
    )


def _apply_throttle(samples: list[QuotaSample], payload: dict) -> list[QuotaSample]:
    if not isinstance(payload, dict) or payload.get("httpStatus") != THROTTLED_STATUS:
        return samples
    wait = float(payload.get("retryAfterSeconds") or THROTTLE_BACKOFF_MIN_SECONDS)
    throttled = []
    for sample in samples:
        reason = sample.reason or "Quota source is unavailable."
        throttled.append(
            replace(
                sample,
                reason=f"{reason} Provider rate-limited this lane (HTTP 429); polling backs off.",
                throttle_seconds=wait,
            )
        )
    return throttled


def _apply_poll_failure(samples: list[QuotaSample], payload: dict) -> list[QuotaSample]:
    if not isinstance(payload, dict) or not payload.get("timedOut"):
        return samples
    return [replace(sample, failed=True) for sample in samples]


@dataclass(frozen=True)
class AgentRunRecord:
    id: str
    name: str
    model_key: str | None
    state: str
    started_at: str
    last_seen_at: str


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _window_reset(window: dict) -> str | None:
    reset = window.get("resetAt")
    return normalize_reset(reset) if reset else None


def normalize_reset(value: object) -> str | None:
    """Keep a provider reset time at whole-second precision.

    Anthropic's OAuth usage endpoint returns ``resets_at`` with a different
    microsecond fraction on every call (server clock noise around a fixed
    minute boundary). Persisting that jitter made every 90-second poll look
    like a changed value, so the dedup never matched and a new quota row was
    written each poll. The reset instant itself is unchanged.
    """
    if not value:
        return None
    text = str(value)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    # Round to the nearest second: the observed jitter straddles the second
    # boundary (\u2026:59.9 and \u2026:00.1 for the same reset), so flooring would
    # still flap and would display a :59 reset as the previous minute.
    rounded = (parsed.astimezone(UTC) + timedelta(microseconds=500_000)).replace(microsecond=0)
    return rounded.isoformat().replace("+00:00", "Z")


def _windows_by_key(payload: dict) -> dict[str, dict]:
    return {
        str(window.get("key")): window
        for window in payload.get("windows") or []
        if isinstance(window, dict) and window.get("key")
    }


def _unavailable(
    provider_key: str,
    limit_key: str,
    label: str,
    source: str,
    reason: str | None,
) -> QuotaSample:
    return QuotaSample(
        provider_key=provider_key,
        limit_key=limit_key,
        label=label,
        unit=UNAVAILABLE_UNIT,
        source=source,
        reason=reason or "Quota source is unavailable.",
    )


def _observation_to_store(sample: QuotaSample) -> str | None:
    """When ``sample``'s reading was taken, for the lanes that store it with the row.

    Codex is not one of them: its observation stays in its verified record
    (``codex_quota.save_metadata``) and is shown only once the pool's identity
    checks out.
    """
    from spend_app import reading_age

    if sample.unit == UNAVAILABLE_UNIT or not reading_age.tracked(sample.provider_key):
        return None
    return reading_age.canonical(sample.observed_at)


def _replaces_stored_time(observed_at: str | None, stored: object, polled_at: str) -> bool:
    """True when a re-read row should take ``observed_at`` as the time its reading was taken.

    That is when the row has none yet or an earlier one. It is also when the
    stored one is dated after this poll, which a clock that ran fast and was
    put right leaves behind, and the new one is not: a time that cannot be
    believed must not block one that can.
    """
    from spend_app import reading_age
    from spend_app.timeutil import parse_utc

    new, old, poll = parse_utc(observed_at), parse_utc(stored), parse_utc(polled_at)
    if new is None:
        return False
    if old is None or new > old:
        return True
    tolerance = reading_age.CLOCK_TOLERANCE
    return poll is not None and old - poll > tolerance and new - poll <= tolerance


def unavailable_samples(
    provider_key: str,
    reason: str,
    *,
    source: str | None = None,
) -> list[QuotaSample]:
    tag = source or PROVIDER_SOURCES.get(provider_key, "unavailable")
    return [
        _unavailable(provider_key, limit_key, label, tag, reason)
        for limit_key, label in REQUIRED_LIMITS.get(provider_key, ())
    ]


def claude_quota_samples(
    payload: dict, *, source: str, provider_key: str = "claude-code", name: str = "Claude"
) -> list[QuotaSample]:
    exact = payload.get("status") == "exact"
    detail = str(payload.get("detail") or "Claude provider quota is unavailable.")
    windows = _windows_by_key(payload)
    # When the source took this reading. A cached reading can be days old, so the
    # time travels with every window of it instead of being replaced by the poll time.
    observed_at = payload.get("observedAt") if isinstance(payload.get("observedAt"), str) else None
    samples: list[QuotaSample] = []
    for limit_key, label, missing_reason in (
        ("5h", f"{name} 5-hour window", "Claude quota omitted the 5-hour percentage."),
        ("weekly", f"{name} weekly window", "Claude quota omitted the weekly percentage."),
    ):
        window = windows.get(limit_key) if exact else None
        used_pct = _number(window.get("usedPct")) if isinstance(window, dict) else None
        if used_pct is None:
            samples.append(
                _unavailable(
                    provider_key,
                    limit_key,
                    label,
                    source,
                    detail if not exact else missing_reason,
                )
            )
            continue
        samples.append(
            QuotaSample(
                provider_key=provider_key,
                limit_key=limit_key,
                label=label,
                unit="pct",
                source=source,
                pct=max(0.0, used_pct),
                resets_at=_window_reset(window),
                observed_at=observed_at,
            )
        )
    if exact:
        for window in payload.get("windows") or []:
            if not isinstance(window, dict):
                continue
            limit_key = str(window.get("key") or "").strip()
            if not limit_key.startswith("weekly-"):
                continue
            used_pct = _number(window.get("usedPct"))
            if used_pct is None:
                continue
            raw_label = str(window.get("label") or "").strip()
            if raw_label.lower().startswith("weekly · "):
                model_label = raw_label[len("Weekly · "):].strip()
                label = f"{name} {model_label} weekly" if model_label else f"{name} weekly model"
            elif raw_label:
                label = raw_label if raw_label.lower().startswith(name.lower()) else f"{name} {raw_label}"
            else:
                suffix = limit_key[len("weekly-"):].replace("-", " ").title()
                label = f"{name} {suffix} weekly"
            samples.append(
                QuotaSample(
                    provider_key=provider_key,
                    limit_key=limit_key,
                    label=label,
                    unit="pct",
                    source=source,
                    pct=max(0.0, used_pct),
                    resets_at=_window_reset(window),
                    observed_at=observed_at,
                )
            )
    return samples


def _pct_window_samples(
    provider_key: str,
    payload: dict,
    windows_spec: Sequence[tuple[str, str]],
    *,
    source: str,
    unavailable_detail: str,
    missing_template: str,
) -> list[QuotaSample]:
    exact = payload.get("status") == "exact"
    detail = str(payload.get("detail") or unavailable_detail)
    windows = _windows_by_key(payload)
    samples: list[QuotaSample] = []
    for limit_key, label in windows_spec:
        window = windows.get(limit_key) if exact else None
        used_pct = _number(window.get("usedPct")) if isinstance(window, dict) else None
        if used_pct is None:
            samples.append(
                _unavailable(
                    provider_key,
                    limit_key,
                    label,
                    source,
                    detail if not exact else missing_template.format(label=label),
                )
            )
            continue
        samples.append(
            QuotaSample(
                provider_key=provider_key,
                limit_key=limit_key,
                label=label,
                unit="pct",
                source=source,
                pct=max(0.0, used_pct),
                resets_at=_window_reset(window),
            )
        )
    return samples


def grok_quota_samples(payload: dict, *, source: str) -> list[QuotaSample]:
    return _pct_window_samples(
        "grok",
        payload,
        (("weekly", "Grok Build weekly"),),
        source=source,
        unavailable_detail="Grok Build provider quota is unavailable.",
        missing_template="Grok Build quota omitted the weekly percentage.",
    )


def antigravity_quota_samples(payload: dict, *, source: str) -> list[QuotaSample]:
    return _pct_window_samples(
        "antigravity",
        payload,
        REQUIRED_LIMITS["antigravity"],
        source=source,
        unavailable_detail="Antigravity local model quota is unavailable.",
        missing_template="Antigravity RPC omitted the {label} pool.",
    )


def codex_quota_samples(
    payload: dict,
    *,
    source: str,
    now: datetime | None = None,
    provider_key: str = "codex",
) -> list[QuotaSample]:
    label = "Codex weekly window"
    if payload.get("status") != "exact" or payload.get("poolId") != "codex":
        if provider_key != "codex":
            return []
        return [
            _unavailable(
                provider_key,
                "weekly",
                label,
                source,
                str(payload.get("detail") or "No local rate-limit snapshot was found."),
            )
        ]
    weekly = None
    for window in payload.get("windows") or []:
        minutes = window.get("windowMinutes") if isinstance(window, dict) else None
        if isinstance(minutes, (int, float)) and not isinstance(minutes, bool) and float(minutes) == WEEKLY_MINUTES:
            weekly = window
            break
    used_pct = _number(weekly.get("usedPct")) if isinstance(weekly, dict) else None
    from spend_app.codex_quota import freshness_reason
    reason = freshness_reason(payload.get("observedAt"), _window_reset(weekly) if weekly else None, now or datetime.now(UTC))
    if used_pct is None or not 0 <= used_pct <= 100 or reason or not payload.get("scope"):
        if provider_key != "codex":
            return []
        return [
            _unavailable(
                provider_key,
                "weekly",
                label,
                source,
                reason or "The local Codex snapshot had no verified weekly rate-limit window/scope.",
            )
        ]
    return [
        QuotaSample(
            provider_key=provider_key,
            limit_key="weekly",
            label=label,
            unit="pct",
            source=source,
            pct=used_pct,
            resets_at=_window_reset(weekly),
            observed_at=payload["observedAt"],
            pool_id="codex",
            scope=payload["scope"],
        )
    ]


def muse_quota_samples(payload: dict, *, source: str) -> list[QuotaSample]:
    return _pct_window_samples(
        "muse",
        payload,
        REQUIRED_LIMITS["muse"],
        source=source,
        unavailable_detail="Muse Code quota is unavailable.",
        missing_template="Muse Code quota endpoint omitted the {label} window.",
    )


# Not a required lane: a computer without a Go subscription shows no Go card.
OPENCODE_GO_WINDOWS = (
    ("5h", "OpenCode Go 5-hour window"),
    ("weekly", "OpenCode Go weekly window"),
    ("monthly", "OpenCode Go monthly window"),
)


def opencode_go_quota_samples(payload: dict, *, source: str, provider_key: str = "opencode-go") -> list[QuotaSample]:
    # No consent, no Go subscription, or nothing reported: no card at all.
    if payload.get("status") in {"absent", "unavailable"}:
        return []
    return _pct_window_samples(
        provider_key,
        payload,
        OPENCODE_GO_WINDOWS,
        source=source,
        unavailable_detail="OpenCode Go usage is unavailable.",
        missing_template="OpenCode Go omitted the {label}.",
    )


def zai_quota_samples(payload: dict, *, source: str) -> list[QuotaSample]:
    exact = payload.get("status") == "exact"
    detail = str(payload.get("detail") or "Z.AI quota is unavailable.")
    windows = _windows_by_key(payload)
    samples: list[QuotaSample] = []
    for limit_key, label in REQUIRED_LIMITS["opencode"]:
        window = windows.get(limit_key) if exact else None
        used_pct = _number(window.get("usedPct")) if isinstance(window, dict) else None
        if used_pct is None:
            samples.append(
                _unavailable(
                    "opencode",
                    limit_key,
                    label,
                    source,
                    detail if not exact else f"The Z.AI quota endpoint omitted the {label} window.",
                )
            )
            continue
        samples.append(
            QuotaSample(
                provider_key="opencode",
                limit_key=limit_key,
                label=label,
                unit="credits",
                source=source,
                used=_number(window.get("used")),
                allowance=_number(window.get("limit")),
                pct=max(0.0, used_pct),
                resets_at=_window_reset(window),
            )
        )
    return samples


def openrouter_quota_samples(
    *,
    collector: Callable[[], dict] | None = None,
) -> list[QuotaSample]:
    payload = (collector or _openrouter_credits_uncached)()
    windows = _windows_by_key(payload)
    balance = windows.get("balance") if payload.get("status") == "exact" else None
    remaining = _number(balance.get("remainingUsd")) if balance else None
    if remaining is None:
        samples = [
            QuotaSample(
                provider_key="openrouter",
                limit_key="balance",
                label="OpenRouter funds remaining",
                unit=UNAVAILABLE_UNIT,
                source="openrouter_credits_api",
                is_payg=True,
                reason=str(payload.get("detail") or "OpenRouter account balance is unavailable."),
            )
        ]
    else:
        samples = [
            QuotaSample(
                provider_key="openrouter",
                limit_key="balance",
                label="OpenRouter funds remaining",
                unit="usd",
                source="openrouter_credits_api",
                used=remaining,
                is_payg=True,
            )
        ]
    return _apply_throttle(samples, payload)


DEEPSEEK_BALANCE_LABEL = "DeepSeek funds remaining"


def deepseek_quota_samples(payload: dict, *, source: str = "deepseek_balance_api") -> list[QuotaSample]:
    # No connected key: no card at all, as for a computer without DeepSeek.
    if payload.get("status") == "absent":
        return []
    windows = _windows_by_key(payload)
    balance = windows.get("balance") if payload.get("status") == "exact" else None
    remaining = _number(balance.get("remainingUsd")) if balance else None
    if remaining is None:
        return [
            QuotaSample(
                provider_key="deepseek",
                limit_key="balance",
                label=DEEPSEEK_BALANCE_LABEL,
                unit=UNAVAILABLE_UNIT,
                source=source,
                is_payg=True,
                reason=str(payload.get("detail") or "DeepSeek account balance is unavailable."),
            )
        ]
    return [
        QuotaSample(
            provider_key="deepseek",
            limit_key="balance",
            label=DEEPSEEK_BALANCE_LABEL,
            unit="usd",
            source=source,
            used=remaining,
            is_payg=True,
        )
    ]


def _copy_quota_resets(primary: dict, donor: dict | None) -> dict:
    """Copy a real reset onto a matching 5h or weekly window.

    Desktop history has no reset of its own. A timestamp is attached only
    when another source already read in this collection has one for the same
    window. Percentages stay with ``primary``. Nothing is invented when the
    donor has no reset, or when desktop is the only source.
    """
    if not isinstance(donor, dict) or donor.get("status") != "exact":
        return primary
    donated: dict[str, str] = {}
    for window in donor.get("windows") or []:
        if not isinstance(window, dict):
            continue
        key = window.get("key")
        reset = window.get("resetAt")
        if key in {"5h", "weekly"} and reset:
            donated[str(key)] = reset
    if not donated:
        return primary
    windows = []
    for window in primary.get("windows") or []:
        if not isinstance(window, dict):
            windows.append(window)
            continue
        key = window.get("key")
        if window.get("resetAt") or key not in donated:
            windows.append(window)
            continue
        windows.append({**window, "resetAt": donated[str(key)]})
    return {**primary, "windows": windows}


def _claude_reset_donor() -> dict | None:
    """Traycer, then Claude Code's cached usage.

    Used only to borrow resets. A successful Traycer payload is not replaced
    by the cache, even when Traycer's resets are empty.
    """
    try:
        return _claude_from_traycer_result(_traycer_profile_rate_limits("claude"))
    except Exception:
        payload = _claude_limits_uncached()
    if isinstance(payload, dict) and payload.get("status") == "exact":
        return payload
    return None


def _claude_quota_collector() -> list[QuotaSample]:
    def load() -> tuple[dict, str]:
        # Desktop history still wins the percentages. It does not win by
        # erasing a reset another source in this same collection already has.
        try:
            desktop = _claude_desktop_limits_uncached()
        except Exception:
            desktop = None
        # Claude Code's own cached reading (no network, no sign-in) wins when
        # it is newer than Claude Desktop's history, which has no resets.
        cached = _claude_limits_uncached()
        cached_at = str(cached.get("observedAt") or "")
        if cached.get("status") == "exact" and cached_at and (
                desktop is None or cached_at >= str(desktop.get("observedAt") or "")):
            return cached, "claude_code_cache"
        if desktop is None:
            try:
                return _claude_from_traycer_result(_traycer_profile_rate_limits("claude")), "traycer_profile"
            except TimeoutError as exc:
                return {
                    **cached,
                    "status": "error",
                    "timedOut": True,
                    "detail": (
                        "Experimental Traycer CLI profile-rate-limits Claude quota lookup "
                        f"timed out ({type(exc).__name__}); it will retry after backoff."
                    ),
                }, "traycer_profile"
            except Exception:
                return cached, "claude_code_cache"
        return _copy_quota_resets(desktop, _claude_reset_donor()), "claude_desktop_history"

    # The lane scheduler owns the cadence; the short cache only coalesces a
    # poll with a concurrent compatibility /limits read.
    payload, source = _cached("claude_quota_poll", 10, load)
    samples = _apply_poll_failure(claude_quota_samples(payload, source=source), payload)
    return _apply_throttle(samples, payload)


def _profile_location_unchanged(profile_or_path, provider: str) -> bool:
    from spend_app import profile_store
    from spend_app.connection_paths import is_junction
    from spend_app.providers import REGISTRY

    spec = REGISTRY.get(provider)
    conn_spec = spec.connection if spec is not None else None
    if conn_spec is None:
        return False
    raw = getattr(profile_or_path, "location", profile_or_path)
    if isinstance(raw, Path):
        raw = str(raw)
    if not isinstance(raw, str) or not raw.strip():
        return False
    if provider == "codex_local":
        raw = raw.strip().replace("\\", "/").removesuffix("/**/*.jsonl")
        target = profile_store.Profile(
            provider=provider,
            key=getattr(profile_or_path, "key", "extra"),
            name=getattr(profile_or_path, "name", "Extra"),
            location=raw,
            origin=getattr(profile_or_path, "origin", "manual"),
            enabled=getattr(profile_or_path, "enabled", True),
            revision=getattr(profile_or_path, "revision", 1),
            account_digest=getattr(profile_or_path, "account_digest", None),
            tool_key=getattr(profile_or_path, "tool_key", None),
        )
    else:
        target = (
            profile_or_path
            if isinstance(profile_or_path, profile_store.Profile)
            else profile_store.Profile(
                provider=provider,
                key="extra",
                name="Extra",
                location=raw,
                origin="manual",
                enabled=True,
                revision=1,
                account_digest=None,
                tool_key=None,
            )
        )
    if profile_store.location_unchanged(target, conn_spec):
        if provider == "claude_local":
            folder = profile_store._claude_folder_from_location(raw)
            if folder is not None:
                state_path = folder / ".claude.json"
                if state_path.is_symlink() or is_junction(state_path):
                    return False
        elif provider == "opencode_local":
            from spend_app import opencode_profiles

            db_path = opencode_profiles._database_from_location(raw)
            if db_path is not None:
                for path in (db_path.parent, db_path, db_path.parent / "auth.json"):
                    if path.is_symlink() or is_junction(path):
                        return False
        return True
    if provider == "claude_local":
        loc_path = Path(raw.strip()).expanduser()
        if (
            loc_path.name.lower() in {"projects", "transcripts"}
            and not loc_path.exists()
            and not loc_path.is_symlink()
            and not is_junction(loc_path)
        ):
            folder = profile_store._claude_folder_from_location(raw)
            if folder is not None:
                folder_profile = profile_store.Profile(
                    provider=provider,
                    key=target.key,
                    name=target.name,
                    location=str(folder),
                    origin=target.origin,
                    enabled=target.enabled,
                    revision=target.revision,
                    account_digest=target.account_digest,
                    tool_key=target.tool_key,
                )
                if profile_store.location_unchanged(folder_profile, conn_spec):
                    state_path = folder / ".claude.json"
                    return not (state_path.is_symlink() or is_junction(state_path))
    return False


def _claude_account_collector(account, *, store_profile=None) -> Callable[[], list[QuotaSample]]:
    """Quota for one extra Claude Code account: its own cached usage, its own lane."""
    from spend_app.connection_paths import is_junction
    from spend_app.limits import claude_account_limits

    def collect() -> list[QuotaSample]:
        if not _profile_location_unchanged(store_profile or account.config_dir, "claude_local"):
            return []
        if account.state_path.is_symlink() or is_junction(account.state_path):
            return []
        payload, source = _cached(f"claude_account_poll:{account.key}", 10, lambda: claude_account_limits(account))
        if (
            payload.get("status") in {"absent", "unavailable"}
            and payload.get("throttleSeconds") is None
            and payload.get("httpStatus") != THROTTLED_STATUS
        ):
            return []
        # Window labels match the default lane; the card names the account.
        samples = claude_quota_samples(payload, source=source, provider_key=account.key)
        return _apply_throttle(samples, payload)

    return collect


def _grok_quota_collector() -> list[QuotaSample]:
    # Local CLI billing snapshot first (no network); Traycer profile otherwise.
    payload = _cached("grok_quota_poll", 10, _grok_limits_uncached)
    source = str(payload.get("source") or "traycer_profile")
    samples = _apply_poll_failure(grok_quota_samples(payload, source=source), payload)
    return _apply_throttle(samples, payload)


def _collect(name: str, ttl: int, loader: Callable[[], dict], builder, source: str) -> list[QuotaSample]:
    payload = _cached(name, ttl, loader)
    return _apply_throttle(builder(payload, source=source), payload)


def _opencode_profile_collector(profile, *, store_profile=None) -> Callable[[], list[QuotaSample]]:
    """Go quota for one extra OpenCode profile: its own stored key, its own lane."""
    from spend_app.connection_paths import is_junction

    def collect() -> list[QuotaSample]:
        if not _profile_location_unchanged(store_profile or profile.database, "opencode_local"):
            return []
        for path in (profile.database.parent, profile.database, profile.database.parent / "auth.json"):
            if path.is_symlink() or is_junction(path):
                return []
        # Window labels match the default lane; the card names the profile.
        return _collect(
            f"opencode_go_profile_poll:{profile.key}",
            10,
            lambda: _opencode_go_limits_uncached(profile.database, provider_key=profile.key),
            lambda payload, *, source: opencode_go_quota_samples(payload, source=source, provider_key=profile.key),
            "opencode_go_usage_endpoint",
        )

    return collect


def _codex_quota_collector(
    database_path,
    *,
    root: Path | None = None,
    provider_key: str = "codex",
    store_profile=None,
):
    from spend_app.codex_quota import current_scope, unresolved_scope
    if store_profile is not None:
        if not _profile_location_unchanged(store_profile, "codex_local"):
            return []
    elif root is not None and not _profile_location_unchanged(root, "codex_local"):
        return []
    lane_scope = unresolved_scope(root) if root is not None else current_scope()
    key = f"codex_quota_poll:{provider_key}:{Path(database_path).resolve()}:{lane_scope}"
    loader = _codex_limits if root is None and provider_key == "codex" else (lambda r=root, k=provider_key: _codex_limits(r, key=k))
    return _collect(
        key,
        10,
        loader,
        lambda payload, *, source: codex_quota_samples(payload, source=source, provider_key=provider_key),
        "codex_local_telemetry",
    )


def _enabled_store_profiles(database_path: Path | str):
    from spend_app import profile_store

    return profile_store.enabled_profiles(database_path)


def _default_profile_digest(profile) -> str | None:
    if profile.account_digest:
        return profile.account_digest
    if not profile.location:
        return None
    from spend_app import profile_detect, profile_store

    if profile.provider == "claude_local":
        return profile_store._claude_digest_for_location(profile.location, is_default=True)
    if profile.provider == "codex_local":
        loc = Path(str(profile.location).replace("\\", "/").removesuffix("/**/*.jsonl")).expanduser()
        folder = loc.parent if loc.name.lower() == "sessions" else loc
        return profile_detect._codex_account_digest(folder / "auth.json")
    if profile.provider == "opencode_local":
        loc = Path(profile.location).expanduser()
        digests = profile_detect._opencode_key_digests(loc, {}, is_default=False)
        return digests[0] if digests else None
    return None


def _resolve_profile_lanes(
    database_path: Path | str,
) -> tuple[dict[str, Callable[[], list[QuotaSample]]], dict[str, dict[str, str]]]:
    from spend_app import claude_accounts, opencode_profiles, profile_detect, profile_store
    from spend_app.connection_paths import identity
    from spend_app.limits import _opencode_go_keys

    profiles = _enabled_store_profiles(database_path)
    accounts_by_folder: dict[str, claude_accounts.ClaudeAccount] = {}
    for account in claude_accounts.extra_accounts():
        try:
            accounts_by_folder[identity(account.config_dir)] = account
        except Exception:
            pass

    collectors: dict[str, Callable[[], list[QuotaSample]]] = {}
    shared: dict[str, dict[str, str]] = {}

    for provider in ("claude_local", "opencode_local", "codex_local"):
        prov_profiles = sorted(
            (profile for profile in profiles if profile.provider == provider),
            key=lambda profile: 0 if profile.key == "default" else 1,
        )
        seen_digests: dict[str, tuple[str, str]] = {}
        for profile in prov_profiles:
            if profile.key == "default":
                owner_key = profile.tool_key or profile_store.DEFAULT_TOOL_KEYS[provider]
                owner_name = profile.name or "Default"
                live_digest = profile_detect.current_account_digest(
                    provider, profile.location, is_default=True
                )
                digest = (
                    live_digest
                    if live_digest is not None
                    else _default_profile_digest(profile)
                )
                if digest:
                    seen_digests[digest] = (owner_key, owner_name)
                continue

            tool_key = profile.tool_key or profile.key
            if not tool_key:
                continue
            if not _profile_location_unchanged(profile, provider):
                continue
            live_digest = profile_detect.current_account_digest(
                provider, profile.location, is_default=False
            )
            digest = live_digest if live_digest is not None else profile.account_digest

            if provider == "claude_local":
                folder = profile_store._claude_folder_from_location(profile.location)
                matched = None
                if folder is not None:
                    try:
                        matched = accounts_by_folder.get(identity(folder))
                    except Exception:
                        matched = None
                if matched is not None:
                    if not digest and matched.account_uuid:
                        digest = profile_store._sha256_hex(matched.account_uuid)
                    account = claude_accounts.ClaudeAccount(
                        key=tool_key,
                        label=profile.name or matched.label,
                        config_dir=matched.config_dir,
                        state_path=matched.state_path,
                        account_uuid=matched.account_uuid,
                        plan=matched.plan,
                    )
                elif folder is not None:
                    state_path = folder / ".claude.json"
                    state = claude_accounts.read_state(state_path) if state_path.is_file() else {}
                    uid = claude_accounts.account_uuid(state)
                    if uid:
                        digest = digest or profile_store._sha256_hex(uid)
                        slug = tool_key[len(claude_accounts.PREFIX):] if tool_key.startswith(claude_accounts.PREFIX) else claude_accounts.slug_for(folder)
                        account = claude_accounts.ClaudeAccount(
                            key=tool_key,
                            label=profile.name or claude_accounts.label_for(slug),
                            config_dir=folder,
                            state_path=state_path,
                            account_uuid=uid,
                            plan=claude_accounts.plan_name(state),
                        )
                    elif digest:
                        account = claude_accounts.ClaudeAccount(
                            key=tool_key,
                            label=profile.name or tool_key,
                            config_dir=folder,
                            state_path=state_path,
                            account_uuid="",
                            plan=None,
                        )
                    else:
                        continue
                else:
                    continue

                if _record_shared_digest(seen_digests, shared, digest, tool_key, profile.name or account.label or tool_key):
                    continue
                collectors[tool_key] = _claude_account_collector(account, store_profile=profile)

            elif provider == "opencode_local":
                if not profile.location:
                    continue
                db_path = opencode_profiles._database_from_location(profile.location)
                if db_path is None:
                    continue
                if db_path.is_file() and not digest and not _opencode_go_keys(db_path):
                    continue
                if _record_shared_digest(seen_digests, shared, digest, tool_key, profile.name or tool_key):
                    continue
                data_dir = db_path.parent.parent if db_path.parent.name == "opencode" else db_path.parent
                oc_profile = opencode_profiles.OpenCodeProfile(
                    key=tool_key,
                    label=profile.name or tool_key,
                    data_dir=data_dir,
                    database=db_path,
                )
                collectors[tool_key] = _opencode_profile_collector(oc_profile, store_profile=profile)

            elif provider == "codex_local":
                if not profile.location:
                    continue
                if _record_shared_digest(seen_digests, shared, digest, tool_key, profile.name or tool_key):
                    continue
                root = Path(str(profile.location).replace("\\", "/").removesuffix("/**/*.jsonl")).expanduser()
                collectors[tool_key] = (
                    lambda r=root, k=tool_key, p=profile: _codex_quota_collector(
                        database_path, root=r, provider_key=k, store_profile=p
                    )
                )

    return collectors, shared


def _record_shared_digest(
    seen_digests: dict[str, tuple[str, str]],
    shared: dict[str, dict[str, str]],
    digest: str,
    tool_key: str,
    owner_label: str,
) -> bool:
    if not digest:
        return False
    if digest in seen_digests:
        owner_key, owner_name = seen_digests[digest]
        shared[tool_key] = {
            "ownerKey": owner_key,
            "ownerName": owner_name,
            "label": f"Shares limits with {owner_name}",
        }
        return True
    seen_digests[digest] = (tool_key, owner_label)
    return False


_PROVIDER_TO_SOURCE: dict[str, str] = {
    "codex": "codex_local",
    "claude-code": "claude_local",
    "grok": "grok_local",
    "opencode": "opencode_local",
    "opencode-go": "opencode_local",
    "muse": "muse_local",
    "antigravity": "antigravity_local",
    "openrouter": "openrouter",
    "deepseek": "deepseek",
}


def shared_limit_lanes(database_path: Path | str) -> dict[str, dict[str, str]]:
    """Profiles sharing an ``account_digest`` with an earlier profile's lane."""
    _, shared = _resolve_profile_lanes(database_path)
    return shared


def default_quota_collectors(
    database_path: Path | str,
) -> dict[str, Callable[[], list[QuotaSample]]]:
    result = {
        "antigravity": lambda: _collect(
            "antigravity_quota_poll",
            10,
            _antigravity_limits_uncached,
            antigravity_quota_samples,
            "antigravity_local_rpc",
        ),
        "codex": lambda: _codex_quota_collector(database_path),
        "claude-code": _claude_quota_collector,
        "grok": _grok_quota_collector,
        "opencode": lambda: _collect("zai_quota_poll", 10, _zai_limits_uncached, zai_quota_samples, "zai_quota_endpoint"),
        "muse": lambda: _collect("muse_quota_poll", 10, _muse_limits_uncached, muse_quota_samples, "muse_quota_endpoint"),
        "opencode-go": lambda: _collect("opencode_go_quota_poll", 10, _opencode_go_limits_uncached,
                                        opencode_go_quota_samples, "opencode_go_usage_endpoint"),
        "openrouter": openrouter_quota_samples,
        "deepseek": lambda: _collect("deepseek_balance_poll", 10, _deepseek_balance_uncached,
                                     deepseek_quota_samples, "deepseek_balance_api"),
    }
    extra_collectors, _ = _resolve_profile_lanes(database_path)
    result.update(extra_collectors)
    from spend_app.integration_policy import authorize
    if authorize("claude_statusline_snapshot")[0]:
        from spend_app.claude_statusline import read_snapshot
        result["claude-code"] = lambda: claude_quota_samples(read_snapshot(database_path), source="claude_statusline_snapshot")

    from spend_app.connections import Service, Store, lock_for, external_key
    from spend_app.config import load_settings
    from spend_app.providers import REGISTRY
    settings = replace(load_settings(), database_path=Path(database_path))
    def guarded(provider, reader):
        def collect():
            key = None
            with lock_for(database_path):
                state = Store(database_path).read()
                source_key = _PROVIDER_TO_SOURCE.get(provider)
                binding = state["bindings"].get(source_key)
                if binding and provider not in BALANCE_SOURCES:
                    if suppresses_default_profile(source_key, binding):
                        return unavailable_samples(provider, "Managed location grants usage only. Activity/quota at custom locations are not supported; no default profile was read.")
                    binding = None  # the default location: read the default profile as usual
                if binding:
                    if not binding["enabled"]:
                        if provider == "deepseek":
                            return deepseek_quota_samples({"status": "error", "detail": "Balance connection is disconnected."})
                        return unavailable_samples(provider, "Balance connection is disconnected.")
                    service = Service(settings)
                    key = external_key(REGISTRY.get(provider), settings) or service.vault.get(binding["credentialRef"])
            if binding and provider == "openrouter":
                return openrouter_quota_samples(collector=lambda: _openrouter_credits_uncached(key))
            if binding and provider == "deepseek":
                payload = _deepseek_balance_uncached(key)
                return _apply_throttle(deepseek_quota_samples(payload), payload)
            return reader()
        return collect
    return {provider: guarded(provider, reader) for provider, reader in result.items()}


def _persist_fields(sample: QuotaSample) -> tuple:
    label = sample.label
    if sample.reason:
        label = f"{label}{LABEL_REASON_SEPARATOR}{sample.reason}"
    is_payg = None if sample.is_payg is None else int(bool(sample.is_payg))
    return (
        label,
        sample.used,
        sample.allowance,
        sample.unit,
        sample.pct,
        sample.resets_at,
        sample.source,
        is_payg,
    )


from spend_app.connections import lock_for, suppresses_default_profile
from spend_app.capacity_forecast import record_balance_sample, record_pace_samples


def _sync_after_update(path, *, kind: str, settings=None, pricing=None) -> None:
    """Best-effort follow-up without hiding configuration/programming errors."""
    from spend_app.config import load_settings
    from spend_app.pricing import PricingEngine
    from spend_app.setup_wizard import maybe_run_configured_spoke_sync

    try:
        configured = settings if settings is not None else replace(load_settings(), database_path=path)
        engine = pricing if pricing is not None else PricingEngine.load(configured.pricing_path)
        result = maybe_run_configured_spoke_sync(configured, engine)
        if isinstance(result, dict) and result.get("ok") is False:
            LOG.warning("Immediate %s sync failed; periodic sync will retry", kind)
    except Exception as exc:
        # Never log the exception message: provider URLs, paths and tokens may
        # be embedded in it. Class names still reveal a broken call contract.
        LOG.warning("Immediate %s sync failed (%s); periodic sync will retry", kind, type(exc).__name__)


def poll_quotas(
    database_path: Path | str,
    *,
    collectors: dict[str, Callable[[], list[QuotaSample]]] | None = None,
    now: Callable[[], str] | None = None,
    lanes: QuotaLaneScheduler | None = None,
    activity: Callable[[str], bool] | None = None,
    settings=None,
    pricing=None,
    lane_timeout: float | None = None,
) -> dict:
    """Poll the lanes that are due on this tick and persist their samples.

    With explicit ``collectors`` (tests, backfills) every collector runs each
    call unless ``lanes`` is given. The scheduled job uses the default lane
    scheduler: local lanes every tick, external lanes on their active/idle
    cadence, and any lane that answered 429 or timed out waits out its back-off.
    """
    path = Path(database_path)
    polled_at = (now or utc_now)()
    initialize(path)
    if collectors is None and os.getenv("BURNRATE_CENTRAL_SERVER", "").strip().lower() in {"1", "true", "yes"}:
        return {
            "polledAt": polled_at,
            "written": 0,
            "skipped": 0,
            "providers": [],
            "polledProviders": [],
            "deferredProviders": [],
        }
    resolved = collectors if collectors is not None else default_quota_collectors(path)
    db_key = str(path.resolve())
    if lanes is not None:
        scheduler = lanes
    elif collectors is None:
        with _DATABASE_LANES_LOCK:
            scheduler = _DATABASE_LANES.get(db_key)
            if scheduler is None:
                scheduler = QuotaLaneScheduler()
                _DATABASE_LANES[db_key] = scheduler
    else:
        scheduler = None
    if activity is not None:
        is_active = activity
    elif scheduler is not None:
        active_moment = datetime.now(UTC)
        active_tools, live_run_ids, extra_opencode_keys, extra_claude_keys = _recent_active_tools_and_runs(
            path, active_moment
        )
        is_active = lambda provider: _provider_active_from_snapshot(
            path,
            provider,
            moment=active_moment,
            active_tools=active_tools,
            live_run_ids=live_run_ids,
            extra_opencode_keys=extra_opencode_keys,
            extra_claude_keys=extra_claude_keys,
        )
    else:
        is_active = lambda _provider: False
    written = 0
    skipped = 0
    polled: list[str] = []
    deferred: list[str] = []
    paced = []
    due_lanes: list[tuple[str, bool]] = []
    for provider_key in sorted(resolved):
        lane_active = bool(is_active(provider_key)) if scheduler is not None else False
        if scheduler is not None and not scheduler.due(provider_key, active=lane_active):
            deferred.append(provider_key)
            continue
        polled.append(provider_key)
        due_lanes.append((provider_key, lane_active))

    if not due_lanes:
        return {
            "polledAt": polled_at,
            "written": 0,
            "skipped": 0,
            "providers": sorted(resolved),
            "polledProviders": [],
            "deferredProviders": deferred,
        }

    managed_completion: dict[str, dict] = {}
    if collectors is None:
        from spend_app.connections import Store
        with lock_for(path):
            bindings = Store(path).read()["bindings"]
            managed_completion = {source: bindings[source] for source in BALANCE_SOURCES if bindings.get(source)}
    balance_ok: dict[str, bool] = {}

    timeout = _effective_lane_timeout(lane_timeout)
    submitted: dict[str, Future] = {}
    already_in_flight: set[str] = set()
    for provider_key, _lane_active in due_lanes:
        future = _submit_lane((db_key, provider_key), resolved[provider_key], timeout=timeout)
        if future is None:
            already_in_flight.add(provider_key)
        else:
            submitted[provider_key] = future

    done_futures: set[Future] = set()
    if submitted:
        done_futures, not_done_futures = concurrent.futures.wait(
            submitted.values(),
            timeout=timeout,
            return_when=concurrent.futures.ALL_COMPLETED,
        )
        for pending in not_done_futures:
            setattr(pending, "_burnrate_timed_out", True)
            pending.cancel()

    polled_samples: list[tuple[str, list[QuotaSample], bool, bool, bool]] = []
    for provider_key, lane_active in due_lanes:
        failed = False
        if provider_key in already_in_flight:
            failed = True
            LOG.warning("Quota poll for %s is still in flight; skipping duplicate poll", provider_key)
            samples = unavailable_samples(provider_key, QUOTA_LANE_TIMEOUT_REASON)
        else:
            future = submitted[provider_key]
            if future not in done_futures:
                failed = True
                LOG.warning("Quota poll for %s timed out after %.2fs", provider_key, timeout)
                samples = unavailable_samples(provider_key, QUOTA_LANE_TIMEOUT_REASON)
            else:
                try:
                    samples = list(future.result())
                except PolicyDenied as exc:
                    # Actionable, secret-free denial copy — never a class name.
                    samples = unavailable_samples(provider_key, str(exc))
                except Exception:
                    failed = True
                    samples = unavailable_samples(
                        provider_key,
                        QUOTA_COLLECTION_FAILED_REASON,
                    )
        if provider_key in BALANCE_SOURCES:
            balance_ok[provider_key] = any(sample.used is not None for sample in samples)
        throttled = any(sample.throttle_seconds is not None for sample in samples)
        if not failed and any(sample.failed for sample in samples):
            failed = True
        if scheduler is not None:
            if throttled:
                # A provider back-off holds even if saving fails below.
                scheduler.record(provider_key, samples, active=lane_active)
            elif failed:
                # Failure/timeout back-off holds even if saving fails below.
                scheduler.record_failure(provider_key, active=lane_active)
        present = {sample.limit_key for sample in samples}
        for limit_key, label in REQUIRED_LIMITS.get(provider_key, ()):
            if limit_key not in present:
                samples.append(
                    _unavailable(
                        provider_key,
                        limit_key,
                        label,
                        PROVIDER_SOURCES.get(provider_key, "unavailable"),
                        "No sample was produced for this limit during the poll.",
                    )
                )
        polled_samples.append((provider_key, samples, lane_active, throttled, failed))

    try:
        with lock_for(path):
            current_bindings = {}
            if collectors is None:
                from spend_app.connections import Store
                current_bindings = Store(path).read()["bindings"]
            with connect(path) as connection:
                for provider_key, samples, _active, _throttled, _failed in polled_samples:
                    source_key = _PROVIDER_TO_SOURCE.get(provider_key)
                    if (collectors is None and provider_key not in BALANCE_SOURCES
                            and suppresses_default_profile(source_key, current_bindings.get(source_key))):
                        samples = unavailable_samples(
                            provider_key,
                            "Managed location grants usage only. Activity/quota at custom locations are not supported; no default profile was read.",
                        )
                    for sample in samples:
                        from spend_app.codex_quota import save_metadata
                        fields = _persist_fields(sample)
                        if sample.limit_key == "balance" and sample.unit == "usd" and sample.used is not None:
                            record_balance_sample(connection, provider_key=sample.provider_key, source=sample.source,
                                                  usd=sample.used, sampled_at=polled_at)
                        same_origin = " AND source=?" if sample.limit_key == "balance" else ""
                        origin_arg = (sample.source,) if same_origin else ()
                        latest = connection.execute(
                            "SELECT id, label, used, allowance, unit, pct, resets_at, source, is_payg, polled_at, "
                            f"observed_at FROM quotas WHERE provider_key=? AND limit_key=?{same_origin} "
                            "ORDER BY polled_at DESC, id DESC LIMIT 1",
                            (sample.provider_key, sample.limit_key, *origin_arg),
                        ).fetchone()
                        observed_at = _observation_to_store(sample)
                        if sample.pct is not None and not sample.is_payg:
                            paced.append(sample)
                        if (
                            sample.unit == "unavailable"
                            and latest is not None
                            and latest["unit"] != "unavailable"
                            and (
                                str(latest["source"] or "").startswith("sync:")
                                or (
                                    collectors is None
                                    and latest["resets_at"]
                                    and str(latest["resets_at"]) > polled_at
                                )
                            )
                        ):
                            skipped += 1
                            continue
                        if latest is not None and tuple(latest)[1 : 1 + len(fields)] == fields:
                            # Same observation: no new history row, but the row now
                            # states the most recent poll that confirmed the value so
                            # "last poll" stays truthful.
                            latest_polled = (
                                str(latest["polled_at"] or "")
                                if "polled_at" in latest.keys()
                                else ""
                            )
                            effective_polled = (
                                polled_at if not latest_polled or polled_at >= latest_polled else latest_polled
                            )
                            save_metadata(connection, sample, effective_polled)
                            connection.execute(
                                "UPDATE quotas SET polled_at=? WHERE id=? AND polled_at<?",
                                (polled_at, latest["id"], polled_at),
                            )
                            # The poll time moves on every confirmation. The time the
                            # reading was taken moves only when the source took it again,
                            # or when a row stored before it was recorded learns it.
                            if observed_at is not None and _replaces_stored_time(
                                observed_at, latest["observed_at"], polled_at
                            ):
                                connection.execute(
                                    "UPDATE quotas SET observed_at=? WHERE id=?",
                                    (observed_at, latest["id"]),
                                )
                            skipped += 1
                            continue
                        save_metadata(connection, sample, polled_at)
                        upsert_quota(
                            connection,
                            provider_key=sample.provider_key,
                            limit_key=sample.limit_key,
                            label=fields[0],
                            used=sample.used,
                            allowance=sample.allowance,
                            unit=sample.unit,
                            pct=sample.pct,
                            resets_at=sample.resets_at,
                            source=sample.source,
                            polled_at=polled_at,
                            is_payg=sample.is_payg,
                            observed_at=observed_at,
                        )
                        written += 1
                record_pace_samples(connection, paced, polled_at)
            completed = [source for source in managed_completion if source in polled]
            if completed:
                from spend_app.connections import Service
                from spend_app.config import load_settings
                service = Service(replace(load_settings(), database_path=path))
                for source in completed:
                    service.completion(source, managed_completion[source]["revision"],
                                       {"status": "success" if balance_ok.get(source) else "failed", "eventsSeen": 0})
    except Exception:
        if scheduler is not None:
            for provider_key, _samples, _active, throttled, failed in polled_samples:
                if not throttled and not failed:
                    scheduler.retry_soon(provider_key)
        raise
    # Only saved readings move a lane to its next interval; see retry_soon above.
    if scheduler is not None:
        for provider_key, samples, lane_active, throttled, failed in polled_samples:
            if not throttled and not failed:
                scheduler.record(provider_key, samples, active=lane_active)
    if written > 0:
        if collectors is None:
            _sync_after_update(path, kind="quota", settings=settings, pricing=pricing)
        try:
            from spend_app.sync import STREAM_BROKER, expire_hub_proxy_cache
            expire_hub_proxy_cache()
            STREAM_BROKER.publish({"type": "quotas", "written": written, "at": polled_at})
        except Exception:
            pass
    return {
        "polledAt": polled_at,
        "written": written,
        "skipped": skipped,
        "providers": sorted(resolved),
        "polledProviders": polled,
        "deferredProviders": deferred,
    }


def agent_run_records(activity: dict) -> list[AgentRunRecord]:
    records: list[AgentRunRecord] = []
    for agent in activity.get("activeAgents") or []:
        record = _run_record(agent, state=AGENT_LIVE_STATE, last_seen_field="startedAt")
        if record:
            records.append(record)
    for agent in activity.get("unmeteredTurns") or []:
        record = _run_record(agent, state=AGENT_NO_DATA_STATE, last_seen_field="stoppedAt")
        if record:
            records.append(record)
    for session in activity.get("grokSessions") or []:
        record = _grok_run_record(session)
        if record:
            records.append(record)
    for session in activity.get("codexSessions") or []:
        record = _codex_run_record(session)
        if record:
            records.append(record)
    for key, prefix in (
        ("claudeSessions", "claude"),
        ("zcodeSessions", "zcode"),
        ("antigravitySessions", "antigravity"),
    ):
        for session in activity.get(key) or []:
            record = _local_run_record(session, prefix=prefix)
            if record:
                records.append(record)
    return records


def _build_run_record(
    item: dict,
    *,
    id_field: str,
    prefix: str,
    default_name: str,
    state: str = AGENT_LIVE_STATE,
    last_seen_field: str = "lastSeenAt",
) -> AgentRunRecord | None:
    if not isinstance(item, dict):
        return None
    item_id = str(item.get(id_field) or "").strip()
    started_at = item.get("startedAt")
    last_seen_at = item.get(last_seen_field)
    if not item_id or not started_at or not last_seen_at:
        return None
    return AgentRunRecord(
        id=f"{prefix}:{item_id}",
        name=str(item.get("title") or default_name),
        model_key=str(item["model"]) if item.get("model") else None,
        state=state,
        started_at=str(started_at),
        last_seen_at=str(last_seen_at),
    )


def _grok_run_record(session: dict) -> AgentRunRecord | None:
    return _build_run_record(
        session, id_field="sessionId", prefix="grok", default_name="Grok Build session", last_seen_field="startedAt"
    )


def _codex_run_record(session: dict) -> AgentRunRecord | None:
    return _build_run_record(session, id_field="sessionId", prefix="codex", default_name="Codex task")


def _local_run_record(session: dict, *, prefix: str) -> AgentRunRecord | None:
    return _build_run_record(session, id_field="sessionId", prefix=prefix, default_name=f"{prefix.title()} session")


def _run_record(agent: dict, *, state: str, last_seen_field: str) -> AgentRunRecord | None:
    return _build_run_record(
        agent,
        id_field="chatId",
        prefix="traycer",
        default_name="Untitled agent",
        state=state,
        last_seen_field=last_seen_field,
    )


def is_live_run(state: str | None) -> bool:
    return str(state or "").strip().lower() in LIVE_STATE_ALIASES


NON_LIVE_RUN_RETENTION_HOURS = 24


def _clear_unseen_live_runs(
    connection,
    seen_ids: set[str],
    *,
    now: str | None = None,
    non_live_retention_hours: int = NON_LIVE_RUN_RETENTION_HOURS,
) -> int:
    if seen_ids:
        placeholders = ",".join("?" for _ in seen_ids)
        cursor = connection.execute(
            "DELETE FROM agent_runs "
            f"WHERE lower(state) IN ('live','running') AND id NOT LIKE 'm:%' AND id NOT IN ({placeholders})",
            tuple(seen_ids),
        )
    else:
        cursor = connection.execute(
            "DELETE FROM agent_runs WHERE lower(state) IN ('live','running') AND id NOT LIKE 'm:%'"
        )
    removed = int(cursor.rowcount or 0)
    stamp = now or utc_now()
    cutoff = (
        datetime.fromisoformat(stamp.replace("Z", "+00:00")) - timedelta(hours=non_live_retention_hours)
    ).isoformat().replace("+00:00", "Z")
    stale_cursor = connection.execute(
        "DELETE FROM agent_runs "
        "WHERE lower(state) NOT IN ('live','running') AND id NOT LIKE 'm:%' AND last_seen_at < ?",
        (cutoff,),
    )
    removed += int(stale_cursor.rowcount or 0)
    return removed


def default_activity_collector(database_path=None) -> dict:
    bindings = {}
    if database_path is not None:
        from spend_app.connections import Store
        with lock_for(database_path):
            bindings = Store(database_path).read()["bindings"]
    # Existing readers have no custom-root contract. Do not read another
    # default profile for a custom or disabled usage binding; a binding of the
    # default location reads that same profile anyway.
    activity = {} if suppresses_default_profile("traycer_local", bindings.get("traycer_local")) else _traycer_activity()
    readers = {
        "grokSessions": ("grok_local", _grok_active_sessions),
        "codexSessions": ("codex_local", _codex_active_sessions),
        "zcodeSessions": ("zcode_local", _zcode_active_sessions),
        "antigravitySessions": ("antigravity_local", _antigravity_active_sessions),
        "claudeSessions": ("claude_local", _claude_active_sessions),
    }
    return {**activity, **{field: [] if suppresses_default_profile(source, bindings.get(source)) else reader()
                           for field, (source, reader) in readers.items()}}


def poll_activity(
    database_path: Path | str,
    *,
    collector: Callable[[], dict] | None = None,
    now: Callable[[], str] | None = None,
    settings=None,
    pricing=None,
) -> dict:
    path = Path(database_path)
    polled_at = (now or utc_now)()
    initialize(path)
    if collector is None and os.getenv("BURNRATE_CENTRAL_SERVER", "").strip().lower() in {"1", "true", "yes"}:
        return {
            "polledAt": polled_at,
            "seen": 0,
            "new": 0,
            "cleared": 0,
            "live": 0,
            "noData": 0,
        }
    activity = collector() if collector else default_activity_collector(path)
    records = agent_run_records(activity)
    new = 0
    with lock_for(path):
        with connect(path) as connection:
            before = connection.total_changes
            for record in records:
                if upsert_agent_run(
                    connection,
                    id=record.id,
                    name=record.name,
                    model_key=record.model_key,
                    state=record.state,
                    started_at=record.started_at,
                    last_seen_at=record.last_seen_at,
                ):
                    new += 1
            changed = connection.total_changes - before
            cleared = _clear_unseen_live_runs(connection, {record.id for record in records}, now=polled_at)
    if changed > 0 or cleared > 0:
        if collector is None:
            if cleared > 0:
                nudge_quota_lanes(path)
            _sync_after_update(path, kind="activity", settings=settings, pricing=pricing)
        try:
            from spend_app.sync import STREAM_BROKER
            STREAM_BROKER.publish({"type": "activity", "new": new, "cleared": cleared, "at": polled_at})
        except Exception:
            pass
    return {
        "polledAt": polled_at,
        "seen": len(records),
        "new": new,
        "cleared": cleared,
        "live": sum(1 for record in records if is_live_run(record.state)),
        "noData": sum(1 for record in records if not is_live_run(record.state)),
    }


def pressure_color(pct: float | None) -> str:
    if pct is None:
        return "unavailable"
    if pct < 30:
        return PRESSURE_GREEN
    if pct < 60:
        return PRESSURE_BLUE
    if pct < 85:
        return PRESSURE_AMBER
    return PRESSURE_RED


def order_capacity_rows(rows: Sequence[QuotaSample]) -> list[QuotaSample]:
    grouped: dict[str, list[QuotaSample]] = {}
    for row in rows:
        grouped.setdefault(row.provider_key, []).append(row)
    primary_values: dict[str, float] = {}
    for provider_key, provider_rows in grouped.items():
        order = _limit_order(provider_key)
        primary = next(
            (row for row in provider_rows if order and row.limit_key == order[0]),
            max(provider_rows, key=lambda row: row.pct if row.pct is not None else float("-inf")),
        )
        primary_values[provider_key] = primary.pct if primary.pct is not None else float("-inf")

    def provider_rank(provider_key: str) -> tuple[int, float]:
        if provider_key in BALANCE_SOURCES:
            return (1, 0.0)
        return (0, -primary_values.get(provider_key, float("-inf")))

    def row_key(row: QuotaSample) -> tuple[int, float, int, str]:
        group, provider_primary = provider_rank(row.provider_key)
        order = _limit_order(row.provider_key)
        try:
            limit_rank = order.index(row.limit_key)
        except ValueError:
            limit_rank = len(order) + 100
        return (group, provider_primary, limit_rank, row.limit_key)

    return sorted(rows, key=row_key)


def split_quota_label(label: str) -> tuple[str, str | None]:
    if LABEL_REASON_SEPARATOR in label:
        name, reason = label.split(LABEL_REASON_SEPARATOR, 1)
        return name, reason
    return label, None


def derived_used(
    *,
    used: float | None = None,
    allowance: float | None = None,
    pct: float | None = None,
) -> float | None:
    if pct is not None and allowance not in (None, 0):
        return (pct / 100.0) * allowance
    return used


def quota_note(
    unit: str,
    *,
    used: float | None = None,
    allowance: float | None = None,
    pct: float | None = None,
    label: str | None = None,
) -> str | None:
    if unit == UNAVAILABLE_UNIT:
        if label:
            _, reason = split_quota_label(label)
            return reason
        return None
    quantity = derived_used(used=used, allowance=allowance, pct=pct)
    if unit == "usd":
        if quantity is None:
            return None
        if allowance is None:
            return f"${quantity:,.2f} spent"
        return f"${quantity:,.2f} of ${allowance:,.2f} spent"
    if unit == "credits":
        if quantity is not None and allowance is not None:
            return f"{quantity:,.0f} of {allowance:,.0f} credits used"
        if pct is not None:
            return f"{pct:g}% of credits used"
        return None
    if unit == "pct":
        if pct is not None:
            return f"{pct:g}% used"
        return None
    return None
