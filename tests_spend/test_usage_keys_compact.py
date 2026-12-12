"""WS2: usage_keys v2 compaction steps, space reclaim, schema gate."""

import hashlib
import json
import logging
import sqlite3
import threading
import time
import zlib
from pathlib import Path

import pytest

from spend_app import db
from spend_app.adapters.usage_repair import read_meta


def _legacy(value, blob=False):
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return zlib.compress(text.encode("utf-8"), 6) if blob else text


def _seed(path: Path, count: int):
    """Insert count legacy-form usage_keys rows; return {(kind,source,digest): value}."""
    expected = {}
    with db.connect(path) as connection:
        for i in range(count):
            digest = hashlib.sha256(f"ws2-seed-{i}".encode()).digest()
            if i % 3 == 0:
                kind, source = 0, "codex_local"
                value = f"codex-counter:{i:064x}"
            elif i % 3 == 1:
                kind, source = 1, "claude_local"
                value = [
                    None,
                    f"claude-message:{i:064x}",
                    f"claude-message:{i + 1:064x}",
                ]
            else:
                kind, source = 1, "claude_local"
                value = {
                    "raw_id": f"claude-message:{i:064x}",
                    "rank": [float(i), 1, 0],
                    "field_ranks": {
                        "input_tokens": [float(i), 1],
                        "model": [float(i), 1],
                    },
                }
            connection.execute(
                "INSERT INTO usage_keys(kind, source, digest, value) VALUES(?,?,?,?)",
                (kind, source, digest, _legacy(value, blob=i % 2 == 0)),
            )
            expected[(kind, source, digest)] = value
    return expected


def _assert_all_decode(path: Path, expected):
    with db.connect(path) as connection:
        rows = connection.execute(
            "SELECT kind, source, digest, value FROM usage_keys"
        ).fetchall()
    assert len(rows) == len(expected)
    for kind, source, digest, stored in rows:
        value = db.decode_usage_value(stored)
        want = expected[(kind, db.usage_codec.decode_source(source), digest)]
        assert value == want, (kind, source, digest.hex(), value, want)
        assert type(value) is type(want)


def _make_db(tmp_path: Path) -> Path:
    path = tmp_path / "spend.db"
    db.initialize(path)
    db._USAGE_KEYS_COMPACT_DONE.clear()
    return path


def _finish_compaction(path: Path):
    while db.compact_usage_keys_step(path, limit=3):
        pass


def test_compact_steps_resume_at_several_limits(tmp_path: Path):
    for limit in (1, 2, 3, 100):
        path = _make_db(tmp_path / f"lim{limit}")
        expected = _seed(path, 7)
        steps = 0
        while True:
            moved = db.compact_usage_keys_step(path, limit=limit)
            steps += 1
            # A reader at every moment sees a consistent record: old or v2.
            _assert_all_decode(path, expected)
            if moved == 0:
                break
            assert steps < 50
        assert db.compact_usage_keys_steps(path, budget_s=0.01) == 0
        with db.connect(path) as connection:
            assert connection.execute(
                "SELECT 1 FROM app_meta WHERE key=?", (db.USAGE_KEYS_COMPACT_MARKER,)
            ).fetchone()
            stored = [r[0] for r in connection.execute("SELECT value FROM usage_keys")]
        assert all(isinstance(v, bytes) and v[:1] == b"\x00" for v in stored)


def test_compact_resumes_after_cursor_loss_and_cache_clear(tmp_path: Path):
    path = _make_db(tmp_path)
    expected = _seed(path, 9)
    assert db.compact_usage_keys_step(path, limit=4) == 4
    with db.connect(path) as connection:
        connection.execute(
            "DELETE FROM app_meta WHERE key=?", (db.USAGE_KEYS_COMPACT_CURSOR_KEY,)
        )
    db._USAGE_KEYS_COMPACT_DONE.clear()  # simulate a process restart
    _finish_compaction(path)
    _assert_all_decode(path, expected)


def test_concurrent_reader_during_compaction(tmp_path: Path):
    path = _make_db(tmp_path)
    expected = _seed(path, 240)
    keys = {
        (
            kind,
            source,
            digest,
        ): f"usage.{'alias' if kind == 0 else 'identity'}.v1:{source}:{digest.hex()}"
        for (kind, source, digest) in expected
    }
    errors: list[str] = []
    reads = [0]
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            try:
                with db.connect(path) as connection:
                    for triple, key in keys.items():
                        got = read_meta(connection, key, None)
                        if got != expected[triple]:
                            errors.append(f"mismatch {key}: {got!r}")
                            return
                        reads[0] += 1
            except Exception as exc:  # noqa: BLE001 - collected and asserted below
                errors.append(repr(exc))
                return
            time.sleep(0.001)

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    try:
        while db.compact_usage_keys_step(path, limit=17):
            pass
    finally:
        stop.set()
        thread.join(timeout=10)
    assert errors == []
    assert reads[0] >= len(expected)
    _assert_all_decode(path, expected)


def test_reclaim_refuses_without_verified_backup(tmp_path: Path, monkeypatch):
    path = _make_db(tmp_path)
    _seed(path, 5)
    _finish_compaction(path)
    monkeypatch.setattr(db, "_RECLAIM_ONE_SHOT_MIN_TABLE_BYTES", 0)
    monkeypatch.setattr(db, "maybe_create_verified_backup", lambda *a, **k: None)
    result = db.maybe_reclaim_space(path)
    assert result["ran"] is False
    assert result["reason"] == "no_verified_backup"
    with db.connect(path) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM app_meta WHERE key=?",
                (db.USAGE_KEYS_COMPACT_RECLAIMED_KEY,),
            ).fetchone()
            is None
        )
        assert (
            connection.execute(
                "SELECT 1 FROM app_meta WHERE key=?",
                (db.USAGE_KEYS_COMPACT_ATTEMPT_KEY,),
            ).fetchone()
            is not None
        )


def test_reclaim_runs_after_compaction_and_logs_once(
    tmp_path: Path, monkeypatch, caplog: pytest.LogCaptureFixture
):
    path = _make_db(tmp_path)
    _seed(path, 5)
    _finish_compaction(path)
    monkeypatch.setattr(db, "_RECLAIM_ONE_SHOT_MIN_TABLE_BYTES", 0)
    with caplog.at_level(logging.INFO, logger="spend_app.db"):
        result = db.maybe_reclaim_space(path)
    assert result["ran"] is True
    assert Path(result["backup"]).is_file()
    info_lines = [
        r for r in caplog.records if "usage_keys reclaim complete" in r.getMessage()
    ]
    assert len(info_lines) == 1
    with db.connect(path) as connection:
        marker = json.loads(
            connection.execute(
                "SELECT value FROM app_meta WHERE key=?",
                (db.USAGE_KEYS_COMPACT_RECLAIMED_KEY,),
            ).fetchone()[0]
        )
    assert marker["backup"] == result["backup"]
    # Second call: nothing left to reclaim, no second VACUUM.
    assert db.maybe_reclaim_space(path)["ran"] is False


def test_reclaim_defers_when_vacuum_estimate_exceeds_busy_wait(
    tmp_path: Path, monkeypatch, caplog: pytest.LogCaptureFixture
):
    path = _make_db(tmp_path)
    _seed(path, 3)
    _finish_compaction(path)
    monkeypatch.setattr(db, "_RECLAIM_ONE_SHOT_MIN_TABLE_BYTES", 0)
    monkeypatch.setattr(db, "_RECLAIM_EST_BYTES_PER_SEC", 1.0)
    with caplog.at_level(logging.INFO, logger="spend_app.db"):
        result = db.maybe_reclaim_space(path)
        second = db.maybe_reclaim_space(path)
    assert result["ran"] is False
    assert result["reason"] == "vacuum_estimate_exceeds_busy_wait"
    assert second["reason"] == "throttled"
    deferred = [r for r in caplog.records if "reclaim deferred" in r.getMessage()]
    assert len(deferred) == 1


def test_older_schema_refuses_migrated_db(tmp_path: Path):
    assert db.SCHEMA_VERSION == 16
    path = _make_db(tmp_path)
    with db.connect(path) as connection:
        connection.execute(
            "UPDATE app_meta SET value=? WHERE key='schema_version'",
            (str(db.SCHEMA_VERSION + 1),),
        )
    with pytest.raises(RuntimeError, match="newer schema"):
        db.initialize(path)


def test_concurrent_vacuum_with_reader_and_writer(tmp_path: Path, monkeypatch):
    path = _make_db(tmp_path)
    blob = b"x" * 100_000
    with db.connect(path) as connection:
        connection.execute("CREATE TABLE vacuum_filler(data BLOB)")
        connection.execute("CREATE TABLE vacuum_writer(n INTEGER)")
        for _ in range(500):  # ~50 MB
            connection.execute("INSERT INTO vacuum_filler VALUES(?)", (blob,))
    _seed(path, 4)
    _finish_compaction(path)
    monkeypatch.setattr(db, "_RECLAIM_ONE_SHOT_MIN_TABLE_BYTES", 0)

    errors: list[str] = []
    writer_count = [0]
    reader_count = [0]
    stop = threading.Event()

    def writer():
        while not stop.is_set():
            try:
                with db.connect(path) as connection:
                    connection.execute(
                        "INSERT INTO vacuum_writer VALUES(?)", (writer_count[0],)
                    )
                writer_count[0] += 1
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(f"writer: {exc!r}")
                return
            time.sleep(0.001)

    def reader():
        while not stop.is_set():
            try:
                with db.connect_readonly(path) as connection:
                    connection.execute("SELECT COUNT(*) FROM vacuum_writer").fetchone()
                reader_count[0] += 1
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(f"reader: {exc!r}")
                return
            time.sleep(0.001)

    threads = [
        threading.Thread(target=writer, daemon=True),
        threading.Thread(target=reader, daemon=True),
    ]
    for thread in threads:
        thread.start()
    try:
        result = db.maybe_reclaim_space(path)
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=30)
    assert result["ran"] is True, result
    assert errors == []
    assert writer_count[0] > 0
    assert reader_count[0] > 0
    with db.connect(path) as connection:
        total = connection.execute("SELECT COUNT(*) FROM vacuum_writer").fetchone()[0]
        conn = sqlite3.connect(path)
        assert conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        conn.close()
    assert total == writer_count[0]


def _eligible_db(tmp_path: Path, monkeypatch) -> Path:
    path = _make_db(tmp_path)
    _seed(path, 4)
    _finish_compaction(path)
    monkeypatch.setattr(db, "_RECLAIM_ONE_SHOT_MIN_TABLE_BYTES", 0)
    return path


def test_reclaim_resumes_only_its_own_pause(tmp_path: Path, monkeypatch):
    from apscheduler.schedulers.base import STATE_RUNNING

    from spend_app.scheduler import CollectionScheduler, _run_usage_keys_reclaim

    path = _eligible_db(tmp_path, monkeypatch)
    sched = CollectionScheduler(database_path=path)
    sched.start()
    try:
        assert _run_usage_keys_reclaim(sched, path) is True
        assert sched.state == STATE_RUNNING  # our pause was resumed
        with db.connect(path) as connection:
            assert (
                connection.execute(
                    "SELECT 1 FROM app_meta WHERE key=?",
                    (db.USAGE_KEYS_COMPACT_RECLAIMED_KEY,),
                ).fetchone()
                is not None
            )
    finally:
        sched.shutdown(wait=True)


def test_reclaim_preserves_preexisting_pause(
    tmp_path: Path, monkeypatch, caplog: pytest.LogCaptureFixture
):
    from apscheduler.schedulers.base import STATE_PAUSED

    from spend_app.scheduler import CollectionScheduler, _run_usage_keys_reclaim

    path = _eligible_db(tmp_path, monkeypatch)
    calls: list = []
    monkeypatch.setattr(db, "maybe_reclaim_space", lambda p: calls.append(p))
    sched = CollectionScheduler(database_path=path)
    sched.start()
    try:
        sched.pause()  # paused by someone else (e.g. WS5 stop-all-jobs)
        with caplog.at_level(logging.INFO, logger="spend_app.scheduler"):
            assert _run_usage_keys_reclaim(sched, path) is False
        assert sched.state == STATE_PAUSED  # never un-paused by the reclaim
        assert calls == []  # no VACUUM ran
        deferred = [
            r
            for r in caplog.records
            if "usage_keys reclaim deferred (already_paused)" in r.getMessage()
        ]
        assert len(deferred) == 1
        with db.connect(path) as connection:
            # Refusal is not charged against the 1 h attempt throttle.
            assert (
                connection.execute(
                    "SELECT 1 FROM app_meta WHERE key=?",
                    (db.USAGE_KEYS_COMPACT_ATTEMPT_KEY,),
                ).fetchone()
                is None
            )
    finally:
        sched.resume()
        sched.shutdown(wait=True)


def test_reclaim_shutdown_during_drain_leaves_scheduler_paused(
    tmp_path: Path, monkeypatch
):
    from apscheduler.schedulers.base import STATE_PAUSED

    from spend_app.scheduler import CollectionScheduler, _run_usage_keys_reclaim

    path = _eligible_db(tmp_path, monkeypatch)
    calls: list = []
    monkeypatch.setattr(db, "maybe_reclaim_space", lambda p: calls.append(p))
    sched = CollectionScheduler(database_path=path)
    sched.start()
    release = threading.Event()
    entered = [threading.Event(), threading.Event()]

    def blocker(index: int) -> None:
        entered[index].set()
        release.wait(timeout=10)

    outcome: dict = {}
    thread = None
    try:
        sched.add_job(blocker, args=[0], id="reclaim-blocker-1")
        sched.add_job(blocker, args=[1], id="reclaim-blocker-2")
        assert entered[0].wait(timeout=5) and entered[1].wait(timeout=5)

        def run_helper() -> None:
            outcome["ran"] = _run_usage_keys_reclaim(sched, path)

        thread = threading.Thread(target=run_helper, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while sched.state != STATE_PAUSED and time.monotonic() < deadline:
            time.sleep(0.02)
        assert sched.state == STATE_PAUSED  # helper paused it and is draining
        sched.collection_stopping.set()  # shutdown begins during the drain wait
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert outcome.get("ran") is False
        assert calls == []  # no VACUUM ran
        assert sched.state == STATE_PAUSED  # no resume once shutdown owns the pause
        with db.connect(path) as connection:
            assert (
                connection.execute(
                    "SELECT 1 FROM app_meta WHERE key=?",
                    (db.USAGE_KEYS_COMPACT_ATTEMPT_KEY,),
                ).fetchone()
                is None
            )
    finally:
        release.set()
        sched.shutdown(wait=True)
