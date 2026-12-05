"""Thread-safe exponential backoff and circuit breaker for spoke-to-hub sync."""

from __future__ import annotations

import hashlib
import math
import random
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

BACKOFF_STEPS_SECONDS: tuple[int, ...] = (30, 60, 120, 300, 900)
MAX_BACKOFF_SECONDS: int = 900
RETRY_AFTER_MIN_SECONDS: int = 5
RETRY_AFTER_MAX_SECONDS: int = 3600
JITTER_LOW: float = 0.85
JITTER_HIGH: float = 1.15

_VALID_ERROR_CODES: frozenset[str] = frozenset({"hub_unreachable", "hub_rejected", "sync_failed"})
_MAX_ENTRIES: int = 1024


@dataclass
class _BackoffEntry:
    token_fingerprint: str
    consecutive_failures: int = 0
    circuit_open: bool = False
    next_retry_at: datetime | None = None
    last_error: str | None = None
    updated_at: datetime | None = None


_LOCK = threading.Lock()
_STATE: dict[tuple[str, str], _BackoffEntry] = {}


def token_fingerprint(token: str) -> str:
    """Return a SHA-256 hex digest of a machine token (never store raw tokens)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _db_key(database_path: Path | str) -> str:
    return str(Path(database_path).resolve())


def _hub_key(hub_url: str | None) -> str:
    raw = str(hub_url or "").strip().rstrip("/")
    if not raw:
        return ""
    try:
        from spend_app.hub_origin import hub_origin

        return hub_origin(raw)
    except ValueError:
        return raw


def _coerce_now(now: datetime | float | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if isinstance(now, datetime):
        return now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
    return datetime.fromtimestamp(float(now), tz=UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _normalize_code(code: object) -> str:
    text = str(code or "").strip()
    return text if text in _VALID_ERROR_CODES else "sync_failed"


def _jitter_factor() -> float:
    return random.uniform(JITTER_LOW, JITTER_HIGH)


def _default_status() -> dict:
    return {
        "consecutiveFailures": 0,
        "circuitOpen": False,
        "nextRetryAt": None,
        "nextRetrySeconds": None,
        "lastError": None,
    }


def _entry_to_status(entry: _BackoffEntry, current_now: datetime) -> dict:
    if entry.circuit_open or entry.next_retry_at is None:
        next_retry_at = None
        next_retry_seconds = None
    else:
        next_retry_at = _iso(entry.next_retry_at)
        remaining = (entry.next_retry_at - current_now).total_seconds()
        next_retry_seconds = max(0, math.ceil(remaining))
    return {
        "consecutiveFailures": int(entry.consecutive_failures),
        "circuitOpen": bool(entry.circuit_open),
        "nextRetryAt": next_retry_at,
        "nextRetrySeconds": next_retry_seconds,
        "lastError": entry.last_error,
    }


def _evict_if_needed() -> None:
    if len(_STATE) <= _MAX_ENTRIES:
        return
    overflow = len(_STATE) - _MAX_ENTRIES
    oldest = sorted(
        _STATE.items(),
        key=lambda item: item[1].updated_at or datetime.min.replace(tzinfo=UTC),
    )[:overflow]
    for key, _ in oldest:
        _STATE.pop(key, None)


def should_skip_spoke_sync(
    database_path: Path | str,
    hub_url: str,
    token_fingerprint: str,
    *,
    now: datetime | float | None = None,
) -> bool:
    """Return True if background spoke sync should wait due to backoff or an open circuit."""
    key = (_db_key(database_path), _hub_key(hub_url))
    current_now = _coerce_now(now)
    with _LOCK:
        entry = _STATE.get(key)
        if entry is None:
            return False
        if entry.token_fingerprint != token_fingerprint:
            _STATE.pop(key, None)
            return False
        if entry.circuit_open:
            return True
        return bool(entry.next_retry_at is not None and current_now < entry.next_retry_at)


def record_spoke_sync_success(
    database_path: Path | str,
    hub_url: str,
    token_fingerprint: str,
    *,
    now: datetime | float | None = None,
) -> None:
    """Clear backoff and circuit-breaker state after a confirmed sync push."""
    del token_fingerprint, now
    key = (_db_key(database_path), _hub_key(hub_url))
    with _LOCK:
        _STATE.pop(key, None)


def record_spoke_sync_failure(
    database_path: Path | str,
    hub_url: str,
    token_fingerprint: str,
    code: str,
    *,
    retry_after: int | None = None,
    now: datetime | float | None = None,
    jitter: Callable[[], float] | None = None,
) -> dict:
    """Record a spoke sync failure and return the resulting backoff status."""
    key = (_db_key(database_path), _hub_key(hub_url))
    current_now = _coerce_now(now)
    normalized_code = _normalize_code(code)
    with _LOCK:
        existing = _STATE.get(key)
        if existing is not None and existing.token_fingerprint == token_fingerprint:
            failures = existing.consecutive_failures + 1
        else:
            failures = 1

        if normalized_code == "hub_rejected":
            entry = _BackoffEntry(
                token_fingerprint=token_fingerprint,
                consecutive_failures=failures,
                circuit_open=True,
                next_retry_at=None,
                last_error="hub_rejected",
                updated_at=current_now,
            )
        else:
            clamped_retry_after: int | None = None
            if retry_after is not None:
                try:
                    parsed_retry_after = int(retry_after)
                    if parsed_retry_after >= 0:
                        clamped_retry_after = max(
                            RETRY_AFTER_MIN_SECONDS,
                            min(RETRY_AFTER_MAX_SECONDS, parsed_retry_after),
                        )
                except (TypeError, ValueError):
                    clamped_retry_after = None

            if clamped_retry_after is not None:
                delay_seconds = float(clamped_retry_after)
            else:
                step_idx = min(failures - 1, len(BACKOFF_STEPS_SECONDS) - 1)
                base = BACKOFF_STEPS_SECONDS[step_idx]
                factor = float(jitter()) if jitter is not None else float(_jitter_factor())
                delay_seconds = max(1.0, min(float(MAX_BACKOFF_SECONDS), base * factor))

            entry = _BackoffEntry(
                token_fingerprint=token_fingerprint,
                consecutive_failures=failures,
                circuit_open=False,
                next_retry_at=current_now + timedelta(seconds=delay_seconds),
                last_error=normalized_code,
                updated_at=current_now,
            )

        _STATE[key] = entry
        _evict_if_needed()
        return _entry_to_status(entry, current_now)


def reset_spoke_sync_backoff(database_path: Path | str | None = None) -> None:
    """Reset backoff state for ``database_path`` (or all databases when ``None``)."""
    with _LOCK:
        if database_path is None:
            _STATE.clear()
            return
        db_k = _db_key(database_path)
        for key in [k for k in _STATE if k[0] == db_k]:
            _STATE.pop(key, None)


def spoke_sync_backoff_status(
    database_path: Path | str,
    hub_url: str | None = None,
    token_fingerprint: str | None = None,
    *,
    now: datetime | float | None = None,
) -> dict:
    """Return non-secret backoff and circuit-breaker metadata for a spoke database."""
    db_k = _db_key(database_path)
    hub_k = _hub_key(hub_url) if hub_url is not None else ""
    current_now = _coerce_now(now)
    with _LOCK:
        entry: _BackoffEntry | None = None
        if hub_k:
            candidate = _STATE.get((db_k, hub_k))
            if candidate is not None and (
                token_fingerprint is None or candidate.token_fingerprint == token_fingerprint
            ):
                entry = candidate
        else:
            candidates = [
                value
                for key, value in _STATE.items()
                if key[0] == db_k
                and (token_fingerprint is None or value.token_fingerprint == token_fingerprint)
            ]
            if candidates:
                entry = max(
                    candidates,
                    key=lambda item: item.updated_at or datetime.min.replace(tzinfo=UTC),
                )
        if entry is None:
            return _default_status()
        return _entry_to_status(entry, current_now)
