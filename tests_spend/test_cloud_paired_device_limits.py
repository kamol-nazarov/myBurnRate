"""Cloud mode: a paired (device-bound) session cannot revoke or wipe another computer.

Regression tests for audit finding T5c-4, converted from its reproduction script. Everything
runs against a throwaway cloud app under ``tmp_path`` with a fixed clock and an in-memory
email sender.
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from spend_app.cloud.app import create_cloud_app
from spend_app.cloud.auth_store import CloudAuthStore
from tests_spend.memory_email_sender import MemoryEmailSender
from spend_app.cloud.tenant import TenantManager
from spend_app.config import ROOT, Settings

HEADERS = {"X-BURNRATE-Request": "1", "Content-Type": "application/json"}
EMAIL = "owner@example.com"
PASSWORD = "original-password-123"
EVENT_TOKENS = 1000 + 250
PASSWORD_REQUIRED = (
    "Sign in with your account password to perform this sensitive account action."
)


def _make_cloud(tmp_path: Path) -> tuple[TestClient, MemoryEmailSender, Path]:
    cloud_root = tmp_path / "cloud"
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
        auth_store=CloudAuthStore(cloud_root / "auth.db"),
        tenant_manager=TenantManager(cloud_root),
        email_sender=mailer,
        now=datetime(2026, 11, 28, 12, 0, tzinfo=UTC),
        enable_purge_loop=False,
    )
    return TestClient(app), mailer, cloud_root


def _bearer(token: str) -> dict[str, str]:
    return {**HEADERS, "Authorization": f"Bearer {token}"}


def _register_owner(client: TestClient, mailer: MemoryEmailSender) -> dict:
    """Sign up with the password on the Desktop: a password-authenticated session."""
    started = client.post(
        "/api/cloud/register",
        json={"email": EMAIL, "password": PASSWORD},
        headers=HEADERS,
    )
    assert started.status_code == 202, started.text
    sent = mailer.last(to=EMAIL, tag="register_verify")
    assert sent is not None
    code = re.search(r"\b(\d{6})\b", sent.text)
    assert code is not None
    verified = client.post(
        "/api/cloud/register/verify",
        json={
            "email": EMAIL,
            "code": code.group(1),
            "computerName": "Desktop",
            "os": "Windows",
            "deviceId": "owner-pc-00001",
        },
        headers=HEADERS,
    )
    assert verified.status_code == 200, verified.text
    return verified.json()


def _pair(client: TestClient, owner: dict, name: str, device_id: str) -> dict:
    """Add a computer with a pairing code: a session that never saw the password."""
    issued = client.post(
        "/api/cloud/pairing-code", json={}, headers=_bearer(owner["sessionToken"])
    )
    assert issued.status_code == 200, issued.text
    paired = client.post(
        "/api/cloud/pair",
        json={
            "code": issued.json()["code"],
            "computerName": name,
            "os": "macOS",
            "deviceId": device_id,
        },
        headers=HEADERS,
    )
    assert paired.status_code == 200, paired.text
    data = paired.json()
    me = client.get("/api/cloud/me", headers=_bearer(data["sessionToken"]))
    assert me.status_code == 200 and me.json()["passwordAuthenticated"] is False
    return data


def _push(client: TestClient, machine_token: str, prefix: str, count: int):
    events = [
        {
            "raw_id": f"{prefix}-{i}",
            "source": "claude_code",
            "tool_key": "claude_code",
            "model_key": "claude-sonnet-4-20250514",
            "occurred_at": "2026-11-28T11:30:00Z",
            "input_tokens": 1000,
            "output_tokens": 250,
            "cost_usd": 0.015,
        }
        for i in range(count)
    ]
    return client.post(
        "/api/sync/push",
        json={"machine": {"name": "PC", "os": "Windows"}, "usageEvents": events},
        headers=_bearer(machine_token),
    )


def _revoke(client: TestClient, token: str, machine_id: str, key: str = "machineId"):
    body = {"action": "revoke", key: machine_id}
    return client.post("/api/machines", json=body, headers=_bearer(token))


def _wipe(client: TestClient, token: str, machine_id: str, query: str = ""):
    path = f"/api/machines/{machine_id}/data/delete{query}"
    return client.post(path, headers=_bearer(token))


def _me_status(client: TestClient, session_token: str) -> int:
    return client.get("/api/cloud/me", headers=_bearer(session_token)).status_code


def _tokens(client: TestClient, session_token: str, machine_id: str) -> int:
    resp = client.get(
        f"/api/spend/usage?period=all&machine={machine_id}",
        headers=_bearer(session_token),
    )
    assert resp.status_code == 200, resp.text
    return int(resp.json()["total"]["tokens"])


def _active_machine_ids(client: TestClient, session_token: str) -> set[str]:
    resp = client.get("/api/machines", headers=_bearer(session_token))
    assert resp.status_code == 200, resp.text
    return {m["id"] for m in resp.json()["machines"]}


def _synced_rows(db_path: Path, machine_id: str) -> int:
    pattern = f"m:{machine_id}:*"
    total = 0
    with closing(sqlite3.connect(db_path)) as conn:
        for table in ("usage_events", "unpriced_usage_events"):
            query = f"SELECT COUNT(*) FROM {table} WHERE raw_id GLOB ?"
            total += int(conn.execute(query, (pattern,)).fetchone()[0])
    return total


def _assert_password_required(resp) -> None:
    assert resp.status_code == 403, resp.text
    error = resp.json()["error"]
    assert error["code"] == "AUTH-107"
    assert error["detail"] == PASSWORD_REQUIRED


def test_paired_session_cannot_revoke_or_wipe_another_computer(tmp_path: Path) -> None:
    client, mailer, _ = _make_cloud(tmp_path)
    desktop = _register_owner(client, mailer)
    laptop = _pair(client, desktop, "Laptop", "owner-pc-00002")
    desk_id = desktop["machine"]["id"]
    owner, paired = desktop["sessionToken"], laptop["sessionToken"]
    pushed = _push(client, desktop["machineToken"], "evt", 5)
    assert pushed.status_code == 200 and pushed.json()["eventsWritten"] == 5

    # The audit's sequence: revoke the Desktop, then delete its data, as the paired laptop.
    _assert_password_required(_revoke(client, paired, desk_id))
    _assert_password_required(_revoke(client, paired, desk_id, key="id"))
    _assert_password_required(_wipe(client, paired, desk_id))
    _assert_password_required(_wipe(client, paired, desk_id, f"?confirm={desk_id}"))
    # An id the account does not have is refused the same way, so the answer reveals nothing.
    _assert_password_required(_revoke(client, paired, "0123456789abcdef"))

    # The Desktop is still connected, still signed in, still syncing, and keeps its history.
    assert _me_status(client, owner) == 200
    assert desk_id in _active_machine_ids(client, owner)
    assert _tokens(client, owner, desk_id) == 5 * EVENT_TOKENS
    again = _push(client, desktop["machineToken"], "evt-after", 1)
    assert again.status_code == 200 and again.json()["eventsWritten"] == 1
    # The refusals do not sign the paired laptop out either.
    assert _me_status(client, paired) == 200


def test_paired_session_cannot_wipe_a_computer_the_owner_revoked(
    tmp_path: Path,
) -> None:
    client, mailer, cloud_root = _make_cloud(tmp_path)
    desktop = _register_owner(client, mailer)
    laptop = _pair(client, desktop, "Laptop", "owner-pc-00002")
    old_pc = _pair(client, desktop, "Old PC", "owner-pc-00003")
    old_id = old_pc["machine"]["id"]
    owner, paired = desktop["sessionToken"], laptop["sessionToken"]
    assert _push(client, old_pc["machineToken"], "evt", 5).json()["eventsWritten"] == 5
    db_path = cloud_root / "users" / desktop["user"]["id"] / "spend.db"

    assert _revoke(client, owner, old_id).status_code == 200

    # Revoked and correctly confirmed: the only thing missing is the password.
    _assert_password_required(_wipe(client, paired, old_id, f"?confirm={old_id}"))
    assert _synced_rows(db_path, old_id) == 5

    wiped = _wipe(client, owner, old_id, f"?confirm={old_id}")
    assert wiped.status_code == 200, wiped.text
    assert _synced_rows(db_path, old_id) == 0


def test_password_session_must_confirm_the_computer_before_wiping_it(
    tmp_path: Path,
) -> None:
    client, mailer, cloud_root = _make_cloud(tmp_path)
    desktop = _register_owner(client, mailer)
    laptop = _pair(client, desktop, "Laptop", "owner-pc-00002")
    desk_id, laptop_id = desktop["machine"]["id"], laptop["machine"]["id"]
    owner = desktop["sessionToken"]
    assert _push(client, desktop["machineToken"], "dsk", 2).json()["eventsWritten"] == 2
    assert _push(client, laptop["machineToken"], "lap", 5).json()["eventsWritten"] == 5
    tenant_dir = cloud_root / "users" / desktop["user"]["id"]
    live_db = tenant_dir / "spend.db"

    # A password session may still revoke another computer, which also signs it out.
    revoked = _revoke(client, owner, laptop_id)
    assert revoked.status_code == 200, revoked.text
    assert _active_machine_ids(client, owner) == {desk_id}
    assert _me_status(client, laptop["sessionToken"]) == 401

    unconfirmed = ("", "?confirm=", f"?confirm={desk_id}", "?confirm=DELETE")
    for query in (*unconfirmed, "?keep_backup=true"):
        refused = _wipe(client, owner, laptop_id, query)
        assert refused.status_code == 422, (query, refused.text)
    assert _synced_rows(live_db, laptop_id) == 5
    assert not (tenant_dir / "backups").exists()

    wiped = _wipe(client, owner, laptop_id, f"?confirm={laptop_id}")
    assert wiped.status_code == 200, wiped.text
    body = wiped.json()
    assert body["ok"] is True and body["machineId"] == laptop_id
    assert body["recordsRemoved"] >= 5
    assert body["backup"] is None
    assert not (tenant_dir / "backups").exists()
    assert _synced_rows(live_db, laptop_id) == 0
    # The other computer's history is not part of the removal.
    assert _synced_rows(live_db, desk_id) == 2
    assert _tokens(client, owner, desk_id) == 2 * EVENT_TOKENS


def test_password_session_can_keep_a_backup_when_wiping(tmp_path: Path) -> None:
    client, mailer, cloud_root = _make_cloud(tmp_path)
    desktop = _register_owner(client, mailer)
    laptop = _pair(client, desktop, "Laptop", "owner-pc-00002")
    laptop_id = laptop["machine"]["id"]
    owner = desktop["sessionToken"]
    assert _push(client, laptop["machineToken"], "lap", 5).json()["eventsWritten"] == 5
    tenant_dir = cloud_root / "users" / desktop["user"]["id"]
    assert _revoke(client, owner, laptop_id, key="id").status_code == 200

    query = f"?confirm={laptop_id}&keep_backup=true"
    wiped = _wipe(client, owner, laptop_id, query)
    assert wiped.status_code == 200, wiped.text
    backup_name = wiped.json()["backup"]
    assert isinstance(backup_name, str)
    assert backup_name.startswith("before-machine-data-delete-")

    # The copy stays inside this account's own folder and still holds the removed history.
    backup_db = tenant_dir / "backups" / backup_name / "spend.db"
    assert backup_db.is_file()
    assert _synced_rows(backup_db, laptop_id) == 5
    assert _synced_rows(tenant_dir / "spend.db", laptop_id) == 0


@pytest.mark.parametrize("key", ["machineId", "id"])
def test_paired_device_can_still_revoke_itself_with_its_session(
    tmp_path: Path, key: str
) -> None:
    client, mailer, _ = _make_cloud(tmp_path)
    desktop = _register_owner(client, mailer)
    laptop = _pair(client, desktop, "Laptop", "owner-pc-00002")
    desk_id, laptop_id = desktop["machine"]["id"], laptop["machine"]["id"]

    revoked = _revoke(client, laptop["sessionToken"], laptop_id, key=key)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["ok"] is True

    # The laptop is disconnected; the Desktop is not.
    assert _me_status(client, laptop["sessionToken"]) == 401
    assert _push(client, laptop["machineToken"], "late", 1).status_code == 401
    assert _me_status(client, desktop["sessionToken"]) == 200
    assert _active_machine_ids(client, desktop["sessionToken"]) == {desk_id}


@pytest.mark.parametrize("route", ["self_revoke", "machines_action"])
def test_paired_device_can_still_revoke_itself_with_its_machine_token(
    tmp_path: Path, route: str
) -> None:
    client, mailer, _ = _make_cloud(tmp_path)
    desktop = _register_owner(client, mailer)
    laptop = _pair(client, desktop, "Laptop", "owner-pc-00002")
    desk_id, laptop_id = desktop["machine"]["id"], laptop["machine"]["id"]
    machine = laptop["machineToken"]

    # A machine token never could act on another computer, and still cannot.
    assert _revoke(client, machine, desk_id, key="id").status_code == 403
    assert _wipe(client, machine, desk_id, f"?confirm={desk_id}").status_code == 403

    if route == "self_revoke":
        revoked = client.post(
            "/api/machines/self/revoke", json={}, headers=_bearer(machine)
        )
    else:
        revoked = _revoke(client, machine, laptop_id, key="id")
    assert revoked.status_code == 200, revoked.text

    assert _push(client, machine, "late", 1).status_code == 401
    assert _me_status(client, laptop["sessionToken"]) == 401
    assert _active_machine_ids(client, desktop["sessionToken"]) == {desk_id}
