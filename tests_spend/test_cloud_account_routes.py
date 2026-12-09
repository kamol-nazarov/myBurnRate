"""Cloud mode: the account routes, driven over HTTP (audit finding T10a-1).

Session list and revoke, log out, session and machine token rotation, "revoke this
computer", deleting a computer's data, and the three plan routes. Each test checks who may
call the route, that one account cannot reach another's, and what is stored afterwards.

Everything runs against a throwaway cloud app under ``tmp_path`` with a fixed clock and an
in-memory email sender, built with the helpers the other cloud test files already have.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests_spend.memory_email_sender import MemoryEmailSender
from tests_spend.test_cloud_auth_hardening import (
    HEADERS,
    OTHER_PASSWORD,
    PASSWORD,
    _client,
    _cloud,
    _login,
    _register,
)
from tests_spend.test_cloud_paired_device_limits import (
    EVENT_TOKENS,
    _active_machine_ids,
    _assert_password_required,
    _bearer,
    _me_status,
    _pair,
    _push,
    _revoke,
    _synced_rows,
    _tokens,
    _wipe,
)

ALICE = "alice@example.com"
BOB = "bob@example.com"
UNKNOWN_MACHINE = "0123456789abcdef"


# Two accounts on one cloud server. Each fixture below is what that sign-in returned:
# the session token and id, the machine token, the computer and the user.


@pytest.fixture
def server(tmp_path: Path) -> tuple[FastAPI, MemoryEmailSender]:
    app, _store, mailer = _cloud(tmp_path)
    return app, mailer


@pytest.fixture
def client(server) -> TestClient:
    return _client(server[0], "203.0.113.10")


@pytest.fixture
def alice(server) -> dict:
    """Alice's Desktop. She signed up on it, so its session entered the password."""
    return _register(*server, ALICE, PASSWORD)


@pytest.fixture
def laptop(client: TestClient, alice: dict) -> dict:
    """Alice's Laptop. It was added with a pairing code, so its session did not."""
    return _pair(client, alice, "Laptop", "alice-pc-00002")


@pytest.fixture
def bob(server) -> dict:
    """The other account, with one computer."""
    return _register(*server, BOB, OTHER_PASSWORD)


@pytest.fixture
def database(server) -> Callable[[dict], Path]:
    """The synced-usage database of the account a sign-in belongs to."""
    tenants = server[0].state.tenant_manager
    return lambda account: tenants.existing_user_db(account["user"]["id"])


def _post(client: TestClient, path: str, token: str):
    return client.post(path, json={}, headers=_bearer(token))


def _refusal(resp) -> tuple[int, str]:
    return resp.status_code, resp.json()["error"]["code"]


def _me(client: TestClient, session_token: str) -> dict:
    resp = client.get("/api/cloud/me", headers=_bearer(session_token))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _live_session_ids(client: TestClient, session_token: str) -> set[str]:
    resp = client.get("/api/auth/sessions", headers=_bearer(session_token))
    assert resp.status_code == 200, resp.text
    return {row["id"] for row in resp.json()["sessions"] if row["revoked_at"] is None}


def _revoke_session(client: TestClient, token: str, session_id: str):
    body = {"id": session_id}
    return client.post("/api/auth/sessions/revoke", json=body, headers=_bearer(token))


def _plan_values(name: str) -> dict:
    return {
        "name": name,
        "tool_key": "claude-code",
        "amount_usd": "100.00",
        "cadence": "monthly",
        "start_date": "2026-11-01",
        "end_date": None,
    }


def _add_plan(request_id: str, name: str) -> dict:
    return {"operation": "add", "request_id": request_id, "values": _plan_values(name)}


def _change_plans(client: TestClient, token: str, body: dict):
    return client.post("/api/account/subscriptions", json=body, headers=_bearer(token))


def _plans(client: TestClient, session_token: str) -> list[dict]:
    resp = client.get("/api/subscriptions", headers=_bearer(session_token))
    assert resp.status_code == 200, resp.text
    return resp.json()["plans"]


def _plan_names(client: TestClient, session_token: str) -> list[str]:
    plans = _plans(client, session_token)
    return sorted(term["name"] for plan in plans for term in plan["terms"])


def _plan_value(client: TestClient, session_token: str, period: str) -> dict:
    path = f"/api/subscriptions/value?period={period}"
    resp = client.get(path, headers=_bearer(session_token))
    assert resp.status_code == 200, resp.text
    return resp.json()


# -- Who may call the routes --------------------------------------------------


def test_account_routes_refuse_machine_tokens_and_callers_without_credentials(
    client: TestClient, alice: dict, laptop: dict, database
) -> None:
    owner, laptop_id = alice["sessionToken"], laptop["machine"]["id"]
    pushed = _push(client, laptop["machineToken"], "lap", 2)
    assert pushed.status_code == 200 and pushed.json()["eventsWritten"] == 2

    # One call per route, each of which would reveal or change something if let in.
    wipe_laptop = f"/api/machines/{laptop_id}/data/delete?confirm={laptop_id}"
    for_a_session = [
        ("GET", "/api/auth/sessions", None),
        ("POST", "/api/auth/sessions/revoke", {"id": laptop["sessionId"]}),
        ("POST", "/api/auth/logout", {}),
        ("POST", "/api/auth/session/rotate", {}),
        ("GET", "/api/subscriptions", None),
        ("GET", "/api/subscriptions/value", None),
        ("POST", "/api/account/subscriptions", _add_plan("refused-01", "Refused")),
        ("POST", wipe_laptop, {}),
    ]
    for_a_machine_token = [
        ("POST", "/api/machines/self/revoke", {}),
        ("POST", "/api/auth/machine/rotate", {}),
    ]
    for method, path, body in for_a_session + for_a_machine_token:
        anonymous = client.request(method, path, json=body, headers=HEADERS)
        assert _refusal(anonymous) == (401, "AUTH-107"), path
    as_machine = _bearer(alice["machineToken"])
    for method, path, body in for_a_session:
        refused = client.request(method, path, json=body, headers=as_machine)
        assert _refusal(refused) == (403, "DEV-301"), path

    # Nobody was signed out, no computer was disconnected, no plan or data changed.
    assert _live_session_ids(client, owner) == {alice["sessionId"], laptop["sessionId"]}
    assert _active_machine_ids(client, owner) == {alice["machine"]["id"], laptop_id}
    assert _plan_names(client, owner) == []
    assert _synced_rows(database(alice), laptop_id) == 2


# -- Sessions -----------------------------------------------------------------


def test_session_list_shows_the_callers_own_account_and_no_token_material(
    client: TestClient, alice: dict, laptop: dict, bob: dict
) -> None:
    resp = client.get("/api/auth/sessions", headers=_bearer(alice["sessionToken"]))
    assert resp.status_code == 200, resp.text
    listed = resp.json()
    rows = {row["id"]: row for row in listed["sessions"]}
    assert set(rows) == {alice["sessionId"], laptop["sessionId"]}
    assert listed["currentSessionId"] == alice["sessionId"]

    # Each session names its computer and says whether it entered the password.
    desktop_row, laptop_row = rows[alice["sessionId"]], rows[laptop["sessionId"]]
    assert desktop_row["machine_id"] == alice["machine"]["id"]
    assert laptop_row["machine_id"] == laptop["machine"]["id"]
    assert desktop_row["password_authenticated"] == 1
    assert laptop_row["password_authenticated"] == 0
    assert desktop_row["machine_binding"] == laptop_row["machine_binding"] == "bound"
    assert desktop_row["revoked_at"] is None and laptop_row["revoked_at"] is None

    # It lists sessions, not credentials: no token and no stored token hash.
    for signed_in in (alice, laptop):
        token = signed_in["sessionToken"]
        assert token not in resp.text
        assert hashlib.sha256(token.encode()).hexdigest() not in resp.text

    theirs = client.get("/api/auth/sessions", headers=_bearer(bob["sessionToken"]))
    assert [row["id"] for row in theirs.json()["sessions"]] == [bob["sessionId"]]
    assert theirs.json()["currentSessionId"] == bob["sessionId"]


def test_revoking_a_session_signs_out_that_session_only(
    client: TestClient, alice: dict, laptop: dict, bob: dict
) -> None:
    owner = alice["sessionToken"]

    revoked = _revoke_session(client, owner, laptop["sessionId"])
    assert revoked.status_code == 200, revoked.text
    assert revoked.json() == {"ok": True}

    # The Laptop is signed out. It is still one of the account's computers and still
    # syncs: only revoking the computer stops that.
    assert _me_status(client, laptop["sessionToken"]) == 401
    assert _live_session_ids(client, owner) == {alice["sessionId"]}
    both = {alice["machine"]["id"], laptop["machine"]["id"]}
    assert _active_machine_ids(client, owner) == both
    assert _push(client, laptop["machineToken"], "after", 1).status_code == 200
    assert _me_status(client, bob["sessionToken"]) == 200

    # A session that is already signed out is a 404, like an id that was never issued.
    assert _revoke_session(client, owner, laptop["sessionId"]).status_code == 404
    assert _revoke_session(client, owner, "").status_code == 404


def test_one_account_cannot_revoke_another_accounts_session(
    client: TestClient, alice: dict, laptop: dict, bob: dict
) -> None:
    owner = alice["sessionToken"]

    refused = _revoke_session(client, owner, bob["sessionId"])
    unknown = _revoke_session(client, owner, "0" * 32)
    assert refused.status_code == unknown.status_code == 404
    # The answer is the one an id nobody has gets, so it does not confirm the session.
    not_found = {"error": "Session not found or already revoked."}
    assert refused.json() == unknown.json() == not_found
    assert _me_status(client, bob["sessionToken"]) == 200
    assert _live_session_ids(client, bob["sessionToken"]) == {bob["sessionId"]}

    # A session bearer still needs the app's request header to revoke anything.
    bare = {"Authorization": f"Bearer {owner}"}
    body = {"id": laptop["sessionId"]}
    no_header = client.post("/api/auth/sessions/revoke", json=body, headers=bare)
    assert _refusal(no_header) == (403, "NET-002")
    assert _me_status(client, laptop["sessionToken"]) == 200


def test_logout_ends_the_callers_session_and_nothing_else(
    client: TestClient, alice: dict, laptop: dict, bob: dict
) -> None:
    owner = alice["sessionToken"]

    out = _post(client, "/api/auth/logout", owner)
    assert out.status_code == 200, out.text
    assert out.json() == {"ok": True}

    assert _me_status(client, owner) == 401
    # Her other session, her Desktop's sync and the other account carry on.
    assert _me_status(client, laptop["sessionToken"]) == 200
    assert _push(client, alice["machineToken"], "after", 1).status_code == 200
    assert _me_status(client, bob["sessionToken"]) == 200

    # The ended session cannot be used again, and signing in again starts a new one.
    assert _refusal(_post(client, "/api/auth/logout", owner)) == (401, "AUTH-107")
    back = _login(client, ALICE, PASSWORD)
    assert back.status_code == 200, back.text
    still_live = {laptop["sessionId"], back.json()["sessionId"]}
    assert _live_session_ids(client, back.json()["sessionToken"]) == still_live


def test_rotating_a_session_replaces_the_token_and_keeps_what_it_may_do(
    client: TestClient, alice: dict, laptop: dict, bob: dict
) -> None:
    old = alice["sessionToken"]

    rotated = _post(client, "/api/auth/session/rotate", old)
    assert rotated.status_code == 200, rotated.text
    fresh = rotated.json()
    assert fresh["ok"] is True
    assert fresh["sessionToken"] != old and fresh["sessionId"] != alice["sessionId"]

    # The old token is dead at once and cannot be rotated a second time.
    assert _me_status(client, old) == 401
    replayed = _post(client, "/api/auth/session/rotate", old)
    assert _refusal(replayed) == (401, "AUTH-107")

    # The new session is the same sign-in: same computer, still a password session.
    me = _me(client, fresh["sessionToken"])
    assert me["currentSessionId"] == fresh["sessionId"]
    assert me["currentMachineId"] == alice["machine"]["id"]
    assert me["passwordAuthenticated"] is True

    # A paired session stays a paired session: rotating it does not earn it the
    # password's rights.
    paired = _post(client, "/api/auth/session/rotate", laptop["sessionToken"])
    assert paired.status_code == 200, paired.text
    paired_token = paired.json()["sessionToken"]
    me = _me(client, paired_token)
    assert me["currentMachineId"] == laptop["machine"]["id"]
    assert me["passwordAuthenticated"] is False
    _assert_password_required(_revoke(client, paired_token, alice["machine"]["id"]))

    # Each rotation ended one session and started one. Nobody else's changed.
    now_live = {fresh["sessionId"], paired.json()["sessionId"]}
    assert _live_session_ids(client, fresh["sessionToken"]) == now_live
    assert _me_status(client, bob["sessionToken"]) == 200


# -- Machine tokens -----------------------------------------------------------


def test_rotating_a_machine_token_replaces_it_for_that_computer_only(
    client: TestClient, alice: dict, laptop: dict, bob: dict
) -> None:
    owner, old = alice["sessionToken"], alice["machineToken"]
    desk_id, laptop_id = alice["machine"]["id"], laptop["machine"]["id"]

    rotated = _post(client, "/api/auth/machine/rotate", old)
    assert rotated.status_code == 200, rotated.text
    fresh = rotated.json()
    assert fresh["ok"] is True and fresh["machineId"] == desk_id
    assert fresh["token"] != old

    # The old token stops syncing. The new one syncs as the same computer.
    assert _push(client, old, "old", 1).status_code == 401
    pushed = _push(client, fresh["token"], "new", 2)
    assert pushed.status_code == 200 and pushed.json()["machineId"] == desk_id
    assert _active_machine_ids(client, owner) == {desk_id, laptop_id}
    assert _tokens(client, owner, desk_id) == 2 * EVENT_TOKENS

    # No other computer's token changed.
    assert _push(client, laptop["machineToken"], "lap", 1).status_code == 200
    assert _push(client, bob["machineToken"], "bob", 1).status_code == 200

    # Only a computer's own live token gets a new one: not the replaced token, and
    # not a session of the same account.
    for token in (old, owner, laptop["sessionToken"]):
        refused = _post(client, "/api/auth/machine/rotate", token)
        assert _refusal(refused) == (401, "DEV-301")
    assert _push(client, fresh["token"], "still", 1).status_code == 200

    # A revoked computer cannot get one either.
    assert _revoke(client, owner, laptop_id).status_code == 200
    refused = _post(client, "/api/auth/machine/rotate", laptop["machineToken"])
    assert _refusal(refused) == (401, "DEV-301")


def test_revoke_this_computer_takes_the_computers_own_token(
    client: TestClient, alice: dict, laptop: dict, bob: dict
) -> None:
    owner = alice["sessionToken"]
    desk_id, laptop_id = alice["machine"]["id"], laptop["machine"]["id"]

    # A session is not a computer: neither the password session nor the paired one
    # may use this route.
    for token in (owner, laptop["sessionToken"]):
        refused = _post(client, "/api/machines/self/revoke", token)
        assert _refusal(refused) == (403, "DEV-301")
    assert _active_machine_ids(client, owner) == {desk_id, laptop_id}
    assert _push(client, laptop["machineToken"], "lap", 1).status_code == 200

    revoked = _post(client, "/api/machines/self/revoke", laptop["machineToken"])
    assert revoked.status_code == 200, revoked.text
    assert revoked.json() == {"ok": True, "revoked": True}

    # Only that computer is disconnected: not the account's other computer, and not
    # another account's.
    assert _active_machine_ids(client, owner) == {desk_id}
    assert _push(client, laptop["machineToken"], "late", 1).status_code == 401
    assert _me_status(client, laptop["sessionToken"]) == 401
    assert _push(client, alice["machineToken"], "dsk", 1).status_code == 200
    assert _push(client, bob["machineToken"], "bob", 1).status_code == 200


# -- Deleting a computer's data -----------------------------------------------


def test_a_computer_must_be_revoked_before_its_data_is_deleted(
    client: TestClient, alice: dict, laptop: dict, database
) -> None:
    owner, laptop_id = alice["sessionToken"], laptop["machine"]["id"]
    assert _push(client, laptop["machineToken"], "lap", 3).json()["eventsWritten"] == 3

    refused = _wipe(client, owner, laptop_id, f"?confirm={laptop_id}")
    assert refused.status_code == 422
    assert refused.json() == {"error": "Revoke this computer before removing its data."}
    # Nothing was removed and the computer is still connected.
    assert _synced_rows(database(alice), laptop_id) == 3
    more = _push(client, laptop["machineToken"], "more", 1)
    assert more.status_code == 200 and more.json()["eventsWritten"] == 1

    assert _revoke(client, owner, laptop_id).status_code == 200
    wiped = _wipe(client, owner, laptop_id, f"?confirm={laptop_id}")
    assert wiped.status_code == 200, wiped.text
    assert _synced_rows(database(alice), laptop_id) == 0


def test_one_account_cannot_delete_or_revoke_another_accounts_computer(
    client: TestClient, alice: dict, bob: dict, database
) -> None:
    intruder = alice["sessionToken"]
    old_pc = _pair(client, bob, "Old PC", "bob-pc-000002")
    old_id = old_pc["machine"]["id"]
    assert _push(client, old_pc["machineToken"], "old", 4).json()["eventsWritten"] == 4
    # Bob revoked it himself, so the account boundary is all that is in Alice's way.
    assert _revoke(client, bob["sessionToken"], old_id).status_code == 200

    refused = _wipe(client, intruder, old_id, f"?confirm={old_id}")
    unknown = _wipe(client, intruder, UNKNOWN_MACHINE, f"?confirm={UNKNOWN_MACHINE}")
    assert refused.status_code == unknown.status_code == 404
    not_found = {"error": "Computer not found on this account."}
    assert refused.json() == unknown.json() == not_found
    assert _synced_rows(database(bob), old_id) == 4

    # Nor can she disconnect his computer that is still in use.
    assert _revoke(client, intruder, bob["machine"]["id"]).status_code == 404
    assert _push(client, bob["machineToken"], "bob", 1).status_code == 200
    assert _me_status(client, bob["sessionToken"]) == 200

    # The same request from the computer's own account goes through.
    wiped = _wipe(client, bob["sessionToken"], old_id, f"?confirm={old_id}")
    assert wiped.status_code == 200, wiped.text
    assert _synced_rows(database(bob), old_id) == 0


# -- Plans --------------------------------------------------------------------


def test_plans_are_listed_and_changed_per_account(
    client: TestClient, alice: dict, bob: dict
) -> None:
    hers, his = alice["sessionToken"], bob["sessionToken"]

    added = _change_plans(client, hers, _add_plan("alice-add-01", "Alice Team Plan"))
    assert added.status_code == 200, added.text
    assert added.json() == {"id": 1, "version": 1}
    assert _plan_names(client, hers) == ["Alice Team Plan"]
    assert _plan_names(client, his) == []

    # Bob has no plan 1, so asking to end "plan 1" cannot reach Alice's.
    end = {
        "operation": "end",
        "request_id": "bob-end-0001",
        "plan_id": 1,
        "expected_version": 1,
        "end_date": "2026-11-20",
    }
    missing = _change_plans(client, his, end)
    assert missing.status_code == 422
    assert missing.json() == {"error": "Plan does not exist"}

    # Each account numbers its own plans, so Bob's first plan is plan 1 as well.
    # Ending it ends his, and Alice's plan 1 is as she left it.
    theirs = _change_plans(client, his, _add_plan("bob-add-0001", "Bob Solo Plan"))
    assert theirs.json() == {"id": 1, "version": 1}
    ended = _change_plans(client, his, {**end, "request_id": "bob-end-0002"})
    assert ended.status_code == 200, ended.text
    (bobs_plan,) = _plans(client, his)
    assert bobs_plan["end_date"] == "2026-11-20"
    (alices_plan,) = _plans(client, hers)
    assert (alices_plan["version"], alices_plan["end_date"]) == (1, None)
    assert _plan_names(client, hers) == ["Alice Team Plan"]


def test_plan_changes_replay_safely_and_bad_requests_change_nothing(
    client: TestClient, alice: dict, bob: dict
) -> None:
    hers, his = alice["sessionToken"], bob["sessionToken"]
    add = _add_plan("alice-add-01", "Alice Team Plan")

    first, replayed = _change_plans(client, hers, add), _change_plans(client, hers, add)
    assert first.status_code == replayed.status_code == 200
    assert first.json() == replayed.json() == {"id": 1, "version": 1}
    assert _plan_names(client, hers) == ["Alice Team Plan"]

    # The same request id for a different change is a conflict, not a second plan.
    reused = _change_plans(client, hers, _add_plan("alice-add-01", "Another Plan"))
    assert reused.status_code == 409
    unsupported = {"operation": "rename", "request_id": "alice-bad-02"}
    assert _change_plans(client, hers, unsupported).status_code == 422
    # A session bearer without the app's request header, or with a body that is not
    # JSON, is refused before anything is read.
    again = _add_plan("alice-add-03", "Headerless Plan")
    bare = {"Authorization": f"Bearer {hers}"}
    no_header = client.post("/api/account/subscriptions", json=again, headers=bare)
    assert _refusal(no_header) == (403, "NET-002")
    as_text = {**_bearer(hers), "Content-Type": "text/plain"}
    not_json = client.post("/api/account/subscriptions", content="{}", headers=as_text)
    assert not_json.status_code == 415
    assert _plan_names(client, hers) == ["Alice Team Plan"]

    # First-run setup sends picked presets and custom plans instead of an operation.
    custom = {"name": "Team Tool", "tool_key": "custom", "amount_usd": 5}
    picked = {"presetKeys": ["claude_pro"], "customPlans": [custom]}
    setup = _change_plans(client, hers, picked)
    assert setup.status_code == 200, setup.text
    assert _plan_names(client, hers) == ["Alice Team Plan", "Claude Pro", "Team Tool"]
    assert _plan_names(client, his) == []


def test_plan_history_upload_goes_to_the_callers_own_account_only(
    client: TestClient, alice: dict, bob: dict
) -> None:
    hers, his = alice["sessionToken"], bob["sessionToken"]
    her_store = alice["subscriptionHistory"]["store"]
    his_store = bob["subscriptionHistory"]["store"]
    assert her_store != his_store

    # What a computer sends after sign-in: the plans it kept locally, addressed to the
    # plan store of the account it signed in to.
    computer_store = "ab" * 16
    plan = {
        "origin": computer_store,
        "sourceId": 1,
        "version": 1,
        "end_date": None,
        "terms": [_plan_values("Laptop Plan")],
    }
    history = {"store": computer_store, "plans": [plan]}

    def upload(session_token: str, expected_store: str | None):
        body = {"action": "import-history", "subscriptionHistory": history}
        if expected_store is not None:
            body["expectedStore"] = expected_store
        return _change_plans(client, session_token, body)

    assert upload(his, None).status_code == 422
    # Addressed to Alice's store but sent with Bob's session: neither account gets it.
    assert upload(his, her_store).status_code == 409
    assert _plan_names(client, his) == [] and _plan_names(client, hers) == []

    stored = upload(his, his_store)
    assert stored.status_code == 200, stored.text
    assert stored.json()["subscriptionHistory"]["store"] == his_store
    assert _plan_names(client, his) == ["Laptop Plan"]
    assert _plan_names(client, hers) == []


def test_plan_value_report_covers_the_callers_own_plans_and_usage(
    client: TestClient, alice: dict, bob: dict
) -> None:
    hers, his = alice["sessionToken"], bob["sessionToken"]
    pushed = _push(client, alice["machineToken"], "evt", 2)
    assert pushed.status_code == 200 and pushed.json()["eventsWritten"] == 2
    added = _change_plans(client, hers, _add_plan("alice-add-01", "Alice Team Plan"))
    assert added.status_code == 200, added.text

    def plans_and_events(report: dict) -> tuple[list[str], int]:
        groups = report["groups"]
        names = [plan["name"] for group in groups for plan in group["plans"]]
        events = sum(group["events"] for group in groups)
        return names, events + report["unassigned"]["events"]

    this_month = _plan_value(client, hers, "this_month")
    assert this_month["period"] == "this_month"
    assert plans_and_events(this_month) == (["Alice Team Plan"], 2)
    # Neither her plan nor her usage is in Bob's report.
    assert plans_and_events(_plan_value(client, his, "this_month")) == ([], 0)

    # Her usage is this month's, so last month's report has the period but no events.
    last_month = _plan_value(client, hers, "last_month")
    assert last_month["period"] == "last_month"
    assert plans_and_events(last_month)[1] == 0

    path = "/api/subscriptions/value?period=all_time"
    unsupported = client.get(path, headers=_bearer(hers))
    assert unsupported.status_code == 422
    assert "Invalid period" in unsupported.json()["error"]
