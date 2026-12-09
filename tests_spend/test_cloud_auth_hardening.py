"""Cloud sign-up, password-reset and login hardening (audit findings T5c-1, T5c-2, T5c-3).

Everything runs against a throwaway cloud root under ``tmp_path`` with an in-memory email
sender. Store-level tests pass ``now`` explicitly; route-level tests pin the app's clock.
"""

from __future__ import annotations

import itertools
import re
import sqlite3
import threading
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from spend_app import setup_wizard
from spend_app.cloud import auth_store as auth_store_mod
from spend_app.cloud.app import create_cloud_app
from spend_app.cloud.auth_store import (
    OTP_MAX_ATTEMPTS,
    RESET_CODES_PER_DAY,
    RESET_CODES_PER_HOUR,
    RESET_FAILURES_PER_DAY,
    RESET_FAILURES_PER_HOUR,
    CloudAuthError,
    CloudAuthStore,
)
from tests_spend.memory_email_sender import MemoryEmailSender
from spend_app.cloud.router import LOGIN_ATTEMPTS_PER_ADDRESS
from spend_app.cloud.tenant import TenantManager
from spend_app.config import ROOT, Settings

HEADERS = {"X-BURNRATE-Request": "1", "Content-Type": "application/json"}
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
EMAIL = "owner@example.com"
NOBODY = "nobody@example.com"
PASSWORD = "original-password-123"
OTHER_PASSWORD = "another-password-456"
NEW_PASSWORD = "brand-new-password-789"
WRONG_PASSWORD = "wrong-password-123"
DEVICE = "owner-pc-00001"
WRONG_CODES = ("000001", "000002", "000003", "000004", "000005")


def _cloud(root: Path, *, now: datetime = NOW, mailer: MemoryEmailSender | None = None):
    """Build a cloud app over ``root``; a second call on the same root is a restart."""
    cloud_root = root / "cloud"
    store = CloudAuthStore(cloud_root / "auth.db")
    mailer = mailer or MemoryEmailSender()
    settings = Settings(
        database_path=root / "unused.db",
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
        tenant_manager=TenantManager(cloud_root),
        email_sender=mailer,
        now=now,
        enable_purge_loop=False,
    )
    return app, store, mailer


def _client(app, address: str) -> TestClient:
    return TestClient(app, client=(address, 50000))


def _mailed_code(mailer: MemoryEmailSender, to: str, tag: str) -> str:
    message = mailer.last(to=to, tag=tag)
    assert message is not None, f"no {tag} email for {to}"
    found = re.search(r"\b(\d{6})\b", message.text)
    assert found is not None
    return found.group(1)


def _mail_count(mailer: MemoryEmailSender, tag: str) -> int:
    return sum(1 for message in mailer.sent if message.tag == tag)


def _start_signup(client: TestClient, email: str, password: str):
    body = {"email": email, "password": password}
    return client.post("/api/cloud/register", json=body, headers=HEADERS)


def _verify_signup(client: TestClient, email: str, code: str, device: str = DEVICE):
    body = {"email": email, "code": code, "computerName": "PC", "deviceId": device}
    return client.post("/api/cloud/register/verify", json=body, headers=HEADERS)


def _register(app, mailer: MemoryEmailSender, email: str, password: str) -> dict:
    client = _client(app, "203.0.113.10")
    started = _start_signup(client, email, password)
    assert started.status_code == 202, started.text
    code = _mailed_code(mailer, email, "register_verify")
    verified = _verify_signup(client, email, code)
    assert verified.status_code == 200, verified.text
    return verified.json()


def _login(client: TestClient, email: str, password: str, device: str = DEVICE):
    body = {
        "email": email,
        "password": password,
        "computerName": "PC",
        "deviceId": device,
    }
    return client.post("/api/cloud/login", json=body, headers=HEADERS)


def _request_reset(client: TestClient, email: str):
    body = {"email": email}
    return client.post("/api/cloud/password-reset/request", json=body, headers=HEADERS)


def _confirm_reset(client: TestClient, email: str, code: str, new_password: str):
    body = {"email": email, "code": code, "newPassword": new_password}
    return client.post("/api/cloud/password-reset/confirm", json=body, headers=HEADERS)


def _at(minutes: float) -> datetime:
    return NOW + timedelta(minutes=minutes)


def _signed_up(store: CloudAuthStore) -> dict:
    _, code = store.start_registration(EMAIL, PASSWORD, now=NOW)
    assert code is not None
    return store.verify_registration(EMAIL, code, device_id=DEVICE, now=NOW)


def _sign_in(store: CloudAuthStore, password: str, minutes: float) -> dict:
    return store.login(EMAIL, password, device_id=DEVICE, now=_at(minutes))


def _query(store: CloudAuthStore, sql: str) -> list[tuple]:
    with closing(sqlite3.connect(store.path)) as conn:
        return conn.execute(sql).fetchall()


def _guesses_checked(store: CloudAuthStore) -> int:
    """Wrong reset codes that were really compared against a stored code."""
    rows = _query(
        store,
        "SELECT COALESCE(SUM(attempts), 0) FROM email_otps "
        "WHERE purpose='password_reset'",
    )
    return int(rows[0][0])


def _write_lock_is_free(db_path: Path) -> bool:
    """True when another connection could start a write on auth.db without waiting."""
    conn = sqlite3.connect(db_path, timeout=0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=0")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def _spy_on_password_hashing(monkeypatch, store: CloudAuthStore) -> list[bool]:
    """Record, for every password hash the store runs, whether the write lock was free."""
    lock_was_free: list[bool] = []
    for name in ("_hash_password", "_verify_password"):
        real = getattr(auth_store_mod, name)

        def spy(*args, _real=real, **kwargs):
            lock_was_free.append(_write_lock_is_free(store.path))
            return _real(*args, **kwargs)

        monkeypatch.setattr(auth_store_mod, name, spy)
    return lock_was_free


@pytest.fixture
def distinct_codes(monkeypatch):
    """Issue 500000, 500001, ... so a wrong guess in a test is never right by chance."""
    counter = itertools.count(500000)
    monkeypatch.setattr(auth_store_mod, "_new_otp", lambda: f"{next(counter):06d}")


# -- T5c-2: sign-up -----------------------------------------------------------


def test_second_signup_for_a_pending_email_cannot_replace_the_password(tmp_path):
    app, _store, mailer = _cloud(tmp_path)
    victim, attacker = _client(app, "203.0.113.10"), _client(app, "198.51.100.77")
    email = "victim@example.com"

    assert _start_signup(victim, email, PASSWORD).status_code == 202
    victims_code = _mailed_code(mailer, email, "register_verify")

    second = _start_signup(attacker, email, OTHER_PASSWORD)
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "AUTH-102"
    assert 0 < int(second.headers["Retry-After"]) <= 15 * 60
    # The refused request did not get a code of its own.
    assert _mail_count(mailer, "register_verify") == 1

    verified = _verify_signup(victim, email, victims_code, "victim-pc-0001")
    assert verified.status_code == 200, verified.text

    as_attacker = _login(attacker, email, OTHER_PASSWORD, "attacker-pc-01")
    assert as_attacker.status_code == 401
    assert _login(victim, email, PASSWORD, "victim-pc-0001").status_code == 200


def test_same_password_resend_gets_a_new_code_and_a_new_quarter_hour(
    tmp_path, distinct_codes
):
    store = CloudAuthStore(tmp_path / "auth.db")
    _, first = store.start_registration(EMAIL, PASSWORD, now=_at(0))
    state, second = store.start_registration("Owner@Example.com", PASSWORD, now=_at(10))
    assert state == "pending"
    assert second is not None and second != first

    with pytest.raises(CloudAuthError):
        store.verify_registration(EMAIL, first, now=_at(11))
    store.verify_registration(EMAIL, second, device_id=DEVICE, now=_at(24))
    assert _sign_in(store, PASSWORD, 25)["user"]["email"] == EMAIL


def test_burning_the_code_does_not_free_the_email_for_another_password(
    tmp_path, distinct_codes
):
    store = CloudAuthStore(tmp_path / "auth.db")
    _, code = store.start_registration(EMAIL, PASSWORD, now=_at(0))
    for _ in range(OTP_MAX_ATTEMPTS):
        with pytest.raises(CloudAuthError):
            store.verify_registration(EMAIL, "000000", now=_at(1))
    with pytest.raises(CloudAuthError):
        store.verify_registration(EMAIL, code, now=_at(1))

    # The wrong guesses killed the code but not the reservation.
    with pytest.raises(CloudAuthError) as refused:
        store.start_registration(EMAIL, OTHER_PASSWORD, now=_at(2))
    assert (refused.value.code, refused.value.status_code) == ("AUTH-102", 429)
    assert refused.value.retry_after == 13 * 60

    state, fresh = store.start_registration(EMAIL, PASSWORD, now=_at(3))
    assert state == "pending" and fresh is not None
    store.verify_registration(EMAIL, fresh, device_id=DEVICE, now=_at(4))
    assert _sign_in(store, PASSWORD, 5)["user"]["email"] == EMAIL
    with pytest.raises(CloudAuthError):
        _sign_in(store, OTHER_PASSWORD, 5)


def test_another_password_can_sign_up_once_the_pending_one_expires(
    tmp_path, distinct_codes
):
    store = CloudAuthStore(tmp_path / "auth.db")
    store.start_registration(EMAIL, PASSWORD, now=_at(0))
    with pytest.raises(CloudAuthError):
        store.start_registration(EMAIL, OTHER_PASSWORD, now=_at(14.9))

    state, code = store.start_registration(EMAIL, OTHER_PASSWORD, now=_at(15))
    assert state == "pending" and code is not None
    store.verify_registration(EMAIL, code, device_id=DEVICE, now=_at(16))
    assert _sign_in(store, OTHER_PASSWORD, 17)["user"]["email"] == EMAIL
    with pytest.raises(CloudAuthError):
        _sign_in(store, PASSWORD, 17)


def test_signup_hashes_the_password_once_and_outside_the_write_lock(
    tmp_path, monkeypatch
):
    store = CloudAuthStore(tmp_path / "auth.db")
    lock_was_free = _spy_on_password_hashing(monkeypatch, store)

    store.start_registration(EMAIL, PASSWORD, now=_at(0))  # new
    store.start_registration(EMAIL, PASSWORD, now=_at(1))  # resend
    with pytest.raises(CloudAuthError):
        store.start_registration(EMAIL, OTHER_PASSWORD, now=_at(2))  # refused

    assert lock_was_free == [True, True, True]


# -- T5c-1: login -------------------------------------------------------------


def test_login_checks_the_password_before_taking_the_write_lock(tmp_path, monkeypatch):
    store = CloudAuthStore(tmp_path / "auth.db")
    _signed_up(store)
    lock_was_free = _spy_on_password_hashing(monkeypatch, store)

    with pytest.raises(CloudAuthError):
        store.login(NOBODY, WRONG_PASSWORD, now=_at(1))
    with pytest.raises(CloudAuthError):
        _sign_in(store, WRONG_PASSWORD, 1)
    assert _sign_in(store, PASSWORD, 1)["sessionToken"]
    with pytest.raises(CloudAuthError):
        store.login("not-an-email", WRONG_PASSWORD, now=_at(1))

    assert lock_was_free == [True, True, True, True]


def test_concurrent_bad_logins_hash_side_by_side(tmp_path, monkeypatch):
    store = CloudAuthStore(tmp_path / "auth.db")
    attempts = 8
    unrelated_write_could_start: list[bool] = []

    def probe_write_lock() -> None:
        unrelated_write_could_start.append(_write_lock_is_free(store.path))

    # Every attempt must be inside the password hash at the same moment. That cannot
    # happen while the hash runs under auth.db's write lock; the barrier then breaks.
    # The timeout only bounds that failure, so it is generous for a loaded machine.
    all_hashing = threading.Barrier(attempts, action=probe_write_lock, timeout=60)
    real_verify = auth_store_mod._verify_password

    def gated_verify(*args, **kwargs):
        all_hashing.wait()
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(auth_store_mod, "_verify_password", gated_verify)
    refusals: list[str] = []

    def bad_login(index: int) -> None:
        try:
            store.login(f"nobody{index}@example.com", WRONG_PASSWORD, now=_at(1))
        except CloudAuthError as refused:
            refusals.append(refused.code)

    threads = [threading.Thread(target=bad_login, args=(i,)) for i in range(attempts)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert not all_hashing.broken
    assert refusals == ["AUTH-101"] * attempts
    assert unrelated_write_could_start == [True]


def test_login_is_refused_when_the_password_changes_mid_check(tmp_path, monkeypatch):
    store = CloudAuthStore(tmp_path / "auth.db")
    _signed_up(store)
    sessions_before = _query(store, "SELECT COUNT(*) FROM user_sessions")
    real_verify = auth_store_mod._verify_password

    def verify_then_change_password(password, salt, expected, iterations):
        matched = real_verify(password, salt, expected, iterations)
        changed = setup_wizard._hash_password(NEW_PASSWORD, iterations=iterations)
        conn = sqlite3.connect(store.path, timeout=0, isolation_level=None)
        with closing(conn):
            conn.execute("UPDATE users SET salt=?, password_hash=?", changed)
        return matched

    with monkeypatch.context() as patched:
        patched.setattr(auth_store_mod, "_verify_password", verify_then_change_password)
        with pytest.raises(CloudAuthError) as refused:
            _sign_in(store, PASSWORD, 1)

    assert refused.value.code == "AUTH-101"
    assert _query(store, "SELECT COUNT(*) FROM user_sessions") == sessions_before
    assert _sign_in(store, NEW_PASSWORD, 2)["sessionToken"]


def test_failed_logins_are_audited_for_real_accounts_only(tmp_path):
    store = CloudAuthStore(tmp_path / "auth.db")
    uid = _signed_up(store)["user"]["id"]

    for email in (EMAIL, NOBODY):
        with pytest.raises(CloudAuthError):
            store.login(email, WRONG_PASSWORD, client_ip="198.51.100.7", now=_at(1))

    audited = _query(
        store, "SELECT user_id, outcome, source FROM cloud_audit WHERE action='login'"
    )
    assert audited == [(uid, "failure", "198.51.100.7")]


def test_login_attempts_are_capped_per_address_across_emails(tmp_path):
    app, _store, mailer = _cloud(tmp_path)
    _register(app, mailer, EMAIL, PASSWORD)
    flood = _client(app, "198.51.100.7")

    statuses = [
        _login(flood, f"nobody{index}@example.com", WRONG_PASSWORD).status_code
        for index in range(LOGIN_ATTEMPTS_PER_ADDRESS)
    ]
    assert statuses == [401] * LOGIN_ATTEMPTS_PER_ADDRESS

    blocked = _login(flood, EMAIL, PASSWORD)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "AUTH-102"
    assert int(blocked.headers["Retry-After"]) > 0

    assert _login(_client(app, "203.0.113.10"), EMAIL, PASSWORD).status_code == 200


def test_login_cap_counts_an_ipv6_64_as_one_address(tmp_path):
    app, _store, _mailer = _cloud(tmp_path)

    def bad_login_from(address: str) -> int:
        return _login(_client(app, address), NOBODY, WRONG_PASSWORD).status_code

    statuses = [
        bad_login_from(f"2001:db8:0:1::{index + 1:x}")
        for index in range(LOGIN_ATTEMPTS_PER_ADDRESS)
    ]
    assert statuses == [401] * LOGIN_ATTEMPTS_PER_ADDRESS

    assert bad_login_from("2001:db8:0:1:ffff::1") == 429
    assert bad_login_from("2001:db8:0:2::1") == 401


# -- T5c-3: password reset ----------------------------------------------------


def test_reset_guessing_from_many_addresses_is_cut_off_per_account(tmp_path):
    app, store, mailer = _cloud(tmp_path)
    _register(app, mailer, EMAIL, PASSWORD)
    cycles = 40
    requests: Counter[int] = Counter()
    confirms: Counter[int] = Counter()

    for index in range(cycles):
        attacker = _client(app, f"198.51.100.{index + 1}")
        requests[_request_reset(attacker, EMAIL).status_code] += 1
        real_code = _mailed_code(mailer, EMAIL, "password_reset")
        guesses = [code for code in (*WRONG_CODES, "000006") if code != real_code]
        for guess in guesses[:5]:
            answer = _confirm_reset(attacker, EMAIL, guess, OTHER_PASSWORD)
            confirms[answer.status_code] += 1

    codes_issued = _mail_count(mailer, "password_reset")
    assert codes_issued <= RESET_CODES_PER_HOUR
    assert _guesses_checked(store) <= RESET_FAILURES_PER_HOUR
    assert requests[429] >= cycles - RESET_CODES_PER_HOUR
    assert confirms[429] >= cycles * 5 - RESET_FAILURES_PER_HOUR
    assert set(requests) <= {202, 429} and set(confirms) <= {401, 429}

    owner = _client(app, "203.0.113.10")
    assert _login(owner, EMAIL, OTHER_PASSWORD).status_code == 401
    assert _login(owner, EMAIL, PASSWORD).status_code == 200

    # Once the hour has passed the real owner resets as usual. The second app is the
    # same server after a restart, so what lets the owner through is the count kept
    # in auth.db.
    later_app, _later_store, _ = _cloud(tmp_path, now=_at(61), mailer=mailer)
    owner = _client(later_app, "203.0.113.10")
    assert _request_reset(owner, EMAIL).status_code == 202
    assert _mail_count(mailer, "password_reset") == codes_issued + 1
    owners_code = _mailed_code(mailer, EMAIL, "password_reset")
    done = _confirm_reset(owner, EMAIL, owners_code, NEW_PASSWORD)
    assert done.status_code == 200, done.text
    assert _login(owner, EMAIL, NEW_PASSWORD).status_code == 200


def test_reset_caps_hold_when_the_server_restarts_between_attempts(
    tmp_path, distinct_codes
):
    app, store, mailer = _cloud(tmp_path)
    _register(app, mailer, EMAIL, PASSWORD)

    def campaign(email: str, network: str) -> list[int]:
        statuses = []
        for index in range(8):
            # A fresh app starts with empty in-memory throttles.
            fresh_app, _store, _mailer = _cloud(tmp_path, mailer=mailer)
            attacker = _client(fresh_app, f"{network}.{index + 1}")
            statuses.append(_request_reset(attacker, email).status_code)
            for guess in WRONG_CODES:
                answer = _confirm_reset(attacker, email, guess, OTHER_PASSWORD)
                statuses.append(answer.status_code)
        return statuses

    against_account = campaign(EMAIL, "198.51.100")
    assert _mail_count(mailer, "password_reset") <= RESET_CODES_PER_HOUR
    assert _guesses_checked(store) == RESET_FAILURES_PER_HOUR
    # The account-level stop answers exactly like an address with no account.
    assert against_account == campaign(NOBODY, "192.0.2")
    assert set(against_account) == {202, 401}


def test_reset_limits_answer_the_same_for_known_and_unknown_emails(
    tmp_path, distinct_codes
):
    app, _store, mailer = _cloud(tmp_path)
    _register(app, mailer, EMAIL, PASSWORD)

    def campaign(email: str, network: str) -> list[tuple]:
        seen = []
        for index in range(8):
            attacker = _client(app, f"{network}.{index + 1}")
            answers = [_request_reset(attacker, email)]
            for guess in WRONG_CODES[:3]:
                answers.append(_confirm_reset(attacker, email, guess, OTHER_PASSWORD))
            for answer in answers:
                error = answer.json().get("error", {})
                # A 429's detail carries the seconds left, which can differ by one.
                detail = error.get("detail") if answer.status_code != 429 else None
                seen.append((answer.status_code, error.get("code"), detail))
        return seen

    against_account = campaign(EMAIL, "198.51.100")
    assert against_account == campaign(NOBODY, "192.0.2")
    assert {status for status, _code, _detail in against_account} == {202, 401, 429}


def test_reset_codes_are_capped_per_account_per_hour_and_per_day(tmp_path):
    store = CloudAuthStore(tmp_path / "auth.db")
    _signed_up(store)

    def ask(minutes: float, address: str = "198.51.100.1") -> str | None:
        when = _at(minutes)
        return store.request_password_reset(EMAIL, client_ip=address, now=when)[1]

    # Hour: five codes, each asked for from a different address, then none.
    for index in range(RESET_CODES_PER_HOUR):
        assert ask(index, f"198.51.100.{index + 1}") is not None
    assert ask(30, "203.0.113.99") is None
    assert ask(59) is None
    # The first code is an hour old at minute 60: one slot opens, then it is full again.
    assert ask(60) is not None
    assert ask(60.5) is None
    # Day: ten in total, however they are spread.
    for index in range(RESET_CODES_PER_DAY - RESET_CODES_PER_HOUR - 1):
        assert ask(180 + index) is not None
    assert ask(300) is None
    assert ask(24 * 60 - 1) is None
    assert ask(24 * 60) is not None

    throttled = _query(
        store,
        "SELECT COUNT(*) FROM cloud_audit "
        "WHERE action='account.password_reset_request' AND outcome='throttled'",
    )
    assert throttled == [(5,)]


def test_a_new_reset_code_does_not_reset_the_accounts_failure_count(
    tmp_path, distinct_codes
):
    store = CloudAuthStore(tmp_path / "auth.db")
    _signed_up(store)

    def ask(minutes: float) -> str | None:
        return store.request_password_reset(EMAIL, now=_at(minutes))[1]

    def confirm(code: str, minutes: float) -> dict:
        when = _at(minutes)
        return store.confirm_password_reset(EMAIL, code, NEW_PASSWORD, now=when)

    def guess_wrong(times: int, minutes: float) -> None:
        for code in WRONG_CODES[:times]:
            with pytest.raises(CloudAuthError):
                confirm(code, minutes)

    assert ask(0) is not None
    guess_wrong(3, 1)
    assert ask(2) is not None
    guess_wrong(5, 3)
    third = ask(4)
    assert third is not None
    guess_wrong(2, 5)
    assert _guesses_checked(store) == RESET_FAILURES_PER_HOUR

    # Locked: even the right code is refused, no new code is issued, and the password
    # is unchanged.
    with pytest.raises(CloudAuthError) as locked:
        confirm(third, 6)
    assert (locked.value.code, locked.value.status_code) == ("AUTH-108", 401)
    assert ask(7) is None
    assert _guesses_checked(store) == RESET_FAILURES_PER_HOUR
    assert _sign_in(store, PASSWORD, 8)["sessionToken"]

    # An hour after the last of those codes was issued the owner resets as usual.
    fresh = ask(65)
    assert fresh is not None
    assert confirm(fresh, 66)["ok"] is True
    assert _sign_in(store, NEW_PASSWORD, 67)["sessionToken"]


def test_reset_failures_are_capped_per_account_per_day(tmp_path, distinct_codes):
    store = CloudAuthStore(tmp_path / "auth.db")
    _signed_up(store)

    def ask(minutes: float) -> str | None:
        return store.request_password_reset(EMAIL, now=_at(minutes))[1]

    def burn_a_code(minutes: float) -> None:
        when = _at(minutes)
        assert ask(minutes) is not None
        for code in WRONG_CODES:
            with pytest.raises(CloudAuthError):
                store.confirm_password_reset(EMAIL, code, NEW_PASSWORD, now=when)

    burn_a_code(0)
    burn_a_code(1)
    assert ask(30) is None  # hourly cap
    burn_a_code(120)
    burn_a_code(121)
    assert _guesses_checked(store) == RESET_FAILURES_PER_DAY
    assert ask(300) is None  # the hour is clear again, the day is not
    assert ask(24 * 60 - 1) is None
    assert ask(24 * 60) is not None
