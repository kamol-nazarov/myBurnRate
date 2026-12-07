"""Repair of organization buckets stored twice (audit finding T1a-1).

Every database here is synthetic and lives under ``tmp_path``. The doubled
state is built the way 0.6.20 stored it: one pass under the scoped id and one
pass, after a failed identity lookup, under the unscoped id.
"""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from spend_app import connections
from spend_app import db as db_module
from spend_app.adapters import anthropic_admin, openai_admin
from spend_app.adapters.common import persist_rows
from spend_app.aggregate import _cost_buckets
from spend_app.db import (
    ORGANIZATION_TWIN_REPAIR_KEY,
    UnpricedUsageEvent,
    UsageEvent,
    connect,
    initialize,
    record_coverage_gap,
    record_pricing_gap,
    remove_unscoped_organization_twins,
    upsert_unpriced_event,
    upsert_usage_event,
)
from spend_app.organization import organization_scope, scoped_raw_id
from spend_app.organization_store import (
    SCOPE_MEMORY_PREFIX,
    UNCONFIRMED_SCOPE_REASON,
    remove_unscoped_twins,
)
from spend_app.pricing import PricingEngine
from spend_app.providers import REGISTRY
from spend_app.sync import export_sync_batch
from spend_app.timeutil import iso_utc
from tests_spend.test_api import make_settings
from tests_spend.test_connections_unit import (
    FakeInspector,
    FakeVault,
    MemoryStore,
    body,
)
from tests_spend.test_organization_accounting import (
    ANTHROPIC_ORGANIZATION,
    DAY,
    END,
    ONE_BUCKET,
    START,
    _anthropic_pass,
    _new_process,
    _openai_bucket,
    _organization_state,
    _send,
)

SOURCE = "anthropic_admin"
SCOPE = organization_scope(SOURCE, ANTHROPIC_ORGANIZATION)
DOUBLED = {
    "rows": 2,
    "costRows": 2,
    "tokens": 200_000,
    "events": 2,
    "charges": Decimal("15.00"),
    "unknown": 1,
    "warning": "Some organization usage has no verified account identity and may overlap.",
}
USAGE_PAGE = {
    "data": [
        {
            "starting_at": iso_utc(START),
            "ending_at": iso_utc(END),
            "results": [
                {
                    "model": "claude-haiku-5-5",
                    "uncached_input_tokens": 99_000,
                    "cache_creation": {"ephemeral_5m_input_tokens": 1_000},
                    "context_window": "0-200k",
                }
            ],
        }
    ]
}
COST_PAGE = {
    "data": [
        {
            "starting_at": iso_utc(DAY - timedelta(days=1)),
            "ending_at": iso_utc(DAY),
            "results": [
                {
                    "currency": "USD",
                    "amount": "750",
                    "workspace_id": None,
                    "description": "Claude usage",
                    "cost_type": "tokens",
                }
            ],
        }
    ]
}
TABLES = (
    "usage_events",
    "unpriced_usage_events",
    "provider_cost_buckets",
    "usage_changes",
    "provider_cost_changes",
    "coverage_gap_events",
    "pricing_gap_events",
)


@pytest.fixture
def pricing(tmp_path):
    return PricingEngine.load(make_settings(tmp_path / "unused.db").pricing_path)


@pytest.fixture(autouse=True)
def _fixed_ingest_clock(monkeypatch):
    monkeypatch.setattr("spend_app.adapters.common.utc_now", lambda: iso_utc(START))


def _store_as_0620(settings, pricing, *, confirmed):
    """Persist one reporting pass the way 0.6.20 did, with no memory of the scope."""
    usage = anthropic_admin.parse_usage(USAGE_PAGE)
    costs = anthropic_admin.parse_costs(COST_PAGE)
    if confirmed:
        usage = [
            replace(
                row, raw_id=scoped_raw_id(row.raw_id, SCOPE), organization_scope=SCOPE
            )
            for row in usage
        ]
        costs = [
            replace(
                row, raw_id=scoped_raw_id(row.raw_id, SCOPE), organization_scope=SCOPE
            )
            for row in costs
        ]
    persist_rows(
        database_path=settings.database_path,
        pricing=pricing,
        source=SOURCE,
        usage_rows=usage,
        cost_rows=costs,
    )


def _doubled(tmp_path, name, pricing):
    settings = make_settings(tmp_path / name / "spend.db")
    _store_as_0620(settings, pricing, confirmed=True)
    _store_as_0620(settings, pricing, confirmed=False)
    return settings


def _first_start_of_this_release(settings):
    """Open a database that an earlier release wrote: the repair has not run on it."""
    with connect(settings.database_path) as connection:
        connection.execute(
            "DELETE FROM app_meta WHERE key=?", (ORGANIZATION_TWIN_REPAIR_KEY,)
        )
    db_module._ORGANIZATION_TWIN_CHECKED.clear()
    initialize(settings.database_path)


def _repair_receipt(settings):
    with connect(settings.database_path) as connection:
        row = connection.execute(
            "SELECT value FROM app_meta WHERE key=?", (ORGANIZATION_TWIN_REPAIR_KEY,)
        ).fetchone()
    return json.loads(row[0])


def _backups(settings):
    return list(
        (settings.database_path.parent / "backups").glob(
            "pre-organization-twin-repair-*.db"
        )
    )


def _scope_memory(settings):
    with connect(settings.database_path) as connection:
        return {
            key.removeprefix(SCOPE_MEMORY_PREFIX): json.loads(value)
            for key, value in connection.execute(
                "SELECT key, value FROM app_meta WHERE key LIKE ?",
                (SCOPE_MEMORY_PREFIX + "%",),
            )
        }


def _contents(settings):
    with connect(settings.database_path) as connection:
        return {
            table: [
                tuple(row)
                for row in connection.execute(f"SELECT * FROM {table} ORDER BY 1")
            ]
            for table in TABLES
        } | {"scopeMemory": _scope_memory(settings)}


def _identifiers(settings, table="usage_events"):
    with connect(settings.database_path) as connection:
        return sorted(
            row[0] for row in connection.execute(f"SELECT raw_id FROM {table}")
        )


def test_a_fresh_database_has_nothing_to_repair(tmp_path, pricing):
    settings = make_settings(tmp_path / "fresh" / "spend.db")
    initialize(settings.database_path)
    assert _repair_receipt(settings)["removedEvents"] == 0
    assert _backups(settings) == []
    assert _scope_memory(settings) == {}
    assert remove_unscoped_organization_twins(settings.database_path) == 0

    # Collection on it then stores one bucket per provider bucket.
    for lookup in ("ok", "500", "ok", "timeout"):
        _anthropic_pass(settings, pricing, lookup=lookup)
        assert _organization_state(settings, pricing) == ONE_BUCKET
    assert _backups(settings) == []


def test_the_repair_reads_one_bucket_from_a_doubled_database(tmp_path, pricing):
    settings = _doubled(tmp_path, "doubled", pricing)
    assert _organization_state(settings, pricing) == DOUBLED

    _first_start_of_this_release(settings)

    assert _organization_state(settings, pricing) == ONE_BUCKET
    for table in ("usage_events", "provider_cost_buckets"):
        (kept,) = _identifiers(settings, table)
        assert kept.endswith(f":org:{SCOPE}")
    assert _repair_receipt(settings)["removedEvents"] == 2
    # A verified copy of the database as it was is kept beside it.
    (backup,) = _backups(settings)
    with closing(sqlite3.connect(backup)) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 2
        )
    # Scoped buckets exist, but nothing yet proves which key they belong to.
    assert _scope_memory(settings) == {SOURCE: {"credential": None, "scope": None}}


def test_running_the_repair_again_changes_nothing(tmp_path, pricing):
    settings = _doubled(tmp_path, "doubled", pricing)
    _first_start_of_this_release(settings)
    repaired = _contents(settings)
    receipt = _repair_receipt(settings)

    # The recorded marker makes a later start a single lookup.
    assert remove_unscoped_organization_twins(settings.database_path) == 0
    initialize(settings.database_path)
    assert _repair_receipt(settings) == receipt
    assert _contents(settings) == repaired

    # The operation itself finds nothing left, even without the marker.
    with connect(settings.database_path) as connection:
        assert remove_unscoped_twins(connection) == 0
    _first_start_of_this_release(settings)
    assert _repair_receipt(settings)["removedEvents"] == 0
    assert _contents(settings) == repaired
    assert len(_backups(settings)) == 1
    assert _organization_state(settings, pricing) == ONE_BUCKET


def _event(raw_id, *, source="openai_admin", scope=None, tokens=100):
    return {
        "source": source,
        "tool_key": "codex",
        "model_key": "gpt-6-astra",
        "occurred_at": iso_utc(START),
        "session_id": None,
        "project": None,
        "input_tokens": tokens,
        "cached_input_tokens": 0,
        "cache_write_tokens": 0,
        "cache_write_1h_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": None,
        "cost_usd": None,
        "raw_id": raw_id,
        "ingested_at": iso_utc(START),
        "organization_scope": scope,
    }


def test_the_repair_removes_only_unscoped_rows_whose_own_twin_is_stored(tmp_path):
    settings = make_settings(tmp_path / "mixed" / "spend.db")
    initialize(settings.database_path)
    scope = organization_scope("openai_admin", "org-alpha")
    other_scope = organization_scope("anthropic_admin", ANTHROPIC_ORGANIZATION)

    def bucket(letter):
        return "openai-usage:" + letter * 64

    with connect(settings.database_path) as connection:
        for row in (
            # A twinned pair: the unscoped copy goes.
            _event(bucket("a")),
            _event(scoped_raw_id(bucket("a"), scope), scope=scope),
            # An unscoped bucket never stored under a scope stays.
            _event(bucket("b")),
            # A scoped bucket with no unscoped copy stays.
            _event(scoped_raw_id(bucket("c"), scope), scope=scope),
            # The look-alike belongs to another source, so it is not a twin.
            _event(bucket("d")),
            _event(
                scoped_raw_id(bucket("d"), other_scope),
                source="anthropic_admin",
                scope=other_scope,
            ),
            # Usage from a local tool is never an organization bucket.
            _event("local-1", source="codex_local"),
            _event(scoped_raw_id("local-1", scope), source="codex_local", scope=scope),
            # Another computer's copy is matched only with that computer's twin.
            _event("m:desktop:" + bucket("a")),
            _event("m:laptop:" + bucket("e")),
            _event("m:laptop:" + scoped_raw_id(bucket("e"), scope), scope=scope),
        ):
            upsert_usage_event(connection, UsageEvent(**row, computed_cost_usd=0.0))
        # A copy still waiting for a price is a twin of the priced scoped row.
        upsert_unpriced_event(
            connection,
            UnpricedUsageEvent(
                **_event(bucket("c")), unclassified_tokens=0, telemetry_complete=True
            ),
        )
        for raw_id in (bucket("c"), bucket("b")):
            record_coverage_gap(
                connection,
                raw_id=raw_id,
                source="openai_admin",
                tool_key="codex",
                model_key="gpt-6-astra",
                occurred_at=iso_utc(START),
                issue="synthetic",
            )
            record_pricing_gap(
                connection,
                model_key="gpt-6-astra",
                source="openai_admin",
                occurred_at=iso_utc(START),
                raw_id=raw_id,
            )

    _first_start_of_this_release(settings)

    assert _repair_receipt(settings)["removedEvents"] == 3
    assert _identifiers(settings) == sorted(
        [
            scoped_raw_id(bucket("a"), scope),
            bucket("b"),
            scoped_raw_id(bucket("c"), scope),
            bucket("d"),
            scoped_raw_id(bucket("d"), other_scope),
            "local-1",
            scoped_raw_id("local-1", scope),
            "m:desktop:" + bucket("a"),
            "m:laptop:" + scoped_raw_id(bucket("e"), scope),
        ]
    )
    assert _identifiers(settings, "unpriced_usage_events") == []
    # Notes about a removed copy go with it; notes about kept rows stay.
    assert _identifiers(settings, "coverage_gap_events") == [bucket("b")]
    assert _identifiers(settings, "pricing_gap_events") == [bucket("b")]
    # Only this computer's own scoped buckets count as a scope seen here.
    assert _scope_memory(settings) == {
        "anthropic_admin": {"credential": None, "scope": None},
        "openai_admin": {"credential": None, "scope": None},
    }


def test_a_hub_ends_with_the_same_totals_after_the_repair(tmp_path, pricing):
    spoke = _doubled(tmp_path, "spoke", pricing)
    hub = make_settings(tmp_path / "hub" / "spend.db")
    batch, cursor = export_sync_batch(spoke.database_path)
    _send(hub, pricing, "laptop", batch)
    assert _organization_state(hub, pricing) == DOUBLED

    _first_start_of_this_release(spoke)
    assert _organization_state(spoke, pricing) == ONE_BUCKET

    batch, cursor = export_sync_batch(spoke.database_path, cursor=cursor)
    # The removal travels as an ordinary journaled usage correction.
    assert [change["kind"] for change in batch["usageChanges"]["changes"]] == ["delete"]
    _send(hub, pricing, "laptop", batch)
    _send(hub, pricing, "laptop", batch)  # duplicate network delivery
    assert _organization_state(hub, pricing) == ONE_BUCKET
    assert _identifiers(hub) == [f"m:laptop:{kept}" for kept in _identifiers(spoke)]

    # Nothing is left to send, and a second repair gives the hub nothing new.
    batch, cursor = export_sync_batch(spoke.database_path, cursor=cursor)
    assert batch["usageChanges"]["changes"] == []
    assert "providerCosts" not in batch
    _first_start_of_this_release(spoke)
    batch, _ = export_sync_batch(spoke.database_path, cursor=cursor)
    assert batch["usageChanges"]["changes"] == []
    assert "providerCosts" not in batch
    _send(hub, pricing, "laptop", batch)
    assert _organization_state(hub, pricing) == ONE_BUCKET


def test_a_hub_repairs_the_copies_it_already_holds(tmp_path, pricing):
    spoke = _doubled(tmp_path, "spoke", pricing)
    hub = make_settings(tmp_path / "hub" / "spend.db")
    batch, _ = export_sync_batch(spoke.database_path)
    _send(hub, pricing, "laptop", batch)
    assert _organization_state(hub, pricing) == DOUBLED

    _first_start_of_this_release(hub)

    assert _organization_state(hub, pricing) == ONE_BUCKET
    assert _repair_receipt(hub)["removedEvents"] == 2
    assert len(_backups(hub)) == 1
    # A hub collected nothing itself, so it has no organization of its own to remember.
    assert _scope_memory(hub) == {}
    # It does not echo another computer's rows back out.
    exported, _ = export_sync_batch(hub.database_path)
    assert exported["usageChanges"]["changes"] == []
    assert "providerCosts" not in exported


def test_a_hub_replaces_only_the_same_computers_unscoped_charge(tmp_path, pricing):
    laptop = _doubled(tmp_path, "laptop", pricing)
    desktop = make_settings(tmp_path / "desktop" / "spend.db")
    _store_as_0620(desktop, pricing, confirmed=False)
    hub = make_settings(tmp_path / "hub" / "spend.db")
    cursors = {}
    for machine, settings in (("laptop", laptop), ("desktop", desktop)):
        batch, cursors[machine] = export_sync_batch(settings.database_path)
        _send(hub, pricing, machine, batch)

    def charges(machine="all"):
        with connect(hub.database_path) as connection:
            return _cost_buckets(
                connection, DAY - timedelta(days=1), DAY + timedelta(days=1), machine
            ).get(SOURCE)

    assert charges() == Decimal("22.50")

    _first_start_of_this_release(laptop)
    batch, _ = export_sync_batch(laptop.database_path, cursor=cursors["laptop"])
    _send(hub, pricing, "laptop", batch)

    assert charges("laptop") == Decimal("7.50")
    # A computer that never confirmed an organization keeps its own copy.
    assert charges("desktop") == Decimal("7.50")
    assert charges() == Decimal("15.00")
    assert len(_identifiers(hub, "provider_cost_buckets")) == 2


def test_a_hub_follows_when_a_first_confirmed_organization_replaces_unscoped_copies(
    tmp_path, pricing
):
    spoke = make_settings(tmp_path / "spoke" / "spend.db")
    hub = make_settings(tmp_path / "hub" / "spend.db")
    unknown = {**ONE_BUCKET, "unknown": 1, "warning": DOUBLED["warning"]}

    # No organization was ever confirmed here, so the pass is stored unscoped.
    assert _anthropic_pass(spoke, pricing, lookup="500")["status"] == "success"
    batch, cursor = export_sync_batch(spoke.database_path)
    _send(hub, pricing, "laptop", batch)
    assert _organization_state(spoke, pricing) == unknown
    assert _organization_state(hub, pricing) == unknown

    # The first confirmation replaces those copies here and on the hub.
    assert _anthropic_pass(spoke, pricing, lookup="ok")["status"] == "success"
    assert _organization_state(spoke, pricing) == ONE_BUCKET
    batch, cursor = export_sync_batch(spoke.database_path, cursor=cursor)
    _send(hub, pricing, "laptop", batch)
    assert _organization_state(hub, pricing) == ONE_BUCKET
    assert _identifiers(hub) == [f"m:laptop:{kept}" for kept in _identifiers(spoke)]


def test_an_upgraded_install_waits_for_the_provider_to_confirm_again(tmp_path, pricing):
    settings = make_settings(tmp_path / "upgraded" / "spend.db")
    _store_as_0620(settings, pricing, confirmed=True)
    _first_start_of_this_release(settings)
    saved_key = {"credential_ref": "burnrate-synthetic-one"}

    # Scoped buckets are stored, but this release has not seen which key they
    # belong to. An unconfirmed pass must not add unscoped copies of them.
    outcome = _anthropic_pass(
        settings, pricing, lookup="500", uncached=79_000, **saved_key
    )
    assert (outcome["status"], outcome["reason"]) == (
        "failed",
        UNCONFIRMED_SCOPE_REASON,
    )
    assert _organization_state(settings, pricing) == ONE_BUCKET

    assert (
        _anthropic_pass(settings, pricing, lookup="ok", **saved_key)["status"]
        == "success"
    )
    _new_process()
    outcome = _anthropic_pass(
        settings, pricing, lookup="timeout", uncached=79_000, **saved_key
    )
    assert outcome["status"] == "success"
    assert _organization_state(settings, pricing) == {**ONE_BUCKET, "tokens": 80_000}


def test_an_unreadable_scope_record_still_blocks_unscoped_copies(tmp_path, pricing):
    settings = make_settings(tmp_path / "damaged" / "spend.db")
    assert _anthropic_pass(settings, pricing, lookup="ok")["status"] == "success"
    with connect(settings.database_path) as connection:
        connection.execute(
            "UPDATE app_meta SET value='not json' WHERE key=?",
            (SCOPE_MEMORY_PREFIX + SOURCE,),
        )
    _new_process()
    outcome = _anthropic_pass(
        settings, pricing, lookup="500", credential_ref="burnrate-synthetic-one"
    )
    assert outcome["status"] == "failed"
    assert _organization_state(settings, pricing) == ONE_BUCKET


def test_a_saved_key_is_followed_from_the_connection_to_the_collector(
    tmp_path, pricing, monkeypatch
):
    """The connection's credential reference decides reuse; the key is never compared."""
    for name in ("OPENAI_ADMIN_KEY", "ANTHROPIC_ADMIN_KEY"):
        monkeypatch.delenv(name, raising=False)
    settings = make_settings(tmp_path / "managed" / "spend.db")
    service = connections.Service(
        settings, MemoryStore(), FakeInspector(), FakeVault(), Mock()
    )
    monkeypatch.setattr(connections, "Service", lambda _settings: service)
    spec = REGISTRY.get("openai_admin")
    window = {"start": START, "end": END + timedelta(days=1)}
    provider = SimpleNamespace(organization="org-alpha", tokens=100, keys=[])

    def handler(request):
        provider.keys.append(request.headers["authorization"])
        usage = _openai_bucket(input_tokens=provider.tokens)
        headers = (
            {"openai-organization": provider.organization}
            if provider.organization
            else {}
        )
        payload = (
            {"data": [], "has_more": False}
            if request.url.path.endswith("/costs")
            else usage
        )
        return httpx.Response(200, json=payload, headers=headers)

    def collect():
        def ingest(**kwargs):
            # The collector builds its own client from the key; keep the
            # transport synthetic and the key header observable.
            with httpx.Client(
                transport=httpx.MockTransport(handler),
                headers={"Authorization": f"Bearer {kwargs['admin_key']}"},
            ) as client:
                return openai_admin.ingest(client=client, **kwargs)

        return connections.execute(settings, pricing, spec, ingest, window)

    def stored():
        with connect(settings.database_path) as connection:
            return {
                row[0]: row[1]
                for row in connection.execute(
                    "SELECT organization_scope, input_tokens FROM usage_events"
                )
            }

    alpha = organization_scope("openai_admin", "org-alpha")
    service.mutate(body("openai_admin", location="", mode="api", secret="first-key"))
    assert collect()["status"] == "success"
    assert stored() == {alpha: 100}

    # The app restarts and the provider omits the organization: the saved
    # key is recognised by its reference and keeps its bucket current.
    _new_process()
    provider.organization, provider.tokens = None, 150
    assert collect()["status"] == "success"
    assert stored() == {alpha: 150}

    # The key is replaced. Until the provider confirms an organization for the
    # new key, nothing is filed under the previous one and nothing is unscoped.
    service.mutate(
        body("openai_admin", revision=1, location="", mode="api", secret="second-key")
    )
    provider.tokens = 900
    for restart in (False, True):
        if restart:
            _new_process()
        assert collect()["status"] == "failed"
        assert stored() == {alpha: 150}
    assert provider.keys[-1] == "Bearer second-key"

    beta = organization_scope("openai_admin", "org-beta")
    provider.organization = "org-beta"
    assert collect()["status"] == "success"
    _new_process()
    provider.organization, provider.tokens = None, 950
    assert collect()["status"] == "success"
    assert stored() == {alpha: 150, beta: 950}
