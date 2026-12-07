"""Regression tests for the 0.6.20 audit finding T5b-1 (ticket D3).

The queue of undelivered sign-out revocations has to hold its 64 entries where one credential
entry is small (Windows Credential Manager stops at 2,560 bytes), and signing out must not
fail because older entries are stuck.

Everything goes through the suite's in-memory vault, which refuses the same sizes Windows
does. No keyring, no network, no real paths. Tokens are made up at run time and are compared
by fingerprint, so a failing assertion never prints one.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from spend_app import aggregate, auth_model, auth_throttle, connection_secrets, sync
from spend_app.cloud import auth_store as cloud_auth_store
from spend_app.connection_paths import LocationError
from spend_app.connection_secrets import (
    LEGACY_PENDING_REVOKE_VAULT_REF,
    MACHINE_TOKEN_VAULT_REF,
    MAX_PENDING_REVOKES,
    OWNER_SESSION_VAULT_REF,
    PENDING_REVOKE_MAX_AGE,
    PENDING_REVOKE_VAULT_REF,
    ack_pending_revokes,
    clear_spoke_credentials,
    enqueue_pending_revokes,
    flush_pending_revokes,
    get_vault,
    pending_revoke_count,
    pending_revoke_slot_ref,
    pending_revoke_vault_refs,
    publish_spoke_credentials,
    read_pending_revokes,
    read_vault_secret,
    retained_pending_revoke_count,
    revoke_or_queue_owner_session,
    wipe_all_credentials,
)
from spend_app.db import connect, initialize
from spend_app.error_codes import CodedError
from spend_app.native_desktop import NativeClient
from spend_app.setup_wizard import read_setup_state
from spend_app.wealthfront_window import DesktopBridge
from tests_spend.conftest import VAULT_ENTRY_MAX_BYTES, _InMemoryTestVault
from tests_spend.test_h6_bridge_and_packaging import _make_settings

HUB = "https://hub.test"
T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
MAX_CHARS = VAULT_ENTRY_MAX_BYTES // 2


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
        "BURNRATE_HUB_URL",
        "BURNRATE_BUILTIN_HUB_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sync, "sync_once", lambda *_a, **_k: {"ok": True})
    yield
    sync._HUB_TEST_CLIENTS.clear()
    sync.clear_hub_proxy_cache()
    auth_throttle.reset()


class _ProcessDied(BaseException):
    """Stands in for the process dying: no ``except Exception`` clean-up runs after it."""


class _Vault(_InMemoryTestVault):
    """The suite's size-limited vault, with a log of writes and switches to refuse or die at one.

    ``read_back_fails_once`` names entries whose next write lands and whose first read after it
    gets no answer: what a store does that took the write and then failed to confirm it.
    """

    def __init__(self, store: dict[str, str] | None = None) -> None:
        super().__init__({} if store is None else store, "BURNRATE/test/d3")
        self.writes: list[tuple[str, str]] = []
        self.die_at: int | None = None
        self.refused: set[str] = set()
        self.unreadable: set[str] = set()
        self.read_back_fails_once: set[str] = set()
        self._unanswered: set[str] = set()

    @property
    def store(self) -> dict[str, str]:
        return self._store

    def _write(self, kind: str, ref: str) -> None:
        if self.die_at is not None and len(self.writes) >= self.die_at:
            raise _ProcessDied()
        self.writes.append((kind, ref))

    def put(self, secret: str, ref: str | None = None) -> str:
        self._write("put", str(ref))
        if ref in self.refused:
            raise LocationError("The credential store refused the write.")
        stored = super().put(secret, ref)
        if ref in self.read_back_fails_once:
            self.read_back_fails_once.discard(ref)
            self._unanswered.add(ref)
        return stored

    def get(self, ref: str) -> str:
        if ref in self._unanswered:
            self._unanswered.discard(ref)
            raise LocationError("The credential store did not answer.")
        if ref in self.unreadable:
            raise LocationError("The credential store did not answer.")
        return super().get(ref)

    def delete(self, ref: str) -> None:
        self._write("delete", ref)
        super().delete(ref)


def _restart(vault: _Vault) -> _Vault:
    """What a new process finds: the same stored entries and nothing kept in memory."""
    connection_secrets.clear_in_memory_pending_revokes()
    return _Vault(vault.store)


def _fp(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _owner_token(n: int) -> str:
    """The shape and length of a hub sign-in session token, with nothing secret in it."""
    return f"br_s_{n:032x}_" + "o" * 43


def _machine(n: int) -> tuple[str, str]:
    machine_id = f"machine-{n:016x}"
    return machine_id, f"br_m_{machine_id}_" + "m" * 43


def _owner_entry(n: int, **extra) -> dict:
    return {"kind": "owner_logout", "token": _owner_token(n), "hubUrl": HUB, **extra}


def _machine_entry(n: int) -> dict:
    machine_id, token = _machine(n)
    return {
        "kind": "machine_self_revoke",
        "token": token,
        "machineId": machine_id,
        "hubUrl": HUB,
    }


def _fps(entries: list[dict]) -> list[str]:
    return sorted(_fp(entry["token"]) for entry in entries)


def _queued(db_path: Path | None, vault) -> list[str]:
    """Fingerprints of the queued tokens. A fingerprint is recomputed from the stored token on every read."""
    return sorted(
        entry["tokenHash"] for entry in read_pending_revokes(db_path, vault=vault)
    )


def _stored(db_path: Path | None, vault, ref: str) -> bool:
    return read_vault_secret(db_path, ref, vault=vault) is not None


def _public(entry: dict) -> dict:
    return {key: value for key, value in entry.items() if key != "token"}


def _snapshot(vault: _Vault) -> list[tuple[str, str]]:
    return sorted((ref, _fp(value)[:16]) for ref, value in vault.store.items())


def _refs(vault: _Vault) -> list[str]:
    """The names of everything stored. Assertions never look at the values."""
    return sorted(vault.store)


def _slots_in_store(vault: _Vault) -> list[str]:
    slots = {pending_revoke_slot_ref(slot) for slot in range(MAX_PENDING_REVOKES)}
    return sorted(ref for ref in vault.store if ref in slots)


def _unlisted_slots(vault: _Vault) -> list[str]:
    index = json.loads(vault.store.get(PENDING_REVOKE_VAULT_REF) or '{"slots": []}')
    listed = {pending_revoke_slot_ref(slot) for slot in index["slots"]}
    return [ref for ref in _slots_in_store(vault) if ref not in listed]


def _listed_but_missing(vault: _Vault) -> list[str]:
    """Slots the index lists that are not stored. Each would hold a place in the queue for good."""
    index = json.loads(vault.store.get(PENDING_REVOKE_VAULT_REF) or '{"slots": []}')
    listed = [pending_revoke_slot_ref(slot) for slot in index["slots"]]
    return [ref for ref in listed if ref not in vault.store]


def _iso(moment: datetime) -> str:
    return (
        moment.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )


def _stored_by_0620(
    n: int, *, hub: str | None = HUB, retried: bool = False, machine: bool = False
) -> dict:
    """One queue entry with exactly the fields 0.6.20 wrote into its single credential entry."""
    machine_id, machine_token = _machine(n)
    token = machine_token if machine else _owner_token(n)
    entry: dict = {
        "attempts": 0,
        "createdAt": "2026-11-20T08:00:00Z",
        "id": f"{n:032x}",
        "kind": "machine_self_revoke" if machine else "owner_logout",
        "token": token,
        "tokenHash": _fp(token),
    }
    if machine:
        entry["machineId"] = machine_id
    if hub:
        entry["hubUrl"] = hub
    if retried:
        entry.update(
            attempts=3, lastError="NET-001", nextAttemptAt="2026-11-20T08:00:20Z"
        )
    return entry


def _blob(entries: list[dict]) -> str:
    return json.dumps(entries, separators=(",", ":"), sort_keys=True)


def _convert(db_path: Path, vault) -> None:
    """Any change to the queue converts an old single entry first; acknowledging nothing changes nothing else."""
    ack_pending_revokes(db_path, ["no-such-entry"], vault=vault)


def _sign_in_locally(
    db_path: Path, vault, *, owner: str, machine: str, machine_id: str
) -> None:
    initialize(db_path)
    publish_spoke_credentials(
        db_path,
        owner_session=owner,
        machine_token=machine,
        authenticated_origin=HUB,
        vault=vault,
        apply_state=lambda _c, st: st.update(
            {
                "role": "spoke",
                "account": {"username": "owner@example.com", "machineId": machine_id},
                "spokeConfig": {
                    **dict(st.get("spokeConfig") or {}),
                    "enabled": True,
                    "hubConfigured": True,
                    "hubUrl": HUB,
                },
            }
        ),
    )


def _sign_out(db_path: Path, vault) -> dict:
    return clear_spoke_credentials(
        db_path,
        clear_owner_session=True,
        clear_machine_token=True,
        mark_signed_out=True,
        vault=vault,
        queue_revokes_mode="full_sign_out",
        hub_url=HUB,
        allow_flush_on_overflow=False,
    )


class _Reply:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.headers: dict[str, str] = {}
        self._payload = None if status_code < 300 else {"error": {"code": "HUB-501"}}
        self.content = (
            b"" if self._payload is None else json.dumps(self._payload).encode("utf-8")
        )

    def json(self):
        return self._payload


class _Hub:
    """Answers revoke calls by token fingerprint. A token it has no answer for finds the hub unreachable."""

    cookies = None

    def __init__(self, statuses: dict[str, int]) -> None:
        self.statuses = statuses
        self.calls: list[str] = []

    def post(self, path, json=None, headers=None, follow_redirects=False):
        fingerprint = _fp(
            (headers or {}).get("Authorization", "").removeprefix("Bearer ")
        )
        self.calls.append(fingerprint)
        if fingerprint not in self.statuses:
            raise httpx.ConnectError("offline")
        return _Reply(self.statuses[fingerprint])


# -- the size limit of the suite's vault ---------------------------------------------------------


def test_the_suite_vault_refuses_what_windows_credential_manager_refuses(
    tmp_path: Path,
) -> None:
    vault = get_vault(tmp_path / "limit.db")

    vault.put("x" * MAX_CHARS, "burnrate-fits")
    assert len(vault.get("burnrate-fits")) == MAX_CHARS == 1280

    with pytest.raises(LocationError):
        vault.put("x" * (MAX_CHARS + 1), "burnrate-too-long")
    with pytest.raises(LocationError):
        vault.get("burnrate-too-long")

    # The limit is in bytes as stored: a character outside the basic plane takes four of them.
    vault.put("\U00010000" * (MAX_CHARS // 2), "burnrate-wide")
    with pytest.raises(LocationError):
        vault.put("\U00010000" * (MAX_CHARS // 2) + "x", "burnrate-wide")
    assert len(vault.get("burnrate-wide")) == MAX_CHARS // 2


# -- capacity ------------------------------------------------------------------------------------


def test_the_queue_holds_its_64_entries_in_a_vault_with_the_windows_limit(
    tmp_path: Path,
) -> None:
    """Before the change the 4th entry was refused with APP-903: the whole queue was one entry."""
    vault = get_vault(tmp_path / "capacity.db")
    entries = [
        _machine_entry(n) if n % 2 else _owner_entry(n)
        for n in range(MAX_PENDING_REVOKES)
    ]

    for count, entry in enumerate(entries, start=1):
        enqueue_pending_revokes(
            None, [entry], vault=vault, allow_flush_on_overflow=False
        )
        assert pending_revoke_count(None, vault=vault) == count

    assert _queued(None, vault) == _fps(entries)
    stored = read_pending_revokes(None, vault=vault)
    assert [entry["kind"] for entry in stored] == [entry["kind"] for entry in entries]
    assert all(entry["hubUrl"] == HUB for entry in stored)

    # Every hub answer but a final one adds retry bookkeeping to an entry; it still has to fit.
    hub = _Hub({fingerprint: 503 for fingerprint in _fps(entries)})
    for round_number in range(
        MAX_PENDING_REVOKES // connection_secrets.MAX_FLUSH_BATCH
    ):
        assert (
            flush_pending_revokes(
                None,
                HUB,
                vault=vault,
                client=hub,
                now=T0 + timedelta(seconds=round_number),
            )
            is False
        )
    assert sorted(hub.calls) == _fps(entries)
    after_retry = read_pending_revokes(None, vault=vault)
    assert _queued(None, vault) == _fps(entries)
    assert all(
        entry["attempts"] == 1 and entry["lastError"] and entry["nextAttemptAt"]
        for entry in after_retry
    )

    # The designed limit still holds, and hitting it changes nothing.
    with pytest.raises(CodedError) as refused:
        enqueue_pending_revokes(
            None, [_owner_entry(1000)], vault=vault, allow_flush_on_overflow=False
        )
    assert refused.value.code == "APP-903"
    assert _queued(None, vault) == _fps(entries)


def test_one_entry_fits_even_with_the_longest_hub_name(tmp_path: Path) -> None:
    vault = _Vault()
    longest_host = ".".join(["a" * 63, "b" * 63, "c" * 63, "d" * 61])
    machine_id, _ = _machine(7)
    entry = {
        "kind": "machine_revoke_owner",
        "token": _owner_token(7),
        "machineId": machine_id,
        "hubUrl": f"https://{longest_host}:65535",
    }

    enqueue_pending_revokes(None, [entry], vault=vault, allow_flush_on_overflow=False)
    # The hub does not answer, so the entry is kept with its retry bookkeeping added.
    assert (
        flush_pending_revokes(
            None, entry["hubUrl"], vault=vault, client=_Hub({}), now=T0
        )
        is False
    )

    stored = read_pending_revokes(None, vault=vault)
    assert [item["tokenHash"] for item in stored] == [_fp(entry["token"])]
    assert stored[0]["attempts"] == 1 and stored[0]["lastError"]
    assert max(len(value) for value in vault.store.values()) < MAX_CHARS - 500


class _SizeLimitedKeyring:
    """Stands in for the operating system's store behind the real ``Vault``. Refuses what Windows refuses."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], str] = {}

    def set_password(self, service: str, username: str, password: str) -> None:
        if len(password.encode("utf-16-le")) > VAULT_ENTRY_MAX_BYTES:
            raise OSError(
                "The stub credential store refused an entry over its size limit."
            )
        self.items[(service, username)] = password

    def get_password(self, service: str, username: str) -> str | None:
        return self.items.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        del self.items[(service, username)]


def test_the_real_vault_wrapper_holds_the_queue_over_a_store_with_the_windows_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same queue through ``Vault`` itself: its own checks, read-back and clean-up, on every system."""
    keyring = _SizeLimitedKeyring()
    monkeypatch.setattr(connection_secrets.Vault, "backend", lambda self: keyring)
    vault = connection_secrets.Vault(tmp_path / "wrapper.db")
    entries = [
        _machine_entry(n) if n % 2 else _owner_entry(n)
        for n in range(MAX_PENDING_REVOKES)
    ]

    for entry in entries:
        enqueue_pending_revokes(
            None, [entry], vault=vault, allow_flush_on_overflow=False
        )
    assert _queued(None, vault) == _fps(entries)
    with pytest.raises(CodedError) as full:
        enqueue_pending_revokes(
            None, [_owner_entry(1000)], vault=vault, allow_flush_on_overflow=False
        )
    assert full.value.code == "APP-903"

    delivered = [entry["id"] for entry in read_pending_revokes(None, vault=vault)][::2]
    ack_pending_revokes(None, delivered, vault=vault)
    assert _queued(None, vault) == _fps(entries[1::2])
    # The index and one entry per revocation left.
    assert len(keyring.items) == 1 + MAX_PENDING_REVOKES // 2

    enqueue_pending_revokes(
        None, [_owner_entry(1000)], vault=vault, allow_flush_on_overflow=False
    )
    assert _queued(None, vault) == sorted(
        _fps(entries[1::2]) + [_fp(_owner_token(1000))]
    )
    assert {service for service, _ in keyring.items} == {vault.service}

    assert wipe_all_credentials(None, vault=vault)["ok"] is True
    assert sorted(username for _, username in keyring.items) == []


# -- signing out with older entries stuck --------------------------------------------------------


def test_sign_out_with_two_older_entries_stuck_clears_this_pc_and_queues_its_own_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _OfflineClient:
        def __init__(self, *_a, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def post(self, *_a, **_kw):
            raise httpx.ConnectError("offline")

    db_path = tmp_path / "stuck.db"
    vault = _Vault()
    owner = _owner_token(50)
    machine_id, machine = _machine(50)
    _sign_in_locally(
        db_path, vault, owner=owner, machine=machine, machine_id=machine_id
    )
    stuck = [_machine_entry(1), _owner_entry(1)]
    enqueue_pending_revokes(db_path, stuck, vault=vault, allow_flush_on_overflow=False)

    monkeypatch.setattr(httpx, "Client", _OfflineClient)
    bridge = DesktopBridge(
        NativeClient(_make_settings(db_path), port=17461),
        preferences=tmp_path / "stuck_prefs.json",
        vault=vault,
    )

    result = bridge.sign_out()

    # The hub cannot be reached, which is all the app reports; the keychain error is gone.
    assert result["ok"] is False
    assert result["code"] == "NET-001"
    assert not _stored(db_path, vault, OWNER_SESSION_VAULT_REF)
    assert not _stored(db_path, vault, MACHINE_TOKEN_VAULT_REF)
    assert bridge._owner_session_status()["hasOwnerSession"] is False
    assert _queued(db_path, vault) == sorted(_fps(stuck) + [_fp(owner), _fp(machine)])
    own = {
        entry["tokenHash"]: entry
        for entry in read_pending_revokes(db_path, vault=vault)
    }
    assert (own[_fp(machine)]["kind"], own[_fp(machine)]["machineId"]) == (
        "machine_self_revoke",
        machine_id,
    )
    assert (own[_fp(owner)]["kind"], own[_fp(owner)]["hubUrl"]) == ("owner_logout", HUB)
    with connect(db_path) as connection:
        assert read_setup_state(connection)["spokeConfig"].get("signedOut") is True


def test_rotation_cleanup_is_stored_and_not_only_kept_in_memory(tmp_path: Path) -> None:
    db_path = tmp_path / "rotation.db"
    initialize(db_path)
    vault = _Vault()
    stuck = [_machine_entry(1), _owner_entry(1), _machine_entry(2)]
    enqueue_pending_revokes(db_path, stuck, vault=vault, allow_flush_on_overflow=False)
    fenced = _owner_token(60)

    # No hub address: nothing is sent, the token can only be queued.
    assert revoke_or_queue_owner_session(db_path, None, fenced, vault=vault) is False

    assert retained_pending_revoke_count() == 0
    assert _queued(db_path, _restart(vault)) == sorted(_fps(stuck) + [_fp(fenced)])


# -- a queue written by an older build -----------------------------------------------------------


@pytest.mark.parametrize(
    "case",
    [
        "0.6.20 on Windows",
        "current prod, hub recorded on every entry",
        "no size limit, all 64",
    ],
)
def test_a_single_entry_queue_is_read_and_moved_with_every_entry_intact(
    tmp_path: Path, case: str
) -> None:
    db_path = tmp_path / "old.db"
    initialize(db_path)
    vault = _Vault()
    if case == "0.6.20 on Windows":
        # The most the old layout could hold there: one entry has no hub, one has been retried.
        old = [
            _stored_by_0620(1, machine=True),
            _stored_by_0620(2, hub=None),
            _stored_by_0620(3, retried=True),
        ]
        vault.put(_blob(old), LEGACY_PENDING_REVOKE_VAULT_REF)
    elif case == "current prod, hub recorded on every entry":
        old = [
            _stored_by_0620(1, machine=True),
            _stored_by_0620(2),
            _stored_by_0620(3, retried=True),
        ]
        vault.put(_blob(old), LEGACY_PENDING_REVOKE_VAULT_REF)
    else:
        # macOS Keychain and Secret Service have no such limit, so a full queue could be stored there.
        old = [
            _stored_by_0620(n, machine=bool(n % 2), retried=bool(n % 3))
            for n in range(MAX_PENDING_REVOKES)
        ]
        vault.store[LEGACY_PENDING_REVOKE_VAULT_REF] = _blob(old)
        assert len(vault.store[LEGACY_PENDING_REVOKE_VAULT_REF]) > MAX_CHARS
    as_written, writes_so_far = _snapshot(vault), len(vault.writes)

    # Reading returns everything and writes nothing.
    assert [_public(entry) for entry in read_pending_revokes(db_path, vault=vault)] == [
        _public(e) for e in old
    ]
    assert pending_revoke_count(db_path, vault=vault) == len(old)
    assert _snapshot(vault) == as_written and len(vault.writes) == writes_so_far

    _convert(db_path, vault)

    assert LEGACY_PENDING_REVOKE_VAULT_REF not in _refs(vault)
    assert len(_slots_in_store(vault)) == len(old) and _unlisted_slots(vault) == []
    assert [_public(entry) for entry in read_pending_revokes(db_path, vault=vault)] == [
        _public(e) for e in old
    ]
    converted = _snapshot(vault)

    # Converting again is harmless, and so is finding the old entry back in place afterwards.
    _convert(db_path, vault)
    assert _snapshot(vault) == converted
    vault.store[LEGACY_PENDING_REVOKE_VAULT_REF] = _blob(old)
    _convert(db_path, vault)
    assert _snapshot(vault) == converted
    assert [_public(entry) for entry in read_pending_revokes(db_path, vault=vault)] == [
        _public(e) for e in old
    ]


def test_dying_at_any_write_while_moving_an_old_queue_loses_nothing(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "move.db"
    initialize(db_path)
    old = [
        _stored_by_0620(1, machine=True),
        _stored_by_0620(2),
        _stored_by_0620(3, retried=True),
    ]

    def fresh() -> _Vault:
        vault = _Vault()
        vault.store[LEGACY_PENDING_REVOKE_VAULT_REF] = _blob(old)
        return vault

    clean = fresh()
    _convert(db_path, clean)
    # Three slots, then the index, and only then is the old entry deleted.
    assert clean.writes == [
        ("put", pending_revoke_slot_ref(0)),
        ("put", pending_revoke_slot_ref(1)),
        ("put", pending_revoke_slot_ref(2)),
        ("put", PENDING_REVOKE_VAULT_REF),
        ("delete", LEGACY_PENDING_REVOKE_VAULT_REF),
    ]
    for dies_before in range(len(clean.writes)):
        vault = fresh()
        vault.die_at = dies_before
        with pytest.raises(_ProcessDied):
            _convert(db_path, vault)

        after = _restart(vault)
        assert _queued(db_path, after) == _fps(old)
        _convert(db_path, after)
        assert _queued(db_path, after) == _fps(old)
        assert [
            _public(entry) for entry in read_pending_revokes(db_path, vault=after)
        ] == [_public(e) for e in old]
        assert LEGACY_PENDING_REVOKE_VAULT_REF not in _refs(after)
        assert len(_slots_in_store(after)) == len(old) and _unlisted_slots(after) == []


def test_an_old_queue_written_beside_the_new_one_is_merged_without_loss_or_repeats(
    tmp_path: Path,
) -> None:
    """Going back to 0.6.20 and forward again: the old build queues into the old entry, beside the new ones."""
    db_path = tmp_path / "beside.db"
    initialize(db_path)
    vault = _Vault()
    new = [_owner_entry(1), _machine_entry(2)]
    enqueue_pending_revokes(db_path, new, vault=vault, allow_flush_on_overflow=False)
    before = _snapshot(vault)

    # What the older build sees and does: nothing under the name it knows, so it writes there.
    assert LEGACY_PENDING_REVOKE_VAULT_REF not in _refs(vault)
    # One of its entries has the same token and hub as an entry already queued.
    repeat = {**_stored_by_0620(1), "id": "f" * 32}
    vault.put(_blob([_stored_by_0620(3), repeat]), LEGACY_PENDING_REVOKE_VAULT_REF)
    assert [
        item for item in _snapshot(vault) if item[0] != LEGACY_PENDING_REVOKE_VAULT_REF
    ] == before

    assert _queued(db_path, vault) == sorted(_fps(new) + [_fp(_owner_token(3))])
    _convert(db_path, vault)
    assert _queued(db_path, vault) == sorted(_fps(new) + [_fp(_owner_token(3))])
    assert LEGACY_PENDING_REVOKE_VAULT_REF not in _refs(vault)
    assert len(_slots_in_store(vault)) == 3 and _unlisted_slots(vault) == []


@pytest.mark.parametrize("held", [3, 40])
def test_moving_an_old_queue_survives_an_index_write_that_cannot_be_read_back(
    held: int,
) -> None:
    """3 is the most Windows could hold; 40 is more than half the queue, as other systems could."""
    vault = _Vault()
    old = [_stored_by_0620(n, machine=bool(n % 2)) for n in range(held)]
    vault.store[LEGACY_PENDING_REVOKE_VAULT_REF] = _blob(old)
    vault.read_back_fails_once.add(PENDING_REVOKE_VAULT_REF)

    # The first use after an upgrade is the retry pass. It carries on when the move reports a
    # failure, and the hub is unreachable here, so every entry has to still be there afterwards.
    assert (
        flush_pending_revokes(None, HUB, vault=vault, client=_Hub({}), now=T0) is False
    )

    assert _listed_but_missing(vault) == []
    assert _queued(None, vault) == _fps(old)
    after = _restart(vault)
    later = T0 + timedelta(hours=1)
    assert (
        flush_pending_revokes(None, HUB, vault=after, client=_Hub({}), now=later)
        is False
    )
    assert _queued(None, after) == _fps(old)
    assert LEGACY_PENDING_REVOKE_VAULT_REF not in _refs(after)
    assert len(_slots_in_store(after)) == held
    assert _listed_but_missing(after) == [] and _unlisted_slots(after) == []

    # Every other place in the queue can still be used.
    rest = [_owner_entry(1000 + n) for n in range(MAX_PENDING_REVOKES - held)]
    for entry in rest:
        enqueue_pending_revokes(
            None, [entry], vault=after, allow_flush_on_overflow=False
        )
    assert _queued(None, after) == sorted(_fps(old) + _fps(rest))


@pytest.mark.parametrize("refused", ["a slot", "the index"])
def test_a_refused_write_while_moving_an_old_queue_leaves_every_entry_readable(
    tmp_path: Path, refused: str
) -> None:
    db_path = tmp_path / "refused_move.db"
    initialize(db_path)
    vault = _Vault()
    old = [
        _stored_by_0620(1, machine=True),
        _stored_by_0620(2),
        _stored_by_0620(3, retried=True),
    ]
    vault.put(_blob(old), LEGACY_PENDING_REVOKE_VAULT_REF)
    vault.refused.add(
        pending_revoke_slot_ref(1) if refused == "a slot" else PENDING_REVOKE_VAULT_REF
    )

    _convert(db_path, vault)  # the move is refused; the change that asked for it is not

    assert [_public(entry) for entry in read_pending_revokes(db_path, vault=vault)] == [
        _public(e) for e in old
    ]
    assert LEGACY_PENDING_REVOKE_VAULT_REF in _refs(vault)
    assert PENDING_REVOKE_VAULT_REF not in _refs(vault)
    assert _listed_but_missing(vault) == []

    vault.refused.clear()
    _convert(db_path, vault)

    assert [_public(entry) for entry in read_pending_revokes(db_path, vault=vault)] == [
        _public(e) for e in old
    ]
    assert LEGACY_PENDING_REVOKE_VAULT_REF not in _refs(vault)
    assert len(_slots_in_store(vault)) == len(old)
    assert _listed_but_missing(vault) == [] and _unlisted_slots(vault) == []


def test_an_old_queue_that_does_not_fit_yet_waits_untouched(tmp_path: Path) -> None:
    db_path = tmp_path / "wait.db"
    initialize(db_path)
    vault = _Vault()
    new = [_owner_entry(n) for n in range(MAX_PENDING_REVOKES - 1)]
    enqueue_pending_revokes(db_path, new, vault=vault, allow_flush_on_overflow=False)
    old = [_stored_by_0620(500), _stored_by_0620(501)]
    vault.put(_blob(old), LEGACY_PENDING_REVOKE_VAULT_REF)

    _convert(db_path, vault)
    assert _fp(vault.store[LEGACY_PENDING_REVOKE_VAULT_REF]) == _fp(_blob(old))
    assert _queued(db_path, vault) == _fps(new)

    first = read_pending_revokes(db_path, vault=vault)[0]
    ack_pending_revokes(db_path, [first["id"]], vault=vault)
    _convert(db_path, vault)

    assert LEGACY_PENDING_REVOKE_VAULT_REF not in _refs(vault)
    assert _queued(db_path, vault) == sorted(_fps(new[1:]) + _fps(old))
    assert pending_revoke_count(db_path, vault=vault) == MAX_PENDING_REVOKES


def test_two_entries_never_share_a_slot_even_when_an_old_queue_repeats_an_id(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "same_id.db"
    initialize(db_path)
    vault = _Vault()
    enqueue_pending_revokes(
        db_path, [_owner_entry(1)], vault=vault, allow_flush_on_overflow=False
    )
    taken_id = read_pending_revokes(db_path, vault=vault)[0]["id"]
    vault.put(
        _blob([{**_stored_by_0620(2), "id": taken_id}]), LEGACY_PENDING_REVOKE_VAULT_REF
    )

    _convert(db_path, vault)

    stored = read_pending_revokes(db_path, vault=vault)
    assert sorted(entry["tokenHash"] for entry in stored) == _fps(
        [_owner_entry(1), _owner_entry(2)]
    )
    assert len({entry["id"] for entry in stored}) == 2
    assert len(_slots_in_store(vault)) == 2 and _unlisted_slots(vault) == []


def test_an_older_build_finds_nothing_under_the_name_it_knows(tmp_path: Path) -> None:
    vault = _Vault()
    enqueue_pending_revokes(
        None,
        [_owner_entry(1), _machine_entry(2)],
        vault=vault,
        allow_flush_on_overflow=False,
    )

    assert LEGACY_PENDING_REVOKE_VAULT_REF == "burnrate-pending-revoke"
    assert LEGACY_PENDING_REVOKE_VAULT_REF not in _refs(vault)
    assert _refs(vault) == sorted(
        [
            PENDING_REVOKE_VAULT_REF,
            pending_revoke_slot_ref(0),
            pending_revoke_slot_ref(1),
        ]
    )
    assert all(ref.startswith("burnrate-") for ref in pending_revoke_vault_refs())


# -- interrupted and refused writes --------------------------------------------------------------


def test_dying_at_any_write_while_queuing_keeps_every_older_entry(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "queue.db"
    initialize(db_path)
    older = [_machine_entry(1), _owner_entry(1)]
    new = [_machine_entry(2), _owner_entry(2)]

    def fresh() -> _Vault:
        vault = _Vault()
        enqueue_pending_revokes(
            db_path, older, vault=vault, allow_flush_on_overflow=False
        )
        vault.writes.clear()
        return vault

    clean = fresh()
    enqueue_pending_revokes(db_path, new, vault=clean, allow_flush_on_overflow=False)
    # Both new entries go into slots nothing lists yet; the index is the one write that adds them.
    assert clean.writes == [
        ("put", pending_revoke_slot_ref(2)),
        ("put", pending_revoke_slot_ref(3)),
        ("put", PENDING_REVOKE_VAULT_REF),
    ]
    for dies_before in range(len(clean.writes)):
        vault = fresh()
        vault.die_at = dies_before
        with pytest.raises(_ProcessDied):
            enqueue_pending_revokes(
                db_path, new, vault=vault, allow_flush_on_overflow=False
            )

        after = _restart(vault)
        # Never half of the new pair, never fewer than before.
        assert _queued(db_path, after) == _fps(older)
        enqueue_pending_revokes(
            db_path, new, vault=after, allow_flush_on_overflow=False
        )
        assert _queued(db_path, after) == _fps(older + new)
        assert len(_slots_in_store(after)) == 4 and _unlisted_slots(after) == []


def test_entries_queued_at_the_same_moment_each_get_a_slot_of_their_own(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "together.db"
    initialize(db_path)
    vault = _Vault()
    batches = [[_owner_entry(worker * 10 + n) for n in range(4)] for worker in range(6)]
    start = threading.Barrier(len(batches))
    failures: list[str] = []

    def queue(batch: list[dict]) -> None:
        try:
            start.wait(timeout=10)
            for entry in batch:
                enqueue_pending_revokes(
                    db_path, [entry], vault=vault, allow_flush_on_overflow=False
                )
        # Reported by type only: an error message could quote an entry.
        except (
            CodedError,
            LocationError,
            sqlite3.Error,
            threading.BrokenBarrierError,
        ) as exc:
            failures.append(type(exc).__name__)

    workers = [threading.Thread(target=queue, args=(batch,)) for batch in batches]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=30)

    assert failures == [] and not any(worker.is_alive() for worker in workers)
    assert _queued(db_path, vault) == _fps(
        [entry for batch in batches for entry in batch]
    )
    assert len(_slots_in_store(vault)) == 24 and _unlisted_slots(vault) == []


def test_dying_at_any_write_during_sign_out_never_loses_a_revocation(
    tmp_path: Path,
) -> None:
    stuck = [_machine_entry(1), _owner_entry(1)]
    owner = _owner_token(70)
    machine_id, machine = _machine(70)
    credentials = ((OWNER_SESSION_VAULT_REF, owner), (MACHINE_TOKEN_VAULT_REF, machine))

    def fresh(name: str) -> tuple[Path, _Vault]:
        db_path = tmp_path / f"{name}.db"
        vault = _Vault()
        _sign_in_locally(
            db_path, vault, owner=owner, machine=machine, machine_id=machine_id
        )
        enqueue_pending_revokes(
            db_path, stuck, vault=vault, allow_flush_on_overflow=False
        )
        vault.writes.clear()
        return db_path, vault

    db_path, clean = fresh("clean")
    _sign_out(db_path, clean)
    writes = clean.writes
    # The revocations are stored before the first credential is deleted.
    assert writes.index(("put", PENDING_REVOKE_VAULT_REF)) < min(
        writes.index(("delete", OWNER_SESSION_VAULT_REF)),
        writes.index(("delete", MACHINE_TOKEN_VAULT_REF)),
    )
    for dies_before in range(len(writes)):
        db_path, vault = fresh(f"dies{dies_before}")
        vault.die_at = dies_before
        with pytest.raises(_ProcessDied):
            _sign_out(db_path, vault)

        after = _restart(vault)
        queued = _queued(db_path, after)
        assert set(_fps(stuck)) <= set(queued)
        # A credential is only gone from this PC once its revocation is stored.
        for ref, token in credentials:
            assert _stored(db_path, after, ref) or _fp(token) in queued
        # The two revocations of one sign-out are stored together or not at all.
        assert (_fp(owner) in queued) == (_fp(machine) in queued)

        _sign_out(db_path, after)
        assert _queued(db_path, after) == sorted(
            _fps(stuck) + [_fp(owner), _fp(machine)]
        )
        assert all(not _stored(db_path, after, ref) for ref, _ in credentials)
        assert len(_slots_in_store(after)) == 4 and _unlisted_slots(after) == []


def test_dying_at_any_write_while_a_full_queue_makes_room_loses_nothing_live() -> None:
    """With no unlisted slot left, expired entries leave first; nothing live is lost on the way."""
    live = [_machine_entry(1), _owner_entry(1)]
    long_ago = _iso(datetime.now(UTC) - PENDING_REVOKE_MAX_AGE - timedelta(days=1))
    expired = [
        _owner_entry(100 + n, createdAt=long_ago)
        for n in range(MAX_PENDING_REVOKES - len(live))
    ]
    owner = _owner_token(75)
    _, machine = _machine(75)
    credentials = ((OWNER_SESSION_VAULT_REF, owner), (MACHINE_TOKEN_VAULT_REF, machine))

    def fresh() -> _Vault:
        vault = _Vault()
        for ref, token in credentials:
            vault.put(token, ref)
        enqueue_pending_revokes(
            None,
            expired[:31] + live + expired[31:],
            vault=vault,
            allow_flush_on_overflow=False,
        )
        assert pending_revoke_count(None, vault=vault) == MAX_PENDING_REVOKES
        vault.writes.clear()
        return vault

    clean = fresh()
    _sign_out(None, clean)
    index_writes = [
        n
        for n, write in enumerate(clean.writes)
        if write == ("put", PENDING_REVOKE_VAULT_REF)
    ]
    slot_writes = [
        n
        for n, write in enumerate(clean.writes)
        if write[0] == "put" and write[1] in _slots_in_store(clean)
    ]
    credential_deletes = [
        n
        for n, write in enumerate(clean.writes)
        if write[0] == "delete" and write[1] == credentials[0][0]
    ]
    # The index first stops listing the expired entries, and only then are new entries written.
    assert len(index_writes) == 2 and len(slot_writes) == 2
    assert (
        index_writes[0]
        == 0
        < slot_writes[0]
        < slot_writes[1]
        < index_writes[1]
        < credential_deletes[0]
    )
    assert _queued(None, clean) == sorted(_fps(live) + [_fp(owner), _fp(machine)])

    for dies_before in range(len(clean.writes)):
        vault = fresh()
        vault.die_at = dies_before
        with pytest.raises(_ProcessDied):
            _sign_out(None, vault)

        after = _restart(vault)
        queued = _queued(None, after)
        assert set(_fps(live)) <= set(queued)
        for ref, token in credentials:
            assert _stored(None, after, ref) or _fp(token) in queued
        assert (_fp(owner) in queued) == (_fp(machine) in queued)

        _sign_out(None, after)
        assert _queued(None, after) == sorted(_fps(live) + [_fp(owner), _fp(machine)])
        # Slots the index stopped listing before the process died are not read, and a wipe removes them.
        wipe_all_credentials(None, vault=after)
        assert [ref for ref in after.store if ref in pending_revoke_vault_refs()] == []


def test_dying_at_any_write_while_acknowledging_keeps_the_entries_not_acknowledged(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "ack.db"
    initialize(db_path)
    kept = [_machine_entry(1), _owner_entry(3)]
    delivered = _owner_entry(2)

    def fresh() -> tuple[_Vault, str]:
        vault = _Vault()
        enqueue_pending_revokes(
            db_path,
            [kept[0], delivered, kept[1]],
            vault=vault,
            allow_flush_on_overflow=False,
        )
        vault.writes.clear()
        by_print = {
            entry["tokenHash"]: entry["id"]
            for entry in read_pending_revokes(db_path, vault=vault)
        }
        return vault, by_print[_fp(delivered["token"])]

    clean, delivered_id = fresh()
    ack_pending_revokes(db_path, [delivered_id], vault=clean)
    # The index stops listing the entry first; its slot is deleted after that.
    assert clean.writes == [
        ("put", PENDING_REVOKE_VAULT_REF),
        ("delete", pending_revoke_slot_ref(1)),
    ]
    assert _queued(db_path, clean) == _fps(kept)
    for dies_before in range(len(clean.writes)):
        vault, delivered_id = fresh()
        vault.die_at = dies_before
        with pytest.raises(_ProcessDied):
            ack_pending_revokes(db_path, [delivered_id], vault=vault)

        after = _restart(vault)
        assert set(_fps(kept)) <= set(_queued(db_path, after))
        ack_pending_revokes(db_path, [delivered_id], vault=after)
        assert _queued(db_path, after) == _fps(kept)
        # A slot the index no longer lists is not read, and the next new entry takes its place.
        enqueue_pending_revokes(
            db_path, [_owner_entry(4)], vault=after, allow_flush_on_overflow=False
        )
        assert _queued(db_path, after) == _fps(kept + [_owner_entry(4)])
        assert len(_slots_in_store(after)) == 3 and _unlisted_slots(after) == []


def test_dying_at_any_write_while_retrying_keeps_what_the_hub_has_not_confirmed(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "flush.db"
    initialize(db_path)
    confirmed, refused, waiting = (
        _owner_entry(1),
        _owner_entry(2),
        _owner_entry(3, nextAttemptAt=_iso(T0 + timedelta(hours=1))),
    )
    answers = {_fp(confirmed["token"]): 200, _fp(refused["token"]): 503}

    def fresh() -> _Vault:
        vault = _Vault()
        enqueue_pending_revokes(
            db_path,
            [confirmed, refused, waiting],
            vault=vault,
            allow_flush_on_overflow=False,
        )
        vault.writes.clear()
        return vault

    clean = fresh()
    assert (
        flush_pending_revokes(db_path, HUB, vault=clean, client=_Hub(answers), now=T0)
        is False
    )
    # The retried entry's slot, the index, then the confirmed entry's slot.
    assert len(clean.writes) == 3
    assert _queued(db_path, clean) == _fps([refused, waiting])
    for dies_before in range(len(clean.writes)):
        vault = fresh()
        vault.die_at = dies_before
        with pytest.raises(_ProcessDied):
            flush_pending_revokes(
                db_path, HUB, vault=vault, client=_Hub(answers), now=T0
            )

        after = _restart(vault)
        assert set(_fps([refused, waiting])) <= set(_queued(db_path, after))
        # Asked again, the hub says the confirmed token is no longer valid, which also settles it.
        again = _Hub({**answers, _fp(confirmed["token"]): 401})
        assert (
            flush_pending_revokes(
                db_path, HUB, vault=after, client=again, now=T0 + timedelta(minutes=1)
            )
            is False
        )
        assert _queued(db_path, after) == _fps([refused, waiting])


@pytest.mark.parametrize("refused", ["the second new slot", "the index"])
def test_a_refused_write_leaves_the_queue_and_the_sign_in_exactly_as_they_were(
    tmp_path: Path, refused: str
) -> None:
    db_path = tmp_path / "refused.db"
    vault = _Vault()
    owner = _owner_token(80)
    machine_id, machine = _machine(80)
    _sign_in_locally(
        db_path, vault, owner=owner, machine=machine, machine_id=machine_id
    )
    stuck = [_machine_entry(1), _owner_entry(1)]
    enqueue_pending_revokes(db_path, stuck, vault=vault, allow_flush_on_overflow=False)
    before = _snapshot(vault)
    vault.refused.add(
        pending_revoke_slot_ref(3)
        if refused == "the second new slot"
        else PENDING_REVOKE_VAULT_REF
    )

    with pytest.raises(CodedError) as failure:
        _sign_out(db_path, vault)

    assert failure.value.code == "APP-903"
    # No half-queued pair, no slot left behind, both credentials still stored.
    assert _snapshot(vault) == before
    assert _queued(db_path, vault) == _fps(stuck)
    with connect(db_path) as connection:
        assert not read_setup_state(connection)["spokeConfig"].get("signedOut")

    vault.refused.clear()
    _sign_out(db_path, vault)
    assert _queued(db_path, vault) == sorted(_fps(stuck) + [_fp(owner), _fp(machine)])


def test_an_entry_the_store_fails_to_return_once_is_not_dropped(tmp_path: Path) -> None:
    db_path = tmp_path / "unread.db"
    initialize(db_path)
    vault = _Vault()
    older = [_machine_entry(1), _owner_entry(1)]
    enqueue_pending_revokes(db_path, older, vault=vault, allow_flush_on_overflow=False)

    vault.unreadable.add(pending_revoke_slot_ref(0))
    assert _queued(db_path, vault) == _fps(older[1:])
    enqueue_pending_revokes(
        db_path, [_owner_entry(2)], vault=vault, allow_flush_on_overflow=False
    )
    ack_pending_revokes(db_path, ["no-such-entry"], vault=vault)
    vault.unreadable.clear()

    assert _queued(db_path, vault) == _fps(older + [_owner_entry(2)])
    assert len(_slots_in_store(vault)) == 3 and _unlisted_slots(vault) == []


def test_an_index_write_that_lands_but_cannot_be_read_back_costs_no_place_in_the_queue() -> (
    None
):
    vault = _Vault()
    older = [_machine_entry(1), _owner_entry(1)]
    enqueue_pending_revokes(None, older, vault=vault, allow_flush_on_overflow=False)
    new = [_machine_entry(2), _owner_entry(2)]
    vault.read_back_fails_once.add(PENDING_REVOKE_VAULT_REF)

    with pytest.raises(CodedError) as failure:
        enqueue_pending_revokes(None, new, vault=vault, allow_flush_on_overflow=False)

    assert failure.value.code == "APP-903"
    # The index did land, so the slots it lists were left alone: nothing listed is missing.
    assert _listed_but_missing(vault) == []
    assert _queued(None, vault) == _fps(older + new)

    rest = [
        _owner_entry(100 + n) for n in range(MAX_PENDING_REVOKES - len(older + new))
    ]
    for entry in rest:
        enqueue_pending_revokes(
            None, [entry], vault=vault, allow_flush_on_overflow=False
        )
    assert pending_revoke_count(None, vault=vault) == MAX_PENDING_REVOKES
    assert _queued(None, vault) == _fps(older + new + rest)
    assert _listed_but_missing(vault) == [] and _unlisted_slots(vault) == []


def test_a_listed_slot_that_holds_no_entry_or_repeats_one_is_cleared_on_the_next_change() -> (
    None
):
    vault = _Vault()
    kept = _owner_entry(1)
    enqueue_pending_revokes(
        None,
        [kept, _owner_entry(2), _owner_entry(3), _owner_entry(4)],
        vault=vault,
        allow_flush_on_overflow=False,
    )
    vault.store[pending_revoke_slot_ref(1)] = "not a queue entry"
    vault.store[pending_revoke_slot_ref(2)] = json.dumps(
        {"kind": "owner_logout", "hubUrl": HUB}
    )
    vault.store[pending_revoke_slot_ref(3)] = vault.store[pending_revoke_slot_ref(0)]

    assert _queued(None, vault) == _fps([kept])
    enqueue_pending_revokes(
        None, [_owner_entry(5)], vault=vault, allow_flush_on_overflow=False
    )

    assert _queued(None, vault) == _fps([kept, _owner_entry(5)])
    assert _slots_in_store(vault) == [
        pending_revoke_slot_ref(0),
        pending_revoke_slot_ref(4),
    ]
    assert _listed_but_missing(vault) == [] and _unlisted_slots(vault) == []


# -- expired entries -----------------------------------------------------------------------------


def test_an_entry_is_dropped_only_once_its_token_cannot_still_be_valid(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db_path = tmp_path / "expiry.db"
    initialize(db_path)
    vault = _Vault()
    stuck = [
        _owner_entry(1, createdAt=_iso(T0)),
        _machine_entry(1) | {"createdAt": _iso(T0)},
    ]
    enqueue_pending_revokes(db_path, stuck, vault=vault, allow_flush_on_overflow=False)
    # Refused for good: these never drain.
    hub = _Hub({fingerprint: 403 for fingerprint in _fps(stuck)})

    last_moment = T0 + PENDING_REVOKE_MAX_AGE - timedelta(seconds=1)
    assert (
        flush_pending_revokes(db_path, HUB, vault=vault, client=hub, now=last_moment)
        is False
    )
    assert sorted(hub.calls) == _fps(stuck)
    assert _queued(db_path, vault) == _fps(stuck)

    hub.calls.clear()
    caplog.set_level(logging.WARNING, logger="spend_app.connection_secrets")
    assert (
        flush_pending_revokes(
            db_path, HUB, vault=vault, client=hub, now=T0 + PENDING_REVOKE_MAX_AGE
        )
        is True
    )
    assert hub.calls == []  # not sent anywhere: there is nothing left to revoke
    assert read_pending_revokes(db_path, vault=vault) == []
    assert [ref for ref in vault.store if ref in pending_revoke_vault_refs()] == []
    lines = [
        record.getMessage()
        for record in caplog.records
        if "expired" in record.getMessage()
    ]
    assert lines == [
        "Dropped 2 pending credential revocation(s) queued more than 210 days ago: their tokens have expired"
    ]


def test_the_longest_wait_outlasts_every_token_a_hub_issues(tmp_path: Path) -> None:
    longest = max(
        auth_model.MACHINE_DAYS,
        auth_model.LEGACY_MACHINE_DAYS,
        auth_model.SESSION_DAYS,
        auth_model.SESSION_ABSOLUTE_DAYS,
        cloud_auth_store.MACHINE_DAYS,
        cloud_auth_store.SESSION_DAYS,
        cloud_auth_store.SESSION_ABSOLUTE_DAYS,
    )
    assert PENDING_REVOKE_MAX_AGE >= timedelta(days=longest + 30)

    # Against the hub's own checks: a token issued at T0 is refused long before an entry queued at T0 is dropped.
    hub_db = tmp_path / "hub.db"
    initialize(hub_db)
    auth_model.ensure_schema(hub_db)
    machine_token = sync.register_machine(
        hub_db, name="Northwind-PC", os_name="Windows 11", now=T0
    )["token"]
    with connect(hub_db) as connection:
        session_token = auth_model.create_session(
            connection, auth_model.Principal("owner", "owner-1", "owner"), now=T0
        )["sessionToken"]
    just_valid = timedelta(seconds=1)
    still_kept = T0 + PENDING_REVOKE_MAX_AGE - timedelta(seconds=1)

    assert sync.authenticate_machine_token(
        hub_db,
        machine_token,
        now=T0 + timedelta(days=auth_model.MACHINE_DAYS) - just_valid,
    )
    assert (
        sync.authenticate_machine_token(hub_db, machine_token, now=still_kept) is None
    )
    assert auth_model.authenticate_session(
        hub_db,
        session_token,
        now=T0 + timedelta(days=auth_model.SESSION_DAYS) - just_valid,
    )
    assert (
        auth_model.authenticate_session(hub_db, session_token, now=still_kept) is None
    )


@pytest.mark.parametrize(
    "age", ["one day short of the limit", "one day past the limit"]
)
def test_expired_entries_do_not_keep_a_full_queue_closed_and_younger_ones_are_never_dropped(
    tmp_path: Path, age: str
) -> None:
    db_path = tmp_path / "full.db"
    vault = _Vault()
    owner = _owner_token(90)
    machine_id, machine = _machine(90)
    _sign_in_locally(
        db_path, vault, owner=owner, machine=machine, machine_id=machine_id
    )
    shift = (
        timedelta(days=1) if age == "one day short of the limit" else -timedelta(days=1)
    )
    queued_at = _iso(datetime.now(UTC) - PENDING_REVOKE_MAX_AGE + shift)
    old = [_owner_entry(n, createdAt=queued_at) for n in range(MAX_PENDING_REVOKES)]
    enqueue_pending_revokes(db_path, old, vault=vault, allow_flush_on_overflow=False)

    if age == "one day short of the limit":
        assert _queued(db_path, vault) == _fps(old)
        with pytest.raises(CodedError) as full:
            _sign_out(db_path, vault)
        assert full.value.code == "APP-903"
        assert _queued(db_path, vault) == _fps(old)
        assert _stored(db_path, vault, OWNER_SESSION_VAULT_REF)
    else:
        _sign_out(db_path, vault)
        assert _queued(db_path, vault) == sorted([_fp(owner), _fp(machine)])
        assert not _stored(db_path, vault, OWNER_SESSION_VAULT_REF)
        assert len(_slots_in_store(vault)) == 2 and _unlisted_slots(vault) == []


def test_an_entry_with_no_readable_queue_time_is_never_treated_as_expired(
    tmp_path: Path,
) -> None:
    vault = _Vault()
    undated = _owner_entry(1, createdAt="not a time")
    enqueue_pending_revokes(None, [undated], vault=vault, allow_flush_on_overflow=False)
    hub = _Hub({_fp(undated["token"]): 403})

    far_future = T0 + PENDING_REVOKE_MAX_AGE * 10
    assert (
        flush_pending_revokes(None, HUB, vault=vault, client=hub, now=far_future)
        is False
    )
    assert _queued(None, vault) == _fps([undated])


def test_queuing_a_new_entry_drops_an_expired_one_and_keeps_a_younger_one(
    caplog: pytest.LogCaptureFixture,
) -> None:
    vault = _Vault()
    today = datetime.now(UTC)
    expired = _owner_entry(
        1, createdAt=_iso(today - PENDING_REVOKE_MAX_AGE - timedelta(days=1))
    )
    younger = _owner_entry(
        2, createdAt=_iso(today - PENDING_REVOKE_MAX_AGE + timedelta(days=1))
    )
    enqueue_pending_revokes(
        None, [expired, younger], vault=vault, allow_flush_on_overflow=False
    )
    assert _queued(None, vault) == _fps([expired, younger])

    caplog.set_level(logging.WARNING, logger="spend_app.connection_secrets")
    enqueue_pending_revokes(
        None, [_owner_entry(3)], vault=vault, allow_flush_on_overflow=False
    )

    assert _queued(None, vault) == _fps([younger, _owner_entry(3)])
    assert len(_slots_in_store(vault)) == 2
    assert _listed_but_missing(vault) == [] and _unlisted_slots(vault) == []
    lines = [
        record.getMessage()
        for record in caplog.records
        if "expired" in record.getMessage()
    ]
    assert lines == [
        "Dropped 1 pending credential revocation(s) queued more than 210 days ago: their tokens have expired"
    ]


# -- clearing --------------------------------------------------------------------------------------


def test_wiping_credentials_removes_every_entry_the_queue_can_occupy(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wipe.db"
    vault = _Vault()
    owner = _owner_token(95)
    machine_id, machine = _machine(95)
    _sign_in_locally(
        db_path, vault, owner=owner, machine=machine, machine_id=machine_id
    )
    enqueue_pending_revokes(
        db_path,
        [_owner_entry(1), _machine_entry(2), _owner_entry(3)],
        vault=vault,
        allow_flush_on_overflow=False,
    )
    # Also what a crash can leave behind and what an older build may have written.
    vault.store[pending_revoke_slot_ref(MAX_PENDING_REVOKES - 1)] = vault.store[
        pending_revoke_slot_ref(0)
    ]
    vault.put(_blob([_stored_by_0620(9)]), LEGACY_PENDING_REVOKE_VAULT_REF)
    queue_refs = [ref for ref in vault.store if ref in pending_revoke_vault_refs()]
    # The index, three listed slots, one unlisted slot, the old single entry.
    assert len(queue_refs) == 6
    stored_before = len(vault.store)

    result = wipe_all_credentials(db_path, vault=vault)

    assert result == {"ok": True, "removed": stored_before}
    assert _refs(vault) == []
    assert read_pending_revokes(db_path, vault=vault) == []
