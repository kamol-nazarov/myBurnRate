"""Processes that start on one database together must not interleave their start-up steps.

Real processes, with files as barriers, in both orders. Two defects of v0.6.21 are covered:
a second process restoring a database the first had already repaired (committed data lost), and
a process finding the file another had just created before its schema existed (start refused).
"""

from __future__ import annotations

import errno
import os
import sqlite3
import subprocess
import sys
import threading
import textwrap
import time
from contextlib import closing
from pathlib import Path

import pytest

from spend_app import db, db_lock

REPO = Path(__file__).resolve().parents[1]

CHILD = textwrap.dedent(
    """
    import os, sys, time
    from pathlib import Path
    from contextlib import nullcontext
    from spend_app import db, db_lock

    path, role, barrier = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])

    def wait_for(name):
        while not (barrier / name).exists():
            time.sleep(0.01)

    if os.environ.get("NO_LOCK"):
        db_lock.exclusive = lambda *a, **k: nullcontext()
    if os.environ.get("HOLD_AFTER_PROBE"):
        real_probe = db._probe_database_corrupt
        def probe(p):
            damaged = real_probe(p)
            if damaged:
                (barrier / f"{role}.probed").write_text("x")
                wait_for(f"{role}.go")
            return damaged
        db._probe_database_corrupt = probe
    if os.environ.get("HOLD_AT_CREATE"):
        real_base = db._initialize_base
        def base(p):
            with db.connect(p) as connection:  # the file now exists, with no schema yet
                connection.execute("PRAGMA user_version")
            (barrier / f"{role}.created").write_text("x")
            wait_for(f"{role}.go")
            return real_base(p)
        db._initialize_base = base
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
        try:
            child.communicate(timeout=30)
        except Exception:  # noqa: BLE001 - cleanup only
            pass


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
        return {row[0] for row in connection.execute("SELECT key FROM app_meta WHERE key LIKE 'row-%' OR key='kept'")}


def _damaged_database(tmp_path: Path) -> Path:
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
    size = path.stat().st_size
    with open(path, "r+b") as handle:
        handle.seek(size // 2)
        handle.write(b"\xff" * 4096)
        handle.seek(size // 3)
        handle.write(b"\x00" * 4096)
    return path


@pytest.mark.parametrize("first, second", [("A", "B"), ("B", "A")])
def test_a_second_process_never_restores_a_database_the_first_already_repaired(tmp_path, first, second):
    path = _damaged_database(tmp_path)
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    one = _spawn(path, first, barrier, HOLD_AFTER_PROBE="1")
    assert _wait_for(barrier / f"{first}.probed"), "the first process never probed the damage"
    two = _spawn(path, second, barrier, HOLD_AFTER_PROBE="1")
    # The second process starts, and waits: it must not reach its own probe while the first holds the file.
    assert not _wait_for(barrier / f"{second}.probed", timeout=3.0)
    (barrier / f"{first}.go").write_text("go")
    code_one, out_one = _finish(one)
    code_two, out_two = _finish(two)
    assert code_one == 0, out_one
    assert code_two == 0, out_two
    assert _rows(path) == {"kept", f"row-{first}", f"row-{second}"}  # the first's committed row survives
    assert len(list((tmp_path / "backups").glob("corrupt-*"))) == 1  # one restore, not two
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]


def test_without_the_lock_the_same_schedule_loses_the_committed_row(tmp_path):
    """The schedule above is real: unlocked, both processes probe the damage and the second restore wins."""
    path = _damaged_database(tmp_path)
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    env = {"HOLD_AFTER_PROBE": "1", "NO_LOCK": "1"}
    a = _spawn(path, "A", barrier, **env)
    b = _spawn(path, "B", barrier, **env)
    assert _wait_for(barrier / "A.probed") and _wait_for(barrier / "B.probed")
    (barrier / "A.go").write_text("go")
    deadline = time.monotonic() + 60
    while "row-A" not in _rows(path) and time.monotonic() < deadline:
        time.sleep(0.05)
    (barrier / "B.go").write_text("go")
    _finish(a)
    _finish(b)
    assert "row-A" not in _rows(path)  # replaced by the second restore: committed data lost


@pytest.mark.parametrize("first, second", [("A", "B"), ("B", "A")])
def test_a_process_waits_for_the_first_creation_to_finish_its_schema(tmp_path, first, second):
    path = tmp_path / "spend.db"
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    one = _spawn(path, first, barrier, HOLD_AT_CREATE="1")
    assert _wait_for(barrier / f"{first}.created")
    two = _spawn(path, second, barrier)
    time.sleep(2.0)  # the second one is up and waiting, not failing
    assert two.poll() is None
    (barrier / f"{first}.go").write_text("go")
    code_one, out_one = _finish(one)
    code_two, out_two = _finish(two)
    assert (code_one, code_two) == (0, 0), (out_one, out_two)
    assert _rows(path) == {f"row-{first}", f"row-{second}"}
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]


def test_without_the_lock_the_second_process_refuses_to_start_on_a_half_created_file(tmp_path):
    path = tmp_path / "spend.db"
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    one = _spawn(path, "A", barrier, HOLD_AT_CREATE="1", NO_LOCK="1")
    assert _wait_for(barrier / "A.created")
    two = _spawn(path, "B", barrier, NO_LOCK="1")
    code_two, out_two = _finish(two)
    (barrier / "A.go").write_text("go")
    _finish(one)
    assert code_two != 0 and "could not be identified" in out_two


TAKER = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from spend_app import db_lock
    with db_lock.exclusive(Path(sys.argv[1]), timeout=5):
        print("ok")
    """
)

HOLDER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from spend_app import db_lock
    with db_lock.exclusive(Path(sys.argv[1])):
        print("held", flush=True)
        time.sleep(120)
    """
)


def _holder(path: Path) -> subprocess.Popen:
    proc = _track(subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(path)], cwd=str(REPO),
        env={**os.environ, "PYTHONPATH": str(REPO)}, stdout=subprocess.PIPE, text=True,
    ))
    assert proc.stdout.readline().strip() == "held"
    return proc


def test_the_lock_is_released_when_its_holder_is_killed(tmp_path):
    path = tmp_path / "spend.db"
    holder = _holder(path)
    with pytest.raises(TimeoutError):
        with db_lock.exclusive(path, timeout=0.3):
            pass
    holder.kill()  # TerminateProcess on Windows: nothing runs in the holder
    holder.wait()
    started = time.monotonic()
    with db_lock.exclusive(path, timeout=10):
        pass
    assert time.monotonic() - started < 5


def test_the_lock_is_shared_by_the_threads_of_one_process(tmp_path):
    """A thread that arrives while another holds it goes straight in: no thread ever waits for a thread."""
    import threading

    path = tmp_path / "spend.db"
    entered = threading.Event()
    with db_lock.exclusive(path):
        with db_lock.exclusive(path):  # nested: no deadlock
            pass

        def other():
            with db_lock.exclusive(path, timeout=0.5):
                entered.set()

        thread = threading.Thread(target=other)
        thread.start()
        thread.join(5)
        assert entered.is_set()
    # and once every holder is out, another process may take it
    holder_free = subprocess.run(
        [sys.executable, "-c", TAKER, str(path)],
        cwd=str(REPO), env={**os.environ, "PYTHONPATH": str(REPO)}, capture_output=True, text=True, timeout=60,
    )
    assert holder_free.stdout.strip() == "ok", holder_free.stderr


# ----------------------------------------------------- first creation across the threads of a process


def _assert_whole(path: Path) -> None:
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]


def test_two_threads_creating_one_database_both_succeed(tmp_path):
    path = tmp_path / "spend.db"
    first_in_create, release = threading.Event(), threading.Event()
    real_base = db._initialize_base
    errors: list[BaseException] = []

    def slow_base(p):
        if not first_in_create.is_set():
            first_in_create.set()
            with db.connect(p) as connection:  # the file exists with no schema
                connection.execute("PRAGMA user_version")
            release.wait(30)
        return real_base(p)

    def run():
        try:
            db.initialize(path)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    db._initialize_base = slow_base
    try:
        a = threading.Thread(target=run)
        a.start()
        assert first_in_create.wait(30)
        b = threading.Thread(target=run)
        b.start()
        time.sleep(1.5)  # b is up against the half-created file
        release.set()
        a.join(60)
        b.join(60)
    finally:
        db._initialize_base = real_base
    assert errors == []
    _assert_whole(path)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT 1 FROM app_meta WHERE key='schema_version'").fetchone()


# ------------------------------------------------------ the lock file: hygiene and errors


def test_the_lock_sidecar_is_not_a_backup_and_not_counted_as_one(tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    names = [f"auto-verified-20260101T00000{i}Z-aaaa.db" for i in range(3)]
    for name in names:
        (backups / name).write_bytes(b"x")
    (backups / f"{names[0]}.init.lock").write_bytes(b"\0")
    assert db.prune_automatic_backups(backups, keep=3) == 0
    assert sorted(p.name for p in backups.glob("*.db")) == sorted(names)
    removed, failed = db.remove_database_backups(backups)
    assert (removed, failed) == (3, [])  # three copies; the lock is neither counted nor a failure
    # and it is left alone: removing a lock file under a holder would split the next lock onto another file
    assert (backups / f"{names[0]}.init.lock").exists()


def test_a_short_timeout_is_not_stretched_by_another_thread_waiting_for_the_os_lock(tmp_path):
    """The wait for another thread of this process counts against the caller's own timeout."""
    path = tmp_path / "spend.db"
    holder = _holder(path)
    waiter_started = threading.Event()

    def long_waiter():
        waiter_started.set()
        try:
            with db_lock.exclusive(path, timeout=20):
                pass
        except TimeoutError:
            pass

    thread = threading.Thread(target=long_waiter, daemon=True)
    thread.start()
    assert waiter_started.wait(5)
    time.sleep(0.5)  # the waiter is now inside the operating-system wait, holding the process's mutex
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        with db_lock.exclusive(path, timeout=0.2):
            pass
    assert time.monotonic() - started < 3
    holder.kill()
    holder.wait()
    thread.join(30)


def test_the_uninstaller_removes_the_lock_but_wipe_data_keeps_and_reports_it(tmp_path, monkeypatch, capsys):
    """Only the uninstaller knows every process has stopped; a wipe leaves the lock and says so."""
    import json
    import tempfile

    from spend_app import cli

    path = tmp_path / "data" / "spend.db"
    path.parent.mkdir()
    path.write_bytes(b"x")
    lock_file = Path(f"{path}{db_lock.SUFFIX}")
    lock_file.write_bytes(b"\0")
    monkeypatch.setenv("SPEND_DATABASE_PATH", str(path))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["burnrate", "wipe", "--data", "--yes"])
    assert cli.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert not path.exists()
    assert lock_file.exists() and report["data"]["kept"] == [lock_file.name]
    installer = (REPO / "packaging" / "burnrate-native.nsi").read_text(encoding="utf-8")
    assert "spend.db.init.lock" in installer


def test_an_unwritable_lock_file_is_its_own_clear_error_not_a_timeout(tmp_path, monkeypatch):
    real_open = open

    def refusing(file, *args, **kwargs):
        if str(file).endswith(db_lock.SUFFIX):
            raise PermissionError(errno.EACCES, "denied")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", refusing)
    started = time.monotonic()
    with pytest.raises(OSError, match="start-up lock"):
        with db_lock.exclusive(tmp_path / "spend.db"):
            pass
    assert time.monotonic() - started < 5


@pytest.mark.skipif(os.name != "nt", reason="the byte-range lock call under test is msvcrt's")
@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.EIO, "input/output error"),
        OSError(errno.EACCES, "Access is denied", None, 5),  # ERROR_ACCESS_DENIED: a permission problem
    ],
    ids=["EIO", "winerror-5"],
)
def test_a_lock_failure_that_is_not_contention_surfaces_at_once(tmp_path, monkeypatch, error):
    import msvcrt

    calls = []

    def broken(*_args):
        calls.append(1)
        raise error

    monkeypatch.setattr(msvcrt, "locking", broken)
    started = time.monotonic()
    with pytest.raises(OSError, match="start-up lock"):
        with db_lock.exclusive(tmp_path / "other.db", timeout=30):
            pass
    assert time.monotonic() - started < 5 and len(calls) == 1


@pytest.mark.skipif(os.name != "nt", reason="the byte-range lock call under test is msvcrt's")
def test_real_contention_is_still_waited_for(tmp_path):
    path = tmp_path / "spend.db"
    holder = _holder(path)
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            with db_lock.exclusive(path, timeout=0.4):
                pass
        assert time.monotonic() - started >= 0.3
    finally:
        holder.kill()
        holder.wait()
