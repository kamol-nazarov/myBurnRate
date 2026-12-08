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
# How far an observation may sit after the poll that read it before the two
# clocks are taken to disagree. A source can refresh while a poll is running,
# and a hub already allows a pushed poll time this much.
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


def believable(observed_at: object, polled_at: object) -> datetime | None:
    """The time a reading was taken, when the stored one can be trusted.

    A reading cannot have been taken after the poll that read it. Past the
    tolerance the clock was changed between the two (or the file came from
    another computer), so the age is unknown, not zero.
    """
    observed, polled = parse_utc(observed_at), parse_utc(polled_at)
    if observed is None or polled is None or observed - polled > CLOCK_TOLERANCE:
        return None
    return min(observed, polled)


def observed_time(row: dict) -> datetime | None:
    """When ``row``'s reading was taken, or None when it holds no reading or its age is unknown.

    Only tracked lanes answer. A Codex row can carry ``observed_at`` too, put
    there from its verified record when it is read, and that one keeps meaning
    what it always meant.
    """
    if row.get("unit") == "unavailable" or not tracked(row.get("provider_key")):
        return None
    return believable(row.get("observed_at"), row.get("polled_at"))


def rank(row: dict) -> tuple[int, datetime, datetime]:
    """Order for choosing one reading of a limit among several computers; the highest wins.

    A reading whose observation time is known beats one whose time is not, and
    among those the one observed last wins. Rows without a known time (another
    provider's, an older computer's, an unavailable one) keep the order they
    always had among themselves: the latest poll wins. Equal observation times
    fall back to the later poll.
    """
    polled = parse_utc(row.get("polled_at")) or _OLDEST
    observed = observed_time(row)
    return (0, polled, polled) if observed is None else (1, observed, polled)


def received(
    observed_at: object, pushed_poll: datetime, stored_poll: datetime
) -> str | None:
    """A pushed observation time as a hub stores it, or None when the push states none.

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
    use: the one state that is flagged) or ``unknown``.
    """
    observed = observed_time(row)
    if observed is None:
        return {"observedAt": None, "state": "unknown"}
    if (now - observed).total_seconds() <= OLD_AFTER_SECONDS:
        state = "fresh"
    else:
        state = "old_in_use" if in_use else "old"
    return {"observedAt": _text(observed), "state": state}
