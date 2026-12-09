"""E2 (audit finding T2-1): a deleted computer's data must not survive in the backups BURNRATE makes.

Deleting a revoked computer's data used to scrub only the live database. Every copy
BURNRATE had made on its own still held the rows, and corruption recovery restored
the newest of them, which brought the deleted usage back without its deletion marker.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from spend_app import cli, db
from spend_app.auth_model import Principal
from spend_app.cloud.app import create_cloud_app
from spend_app.cloud.auth_store import CloudAuthStore
from tests_spend.memory_email_sender import MemoryEmailSender
from spend_app.cloud.tenant import TenantManager
from spend_app.config import ROOT, Settings
from spend_app.db import (
    UsageEvent,
    backup_database,
    connect,
    initialize,
    maybe_create_verified_backup,
    remove_database_backups,
    upsert_usage_event,
)
from spend_app.machine_data import delete_machine_data
from spend_app.sync import register_machine, revoke_machine

LOCAL_CLI = Principal("system", "local-cli")
# When the seeded backups were taken: far enough back that any run's clock is later.
EARLIER = datetime(2020, 1, 1, 9, 0, tzinfo=UTC)
DELETED_PROJECT = "SENTINEL_PROJECT_OF_THE_DELETED_COMPUTER"
CLOUD_HEADERS = {"X-BURNRATE-Request": "1", "Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def _default_backup_retention(monkeypatch):
    monkeypatch.delenv("BURNRATE_BACKUP_RETENTION_COUNT", raising=False)


def _event(raw_id: str, project: str = "northwind") -> UsageEvent:
    return UsageEvent(
        source="claude_local",
        tool_key="claude-code",
        model_key="anthropic:claude-sonnet-4-6",
        occurred_at="2026-12-01T10:00:00Z",
        session_id=raw_id,
        project=project,
        input_tokens=1000,
        cached_input_tokens=0,
        cache_write_tokens=0,
        cache_write_1h_tokens=0,
        output_tokens=500,
        reasoning_tokens=None,
        cost_usd=None,
        computed_cost_usd=1.25,
        raw_id=raw_id,
        ingested_at="2026-12-01T10:00:01Z",
    )


def _hub_with_revoked_computer(tmp_path: Path) -> tuple[Path, str, str]:
    """A hub database holding one usage row each for a revoked computer and one that stays."""
    db_path = tmp_path / "data" / "spend.db"
    initialize(db_path)
    gone = register_machine(db_path, name="Stolen laptop", os_name="Windows 11")[
        "machine"
    ]["id"]
    kept = register_machine(db_path, name="Office desktop", os_name="macOS")["machine"][
        "id"
    ]
    with connect(db_path) as conn:
        upsert_usage_event(conn, _event(f"m:{gone}:evt-1", project=DELETED_PROJECT))
        upsert_usage_event(conn, _event(f"m:{kept}:evt-1"))
    revoke_machine(db_path, machine_id=gone)
    return db_path, gone, kept


def _rows_for(path: Path, machine_id: str) -> int:
    with closing(
        sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    ) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM usage_events WHERE raw_id GLOB ?",
            (f"m:{machine_id}:*",),
        ).fetchone()[0]


def _machine_record(path: Path, machine_id: str) -> dict:
    with closing(
        sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    ) as conn:
        state = json.loads(
            conn.execute(
                "SELECT value FROM app_meta WHERE key='machines.v1'"
            ).fetchone()[0]
        )
    return state["machines"][machine_id]


def _database_copies(backups: Path) -> list[Path]:
    """Every database file anywhere under the backups folder."""
    return sorted(backups.rglob("*.db"))


def _set_mtime(path: Path, when: datetime) -> None:
    os.utime(path, (when.timestamp(), when.timestamp()))


def _corrupt_live_database(db_path: Path) -> None:
    """Overwrite everything after the first page, then forget the process-wide caches like a restart does."""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for side in ("-wal", "-shm"):
        Path(f"{db_path}{side}").unlink(missing_ok=True)
    size = db_path.stat().st_size
    with open(db_path, "r+b") as handle:
        handle.seek(4096)
        handle.write(b"\xde\xad\xbe\xef" * ((size - 4096) // 4))
    db._clear_database_caches(db_path)


def test_delete_leaves_no_backup_holding_the_deleted_computer(tmp_path):
    db_path, gone, kept = _hub_with_revoked_computer(tmp_path)
    backups = db_path.parent / "backups"
    daily = maybe_create_verified_backup(db_path, interval_seconds=0, now=EARLIER)
    assert daily is not None and _rows_for(daily, gone) == 1
    assert DELETED_PROJECT.encode() in daily.read_bytes()
    # The copies BURNRATE takes on its own before an update and before one-off repairs.
    for name in (
        "pre-wheel-update-20261201T090000000000Z.db",
        "pre-cursor-removal-20261201T090000.db",
        "pre-grok-dedupe-20261201T090000.db",
        "pre-muse-rollup-cleanup-20261201T090000.db",
        "pre-subscription-terms-20261201T090000-0123456789abcdef.db",
    ):
        backup_database(db_path, backups / name)
    window_preferences = (
        backups / "native-window.pre-wheel-update-20261201T090000000000Z.json"
    )
    window_preferences.write_text("{}", encoding="utf-8")

    result = delete_machine_data(db_path, gone, actor=LOCAL_CLI)

    assert _rows_for(db_path, gone) == 0
    copies = _database_copies(backups)
    assert [copy.name for copy in copies if _rows_for(copy, gone)] == []
    leftovers = [
        path.name
        for path in backups.rglob("*")
        if path.is_file() and DELETED_PROJECT.encode() in path.read_bytes()
    ]
    assert leftovers == []
    fresh = backups / result["freshBackup"]
    assert copies == [fresh]
    assert fresh.name.startswith("auto-verified-") and fresh != daily
    with closing(
        sqlite3.connect(fresh.resolve().as_uri() + "?mode=ro", uri=True)
    ) as conn:
        assert conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
    assert _rows_for(fresh, kept) == 1
    assert _machine_record(fresh, gone)["data_deleted_at"]
    assert (
        result["backup"],
        result["backupsRemoved"],
        result["backupsNotRemoved"],
    ) == (None, 6, [])
    # Window preferences hold no usage, so the delete leaves them alone.
    assert window_preferences.is_file()


def test_restore_after_delete_keeps_the_computer_deleted(tmp_path):
    db_path, gone, kept = _hub_with_revoked_computer(tmp_path)
    assert (
        maybe_create_verified_backup(db_path, interval_seconds=0, now=EARLIER)
        is not None
    )
    result = delete_machine_data(db_path, gone, actor=LOCAL_CLI)

    _corrupt_live_database(db_path)
    initialize(db_path)

    assert _rows_for(db_path, gone) == 0
    assert _rows_for(db_path, kept) == 1
    record = _machine_record(db_path, gone)
    assert record["revoked"] is True
    assert record["data_deleted_at"]
    with connect(db_path) as conn:
        receipt = json.loads(
            conn.execute(
                "SELECT value FROM app_meta WHERE key='db_recovery.last'"
            ).fetchone()[0]
        )
    assert receipt["action"] == "restored_backup"
    assert receipt["restoredFrom"] == result["freshBackup"]


def test_keep_backup_leaves_the_one_explicit_copy(tmp_path):
    db_path, gone, kept = _hub_with_revoked_computer(tmp_path)
    backups = db_path.parent / "backups"
    daily = maybe_create_verified_backup(db_path, interval_seconds=0, now=EARLIER)
    assert daily is not None

    result = delete_machine_data(db_path, gone, actor=LOCAL_CLI, create_backup=True)

    explicit = backups / result["backup"] / "spend.db"
    assert result["backup"].startswith("before-machine-data-delete-")
    assert _rows_for(explicit, gone) == 1
    assert [copy for copy in _database_copies(backups) if _rows_for(copy, gone)] == [
        explicit
    ]
    assert not daily.exists()
    assert (backups / result["freshBackup"]).is_file()

    # The explicit copy sits in its own folder, which an automatic restore never reads.
    _corrupt_live_database(db_path)
    initialize(db_path)
    assert _rows_for(db_path, gone) == 0
    assert _rows_for(db_path, kept) == 1
    assert _machine_record(db_path, gone)["data_deleted_at"]


@pytest.mark.parametrize("keep_backup", [False, True])
def test_earlier_explicit_copy_goes_unless_this_delete_keeps_one(tmp_path, keep_backup):
    """A copy kept for another computer's delete holds this computer's rows too."""
    db_path, gone, _kept = _hub_with_revoked_computer(tmp_path)
    backups = db_path.parent / "backups"
    earlier = backups / "before-machine-data-delete-earlier" / "spend.db"
    backup_database(db_path, earlier)
    _set_mtime(earlier.parent, EARLIER)
    # A full set of newer automatic backups: retention must not count the kept copy against them.
    for day in range(1, 6):
        newer = backups / f"pre-wheel-update-2020010{day + 1}T090000000000Z.db"
        backup_database(db_path, newer)
        _set_mtime(newer, EARLIER + timedelta(days=day))

    result = delete_machine_data(
        db_path, gone, actor=LOCAL_CLI, create_backup=keep_backup
    )

    assert earlier.exists() is keep_backup
    holding = {
        copy.parent.name for copy in _database_copies(backups) if _rows_for(copy, gone)
    }
    assert holding == (
        {"before-machine-data-delete-earlier", result["backup"]}
        if keep_backup
        else set()
    )
    assert result["backupsRemoved"] == (5 if keep_backup else 6)


def test_delete_with_no_backups_creates_none(tmp_path):
    db_path, gone, _kept = _hub_with_revoked_computer(tmp_path)

    result = delete_machine_data(db_path, gone, actor=LOCAL_CLI)

    assert not (db_path.parent / "backups").exists()
    assert (
        result["backupsRemoved"],
        result["backupsNotRemoved"],
        result["freshBackup"],
    ) == (0, [], None)


def test_own_copies_and_quarantine_stay_and_a_newer_backup_outranks_them(tmp_path):
    db_path, gone, _kept = _hub_with_revoked_computer(tmp_path)
    backups = db_path.parent / "backups"
    own_file = backups / "custom-export.db"
    backup_database(db_path, own_file)
    _set_mtime(own_file, EARLIER)
    own_folder_copy = backups / "my-manual-snapshot" / "spend.db"
    backup_database(db_path, own_folder_copy)
    quarantined = backups / "corrupt-20261201T090000Z" / "spend.db"
    quarantined.parent.mkdir()
    quarantined.write_bytes(b"a quarantined file that no longer opens")

    result = delete_machine_data(db_path, gone, actor=LOCAL_CLI)

    assert own_file.is_file() and own_folder_copy.is_file() and quarantined.is_file()
    assert result["backupsRemoved"] == 0
    # Recovery restores the newest verified .db in the folder whatever its name, so a
    # copy the owner made must be outranked by one taken after the delete.
    fresh = backups / result["freshBackup"]
    assert db._find_verified_backup_candidate(backups) == fresh
    assert _rows_for(fresh, gone) == 0


def test_daily_backup_in_flight_during_a_delete_is_discarded(tmp_path, monkeypatch):
    """A backup that started copying before the delete committed must not land after the clean-up."""
    db_path, gone, kept = _hub_with_revoked_computer(tmp_path)
    backups = db_path.parent / "backups"
    assert (
        maybe_create_verified_backup(db_path, interval_seconds=0, now=EARLIER)
        is not None
    )
    real_backup = db.backup_database
    deletes: list[dict] = []

    def backup_overtaken_by_a_delete(src: Path, dst: Path) -> Path:
        # Only the first copy is overtaken: it is read before the delete commits and
        # reaches the backups folder after the delete has cleaned it.
        monkeypatch.setattr(db, "backup_database", real_backup)
        in_flight = tmp_path / "in-flight.db"
        real_backup(src, in_flight)
        deletes.append(delete_machine_data(db_path, gone, actor=LOCAL_CLI))
        in_flight.replace(dst)
        return Path(dst)

    monkeypatch.setattr(db, "backup_database", backup_overtaken_by_a_delete)

    assert maybe_create_verified_backup(db_path, interval_seconds=0) is None

    copies = _database_copies(backups)
    assert [copy.name for copy in copies if _rows_for(copy, gone)] == []
    assert [copy.name for copy in copies] == [deletes[0]["freshBackup"]]
    assert _rows_for(copies[0], kept) == 1


def test_backup_taken_after_the_delete_is_kept(tmp_path):
    """The in-flight check must not throw away ordinary daily backups once a delete is on record."""
    db_path, gone, _kept = _hub_with_revoked_computer(tmp_path)
    delete_machine_data(db_path, gone, actor=LOCAL_CLI)

    later = maybe_create_verified_backup(db_path, interval_seconds=0)

    assert later is not None and later.is_file()
    assert _rows_for(later, gone) == 0


def test_backup_that_cannot_be_removed_is_reported_and_outranked(
    tmp_path, monkeypatch, capsys
):
    db_path, gone, _kept = _hub_with_revoked_computer(tmp_path)
    backups = db_path.parent / "backups"
    daily = maybe_create_verified_backup(db_path, interval_seconds=0, now=EARLIER)
    assert daily is not None
    real_unlink = Path.unlink

    def unlink_with_one_file_in_use(self: Path, *args, **kwargs):
        if self == daily:
            raise PermissionError("the file is in use")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink_with_one_file_in_use)
    monkeypatch.setattr(db.time, "sleep", lambda _seconds: None)
    monkeypatch.setenv("SPEND_DATABASE_PATH", str(db_path))
    monkeypatch.setenv("BURNRATE_CENTRAL_SERVER", "1")
    monkeypatch.setattr(
        sys,
        "argv",
        ["burnrate", "machines", "delete-data", "--id", gone, "--confirm", gone],
    )

    assert cli.main() == 0

    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["backupsNotRemoved"] == [daily.name]
    assert result["backupsRemoved"] == 0
    assert daily.name in captured.err and "could not be removed" in captured.err
    # The copy that is left must not be the one an automatic restore picks.
    assert (
        db._find_verified_backup_candidate(backups) == backups / result["freshBackup"]
    )


def test_cli_delete_reports_the_backups_it_replaced(tmp_path, monkeypatch, capsys):
    db_path, gone, _kept = _hub_with_revoked_computer(tmp_path)
    assert (
        maybe_create_verified_backup(db_path, interval_seconds=0, now=EARLIER)
        is not None
    )
    monkeypatch.setenv("SPEND_DATABASE_PATH", str(db_path))
    monkeypatch.setenv("BURNRATE_CENTRAL_SERVER", "1")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "burnrate",
            "machines",
            "delete-data",
            "--id",
            gone,
            "--confirm",
            gone,
            "--keep-backup",
        ],
    )

    assert cli.main() == 0

    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert captured.err == ""
    assert (result["backupsRemoved"], result["backupsNotRemoved"]) == (1, [])
    assert result["backup"].startswith("before-machine-data-delete-")
    assert result["freshBackup"].startswith("auto-verified-")


def test_remove_database_backups_takes_sidecars_and_spares_everything_else(tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    # The -shm file below has outlived its database; it is removed all the same.
    removable = [
        backups / "auto-verified-20261201T090000Z-0123abcd.db",
        backups / "auto-verified-20261201T090000Z-0123abcd.db-wal",
        backups / "auto-verified-20261130T090000Z-89abcdef.db-shm",
        backups / "pre-wheel-update-20261201T090000000000Z.db",
    ]
    for path in removable:
        path.write_bytes(b"copy")
    kept_copy = backups / "before-machine-data-delete-a1b2c3" / "spend.db"
    kept_copy.parent.mkdir()
    kept_copy.write_bytes(b"copy")
    spared = [
        backups / "custom-export.db",
        backups / "native-window.pre-wheel-update-20261201T090000000000Z.json",
        backups / "corrupt-20261201T090000Z" / "spend.db",
    ]
    for path in spared:
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"not ours to remove")

    assert remove_database_backups(backups, keep_pre_delete_copies=True) == (2, [])
    assert not any(path.exists() for path in removable)
    assert kept_copy.is_file()

    assert remove_database_backups(backups) == (1, [])
    assert not kept_copy.parent.exists()
    assert all(path.is_file() for path in spared)
    assert remove_database_backups(tmp_path / "no-such-folder") == (0, [])


def test_remove_database_backups_reports_a_folder_it_cannot_read(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "auto-verified-20200101T090000Z-0123abcd.db").write_bytes(b"copy")

    def unreadable(_self: Path):
        raise PermissionError("access is denied")

    monkeypatch.setattr(Path, "iterdir", unreadable)

    assert remove_database_backups(backups) == (0, ["backups"])


def _make_cloud(tmp_path: Path):
    cloud_root = tmp_path / "cloud"
    max_db_bytes = 250 * 1024 * 1024
    store = CloudAuthStore(
        cloud_root / "auth.db", default_max_devices=5, default_max_db_bytes=max_db_bytes
    )
    tenants = TenantManager(cloud_root, default_max_db_bytes=max_db_bytes)
    mailer = MemoryEmailSender()
    settings = Settings(
        database_path=tmp_path / "unused.db",
        pricing_path=ROOT / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40000,
    )
    app = create_cloud_app(
        settings=settings,
        data_root=cloud_root,
        auth_store=store,
        tenant_manager=tenants,
        email_sender=mailer,
        now=datetime(2026, 11, 28, 12, 0, tzinfo=UTC),
        enable_purge_loop=False,
    )
    return TestClient(app), mailer, cloud_root


def _cloud_account_with_revoked_laptop(
    tmp_path: Path,
) -> tuple[TestClient, dict, Path, str]:
    """A cloud account whose second computer pushed one usage row and was then revoked."""
    client, mailer, cloud_root = _make_cloud(tmp_path)
    email = "owner@example.test"
    assert (
        client.post(
            "/api/cloud/register",
            json={"email": email, "password": "a-long-synthetic-password-1"},
            headers=CLOUD_HEADERS,
        ).status_code
        == 202
    )
    code = re.search(
        r"\b(\d{6})\b", mailer.last(to=email, tag="register_verify").text
    ).group(1)
    owner = client.post(
        "/api/cloud/register/verify",
        json={
            "email": email,
            "code": code,
            "computerName": "Desktop",
            "os": "Windows",
            "deviceId": "desktop-0001",
        },
        headers=CLOUD_HEADERS,
    ).json()
    owner_headers = {
        **CLOUD_HEADERS,
        "Authorization": f"Bearer {owner['sessionToken']}",
    }
    pair_code = client.post(
        "/api/cloud/pairing-code", json={}, headers=owner_headers
    ).json()["code"]
    laptop = client.post(
        "/api/cloud/pair",
        json={
            "code": pair_code,
            "computerName": "Laptop",
            "os": "macOS",
            "deviceId": "laptop-0002",
        },
        headers=CLOUD_HEADERS,
    ).json()
    laptop_id = laptop["machine"]["id"]
    pushed = client.post(
        "/api/sync/push",
        json={
            "machine": {"name": "Laptop", "os": "macOS"},
            "usageEvents": [
                {
                    "raw_id": "evt-laptop-1",
                    "source": "claude_code",
                    "tool_key": "claude_code",
                    "model_key": "claude-sonnet-4-20250514",
                    "occurred_at": "2026-11-28T11:30:00Z",
                    "input_tokens": 1000,
                    "output_tokens": 250,
                    "cost_usd": 0.015,
                }
            ],
        },
        headers={**CLOUD_HEADERS, "Authorization": f"Bearer {laptop['machineToken']}"},
    )
    assert pushed.status_code == 200 and pushed.json()["eventsWritten"] == 1
    revoked = client.post(
        "/api/machines",
        json={"action": "revoke", "machineId": laptop_id},
        headers=owner_headers,
    )
    assert revoked.status_code == 200, revoked.text
    tenant_db = cloud_root / "users" / owner["user"]["id"] / "spend.db"
    assert _rows_for(tenant_db, laptop_id) == 1
    return client, owner_headers, tenant_db, laptop_id


def test_cloud_delete_replaces_the_copies_beside_a_tenant_database(tmp_path):
    """Tenant databases use the same folder for one-off repair copies, so the same rule applies."""
    client, owner_headers, tenant_db, laptop_id = _cloud_account_with_revoked_laptop(
        tmp_path
    )
    backups = tenant_db.parent / "backups"
    repair_copy = backups / "pre-grok-dedupe-20261128T113000.db"
    backup_database(tenant_db, repair_copy)

    response = client.post(
        f"/api/machines/{laptop_id}/data/delete",
        params={"confirm": laptop_id},
        headers=owner_headers,
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert _rows_for(tenant_db, laptop_id) == 0
    assert not repair_copy.exists()
    copies = _database_copies(backups)
    assert [copy.name for copy in copies] == [result["freshBackup"]]
    assert _rows_for(copies[0], laptop_id) == 0
    assert (result["backupsRemoved"], result["backupsNotRemoved"]) == (1, [])


def test_cloud_delete_adds_no_backup_to_a_tenant_that_has_none(tmp_path):
    """Nothing backs a tenant database up on a schedule, and a delete does not start doing so."""
    client, owner_headers, tenant_db, laptop_id = _cloud_account_with_revoked_laptop(
        tmp_path
    )
    assert not (tenant_db.parent / "backups").exists()

    response = client.post(
        f"/api/machines/{laptop_id}/data/delete",
        params={"confirm": laptop_id},
        headers=owner_headers,
    )

    assert response.status_code == 200, response.text
    assert response.json()["freshBackup"] is None
    assert _rows_for(tenant_db, laptop_id) == 0
    assert not (tenant_db.parent / "backups").exists()
