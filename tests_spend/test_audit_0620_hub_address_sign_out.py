"""Regression tests for the 0.6.20 audit findings T7c-1, G7-extra-1 and T7c-2 (ticket D2).

A hub address typed into the app has to survive a later sign-in, signing out has to revoke on
the hub, and a queued sign-out token must never be sent to a server that did not issue it.

Everything runs in-process: a real hub app behind a Starlette TestClient, a fake recording
origin and an in-memory vault. No network, no keyring, no real paths. The other bridge tests
set BURNRATE_HUB_URL; these leave it unset on purpose, the way a public build runs.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from spend_app import aggregate, auth_throttle, sync
from spend_app.api import create_app
from spend_app.cloud.app import create_cloud_app
from spend_app.cloud.auth_store import CloudAuthStore
from tests_spend.memory_email_sender import MemoryEmailSender
from spend_app.cloud.tenant import TenantManager
from spend_app.connection_secrets import (
    clear_spoke_credentials,
    enqueue_pending_revokes,
    flush_pending_revokes,
    read_pending_revokes,
)
from spend_app.db import connect
from spend_app.error_codes import HUB_PROTOCOL_VERSION
from spend_app.native_desktop import NativeClient
from spend_app.setup_wizard import read_setup_state, write_setup_state
from spend_app.wealthfront_window import DesktopBridge
from tests_spend.test_h6_bridge_and_packaging import (
    HUB_HEADERS,
    HUB_URL,
    PASSWORD,
    SETUP_TOKEN,
    _make_settings,
    _MemoryVault,
)

OTHER = "https://cloud.test"  # stands in for the hosted cloud, or any second origin
EMAIL = "owner@example.com"
CLOUD_PASSWORD = "synthetic-cloud-password-1"
NO_ORIGIN_LOG = "no recorded hub"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    auth_throttle.reset()
    sync.clear_hub_proxy_cache()
    sync._HUB_REJECTED_CREDENTIALS.clear()
    sync._HUB_CREDENTIAL_GENERATIONS.clear()
    sync._HUB_TEST_CLIENTS.clear()
    aggregate.reset_memo()
    for var in (
        "BURNRATE_CENTRAL_SERVER",
        "BURNRATE_ACCESS_TOKEN",
        "BURNRATE_SETUP_TOKEN",
        "BURNRATE_HUB_URL",
        "BURNRATE_BUILTIN_HUB_URL",
        "BURNRATE_CLOUD_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sync, "sync_once", lambda *_a, **_k: {"ok": True})
    yield
    sync._HUB_TEST_CLIENTS.clear()
    sync.clear_hub_proxy_cache()
    auth_throttle.reset()


class _OfflineClient:
    """Stands in for httpx.Client while the hub cannot be reached."""

    def __init__(self, *_args, **_kwargs) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> bool:
        return False

    def _refuse(self, *_args, **_kwargs):
        raise httpx.ConnectError("offline")

    get = post = request = stream = _refuse


def _hub_and_spoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A real hub with one owner account, and a spoke on a public build: no env hub, no built-in hub."""
    monkeypatch.setenv("BURNRATE_CENTRAL_SERVER", "1")
    monkeypatch.setenv("BURNRATE_SETUP_TOKEN", SETUP_TOKEN)
    hub_settings = _make_settings(tmp_path / "hub.db")
    hub_client = TestClient(
        create_app(hub_settings, enable_scheduler=False), base_url=HUB_URL
    )
    reg = hub_client.post(
        "/api/account/register",
        headers={**HUB_HEADERS, "X-BURNRATE-Protocol": str(HUB_PROTOCOL_VERSION)},
        json={
            "username": EMAIL,
            "password": PASSWORD,
            "setupToken": SETUP_TOKEN,
            "sessionOnly": True,
        },
    )
    assert reg.status_code == 200, reg.text
    hub_client.cookies.clear()
    monkeypatch.delenv("BURNRATE_CENTRAL_SERVER", raising=False)
    monkeypatch.delenv("BURNRATE_SETUP_TOKEN", raising=False)
    spoke_settings = _make_settings(tmp_path / "spoke.db")
    monkeypatch.setitem(sync._HUB_TEST_CLIENTS, HUB_URL, hub_client)
    return hub_settings, hub_client, spoke_settings


def _recording_origin(origin: str):
    """A server that records what it is sent and answers 401, as a stranger to these tokens would."""
    seen: list[dict] = []
    app = FastAPI()

    @app.get("/api/hub/info")
    def info():
        return {"protocolVersion": HUB_PROTOCOL_VERSION}

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    async def anything(path: str, request: Request):
        body = (await request.body()).decode("utf-8", "replace")
        seen.append(
            {
                "path": "/" + path,
                "auth": request.headers.get("authorization") or "",
                "body": body,
            }
        )
        return JSONResponse({"detail": "not here", "code": "AUTH-101"}, status_code=401)

    return TestClient(app, base_url=origin), seen


def _use_cloud_origin(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    other_client, seen = _recording_origin(OTHER)
    monkeypatch.setitem(sync._HUB_TEST_CLIENTS, OTHER, other_client)
    monkeypatch.setenv("BURNRATE_CLOUD_URL", OTHER)
    return seen


def _bridge(
    tmp_path: Path, settings, vault, *, name: str = "prefs.json"
) -> DesktopBridge:
    return DesktopBridge(
        NativeClient(settings, port=17351), preferences=tmp_path / name, vault=vault
    )


def _spoke(settings) -> dict:
    with connect(settings.database_path) as conn:
        return dict(read_setup_state(conn)["spokeConfig"])


def _wait(bridge: DesktopBridge) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        with bridge._owner_session_lock:
            if bridge._sync_status != "syncing":
                return
        time.sleep(0.01)


def _sign_in_with_typed_address(
    tmp_path: Path, spoke_settings, vault
) -> tuple[DesktopBridge, str, str]:
    bridge = _bridge(tmp_path, spoke_settings, vault)
    res = bridge.sign_in(EMAIL, PASSWORD, "PC", HUB_URL)
    assert res["ok"] is True, res
    _wait(bridge)
    return (
        bridge,
        vault.items[bridge.OWNER_SESSION_VAULT_REF],
        vault.items[bridge.MACHINE_TOKEN_VAULT_REF],
    )


def _forget_hub_address(settings) -> None:
    """Leave the spoke as 0.6.20 left it after a re-sign-in: still paired, but with no stored hubUrl."""
    with connect(settings.database_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        state = read_setup_state(conn)
        spoke = dict(state.get("spokeConfig") or {})
        spoke.pop("hubUrl", None)
        state["spokeConfig"] = spoke
        write_setup_state(conn, state)
    stored = _spoke(settings)
    assert not stored.get("hubUrl")
    assert stored.get("credentialOrigin") == HUB_URL


def _take_hub_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sync._HUB_TEST_CLIENTS, HUB_URL)
    monkeypatch.setattr(httpx, "Client", _OfflineClient)


def _old_session_status(hub_client, owner_tok: str) -> int:
    headers = {
        "X-BURNRATE-Request": "1",
        "X-BURNRATE-Protocol": str(HUB_PROTOCOL_VERSION),
    }
    hub_client.cookies.clear()
    return hub_client.get(
        "/api/machines", headers={**headers, "Authorization": f"Bearer {owner_tok}"}
    ).status_code


def _assert_revoked_on_hub(
    hub_settings, hub_client, owner_tok: str, machine_tok: str
) -> None:
    assert _old_session_status(hub_client, owner_tok) == 401
    assert (
        sync.authenticate_machine_token(hub_settings.database_path, machine_tok) is None
    )


def _sent_with_credentials(seen: list[dict]) -> list[str]:
    return [entry["path"] for entry in seen if entry["auth"]]


def _no_origin_drops(caplog: pytest.LogCaptureFixture) -> list[str]:
    messages = [record.getMessage() for record in caplog.records]
    return [message for message in messages if NO_ORIGIN_LOG in message]


# ---------------------------------------------------------------------------
# The four audit reproductions, turned round to assert the fixed behaviour.
# T7c-3 itself is out of scope here; its test guards what this fix could have changed.
# ---------------------------------------------------------------------------


def test_t7c1_and_t7c2_chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    hub_settings, hub_client, spoke_settings = _hub_and_spoke(tmp_path, monkeypatch)
    vault = _MemoryVault()
    with hub_client:
        # First sign-in: the user typed the self-hosted hub address.
        b1, _, _ = _sign_in_with_typed_address(tmp_path, spoke_settings, vault)
        assert _spoke(spoke_settings)["hubUrl"] == HUB_URL
        assert b1.list_computers()["ok"] is True

        # App restart, then re-auth: the form hides the address field, so the page sends "".
        b2 = _bridge(tmp_path, spoke_settings, vault)
        again = b2.sign_in(EMAIL, PASSWORD, "PC", "")
        assert again["ok"] is True, again
        _wait(b2)

        # T7c-1: the typed address is still stored, so account actions keep working.
        after = _spoke(spoke_settings)
        assert after.get("hubUrl") == HUB_URL
        assert after.get("hubMode") == "self_hosted"
        assert after.get("credentialOrigin") == HUB_URL
        assert b2._resolve_hub_origin() == (HUB_URL, None)
        listed = b2.list_computers()
        assert listed["ok"] is True, listed

        owner_tok = vault.items[b2.OWNER_SESSION_VAULT_REF]
        machine_tok = vault.items[b2.MACHINE_TOKEN_VAULT_REF]

        # G7-extra-1: sign-out reaches the hub and leaves nothing queued.
        assert b2.sign_out() == {"ok": True}
        assert read_pending_revokes(spoke_settings.database_path, vault=vault) == []
        assert b2.PENDING_REVOKE_VAULT_REF not in vault.items
        _assert_revoked_on_hub(hub_settings, hub_client, owner_tok, machine_tok)

        # Signed out, so the old hub is no longer the app's hub: the address field shows again.
        hub, err = b2._resolve_hub_origin()
        assert hub is None and err["code"] == "NET-001"

        # T7c-2: the next sign-in goes somewhere else and that server sees no old token.
        seen = _use_cloud_origin(monkeypatch)
        b2.cloud_login(EMAIL, PASSWORD, "PC")
        assert [entry["path"] for entry in seen] == ["/api/cloud/login"]
        assert _sent_with_credentials(seen) == []


def test_t7c3_cloud_sign_in_routing_is_not_changed_by_this_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """T7c-3 is out of scope for D2; this guards the routing D2 could have changed.

    The credentialOrigin fallback that keeps account actions working must not start steering a
    Cloud sign-in to a hub, and neither must a hub the user has signed out of.
    """
    _hub_settings, hub_client, spoke_settings = _hub_and_spoke(tmp_path, monkeypatch)
    cloud_seen = _use_cloud_origin(monkeypatch)

    def _cloud_sign_in_posts(bridge: DesktopBridge) -> list[str]:
        cloud_seen.clear()
        # Exactly what the page sends: no address.
        bridge.cloud_login("me@example.com", CLOUD_PASSWORD, "PC")
        return [
            entry["path"] for entry in cloud_seen if CLOUD_PASSWORD in entry["body"]
        ]

    # Control from the reproduction: with nothing stored, the call goes to the cloud.
    fresh = _bridge(
        tmp_path,
        _make_settings(tmp_path / "fresh.db"),
        _MemoryVault(),
        name="prefs-fresh.json",
    )
    assert _cloud_sign_in_posts(fresh) == ["/api/cloud/login"]

    with hub_client:
        bridge, _, _ = _sign_in_with_typed_address(
            tmp_path, spoke_settings, _MemoryVault()
        )

        # Paired, address already lost by 0.6.20: account actions resolve the hub again...
        _forget_hub_address(spoke_settings)
        assert bridge._resolve_hub_origin() == (HUB_URL, None)
        # ...but a Cloud sign-in still goes where it went before.
        assert _cloud_sign_in_posts(bridge) == ["/api/cloud/login"]

        # After signing out of the hub, a Cloud sign-in goes to the cloud as well.
        assert bridge.sign_out() == {"ok": True}
        assert _cloud_sign_in_posts(bridge) == ["/api/cloud/login"]


def test_control_env_hub_sign_out_revokes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Control: with BURNRATE_HUB_URL set (the case the suite already covered), sign-out revokes on the hub."""
    hub_settings, hub_client, spoke_settings = _hub_and_spoke(tmp_path, monkeypatch)
    monkeypatch.setenv("BURNRATE_HUB_URL", HUB_URL)
    vault = _MemoryVault()
    with hub_client:
        bridge = _bridge(tmp_path, spoke_settings, vault)
        assert bridge.sign_in(EMAIL, PASSWORD, "PC", "")["ok"] is True
        _wait(bridge)
        owner_tok = vault.items[bridge.OWNER_SESSION_VAULT_REF]
        machine_tok = vault.items[bridge.MACHINE_TOKEN_VAULT_REF]

        assert bridge.sign_out() == {"ok": True}
        assert read_pending_revokes(spoke_settings.database_path, vault=vault) == []
        _assert_revoked_on_hub(hub_settings, hub_client, owner_tok, machine_tok)


def test_extra_typed_hub_address_sign_out_revokes_on_the_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Public build, hub address typed in the form (no env, no built-in): a plain sign-in then sign-out."""
    hub_settings, hub_client, spoke_settings = _hub_and_spoke(tmp_path, monkeypatch)
    vault = _MemoryVault()
    with hub_client:
        bridge, owner_tok, machine_tok = _sign_in_with_typed_address(
            tmp_path, spoke_settings, vault
        )

        assert bridge.sign_out() == {"ok": True}
        assert read_pending_revokes(spoke_settings.database_path, vault=vault) == []
        # Neither token is kept on this PC.
        assert bridge.PENDING_REVOKE_VAULT_REF not in vault.items
        _assert_revoked_on_hub(hub_settings, hub_client, owner_tok, machine_tok)

        # A later sign-in attempt elsewhere has nothing to deliver and sends no old token.
        seen = _use_cloud_origin(monkeypatch)
        bridge.cloud_login(EMAIL, PASSWORD, "PC")
        assert _sent_with_credentials(seen) == []


# ---------------------------------------------------------------------------
# T7c-1: the stored address
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["env", "build"])
def test_t7c1_blank_sign_in_drops_the_stored_address_only_for_a_configured_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
):
    """BURNRATE_HUB_URL or a built-in hub names the hub itself, so no typed copy is kept beside it."""
    _hub_settings, hub_client, spoke_settings = _hub_and_spoke(tmp_path, monkeypatch)
    vault = _MemoryVault()
    with hub_client:
        _sign_in_with_typed_address(tmp_path, spoke_settings, vault)
        assert _spoke(spoke_settings)["hubUrl"] == HUB_URL

        if source == "env":
            monkeypatch.setenv("BURNRATE_HUB_URL", HUB_URL)
        else:
            monkeypatch.setattr("spend_app.config.builtin_hub_url", lambda: HUB_URL)
        bridge = _bridge(tmp_path, spoke_settings, vault)
        assert bridge.sign_in(EMAIL, PASSWORD, "PC", "")["ok"] is True
        _wait(bridge)

        assert not _spoke(spoke_settings).get("hubUrl")
        assert bridge.list_computers()["ok"] is True


def test_t7c1_address_already_lost_by_0_6_20_is_recovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """An install that already lost its address still knows which hub issued its credentials."""
    _hub_settings, hub_client, spoke_settings = _hub_and_spoke(tmp_path, monkeypatch)
    vault = _MemoryVault()
    with hub_client:
        _sign_in_with_typed_address(tmp_path, spoke_settings, vault)
        _forget_hub_address(spoke_settings)

        bridge = _bridge(tmp_path, spoke_settings, vault)  # app restart
        assert bridge._resolve_hub_origin() == (HUB_URL, None)
        listed = bridge.list_computers()
        assert listed["ok"] is True, listed

        # The next blank sign-in writes the address back.
        assert bridge.sign_in(EMAIL, PASSWORD, "PC", "")["ok"] is True
        _wait(bridge)
        assert _spoke(spoke_settings).get("hubUrl") == HUB_URL


# ---------------------------------------------------------------------------
# G7-extra-1: sign-out reaches the hub
# ---------------------------------------------------------------------------


def test_g7_sign_out_with_a_lost_address_still_reaches_the_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    hub_settings, hub_client, spoke_settings = _hub_and_spoke(tmp_path, monkeypatch)
    vault = _MemoryVault()
    with hub_client:
        bridge, owner_tok, machine_tok = _sign_in_with_typed_address(
            tmp_path, spoke_settings, vault
        )
        _forget_hub_address(spoke_settings)

        assert bridge.sign_out() == {"ok": True}
        assert read_pending_revokes(spoke_settings.database_path, vault=vault) == []
        _assert_revoked_on_hub(hub_settings, hub_client, owner_tok, machine_tok)


def test_g7_cloud_sign_out_reaches_the_cloud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A Cloud account stores its origin the way a typed hub address is stored, so it was hit too."""
    cloud_root = tmp_path / "cloud_server"
    mailer = MemoryEmailSender()
    cloud_app = create_cloud_app(
        settings=_make_settings(tmp_path / "cloud-unused.db"),
        data_root=cloud_root,
        auth_store=CloudAuthStore(cloud_root / "auth.db"),
        tenant_manager=TenantManager(cloud_root),
        email_sender=mailer,
        now=datetime(2026, 11, 28, 12, 0, tzinfo=UTC),
        enable_purge_loop=False,
    )
    cloud_client = TestClient(cloud_app, base_url=OTHER)
    monkeypatch.setenv("BURNRATE_CLOUD_URL", OTHER)
    monkeypatch.setenv("BURNRATE_ALLOWED_HOSTS", "cloud.test")
    monkeypatch.setitem(sync._HUB_TEST_CLIENTS, OTHER, cloud_client)

    spoke_settings = _make_settings(tmp_path / "spoke.db")
    vault = _MemoryVault()
    bridge = _bridge(tmp_path, spoke_settings, vault)
    assert bridge.cloud_register_start(EMAIL, CLOUD_PASSWORD)["ok"] is True
    code = re.search(r"\b(\d{6})\b", mailer.last(to=EMAIL, tag="register_verify").text)
    assert code is not None
    verified = bridge.cloud_register_verify(EMAIL, code.group(1), computer_name="PC")
    assert verified["ok"] is True, verified
    _wait(bridge)
    owner_tok = vault.items[bridge.OWNER_SESSION_VAULT_REF]
    assert _spoke(spoke_settings).get("hubUrl") == OTHER
    assert _old_session_status(cloud_client, owner_tok) == 200

    assert bridge.sign_out() == {"ok": True}
    assert read_pending_revokes(spoke_settings.database_path, vault=vault) == []
    assert _old_session_status(cloud_client, owner_tok) == 401


@pytest.mark.parametrize("address_lost", [False, True])
def test_g7_sign_out_while_the_hub_is_unreachable_queues_for_that_hub_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, address_lost: bool
):
    hub_settings, hub_client, spoke_settings = _hub_and_spoke(tmp_path, monkeypatch)
    vault = _MemoryVault()
    with hub_client:
        bridge, owner_tok, machine_tok = _sign_in_with_typed_address(
            tmp_path, spoke_settings, vault
        )
        if address_lost:
            _forget_hub_address(spoke_settings)
        _take_hub_offline(monkeypatch)

        # This computer is signed out, the hub is not told, and the result says so.
        out = bridge.sign_out()
        assert out["ok"] is False and out["code"] == "NET-001"
        assert bridge.OWNER_SESSION_VAULT_REF not in vault.items
        assert bridge.MACHINE_TOKEN_VAULT_REF not in vault.items

        # T7c-2: every queued entry records the hub that issued its token.
        pending = read_pending_revokes(spoke_settings.database_path, vault=vault)
        assert {entry["token"] for entry in pending} == {owner_tok, machine_tok}
        assert [entry.get("hubUrl") for entry in pending] == [HUB_URL, HUB_URL]

        # A sign-in attempt somewhere else does not get the queue.
        seen = _use_cloud_origin(monkeypatch)
        bridge.cloud_login(EMAIL, PASSWORD, "PC")
        assert [entry["path"] for entry in seen] == ["/api/cloud/login"]
        assert _sent_with_credentials(seen) == []
        assert len(read_pending_revokes(spoke_settings.database_path, vault=vault)) == 2
        assert _old_session_status(hub_client, owner_tok) == 200

        # Once the hub is back, the queue is delivered there even though no address is stored now.
        monkeypatch.setitem(sync._HUB_TEST_CLIENTS, HUB_URL, hub_client)
        assert bridge.sign_out() == {"ok": True}
        assert read_pending_revokes(spoke_settings.database_path, vault=vault) == []
        _assert_revoked_on_hub(hub_settings, hub_client, owner_tok, machine_tok)
        assert _sent_with_credentials(seen) == []


# ---------------------------------------------------------------------------
# T7c-2: a queued token only ever goes to the origin recorded on it
# ---------------------------------------------------------------------------


def test_t7c2_sign_out_uses_the_issuing_hub_not_a_hub_configured_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    hub_settings, hub_client, spoke_settings = _hub_and_spoke(tmp_path, monkeypatch)
    vault = _MemoryVault()
    with hub_client:
        bridge, owner_tok, machine_tok = _sign_in_with_typed_address(
            tmp_path, spoke_settings, vault
        )

        # BURNRATE_HUB_URL starts naming a different server while these credentials are stored.
        other_client, seen = _recording_origin(OTHER)
        monkeypatch.setitem(sync._HUB_TEST_CLIENTS, OTHER, other_client)
        monkeypatch.setenv("BURNRATE_HUB_URL", OTHER)

        assert bridge.sign_out() == {"ok": True}
        assert seen == []
        assert read_pending_revokes(spoke_settings.database_path, vault=vault) == []
        _assert_revoked_on_hub(hub_settings, hub_client, owner_tok, machine_tok)


def test_t7c2_revokes_queued_without_an_origin_are_dropped_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """The queue 0.6.20 could leave behind: both tokens, and no record of which hub issued them."""
    _hub_settings, hub_client, spoke_settings = _hub_and_spoke(tmp_path, monkeypatch)
    vault = _MemoryVault()
    with hub_client:
        bridge, owner_tok, machine_tok = _sign_in_with_typed_address(
            tmp_path, spoke_settings, vault
        )
        clear_spoke_credentials(
            spoke_settings.database_path,
            clear_owner_session=True,
            clear_machine_token=True,
            mark_signed_out=True,
            vault=vault,
            apply_state=DesktopBridge._apply_local_signout_state,
        )
        enqueue_pending_revokes(
            spoke_settings.database_path,
            [
                {"kind": "machine_self_revoke", "token": machine_tok},
                {"kind": "owner_logout", "token": owner_tok},
            ],
            vault=vault,
        )
        queued = read_pending_revokes(spoke_settings.database_path, vault=vault)
        assert [entry.get("hubUrl") for entry in queued] == [None, None]

        seen = _use_cloud_origin(monkeypatch)
        restarted = _bridge(tmp_path, spoke_settings, vault)
        with caplog.at_level(logging.WARNING, logger="spend_app.connection_secrets"):
            restarted.cloud_login(EMAIL, PASSWORD, "PC")

        # The sign-in target gets the sign-in and nothing else.
        assert [entry["path"] for entry in seen] == ["/api/cloud/login"]
        assert _sent_with_credentials(seen) == []
        # Nowhere is safe to send them, so they are not guessed at either: the hub was not called.
        assert _old_session_status(hub_client, owner_tok) == 200
        # They are dropped, with one log line that names no token and no address.
        assert read_pending_revokes(spoke_settings.database_path, vault=vault) == []
        assert bridge.PENDING_REVOKE_VAULT_REF not in vault.items
        dropped = _no_origin_drops(caplog)
        assert len(dropped) == 1
        assert dropped[0].startswith("Dropped 2 pending credential revocation(s)")
        for secret in (owner_tok, machine_tok, HUB_URL, OTHER):
            assert secret not in caplog.text


def test_t7c2_flush_sends_an_entry_only_to_its_recorded_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    db_path = _make_settings(tmp_path / "spoke.db").database_path
    vault = _MemoryVault()
    hub_recorder, hub_seen = _recording_origin(HUB_URL)
    other_recorder, other_seen = _recording_origin(OTHER)
    monkeypatch.setitem(sync._HUB_TEST_CLIENTS, HUB_URL, hub_recorder)
    enqueue_pending_revokes(
        db_path,
        [
            {
                "kind": "owner_logout",
                "token": "br_s_recorded_for_hub",
                "hubUrl": HUB_URL,
            },
            {"kind": "owner_logout", "token": "br_s_no_origin"},
            {"kind": "machine_self_revoke", "token": "br_m_no_origin"},
        ],
        vault=vault,
    )

    # The caller is talking to OTHER and hands over its client, as a sign-in to OTHER does.
    def _flush() -> bool:
        return flush_pending_revokes(db_path, OTHER, vault=vault, client=other_recorder)

    with caplog.at_level(logging.WARNING, logger="spend_app.connection_secrets"):
        assert _flush() is True

    assert other_seen == []
    assert [(entry["path"], entry["auth"]) for entry in hub_seen] == [
        ("/api/auth/logout", "Bearer br_s_recorded_for_hub")
    ]
    assert read_pending_revokes(db_path, vault=vault) == []
    assert len(_no_origin_drops(caplog)) == 1
    assert "br_s_no_origin" not in caplog.text and "br_m_no_origin" not in caplog.text

    # Nothing is left, so a later flush is quiet.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="spend_app.connection_secrets"):
        assert _flush() is True
    assert caplog.records == []
