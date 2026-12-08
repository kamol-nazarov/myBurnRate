"""Cloud mode: lockouts on the public sign-in endpoints, over HTTP (audit finding T10a-2).

Repeated wrong passwords, sign-up codes, pairing codes and reset codes must end in
``429 AUTH-102``, and a locked-out caller must stay locked out, whatever they send, until
the lockout is over. Also the password reset that disconnects every computer.

The throttles read the time through ``spend_app.auth_throttle``. The tests give that module
a clock they move by hand, so none of them waits for a lockout to pass. The app's own clock
is pinned separately, which is why a code issued before a lockout is still valid after it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from spend_app import auth_throttle
from tests_spend.memory_email_sender import MemoryEmailSender
from tests_spend.test_cloud_auth_hardening import (
    EMAIL,
    HEADERS,
    NEW_PASSWORD,
    NOBODY,
    OTHER_PASSWORD,
    PASSWORD,
    WRONG_PASSWORD,
    _client,
    _cloud,
    _confirm_reset,
    _login,
    _mailed_code,
    _query,
    _register,
    _request_reset,
    _start_signup,
    _verify_signup,
)
from tests_spend.test_cloud_paired_device_limits import (
    EVENT_TOKENS,
    _active_machine_ids,
    _bearer,
    _me_status,
    _pair,
    _push,
)

# The limits spend_app/cloud/router.py gives its throttles. It does not export them.
LOGIN_FAILURES = 5  # wrong passwords for one email from one address
CODE_FAILURES = 10  # wrong sign-up, pairing or reset codes
LOCKOUT_SECONDS = 15 * 60
RESET_LOCKOUT_SECONDS = 60 * 60  # wrong reset codes also lock the email for an hour

HOME = "203.0.113.10"
GUESSER = "198.51.100.7"
ELSEWHERE = "192.0.2.44"
OTHER_EMAIL = "other@example.com"


class _Clock:
    """A monotonic clock that only moves when a test moves it."""

    def __init__(self) -> None:
        self.seconds = 1_000.0

    def monotonic(self) -> float:
        return self.seconds

    def advance(self, seconds: float) -> None:
        self.seconds += seconds


@pytest.fixture
def throttle_clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """Stand in for the ``time`` module the throttles read, and for nothing else."""
    clock = _Clock()
    monkeypatch.setattr(auth_throttle, "time", clock)
    return clock


def _assert_locked_out(resp, lockout: int = LOCKOUT_SECONDS) -> int:
    """Check a lockout answer and return how long it tells the caller to wait."""
    assert resp.status_code == 429, resp.text
    error = resp.json()["error"]
    assert error["code"] == "AUTH-102"
    wait = int(resp.headers["Retry-After"])
    assert error["retryAfter"] == wait
    # Whole seconds, rounded up.
    assert 0 < wait <= lockout + 1
    return wait


def _refusals(answers: list) -> list[tuple[int, str]]:
    return [(resp.status_code, resp.json()["error"]["code"]) for resp in answers]


def _wrong_code(real: str) -> str:
    """A well-formed 6-digit code that is certainly not ``real``."""
    return f"{(int(real) + 1) % 1_000_000:06d}"


def _wrong_pairing_code(real: str) -> str:
    """A well-formed pairing code that is certainly not ``real``."""
    return ("3" if real[0] == "2" else "2") + real[1:]


def _redeem(client: TestClient, code: str):
    body = {"code": code, "computerName": "Laptop", "deviceId": "owner-pc-00002"}
    return client.post("/api/cloud/pair", json=body, headers=HEADERS)


def _reset_and_disconnect(client: TestClient, mailer: MemoryEmailSender):
    """Reset EMAIL's password to NEW_PASSWORD, asking to disconnect every computer."""
    assert _request_reset(client, EMAIL).status_code == 202
    body = {
        "email": EMAIL,
        "code": _mailed_code(mailer, EMAIL, "password_reset"),
        "newPassword": NEW_PASSWORD,
        "disconnectDevices": True,
    }
    return client.post("/api/cloud/password-reset/confirm", json=body, headers=HEADERS)


def _computers_in_usage_report(client: TestClient, session_token: str) -> set[str]:
    """The computers the account's usage report offers, read from its synced database."""
    resp = client.get("/api/spend/usage?period=all", headers=_bearer(session_token))
    assert resp.status_code == 200, resp.text
    return {item["id"] for item in resp.json()["machines"] if not item["isLocal"]}


def test_wrong_passwords_lock_login_for_that_address_and_email(
    tmp_path: Path, throttle_clock: _Clock
) -> None:
    app, store, mailer = _cloud(tmp_path)
    uid = _register(app, mailer, EMAIL, PASSWORD)["user"]["id"]
    guesser = _client(app, GUESSER)

    answers = [_login(guesser, EMAIL, WRONG_PASSWORD) for _ in range(LOGIN_FAILURES)]
    wrong_password = (401, "AUTH-101")
    locked = (429, "AUTH-102")
    assert _refusals(answers) == [wrong_password] * (LOGIN_FAILURES - 1) + [locked]
    told_to_wait = _assert_locked_out(answers[-1])

    # Locked out: the right password is refused as well, and nobody is signed in.
    _assert_locked_out(_login(guesser, EMAIL, PASSWORD))
    assert len(store.list_sessions(uid)) == 1

    # The lock is for that address and that email. The owner signs in from elsewhere,
    # and the same address gets the ordinary answer for another email.
    assert _login(_client(app, ELSEWHERE), EMAIL, PASSWORD).status_code == 200
    assert _refusals([_login(guesser, NOBODY, WRONG_PASSWORD)]) == [wrong_password]

    throttle_clock.advance(LOCKOUT_SECONDS - 60)
    assert _assert_locked_out(_login(guesser, EMAIL, PASSWORD)) < told_to_wait
    throttle_clock.advance(61)
    assert _login(guesser, EMAIL, PASSWORD).status_code == 200


def test_wrong_signup_codes_lock_verification_even_for_a_fresh_code(
    tmp_path: Path, throttle_clock: _Clock
) -> None:
    app, store, mailer = _cloud(tmp_path)
    visitor = _client(app, GUESSER)
    assert _start_signup(visitor, EMAIL, PASSWORD).status_code == 202
    wrong = _wrong_code(_mailed_code(mailer, EMAIL, "register_verify"))

    answers = [_verify_signup(visitor, EMAIL, wrong) for _ in range(CODE_FAILURES)]
    wrong_code = (401, "AUTH-108")
    locked = (429, "AUTH-102")
    assert _refusals(answers) == [wrong_code] * (CODE_FAILURES - 1) + [locked]
    _assert_locked_out(answers[-1])

    # Asking for a new code does not lift the lock. The right code is refused, and no
    # account exists.
    assert _start_signup(visitor, EMAIL, PASSWORD).status_code == 202
    fresh = _mailed_code(mailer, EMAIL, "register_verify")
    _assert_locked_out(_verify_signup(visitor, EMAIL, fresh))
    assert _query(store, "SELECT COUNT(*) FROM users") == [(0,)]
    assert _login(_client(app, ELSEWHERE), EMAIL, PASSWORD).status_code == 401

    throttle_clock.advance(LOCKOUT_SECONDS - 60)
    _assert_locked_out(_verify_signup(visitor, EMAIL, fresh))
    throttle_clock.advance(61)
    verified = _verify_signup(visitor, EMAIL, fresh)
    assert verified.status_code == 200, verified.text
    assert _query(store, "SELECT email FROM users") == [(EMAIL,)]
    assert _me_status(visitor, verified.json()["sessionToken"]) == 200


def test_wrong_pairing_codes_lock_the_address_even_for_the_real_code(
    tmp_path: Path, throttle_clock: _Clock
) -> None:
    app, _store, mailer = _cloud(tmp_path)
    owner = _register(app, mailer, EMAIL, PASSWORD)
    home, guesser = _client(app, HOME), _client(app, GUESSER)
    session, desk_id = owner["sessionToken"], owner["machine"]["id"]
    issued = home.post("/api/cloud/pairing-code", json={}, headers=_bearer(session))
    assert issued.status_code == 200, issued.text
    code = issued.json()["code"]
    wrong = _wrong_pairing_code(code)

    answers = [_redeem(guesser, wrong) for _ in range(CODE_FAILURES)]
    wrong_code = (401, "AUTH-108")
    locked = (429, "AUTH-102")
    assert _refusals(answers) == [wrong_code] * (CODE_FAILURES - 1) + [locked]
    _assert_locked_out(answers[-1])

    # Locked out: the real code is refused as well. It is not used up, and no
    # computer joins the account.
    _assert_locked_out(_redeem(guesser, code))
    assert _active_machine_ids(home, session) == {desk_id}
    # The lock is per address: another one gets the ordinary answer for a wrong code.
    assert _refusals([_redeem(_client(app, ELSEWHERE), wrong)]) == [wrong_code]

    throttle_clock.advance(LOCKOUT_SECONDS - 60)
    _assert_locked_out(_redeem(guesser, code))
    throttle_clock.advance(61)
    paired = _redeem(guesser, code)
    assert paired.status_code == 200, paired.text
    both = {desk_id, paired.json()["machine"]["id"]}
    assert _active_machine_ids(home, session) == both


def test_wrong_reset_codes_lock_the_address_and_change_nothing(
    tmp_path: Path, throttle_clock: _Clock
) -> None:
    app, _store, mailer = _cloud(tmp_path)
    owner = _register(app, mailer, EMAIL, PASSWORD)
    home, guesser = _client(app, HOME), _client(app, GUESSER)
    assert _request_reset(guesser, EMAIL).status_code == 202
    wrong = _wrong_code(_mailed_code(mailer, EMAIL, "password_reset"))

    def guess():
        return _confirm_reset(guesser, EMAIL, wrong, NEW_PASSWORD)

    answers = [guess() for _ in range(CODE_FAILURES)]
    wrong_code = (401, "AUTH-108")
    locked = (429, "AUTH-102")
    assert _refusals(answers) == [wrong_code] * (CODE_FAILURES - 1) + [locked]
    _assert_locked_out(answers[-1], RESET_LOCKOUT_SECONDS)

    # Locked out: the next try from that address is turned away too, now and when
    # the fifteen minutes are almost over.
    _assert_locked_out(guess())
    throttle_clock.advance(LOCKOUT_SECONDS - 60)
    _assert_locked_out(guess())

    # The password is unchanged and the owner was never signed out.
    assert _me_status(home, owner["sessionToken"]) == 200
    assert _login(home, EMAIL, NEW_PASSWORD).status_code == 401
    assert _login(home, EMAIL, PASSWORD).status_code == 200


def test_password_reset_can_disconnect_every_computer_on_the_account(
    tmp_path: Path,
) -> None:
    app, _store, mailer = _cloud(tmp_path)
    client = _client(app, HOME)
    desktop = _register(app, mailer, EMAIL, PASSWORD)
    other = _register(app, mailer, OTHER_EMAIL, OTHER_PASSWORD)
    laptop = _pair(client, desktop, "Laptop", "owner-pc-00002")
    desk_id, laptop_id = desktop["machine"]["id"], laptop["machine"]["id"]
    for signed_in, count in ((desktop, 2), (laptop, 3), (other, 1)):
        pushed = _push(client, signed_in["machineToken"], "evt", count)
        assert pushed.status_code == 200 and pushed.json()["eventsWritten"] == count
    before = _computers_in_usage_report(client, desktop["sessionToken"])
    assert before == {desk_id, laptop_id}

    done = _reset_and_disconnect(client, mailer)
    assert done.status_code == 200, done.text
    result = {"ok": True, "email": EMAIL, "revokedSessions": 2, "revokedDevices": 2}
    assert done.json() == result
    told = mailer.last(to=EMAIL, tag="password_changed")
    assert told is not None and "disconnected" in told.text

    # Every session is signed out and every computer has stopped syncing.
    for signed_in in (desktop, laptop):
        assert _me_status(client, signed_in["sessionToken"]) == 401
        assert _push(client, signed_in["machineToken"], "late", 1).status_code == 401

    # Only the new password signs in. That connects this computer afresh, and the
    # disconnected ones are gone from the account's computers and its usage report.
    assert _login(client, EMAIL, PASSWORD).status_code == 401
    back = _login(client, EMAIL, NEW_PASSWORD)
    assert back.status_code == 200, back.text
    session, new_id = back.json()["sessionToken"], back.json()["machine"]["id"]
    assert new_id not in {desk_id, laptop_id}
    assert _active_machine_ids(client, session) == {new_id}
    assert _computers_in_usage_report(client, session) == {new_id}
    # The usage they had synced is kept.
    usage = client.get("/api/spend/usage?period=all", headers=_bearer(session))
    assert usage.json()["total"]["tokens"] == 5 * EVENT_TOKENS

    # The other account is as it was.
    theirs = other["sessionToken"]
    assert _me_status(client, theirs) == 200
    assert _push(client, other["machineToken"], "more", 1).status_code == 200
    assert _computers_in_usage_report(client, theirs) == {other["machine"]["id"]}


def test_disconnecting_reset_works_when_the_accounts_database_is_missing(
    tmp_path: Path,
) -> None:
    app, _store, mailer = _cloud(tmp_path)
    client = _client(app, HOME)
    owner = _register(app, mailer, EMAIL, PASSWORD)
    uid, tenants = owner["user"]["id"], app.state.tenant_manager
    # The account outlived its usage database, as after a restore that lost the folder.
    assert tenants.delete_user_storage(uid) is True

    done = _reset_and_disconnect(client, mailer)
    assert done.status_code == 200, done.text
    result = {"ok": True, "email": EMAIL, "revokedSessions": 1, "revokedDevices": 1}
    assert done.json() == result
    assert _me_status(client, owner["sessionToken"]) == 401
    assert _push(client, owner["machineToken"], "late", 1).status_code == 401

    # The new password signs in, and signing in gives the account a database again.
    back = _login(client, EMAIL, NEW_PASSWORD)
    assert back.status_code == 200, back.text
    assert tenants.existing_user_db(uid).is_file()
    assert _push(client, back.json()["machineToken"], "evt", 1).status_code == 200
