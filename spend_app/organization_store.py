"""Stored organization identity: one provider bucket is kept under one id.

A reporting pass files a bucket under ``<raw_id>:org:<scope>`` when the
provider confirmed the organization on that pass. A pass the provider did
not confirm must never add a second, unscoped copy of a bucket that is
already stored under its scope.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from dataclasses import dataclass

from spend_app.organization import ORGANIZATION_SOURCES, clean_scope

SCOPE_MEMORY_PREFIX = "organization.scope.v1:"
UNCONFIRMED_SCOPE_REASON = (
    "Provider did not confirm the organization for this pass. Nothing was stored; "
    "collection retries on its normal cadence."
)
_EVENT_TABLES = ("usage_events", "unpriced_usage_events")
_SOURCES_SQL = ",".join(f"'{source}'" for source in sorted(ORGANIZATION_SOURCES))

# Scopes the provider confirmed since this process started: one entry per
# database and source, in memory only. The key is recognised by a digest made
# with a secret that never leaves the process, so nothing here can be written
# anywhere or matched against another run.
_RUN_SECRET = secrets.token_bytes(32)
_CONFIRMED_THIS_RUN: dict[tuple[str, str], tuple[bytes, str]] = {}


def _run_digest(admin_key: str) -> bytes:
    return hmac.digest(_RUN_SECRET, admin_key.encode("utf-8"), "sha256")


def confirm_for_run(
    database_path: object, source: str, admin_key: str, scope: str
) -> None:
    """Note that the provider confirmed ``scope`` for this exact key."""
    _CONFIRMED_THIS_RUN[(os.fspath(database_path), source)] = (
        _run_digest(admin_key),
        scope,
    )


def confirmed_this_run(
    database_path: object, source: str, admin_key: str
) -> str | None:
    """The scope this exact key was confirmed for earlier in this process, if any.

    A key reports for one organization, so an unchanged key keeps its scope.
    A replaced key never matches, and the previous scope is not used for it.
    """
    held = _CONFIRMED_THIS_RUN.get((os.fspath(database_path), source))
    if held is not None and hmac.compare_digest(held[0], _run_digest(admin_key)):
        return held[1]
    return None


@dataclass(frozen=True)
class ScopeMemory:
    """What an install knows about the organization behind one admin source.

    ``scope`` is the last scope the provider confirmed, and ``credential``
    marks the saved credential it was confirmed for. A record with neither
    still says that scoped buckets exist for the source.
    """

    scope: str | None
    credential: str | None


def credential_mark(credential_ref: object) -> str | None:
    """Opaque mark of a saved-credential reference.

    The reference names a vault entry and is renewed whenever a key is
    saved, so a different mark means a possibly different key. It is never
    the key or anything computed from the key.
    """
    if not isinstance(credential_ref, str) or not credential_ref:
        return None
    return hashlib.sha256(f"credential-ref:{credential_ref}".encode()).hexdigest()


def read_scope_memory(
    connection: sqlite3.Connection, source: str
) -> ScopeMemory | None:
    row = connection.execute(
        "SELECT value FROM app_meta WHERE key=?", (SCOPE_MEMORY_PREFIX + source,)
    ).fetchone()
    if row is None:
        return None
    try:
        stored = json.loads(row[0])
    except (TypeError, ValueError):
        stored = None
    if not isinstance(stored, dict):
        return ScopeMemory(None, None)
    credential = stored.get("credential")
    return ScopeMemory(
        scope=clean_scope(source, stored.get("scope")),
        credential=credential if isinstance(credential, str) and credential else None,
    )


def _write_scope_memory(
    connection: sqlite3.Connection, source: str, memory: ScopeMemory
) -> None:
    connection.execute(
        "INSERT INTO app_meta(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (
            SCOPE_MEMORY_PREFIX + source,
            json.dumps(
                {"credential": memory.credential, "scope": memory.scope}, sort_keys=True
            ),
        ),
    )


def remember_scope(
    connection: sqlite3.Connection, source: str, scope: str, credential_ref: object
) -> bool:
    """Record the confirmed scope a pass is filed under; True when the record changed."""
    memory = ScopeMemory(scope=scope, credential=credential_mark(credential_ref))
    if read_scope_memory(connection, source) == memory:
        return False
    _write_scope_memory(connection, source, memory)
    return True


def unconfirmed_scope(
    connection: sqlite3.Connection, source: str, credential_ref: object
) -> tuple[str | None, bool]:
    """Decide how to file a pass whose organization the provider did not confirm.

    Called when this process has not seen the key confirmed. Returns
    ``(scope, store)``:

    - no scope was ever stored here: ``(None, True)``, stored unscoped;
    - the same saved credential confirmed a scope in an earlier run: that scope;
    - otherwise ``(None, False)``. Scoped buckets exist, and nothing proves
      this key still reports for that organization, so the pass is not stored.
    """
    memory = read_scope_memory(connection, source)
    if memory is None:
        return None, True
    mark = credential_mark(credential_ref)
    if memory.scope and mark and memory.credential == mark:
        return memory.scope, True
    return None, False


def _twin_match(twin_table: str) -> str:
    # The range lets SQLite find candidate twins through the raw_id index.
    return (
        f"FROM {twin_table} AS twin "
        "WHERE twin.raw_id > bare.raw_id || ':org:' AND twin.raw_id < bare.raw_id || ':org;' "
        "AND twin.source = bare.source AND twin.organization_scope IS NOT NULL "
        "AND twin.raw_id = bare.raw_id || ':org:' || twin.organization_scope"
    )


def _bare_rows(
    table: str, *, source: str | None, local_only: bool
) -> tuple[str, tuple]:
    conditions = ["bare.organization_scope IS NULL"]
    params: tuple = ()
    if source is None:
        conditions.append(f"bare.source IN ({_SOURCES_SQL})")
    else:
        conditions.append("bare.source = ?")
        params = (source,)
    if local_only:
        conditions.append("bare.raw_id NOT LIKE 'm:%'")
    return f"FROM {table} AS bare WHERE {' AND '.join(conditions)}", params


def _twinned_events(
    table: str, *, source: str | None, local_only: bool
) -> tuple[str, tuple]:
    rows, params = _bare_rows(table, source=source, local_only=local_only)
    twins = " OR ".join(
        f"EXISTS (SELECT 1 {_twin_match(twin)})" for twin in _EVENT_TABLES
    )
    return f"SELECT bare.id, bare.raw_id {rows} AND ({twins})", params


def _twinned_costs(*, source: str | None, local_only: bool) -> tuple[str, tuple]:
    rows, params = _bare_rows(
        "provider_cost_buckets", source=source, local_only=local_only
    )
    twin = f"SELECT twin.raw_id {_twin_match('provider_cost_buckets')} LIMIT 1"
    return f"SELECT bare.id, ({twin}) AS twin_id {rows}", params


UNSCOPED_TWIN_PROBE_SQL = (
    "SELECT "
    + " OR ".join(
        f"EXISTS ({_twinned_events(table, source=None, local_only=False)[0]})"
        for table in _EVENT_TABLES
    )
    + f" OR EXISTS (SELECT 1 FROM ({_twinned_costs(source=None, local_only=False)[0]}) "
    "WHERE twin_id IS NOT NULL)"
)


def remove_unscoped_twins(
    connection: sqlite3.Connection,
    *,
    source: str | None = None,
    local_only: bool = False,
) -> int:
    """Remove unscoped organization rows whose scoped twin is stored.

    A twin is ``<raw_id>:org:<scope>`` for the same source, so a row synced
    from another computer is only ever matched with that computer's own
    copy. Removing a local usage row is journaled by the table triggers and
    reaches a hub as a deletion. Returns the number of rows removed; a
    second run finds nothing and writes nothing.
    """
    removed = 0
    for table in _EVENT_TABLES:
        query, params = _twinned_events(table, source=source, local_only=local_only)
        for row_id, raw_id in connection.execute(query, params).fetchall():
            connection.execute(f"DELETE FROM {table} WHERE id=?", (row_id,))
            connection.execute(
                "DELETE FROM coverage_gap_events WHERE raw_id=?", (raw_id,)
            )
            connection.execute(
                "DELETE FROM pricing_gap_events WHERE raw_id=?", (raw_id,)
            )
            removed += 1
    query, params = _twinned_costs(source=source, local_only=local_only)
    for row_id, twin_id in connection.execute(query, params).fetchall():
        if twin_id is None:
            continue
        connection.execute("DELETE FROM provider_cost_buckets WHERE id=?", (row_id,))
        if not twin_id.startswith("m:"):
            # The charge journal carries no deletions. Announce the kept twin
            # again; a hub drops this computer's unscoped copy when it arrives.
            connection.execute(
                "UPDATE provider_cost_buckets SET ingested_at=ingested_at WHERE raw_id=?",
                (twin_id,),
            )
        removed += 1
    return removed


def note_stored_scopes(connection: sqlite3.Connection) -> None:
    """Record that scoped buckets exist for installs upgraded from before scopes were remembered.

    The scope itself is not adopted: nothing proves the present key is the
    one it was confirmed for. Until the provider confirms it again, an
    unconfirmed pass is retried instead of being stored unscoped.
    """
    for source in sorted(ORGANIZATION_SOURCES):
        if read_scope_memory(connection, source) is not None:
            continue
        if any(
            connection.execute(
                f"SELECT 1 FROM {table} WHERE source=? AND raw_id NOT LIKE 'm:%' "
                "AND organization_scope IS NOT NULL LIMIT 1",
                (source,),
            ).fetchone()
            for table in (*_EVENT_TABLES, "provider_cost_buckets")
        ):
            _write_scope_memory(connection, source, ScopeMemory(None, None))
