"""Standing source facts: what a source could never read, not what this pass found.

A pass reports ``partial`` only for a problem it met itself. A transcript line
that can never parse, or a session whose coarse history cannot be attributed to
one provider, is a standing fact: the same bytes produce the same result on
every later pass, so re-reporting it makes the source look permanently
incomplete and hides a real failure. Those facts are counted here once, with
the time they were first seen, so diagnostics can still show them.

The tally is one small ``app_meta`` value per source, rewritten only when a
count or its first-seen time changes. Nothing here scans history.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from spend_app.db import utc_now
from spend_app.timeutil import iso_utc, parse_utc

PREFIX = "ingest.standing.v1:"
_END = PREFIX[:-1] + chr(ord(PREFIX[-1]) + 1)

QUARANTINED_LINES = "quarantined_lines"
AMBIGUOUS_SESSIONS = "ambiguous_sessions"
UNVERIFIED_SWITCHES = "unverified_provider_switches"


def _key(source: str) -> str:
    return PREFIX + str(source)


def read(connection, source: str) -> list[dict]:
    """The standing facts recorded for one source, or an empty list."""
    try:
        row = connection.execute(
            "SELECT value FROM app_meta WHERE key=?", (_key(source),)
        ).fetchone()
    except sqlite3.Error:
        return []
    return _items(row[0] if row else None)


def read_all(connection) -> dict[str, list[dict]]:
    """Every source's standing facts, keyed by source. One indexed range read."""
    try:
        rows = connection.execute(
            "SELECT key, value FROM app_meta WHERE key >= ? AND key < ?",
            (PREFIX, _END),
        ).fetchall()
    except sqlite3.Error:
        return {}
    found = {}
    for row in rows:
        source = str(row[0])[len(PREFIX) :]
        items = _items(row[1])
        if source and items:
            found[source] = items
    return found


def _items(value) -> list[dict]:
    try:
        items = json.loads(value) if value else []
    except (TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    return [
        item
        for item in items
        if isinstance(item, dict) and isinstance(item.get("kind"), str)
    ]


def note(
    connection,
    source: str,
    kind: str,
    count: int,
    *,
    files: int | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """Record one standing fact, keeping its first-seen time; zero clears it.

    Called inside the ingest transaction that saved the pass, so the tally can
    never claim a fact whose rows did not commit. The row is left untouched
    when nothing changed, which is the normal case for every later pass.
    """
    count = max(0, int(count or 0))
    items = read(connection, source)
    current = next((item for item in items if item["kind"] == kind), None)
    if count == 0:
        if current is None:
            return items
        items = [item for item in items if item["kind"] != kind]
    else:
        updated = {
            "kind": kind,
            "count": count,
            "firstSeenAt": str((current or {}).get("firstSeenAt") or _stamp(now)),
        }
        if files is not None:
            updated["files"] = max(0, int(files))
        if current == updated:
            return items
        items = sorted(
            [item for item in items if item["kind"] != kind] + [updated],
            key=lambda item: item["kind"],
        )
    if items:
        connection.execute(
            "INSERT INTO app_meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_key(source), json.dumps(items, sort_keys=True, separators=(",", ":"))),
        )
    else:
        connection.execute("DELETE FROM app_meta WHERE key=?", (_key(source),))
    return items


def _stamp(now: datetime | None) -> str:
    return utc_now() if now is None else iso_utc(now)


def stamp(value) -> datetime | None:
    """Parse a recorded first-seen value, or None when it is not a timestamp."""
    return parse_utc(value)


def describe(item: dict) -> str:
    """Plain sentence for diagnostics: what is standing, and since when."""
    kind = item.get("kind")
    count = int(item.get("count") or 0)
    files = item.get("files")
    since = stamp(item.get("firstSeenAt"))
    suffix = f" since {since.date().isoformat()}" if since is not None else ""
    if kind == QUARANTINED_LINES:
        text = f"{count} line" + ("" if count == 1 else "s")
        if isinstance(files, int) and files > 0:
            text += f" in {files} file" + ("" if files == 1 else "s")
        return f"{text} could not be read{suffix}."
    if kind == AMBIGUOUS_SESSIONS:
        text = f"{count} session" + ("" if count == 1 else "s")
        return f"{text} could not be attributed to one provider{suffix}."
    if kind == UNVERIFIED_SWITCHES:
        text = f"{count} historical provider switch" + ("" if count == 1 else "es")
        return f"{text} could not be verified{suffix}."
    return f"{count} standing issue(s){suffix}."
