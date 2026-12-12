"""Plan-terms and release migrations: stable plans with inclusive,
nonoverlapping effective terms (schema 10) plus the additive Release A
epoch/progress objects (schema 11)."""

import sqlite3
import uuid
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from spend_app.schema_handoff import DatabaseUpgradedError


class _NeedsCreation(Exception):
    """The database is not current: the schema work must be done under the first-create lock."""


def _matches_first_creation(source: sqlite3.Connection) -> bool:
    """Only a known prefix of BURNRATE's schema may resume after a killed creator.

    Called only under the startup lock with a matching file identity, before
    a schema version was committed. Compare the actual DDL to an empty store
    built by this version without making any changes to the original file.
    """
    from spend_app.db import (
        SCHEMA_SQL,
        ensure_activity_table_shapes,
        ensure_quota_pace_table,
        migrate_release_a,
    )

    def objects(connection):
        return {
            tuple(row)
            for row in connection.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'"
            )
        }

    if (
        source.execute("PRAGMA user_version").fetchone()[0]
        or source.execute("PRAGMA application_id").fetchone()[0]
    ):
        return False
    actual = objects(source)
    if not actual:
        return True
    if not any(kind == "table" and name == "app_meta" for kind, name, _ in actual):
        return False
    with closing(sqlite3.connect(":memory:")) as baseline:
        baseline.executescript(SCHEMA_SQL)
        allowed = objects(baseline)
        ensure_activity_table_shapes(baseline)
        ensure_quota_pace_table(baseline)
        migrate_release_a(baseline)
        allowed.update(objects(baseline))
    return (
        actual <= allowed
        and source.execute(
            "SELECT 1 FROM app_meta WHERE key='schema_version'"
        ).fetchone()
        is None
    )


def upgrade_database(path: Path, initialize_base):
    """Bring the database to the current schema, creating it if need be.

    A current database is recognised without any lock. Anything else is done by one thread at a
    time (see ``db_lock.first_create``), after looking at the file again: the thread that waited
    usually finds it finished.
    """
    from spend_app import db_lock

    path = Path(path)
    try:
        return _upgrade(path, initialize_base, may_create=False)
    except _NeedsCreation:
        with db_lock.first_create(path):
            return _upgrade(path, initialize_base, may_create=True)


def _upgrade(path: Path, initialize_base, *, may_create: bool):
    from spend_app import db_lock
    from spend_app.db import (
        LOCAL_USAGE_HISTORY_INDEXES,
        SCHEMA_VERSION,
        TRAYCER_SOURCE_INDEXES,
        _is_readonly_recovery_error,
        _is_sqlite_corruption_error,
        _recovery_lock,
        backfill_event_epochs,
        backup_database,
        connect,
        connect_readonly,
        ensure_local_usage_history_indexes,
        ensure_quota_pace_table,
        ensure_sweep_tracking,
        ensure_traycer_source_indexes,
        ensure_usage_cache_links,
        full_integrity_ok,
        migrate_release_a,
        sweep_tracking_ready,
        usage_cache_links_ready,
    )

    path = Path(path)
    version = 0
    unknown_version = False
    current = False
    pace_ready = False
    local_history_ready = False
    traycer_indexes_ready = False
    pending_ready = False
    existing = path.is_file() and path.stat().st_size > 0
    if path.is_file():

        def _inspect_source(
            source: sqlite3.Connection, *, allow_rw_fallback: bool
        ) -> tuple[int, bool, bool, bool, bool, bool, bool]:
            inspected_version = 0
            inspected_unknown = False
            inspected_current = False
            inspected_pace_ready = False
            inspected_local_history_ready = False
            inspected_traycer_indexes_ready = False
            inspected_pending_ready = False
            try:
                inspected_version = int(
                    source.execute(
                        "SELECT value FROM app_meta WHERE key='schema_version'"
                    ).fetchone()[0]
                )
                if inspected_version > SCHEMA_VERSION:
                    raise DatabaseUpgradedError(
                        inspected_version, SCHEMA_VERSION, path=path
                    )
                columns = {
                    row[1] for row in source.execute("PRAGMA table_info(subscriptions)")
                }
                plan_columns = {
                    row[1]
                    for row in source.execute("PRAGMA table_info(subscription_plans)")
                }
                mutation_columns = {
                    row[1]
                    for row in source.execute(
                        "PRAGMA table_info(subscription_mutations)"
                    )
                }
                daily_columns = {
                    row[1]
                    for row in source.execute(
                        "PRAGMA table_info(subscription_daily_costs)"
                    )
                }
                # Additive sample tables (PACE_SCHEMA_SQL): pace and balance history.
                inspected_pace_ready = (
                    source.execute(
                        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                        "AND name IN ('quota_pace_samples', 'balance_samples')"
                    ).fetchone()[0]
                    == 2
                )
                inspected_local_history_ready = source.execute(
                    "SELECT COUNT(*) FROM sqlite_master "
                    "WHERE type='index' AND name IN (?,?)",
                    tuple(LOCAL_USAGE_HISTORY_INDEXES),
                ).fetchone()[0] == len(LOCAL_USAGE_HISTORY_INDEXES)
                expected_perf_indexes = (
                    *TRAYCER_SOURCE_INDEXES,
                    "idx_unpriced_usage_session",
                    "idx_quotas_polled_at",
                    "idx_quotas_lane_polled",
                    "idx_ingest_runs_source_status_finished",
                )
                inspected_traycer_indexes_ready = source.execute(
                    "SELECT COUNT(*) FROM sqlite_master "
                    f"WHERE type='index' AND name IN ({','.join('?' for _ in expected_perf_indexes)})",
                    expected_perf_indexes,
                ).fetchone()[0] == len(expected_perf_indexes)
                inspected_pending_ready = sweep_tracking_ready(
                    source
                ) and usage_cache_links_ready(source)
                inspected_current = (
                    inspected_version == SCHEMA_VERSION
                    and "plan_id" in columns
                    and "end_date" in plan_columns
                    and "request_id" in mutation_columns
                    and "cost_decimal" in daily_columns
                    and "usage_rows_changed"
                    in {c[1] for c in source.execute("PRAGMA table_info(ingest_runs)")}
                    and all(
                        "credit_usage"
                        in {c[1] for c in source.execute(f"PRAGMA table_info({table})")}
                        for table in ("usage_events", "unpriced_usage_events")
                    )
                )
            except (sqlite3.Error, TypeError, ValueError) as exc:
                if allow_rw_fallback and _is_readonly_recovery_error(path, exc):
                    raise
                if isinstance(
                    exc, sqlite3.DatabaseError
                ) and _is_sqlite_corruption_error(exc):
                    raise
                if isinstance(exc, sqlite3.Error):
                    msg = str(exc).lower()
                    if not (
                        isinstance(exc, sqlite3.OperationalError)
                        and ("no such table" in msg or "no such column" in msg)
                    ):
                        raise
                inspected_unknown = existing
                tables = {
                    row[0]
                    for row in source.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                # Preserve the documented pre-version activity-only upgrade,
                # but never initialize an unrelated database in place.
                if tables - {"sqlite_sequence"} == {"quotas", "agent_runs"}:
                    inspected_unknown = False
                elif (
                    inspected_unknown
                    and may_create
                    and db_lock.interrupted_creation(path)
                    and _matches_first_creation(source)
                ):
                    inspected_unknown = False
                    inspected_version = 0
            return (
                inspected_version,
                inspected_unknown,
                inspected_current,
                inspected_pace_ready,
                inspected_local_history_ready,
                inspected_traycer_indexes_ready,
                inspected_pending_ready,
            )

        try:
            with connect_readonly(path) as source:
                (
                    version,
                    unknown_version,
                    current,
                    pace_ready,
                    local_history_ready,
                    traycer_indexes_ready,
                    pending_ready,
                ) = _inspect_source(source, allow_rw_fallback=True)
        except sqlite3.OperationalError as exc:
            if not _is_readonly_recovery_error(path, exc):
                raise
            with _recovery_lock(path):
                if not path.is_file():
                    raise FileNotFoundError(path) from exc
                rw_uri = path.resolve().as_uri() + "?mode=rw"
                rw_conn = sqlite3.connect(rw_uri, uri=True, timeout=15)
            try:
                rw_conn.execute("PRAGMA busy_timeout=15000")
                (
                    version,
                    unknown_version,
                    current,
                    pace_ready,
                    local_history_ready,
                    traycer_indexes_ready,
                    pending_ready,
                ) = _inspect_source(rw_conn, allow_rw_fallback=False)
            finally:
                rw_conn.close()
        if current:
            # A current database needs only the missing additive objects.
            if not (
                pace_ready
                and local_history_ready
                and traycer_indexes_ready
                and pending_ready
            ):
                with connect(path) as connection:
                    if not pace_ready:
                        ensure_quota_pace_table(connection)
                    if not local_history_ready:
                        ensure_local_usage_history_indexes(connection)
                    if not traycer_indexes_ready:
                        ensure_traycer_source_indexes(connection)
                    if not pending_ready:
                        ensure_sweep_tracking(connection)
                        ensure_usage_cache_links(connection)
            return
        if not may_create:
            raise _NeedsCreation
        if existing:
            target = (
                path.parent
                / "backups"
                / (
                    "pre-subscription-terms-"
                    + datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
                    + "-"
                    + uuid.uuid4().hex
                    + ".db"
                )
            )
            try:
                backup_database(path, target)
                with connect_readonly(target) as backup:
                    if not full_integrity_ok(backup):
                        raise RuntimeError("Invalid backup")
            except Exception as exc:
                raise RuntimeError(
                    "Subscription migration backup failed; database was not upgraded"
                ) from exc
        if unknown_version:
            raise RuntimeError(
                "Existing database schema could not be identified; backup created and upgrade stopped safely"
            )
    if not may_create:
        raise _NeedsCreation
    if version < 9:
        if not existing:
            db_lock.mark_creating(path)
        initialize_base(path)
    with connect(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS subscription_plans(id INTEGER PRIMARY KEY, version INTEGER NOT NULL DEFAULT 1, end_date TEXT)"
        )
        plan_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(subscription_plans)")
        }
        if "end_date" not in plan_columns:
            connection.execute(
                "ALTER TABLE subscription_plans ADD COLUMN end_date TEXT"
            )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS subscription_mutations(request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, response TEXT NOT NULL)"
        )
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(subscriptions)")
        }
        if "plan_id" not in columns:
            connection.execute(
                "ALTER TABLE subscriptions ADD COLUMN plan_id INTEGER REFERENCES subscription_plans(id)"
            )
        # Every existing row is one real plan; do not invent older revisions or
        # collapse legitimate plans that happen to use the same tool.
        for row in connection.execute(
            "SELECT id,end_date FROM subscriptions WHERE plan_id IS NULL"
        ).fetchall():
            connection.execute(
                "INSERT OR IGNORE INTO subscription_plans(id,end_date) VALUES(?,?)",
                (row[0], row[1]),
            )
            connection.execute(
                "UPDATE subscriptions SET plan_id=id WHERE id=?", (row[0],)
            )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_subscription_terms_plan ON subscriptions(plan_id,start_date)"
        )
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(subscription_daily_costs)")
        }
        if "cost_decimal" not in columns:
            connection.execute(
                "ALTER TABLE subscription_daily_costs ADD COLUMN cost_decimal TEXT"
            )
        bounds = connection.execute(
            "SELECT MIN(date),MAX(date) FROM subscription_daily_costs"
        ).fetchone()
        if bounds[0]:
            from datetime import date

            from spend_app.subscriptions import materialize_subscription_days

            materialize_subscription_days(
                connection,
                start=date.fromisoformat(bounds[0]),
                end=date.fromisoformat(bounds[1]),
            )
        # Release A additive objects (event epoch column + indexes, progress
        # state): idempotent, applied to every database below the current
        # version, with the transaction rolling back on failure so the
        # verified old database survives.
        migrate_release_a(connection)
        backfill_event_epochs(connection)
        ensure_sweep_tracking(connection)
        ensure_usage_cache_links(connection)
        # Reports fetch the project of selected sessions, never search by
        # project. Retire only the original index, after the verified backup.
        legacy = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_usage_events_project'"
        ).fetchone()
        if (
            legacy
            and legacy[0]
            == "CREATE INDEX idx_usage_events_project ON usage_events(project)"
        ):
            connection.execute("DROP INDEX idx_usage_events_project")
        connection.execute(
            "INSERT INTO app_meta(key, value) VALUES('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(SCHEMA_VERSION),),
        )
    if version < 9:
        db_lock.finish_creation(path)
