"""Run-dry pace for capacity lanes, and one reset alert per quota window.

Pace samples are append-only. The quotas table only keeps change-points and
rewrites polled_at, so it cannot reconstruct a burn rate.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request

from spend_app.db import UserFacingError, connect, initialize
from spend_app.organization import ORGANIZATION_SOURCES
from spend_app.timeutil import parse_utc

KEY = "capacity_forecast.v1"
BALANCE_PROVIDERS = ("openrouter", "deepseek")
STALE_FLOOR_SECONDS = 300
MAX_PROJECTION_HOURS = 3650 * 24
TIGHT_HOURS = 12
URGENT_HOURS = 2
PRIMARY_TIER = "primary"
ESCALATE_TIER = "escalate"
ESCALATE_AT = 97
SAMPLE_INTERVAL = timedelta(seconds=60)
SAMPLE_RETENTION = timedelta(hours=48)
MIN_SPAN = timedelta(seconds=60)
HOUR = timedelta(hours=1)
DAY = timedelta(hours=24)

_CLOCK = re.compile(r"^(\d{2}):(\d{2})(?::\d{2})?$")


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _reset_token(value) -> str | None:
    parsed = parse_utc(value)
    if parsed is None:
        return None
    return _iso(parsed)


def _format_span(hours: float) -> str:
    if hours < 1:
        return f"{max(1, int(round(hours * 60)))}m"
    return f"{max(1, int(round(hours)))}h"


def _table_exists(connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def stale_after_seconds(provider_key: str, *, active: bool) -> int:
    from spend_app.quotas import lane_cadence

    active_seconds, idle_seconds = lane_cadence(provider_key)
    cadence = active_seconds if active else idle_seconds
    return max(STALE_FLOOR_SECONDS, 2 * int(cadence))


def _finite_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _projected_end(now: datetime, reset: datetime, hours_remaining: float) -> datetime:
    reset_hours = (reset - now).total_seconds() / 3600
    capped = now + timedelta(hours=min(hours_remaining, MAX_PROJECTION_HOURS))
    if hours_remaining >= reset_hours and capped < reset:
        return reset
    return capped


def _points(samples, *, resets_at: str, now: datetime) -> list[tuple[datetime, float]]:
    token = _reset_token(resets_at)
    points = []
    seen_resets: dict[object, bool] = {resets_at: True, token: True}
    for sample in samples:
        raw_reset = sample.get("resets_at")
        matched = seen_resets.get(raw_reset)
        if matched is None:
            matched = _reset_token(raw_reset) == token
            seen_resets[raw_reset] = matched
        if not matched:
            continue
        stamp = parse_utc(sample.get("sampled_at"))
        if stamp is None or stamp > now:
            continue
        pct = _finite_float(sample.get("pct"))
        if pct is None:
            continue
        points.append((stamp, pct))
    points.sort(key=lambda item: item[0])
    return points


def _rate(points, *, now: datetime, window: timedelta) -> float | None:
    start = now - window
    chosen = [point for point in points if point[0] >= start]
    if len(chosen) < 2:
        return None
    span = chosen[-1][0] - chosen[0][0]
    if span < MIN_SPAN:
        return None
    rate = (chosen[-1][1] - chosen[0][1]) / (span.total_seconds() / 3600)
    return rate if math.isfinite(rate) else None


def _forecast(
    *,
    state: str,
    projected: datetime | None,
    hours_remaining: float | None,
    reset: datetime | None,
    burn: float | None,
    line: str | None,
) -> dict:
    before = None
    if projected is not None and reset is not None and projected < reset:
        before = (reset - projected).total_seconds() / 3600
    return {
        "state": state,
        "projectedRunDry": _iso(projected) if projected is not None else None,
        "hoursRemaining": None if hours_remaining is None else round(hours_remaining, 4),
        "hoursBeforeReset": None if before is None else round(before, 4),
        "burnPctPerHour": None if burn is None else round(burn, 4),
        "line": line,
    }


def _comfortable() -> dict:
    return _forecast(
        state="safe",
        projected=None,
        hours_remaining=None,
        reset=None,
        burn=0.0,
        line="pace → comfortable",
    )


def _compared(projected: datetime, reset: datetime, *, hours_remaining: float, burn: float | None) -> dict:
    if projected >= reset:
        return _forecast(
            state="safe",
            projected=projected,
            hours_remaining=hours_remaining,
            reset=reset,
            burn=burn,
            line="pace → comfortable",
        )
    before = (reset - projected).total_seconds() / 3600
    state = "tight" if before <= TIGHT_HOURS else "dry"
    when = "pace → dry now" if hours_remaining <= 0 else f"pace → dry in ~{_format_span(hours_remaining)}"
    return _forecast(
        state=state,
        projected=projected,
        hours_remaining=hours_remaining,
        reset=reset,
        burn=burn,
        line=f"{when} ({_format_span(before)} before reset)",
    )


def project_pace(
    samples,
    *,
    now: datetime,
    resets_at: str | None,
    pct: float | None,
    stale_after: int,
) -> dict | None:
    """Project when this window hits 100% from measured quota samples.

    A flat or empty last hour uses the last 24 hours. Fewer than two samples,
    a non-positive rate with no longer window, or a stale newest sample
    produces no run-dry time. A flat fresh window is comfortable.
    """
    if pct is None or not resets_at:
        return None
    reset = parse_utc(resets_at)
    if reset is None or reset <= now:
        return None
    points = _points(samples, resets_at=resets_at, now=now)
    if not points:
        return None
    if now - points[-1][0] > timedelta(seconds=stale_after):
        return _forecast(
            state="stale",
            projected=None,
            hours_remaining=None,
            reset=None,
            burn=None,
            line=None,
        )
    used = _finite_float(pct)
    if used is None:
        return None
    if used >= 100:
        return _compared(now, reset, hours_remaining=0.0, burn=None)
    hour_rate = _rate(points, now=now, window=HOUR)
    day_rate = _rate(points, now=now, window=DAY)
    if hour_rate is not None and hour_rate > 0:
        burn = hour_rate
    elif day_rate is not None and day_rate > 0:
        burn = day_rate
    elif hour_rate is not None or day_rate is not None:
        return _comfortable()
    else:
        return None
    hours_remaining = max(0.0, 100 - used) / burn
    if not math.isfinite(hours_remaining):
        return _comfortable()
    projected = _projected_end(now, reset, hours_remaining)
    return _compared(projected, reset, hours_remaining=hours_remaining, burn=burn)


def _sort_key(card: dict) -> tuple:
    payg = 2 if card.get("providerKey") in BALANCE_PROVIDERS else 1 if card.get("isPayg") else 0
    forecast = card.get("forecast") or {}
    projected = forecast.get("projectedRunDry")
    if projected:
        return (payg, 0, projected, 0)
    peak = card.get("peakPct")
    return (payg, 1, "", -(peak if peak is not None else -1))


def usage_forecast(*, tokens: int, tokens_per_hour: float, pct, allowance, unit, resets_at, now: datetime) -> dict | None:
    """Project run-dry from measured token burn when quota-poll pace cannot.

    The remaining allowance comes from the row's token allowance when the
    provider reports one, else from the window's measured tokens against the
    polled percentage. Burn velocity is measured tokens per hour from local
    usage records (Claude-Code-Usage-Monitor's model), so this keeps working
    while a quota lane is held or failing. The result is labelled with
    ``basis: "usage"`` so the display can name its provenance.
    """
    tph = _finite_float(tokens_per_hour)
    tok = _finite_float(tokens)
    if tph is None or tph <= 0 or tok is None or tok < 0:
        return None
    reset = parse_utc(resets_at)
    if reset is None or reset <= now:
        return None
    limit = None
    allow_num = _finite_float(allowance)
    pct_num = _finite_float(pct)
    if str(unit or "").lower().startswith("token") and allow_num is not None and allow_num > 0:
        limit = allow_num
    elif pct_num is not None and pct_num > 0 and tok > 0:
        frac = pct_num / 100.0
        if frac > 0:
            limit = tok / frac
    if limit is None or not math.isfinite(limit) or limit <= 0:
        return None
    remaining = max(0.0, limit - tok)
    hours_remaining = remaining / tph
    if not math.isfinite(hours_remaining):
        return None
    burn = tph / limit * 100
    if not math.isfinite(burn):
        burn = None
    projected = _projected_end(now, reset, hours_remaining)
    forecast = _compared(
        projected, reset,
        hours_remaining=hours_remaining, burn=burn,
    )
    forecast["basis"] = "usage"
    forecast["tokensPerHour"] = tph
    return forecast


def apply_forecasts(cards: list[dict], samples, *, now: datetime, active: set[str], usage_pace: dict | None = None) -> None:
    grouped: dict[tuple[str, str], list] = {}
    for sample in samples:
        grouped.setdefault((sample.get("provider_key"), sample.get("limit_key")), []).append(sample)
    for card in cards:
        soonest = None
        comfortable = None
        provider_key = card.get("providerKey")
        stale_after = stale_after_seconds(provider_key, active=provider_key in active)
        for row in card.get("rows") or []:
            row["forecast"] = None
            if card.get("isPayg") or row.get("isPayg") or row.get("pct") is None or not row.get("resetsAt"):
                continue
            forecast = project_pace(
                grouped.get((provider_key, row.get("limitKey")), []),
                now=now,
                resets_at=row.get("resetsAt"),
                pct=row.get("pct"),
                stale_after=stale_after,
            )
            if (forecast is None or forecast.get("state") == "stale") and usage_pace:
                entry = usage_pace.get((provider_key, row.get("limitKey"))) or {}
                measured = usage_forecast(
                    tokens=int(entry.get("tokens") or 0),
                    tokens_per_hour=float(entry.get("tokensPerHour") or 0.0),
                    pct=row.get("pct"), allowance=row.get("allowance"), unit=row.get("unit"),
                    resets_at=row.get("resetsAt"), now=now,
                )
                if measured is not None:
                    forecast = measured
            row["forecast"] = forecast
            if not forecast:
                continue
            projected = forecast.get("projectedRunDry")
            if projected and (soonest is None or projected < soonest.get("projectedRunDry")):
                soonest = forecast
            elif forecast.get("state") == "safe" and comfortable is None:
                comfortable = forecast
        card["forecast"] = soonest or comfortable
    cards.sort(key=_sort_key)


RUNWAY_LOOKBACK = timedelta(days=14)
RUNWAY_MIN_SPAN = timedelta(hours=24)
# Balances keep an hourly sample because the quotas table stores only
# change-points: a balance that never moves would otherwise show no history.
BALANCE_SAMPLE_INTERVAL = HOUR
BALANCE_SAMPLE_RETENTION = timedelta(days=30)


def record_balance_sample(connection, *, provider_key: str, source: str, usd, sampled_at: str) -> bool:
    moment = parse_utc(sampled_at)
    amount = _finite_float(usd)
    if moment is None or amount is None or not _table_exists(connection, "balance_samples"):
        return False
    latest = connection.execute(
        "SELECT sampled_at FROM balance_samples WHERE provider_key=? AND source=? ORDER BY sampled_at DESC, id DESC LIMIT 1",
        (provider_key, source),
    ).fetchone()
    previous = parse_utc(latest[0]) if latest is not None else None
    if previous is not None and moment - previous < BALANCE_SAMPLE_INTERVAL:
        return False
    connection.execute(
        "DELETE FROM balance_samples WHERE provider_key=? AND sampled_at<?",
        (provider_key, _iso(moment - BALANCE_SAMPLE_RETENTION)),
    )
    connection.execute(
        "INSERT INTO balance_samples(provider_key, source, usd, sampled_at) VALUES (?, ?, ?, ?)",
        (provider_key, source, amount, _iso(moment)),
    )
    return True


def _usd(value: float) -> str:
    return f"${value:,.0f}" if value >= 100 else f"${value:,.2f}"


def _days_text(days: float) -> str:
    if days < 1:
        hours = max(1, int(round(days * 24)))
        return "about 1 hour" if hours == 1 else f"about {hours} hours"
    if days >= 365:
        return "over a year"
    whole = int(round(days))
    return "about 1 day" if whole == 1 else f"about {whole} days"


def balance_runway(points: list[tuple[datetime, float]], *, remaining: float) -> dict:
    """How long a balance lasts at its recent spend.

    ``points`` are the balance's change-points, oldest first. Only falls are
    spend; a rise is a top-up. The span runs to the newest confirmation, so a
    quiet stretch after the last purchase lowers the daily figure.
    """
    clean_points = [
        (ts, val)
        for ts, raw in points
        if (val := _finite_float(raw)) is not None
    ]
    rem = _finite_float(remaining)
    span = clean_points[-1][0] - clean_points[0][0] if clean_points else timedelta(0)
    if rem is None or span < RUNWAY_MIN_SPAN:
        return {"state": "learning", "days": None, "dailyUsd": None, "basisDays": None, "runsOutAt": None,
                "line": "Runway shows after a day of balance readings."}
    basis_days = span / DAY
    spent = sum(max(0.0, before - after) for (_, before), (_, after) in zip(clean_points, clean_points[1:]))
    if not math.isfinite(spent) or spent < 0.01:
        whole = max(1, int(round(basis_days)))
        return {"state": "idle", "days": None, "dailyUsd": 0.0, "basisDays": round(basis_days, 1), "runsOutAt": None,
                "line": f"No spend in the last {whole} day{'s' if whole != 1 else ''}."}
    daily = spent / basis_days
    if not math.isfinite(daily) or daily <= 0:
        return {"state": "learning", "days": None, "dailyUsd": None, "basisDays": round(basis_days, 1), "runsOutAt": None,
                "line": "Runway shows after a day of balance readings."}
    days = max(0.0, rem) / daily
    if not math.isfinite(days):
        whole = max(1, int(round(basis_days)))
        return {"state": "idle", "days": None, "dailyUsd": round(daily, 2), "basisDays": round(basis_days, 1), "runsOutAt": None,
                "line": f"No spend in the last {whole} day{'s' if whole != 1 else ''}."}
    return {
        "state": "estimate",
        "days": round(days, 1),
        "dailyUsd": round(daily, 2),
        "basisDays": round(basis_days, 1),
        "runsOutAt": _iso(clean_points[-1][0] + timedelta(days=min(days, 3650))),
        "line": f"{_days_text(days)} at your current spend ({_usd(daily)}/day)",
    }


def balance_points(connection, provider_key: str, *, now: datetime, local_only: bool = False,
                   source: str | None = None) -> list[tuple[datetime, float]]:
    """Recent dollar balances from one collector, oldest first.

    Merges the quotas change-points with the hourly samples; both are real
    readings at their times. One source only: two computers reading the same
    account interleave readings whose confirmations move, which would read as
    spend.
    """
    if not _table_exists(connection, "quotas"):
        return []
    where = "provider_key=? AND limit_key='balance' AND unit='usd' AND used IS NOT NULL"
    if local_only:
        where += " AND source NOT LIKE 'sync:%'"
    if source is None:
        latest = connection.execute(
            f"SELECT source FROM quotas WHERE {where} "
            "ORDER BY (source LIKE 'sync:%'), julianday(polled_at) DESC, id DESC LIMIT 1",
            (provider_key,),
        ).fetchone()
        if latest is None:
            return []
        source = latest[0]
    cutoff = now - RUNWAY_LOOKBACK
    params = (provider_key, source, _iso(cutoff))
    # The balance on entering the window, then every change inside it.
    baseline = connection.execute(
        f"SELECT polled_at, used FROM quotas WHERE {where} AND source=? AND polled_at<? "
        "ORDER BY polled_at DESC, id DESC LIMIT 1", params
    ).fetchone()
    rows = connection.execute(
        f"SELECT polled_at, used FROM quotas WHERE {where} AND source=? AND polled_at>=? ORDER BY polled_at, id", params
    ).fetchall()
    if _table_exists(connection, "balance_samples"):
        rows = [*rows, *connection.execute(
            "SELECT sampled_at, usd FROM balance_samples WHERE provider_key=? AND source=? AND sampled_at>=?", params
        ).fetchall()]
    points = sorted(
        (moment, val)
        for moment, val in ((parse_utc(at), _finite_float(used)) for at, used in rows)
        if moment is not None and val is not None
    )
    baseline_val = _finite_float(baseline[1]) if baseline is not None else None
    if baseline_val is not None and (not points or points[0][0] > cutoff):
        points.insert(0, (cutoff, baseline_val))
    return points


def apply_balance_runway(cards: list[dict], connection, *, now: datetime, providers: set[str] | None = None,
                         local_only: bool = False) -> None:
    """Attach ``runway`` to each dollar balance row (and ``fundsRunway`` to its card)."""
    for card in cards:
        provider_key = str(card.get("providerKey") or "")
        if providers is not None and provider_key not in providers:
            continue
        for row in card.get("rows") or []:
            if row.get("limitKey") != "balance" or row.get("unit") != "usd" or row.get("used") is None:
                continue
            try:
                points = balance_points(connection, provider_key, now=now, local_only=local_only,
                                        source=row.get("source"))
            except sqlite3.Error:
                continue
            runway = balance_runway(points, remaining=float(row["used"]))
            row["runway"] = runway
            card["fundsRunway"] = runway


def active_provider_keys(connection, now: datetime, *, local_only: bool = False) -> set[str]:
    """Tools with usage in the last five minutes; ``local_only`` leaves out other computers' synced usage."""
    since = _iso(now - timedelta(seconds=300))
    keys: set[str] = set()
    own_rows = " AND raw_id NOT LIKE 'm:%'" if local_only else ""
    for table in ("usage_events", "unpriced_usage_events"):
        if not _table_exists(connection, table):
            continue
        # Omit SQL DISTINCT so SQLite uses the occurred_at index range search
        # instead of scanning the full tool_key index; Python deduplicates below.
        rows = connection.execute(
            f"SELECT tool_key FROM {table} "
            f"WHERE occurred_at >= ? AND source NOT IN (?, ?){own_rows}",
            (since, *sorted(ORGANIZATION_SOURCES)),
        )
        keys.update(row[0] for row in rows if row[0])
    return keys


def load_pace_samples(connection, now: datetime) -> list[dict]:
    if not _table_exists(connection, "quota_pace_samples"):
        return []
    since = _iso(now - SAMPLE_RETENTION)
    rows = connection.execute(
        """
        SELECT provider_key, limit_key, pct, resets_at, sampled_at
        FROM quota_pace_samples
        WHERE sampled_at >= ?
        ORDER BY sampled_at
        """,
        (since,),
    )
    return [dict(row) for row in rows]


def pace_fingerprint(connection) -> tuple:
    if not _table_exists(connection, "quota_pace_samples"):
        return ()
    row = connection.execute(
        "SELECT COUNT(*), MAX(id), MAX(sampled_at) FROM quota_pace_samples"
    ).fetchone()
    return (row[0], row[1], row[2])


def alert_fingerprint(connection) -> str:
    row = connection.execute("SELECT value FROM app_meta WHERE key=?", (KEY,)).fetchone()
    return "" if row is None else row[0]


def record_pace_samples(connection, samples, polled_at: str) -> int:
    """Store at most one numeric sample per window per minute, and drop rows older than 48h."""
    moment = parse_utc(polled_at)
    if moment is None:
        return 0
    if not _table_exists(connection, "quota_pace_samples"):
        return 0
    connection.execute(
        "DELETE FROM quota_pace_samples WHERE sampled_at < ?",
        (_iso(moment - SAMPLE_RETENTION),),
    )
    written = 0
    stamp = _iso(moment)
    for sample in samples:
        pct_val = _finite_float(getattr(sample, "pct", None))
        if pct_val is None or getattr(sample, "is_payg", None):
            continue
        latest = connection.execute(
            """
            SELECT sampled_at FROM quota_pace_samples
            WHERE provider_key=? AND limit_key=?
            ORDER BY sampled_at DESC, id DESC LIMIT 1
            """,
            (sample.provider_key, sample.limit_key),
        ).fetchone()
        if latest is not None:
            previous = parse_utc(latest["sampled_at"])
            if previous is not None and moment - previous < SAMPLE_INTERVAL:
                continue
        connection.execute(
            """
            INSERT INTO quota_pace_samples(provider_key, limit_key, pct, resets_at, sampled_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (sample.provider_key, sample.limit_key, pct_val, sample.resets_at, stamp),
        )
        written += 1
    return written


def default_preferences() -> dict:
    return {
        "threshold": 90,
        "escalate": False,
        "quietStart": "22:00",
        "quietEnd": "07:00",
        "overrides": {},
    }


def _threshold(value) -> int:
    number = int(value)
    if not 1 <= number <= 99:
        raise UserFacingError("Threshold must be from 1 to 99")
    return number


def _clock(value) -> str:
    match = _CLOCK.fullmatch(str(value).strip())
    if match is None:
        raise UserFacingError("Quiet hours use HH:MM")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise UserFacingError("Quiet hours use HH:MM")
    return f"{hour:02d}:{minute:02d}"


def _flag(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def parse_preferences(body: dict) -> dict:
    overrides = {}
    raw_overrides = body.get("overrides") or {}
    if not isinstance(raw_overrides, dict):
        raise UserFacingError("Overrides must be provider thresholds")
    for key, value in raw_overrides.items():
        name = str(key).strip()
        if not name or value in (None, ""):
            continue
        overrides[name] = _threshold(value)
    return {
        "threshold": _threshold(body.get("threshold", 90)),
        "escalate": _flag(body.get("escalate", False)),
        "quietStart": _clock(body.get("quietStart", "22:00")),
        "quietEnd": _clock(body.get("quietEnd", "07:00")),
        "overrides": overrides,
    }


def _load_preferences(raw) -> dict:
    base = default_preferences()
    if not isinstance(raw, dict):
        return base
    try:
        base["threshold"] = _threshold(raw.get("threshold", base["threshold"]))
        base["escalate"] = _flag(raw.get("escalate", False))
        base["quietStart"] = _clock(raw.get("quietStart", base["quietStart"]))
        base["quietEnd"] = _clock(raw.get("quietEnd", base["quietEnd"]))
    except (TypeError, ValueError):
        return default_preferences()
    overrides = raw.get("overrides")
    if isinstance(overrides, dict):
        cleaned = {}
        for key, value in overrides.items():
            try:
                cleaned[str(key)] = _threshold(value)
            except (TypeError, ValueError):
                continue
        base["overrides"] = cleaned
    return base


def _blank_state() -> dict:
    return {"preferences": default_preferences(), "fired": {}, "pending": {}, "active": []}


def load_state(connection) -> dict:
    row = connection.execute("SELECT value FROM app_meta WHERE key=?", (KEY,)).fetchone()
    if row is None:
        return _blank_state()
    try:
        parsed = json.loads(row[0])
    except json.JSONDecodeError:
        return _blank_state()
    if not isinstance(parsed, dict):
        return _blank_state()
    state = _blank_state()
    state["preferences"] = _load_preferences(parsed.get("preferences"))
    if isinstance(parsed.get("fired"), dict):
        state["fired"] = parsed["fired"]
    if isinstance(parsed.get("pending"), dict):
        state["pending"] = parsed["pending"]
    if isinstance(parsed.get("active"), list):
        state["active"] = [item for item in parsed["active"] if isinstance(item, dict)]
    return state


def save_state(connection, state: dict) -> None:
    connection.execute(
        "INSERT INTO app_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, json.dumps(state, sort_keys=True, separators=(",", ":"))),
    )


def _public_alert(alert: dict) -> dict:
    return {
        key: alert[key]
        for key in (
            "id",
            "providerKey",
            "providerName",
            "limitKey",
            "limitLabel",
            "pct",
            "resetsAt",
            "projectedRunDry",
            "line",
            "suggestion",
            "tier",
            "title",
            "body",
        )
        if key in alert
    }


def read_forecast_view(connection) -> dict:
    state = load_state(connection)
    return {
        "preferences": state["preferences"],
        "alerts": [
            _public_alert(alert)
            for alert in state["active"]
            if not alert.get("dismissedAt")
        ],
    }


def in_quiet_hours(now: datetime, timezone: str, start: str, end: str) -> bool:
    try:
        local = now.astimezone(ZoneInfo(timezone))
        start_minutes = _minutes(start)
        end_minutes = _minutes(end)
    except (TypeError, ValueError):
        return False
    if start_minutes == end_minutes:
        return False
    minutes = local.hour * 60 + local.minute
    if start_minutes < end_minutes:
        return start_minutes <= minutes < end_minutes
    return minutes >= start_minutes or minutes < end_minutes


def _minutes(value: str) -> int:
    hour, minute = (int(part) for part in _clock(value).split(":"))
    return hour * 60 + minute


def _tiers(preferences: dict, provider_key: str) -> list[tuple[str, int]]:
    primary = preferences["overrides"].get(provider_key, preferences["threshold"])
    tiers = [(PRIMARY_TIER, int(primary))]
    if preferences.get("escalate") and ESCALATE_AT > int(primary):
        tiers.append((ESCALATE_TIER, ESCALATE_AT))
    return tiers


def _alert_id(provider_key: str, limit_key: str, resets_at: str, tier: str) -> str:
    return "|".join((provider_key, limit_key, _reset_token(resets_at) or "", tier))


def _weekday(resets_at: str, timezone: str) -> str:
    return parse_utc(resets_at).astimezone(ZoneInfo(timezone)).strftime("%A")


def suggestion_line(*, provider_name: str, resets_at: str, timezone: str, destination_name: str | None) -> str:
    weekday = _weekday(resets_at, timezone)
    if destination_name:
        return f"Shift heavy work to {destination_name} until {weekday}."
    return f"Ease off {provider_name} until {weekday}."


def _model_label(model_key: str) -> str:
    from spend_app.aggregate import COVERAGE_TARGETS, display_model

    for _tool, key, name in COVERAGE_TARGETS:
        if key == model_key:
            return name
    return display_model(model_key)


def _compute_majority_model_names(connection, now: datetime) -> dict[str, str]:
    from spend_app.timeutil import epoch_micros

    cutoff_us = epoch_micros(now - DAY)
    # Use occurred_epoch_us + unary +tool_key so SQLite walks idx_usage_events_epoch
    # over the last 24h instead of scanning all history via idx_usage_events_tool_model.
    rows = connection.execute(
        """
        SELECT tool_key, model_key, COUNT(*) AS n
        FROM usage_events
        WHERE occurred_epoch_us IS NOT NULL AND occurred_epoch_us >= ?
          AND source NOT IN (?, ?)
        GROUP BY +tool_key, model_key
        """,
        (cutoff_us, *sorted(ORGANIZATION_SOURCES)),
    ).fetchall()
    grouped: dict[str, list[tuple[int, str]]] = {}
    for row in rows:
        if not row["model_key"]:
            continue
        grouped.setdefault(row["tool_key"], []).append((int(row["n"]), row["model_key"]))
    names = {}
    for tool, pairs in grouped.items():
        top = max(count for count, _key in pairs)
        if top <= 0:
            continue
        leaders = [key for count, key in pairs if count == top]
        if len(leaders) == 1:
            names[tool] = _model_label(leaders[0])
    return names


def majority_model_names(connection, now: datetime) -> dict[str, str]:
    """Most-used measured model per tool over the last 24 hours.

    A strict majority is not required. The model is named only when it was
    in ``usage_events`` and it is the unique top count. A tie keeps the
    subscription name rather than picking a model arbitrarily.
    """
    if not _table_exists(connection, "usage_events"):
        return {}
    from spend_app import aggregate
    from spend_app.db import has_usage_cache_revisions

    if isinstance(connection, sqlite3.Connection) and has_usage_cache_revisions(connection):
        rev_stamp = tuple(
            connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(revision), 0) FROM usage_cache_revisions"
            ).fetchone()
        )
        now_minute = int(now.timestamp()) // 60
        key = (aggregate._connection_identity(connection), rev_stamp, now_minute)
        cached = aggregate._memo(
            "majority_model_names",
            key,
            lambda: tuple(_compute_majority_model_names(connection, now).items()),
        )
        return dict(cached)
    return _compute_majority_model_names(connection, now)


def _destination_name(cards, provider_key: str, models: dict[str, str]) -> str | None:
    best = None
    best_reset = None
    for card in cards:
        other = card.get("providerKey")
        if other == provider_key or card.get("isPayg"):
            continue
        for row in card.get("rows") or []:
            forecast = row.get("forecast") or {}
            if forecast.get("state") != "safe" or not row.get("resetsAt"):
                continue
            reset = parse_utc(row["resetsAt"])
            if reset is None:
                continue
            if best_reset is None or reset > best_reset:
                best_reset = reset
                best = card
    if best is None:
        return None
    return models.get(best["providerKey"]) or best.get("providerName")


def _until_label(resets_at: str, now: datetime) -> str:
    remaining = (parse_utc(resets_at) - now).total_seconds() / 3600
    if remaining <= 0:
        return "resets now"
    return f"{_format_span(remaining)} to reset"


def _pct_text(pct: float) -> str:
    rounded = round(float(pct), 1)
    if rounded == int(rounded):
        return f"{int(rounded)}%"
    return f"{rounded:.1f}%"


def _urgent(forecast: dict, now: datetime) -> bool:
    projected = parse_utc(forecast.get("projectedRunDry"))
    if projected is None:
        return False
    return (projected - now).total_seconds() <= URGENT_HOURS * 3600


def _should_signal(row: dict, forecast: dict, threshold: int, now: datetime) -> bool:
    if forecast.get("state") not in {"tight", "dry"}:
        return False
    if row.get("pct") is None or float(row["pct"]) < threshold:
        return False
    reset = parse_utc(row.get("resetsAt"))
    projected = parse_utc(forecast.get("projectedRunDry"))
    if reset is None or projected is None or reset <= now:
        return False
    return projected < reset


def _build_alert(card, row, forecast, tier, *, now: datetime, timezone: str, destination: str | None) -> dict:
    provider_name = card.get("providerName") or card.get("providerKey")
    limit_label = row.get("label") or row.get("limitKey")
    line = forecast.get("line") or ""
    suggestion = suggestion_line(
        provider_name=provider_name,
        resets_at=row["resetsAt"],
        timezone=timezone,
        destination_name=destination,
    )
    detail = " · ".join(
        part
        for part in (
            limit_label,
            f"{_pct_text(row['pct'])} used",
            _until_label(row["resetsAt"], now),
            line,
        )
        if part
    )
    title = (
        f"{provider_name} is nearly out"
        if tier == ESCALATE_TIER
        else f"{provider_name} is about to run dry"
    )
    return {
        "id": _alert_id(card["providerKey"], row["limitKey"], row["resetsAt"], tier),
        "providerKey": card["providerKey"],
        "providerName": provider_name,
        "limitKey": row["limitKey"],
        "limitLabel": limit_label,
        "pct": row["pct"],
        "resetsAt": row["resetsAt"],
        "projectedRunDry": forecast.get("projectedRunDry"),
        "line": line,
        "suggestion": suggestion,
        "tier": tier,
        "title": title,
        "body": f"{detail}\n{suggestion}",
    }


def _prune_fired(fired: dict, now: datetime) -> dict:
    kept = {}
    for key, value in fired.items():
        parts = str(key).split("|")
        reset = parse_utc(parts[2]) if len(parts) >= 3 else None
        if reset is not None and now - reset > timedelta(days=14):
            continue
        kept[key] = value
    return kept


def _capacity_cards(connection, now: datetime) -> list[dict]:
    from spend_app.aggregate import _capacity_from_rows, _load_quota_rows

    rows = _load_quota_rows(connection, now=now)
    return _capacity_from_rows(rows, now=now, month_to_date={})


def evaluate_alerts(database_path, *, timezone: str, now: datetime | None = None) -> dict:
    from spend_app.hud_data import lane_usage_pace

    moment = (now or datetime.now(UTC)).astimezone(UTC)
    initialize(database_path)
    with connect(database_path) as connection:
        state = load_state(connection)
        cards = _capacity_cards(connection, moment)
        apply_forecasts(
            cards,
            load_pace_samples(connection, moment),
            now=moment,
            active=active_provider_keys(connection, moment),
            usage_pace=lane_usage_pace(connection, cards, now=moment),
        )
        models = majority_model_names(connection, moment)
        preferences = state["preferences"]
        quiet = in_quiet_hours(moment, timezone, preferences["quietStart"], preferences["quietEnd"])
        previous = {
            item["id"]: item
            for item in state["active"]
            if isinstance(item, dict) and item.get("id")
        }
        fired = dict(state["fired"])
        pending = dict(state["pending"])
        active = []
        seen = set()
        for card in cards:
            if card.get("isPayg"):
                continue
            destination = _destination_name(cards, card.get("providerKey"), models)
            for row in card.get("rows") or []:
                forecast = row.get("forecast")
                if not isinstance(forecast, dict) or not row.get("resetsAt"):
                    continue
                for tier, threshold in _tiers(preferences, card["providerKey"]):
                    key = _alert_id(card["providerKey"], row["limitKey"], row["resetsAt"], tier)
                    seen.add(key)
                    if not _should_signal(row, forecast, threshold, moment):
                        pending.pop(key, None)
                        continue
                    if key not in fired and quiet and not _urgent(forecast, moment):
                        pending.setdefault(key, {"since": _iso(moment)})
                        continue
                    pending.pop(key, None)
                    if key not in fired:
                        fired[key] = {"at": _iso(moment), "tier": tier}
                    alert = _build_alert(
                        card,
                        row,
                        forecast,
                        tier,
                        now=moment,
                        timezone=timezone,
                        destination=destination,
                    )
                    dismissed = previous.get(key, {}).get("dismissedAt")
                    if dismissed:
                        alert["dismissedAt"] = dismissed
                    active.append(alert)
        for key in list(pending):
            if key not in seen:
                pending.pop(key, None)
        active.sort(key=lambda item: item.get("projectedRunDry") or "")
        state["fired"] = _prune_fired(fired, moment)
        state["pending"] = pending
        state["active"] = active
        save_state(connection, state)
        return state


def save_preferences(database_path, body: dict) -> dict:
    preferences = parse_preferences(body)
    initialize(database_path)
    with connect(database_path) as connection:
        state = load_state(connection)
        state["preferences"] = preferences
        save_state(connection, state)
        return read_forecast_view(connection)


def dismiss_alert(database_path, alert_id: str) -> dict:
    initialize(database_path)
    with connect(database_path) as connection:
        state = load_state(connection)
        found = False
        for alert in state["active"]:
            if alert.get("id") == alert_id:
                alert["dismissedAt"] = _iso(datetime.now(UTC))
                found = True
        if not found:
            raise UserFacingError("Unknown alert")
        save_state(connection, state)
        return read_forecast_view(connection)


def forecast_job(database_path, timezone: str) -> None:
    import os

    if os.getenv("BURNRATE_CENTRAL_SERVER", "").strip().lower() in {"1", "true", "yes"}:
        return
    evaluate_alerts(database_path, timezone=timezone)


def register_forecast(scheduler, settings) -> None:
    scheduler.add_job(
        forecast_job,
        "interval",
        seconds=30,
        kwargs={"database_path": settings.database_path, "timezone": settings.timezone},
        id="capacity-forecast",
        coalesce=True,
        max_instances=1,
    )


def forecast_router(settings):
    from spend_app.setup_wizard import RequestTooLargeError, _bounded_json

    router = APIRouter()

    async def bounded_body(request):
        try:
            return await _bounded_json(request, require_mutation_header=False)
        except RequestTooLargeError:
            raise UserFacingError("Request too large.") from None
        except ValueError:
            raise UserFacingError("Expected a JSON object") from None

    @router.post("/api/capacity/forecast-preferences")
    async def update_preferences(request: Request):
        body = await bounded_body(request)
        return save_preferences(settings.database_path, body)

    @router.post("/api/capacity/forecast-alerts/dismiss")
    async def dismiss(request: Request):
        body = await bounded_body(request)
        alert_id = body.get("id")
        if not isinstance(alert_id, str) or not alert_id.strip():
            raise UserFacingError("Missing alert id")
        return dismiss_alert(settings.database_path, alert_id.strip())

    return router
