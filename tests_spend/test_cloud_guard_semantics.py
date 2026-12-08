"""Cloud auth guards whose exact behaviour the shared helpers in cloud/router.py and cloud/auth_store.py must keep.

Each test was written against the code as it stood before those helpers existed, and passes on
both. They pin what the other cloud tests leave open:

* which failures count against each throttle (sign-in and pairing count a 401 only, sign-up
  verification counts any failure, reset confirmation counts a 401 only);
* what a failed email does on each route (503 with a log line, 503 without one, or a log line
  and an unchanged answer);
* the audit trail of every account action: which rows, in what order, for which actor;
* redeeming a pairing code: the code is spent on the machine it created, and the session it
  opens never saw the password.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime

import pytest

from spend_app import auth_throttle
from spend_app.cloud.auth_store import CloudAuthError, CloudAuthStore, CloudPrincipal
from spend_app.cloud.email_sender import EmailDeliveryError, OutboundEmail
from tests_spend.memory_email_sender import MemoryEmailSender
from tests_spend.test_cloud_auth_hardening import (
    DEVICE,
    EMAIL,
    HEADERS,
    NEW_PASSWORD,
    OTHER_PASSWORD,
    PASSWORD,
    WRONG_PASSWORD,
    _client,
    _cloud,
    _login,
    _mailed_code,
    _register,
    _request_reset,
    _start_signup,
    _verify_signup,
)

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
HOME = "203.0.113.10"
LOG_NAME = "burnrate.cloud"


class _FlakyMailer(MemoryEmailSender):
    """A mail sink that can be told to fail every delivery."""

    def __init__(self) -> None:
        super().__init__()
        self.failing = False
        self.attempts: list[OutboundEmail] = []

    def send(self, message: OutboundEmail) -> None:
        self.attempts.append(message)
        if self.failing:
            raise EmailDeliveryError("down")
        super().send(message)


def _refusals_of(answers: list) -> list[tuple[int, str]]:
    return [(a.status_code, a.json()["error"]["code"]) for a in answers]


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOG_NAME and r.levelno == logging.WARNING]


def _cloud_with_device_limit(tmp_path, limit: int):
    """A cloud whose new accounts may hold ``limit`` computers."""
    app, store, mailer = _cloud(tmp_path)
    store.default_max_devices = limit
    return app, store, mailer


@pytest.fixture(autouse=True)
def _frozen_throttle_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Frozen:
        @staticmethod
        def monotonic() -> float:
            return 1_000.0

    monkeypatch.setattr(auth_throttle, "time", _Frozen)


# -- Which failures count against a throttle ----------------------------------


def test_sign_in_counts_a_wrong_password_but_not_a_full_device_list(tmp_path) -> None:
    app, _store, mailer = _cloud_with_device_limit(tmp_path, 1)
    _register(app, mailer, EMAIL, PASSWORD)
    client = _client(app, HOME)
    # Right password, but the account's one computer slot is taken by another device: a 409.
    answers = [_login(client, EMAIL, PASSWORD, device="second-pc-00002") for _ in range(8)]
    assert {(a.status_code, a.json()["error"]["code"]) for a in answers} == {(409, "CLOUD-409")}
    # Nothing was counted, so the real owner device still signs in.
    assert _login(client, EMAIL, PASSWORD, device=DEVICE).status_code == 200


def test_pairing_counts_a_wrong_code_but_not_a_full_device_list(tmp_path) -> None:
    app, _store, mailer = _cloud_with_device_limit(tmp_path, 1)
    owner = _register(app, mailer, EMAIL, PASSWORD)
    client = _client(app, HOME)
    bearer = {**HEADERS, "Authorization": f"Bearer {owner['sessionToken']}"}
    issued = client.post("/api/cloud/pairing-code", json={}, headers=bearer)
    assert issued.status_code == 200, issued.text
    body = {"code": issued.json()["code"], "computerName": "Laptop", "deviceId": "second-pc-00002"}
    answers = [client.post("/api/cloud/pair", json=body, headers=HEADERS) for _ in range(12)]
    assert {(a.status_code, a.json()["error"]["code"]) for a in answers} == {(409, "CLOUD-409")}


def test_signup_verification_counts_every_failure_not_only_a_401(tmp_path) -> None:
    app, store, mailer = _cloud(tmp_path)
    client = _client(app, HOME)
    assert _start_signup(client, EMAIL, PASSWORD).status_code == 202
    code = _mailed_code(mailer, EMAIL, "register_verify")
    # Someone else takes the address between the code being sent and being entered.
    with closing(sqlite3.connect(store.path)) as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,salt,iterations,status,max_devices,max_db_bytes,"
            "created_at,password_changed_at) VALUES('u-taken',?,'x','y',1,'active',5,1,'t','t')",
            (EMAIL,),
        )
        conn.commit()
    answers = [_verify_signup(client, EMAIL, code)]
    answers += [_verify_signup(client, EMAIL, "000000") for _ in range(9)]
    # One 409 (account exists), then the pending row is gone so the rest are 401s, and the
    # tenth failure is the one that locks: the 409 was counted too.
    assert _refusals_of(answers) == [(409, "AUTH-103")] + [(401, "AUTH-108")] * 8 + [(429, "AUTH-102")]


def test_reset_confirmation_does_not_count_a_refused_new_password(tmp_path) -> None:
    app, _store, mailer = _cloud(tmp_path)
    _register(app, mailer, EMAIL, PASSWORD)
    client = _client(app, HOME)
    assert _request_reset(client, EMAIL).status_code == 202
    code = _mailed_code(mailer, EMAIL, "password_reset")
    body = {"email": EMAIL, "code": code, "newPassword": "short"}
    answers = [client.post("/api/cloud/password-reset/confirm", json=body, headers=HEADERS) for _ in range(12)]
    assert {(a.status_code, a.json()["error"]["code"]) for a in answers} == {(422, "AUTH-105")}
    good = {"email": EMAIL, "code": code, "newPassword": NEW_PASSWORD}
    assert client.post("/api/cloud/password-reset/confirm", json=good, headers=HEADERS).status_code == 200


# -- What a failed email does on each route -----------------------------------


def test_failed_email_on_each_route(tmp_path, caplog: pytest.LogCaptureFixture) -> None:
    app, _store, _ = _cloud(tmp_path, mailer=_FlakyMailer())
    mailer: _FlakyMailer = app.state.email_sender
    owner = _register(app, mailer, EMAIL, PASSWORD)
    client = _client(app, HOME)
    bearer = {**HEADERS, "Authorization": f"Bearer {owner['sessionToken']}"}
    mailer.failing = True
    caplog.set_level(logging.WARNING, logger=LOG_NAME)

    def post(path: str, body: dict, headers: dict = HEADERS):
        caplog.clear()
        return client.post(path, json=body, headers=headers)

    # Sign-up: a new address needs the code, so a failure is a 503 and is logged.
    resp = post("/api/cloud/register", {"email": "new@example.com", "password": PASSWORD})
    assert (resp.status_code, resp.json()["error"]["code"]) == (503, "CLOUD-503")
    assert _warnings(caplog) == ["Resend delivery failed during registration start"]
    # Sign-up for an address that has an account only sends a heads-up: logged, answer unchanged.
    resp = post("/api/cloud/register", {"email": EMAIL, "password": PASSWORD})
    assert resp.status_code == 202
    assert _warnings(caplog) == ["Resend alert failed for existing account signup attempt"]
    # Password reset: the code is the point, so 503 and logged.
    resp = post("/api/cloud/password-reset/request", {"email": EMAIL})
    assert (resp.status_code, resp.json()["error"]["code"]) == (503, "CLOUD-503")
    assert _warnings(caplog) == ["Resend delivery failed for password reset request"]
    # Email change: 503 as well, but this route never logged the failure.
    resp = post(
        "/api/cloud/email-change/request",
        {"password": PASSWORD, "newEmail": "moved@example.com"},
        bearer,
    )
    assert (resp.status_code, resp.json()["error"]["code"]) == (503, "CLOUD-503")
    assert _warnings(caplog) == []
    # Alerts that follow a change that already happened: logged, answer unchanged.
    resp = post("/api/cloud/password/change", {"currentPassword": PASSWORD, "newPassword": OTHER_PASSWORD}, bearer)
    assert (resp.status_code, resp.json()) == (200, {"ok": True})
    assert _warnings(caplog) == ["Password changed alert email failed"]
    resp = post("/api/cloud/account/delete", {"confirm": "DELETE", "password": OTHER_PASSWORD}, bearer)
    assert (resp.status_code, resp.json()) == (200, {"ok": True, "deleted": True})
    assert _warnings(caplog) == ["Account deletion receipt email failed"]


def test_failed_alerts_after_reset_and_email_change_keep_the_success_answer(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    app, _store, _ = _cloud(tmp_path, mailer=_FlakyMailer())
    mailer: _FlakyMailer = app.state.email_sender
    owner = _register(app, mailer, EMAIL, PASSWORD)
    client = _client(app, HOME)
    bearer = {**HEADERS, "Authorization": f"Bearer {owner['sessionToken']}"}
    caplog.set_level(logging.WARNING, logger=LOG_NAME)

    # Password reset: the alert that follows a completed reset may fail.
    assert _request_reset(client, EMAIL).status_code == 202
    code = _mailed_code(mailer, EMAIL, "password_reset")
    mailer.failing = True
    caplog.clear()
    body = {"email": EMAIL, "code": code, "newPassword": NEW_PASSWORD}
    resp = client.post("/api/cloud/password-reset/confirm", json=body, headers=HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json()["email"] == EMAIL and resp.json()["revokedSessions"] == 1
    assert _warnings(caplog) == ["Password changed alert email failed"]
    mailer.failing = False
    assert _login(client, EMAIL, NEW_PASSWORD).status_code == 200  # the new password is in force

    # Email change: both the old and the new address still get an alert attempt.
    session = _login(client, EMAIL, NEW_PASSWORD).json()["sessionToken"]
    bearer = {**HEADERS, "Authorization": f"Bearer {session}"}
    new_address = "moved@example.com"
    asked = client.post(
        "/api/cloud/email-change/request", json={"password": NEW_PASSWORD, "newEmail": new_address}, headers=bearer
    )
    assert asked.status_code == 202, asked.text
    email_code = _mailed_code(mailer, new_address, "email_change_verify")
    mailer.failing = True
    mailer.attempts.clear()
    caplog.clear()
    resp = client.post("/api/cloud/email-change/confirm", json={"code": email_code}, headers=bearer)
    assert (resp.status_code, resp.json()) == (200, {"ok": True, "email": new_address})
    assert [(m.to, m.tag) for m in mailer.attempts] == [(EMAIL, "email_changed"), (new_address, "email_changed")]
    assert _warnings(caplog) == ["Email change alert delivery failed"] * 2
    mailer.failing = False
    assert _login(client, new_address, NEW_PASSWORD).status_code == 200  # the change took effect


# -- Audit trail and pairing --------------------------------------------------


def _audit_trail(store: CloudAuthStore, names: dict[str, str]) -> list[tuple]:
    """Audit rows in order, with the random ids replaced by the labels in ``names``."""
    with closing(sqlite3.connect(store.path)) as conn:
        rows = conn.execute(
            "SELECT user_id, actor_type, actor_id, action, target, outcome, source FROM cloud_audit ORDER BY id"
        ).fetchall()

    def label(value):
        return names.get(value, "<hash>" if isinstance(value, str) and len(value) == 16 else value)

    return [(label(u), at, label(ai), act, label(t), out, src) for u, at, ai, act, t, out, src in rows]


def test_account_actions_leave_the_same_audit_trail(tmp_path) -> None:
    store = CloudAuthStore(tmp_path / "auth.db")
    ip = "198.51.100.9"
    names: dict[str, str] = {}

    def remember(result: dict, tag: str) -> dict:
        names[result["user"]["id"]] = "UID"
        names[result["machine"]["id"]] = f"M-{tag}"
        names[result["sessionId"]] = f"S-{tag}"
        return result

    store.start_registration(EMAIL, PASSWORD, client_ip=ip, now=NOW)
    with pytest.raises(CloudAuthError):
        store.start_registration(EMAIL, OTHER_PASSWORD, client_ip=ip, now=NOW)
    _, code = store.start_registration(EMAIL, PASSWORD, client_ip=ip, now=NOW)
    owner = remember(store.verify_registration(EMAIL, code, device_id=DEVICE, client_ip=ip, now=NOW), "reg")
    assert store.start_registration(EMAIL, PASSWORD, client_ip=ip, now=NOW) == ("existing", None)
    with pytest.raises(CloudAuthError):
        store.login(EMAIL, WRONG_PASSWORD, device_id=DEVICE, client_ip=ip, now=NOW)
    remember(store.login(EMAIL, PASSWORD, device_id="second-pc-00002", client_ip=ip, now=NOW), "login")
    uid = owner["user"]["id"]
    issued = store.create_pairing_code(uid, owner["sessionId"], client_ip=ip, now=NOW)
    paired = remember(store.redeem_pairing_code(issued["code"], device_id="third-pc-000003", client_ip=ip, now=NOW), "pair")
    principal = CloudPrincipal(kind="owner", user_id=uid, session_id=owner["sessionId"])
    rotated = store.rotate_session(principal, client_ip=ip, now=NOW)
    assert rotated is not None
    names[rotated["sessionId"]] = "S-rot"
    store.revoke_session(uid, rotated["sessionId"], client_ip=ip, now=NOW)
    store.rotate_machine(
        CloudPrincipal(kind="machine", user_id=uid, machine_id=paired["machine"]["id"]),
        paired["machineToken"],
        client_ip=ip,
        now=NOW,
    )
    store.rename_machine(uid, paired["machine"]["id"], "Renamed", client_ip=ip, now=NOW)
    store.request_password_reset(EMAIL, client_ip=ip, now=NOW)
    with pytest.raises(CloudAuthError):
        store.change_password(uid, WRONG_PASSWORD, NEW_PASSWORD, client_ip=ip, now=NOW)
    store.change_password(uid, PASSWORD, NEW_PASSWORD, current_session_id=owner["sessionId"], client_ip=ip, now=NOW)
    _, email_code = store.request_email_change(uid, NEW_PASSWORD, "moved@example.com", client_ip=ip, now=NOW)
    store.confirm_email_change(uid, email_code, client_ip=ip, now=NOW)
    store.revoke_machine(uid, paired["machine"]["id"], client_ip=ip, now=NOW)
    with pytest.raises(CloudAuthError):
        store.delete_account(uid, WRONG_PASSWORD, client_ip=ip, now=NOW)
    store.delete_account(uid, NEW_PASSWORD, client_ip=ip, now=NOW)

    assert _audit_trail(store, names) == EXPECTED_AUDIT_TRAIL


def test_a_redeemed_pairing_code_is_spent_on_its_machine_and_opens_a_device_session(tmp_path) -> None:
    store = CloudAuthStore(tmp_path / "auth.db")
    _, code = store.start_registration(EMAIL, PASSWORD, now=NOW)
    owner = store.verify_registration(EMAIL, code, device_id=DEVICE, now=NOW)
    issued = store.create_pairing_code(owner["user"]["id"], owner["sessionId"], now=NOW)
    paired = store.redeem_pairing_code(issued["code"], device_id="third-pc-000003", now=NOW)
    machine_id = paired["machine"]["id"]
    with closing(sqlite3.connect(store.path)) as conn:
        spent = conn.execute("SELECT consumed_at, consumed_machine_id FROM device_pairing_codes").fetchall()
        session = conn.execute(
            "SELECT machine_id, password_authenticated FROM user_sessions WHERE id=?", (paired["sessionId"],)
        ).fetchone()
    assert spent == [("2026-11-28T12:00:00Z", machine_id)]
    assert session == (machine_id, 0)
    with pytest.raises(CloudAuthError) as again:
        store.redeem_pairing_code(issued["code"], device_id="fourth-pc-00004", now=NOW)
    assert again.value.status_code == 401


# Recorded from the code before the shared audit helpers; the same scenario above produces it.
EXPECTED_AUDIT_TRAIL: list[tuple] = [
    (None, 'unauthenticated', None, 'account.register_start', '<hash>', 'success', '198.51.100.9'),
    (None, 'unauthenticated', None, 'account.register_conflict', '<hash>', 'ignored', '198.51.100.9'),
    (None, 'unauthenticated', None, 'account.register_start', '<hash>', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'account.register', 'UID', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'machine.register', 'M-reg', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'session.create', 'S-reg', 'success', '198.51.100.9'),
    ('UID', 'unauthenticated', None, 'account.register_duplicate', 'UID', 'ignored', '198.51.100.9'),
    ('UID', 'unauthenticated', None, 'login', 'UID', 'failure', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'machine.register', 'M-login', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'session.create', 'S-login', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'login', 'UID', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'pairing_code.create', 'UID', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'machine.register', 'M-pair', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'session.create', 'S-pair', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'pairing_code.redeem', 'M-pair', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'session.revoke', 'S-reg', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'session.create', 'S-rot', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'session.revoke', 'S-rot', 'success', '198.51.100.9'),
    ('UID', 'machine', 'M-pair', 'machine.rotate', 'M-pair', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'machine.rename', 'M-pair', 'success', '198.51.100.9'),
    ('UID', 'unauthenticated', None, 'account.password_reset_request', 'UID', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'account.password_change', 'UID', 'failure', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'account.password_change', 'UID', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'account.email_change_request', 'UID', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'account.email_set', 'UID', 'success', '198.51.100.9'),
    ('UID', 'owner', 'UID', 'machine.revoke', 'M-pair', 'success', '198.51.100.9'),
    (None, 'owner', 'UID', 'account.delete', 'UID', 'success', '198.51.100.9'),
]


# -- Headers, hub info, 404 and spend windows shared by the local and cloud apps ---------


SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "x-frame-options": "DENY",
    "content-security-policy": (
        "default-src 'none'; base-uri 'none'; form-action 'none'; object-src 'none'; frame-ancestors 'none'"
    ),
}


def _assert_security_headers(response) -> None:
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value, name


def _local_client(tmp_path):
    from spend_app.api import create_app
    from spend_app.db import initialize
    from tests_spend.local_client_fixture import local_client
    from tests_spend.test_api import make_settings

    database = tmp_path / "spend.db"
    initialize(database)
    app = create_app(make_settings(database), enable_scheduler=False)
    return local_client(app, database)


def test_cloud_answers_while_draining_with_security_headers_and_a_retry_hint(tmp_path) -> None:
    app, _store, _mailer = _cloud(tmp_path)
    client = _client(app, HOME)
    app.state.begin_drain()
    resp = client.get("/api/spend/summary")
    assert (resp.status_code, resp.json()) == (503, {"status": "draining", "mode": "cloud"})
    assert resp.headers["retry-after"] == "5"
    assert resp.headers["cache-control"] == "no-store"
    _assert_security_headers(resp)


def test_hub_info_names_the_mode_only_in_the_cloud(tmp_path) -> None:
    app, _store, _mailer = _cloud(tmp_path)
    cloud = _client(app, HOME).get("/api/hub/info")
    assert cloud.json() == {"service": "burnrate", "protocolVersion": 2, "mode": "cloud"}
    local = _local_client(tmp_path).get("/api/hub/info")
    assert local.json() == {"service": "burnrate", "protocolVersion": 2}
    for resp in (cloud, local):
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["x-burnrate-protocol"] == "2"
        _assert_security_headers(resp)


def test_security_headers_and_no_store_apply_the_same_way_in_both_apps(tmp_path) -> None:
    app, _store, _mailer = _cloud(tmp_path)
    for client in (_client(app, HOME), _local_client(tmp_path)):
        health = client.get("/healthz")
        _assert_security_headers(health)
        assert "cache-control" not in health.headers
        api = client.get("/api/hub/info")
        assert api.headers["cache-control"] == "no-store"


def test_unknown_pages_get_the_coded_404_and_unknown_api_paths_keep_the_default(tmp_path) -> None:
    app, _store, mailer = _cloud(tmp_path)
    owner = _register(app, mailer, EMAIL, PASSWORD)
    cloud = _client(app, HOME)
    cloud.headers["Authorization"] = f"Bearer {owner['sessionToken']}"
    for client in (cloud, _local_client(tmp_path)):
        page = client.get("/no-such-page")
        assert (page.status_code, page.json()["error"]["code"]) == (404, "REQ-404")
        api = client.get("/api/no-such-route")
        assert api.status_code == 404
        assert api.json() == {"detail": "Not Found"}


def test_unsupported_spend_windows_are_a_400_in_both_apps(tmp_path) -> None:
    app, _store, mailer = _cloud(tmp_path)
    owner = _register(app, mailer, EMAIL, PASSWORD)
    cloud = _client(app, HOME)
    cloud_headers = {**HEADERS, "Authorization": f"Bearer {owner['sessionToken']}"}
    for client, headers in ((cloud, cloud_headers), (_local_client(tmp_path), {})):
        for path in ("/api/spend/summary", "/api/spend/entity?kind=tool&key=x"):
            bad = client.get(f"{path}{'&' if '?' in path else '?'}window=fortnight", headers=headers)
            assert (bad.status_code, bad.json()) == (400, {"detail": "unsupported spend window"})


# -- Pairing redeem under a race and under a fault ---------------------------------------


def _counts(store: CloudAuthStore) -> dict[str, list]:
    with closing(sqlite3.connect(store.path)) as conn:
        return {
            "machines": conn.execute("SELECT id FROM user_machines ORDER BY id").fetchall(),
            "sessions": conn.execute("SELECT id FROM user_sessions ORDER BY id").fetchall(),
            "codes": conn.execute("SELECT consumed_at, consumed_machine_id FROM device_pairing_codes").fetchall(),
            "audit": conn.execute("SELECT id, action, target FROM cloud_audit ORDER BY id").fetchall(),
        }


def _owner_with_pairing_code(tmp_path) -> tuple[CloudAuthStore, str]:
    store = CloudAuthStore(tmp_path / "auth.db")
    _, code = store.start_registration(EMAIL, PASSWORD, now=NOW)
    owner = store.verify_registration(EMAIL, code, device_id=DEVICE, now=NOW)
    issued = store.create_pairing_code(owner["user"]["id"], owner["sessionId"], now=NOW)
    return store, issued["code"]


def test_two_racing_redeems_of_one_code_let_exactly_one_through(tmp_path) -> None:
    store, code = _owner_with_pairing_code(tmp_path)
    before = _counts(store)
    # Separate store objects over the same file: separate connections, as two workers would have.
    stores = [CloudAuthStore(store.path), CloudAuthStore(store.path)]
    barrier = threading.Barrier(2)
    outcomes: list = [None, None]

    def redeem(slot: int) -> None:
        barrier.wait()
        try:
            outcomes[slot] = stores[slot].redeem_pairing_code(
                code, device_id=f"racing-pc-{slot:06d}", client_ip="198.51.100.9", now=NOW
            )
        except CloudAuthError as exc:
            outcomes[slot] = exc

    threads = [threading.Thread(target=redeem, args=(slot,)) for slot in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    winners = [o for o in outcomes if isinstance(o, dict)]
    losers = [o for o in outcomes if isinstance(o, CloudAuthError)]
    assert len(winners) == 1 and len(losers) == 1, outcomes
    assert (losers[0].code, losers[0].status_code) == ("AUTH-108", 401)

    after = _counts(store)
    machine_id = winners[0]["machine"]["id"]
    assert len(after["machines"]) == len(before["machines"]) + 1
    assert len(after["sessions"]) == len(before["sessions"]) + 1
    assert after["codes"] == [("2026-11-28T12:00:00Z", machine_id)]
    redeems = [row for row in after["audit"] if row[1] == "pairing_code.redeem"]
    assert [row[2] for row in redeems] == [machine_id]


def test_a_failure_after_the_machine_is_registered_leaves_a_pairing_redeem_undone(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, code = _owner_with_pairing_code(tmp_path)
    before = _counts(store)

    def explode(*_args, **_kwargs):
        raise RuntimeError("session store failed")

    monkeypatch.setattr(CloudAuthStore, "_issue_session", explode)
    with pytest.raises(RuntimeError, match="session store failed"):
        store.redeem_pairing_code(code, device_id="faulty-pc-000009", client_ip="198.51.100.9", now=NOW)
    monkeypatch.undo()

    # Nothing persisted: no machine, no session, the code unspent, the audit as it was.
    assert _counts(store) == before
    assert before["codes"] == [(None, None)]
    # And the same code still works afterwards.
    paired = store.redeem_pairing_code(code, device_id="faulty-pc-000009", now=NOW)
    assert paired["machine"]["id"]
