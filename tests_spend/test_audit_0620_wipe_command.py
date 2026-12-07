"""Regression tests for the 0.6.20 code audit findings T6b-2 and T6b-3: ``burnrate wipe --data``.

T6b-2: with ``SPEND_DATABASE_PATH`` in a shared folder the wipe deleted that folder's ``logs``,
``run``, ``backups``, ``snapshots``, ``updates``, ``.env`` and ``native-window.json``.
T6b-3: every failed delete was swallowed, so the command printed ``ok: true`` and exited 0 with
the database still on disk.

Every test aims the command at folders under ``tmp_path``: the database, the data root, the
home folder and the temp folder are all redirected before the command runs.
"""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest

from spend_app import cli, service
from spend_app.db import connect, initialize


class Sandbox:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.data_root = root / "approot"
        self.work = root / "work"
        self.temp = root / "tmp"
        self.webview_cache = self.temp / "burnrate-wv2-sessions"


@pytest.fixture
def sandbox(tmp_path, monkeypatch) -> Sandbox:
    box = Sandbox(tmp_path)
    for folder in (
        box.data_root,
        box.work,
        box.temp,
        tmp_path / "lad",
        tmp_path / "home",
    ):
        folder.mkdir()
    monkeypatch.setenv("BURNRATE_DATA_ROOT", str(box.data_root))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TEMP", str(box.temp))
    monkeypatch.setenv("TMP", str(box.temp))
    monkeypatch.setattr(tempfile, "tempdir", str(box.temp))
    monkeypatch.delenv("BURNRATE_DEV", raising=False)
    monkeypatch.delenv("SPEND_DATABASE_PATH", raising=False)
    return box


def _make_database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE t(x)")
        connection.execute("INSERT INTO t VALUES (1)")
        connection.commit()
    finally:
        connection.close()


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _fill_data_root(root: Path) -> None:
    """Everything BURNRATE keeps in its own folder besides the database."""
    _write(root / ".env", "BURNRATE_ENABLE_ZAI_QUOTA=1\n")
    _write(root / "native-window.json", "{}")
    _write(root / ".burnrate-auth" / "access.key", "a" * 64)
    _write(root / "logs" / "dashboard.log", "log line\n")
    _write(root / "run" / "burnrate.port", "17331\n")
    _write(root / "backups" / "auto-verified-20260101T000000.db", "backup\n")
    _write(root / "snapshots" / "claude-statusline-0123456789abcdef.json", "{}")
    _write(root / "updates" / "wheel-update-error.txt", "none\n")


def _wipe(monkeypatch, capsys, *flags: str) -> tuple[int, dict]:
    monkeypatch.setattr(sys, "argv", ["burnrate", "wipe", *flags])
    code = cli.main()
    return code, json.loads(capsys.readouterr().out)


def _paths(entries) -> set[Path]:
    return {
        Path(entry["path"] if isinstance(entry, dict) else entry) for entry in entries
    }


def _hold_service_lock(monkeypatch, data_root: Path):
    """Take the single-instance lock a service holds while it runs with this data root."""
    with monkeypatch.context() as patch:
        patch.setenv("BURNRATE_DATA_ROOT", str(data_root))
        lock = service.acquire_mutex(service.mutex_name())
    assert lock
    return lock


def _refuse_to_delete(monkeypatch, *names: str) -> None:
    """Make deleting the named files fail, as Windows does while another handle has them open."""
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if os.path.basename(os.fspath(path)) in names:
            raise PermissionError(
                errno.EACCES,
                "The file is being used by another process",
                os.fspath(path),
            )
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)


def test_t6b2_custom_database_path_keeps_the_files_beside_it(
    sandbox, monkeypatch, capsys
):
    """Case A of the audit repro: only the database files go from a folder BURNRATE does not own."""
    work = sandbox.work
    database = work / "spend.db"
    _make_database(database)
    wal = _write(Path(f"{database}-wal"), "wal")
    shm = _write(Path(f"{database}-shm"), "shm")
    neighbours = {
        work / "logs" / "project-notes.txt": "not burnrate's\n",
        work / "backups" / "thesis-backup.zip": "not burnrate's\n",
        work / "run" / "job.pid": "123\n",
        work / "updates" / "driver.msi": "not burnrate's\n",
        work / "snapshots" / "vm.img": "not burnrate's\n",
        work / ".env": "OTHER_PROJECT_SECRET=placeholder\n",
        work / "native-window.json": "{}",
        work / "keep" / "untouched.txt": "stays\n",
    }
    for path, text in neighbours.items():
        _write(path, text)
    _fill_data_root(sandbox.data_root)
    _write(sandbox.webview_cache / "cache.bin", "x")
    monkeypatch.setenv("SPEND_DATABASE_PATH", str(database))

    code, payload = _wipe(monkeypatch, capsys, "--data", "--yes")

    for path, text in neighbours.items():
        assert path.read_text(encoding="utf-8") == text, path
    assert not database.exists() and not wal.exists() and not shm.exists()
    # BURNRATE's own files live in its data root, and those are the ones that go.
    assert list(sandbox.data_root.iterdir()) == []
    assert not sandbox.webview_cache.exists()
    assert code == 0 and payload["ok"] is True
    assert payload["data"]["notRemoved"] == []
    assert _paths(payload["data"]["left"]) == {
        work / "logs",
        work / "backups",
        work / "run",
        work / "updates",
        work / "snapshots",
        work / ".env",
        work / "native-window.json",
    }
    assert {
        database,
        wal,
        shm,
        sandbox.data_root / "logs",
        sandbox.webview_cache,
    } <= _paths(payload["data"]["removed"])


def test_t6b2_folder_beside_a_custom_database_goes_only_when_burnrate_made_it(
    sandbox, monkeypatch, capsys
):
    """The desktop starts the service with the database's folder as its data root, so the service
    creates ``logs`` and ``run`` there. The wipe removes the ones it can prove it created."""
    from spend_app import wipe

    work = sandbox.work
    database = work / "spend.db"
    _make_database(database)
    notes = _write(work / "logs" / "project-notes.txt", "was here before BURNRATE\n")
    with monkeypatch.context() as patch:
        patch.setenv("BURNRATE_DATA_ROOT", str(work))
        service.ensure_directories()
        service.ensure_directories()  # a later start changes nothing
    assert (work / "run" / wipe.OWNED_MARKER).is_file()
    assert not (work / "logs" / wipe.OWNED_MARKER).exists()
    _write(work / "run" / "burnrate.port", "17331\n")
    _write(
        work / "logs" / "dashboard.log",
        "BURNRATE's log, in a folder that was already there\n",
    )
    _write(work / ".burnrate-auth" / "access.key", "a" * 64)
    monkeypatch.setenv("SPEND_DATABASE_PATH", str(database))

    code, payload = _wipe(monkeypatch, capsys, "--data", "--yes")

    assert notes.read_text(encoding="utf-8") == "was here before BURNRATE\n"
    assert not (work / "run").exists()
    assert not (work / ".burnrate-auth").exists()
    assert not database.exists()
    assert code == 0 and payload["ok"] is True
    assert _paths(payload["data"]["left"]) == {work / "logs"}


def test_t6b2_a_database_left_in_the_data_root_is_named_not_removed(
    sandbox, monkeypatch, capsys
):
    database = sandbox.work / "spend.db"
    _make_database(database)
    other = sandbox.data_root / "spend.db"
    _make_database(other)
    monkeypatch.setenv("SPEND_DATABASE_PATH", str(database))

    code, payload = _wipe(monkeypatch, capsys, "--data", "--yes")

    assert not database.exists() and other.exists()
    assert code == 0 and payload["ok"] is True
    assert _paths(payload["data"]["left"]) == {other}


def test_t6b3_failed_deletes_are_named_and_the_command_fails(
    sandbox, monkeypatch, capsys
):
    """Case B of the audit repro, on every platform: the database and a log cannot be deleted."""
    root = sandbox.data_root
    database = root / "spend.db"
    _make_database(database)
    _fill_data_root(root)
    log = root / "logs" / "dashboard.log"
    _refuse_to_delete(monkeypatch, "spend.db", "dashboard.log")

    code, payload = _wipe(monkeypatch, capsys, "--data", "--yes")

    assert code == 1 and payload["ok"] is False
    assert database.exists() and log.exists()
    assert _paths(payload["data"]["notRemoved"]) == {database, log}
    assert all(entry["reason"] for entry in payload["data"]["notRemoved"])
    assert {root / ".env", root / "backups"} <= _paths(payload["data"]["removed"])
    assert not (root / ".env").exists() and not (root / "backups").exists()
    assert (
        "stop" in payload["data"]["message"].lower()
        and "BURNRATE" in payload["data"]["message"]
    )


@pytest.mark.skipif(
    os.name != "nt",
    reason="Only Windows refuses to delete a file that another handle has open",
)
def test_t6b3_open_database_and_log_are_reported_as_in_use_on_windows(
    sandbox, monkeypatch, capsys
):
    """Case B exactly as the audit ran it: a second connection and an open log handle."""
    root = sandbox.data_root
    database = root / "spend.db"
    _make_database(database)
    log = _write(root / "logs" / "dashboard.log", "log line\n")
    _write(root / "backups" / "old.db", "backup\n")
    holder = sqlite3.connect(database)
    try:
        holder.execute("BEGIN")
        holder.execute("SELECT count(*) FROM t").fetchone()
        with open(log, "a", encoding="utf-8"):
            code, payload = _wipe(monkeypatch, capsys, "--data", "--yes")
            still_there = database.exists() and log.exists()
    finally:
        holder.close()

    assert code == 1 and payload["ok"] is False
    assert still_there
    reasons = {
        Path(entry["path"]): entry["reason"] for entry in payload["data"]["notRemoved"]
    }
    assert reasons[database] == "in use by another process"
    assert reasons[log] == "in use by another process"
    assert not (root / "backups").exists()
    assert "stop" in payload["data"]["message"].lower()


def test_default_layout_with_nothing_held_open_removes_everything(
    sandbox, monkeypatch, capsys
):
    # No SPEND_DATABASE_PATH: the database sits in the data root.
    root = sandbox.data_root
    database = root / "spend.db"
    _make_database(database)
    _write(Path(f"{database}-wal"), "wal")
    _write(Path(f"{database}-shm"), "shm")
    _fill_data_root(root)
    _write(sandbox.webview_cache / "pid-123" / "state.dat", "wv2")

    code, payload = _wipe(monkeypatch, capsys, "--data", "--yes")

    assert code == 0
    assert payload["ok"] is True
    assert list(root.iterdir()) == []
    assert not sandbox.webview_cache.exists()
    assert payload["data"]["notRemoved"] == [] and payload["data"]["left"] == []
    assert payload["data"]["running"] is False and "message" not in payload["data"]
    assert len(payload["data"]["removed"]) == 12


@pytest.mark.parametrize("database_folder", ["approot", "work"])
def test_t6b3_nothing_is_removed_while_the_service_runs(
    sandbox, monkeypatch, capsys, database_folder
):
    """A running service keeps the database open. The wipe says so before it deletes anything."""
    database = sandbox.root / database_folder / "spend.db"
    _make_database(database)
    _fill_data_root(sandbox.data_root)
    monkeypatch.setenv("SPEND_DATABASE_PATH", str(database))
    # The service's data root is the database's folder when the desktop started it.
    lock = _hold_service_lock(monkeypatch, database.parent)
    try:
        code, payload = _wipe(monkeypatch, capsys, "--data", "--yes")
    finally:
        service.release_mutex(lock)

    assert code == 1 and payload["ok"] is False
    assert payload["data"]["running"] is True and payload["data"]["removed"] == []
    assert (
        "stop" in payload["data"]["message"].lower()
        and "BURNRATE" in payload["data"]["message"]
    )
    assert database.exists()
    assert (sandbox.data_root / ".env").exists() and (
        sandbox.data_root / "logs" / "dashboard.log"
    ).exists()

    code, payload = _wipe(monkeypatch, capsys, "--data", "--yes")

    assert code == 0 and payload["ok"] is True
    assert not database.exists() and not (sandbox.data_root / "logs").exists()


def test_a_linked_folder_in_the_data_root_is_not_followed(sandbox, monkeypatch, capsys):
    from tests_spend.conftest import make_junction

    elsewhere = sandbox.root / "elsewhere"
    keep = _write(elsewhere / "keep.txt", "stays\n")
    link = sandbox.data_root / "logs"
    make_junction(elsewhere, link)
    _write(sandbox.data_root / ".env", "BURNRATE_ENABLE_ZAI_QUOTA=1\n")

    code, payload = _wipe(monkeypatch, capsys, "--data", "--yes")

    assert keep.read_text(encoding="utf-8") == "stays\n"
    assert not (sandbox.data_root / ".env").exists()
    assert code == 0 and payload["ok"] is True
    assert _paths(payload["data"]["left"]) == {link}


class _SpyVault:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def available(self) -> bool:
        return True

    def get(self, ref: str) -> str | None:
        return self.values.get(ref)

    def put(self, secret: str, ref: str | None = None) -> str:
        key = ref or f"burnrate-{uuid4().hex}"
        self.values[key] = secret
        return key

    def delete(self, ref: str) -> None:
        self.values.pop(ref, None)


def test_credentials_only_wipe_behaves_as_before(sandbox, monkeypatch, capsys):
    """Both uninstallers run ``wipe --credentials --yes``: same output, same exit code, no files touched."""
    root = sandbox.data_root
    database = root / "spend.db"
    initialize(database)
    _fill_data_root(root)
    vault = _SpyVault()
    vault.put("sk-provider-secret", "burnrate-provider-1")
    with connect(database) as connection:
        connection.execute(
            "INSERT OR REPLACE INTO app_meta(key, value) VALUES('connections.v2', ?)",
            (
                json.dumps(
                    {
                        "version": 2,
                        "profiles": {
                            "openai_admin": {
                                "default": {"credentialRef": "burnrate-provider-1"}
                            }
                        },
                        "cleanup": [],
                    }
                ),
            ),
        )

    def listing() -> list[str]:
        return sorted(
            str(path.relative_to(root))
            for path in root.rglob("*")
            if not path.name.endswith(("-wal", "-shm"))
        )

    before = listing()
    monkeypatch.setattr("spend_app.connection_secrets.get_vault", lambda _path: vault)
    monkeypatch.setattr(
        "spend_app.connection_secrets._enumerate_windows_service_refs", lambda _name: []
    )
    monkeypatch.setattr(
        service,
        "is_running",
        lambda *_args: pytest.fail("--credentials alone must not look for the service"),
    )

    code, payload = _wipe(monkeypatch, capsys, "--credentials", "--yes")

    assert code == 0
    assert payload == {"ok": True, "credentials": {"ok": True, "removed": 1}}
    assert vault.values == {}
    assert listing() == before


@pytest.mark.parametrize("flags", [("--data",), ("--yes",), ("--credentials",)])
def test_wipe_still_needs_yes_and_a_target(sandbox, monkeypatch, capsys, flags):
    _fill_data_root(sandbox.data_root)
    monkeypatch.setattr(sys, "argv", ["burnrate", "wipe", *flags])

    assert cli.main() == 2
    assert capsys.readouterr().out == ""
    assert (sandbox.data_root / "logs" / "dashboard.log").exists()


def test_a_target_that_cannot_be_removed_is_named_once(sandbox, monkeypatch, capsys):
    """A file where BURNRATE keeps a folder fails more than one step of the removal."""
    stray = _write(sandbox.data_root / "logs", "a file, not a folder\n")

    code, payload = _wipe(monkeypatch, capsys, "--data", "--yes")

    assert code == 1 and payload["ok"] is False
    assert [Path(entry["path"]) for entry in payload["data"]["notRemoved"]] == [stray]
    assert stray.exists()


def test_the_wipe_removes_what_burnrate_protects_as_its_own():
    """The private files and folders BURNRATE locks down are the ones the wipe removes."""
    from spend_app import local_access, wipe

    assert set(wipe.DATA_FOLDERS) == set(local_access._PRIVATE_SUBDIRS)
    assert set(wipe.DATA_FILES) == set(local_access._PRIVATE_FILES)


def test_the_service_lock_is_seen_only_while_it_is_held(sandbox, monkeypatch):
    assert service.is_running(sandbox.work) is False
    lock = _hold_service_lock(monkeypatch, sandbox.work)
    try:
        assert service.is_running(sandbox.work) is True
        assert service.is_running(sandbox.data_root) is False
        monkeypatch.setenv("BURNRATE_DATA_ROOT", str(sandbox.work))
        assert service.is_running() is True
    finally:
        service.release_mutex(lock)
    assert service.is_running(sandbox.work) is False


def test_the_suite_cannot_wipe_outside_pytests_temp_tree(tmp_path):
    """conftest wraps the wipe so a test that forgets to redirect the data root deletes nothing."""
    from spend_app import wipe

    outside = Path(tmp_path.anchor) / "burnrate-wipe-guard" / "never-created"
    with pytest.raises(RuntimeError, match="outside pytest's temp tree"):
        wipe.wipe_data(
            outside / "spend.db",
            data_root=outside,
            temp_dir=outside,
            is_running=lambda _root: False,
        )
    with pytest.raises(RuntimeError, match="outside pytest's temp tree"):
        wipe.wipe_data(
            tmp_path / "spend.db",
            data_root=tmp_path,
            temp_dir=outside,
            is_running=lambda _root: False,
        )
