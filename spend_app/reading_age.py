"""When a limit reading was really taken, and what follows from its age.

A poll re-reads whatever a provider's own tool last saved, so ``polled_at``
says when BURNRATE last confirmed a value, not when the provider reported it.
The Claude lanes read a cache that may be days old, so their rows also carry
``observed_at``: the time the source itself gives for the reading. A row
without one (stored by an older version, pushed by an older computer, or from
a source that does not say) has an unknown age. It is never assumed fresh.

Everything here is a pure function of values already loaded, so choosing and
describing a reading costs the HUD no extra query.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from spend_app.provider_urgency import profile_family
from spend_app.timeutil import parse_utc

# A reading older than this is old. It is flagged only while its tool is in
# use; an idle tool's last reading is expected to age. A day, not minutes:
# Claude Code was measured going half an hour and longer without refreshing its
# cached usage while in constant use, so a short span would flag a healthy
# meter most of the time and teach people to ignore the warning. The age itself
# is always shown, whatever it is.
OLD_AFTER_SECONDS = 24 * 60 * 60
# How far an observation may sit after the poll that read it, or after now,
# before the clocks are taken to disagree. A source can refresh while a poll is
# running, and a hub already allows a pushed poll time this much.
CLOCK_TOLERANCE = timedelta(minutes=5)

_OLDEST = datetime.min.replace(tzinfo=UTC)


def _text(moment: datetime) -> str:
    return (
        moment.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )


def canonical(value: object) -> str | None:
    """``value`` as the stored form of an observation time, or None when it is not a timestamp."""
    moment = parse_utc(value)
    return None if moment is None else _text(moment)


def tracked(provider_key: object) -> bool:
    """True for lanes whose sources state when a reading was taken: Claude Code and its extra accounts."""
    return profile_family(provider_key) == "claude-code"


def believable(
    observed_at: object, polled_at: object, now: datetime | None = None
) -> datetime | None:
    """The time a reading was taken, when the stored one can be trusted.

    A reading cannot have been taken after the poll that read it, or after
    now. Past the tolerance a clock was changed in between (or the file came
    from another computer), so the age is unknown, not zero.
    """
    observed, polled = parse_utc(observed_at), parse_utc(polled_at)
    if observed is None or polled is None or observed - polled > CLOCK_TOLERANCE:
        return None
    if now is not None and observed - now > CLOCK_TOLERANCE:
        return None
    return min(observed, polled)


def observed_time(row: dict, now: datetime | None = None) -> datetime | None:
    """When ``row``'s reading was taken, or None when it holds no reading or its age is unknown.

    Only tracked lanes answer. A Codex row can carry ``observed_at`` too, put
    there from its verified record when it is read, and that one keeps meaning
    what it always meant.
    """
    if row.get("unit") == "unavailable" or not tracked(row.get("provider_key")):
        return None
    return believable(row.get("observed_at"), row.get("polled_at"), now)


def _polled(row: dict) -> datetime:
    return parse_utc(row.get("polled_at")) or _OLDEST


def _last_highest(rows: Sequence[dict], ranks: Sequence) -> dict:
    """The row that ranks highest; of rows that rank the same, the later one, as the choice always was."""
    best = 0
    for index in range(1, len(rows)):
        if ranks[index] >= ranks[best]:
            best = index
    return rows[best]


def newest(rows: Sequence[dict], now: datetime | None = None) -> dict | None:
    """The row to show for one limit, given each computer's latest row for it.

    When every reading has a known observation time, the reading observed last
    wins (the later poll breaks a tie), and a computer that has no reading
    does not hide it. An idle computer keeps re-reading the same old cached
    value, so its poll time says nothing about how current that value is.

    When any reading's time is unknown (an older computer's, an older hub's,
    another provider's), the row polled last wins, exactly as it did before
    observation times existed. Comparing a known observation time with
    another row's poll time would rank a computer in use, whose cache may be
    half an hour old, below an idle one that polled a minute ago.
    """
    if not rows:
        return None
    # Each time is parsed once: this runs for every limit on every HUD read.
    readings = [row for row in rows if row.get("unit") != "unavailable"]
    ranks = []
    for row in readings:
        observed = observed_time(row, now)
        if observed is None:
            break
        ranks.append((observed, _polled(row)))
    else:
        if readings:
            return _last_highest(readings, ranks)
    return _last_highest(rows, [_polled(row) for row in rows])


def received(
    observed_at: object, pushed_poll: datetime, stored_poll: datetime
) -> str | None:
    """A pushed observation time as a hub stores it, or None when the push states no usable one.

    A hub clamps a pushed poll time (``pushed_poll``) to its own clock before
    storing it (``stored_poll``). The observation moves by the same amount, so
    the reading keeps the age its computer measured on its own clock: a
    computer whose clock runs ahead cannot date a reading in the hub's future,
    and an old reading it sends again stays old.
    """
    observed = parse_utc(observed_at)
    if observed is None:
        return None
    try:
        return _text(stored_poll - (pushed_poll - observed))
    except OverflowError:
        return None


def describe(row: dict, now: datetime, *, in_use: bool) -> dict:
    """What a card shows about the age of ``row``'s reading.

    ``state`` is ``fresh`` (no older than ``OLD_AFTER_SECONDS``, a day),
    ``old`` (older, tool idle), ``old_in_use`` (older while the tool is in
    use: the one state that is flagged) or ``unknown``. A time later than now
    is unknown too, never fresh.
    """
    observed = observed_time(row, now)
    if observed is None:
        return {"observedAt": None, "state": "unknown"}
    if (now - observed).total_seconds() <= OLD_AFTER_SECONDS:
        state = "fresh"
    else:
        state = "old_in_use" if in_use else "old"
    return {"observedAt": _text(observed), "state": state}
