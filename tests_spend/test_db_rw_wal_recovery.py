"""Tests for SQLite read/write separation, WAL maintenance, verified backups,
corrupt-DB quarantine/recovery, and scheduler wake-from-sleep resilience."""

from __future__ import annotations

from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import json
import os
import sqlite3
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spend_app import aggregate, auth_model, db, hud_data, native_usage, plans_value_store, scheduler, subscription_schema
from spend_app.config import ROOT, Settings
from spend_app.db import (
    SCHEMA_VERSION,
    UsageEvent,
    backup_database,
    connect,
    connect_readonly,
    initialize,
    maintenance_checkpoint_and_optimize,
    maybe_create_verified_backup,
    prune_automatic_backups,
    recover_corrupt_database,
    upsert_usage_event,
)
from spend_app.pricing import PricingEngine


def _make_settings(db_path: Path) -> Settings:
    return Settings(
        database_path=db_path,
        pricing_path=ROOT / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40_000,
    )


def _sample_event(raw_id: str = "codex-local:s1:e1", tokens: int = 1000) -> UsageEvent:
    return UsageEvent(
        source="codex_local",
        tool_key="codex",
        model_key="gpt-5.6-sol",
        occurred_at="2026-08-30T20:00:00Z",
        session_id="session-1",
        project="northwind",
        input_tokens=tokens,
        cached_input_tokens=200,
        cache_write_tokens=0,
        cache_write_1h_tokens=0,
        output_tokens=150,
        reasoning_tokens=0,
        cost_usd=0.01,
        computed_cost_usd=0.01,
        raw_id=raw_id,
        ingested_at="2026-08-30T20:01:00Z",
        is_exact=True,
    )


# ---------------------------------------------------------------------------
# connect() & connect_readonly()
# ---------------------------------------------------------------------------


def test_connect_sets_busy_timeout_and_keeps_one_arg_signature(tmp_path: Path) -> None:
    db_path = tmp_path / "rw.db"
    initialize(db_path)
    with connect(db_path) as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_connect_readonly_enforces_query_only_no_wal_no_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "ro.db"
    initialize(db_path)

    executed_sql: list[str] = []
    committed = 0
    real_connect = sqlite3.connect

    class SpyConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        @property
        def row_factory(self):
            return self._inner.row_factory

        @row_factory.setter
        def row_factory(self, val) -> None:
            self._inner.row_factory = val

        def execute(self, sql: str, *args, **kwargs):
            executed_sql.append(sql)
            return self._inner.execute(sql, *args, **kwargs)

        def commit(self) -> None:
            nonlocal committed
            committed += 1
            self._inner.commit()

        def close(self) -> None:
            self._inner.close()

    monkeypatch.setattr(db.sqlite3, "connect", lambda *a, **k: SpyConn(real_connect(*a, **k)))
    with connect_readonly(db_path, busy_timeout_ms=12345) as conn:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 12345
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO app_meta(key, value) VALUES('k', 'v')")
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE forbidden(id INT)")

    assert committed == 0
    assert not any("journal_mode" in sql.lower() for sql in executed_sql)
    assert any("query_only=on" in sql.lower() for sql in executed_sql)


def test_connect_readonly_raises_filenotfound_without_creating_file_or_parents(
    tmp_path: Path,
) -> None:
    missing_parent = tmp_path / "does_not_exist"
    missing_db = missing_parent / "spend.db"
    with pytest.raises(FileNotFoundError):
        with connect_readonly(missing_db):
            pass
    assert not missing_db.exists()
    assert not missing_parent.exists()


def test_connect_readonly_supports_memory_and_closes_on_pragma_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with connect_readonly(Path(":memory:")) as conn:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE nope(x INT)")

    db_path = tmp_path / "pragma_fail.db"
    initialize(db_path)
    closed = 0

    class FailingConn:
        row_factory = None

        def execute(self, _sql: str):
            raise sqlite3.OperationalError("query_only pragma failed")

        def close(self) -> None:
            nonlocal closed
            closed += 1

    monkeypatch.setattr(db.sqlite3, "connect", lambda *a, **k: FailingConn())
    with pytest.raises(sqlite3.OperationalError, match="query_only pragma failed"):
        with connect_readonly(db_path):
            pass
    assert closed == 1


# ---------------------------------------------------------------------------
# maintenance_checkpoint_and_optimize()
# ---------------------------------------------------------------------------


def test_maintenance_checkpoint_and_optimize_checkpoints_wal_and_validates_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "wal_maint.db"
    initialize(db_path)

    # Reject invalid checkpoint modes (even before touching disk)
    for bad_mode in ("FULL", "RESTART", "passive", "PASSIVE; DROP TABLE app_meta", "", None):
        with pytest.raises(ValueError, match="Unsupported WAL checkpoint mode"):
            maintenance_checkpoint_and_optimize(db_path, mode=bad_mode)  # type: ignore[arg-type]

    # Nonexistent file returns ok=False without creating a database
    missing = tmp_path / "absent.db"
    missing_res = maintenance_checkpoint_and_optimize(missing, mode="PASSIVE")
    assert missing_res["ok"] is False
    assert not missing.exists()

    # Keep a connection open with autocheckpoint disabled so WAL pages accumulate
    with closing(sqlite3.connect(db_path)) as holder:
        holder.execute("PRAGMA journal_mode=WAL")
        holder.execute("PRAGMA wal_autocheckpoint=0")
        for idx in range(50):
            holder.execute(
                "INSERT INTO app_meta(key, value) VALUES(?, ?)",
                (f"wal-test-{idx}", "x" * 2048),
            )
        holder.commit()
        wal_file = Path(f"{db_path}-wal")
        assert wal_file.is_file() and wal_file.stat().st_size > 0

        # Spy on PRAGMA statements to verify analysis_limit and optimize run
        seen_pragmas: list[str] = []
        real_connect = sqlite3.connect

        class SpyMaintConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def execute(self, sql: str, *args, **kwargs):
                seen_pragmas.append(sql)
                return self._inner.execute(sql, *args, **kwargs)

            def close(self) -> None:
                self._inner.close()

        monkeypatch.setattr(db.sqlite3, "connect", lambda *a, **k: SpyMaintConn(real_connect(*a, **k)))
        passive = maintenance_checkpoint_and_optimize(db_path, mode="PASSIVE")
        assert passive["ok"] is True
        assert passive["mode"] == "PASSIVE"
        assert passive["busy"] == 0
        assert passive["walPages"] > 0
        assert passive["checkpointedPages"] == passive["walPages"]
        assert any("PRAGMA analysis_limit=400" in s for s in seen_pragmas)
        assert any("PRAGMA optimize" in s for s in seen_pragmas)

        trunc = maintenance_checkpoint_and_optimize(db_path, mode="TRUNCATE")
        assert trunc["ok"] is True
        assert trunc["mode"] == "TRUNCATE"
        assert trunc["busy"] == 0
        assert trunc["walPages"] == 0
        assert wal_file.stat().st_size == 0


# ---------------------------------------------------------------------------
# maybe_create_verified_backup()
# ---------------------------------------------------------------------------


def test_maybe_create_verified_backup_throttles_prunes_and_preserves_manual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "spend.db"
    initialize(db_path)
    with connect(db_path) as conn:
        upsert_usage_event(conn, _sample_event())

    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    manual_file = backups_dir / "my-manual-backup.db"
    manual_file.write_bytes(b"user-owned-manual-backup")
    manual_dir = backups_dir / "keep-me-folder"
    manual_dir.mkdir()
    (manual_dir / "notes.txt").write_text("keep", encoding="utf-8")

    monkeypatch.setenv("BURNRATE_BACKUP_RETENTION_COUNT", "3")
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)

    # First backup succeeds and passes quick_check
    b1 = maybe_create_verified_backup(db_path, interval_seconds=3600, now=t0)
    assert b1 is not None
    assert b1.is_file()
    assert b1.name.startswith("auto-verified-") and b1.name.endswith(".db")
    with connect_readonly(b1) as conn:
        assert [tuple(r) for r in conn.execute("PRAGMA quick_check").fetchall()] == [("ok",)]
        assert conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 1

    # Throttled within interval
    assert maybe_create_verified_backup(db_path, interval_seconds=3600, now=t0 + timedelta(minutes=30)) is None

    # Create 4 more backups past interval -> retention keeps 3 newest automatic backups
    created = [b1]
    for step in range(1, 5):
        nxt = maybe_create_verified_backup(
            db_path, interval_seconds=3600, now=t0 + timedelta(hours=step * 2)
        )
        assert nxt is not None
        created.append(nxt)

    remaining_auto = sorted(p for p in backups_dir.iterdir() if p.name.startswith("auto-verified-"))
    assert len(remaining_auto) == 3
    assert {p.name for p in remaining_auto} == {p.name for p in created[-3:]}
    assert manual_file.is_file() and manual_file.read_bytes() == b"user-owned-manual-backup"
    assert manual_dir.is_dir() and (manual_dir / "notes.txt").is_file()

    # Manual call to prune_automatic_backups also respects retention and leaves manual untouched
    assert prune_automatic_backups(backups_dir, keep=2) == 1
    assert len([p for p in backups_dir.iterdir() if p.name.startswith("auto-verified-")]) == 2
    assert manual_file.is_file() and manual_dir.is_dir()


def test_maybe_create_verified_backup_unlinks_failed_quick_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "spend.db"
    initialize(db_path)

    def write_corrupt_target(_src: Path, dst: Path) -> Path:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"not-a-valid-sqlite-backup" * 10)
        return dst

    monkeypatch.setattr(db, "backup_database", write_corrupt_target)
    result = maybe_create_verified_backup(db_path, interval_seconds=0)
    assert result is None
    backups_dir = tmp_path / "backups"
    assert not list(backups_dir.glob("auto-verified-*.db"))


# ---------------------------------------------------------------------------
# recover_corrupt_database() + initialize()
# ---------------------------------------------------------------------------


def test_recover_corrupt_db_quarantines_sidecars_restores_backup_and_records_meta(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "spend.db"
    initialize(db_path)
    with connect(db_path) as conn:
        upsert_usage_event(conn, _sample_event(raw_id="survive:1", tokens=4242))

    # Populate memo/migration caches so we verify recovery clears them
    resolved = str(db_path.resolve())
    db._USAGE_KEYS_READY.add(resolved)
    db._RETIRED_USAGE_CHECKED.add(resolved)
    db._GROK_DEDUPE_CHECKED.add(resolved)
    db._MUSE_ROLLUP_CHECKED.add(resolved)
    aggregate._memo("summary", (resolved, "dummy"), lambda: {"stale": True})
    plans_value_store._memo((resolved, "dummy"), lambda: {"stale": True})

    # Take verified backup
    backup = maybe_create_verified_backup(db_path, interval_seconds=0)
    assert backup is not None

    # Corrupt spend.db and place -wal and -shm sidecars
    db_path.write_bytes(b"CORRUPT-HEADER-GARBAGE" * 128)
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    wal_path.write_bytes(b"corrupt-wal-bytes")
    shm_path.write_bytes(b"corrupt-shm-bytes")

    initialize(db_path)

    # All 3 corrupt files quarantined with 0o600 permissions on POSIX
    corrupt_dirs = sorted((tmp_path / "backups").glob("corrupt-*"))
    assert len(corrupt_dirs) == 1
    qdir = corrupt_dirs[0]
    for name in ("spend.db", "spend.db-wal", "spend.db-shm"):
        qfile = qdir / name
        assert qfile.is_file()
        if os.name != "nt":
            assert (qfile.stat().st_mode & 0o777) == 0o600

    # Data restored cleanly and receipt recorded in app_meta['db_recovery.last']
    with connect_readonly(db_path) as conn:
        assert [tuple(r) for r in conn.execute("PRAGMA quick_check").fetchall()] == [("ok",)]
        row = conn.execute("SELECT raw_id, input_tokens FROM usage_events").fetchone()
        assert tuple(row) == ("survive:1", 4242)
        receipt_row = conn.execute(
            "SELECT value FROM app_meta WHERE key='db_recovery.last'"
        ).fetchone()
        assert receipt_row is not None
        receipt = json.loads(receipt_row[0])
        assert receipt["recovered"] is True
        assert receipt["action"] == "restored_backup"
        assert receipt["restoredFrom"] == backup.name
        assert receipt["quarantineDir"] == str(qdir)
        assert "at" in receipt

    # Stale caches evicted
    assert aggregate.evict_database_memo(db_path) == 0
    assert plans_value_store.evict_plans_value_cache(db_path) == 0


def test_recover_corrupt_db_with_no_backup_reinitializes_fresh_when_allowed(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "spend.db"
    db_path.write_bytes(b"totally-broken-file" * 50)
    Path(f"{db_path}-wal").write_bytes(b"bad-wal")

    initialize(db_path)

    corrupt_dirs = list((tmp_path / "backups").glob("corrupt-*"))
    assert len(corrupt_dirs) == 1
    assert (corrupt_dirs[0] / "spend.db").is_file()
    assert (corrupt_dirs[0] / "spend.db-wal").is_file()

    with connect_readonly(db_path) as conn:
        assert [tuple(r) for r in conn.execute("PRAGMA quick_check").fetchall()] == [("ok",)]
        assert conn.execute("SELECT value FROM app_meta WHERE key='schema_version'").fetchone()[0] == str(
            SCHEMA_VERSION
        )
        receipt = json.loads(
            conn.execute("SELECT value FROM app_meta WHERE key='db_recovery.last'").fetchone()[0]
        )
        assert receipt["recovered"] is True
        assert receipt["action"] == "reinitialized_fresh"
        assert receipt["restoredFrom"] is None


def test_recover_corrupt_db_fail_closed_when_fresh_reinit_disallowed(tmp_path: Path) -> None:
    auth_db = tmp_path / "auth.db"
    auth_db.write_bytes(b"corrupted-auth-db-bytes" * 64)

    with pytest.raises(RuntimeError, match="no verified backup is available for restore"):
        recover_corrupt_database(auth_db, allow_fresh_reinit=False)

    # Remains fail-closed on retry (corrupt file is not silently removed to allow empty re-init)
    assert auth_db.is_file()
    with pytest.raises(RuntimeError, match="no verified backup is available for restore"):
        recover_corrupt_database(auth_db, allow_fresh_reinit=False)


def test_recover_corrupt_db_skips_corrupt_newest_and_restores_older_valid_backup(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "spend.db"
    initialize(db_path)
    with connect(db_path) as conn:
        upsert_usage_event(conn, _sample_event(raw_id="older-good:1", tokens=777))

    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    older_valid = backups_dir / "auto-verified-20260101T000000Z.db"
    backup_database(db_path, older_valid)
    os.utime(older_valid, (1_700_000_000, 1_700_000_000))

    # Newer backup with future schema version (must be skipped)
    newer_future = backups_dir / "auto-verified-20260102T000000Z.db"
    backup_database(db_path, newer_future)
    with closing(sqlite3.connect(newer_future)) as conn:
        conn.execute("UPDATE app_meta SET value=? WHERE key='schema_version'", (str(SCHEMA_VERSION + 5),))
        conn.commit()
    os.utime(newer_future, (1_700_000_100, 1_700_000_100))

    # Newest backup is corrupt (must be skipped)
    newest_corrupt = backups_dir / "auto-verified-20260103T000000Z.db"
    newest_corrupt.write_bytes(b"corrupt-newest-backup" * 50)
    os.utime(newest_corrupt, (1_700_000_200, 1_700_000_200))

    # Corrupt a middle page of spend.db
    raw = bytearray(db_path.read_bytes())
    assert len(raw) >= 8192
    raw[4096:8192] = b"\xff" * 4096
    db_path.write_bytes(bytes(raw))

    receipt = recover_corrupt_database(db_path, allow_fresh_reinit=False)
    assert receipt is not None
    assert receipt["action"] == "restored_backup"
    assert receipt["restoredFrom"] == older_valid.name

    with connect_readonly(db_path) as conn:
        row = conn.execute("SELECT raw_id, input_tokens FROM usage_events").fetchone()
        assert tuple(row) == ("older-good:1", 777)


def _safe_symlink(link: Path, target: Path) -> bool:
    """Create a symlink (or Windows directory junction), returning False if unprivileged."""
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt" and target.is_dir():
        try:
            import _winapi

            if hasattr(_winapi, "CreateJunction"):
                _winapi.CreateJunction(str(target), str(link))
                return True
        except OSError:
            pass
        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            timeout=30,
        )
        if done.returncode == 0:
            return True
    return False


def test_recover_corrupt_db_rejects_symlinks_and_skips_symlinked_backups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Windows junction / name-surrogate rejection via is_name_surrogate ALWAYS runs
    surrogate_db = tmp_path / "surrogate.db"
    surrogate_db.write_bytes(b"corrupt" * 50)
    monkeypatch.setattr(
        "spend_app.connection_paths.is_name_surrogate",
        lambda p: Path(p) == surrogate_db,
    )
    with pytest.raises(RuntimeError, match="symlinked or reparse"):
        recover_corrupt_database(surrogate_db)
    assert maybe_create_verified_backup(surrogate_db) is None
    monkeypatch.undo()

    # 2. Symlinked corrupt DB is rejected outright without touching target
    real_corrupt = tmp_path / "real_corrupt.db"
    real_corrupt.write_bytes(b"corrupt" * 50)
    symlink_db = tmp_path / "link_spend.db"
    if _safe_symlink(symlink_db, real_corrupt):
        with pytest.raises(RuntimeError, match="symlinked or reparse"):
            recover_corrupt_database(symlink_db)
        assert real_corrupt.is_file()
        assert not (tmp_path / "backups").exists()

    # 3. Symlinked -wal sidecar is rejected
    wal_case = tmp_path / "wal_link.db"
    wal_case.write_bytes(b"corrupt" * 50)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"keep")
    if _safe_symlink(Path(f"{wal_case}-wal"), outside):
        with pytest.raises(RuntimeError, match="symlinked or reparse"):
            recover_corrupt_database(wal_case)
        assert outside.is_file()

    # 4. Symlinked backup inside backups/ is skipped safely (never restored)
    good_outside = tmp_path / "good_outside.db"
    initialize(good_outside)
    target_dir = tmp_path / "skip_sym_backup"
    target_dir.mkdir()
    corrupt_target = target_dir / "spend.db"
    corrupt_target.write_bytes(b"corrupt" * 50)
    backups_dir = target_dir / "backups"
    backups_dir.mkdir()
    if _safe_symlink(backups_dir / "auto-verified-link.db", good_outside):
        with pytest.raises(RuntimeError, match="no verified backup is available"):
            recover_corrupt_database(corrupt_target, allow_fresh_reinit=False)


def test_valid_unknown_schema_db_not_quarantined_and_hits_safe_refusal(tmp_path: Path) -> None:
    unknown = tmp_path / "unknown.db"
    with closing(sqlite3.connect(unknown)) as conn:
        conn.execute("CREATE TABLE unrelated_app(id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO unrelated_app(name) VALUES('keep-me')")
        conn.commit()

    assert recover_corrupt_database(unknown) is None
    with pytest.raises(RuntimeError, match="could not be identified"):
        initialize(unknown)

    assert not list((tmp_path / "backups").glob("corrupt-*"))
    with closing(sqlite3.connect(unknown)) as conn:
        assert conn.execute("SELECT name FROM unrelated_app").fetchall() == [("keep-me",)]


def test_failed_migration_backup_raises_without_quarantining(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v9 = tmp_path / "v9.db"
    db._initialize_base(v9)
    with connect(v9) as conn:
        conn.execute("UPDATE app_meta SET value='9' WHERE key='schema_version'")

    monkeypatch.setattr(
        db, "backup_database", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full"))
    )
    with pytest.raises(RuntimeError, match="backup failed"):
        initialize(v9)
    assert not list((tmp_path / "backups").glob("corrupt-*"))
    with closing(sqlite3.connect(v9)) as conn:
        assert conn.execute("SELECT value FROM app_meta WHERE key='schema_version'").fetchone()[0] == "9"


# ---------------------------------------------------------------------------
# Pure-read migrations & auth_model read-first session auth
# ---------------------------------------------------------------------------


def test_auth_model_authenticate_session_reads_readonly_when_throttle_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "auth.db"
    initialize(db_path)
    t0 = datetime(2026, 9, 1, 12, 0, 0, tzinfo=UTC)
    with connect(db_path) as conn:
        created = auth_model.create_session(
            conn, auth_model.Principal("owner", "owner-1", "owner"), "Laptop", now=t0
        )
    token = created["sessionToken"]

    write_calls = 0
    real_connect = auth_model.connect

    def counting_write_connect(path):
        nonlocal write_calls
        write_calls += 1
        return real_connect(path)

    monkeypatch.setattr(auth_model, "connect", counting_write_connect)

    # First auth: last_used_at is NULL -> 1 write update
    p1 = auth_model.authenticate_session(db_path, token, now=t0)
    assert p1 is not None and p1.id == "owner-1"
    assert write_calls == 1

    # Second auth within 60s -> purely read-only, ZERO write connections opened
    p2 = auth_model.authenticate_session(db_path, token, now=t0 + timedelta(seconds=30))
    assert p2 is not None and p2.id == "owner-1"
    assert write_calls == 1

    # Third auth after >= 60s -> opens write connection to stamp last_used_at
    p3 = auth_model.authenticate_session(db_path, token, now=t0 + timedelta(seconds=65))
    assert p3 is not None and p3.id == "owner-1"
    assert write_calls == 2

    # Missing database returns None without creating a file
    missing = tmp_path / "nonexistent_auth.db"
    assert auth_model.authenticate_session(missing, token, now=t0) is None
    assert not missing.exists()


def test_pure_read_modules_use_connect_readonly_without_write_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "readers.db"
    initialize(db_path)
    with connect(db_path) as conn:
        upsert_usage_event(conn, _sample_event())

    settings = _make_settings(db_path)
    pricing = PricingEngine.load(ROOT / "pricing")
    now = datetime(2026, 8, 30, 21, 0, 0, tzinfo=UTC)

    # Disallow write db.connect during all pure-read calls
    monkeypatch.setattr(
        db, "connect", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("write connect called!"))
    )

    summary = aggregate.aggregate_summary_cached(
        database_path=db_path,
        pricing=pricing,
        window_key="1d",
        tool="all",
        timezone="UTC",
        cache_threshold=0.75,
        now=now,
    )
    assert summary["totals"]["records"] == 1
    assert aggregate.aggregate_nav(database_path=db_path, pricing=pricing, timezone="UTC", now=now)["todayTokens"] > 0
    assert aggregate.aggregate_entity(
        database_path=db_path,
        pricing=pricing,
        kind="tool",
        key="codex",
        window_key="1d",
        timezone="UTC",
        cache_threshold=0.75,
        now=now,
    )["tokens"] > 0
    assert "ingest" in aggregate.aggregate_health_cached(database_path=db_path, now=now)
    assert hud_data.live_snapshot(settings, now=now)["status"] == "live"
    assert hud_data.recorded_usage(settings, pricing, now=now)["navigation"]["todayTokens"] > 0
    assert hud_data.week_card(settings, pricing, now=now)["tokens"] > 0
    assert native_usage.usage_report(settings, pricing, now=now, period="today")["total"]["events"] == 1
    assert "groups" in plans_value_store.get_plans_value(db_path, settings, pricing, "this_month", as_of=now)


# ---------------------------------------------------------------------------
# Scheduler maintenance throttle, shutdown checkpoint, and wake misfire grace
# ---------------------------------------------------------------------------


def test_scheduler_misfire_grace_maintenance_throttle_and_shutdown_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sched.db"
    initialize(db_path)
    settings = _make_settings(db_path)
    pricing = PricingEngine.load(ROOT / "pricing")

    sched = scheduler.create_scheduler(settings, pricing)
    jobs = {job.id: job for job in sched.get_jobs()}

    # Exact job IDs preserved; explicit misfire_grace_time set for wake catch-up
    assert jobs["quota-poll"].misfire_grace_time == max(15, settings.quota_poll_seconds * 2)
    assert jobs["activity"].misfire_grace_time == max(10, settings.activity_poll_seconds * 2)
    assert sched.database_path == db_path

    # Mock monotonic clock and db maintenance calls inside local_ingest_jobs
    clock = [1000.0]
    monkeypatch.setattr(scheduler.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(scheduler, "_run_ingest_specs", lambda *_a, **_k: None)
    monkeypatch.setattr("spend_app.collector.run_profile_pass", lambda *_a, **_k: None)
    monkeypatch.setattr("spend_app.setup_wizard.maybe_run_configured_spoke_sync", lambda *_a, **_k: None)

    maint_calls: list[tuple[Path, str]] = []
    backup_calls: list[Path] = []

    def fake_maint(path: Path, *, mode: str = "PASSIVE", busy_timeout_ms: int = 5000):
        maint_calls.append((Path(path), mode))
        return {"ok": True, "mode": mode, "busy": 0, "walPages": 0, "checkpointedPages": 0}

    def fake_backup(path: Path, **_kw):
        backup_calls.append(Path(path))
        return None

    monkeypatch.setattr(db, "maintenance_checkpoint_and_optimize", fake_maint)
    monkeypatch.setattr(db, "maybe_create_verified_backup", fake_backup)

    # First run executes maintenance
    jobs["local-ingest"].func()
    assert maint_calls == [(db_path, "PASSIVE")]
    assert backup_calls == [db_path]

    # Within 900s -> throttled (no additional maintenance calls)
    clock[0] += 300.0
    jobs["local-ingest"].func()
    assert len(maint_calls) == 1
    assert len(backup_calls) == 1

    # After 900s -> runs again; even if maintenance raises, local-ingest does NOT fail
    clock[0] += 601.0
    monkeypatch.setattr(
        db, "maintenance_checkpoint_and_optimize", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    jobs["local-ingest"].func()
    assert len(backup_calls) == 2

    # Shutdown runs best-effort passive checkpoint and never raises even if checkpoint errors
    shutdown_calls: list[tuple[Path, str, int]] = []

    def fake_shutdown_maint(path: Path, *, mode: str = "PASSIVE", busy_timeout_ms: int = 5000):
        shutdown_calls.append((Path(path), mode, busy_timeout_ms))
        raise RuntimeError("transient lock")

    monkeypatch.setattr(db, "maintenance_checkpoint_and_optimize", fake_shutdown_maint)
    monkeypatch.setattr("apscheduler.schedulers.background.BackgroundScheduler.shutdown", lambda self, wait=True: None)
    sched.shutdown(wait=False)
    assert shutdown_calls == [(db_path, "PASSIVE", 1000)]


# ---------------------------------------------------------------------------
# Round 1 regression tests: post-crash WAL / hot-journal recovery, concurrent
# recovery serialization, staging + rollback, _RECOVERY_CHECKED cache, and
# concurrent session revocation check
# ---------------------------------------------------------------------------


def test_post_crash_wal_and_hot_journal_readonly_recovery_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Real hot rollback journal on a valid DELETE-mode DB raises SQLITE_READONLY_ROLLBACK
    #    on ?mode=ro; both recover_corrupt_database and upgrade_database must fall back to RW
    #    so SQLite performs normal crash recovery without quarantining the database.
    src_db = tmp_path / "hot_src.db"
    initialize(src_db)
    with connect(src_db) as conn:
        upsert_usage_event(conn, _sample_event(raw_id="hot-survive:1", tokens=1234))

    hot_db = tmp_path / "hot_crash.db"
    with closing(sqlite3.connect(src_db)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA cache_size=2")
        conn.execute("CREATE TABLE hot_scratch(id INTEGER PRIMARY KEY, payload TEXT)")
        for i in range(40):
            conn.execute("INSERT INTO hot_scratch VALUES(?, ?)", (i, "a" * 4096))
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        for i in range(40):
            conn.execute("UPDATE hot_scratch SET payload=? WHERE id=?", ("b" * 4096, i))
        # Snapshot main DB + hot journal mid-uncommitted-transaction to simulate crash
        hot_db.write_bytes(src_db.read_bytes())
        journal_src = Path(f"{src_db}-journal")
        assert journal_src.is_file() and journal_src.stat().st_size > 0
        Path(f"{hot_db}-journal").write_bytes(journal_src.read_bytes())
        conn.rollback()

    # Confirm ?mode=ro genuinely fails with SQLITE_READONLY_ROLLBACK on the crashed snapshot
    with pytest.raises(sqlite3.OperationalError) as ro_err:
        with connect_readonly(hot_db) as ro_conn:
            ro_conn.execute("PRAGMA quick_check").fetchall()
    assert getattr(ro_err.value, "sqlite_errorcode", None) == getattr(sqlite3, "SQLITE_READONLY_ROLLBACK", 776)

    # Now verify recover_corrupt_database and initialize recover cleanly with zero quarantine
    assert recover_corrupt_database(hot_db) is None
    assert not list((tmp_path / "backups").glob("corrupt-*"))
    initialize(hot_db)
    assert not list((tmp_path / "backups").glob("corrupt-*"))
    with connect_readonly(hot_db) as conn:
        assert [tuple(r) for r in conn.execute("SELECT raw_id, input_tokens FROM usage_events").fetchall()] == [
            ("hot-survive:1", 1234)
        ]

    # 2. Synthetic SQLITE_READONLY_RECOVERY / CANTINIT / CANTLOCK / DBMOVED and
    #    primary SQLITE_READONLY (8) with -wal present on a valid DB also fall back to RW
    #    in BOTH recover_corrupt_database and subscription_schema.upgrade_database.
    wal_db = tmp_path / "wal_crash.db"
    initialize(wal_db)
    with connect(wal_db) as conn:
        upsert_usage_event(conn, _sample_event(raw_id="wal-survive:1", tokens=5678))
    for err_code in (264, 520, 776, 1032, 1288, 8):
        Path(f"{wal_db}-wal").write_bytes(b"")

        def _fail_ro(_path, *, busy_timeout_ms=15000, code=err_code):
            exc = sqlite3.OperationalError("attempt to write a readonly database")
            exc.sqlite_errorcode = code
            raise exc

        monkeypatch.setattr(db, "connect_readonly", _fail_ro)
        assert recover_corrupt_database(wal_db) is None
        Path(f"{wal_db}-wal").write_bytes(b"")
        subscription_schema.upgrade_database(wal_db, db._initialize_base)
        monkeypatch.undo()

    assert not list((tmp_path / "backups").glob("corrupt-*"))

    # 3. Primary SQLITE_READONLY (8) WITHOUT -wal or -journal does NOT fall back to RW
    no_sidecar_db = tmp_path / "no_sidecar.db"
    initialize(no_sidecar_db)
    Path(f"{no_sidecar_db}-wal").unlink(missing_ok=True)
    Path(f"{no_sidecar_db}-shm").unlink(missing_ok=True)
    Path(f"{no_sidecar_db}-journal").unlink(missing_ok=True)

    def _fail_primary_ro(_path, *, busy_timeout_ms=15000):
        exc = sqlite3.OperationalError("attempt to write a readonly database")
        exc.sqlite_errorcode = 8
        raise exc

    monkeypatch.setattr(db, "connect_readonly", _fail_primary_ro)
    with pytest.raises(sqlite3.OperationalError):
        recover_corrupt_database(no_sidecar_db)


def test_concurrent_recover_corrupt_database_does_not_destroy_restored_db(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent_recover.db"
    initialize(db_path)
    with connect(db_path) as conn:
        upsert_usage_event(conn, _sample_event(raw_id="concurrent-survive:1", tokens=9001))

    backup = maybe_create_verified_backup(db_path, interval_seconds=0)
    assert backup is not None

    db_path.write_bytes(b"CORRUPT-CONCURRENT" * 128)
    Path(f"{db_path}-wal").write_bytes(b"bad-wal")
    Path(f"{db_path}-shm").write_bytes(b"bad-shm")

    workers = 6
    barrier = threading.Barrier(workers)

    def _attempt() -> dict | None:
        barrier.wait(timeout=5.0)
        return recover_corrupt_database(db_path, allow_fresh_reinit=True)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = [fut.result(timeout=10.0) for fut in [pool.submit(_attempt) for _ in range(workers)]]

    recovered = [res for res in results if res is not None]
    assert len(recovered) == 1
    assert recovered[0]["action"] == "restored_backup"
    assert len(list((tmp_path / "backups").glob("corrupt-*"))) == 1

    with connect_readonly(db_path) as conn:
        assert [tuple(r) for r in conn.execute("PRAGMA quick_check").fetchall()] == [("ok",)]
        assert [tuple(r) for r in conn.execute("SELECT raw_id, input_tokens FROM usage_events").fetchall()] == [
            ("concurrent-survive:1", 9001)
        ]


def test_recover_corrupt_database_stages_backup_and_rolls_back_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "stage_rollback.db"
    initialize(db_path)
    backup = maybe_create_verified_backup(db_path, interval_seconds=0)
    assert backup is not None

    corrupt_bytes = b"CORRUPT-STAGE-TEST" * 64
    wal_bytes = b"corrupt-wal"
    shm_bytes = b"corrupt-shm"
    db_path.write_bytes(corrupt_bytes)
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    wal_path.write_bytes(wal_bytes)
    shm_path.write_bytes(shm_bytes)

    # 1. If staging backup_database fails, nothing is moved and no temp file leaks
    monkeypatch.setattr(
        db, "backup_database", lambda *_a, **_k: (_ for _ in ()).throw(OSError("transient io error"))
    )
    with pytest.raises(OSError, match="transient io error"):
        recover_corrupt_database(db_path, allow_fresh_reinit=True)
    assert db_path.read_bytes() == corrupt_bytes
    assert wal_path.read_bytes() == wal_bytes
    assert shm_path.is_file()
    assert not list(tmp_path.glob(".burnrate-restore-*"))
    assert not list((tmp_path / "backups").glob("corrupt-*"))
    monkeypatch.undo()

    # 2. Verify sidecars are quarantined BEFORE db_path, and if staging->db_path replace fails,
    #    ALL moved artifacts (db_path, -wal, -shm) are rolled back even with allow_fresh_reinit=True.
    replace_order: list[str] = []
    real_replace = Path.replace

    def spy_replace(self: Path, target: Path):
        if self.name.startswith(".burnrate-restore-") and Path(target) == db_path:
            raise OSError("simulated replace failure")
        if self in {wal_path, shm_path, db_path}:
            replace_order.append(self.name)
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", spy_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        recover_corrupt_database(db_path, allow_fresh_reinit=True)
    monkeypatch.undo()

    assert replace_order.index(wal_path.name) < replace_order.index(db_path.name)
    assert replace_order.index(shm_path.name) < replace_order.index(db_path.name)
    assert db_path.read_bytes() == corrupt_bytes
    assert wal_path.read_bytes() == wal_bytes
    assert shm_path.is_file()
    assert not list((tmp_path / "backups").glob("corrupt-*"))
    assert not list(tmp_path.glob(".burnrate-restore-*"))


def test_initialize_recovery_checked_cache_skips_hot_path_quick_check_and_recovers_on_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "hotpath.db"
    probe_calls = 0
    real_probe = db._probe_database_corrupt

    def counting_probe(path: Path) -> bool:
        nonlocal probe_calls
        if Path(path).resolve() == db_path.resolve():
            probe_calls += 1
        return real_probe(path)

    monkeypatch.setattr(db, "_probe_database_corrupt", counting_probe)

    # First initialize creates the DB (didn't exist before -> 0 quick_check probes, then cached)
    initialize(db_path)
    with connect(db_path) as conn:
        upsert_usage_event(conn, _sample_event(raw_id="hotpath-survive:1", tokens=321))
    backup = maybe_create_verified_backup(db_path, interval_seconds=0)
    assert backup is not None

    # Hot-path repeated initialize() calls must NOT run PRAGMA quick_check
    probe_calls = 0
    for _ in range(5):
        initialize(db_path)
    assert probe_calls == 0

    # Explicit recover_corrupt_database() ALWAYS probes live even when cached
    assert recover_corrupt_database(db_path) is None
    assert probe_calls == 1

    # Corrupting the DB mid-process while cached in _RECOVERY_CHECKED still triggers recovery
    # automatically on initialize() via sqlite3.DatabaseError eviction + retry!
    db_path.write_bytes(b"MID-PROCESS-CORRUPTION" * 64)
    initialize(db_path)
    assert probe_calls >= 2
    with connect_readonly(db_path) as conn:
        assert [tuple(r) for r in conn.execute("SELECT raw_id, input_tokens FROM usage_events").fetchall()] == [
            ("hotpath-survive:1", 321)
        ]


def test_authenticate_session_rejects_concurrently_revoked_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "concurrent_revoke.db"
    initialize(db_path)
    t0 = datetime(2026, 9, 1, 12, 0, 0, tzinfo=UTC)
    with connect(db_path) as conn:
        created = auth_model.create_session(
            conn, auth_model.Principal("owner", "owner-1", "owner"), "Laptop", now=t0
        )
    token = created["sessionToken"]
    sid = created["sessionId"]

    real_connect = auth_model.connect

    def revoke_before_stamp(path):
        # Simulate another thread revoking the session right after the RO read succeeded
        with real_connect(path) as revoke_conn:
            revoke_conn.execute(
                "UPDATE owner_sessions SET revoked_at=? WHERE id=?",
                (auth_model.stamp(t0), sid),
            )
        return real_connect(path)

    monkeypatch.setattr(auth_model, "connect", revoke_before_stamp)
    assert auth_model.authenticate_session(db_path, token, now=t0) is None


# ---------------------------------------------------------------------------
# Round 2 regression tests: adapter cache clearing on recovery, concurrent
# connect() during recovery swap window, and quarantine PermissionError safety
# ---------------------------------------------------------------------------


def test_mid_process_recovery_clears_adapter_file_and_unchanged_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app.adapters import claude_local, codex_local, file_cache, muse_local, unchanged
    from spend_app.connection_paths import cache_identity

    db_path = tmp_path / "recover_caches.db"
    other_db = tmp_path / "other_unrelated.db"
    initialize(db_path)
    initialize(other_db)

    pricing = PricingEngine.load(ROOT / "pricing")
    sessions_dir = tmp_path / "codex_sessions"
    sessions_dir.mkdir()
    session_file = sessions_dir / "session1.jsonl"
    session_file.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": "2026-08-30T20:00:00Z",
                        "type": "session_meta",
                        "payload": {
                            "id": "sess-cache-1",
                            "cwd": str(tmp_path / "northwind"),
                            "originator": "Codex Desktop",
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-08-30T20:00:05Z",
                        "type": "turn_context",
                        "payload": {"model": "gpt-5.6-sol"},
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-08-30T20:00:10Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "last_token_usage": {
                                    "input_tokens": 1000,
                                    "cached_input_tokens": 200,
                                    "output_tokens": 150,
                                    "reasoning_output_tokens": 0,
                                }
                            },
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # First ingest warms file_cache + codex_local._FILE_SIGNATURES for db_path
    first = codex_local.ingest(
        database_path=db_path,
        pricing=pricing,
        session_glob=str(sessions_dir / "*.jsonl"),
    )
    assert first["status"] == "success"
    assert first["eventsWritten"] == 1

    # Seed claude_local, muse_local, unchanged, and unrelated other_db caches too
    other_key = cache_identity(other_db, session_file, codex_local.PARSER_VERSION)
    db_claude_key = cache_identity(db_path, session_file, claude_local.PARSER_VERSION)
    other_claude_key = cache_identity(other_db, session_file, claude_local.PARSER_VERSION)
    db_muse_key = cache_identity(db_path, session_file, muse_local.PARSER_VERSION)
    other_muse_key = cache_identity(other_db, session_file, muse_local.PARSER_VERSION)

    codex_local._FILE_SIGNATURES[other_key] = (1, 2, 3, 4, "other")
    claude_local._FILE_SIGNATURES[db_claude_key] = (1, 2, 3, 4, "db")
    claude_local._FILE_SIGNATURES[other_claude_key] = (1, 2, 3, 4, "other")
    claude_local._TAIL_STATE[db_claude_key] = {"offset": 123}
    claude_local._TAIL_STATE[other_claude_key] = {"offset": 456}
    muse_local._FILE_SIGNATURES[db_muse_key] = (1, 2, 3, 4, "db")
    muse_local._FILE_SIGNATURES[other_muse_key] = (1, 2, 3, 4, "other")

    u_key_db, u_sig_db, _ = unchanged.check(
        db_path, "opencode_local", sessions_dir, lambda: [session_file], pricing
    )
    u_key_other, u_sig_other, _ = unchanged.check(
        other_db, "opencode_local", sessions_dir, lambda: [session_file], pricing
    )
    assert u_key_db is not None and u_sig_db is not None
    assert u_key_other is not None and u_sig_other is not None
    unchanged.remember(db_path, "opencode_local", u_key_db, u_sig_db, {"status": "success"})
    unchanged.remember(other_db, "opencode_local", u_key_other, u_sig_other, {"status": "success"})
    assert unchanged.replay(db_path, "opencode_local", u_key_db, u_sig_db) is not None

    try:
        # 1. Mid-process corruption with NO backup -> reinitialized_fresh
        db_path.write_bytes(b"MID-PROCESS-CORRUPT-FRESH" * 128)
        initialize(db_path)

        # Caches for db_path were cleared; unrelated other_db entries survived
        assert db_claude_key not in claude_local._FILE_SIGNATURES
        assert db_claude_key not in claude_local._TAIL_STATE
        assert db_muse_key not in muse_local._FILE_SIGNATURES
        assert other_key in codex_local._FILE_SIGNATURES
        assert other_claude_key in claude_local._FILE_SIGNATURES
        assert other_claude_key in claude_local._TAIL_STATE
        assert other_muse_key in muse_local._FILE_SIGNATURES
        assert unchanged.replay(db_path, "opencode_local", u_key_db, u_sig_db) is None
        assert unchanged.replay(other_db, "opencode_local", u_key_other, u_sig_other) is not None

        # Unchanged local file re-ingests cleanly without OperationalError("no such table: ingest_file_cache")
        reingested = codex_local.ingest(
            database_path=db_path,
            pricing=pricing,
            session_glob=str(sessions_dir / "*.jsonl"),
        )
        assert reingested["status"] == "success"
        assert reingested["eventsWritten"] == 1
        with connect_readonly(db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM ingest_file_cache").fetchone()[0] >= 1

        # 2. Mid-process corruption with verified backup -> restored_backup also clears caches
        backup = maybe_create_verified_backup(db_path, interval_seconds=0)
        assert backup is not None
        unchanged.remember(db_path, "opencode_local", u_key_db, u_sig_db, {"status": "success"})
        claude_local._TAIL_STATE[db_claude_key] = {"offset": 789}

        db_path.write_bytes(b"MID-PROCESS-CORRUPT-BACKUP" * 128)
        initialize(db_path)

        assert db_claude_key not in claude_local._TAIL_STATE
        assert unchanged.replay(db_path, "opencode_local", u_key_db, u_sig_db) is None
        after_restore = codex_local.ingest(
            database_path=db_path,
            pricing=pricing,
            session_glob=str(sessions_dir / "*.jsonl"),
        )
        assert after_restore["status"] == "success"
    finally:
        file_cache.clear_cache(db_path)
        file_cache.clear_cache(other_db)
        unchanged.clear_cache(db_path)
        unchanged.clear_cache(other_db)
        codex_local.clear_cache(db_path)
        codex_local.clear_cache(other_db)
        claude_local.clear_cache(db_path)
        claude_local.clear_cache(other_db)
        muse_local.clear_cache(db_path)
        muse_local.clear_cache(other_db)


def test_concurrent_connect_during_backup_restore_cannot_create_empty_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time as _time

    db_path = tmp_path / "swap_race.db"
    initialize(db_path)
    with connect(db_path) as conn:
        upsert_usage_event(conn, _sample_event(raw_id="survive-swap:1", tokens=7777))

    backup = maybe_create_verified_backup(db_path, interval_seconds=0)
    assert backup is not None

    db_path.write_bytes(b"CORRUPT-SWAP-RACE" * 128)
    Path(f"{db_path}-wal").write_bytes(b"corrupt-wal")
    Path(f"{db_path}-shm").write_bytes(b"corrupt-shm")

    in_swap_window = threading.Event()
    release_swap = threading.Event()
    real_replace = Path.replace

    def paused_replace(self: Path, target: Path):
        if self.name.startswith(".burnrate-restore-") and Path(target) == db_path:
            # db_path has been moved into qdir and does NOT exist yet.
            assert not db_path.exists()
            in_swap_window.set()
            assert release_swap.wait(timeout=5.0)
            # Concurrent connect()/connect_readonly() must NOT have created an empty db_path!
            assert not db_path.exists()
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", paused_replace)

    rw_result: list = []
    ro_result: list = []
    errors: list[BaseException] = []

    def rw_caller() -> None:
        try:
            assert in_swap_window.wait(timeout=5.0)
            with connect(db_path) as conn:
                rw_result.append(
                    conn.execute("SELECT raw_id, input_tokens FROM usage_events").fetchall()
                )
        except BaseException as exc:
            errors.append(exc)

    def ro_caller() -> None:
        try:
            assert in_swap_window.wait(timeout=5.0)
            with connect_readonly(db_path) as conn:
                ro_result.append(
                    conn.execute("SELECT raw_id, input_tokens FROM usage_events").fetchall()
                )
        except BaseException as exc:
            errors.append(exc)

    t_rw = threading.Thread(target=rw_caller, daemon=True)
    t_ro = threading.Thread(target=ro_caller, daemon=True)
    t_rw.start()
    t_ro.start()

    try:
        def _recover() -> dict | None:
            return recover_corrupt_database(db_path, allow_fresh_reinit=False)

        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(_recover)
            assert in_swap_window.wait(timeout=5.0)
            # Give concurrent threads time to hit _recovery_lock during the missing-DB window.
            _time.sleep(0.01)
            assert not db_path.exists()
            assert rw_result == []
            assert ro_result == []
            release_swap.set()
            receipt = fut.result(timeout=5.0)
    finally:
        release_swap.set()
        t_rw.join(timeout=5.0)
        t_ro.join(timeout=5.0)

    assert errors == []
    assert receipt is not None and receipt["action"] == "restored_backup"
    assert [tuple(r) for r in rw_result[0]] == [("survive-swap:1", 7777)]
    assert [tuple(r) for r in ro_result[0]] == [("survive-swap:1", 7777)]


def test_quarantine_permission_error_never_calls_shutil_move_and_leaks_no_corrupt_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno as _errno

    db_path = tmp_path / "locked_quarantine.db"
    initialize(db_path)
    backup = maybe_create_verified_backup(db_path, interval_seconds=0)
    assert backup is not None

    corrupt_bytes = b"CORRUPT-LOCKED-HANDLE" * 64
    wal_bytes = b"corrupt-wal-locked"
    shm_bytes = b"corrupt-shm-locked"
    db_path.write_bytes(corrupt_bytes)
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    wal_path.write_bytes(wal_bytes)
    shm_path.write_bytes(shm_bytes)

    real_replace = Path.replace
    move_calls: list[tuple[str, str]] = []

    def fail_db_replace(self: Path, target: Path):
        if self == db_path and Path(target).parent.name.startswith("corrupt-"):
            raise PermissionError(_errno.EACCES, "WinError 32 file in use", str(self))
        return real_replace(self, target)

    def forbidden_move(src: str, dst: str):
        move_calls.append((src, dst))
        raise AssertionError("shutil.move must not be called on PermissionError")

    monkeypatch.setattr(Path, "replace", fail_db_replace)
    monkeypatch.setattr(db.shutil, "move", forbidden_move)

    with pytest.raises(PermissionError):
        recover_corrupt_database(db_path, allow_fresh_reinit=True)

    assert move_calls == []
    assert db_path.read_bytes() == corrupt_bytes
    assert wal_path.read_bytes() == wal_bytes
    assert shm_path.is_file()
    assert not list((tmp_path / "backups").glob("corrupt-*"))
    assert not list(tmp_path.glob(".burnrate-restore-*"))

    # Also verify EXDEV partial copy inside qdir is cleaned up on rollback so qdir is removed
    def fail_exdev_replace(self: Path, target: Path):
        if self == db_path and Path(target).parent.name.startswith("corrupt-"):
            raise OSError(_errno.EXDEV, "Invalid cross-device link")
        return real_replace(self, target)

    def partial_move_then_fail(src: str, dst: str):
        Path(dst).write_bytes(b"partial-copy-bytes")
        raise PermissionError(_errno.EACCES, "cannot unlink locked source", src)

    monkeypatch.setattr(Path, "replace", fail_exdev_replace)
    monkeypatch.setattr(db.shutil, "move", partial_move_then_fail)

    with pytest.raises(PermissionError):
        recover_corrupt_database(db_path, allow_fresh_reinit=True)

    assert db_path.read_bytes() == corrupt_bytes
    assert wal_path.read_bytes() == wal_bytes
    assert shm_path.is_file()
    assert not list((tmp_path / "backups").glob("corrupt-*"))


# ---------------------------------------------------------------------------
# Round 3 regression tests: leaf _recovery_lock deadlock freedom, empty-DB
# backup guard, thread-safe claude_local caches, and immutable PricingEngine
# snapshot views
# ---------------------------------------------------------------------------


def _recovery_lock_held_by_other_thread(db_path: Path) -> bool:
    """True iff another thread (e.g. the caller) currently holds _recovery_lock(db_path)."""
    held: list[bool] = []

    def _probe() -> None:
        lock = db._recovery_lock(db_path)
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
            held.append(False)
        else:
            held.append(True)

    probe_thread = threading.Thread(target=_probe, daemon=True)
    probe_thread.start()
    probe_thread.join(timeout=5.0)
    assert not probe_thread.is_alive()
    return held[0]


def test_recovery_lock_leaf_invariant_and_deadlock_stress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import connection_secrets
    from spend_app.adapters import file_cache

    class _MemVault:
        def __init__(self) -> None:
            self._data: dict[str, str] = {}

        def put(self, value: str, ref: str | None = None) -> str:
            key = ref or "burnrate-mem"
            self._data[key] = value
            return key

        def get(self, ref: str) -> str:
            if ref not in self._data:
                raise KeyError(ref)
            return self._data[ref]

        def delete(self, ref: str) -> None:
            self._data.pop(ref, None)

    # Part 1: Verify _recovery_lock is NEVER held when _clear_database_caches or
    # _initialize_steps execute, and fresh reinit seeds tables before releasing it.
    db_path = tmp_path / "leaf_invariant.db"
    lock_states: list[tuple[str, bool]] = []
    tables_at_cache_clear: list[set[str]] = []
    real_clear = db._clear_database_caches
    real_init_steps = db._initialize_steps

    def spy_clear(path: Path) -> None:
        if Path(path).resolve() == db_path.resolve():
            lock_states.append(("clear_caches", _recovery_lock_held_by_other_thread(db_path)))
            with connect_readonly(db_path) as conn:
                tables_at_cache_clear.append(
                    {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                )
        real_clear(path)

    def spy_init_steps(path: Path) -> None:
        if Path(path).resolve() == db_path.resolve():
            lock_states.append(("init_steps", _recovery_lock_held_by_other_thread(db_path)))
        real_init_steps(path)

    monkeypatch.setattr(db, "_clear_database_caches", spy_clear)
    monkeypatch.setattr(db, "_initialize_steps", spy_init_steps)

    # 1a. reinitialized_fresh (no backup)
    db_path.write_bytes(b"CORRUPT-FRESH-LEAF" * 64)
    initialize(db_path)
    assert ("clear_caches", False) in lock_states
    assert ("init_steps", False) in lock_states
    assert not any(held for _, held in lock_states)
    assert tables_at_cache_clear and {"usage_events", "app_meta"} <= tables_at_cache_clear[-1]

    # 1b. restored_backup (with verified backup)
    with connect(db_path) as conn:
        upsert_usage_event(conn, _sample_event(raw_id="leaf-survive:1", tokens=555))
    backup = maybe_create_verified_backup(db_path, interval_seconds=0)
    assert backup is not None
    lock_states.clear()
    db_path.write_bytes(b"CORRUPT-BACKUP-LEAF" * 64)
    initialize(db_path)
    assert ("clear_caches", False) in lock_states
    assert ("init_steps", False) in lock_states
    assert not any(held for _, held in lock_states)
    monkeypatch.undo()

    # Part 2: Deterministic AB-BA deadlock checks against file_cache._LOCK,
    # db_secret_lock, and _USAGE_KEYS_LOCK.
    for lock_name, higher_lock in (
        ("file_cache._LOCK", file_cache._LOCK),
        ("db_secret_lock", connection_secrets.db_secret_lock(db_path)),
        ("_USAGE_KEYS_LOCK", db._USAGE_KEYS_LOCK),
    ):
        db_path.write_bytes(f"CORRUPT-ABBA-{lock_name}".encode("utf-8") * 32)
        with db._RECOVERY_CHECKED_LOCK:
            db._RECOVERY_CHECKED.discard(str(db_path.resolve()))
        higher_held = threading.Event()
        recovery_in_swap = threading.Event()
        real_replace = Path.replace

        def synced_replace(self: Path, target: Path):
            if self.name.startswith(".burnrate-restore-") and Path(target) == db_path:
                recovery_in_swap.set()
                assert higher_held.wait(timeout=5.0), f"higher lock thread stalled for {lock_name}"
            return real_replace(self, target)

        monkeypatch.setattr(Path, "replace", synced_replace)
        try:
            def hold_higher_then_connect() -> None:
                with higher_lock:
                    higher_held.set()
                    assert recovery_in_swap.wait(timeout=5.0), f"recovery did not enter swap for {lock_name}"
                    with connect(db_path) as conn:
                        conn.execute("SELECT 1").fetchone()

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_higher = pool.submit(hold_higher_then_connect)
                f_recover = pool.submit(initialize, db_path)
                f_higher.result(timeout=8.0)
                f_recover.result(timeout=8.0)
        finally:
            higher_held.set()
            recovery_in_swap.set()
            monkeypatch.undo()

    # Part 3: Multi-threaded concurrent stress test across recovery/init and all higher locks.
    stress_db = tmp_path / "deadlock_stress.db"
    initialize(stress_db)
    with connect(stress_db) as conn:
        upsert_usage_event(conn, _sample_event(raw_id="stress-seed:1", tokens=100))
    assert maybe_create_verified_backup(stress_db, interval_seconds=0) is not None

    vault = _MemVault()
    prev_factory = connection_secrets.set_vault_factory(lambda _p: vault)
    resolved_stress = str(stress_db.resolve())
    machine_tok = "br_m_stress_" + ("a" * 36)
    stop = threading.Event()
    unexpected_errors: list[BaseException] = []

    def _run_recover_worker() -> None:
        try:
            for idx in range(4):
                if idx % 2 == 0:
                    with db._recovery_lock(stress_db):
                        # Corrupt SQLite magic header in place without O_TRUNC so
                        # concurrent readers never observe a transient 0-byte file.
                        with stress_db.open("r+b") as handle:
                            handle.seek(0)
                            handle.write(b"STRESS-CORRUPT-PAYLOAD" * 8)
                            handle.flush()
                    with db._RECOVERY_CHECKED_LOCK:
                        db._RECOVERY_CHECKED.discard(resolved_stress)
                initialize(stress_db)
        except BaseException as exc:
            unexpected_errors.append(exc)
        finally:
            stop.set()

    def _run_file_cache_worker() -> None:
        try:
            for _ in range(15):
                if stop.is_set():
                    break
                file_cache.clear_cache(stress_db)
                try:
                    file_cache.warm(stress_db, "stress_src", {}, {})
                except sqlite3.DatabaseError:
                    pass
        except BaseException as exc:
            unexpected_errors.append(exc)

    def _run_secret_lock_worker() -> None:
        try:
            for _ in range(10):
                if stop.is_set():
                    break
                try:
                    connection_secrets.publish_spoke_credentials(
                        stress_db,
                        machine_token=machine_tok,
                        authenticated_origin="https://hub.example",
                        vault=vault,
                    )
                except sqlite3.DatabaseError:
                    pass
        except BaseException as exc:
            unexpected_errors.append(exc)

    def _run_migration_locks_worker() -> None:
        try:
            for _ in range(12):
                if stop.is_set():
                    break
                with db._USAGE_KEYS_LOCK:
                    db._USAGE_KEYS_READY.discard(resolved_stress)
                with db._RETIRED_USAGE_LOCK:
                    db._RETIRED_USAGE_CHECKED.discard(resolved_stress)
                with db._GROK_DEDUPE_LOCK:
                    db._GROK_DEDUPE_CHECKED.discard(resolved_stress)
                with db._MUSE_ROLLUP_LOCK:
                    db._MUSE_ROLLUP_CHECKED.discard(resolved_stress)
                for fn in (
                    db.migrate_usage_keys,
                    db.retire_cursor_usage,
                    db.dedupe_grok_calls,
                    db.retire_muse_rollup_events,
                ):
                    try:
                        fn(stress_db)
                    except sqlite3.DatabaseError:
                        pass
        except BaseException as exc:
            unexpected_errors.append(exc)

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(_run_recover_worker),
                pool.submit(_run_file_cache_worker),
                pool.submit(_run_secret_lock_worker),
                pool.submit(_run_migration_locks_worker),
            ]
            for fut in futs:
                fut.result(timeout=20.0)
        assert unexpected_errors == []
        initialize(stress_db)
        with connect_readonly(stress_db) as conn:
            assert [tuple(r) for r in conn.execute("PRAGMA quick_check").fetchall()] == [("ok",)]
    finally:
        stop.set()
        file_cache.clear_cache(stress_db)
        connection_secrets.set_vault_factory(prev_factory)


def test_maybe_create_verified_backup_skips_empty_zero_table_dbs(tmp_path: Path) -> None:
    # 1. Empty 0-table SQLite file (e.g. opened by sqlite3.connect without initialize())
    empty_db = tmp_path / "empty_zero_tables.db"
    sqlite3.connect(empty_db).close()
    assert empty_db.is_file()
    assert maybe_create_verified_backup(empty_db, interval_seconds=0) is None
    assert not (tmp_path / "backups").exists()

    # 2. Unrelated SQLite DB without BURNRATE usage_events table
    unrelated_db = tmp_path / "unrelated.db"
    with closing(sqlite3.connect(unrelated_db)) as conn:
        conn.execute("CREATE TABLE other_table(id INTEGER PRIMARY KEY)")
        conn.commit()
    assert maybe_create_verified_backup(unrelated_db, interval_seconds=0) is None
    assert not (tmp_path / "backups").exists()

    # 3. Raw 0-byte file and corrupt non-SQLite file
    zero_byte = tmp_path / "zero.db"
    zero_byte.write_bytes(b"")
    assert maybe_create_verified_backup(zero_byte, interval_seconds=0) is None
    corrupt_file = tmp_path / "corrupt.db"
    corrupt_file.write_bytes(b"not-sqlite-data" * 32)
    assert maybe_create_verified_backup(corrupt_file, interval_seconds=0) is None
    assert not (tmp_path / "backups").exists()

    # 4. Once initialized via initialize(), verified backup succeeds
    initialize(empty_db)
    created = maybe_create_verified_backup(empty_db, interval_seconds=0)
    assert created is not None
    assert created.is_file()
    assert created.name.startswith("auto-verified-")


def test_claude_local_concurrent_clear_cache_and_ingest_is_thread_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app.adapters import claude_local, file_cache

    db_path = tmp_path / "claude_concurrent.db"
    initialize(db_path)
    pricing = PricingEngine.load(ROOT / "pricing")

    sessions_dir = tmp_path / "claude_projects" / "proj-a"
    sessions_dir.mkdir(parents=True)
    for idx in range(6):
        session_file = sessions_dir / f"sess-{idx}.jsonl"
        lines = [
            json.dumps(
                {
                    "type": "assistant",
                    "sessionId": f"sess-{idx}",
                    "cwd": str(tmp_path / "proj-a"),
                    "timestamp": f"2026-08-30T20:0{idx}:00Z",
                    "requestId": f"req-{idx}",
                    "message": {
                        "id": f"msg-{idx}",
                        "model": "claude-sonnet-4-6",
                        "stop_reason": "end_turn",
                        "usage": {
                            "input_tokens": 100 + idx,
                            "cache_read_input_tokens": 10,
                            "cache_creation_input_tokens": 0,
                            "output_tokens": 25,
                        },
                    },
                }
            )
        ]
        if idx == 0:
            lines.append("{not-valid-json")
        session_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Force small transcripts onto the _TAIL_STATE LRU path with frequent evictions
    monkeypatch.setattr(claude_local, "_TAIL_MIN_BYTES", 1)
    monkeypatch.setattr(claude_local, "_TAIL_MAX_ENTRIES", 3)

    stop = threading.Event()
    errors: list[BaseException] = []

    def _clear_loop() -> None:
        try:
            for idx in range(40):
                if stop.is_set():
                    break
                claude_local.clear_cache(db_path if idx % 2 == 0 else None)
        except BaseException as exc:
            errors.append(exc)

    def _ingest_loop() -> None:
        try:
            for _ in range(3):
                res = claude_local._ingest(
                    database_path=db_path,
                    pricing=pricing,
                    session_glob=str(tmp_path / "claude_projects" / "**" / "*.jsonl"),
                )
                assert res["status"] in {"success", "partial"}
        except BaseException as exc:
            errors.append(exc)
        finally:
            stop.set()

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(_ingest_loop),
                pool.submit(_ingest_loop),
                pool.submit(_clear_loop),
                pool.submit(_clear_loop),
            ]
            for fut in futs:
                fut.result(timeout=20.0)
        assert errors == []
    finally:
        stop.set()
        claude_local.clear_cache(db_path)
        file_cache.clear_cache(db_path)


def test_pricing_engine_snapshot_view_is_immutable() -> None:
    from decimal import Decimal
    from spend_app.pricing import Price

    def _make_price(input_rate: str) -> Price:
        return Price(
            model_key="synthetic-snap-model",
            input_per_mtok=Decimal(input_rate),
            cached_input_per_mtok=Decimal("0"),
            cache_write_per_mtok=Decimal("0"),
            cache_write_1h_per_mtok=None,
            output_per_mtok=Decimal("10"),
            long_context_threshold=None,
            long_input_multiplier=Decimal("1"),
            long_output_multiplier=Decimal("1"),
            effective_from=datetime(2025, 1, 1, tzinfo=UTC),
            effective_to=None,
            source_url="https://developers.openai.com/pricing",
            aliases=(),
            provider="openai",
            is_exact=True,
        )

    engine_v1 = PricingEngine([_make_price("2.50")])
    engine_v2 = PricingEngine([_make_price("5.00")])

    assert getattr(engine_v1, "_is_snapshot_view", False) is False
    snap = engine_v1.snapshot_engine()
    assert getattr(snap, "_is_snapshot_view", False) is True
    assert snap.snapshot_engine() is snap

    with pytest.raises(RuntimeError, match="Cannot mutate an immutable pricing snapshot view."):
        snap.replace_with(engine_v2)

    when = datetime(2026, 6, 1, tzinfo=UTC)
    assert snap.resolve("synthetic-snap-model", when).input_per_mtok == Decimal("2.50")

    # Mutating the live engine still succeeds while the prior snapshot view stays pinned to v1
    engine_v1.replace_with(engine_v2)
    assert engine_v1.resolve("synthetic-snap-model", when).input_per_mtok == Decimal("5.00")
    assert snap.resolve("synthetic-snap-model", when).input_per_mtok == Decimal("2.50")

    snap_v2 = engine_v1.snapshot_engine()
    assert snap_v2 is not snap
    assert snap_v2.resolve("synthetic-snap-model", when).input_per_mtok == Decimal("5.00")
    with pytest.raises(RuntimeError, match="Cannot mutate an immutable pricing snapshot view."):
        snap_v2.replace_with(engine_v2)


def test_recover_corrupt_db_qdir_file_exists_race_preserves_existing_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "spend.db"
    corrupt_bytes = b"corrupt-db-live-content" * 32
    db_path.write_bytes(corrupt_bytes)

    fixed_now = datetime(2026, 12, 5, 6, 0, 0, tzinfo=UTC)
    expected_qdir = tmp_path / "backups" / "corrupt-20261205T060000Z"
    preexisting_evidence = expected_qdir / "spend.db"
    orig_mkdir = Path.mkdir
    raced = [False]

    def racing_mkdir(self: Path, *args, **kwargs):
        if self == expected_qdir and kwargs.get("exist_ok") is False and not raced[0]:
            # Simulate a racing first process creating the same quarantine dir and populating it
            # between our `candidate_qdir.exists()` check and `candidate_qdir.mkdir(exist_ok=False)`.
            raced[0] = True
            orig_mkdir(self, parents=True, exist_ok=True)
            preexisting_evidence.write_bytes(b"first-process-quarantined-evidence")
        return orig_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", racing_mkdir)

    with pytest.raises(FileExistsError):
        recover_corrupt_database(db_path, allow_fresh_reinit=True, now=fixed_now)

    assert raced[0] is True
    # Rollback MUST NOT unlink files inside the first process's pre-existing quarantine directory!
    assert expected_qdir.is_dir()
    assert preexisting_evidence.is_file()
    assert preexisting_evidence.read_bytes() == b"first-process-quarantined-evidence"
    # Live corrupt DB file was never touched before mkdir failed.
    assert db_path.read_bytes() == corrupt_bytes




