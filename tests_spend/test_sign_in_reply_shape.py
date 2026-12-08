"""The exact key set of a register or login reply.

A computer that rejoins with ``sessionOnly`` and brings no history of its own
gets a bare session. Desktops up to 0.6.3 copy every plan in such a reply into
their own database, so the bare session is what keeps a hub-only plan off them.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from spend_app import aggregate, auth_throttle
from spend_app.api import create_app
from spend_app.config import Settings
from spend_app.db import initialize
from spend_app.error_codes import HUB_PROTOCOL_VERSION

ROOT = Path(__file__).resolve().parents[1]
HUB_URL = "https://hub.test"
HEADERS = {
    "Origin": HUB_URL,
    "X-BURNRATE-Request": "1",
    "X-BURNRATE-Protocol": str(HUB_PROTOCOL_VERSION),
}
OWNER = {"username": "owner@example.com", "password": "synthetic-password-long-123"}
SETUP_TOKEN = "synthetic-sign-in-shape-token"
STORE = "0123456789abcdef0123456789abcdef"
HISTORY = {
    "store": STORE,
    "plans": [
        {
            "origin": STORE,
            "sourceId": 1,
            "version": 1,
            "end_date": None,
            "terms": [
                {
                    "name": "Claude Pro",
                    "tool_key": "claude-code",
                    "amount_usd": 20.0,
                    "cadence": "monthly",
                    "start_date": "2026-01-01",
                    "end_date": None,
                }
            ],
        }
    ],
}

# (route, session-only, history sent) -> every key of the reply.
SESSION = {"ok", "sessionId", "expiresAt"}
TRANSFERRED = {"subscriptionHistory", "subscriptions"}
REPLY_KEYS = {
    ("register", True, False): SESSION,
    ("register", True, True): SESSION | TRANSFERRED,
    ("register", False, False): SESSION | {"account", "addedPlans", "subscriptions"},
    ("register", False, True): SESSION | {"account", "addedPlans"} | TRANSFERRED,
    ("login", True, False): SESSION,
    ("login", True, True): SESSION | TRANSFERRED,
    ("login", False, False): SESSION | {"account", "subscriptions"},
    ("login", False, True): SESSION | {"account"} | TRANSFERRED,
}


@pytest.fixture(autouse=True)
def _clean_shared_state(monkeypatch: pytest.MonkeyPatch) -> None:
    auth_throttle.reset()
    aggregate.reset_memo()
    for name in ("BURNRATE_ACCESS_TOKEN", "BURNRATE_ALLOW_REGISTRATION", "BURNRATE_HUB_URL"):
        monkeypatch.delenv(name, raising=False)
    yield
    auth_throttle.reset()
    aggregate.reset_memo()


def _hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("BURNRATE_CENTRAL_SERVER", "1")
    monkeypatch.setenv("BURNRATE_SETUP_TOKEN", SETUP_TOKEN)
    settings = Settings(
        database_path=tmp_path / "hub.db",
        pricing_path=ROOT / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40000,
    )
    initialize(settings.database_path)
    return TestClient(create_app(settings, enable_scheduler=False), base_url=HUB_URL)


def _register_owner(hub: TestClient) -> None:
    """Create the hub's one owner account, with a plan only the hub knows."""
    reply = hub.post(
        "/api/account/register",
        headers=HEADERS,
        json={**OWNER, "setupToken": SETUP_TOKEN, "presetKeys": ["claude_pro"]},
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["addedPlans"] == 1
    hub.cookies.clear()


def _sign_in(hub: TestClient, route: str, *, session_only: bool, with_history: bool):
    body = {**OWNER, "sessionOnly": True} if session_only else dict(OWNER)
    if route == "register":
        body["setupToken"] = SETUP_TOKEN
    if with_history:
        body["subscriptionHistory"] = HISTORY
    return hub.post(f"/api/account/{route}", headers=HEADERS, json=body)


@pytest.mark.parametrize(("route", "session_only", "with_history"), sorted(REPLY_KEYS))
def test_reply_has_exactly_these_keys(tmp_path, monkeypatch, route, session_only, with_history) -> None:
    hub = _hub(tmp_path, monkeypatch)
    with hub:
        if route == "login":
            _register_owner(hub)
        reply = _sign_in(hub, route, session_only=session_only, with_history=with_history)
        assert reply.status_code == 200, reply.text
        assert set(reply.json()) == REPLY_KEYS[(route, session_only, with_history)]


def test_a_rejoining_computer_without_history_gets_a_bare_session(tmp_path, monkeypatch) -> None:
    hub = _hub(tmp_path, monkeypatch)
    with hub:
        _register_owner(hub)
        reply = _sign_in(hub, "login", session_only=True, with_history=False)
        assert reply.status_code == 200, reply.text
        assert "subscriptions" not in reply.json()
        assert set(reply.json()) == {"ok", "sessionId", "expiresAt"}
