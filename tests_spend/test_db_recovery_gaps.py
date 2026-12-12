"""Recovery across live writers, interrupted starts and interrupted swaps.

Recovery should never lose or hide data: a writer during a restore, a recoverer killed at any step,
a creator killed mid-create, and the first creation raced by two threads (second review of PR #86).

Real processes with files as barriers; the kill points are the real ``Path.replace`` calls of the swap.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from contextlib import closing, suppress
from pathlib import Path

import pytest

from spend_app import db, db_lock, db_recovery

REPO = Path(__file__).resolve().parents[1]


CHILD = textwrap.dedent(
    """
    import os, sys, time, pathlib
    from pathlib import Path
    from spend_app import db

    path, role, barrier = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])

    def wait_for(name):
        while not (barrier / name).exists():
            time.sleep(0.01)

    SWAP_NAMES = {path.name, path.name + "-wal", path.name + "-shm", path.name + "-journal"}
    calls = {"n": 0}
    real_replace = pathlib.Path.replace

    def hooked(self, target):
        swap = self.name in SWAP_NAMES or self.name.startswith(".burnrate-restore-")
        if swap:
            calls["n"] += 1
            if os.environ.get("DIE_BEFORE_REPLACE") == str(calls["n"]):
                os._exit(23)
            if os.environ.get("HOLD_BEFORE_PUBLISH") and self.name.startswith(".burnrate-restore-"):
                (barrier / f"{role}.at_publish").write_text("x")
                wait_for(f"{role}.go")
        result = real_replace(self, target)
        if swap and os.environ.get("DIE_AFTER_REPLACE") == str(calls["n"]):
            os._exit(23)
        return result

    pathlib.Path.replace = hooked

    if os.environ.get("DIE_MID_CREATE"):
        real_base = db._initialize_base
        def base(p):
            with db.connect(p) as connection:   # the file exists, with no schema
                connection.execute("PRAGMA user_version")
                statements = int(os.environ.get("CREATE_STATEMENTS", "0"))
                if statements:
                    connection.executescript(";".join(db.SCHEMA_SQL.split(";")[:statements]) + ";")
                    connection.execute("INSERT INTO app_meta(key,value) VALUES('kept','1')")
            os._exit(23)
        db._initialize_base = base

    if os.environ.get("WARM_THEN_WRITE"):
        db.initialize(path)                      # this process now has the path in its checked cache
        (barrier / f"{role}.warm").write_text("x")
        wait_for(f"{role}.write")
        db.initialize(path)
        with db.connect(path) as connection:
            connection.execute("INSERT INTO app_meta(key, value) VALUES(?, '1')", (f"row-{role}",))
        print("done", flush=True)
        sys.exit(0)

    print("started", flush=True)
    db.initialize(path)
    with db.connect(path) as connection:
        connection.execute("INSERT INTO app_meta(key, value) VALUES(?, '1')", (f"row-{role}",))
    print("done", flush=True)
    """
)


_CHILDREN: list[subprocess.Popen] = []


def _track(proc: subprocess.Popen) -> subprocess.Popen:
    _CHILDREN.append(proc)
    return proc


@pytest.fixture(autouse=True)
def _no_child_outlives_its_test():
    """A failed assertion must not leave a child holding the database's files (or its lock)."""
    yield
    while _CHILDREN:
        child = _CHILDREN.pop()
        if child.poll() is None:
            child.kill()
        with suppress(OSError, subprocess.SubprocessError):
            child.communicate(timeout=30)


def _spawn(path: Path, role: str, barrier: Path, **env: str) -> subprocess.Popen:
    return _track(subprocess.Popen(
        [sys.executable, "-c", CHILD, str(path), role, str(barrier)],
        cwd=str(REPO),
        env={**os.environ, "PYTHONPATH": str(REPO), **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ))


def _wait_for(path: Path, timeout: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.02)
    return False


def _finish(proc: subprocess.Popen, timeout: float = 120.0) -> tuple[int, str]:
    out, _ = proc.communicate(timeout=timeout)
    return proc.returncode, out


def _rows(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as connection:
        return {r[0] for r in connection.execute("SELECT key FROM app_meta WHERE key LIKE 'row-%' OR key='kept'")}


def _healthy_database_with_backup(tmp_path: Path) -> Path:
    path = tmp_path / "spend.db"
    db.initialize(path)
    with db.connect(path) as connection:
        connection.execute("INSERT INTO app_meta(key, value) VALUES('kept', '1')")
    backups = tmp_path / "backups"
    backups.mkdir()
    db.backup_database(path, backups / "auto-verified-20260101T000000Z-aaaa.db")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db._RECOVERY_CHECKED.clear()
    return path


def _corrupt(path: Path) -> None:
    size = path.stat().st_size
    with open(path, "r+b") as handle:
        handle.seek(size // 2)
        handle.write(b"\xff" * 4096)
        handle.seek(size // 3)
        handle.write(b"\x00" * 4096)


def _leftovers(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".burnrate-restore-") or p.name.endswith(".restoring"))


def _assert_whole(path: Path) -> None:
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]


# ---------------------------------------------------------------- C1: a writer during the restore


def test_a_warmed_writer_during_a_restore_waits_and_its_commit_survives(tmp_path):
    path = _healthy_database_with_backup(tmp_path)
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    writer = _spawn(path, "W", barrier, WARM_THEN_WRITE="1")
    assert _wait_for(barrier / "W.warm")
    _corrupt(path)
    recoverer = _spawn(path, "R", barrier, HOLD_BEFORE_PUBLISH="1")
    assert _wait_for(barrier / "R.at_publish")  # the live path is empty right now
    (barrier / "W.write").write_text("go")
    try:
        writer.wait(timeout=8)  # unfixed: it creates a database and commits at once; fixed: it waits for the restore
    except subprocess.TimeoutExpired:
        pass
    (barrier / "R.go").write_text("go")
    code_w, out_w = _finish(writer)
    code_r, out_r = _finish(recoverer)
    assert (code_w, code_r) == (0, 0), (out_w, out_r)
    assert _rows(path) == {"kept", "row-W", "row-R"}
    _assert_whole(path)
    assert _leftovers(tmp_path) == []


def test_a_connection_to_a_path_this_process_initialized_never_creates_a_database(tmp_path):
    path = tmp_path / "spend.db"
    db.initialize(path)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    with pytest.raises(sqlite3.OperationalError), db.connect(path) as connection:
        connection.execute("SELECT 1")
    assert not path.exists()  # and nothing was created
    db.initialize(path)  # creating is initialize's job
    assert path.exists()


# --------------------------------------------------------------- C2: a recoverer killed mid-swap


@pytest.mark.parametrize("n", [1, 2, 3, 4])
@pytest.mark.parametrize("when", ["BEFORE", "AFTER"])
@pytest.mark.parametrize("staging", ["intact", "missing", "partial"])
def test_a_recoverer_killed_at_any_step_never_leaves_an_empty_history(tmp_path, n, when, staging):
    path = _healthy_database_with_backup(tmp_path)
    _corrupt(path)
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    died = _spawn(path, "R", barrier, **{f"DIE_{when}_REPLACE": str(n)})
    code, out = _finish(died)
    if code == 0:
        pytest.skip("the swap has fewer steps than this kill point")
    assert code == 23, out
    for leftover in tmp_path.glob(".burnrate-restore-*"):
        if staging == "missing":
            leftover.unlink()
        elif staging == "partial":
            leftover.write_bytes(leftover.read_bytes()[:1024])
    db._RECOVERY_CHECKED.clear()
    db.initialize(path)  # a new process would do exactly this
    assert "kept" in _rows(path), "the history was replaced by an empty database"
    _assert_whole(path)
    assert _leftovers(tmp_path) == []


# ---------------------------------------------------------------- C3: first creation, threads


@pytest.mark.parametrize("statements", [0, 1, 2, 8, 15, 26])
def test_a_creator_killed_mid_create_does_not_leave_a_database_that_never_starts(tmp_path, statements):
    path = tmp_path / "spend.db"
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    code, out = _finish(_spawn(path, "X", barrier, DIE_MID_CREATE="1", CREATE_STATEMENTS=str(statements)))
    assert code == 23, out
    assert path.exists() and path.stat().st_size > 0
    db._RECOVERY_CHECKED.clear()
    db.initialize(path)
    _assert_whole(path)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT 1 FROM app_meta WHERE key='schema_version'").fetchone()
    if statements:
        assert _rows(path) == {"kept"}
    assert Path(f"{path}{db_lock.SUFFIX}").stat().st_size == 1


# --------------------------------------------- a connection held open across the restore (Windows)


def _damaged_with_backup(tmp_path: Path) -> Path:
    path = _healthy_database_with_backup(tmp_path)
    _corrupt(path)
    return path


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to move an open file")
def test_a_reader_released_while_the_restore_waits_lets_it_finish(tmp_path):
    path = _damaged_with_backup(tmp_path)
    reader = sqlite3.connect(path, check_same_thread=False)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM sqlite_master").fetchall()
    threading.Timer(1.0, reader.close).start()
    result = db.recover_corrupt_database(path)
    assert result and result["action"] == "restored_backup"
    assert "kept" in _rows(path)
    _assert_whole(path)
    assert _leftovers(tmp_path) == []


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to move an open file")
def test_a_reader_held_across_the_restore_makes_it_fail_with_the_database_intact(tmp_path):
    """Not a gap: the shipped build already fails this simple schedule closed (and so does this PR)."""
    path = _damaged_with_backup(tmp_path)
    before = path.read_bytes()
    reader = sqlite3.connect(path)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM sqlite_master").fetchall()
    try:
        with pytest.raises(PermissionError):
            db.recover_corrupt_database(path)
        assert path.read_bytes() == before  # not half-swapped: the live file is exactly what it was
        assert _leftovers(tmp_path) == []  # no marker, no staging file
        assert not list((tmp_path / "backups").glob("corrupt-*"))
    finally:
        reader.close()
    result = db.recover_corrupt_database(path)  # the next start, with the reader gone
    assert result and "kept" in _rows(path)
    _assert_whole(path)
    assert _leftovers(tmp_path) == []


def _pause_after_quarantine(tmp_path):
    """Stop between moving the original and publishing the replacement."""
    path = _healthy_database_with_backup(tmp_path)
    saved = next((tmp_path / "backups").glob("auto-*.db"))
    _corrupt(path)
    folder = tmp_path / "backups" / "corrupt-20261212T090000Z"
    folder.mkdir()
    stage = tmp_path / ".burnrate-restore-abc12345"
    db.backup_database(saved, stage)
    with db_lock.exclusive(path), db._recovery_lock(path):
        db_recovery.begin(path, folder, stage, saved)
        path.replace(folder / path.name)
    assert not path.exists()
    return path, saved, folder, stage


def test_missing_backup_never_changes_an_interrupted_restore_into_an_empty_one(tmp_path):
    path, saved, folder, stage = _pause_after_quarantine(tmp_path)
    held = tmp_path / "temporarily-unavailable.db"
    saved.replace(held)
    stage.write_bytes(b"interrupted copy")
    original = (folder / path.name).read_bytes()
    for _ in range(2):
        with pytest.raises(RuntimeError, match="requires a verified backup"):
            db.initialize(path)
        assert db_recovery.pending(path)
        assert not path.exists()
        assert (folder / path.name).read_bytes() == original
        assert stage.read_bytes() == b"interrupted copy"
        with pytest.raises(sqlite3.OperationalError), db.connect(path):
            pytest.fail("pending recovery cannot accept writes")
        assert not path.exists()
    held.replace(saved)
    db.initialize(path)
    assert _rows(path) == {"kept"}
    _assert_whole(path)
    assert not _leftovers(tmp_path)


def test_unrelated_live_file_is_never_replaced_when_restarting_a_swap(tmp_path):
    path, _, folder, stage = _pause_after_quarantine(tmp_path)
    external = tmp_path / "other.db"
    with closing(sqlite3.connect(external)) as c:
        c.execute("CREATE TABLE keep_me (key TEXT)")
    external.replace(path)
    before = [p.read_bytes() for p in (path, folder / path.name, stage)]
    with pytest.raises(RuntimeError, match="Cannot verify"):
        db.initialize(path)
    assert [p.read_bytes() for p in (path, folder / path.name, stage)] == before
    assert db_recovery.pending(path)


def test_incomplete_restore_marker_refuses_to_create_a_new_database(tmp_path):
    path = tmp_path / "spend.db"
    note = db_recovery.marker(path)
    note.write_bytes(b'{"version":1,')
    with pytest.raises(RuntimeError, match="Cannot verify"):
        db.initialize(path)
    assert not path.exists()
    assert note.read_bytes() == b'{"version":1,'


def test_interrupted_creation_cannot_authorize_a_different_unknown_database(tmp_path):
    path = tmp_path / "spend.db"
    with db_lock.exclusive(path), db_lock.first_create(path):
        db_lock.mark_creating(path)
        assert db_lock.interrupted_creation(path)
        replacement = tmp_path / "other.db"
        with closing(sqlite3.connect(replacement)) as c:
            c.execute("PRAGMA user_version=123")
        replacement.replace(path)
        assert not db_lock.interrupted_creation(path)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="could not be identified"):
        db.initialize(path)
    assert path.read_bytes() == before


def test_two_openers_padding_the_same_empty_lock_still_allow_first_creation(tmp_path):
    path = tmp_path / "new.db"
    sidecar = Path(f"{path}{db_lock.SUFFIX}")
    sidecar.write_bytes(b"\0\0")
    db.initialize(path)
    _assert_whole(path)
    assert sidecar.read_bytes() == b"\0"


def test_receipt_does_not_authorize_unrecognized_tables_in_the_same_file(tmp_path):
    path = tmp_path / "spend.db"
    with db_lock.exclusive(path), db_lock.first_create(path):
        db_lock.mark_creating(path)
        with closing(sqlite3.connect(path)) as c:
            c.executescript(db.SCHEMA_SQL.split(";")[0] + ";")
            c.execute("CREATE TABLE other_data (value TEXT)")
        assert db_lock.interrupted_creation(path)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="could not be identified"):
        db.initialize(path)
    assert path.read_bytes() == before


def test_restart_after_publication_preserves_later_commits_and_recovery_record(tmp_path):
    path, saved, folder, stage = _pause_after_quarantine(tmp_path)
    stage.replace(path)
    with closing(sqlite3.connect(path)) as c:
        c.execute("INSERT INTO app_meta(key,value) VALUES('row-later','1')")
        c.commit()
    db.initialize(path)
    assert _rows(path) == {"kept", "row-later"}
    with db.connect_readonly(path) as c:
        receipt = json.loads(c.execute("SELECT value FROM app_meta WHERE key='db_recovery.last'").fetchone()[0])
    assert receipt["restoredFrom"] == saved.name
    assert receipt["quarantineDir"] == str(folder)
    assert not _leftovers(tmp_path)
