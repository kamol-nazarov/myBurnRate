"""Verified clean shutdown, crash detection, mid-run damage and the graceful stop request.

A real power loss cannot be simulated. A killed process (TerminateProcess, ``os._exit``) leaves the
same trace as one: a lease whose process is gone, and no clean record. These tests rely on that.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import textwrap
import time
from contextlib import closing
from pathlib import Path

import pytest

from spend_app import db, db_lifecycle, service

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _fresh_lifecycle_state():
    def reset():
        db_lifecycle._SESSIONS.clear()
        db_lifecycle._HALTED.clear()
        db_lifecycle._HALT_CACHE.clear()
        db_lifecycle.EXIT_REQUESTED.clear()
        db._RECOVERY_CHECKED.clear()

    reset()
    yield
    reset()


@pytest.fixture
def checks(monkeypatch):
    """Counts whole-file checks that ``initialize`` runs while a start is deciding."""
    calls: list[str] = []
    real = db.recover_corrupt_database

    def counting(path, **kwargs):
        calls.append(str(path))
        return real(path, **kwargs)

    monkeypatch.setattr(db, "recover_corrupt_database", counting)
    return calls


def _restart(path: Path) -> None:
    """What a new process would do: nothing remembered in memory."""
    db_lifecycle._SESSIONS.clear()
    db._RECOVERY_CHECKED.clear()
    db.initialize(path)


def _clean_exit(path: Path) -> None:
    db_lifecycle.end(path)
    db._RECOVERY_CHECKED.clear()


def _folder(path: Path) -> Path:
    return db_lifecycle.directory(path)


def _child(code: str, *args: str, **kwargs) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    return subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(code), *args],
        cwd=str(REPO),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        **kwargs,
    )


def _wait_for(proc: subprocess.Popen, token: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if token in line:
            return
        if not line and proc.poll() is not None:
            raise AssertionError(f"child exited early: {proc.returncode}")
    raise AssertionError(f"timed out waiting for {token!r}")


def _dead_lease(path: Path) -> Path:
    """A lease left by a process that no longer exists."""
    proc = _child("import time; print('up', flush=True); time.sleep(60)")
    _wait_for(proc, "up")
    pid, stamp = proc.pid, db_lifecycle.process_stamp(proc.pid)
    proc.kill()
    proc.wait()
    folder = _folder(path)
    folder.mkdir(parents=True, exist_ok=True)
    lease = folder / f"{pid}-{stamp}.lease"
    lease.write_text(json.dumps({"pid": pid, "stamp": stamp, "clean": True}), encoding="utf-8")
    return lease


def _tables(path: Path) -> list[tuple]:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute("SELECT type, name FROM sqlite_master ORDER BY 1, 2").fetchall()


# ------------------------------------------------------------------ the decision


def test_a_new_database_needs_no_check_and_leaves_a_clean_record(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    assert checks == []
    _clean_exit(path)
    assert (_folder(path) / "clean.json").is_file()
    assert list(_folder(path).glob("*.lease")) == []


def test_start_after_a_verified_clean_shutdown_skips_the_blocking_check(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    _restart(path)
    assert checks == []
    # The record was claimed: it cannot be seen again by a later start.
    assert not (_folder(path) / "clean.json").exists()


@pytest.mark.parametrize(
    "spoil",
    [
        pytest.param(lambda folder, path: (folder / "clean.json").unlink(), id="missing record"),
        pytest.param(lambda folder, path: (folder / "clean.json").write_text("{not json"), id="unreadable record"),
        pytest.param(lambda folder, path: (folder / "clean.json").write_text("[]"), id="record of the wrong shape"),
        pytest.param(
            lambda folder, path: (folder / "clean.json").write_text(
                json.dumps({**json.loads((folder / "clean.json").read_text()), "version": "0.0.1"})
            ),
            id="upgrade",
        ),
        pytest.param(
            lambda folder, path: (folder / "clean.json").write_text(
                json.dumps({**json.loads((folder / "clean.json").read_text()), "schema": 1})
            ),
            id="schema change",
        ),
        pytest.param(lambda folder, path: (folder / "verified.json").unlink(), id="never fully checked"),
        pytest.param(
            lambda folder, path: (folder / "verified.json").write_text(
                json.dumps({"at": time.time() - db_lifecycle.MAX_UNVERIFIED_SECONDS - 5})
            ),
            id="last full check too old",
        ),
        pytest.param(lambda folder, path: (folder / "corrupt.json").write_text("{}"), id="damage recorded"),
    ],
)
def test_any_doubt_runs_the_blocking_check(tmp_path, checks, spoil):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    spoil(_folder(path), path)
    _restart(path)
    assert len(checks) == 1


def test_files_changed_after_the_clean_shutdown_run_the_blocking_check(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    # A writer that does not use the lifecycle records (an older build, an external tool).
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("INSERT INTO app_meta(key, value) VALUES('outsider', '1')")
        connection.commit()
    _restart(path)
    assert len(checks) == 1


def test_a_replaced_database_file_runs_the_blocking_check(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    other = tmp_path / "other.db"
    db.initialize(other)
    db_lifecycle._SESSIONS.clear()
    os.replace(other, path)
    _restart(path)
    assert len(checks) == 1


def test_the_whole_check_settles_the_doubt_so_the_next_clean_start_skips(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    (_folder(path) / "clean.json").unlink()
    _restart(path)
    assert len(checks) == 1
    _clean_exit(path)
    _restart(path)
    assert len(checks) == 1


# ------------------------------------------------------------- crashed processes


def test_a_lease_of_a_dead_process_is_a_crash_and_runs_the_full_check(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    lease = _dead_lease(path)
    _restart(path)
    assert len(checks) == 1
    assert not lease.exists()  # settled once the check passed
    _clean_exit(path)
    _restart(path)
    assert len(checks) == 1


def test_a_reused_process_id_is_not_a_live_process(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    lease = _folder(path) / f"{os.getpid()}-1.lease"
    lease.write_text(json.dumps({"pid": os.getpid(), "stamp": "1", "clean": True}), encoding="utf-8")
    other = db_lifecycle.process_stamp(os.getpid())
    assert other not in {"1", None}
    _restart(path)
    assert len(checks) == 1


def test_a_garbled_lease_cannot_vouch_for_anything(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    (_folder(path) / "99999999-x.lease").write_text("garbage", encoding="utf-8")
    _restart(path)
    assert len(checks) == 1


CRASH_CHILD = """
    import os, sys, time
    from pathlib import Path
    from spend_app import db
    path = Path(sys.argv[1])
    db.initialize(path)
    connection = db.connect  # keep the context open: killed mid-transaction
    with connection(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO app_meta(key, value) VALUES('half-written', ?)", ("x" * 4096,))
        print("writing", flush=True)
        time.sleep(60)
"""


def test_a_process_killed_mid_write_makes_the_next_start_run_the_full_check(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    child = _child(CRASH_CHILD, str(path))
    _wait_for(child, "writing")
    child.kill()  # TerminateProcess on Windows: no atexit, no rollback, no lease cleanup
    child.wait()
    assert list(_folder(path).glob("*.lease")), "the killed process must leave its lease"
    _restart(path)
    assert len(checks) == 1
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT 1 FROM app_meta WHERE key='half-written'").fetchone() is None
        assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]


def test_a_process_killed_between_passes_makes_the_next_start_run_the_full_check(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    child = _child(
        """
        import sys, time
        from pathlib import Path
        from spend_app import db
        db.initialize(Path(sys.argv[1]))
        print("idle", flush=True)
        time.sleep(60)
        """,
        str(path),
    )
    _wait_for(child, "idle")
    child.kill()
    child.wait()
    _restart(path)
    assert len(checks) == 1


def test_a_live_peer_that_started_clean_lets_a_second_start_skip(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    peer = _child(
        """
        import sys, time
        from pathlib import Path
        from spend_app import db
        db.initialize(Path(sys.argv[1]))
        print("up", flush=True)
        time.sleep(60)
        """,
        str(path),
    )
    try:
        _wait_for(peer, "up")
        _restart(path)  # the desktop and the tracker are never started apart
        assert checks == []
        # The last process out writes the record; this one is not last.
        _clean_exit(path)
        assert not (_folder(path) / "clean.json").exists()
    finally:
        peer.kill()
        peer.wait()


def test_a_live_peer_that_started_uncertain_does_not_vouch(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    (_folder(path) / "clean.json").unlink()
    peer = _child(
        """
        import sys, time
        from pathlib import Path
        from spend_app import db_lifecycle
        decision = db_lifecycle.begin(Path(sys.argv[1]))  # uncertain, and never finishes its check
        print("blocking" if decision.blocking else "skip", flush=True)
        time.sleep(60)
        """,
        str(path),
    )
    try:
        _wait_for(peer, "blocking")
        _restart(path)
        assert len(checks) == 1
    finally:
        peer.kill()
        peer.wait()


# ----------------------------------------------------- an exit racing a start


def test_the_lease_exists_before_the_clean_record_is_read(tmp_path, monkeypatch):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    seen: list[bool] = []
    real = db_lifecycle._read_json

    def spying(target):
        if target.name == "clean.json":
            seen.append(any(_folder(path).glob(f"{os.getpid()}-*.lease")))
        return real(target)

    monkeypatch.setattr(db_lifecycle, "_read_json", spying)
    _restart(path)
    assert seen == [True]


def test_an_exiting_process_never_leaves_a_record_a_live_newcomer_could_be_misled_by(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    newcomer = _child(
        """
        import sys, time
        from pathlib import Path
        from spend_app import db, db_lifecycle
        db_lifecycle.begin(Path(sys.argv[1]))   # lease first, as initialize does
        print("leased", flush=True)
        time.sleep(60)
        """,
        str(path),
    )
    try:
        _wait_for(newcomer, "leased")
        _clean_exit(path)  # this process exits while the newcomer is starting
        assert not (_folder(path) / "clean.json").exists()
    finally:
        newcomer.kill()
        newcomer.wait()


def test_a_stale_clean_claim_cannot_survive_a_write_by_the_next_process(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    record = (_folder(path) / "clean.json").read_text()
    _restart(path)  # claims and deletes the record
    with db.connect(path) as connection:
        connection.execute("INSERT INTO app_meta(key, value) VALUES('later', '1')")
    db_lifecycle._SESSIONS.clear()  # this process dies without ending
    lease = _dead_lease(path)
    # Even a record put back by hand is refused: the files are not what it describes.
    (_folder(path) / "clean.json").write_text(record)
    _restart(path)
    assert len(checks) == 1
    assert not lease.exists()


# ---------------------------------------------------------------- damage mid-run


def _corrupt_file(path: Path) -> None:
    size = path.stat().st_size
    with open(path, "r+b") as handle:
        handle.seek(size // 2)
        handle.write(b"\xff" * 4096)
        handle.seek(size // 3)
        handle.write(b"\x00" * 4096)


def test_damage_found_by_the_background_check_halts_writes_but_not_reads(tmp_path, monkeypatch):
    path = tmp_path / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    _restart(path)  # a clean start: the check is deferred
    assert db_lifecycle._SESSIONS

    thread = db_lifecycle.start_background_check(path, lambda _p: True)
    assert thread is not None
    thread.join(timeout=30)
    assert (_folder(path) / "corrupt.json").is_file()
    assert db_lifecycle.EXIT_REQUESTED.is_set()  # the service leaves; the desktop restarts it
    with db.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM app_meta").fetchone()[0] > 0  # reads work
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("INSERT INTO app_meta(key, value) VALUES('x', '1')")
    with pytest.raises(db_lifecycle.DatabaseRepairingError):
        db_lifecycle.require_writable(path)


def test_the_halt_is_seen_by_other_processes_through_the_record(tmp_path):
    path = tmp_path / "spend.db"
    db.initialize(path)
    db_lifecycle.mark_corrupt(path, "test")
    other = _child(
        """
        import sys
        from pathlib import Path
        from spend_app import db_lifecycle
        print("halted" if db_lifecycle.halted(Path(sys.argv[1])) else "open", flush=True)
        """,
        str(path),
    )
    assert other.communicate(timeout=60)[0].strip().endswith("halted")


def test_a_start_that_finds_recorded_damage_repairs_through_the_existing_restore_path(tmp_path):
    path = tmp_path / "spend.db"
    db.initialize(path)
    with db.connect(path) as connection:
        connection.execute("INSERT INTO app_meta(key, value) VALUES('kept', '1')")
    backups = tmp_path / "backups"
    backups.mkdir()
    db.backup_database(path, backups / "auto-verified-20260101T000000Z-aaaa.db")
    _clean_exit(path)
    _corrupt_file(path)
    db_lifecycle.mark_corrupt(path, "background check")
    _restart(path)
    assert not (_folder(path) / "corrupt.json").exists()
    assert not db_lifecycle.halted(path)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert connection.execute("SELECT value FROM app_meta WHERE key='kept'").fetchone() == ("1",)
        assert connection.execute("SELECT 1 FROM app_meta WHERE key='db_recovery.last'").fetchone()
    assert list((tmp_path / "backups").glob("corrupt-*"))
    # Writes work again.
    with db.connect(path) as connection:
        connection.execute("INSERT INTO app_meta(key, value) VALUES('after', '1')")


def test_injected_corruption_still_recovers_on_the_full_check_path(tmp_path, checks):
    path = tmp_path / "spend.db"
    db.initialize(path)
    backups = tmp_path / "backups"
    backups.mkdir()
    db.backup_database(path, backups / "auto-verified-20260101T000000Z-bbbb.db")
    _clean_exit(path)
    _corrupt_file(path)  # the files no longer match the clean record
    _restart(path)
    assert len(checks) == 1
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]


def test_recovery_waits_for_a_handle_another_thread_still_holds(tmp_path, monkeypatch):
    """Windows refuses to move a file that is open; the swap waits briefly instead of failing."""
    source, dest = tmp_path / "a", tmp_path / "b"
    source.write_text("x")
    attempts: list[int] = []
    real_replace = Path.replace

    def flaky(self, target):
        attempts.append(1)
        if len(attempts) < 3:
            raise PermissionError(32, "in use")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", flaky)
    monkeypatch.setattr(os, "name", "nt")
    db._replace_waiting(source, dest, seconds=5)
    assert len(attempts) == 3 and dest.read_text() == "x"


@pytest.mark.skipif(os.name != "nt", reason="Windows refuses to replace open files")
def test_recovery_swaps_the_database_while_another_process_closes_its_handle(tmp_path):
    path = tmp_path / "spend.db"
    db.initialize(path)
    backups = tmp_path / "backups"
    backups.mkdir()
    db.backup_database(path, backups / "auto-verified-20260101T000000Z-cccc.db")
    _clean_exit(path)
    _corrupt_file(path)
    holder = _child(
        """
        import sqlite3, sys, time
        connection = sqlite3.connect(sys.argv[1])
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("SELECT count(*) FROM sqlite_master").fetchall()
        print("holding", flush=True)
        time.sleep(2.0)          # releases its handle on its own, as a short desktop read does
        connection.close()
        print("released", flush=True)
        """,
        str(path),
    )
    try:
        _wait_for(holder, "holding")
        db_lifecycle.mark_corrupt(path, "test")
        started = time.monotonic()
        _restart(path)
        assert time.monotonic() - started < 30
        with closing(sqlite3.connect(path)) as connection:
            assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]
    finally:
        holder.kill()
        holder.wait()


# ---------------------------------------------------------- concurrent startup


STARTER = """
    import sys, time
    from pathlib import Path
    from spend_app import db
    path, go, delay = Path(sys.argv[1]), Path(sys.argv[2]), float(sys.argv[3])
    print("ready", flush=True)
    while not go.exists():
        time.sleep(0.005)
    time.sleep(delay)
    db.initialize(path)
    from spend_app.connections import Store
    print("started", flush=True)
"""


@pytest.mark.parametrize("delays", [(0.0, 0.0), (0.0, 0.15), (0.15, 0.0), (0.0, 0.6), (0.6, 0.0)])
@pytest.mark.parametrize("fresh", [True, False])
def test_the_desktop_and_the_tracker_starting_together_agree(tmp_path, delays, fresh):
    """Two processes initialise one database at once, in either order, new file or old."""
    path = tmp_path / "spend.db"
    if not fresh:
        db.initialize(path)
        _clean_exit(path)
        db._RECOVERY_CHECKED.clear()
    serial = tmp_path / "serial.db"
    db.initialize(serial)
    go = tmp_path / "go"
    kids = [_child(STARTER, str(path), str(go), str(delay)) for delay in delays]
    for kid in kids:
        _wait_for(kid, "ready")
    go.write_text("go")
    for kid in kids:
        out, _ = kid.communicate(timeout=120)
        assert kid.returncode == 0, out
        assert "started" in out
    assert _tables(path) == _tables(serial)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]
    # Both exited normally: the last wrote the record, and no lease is left over.
    assert list(_folder(path).glob("*.lease")) == []
    assert (_folder(path) / "clean.json").is_file()


# ------------------------------------------------------------- graceful stop


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _start_tracker(root: Path, *, console_signals: bool = False) -> tuple[subprocess.Popen, int]:
    """Start a tracker on its own data root; returns the launcher and the serving process id."""
    port = _free_port()
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO),
        "BURNRATE_DATA_ROOT": str(root),
        "SPEND_DATABASE_PATH": str(root / "spend.db"),
        "BURNRATE_PORT": str(port),
        "BURNRATE_COLLECTOR_PROCESS": "0",
        "USERPROFILE": str(root / "home"),
        "HOME": str(root / "home"),
        "LOCALAPPDATA": str(root / "home" / "local"),
        "APPDATA": str(root / "home" / "roaming"),
    }
    for name in ("BURNRATE_HUB_URL", "BURNRATE_CENTRAL_SERVER", "BURNRATE_CLOUD_SERVER"):
        env.pop(name, None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "spend_app.service", "--port", str(port)],
        cwd=str(REPO),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=(
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)  # shares our console, so Ctrl+Break reaches it
            if console_signals
            else getattr(subprocess, "CREATE_NO_WINDOW", 0)
        ),
    )
    import urllib.request

    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"tracker exited early: {proc.returncode}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as response:
                if response.status == 200:
                    # The venv's python.exe is a launcher; the service is its child, and
                    # the pid file names the process that actually serves.
                    return proc, service.read_pid(root / "run" / service.PID_NAME) or proc.pid
        except OSError:
            time.sleep(0.25)
    proc.kill()
    raise AssertionError("tracker never became healthy")


def _stop(proc: subprocess.Popen, pid: int | None = None) -> None:
    if pid is not None and db_lifecycle.process_stamp(pid) is not None:
        try:
            os.kill(pid, 9 if os.name != "nt" else 15)  # a process this test started
        except OSError:
            pass
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def test_a_graceful_stop_request_ends_the_tracker_with_a_clean_record(tmp_path):
    root = tmp_path / "data"
    proc, pid = _start_tracker(root)
    try:
        assert service.request_graceful_stop(pid, root / "run", timeout=8.0) is True
        proc.wait(timeout=5)
        assert (root / "spend.db.lifecycle" / "clean.json").is_file()
        assert list((root / "spend.db.lifecycle").glob("*.lease")) == []
    finally:
        _stop(proc, pid)


def test_a_stop_signal_also_leaves_a_clean_record(tmp_path):
    """Ctrl+Break (Windows) / SIGTERM: uvicorn re-raises it after shutdown, which skips atexit."""
    import signal

    root = tmp_path / "data"
    proc, pid = _start_tracker(root, console_signals=True)
    try:
        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            os.kill(pid, signal.SIGTERM)
        proc.wait(timeout=30)
        deadline = time.monotonic() + 10
        while db_lifecycle.process_stamp(pid) is not None and time.monotonic() < deadline:
            time.sleep(0.1)
        assert (root / "spend.db.lifecycle" / "clean.json").is_file()
    finally:
        _stop(proc, pid)


def test_a_stale_stop_request_does_not_stop_a_new_tracker(tmp_path):
    root = tmp_path / "data"
    run = root / "run"
    run.mkdir(parents=True)
    # Left behind by an earlier tracker: right shape, other process.
    (run / service.STOP_REQUEST_NAME).write_text(json.dumps({"pid": 4242, "stamp": "1"}))
    proc, pid = _start_tracker(root)
    try:
        time.sleep(2.0)
        assert db_lifecycle.process_stamp(pid) is not None
        assert not (run / service.STOP_REQUEST_NAME).exists()
    finally:
        _stop(proc, pid)


def test_a_stop_request_naming_another_process_is_ignored(tmp_path):
    root = tmp_path / "data"
    proc, pid = _start_tracker(root)
    try:
        stamp = db_lifecycle.process_stamp(pid)
        request = root / "run" / service.STOP_REQUEST_NAME
        request.write_text(json.dumps({"pid": pid + 1, "stamp": stamp}), encoding="ascii")  # another process
        time.sleep(1.5)
        assert db_lifecycle.process_stamp(pid) == stamp
        request.write_text(json.dumps({"pid": pid, "stamp": "not-this-start"}), encoding="ascii")  # a past start
        time.sleep(1.5)
        assert db_lifecycle.process_stamp(pid) == stamp
    finally:
        _stop(proc, pid)


def test_a_tracker_that_ignores_the_request_is_left_to_the_old_stop_and_leaves_a_dead_lease(tmp_path, checks):
    path = tmp_path / "data" / "spend.db"
    db.initialize(path)
    _clean_exit(path)
    stubborn = _child(
        """
        import sys, time
        from pathlib import Path
        from spend_app import db
        db.initialize(Path(sys.argv[1]))
        print("up", flush=True)
        time.sleep(120)          # never looks at the request
        """,
        str(path),
    )
    try:
        _wait_for(stubborn, "up")
        started = time.monotonic()
        assert service.request_graceful_stop(stubborn.pid, tmp_path / "data" / "run", timeout=1.0) is False
        assert time.monotonic() - started < 10
        assert not (tmp_path / "data" / "run" / service.STOP_REQUEST_NAME).exists()  # withdrawn
        stubborn.kill()  # what _terminate_verified_pid does next
        stubborn.wait()
    finally:
        _stop(stubborn)
    _restart(path)
    assert len(checks) == 1  # an honest crash: the full check runs


def test_a_stop_request_for_a_process_that_is_not_running_does_nothing(tmp_path):
    assert service.request_graceful_stop(2**22 + 12345, tmp_path / "run", timeout=0.5) is False
    assert not (tmp_path / "run" / service.STOP_REQUEST_NAME).exists()


def test_the_stop_request_names_a_process_by_id_and_start_time(tmp_path):
    pid, stamp = os.getpid(), db_lifecycle.process_stamp(os.getpid())
    target = tmp_path / service.STOP_REQUEST_NAME
    target.write_text(json.dumps({"pid": pid, "stamp": stamp}))
    assert service._stop_requested(target, pid, stamp)
    assert not service._stop_requested(target, pid + 1, stamp)
    assert not service._stop_requested(target, pid, "other")
    target.write_text("garbage")
    assert not service._stop_requested(target, pid, stamp)


@pytest.mark.skipif(os.name != "nt", reason="the graceful request exists because Windows cannot signal a process")
def test_restart_service_asks_first_and_the_old_tracker_leaves_cleanly(tmp_path, monkeypatch):
    """The desktop's stop half of a restart, with a real tracker: no TerminateProcess, no dead lease.

    The start half is ``ensure_service`` (unchanged); it is replaced by a recorder because its
    first-run port probe races with a tracker that is still creating its access key.
    """
    from spend_app import native_desktop
    from tests_spend.test_api import make_settings

    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    terminated: list[int] = []
    real_terminate = native_desktop._terminate_verified_pid
    monkeypatch.setattr(
        native_desktop,
        "_terminate_verified_pid",
        lambda pid, *a, **k: terminated.append(pid) or real_terminate(pid, *a, **k),
    )
    root = tmp_path / "data"
    proc, pid = _start_tracker(root)
    port = int(service.read_port(root / "run" / service.PORT_NAME))
    client = native_desktop.NativeClient(make_settings(root / "spend.db"), port=port)
    started: list[int] = []
    monkeypatch.setattr(client, "ensure_service", lambda: started.append(1))
    try:
        result = client.restart_service()
        assert result["ok"], result
        assert started == [1]
        assert db_lifecycle.process_stamp(pid) is None  # the old tracker is gone
        assert terminated == []  # it left on request, not by TerminateProcess
        folder = root / "spend.db.lifecycle"
        assert list(folder.glob("*.lease")) == []  # no dead lease for the next start to find
        assert (folder / "clean.json").is_file()
    finally:
        _stop(proc, pid)
