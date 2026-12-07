"""A restored hub is caught up by its computers, and a refused sync is reported."""

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from spend_app import freshness, setup_wizard, sync_backoff
from spend_app.adapters.usage_repair import delete_event
from spend_app.config import Settings
from spend_app.db import (
    ProviderCostBucket,
    UsageEvent,
    backup_database,
    connect,
    initialize,
    prune_usage_changes,
    upsert_agent_run,
    upsert_cost_bucket,
    upsert_quota,
    upsert_usage_event,
)
from spend_app.pricing import PricingEngine
from spend_app.sync import (
    apply_sync_push,
    export_sync_batch,
    read_sync_cursor,
    sync_once,
)
from spend_app.sync_continuity import hub_usage_head, journal_mark

NOW = datetime(2026, 11, 9, 12, tzinfo=UTC)
STAMP = NOW.isoformat()
ROOT = Path(__file__).resolve().parents[1]
HUB_URL = "https://hub.test"
TOKEN = "br_m_laptop_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
HEAD_KEY = "sync.received.usage_head.v1:laptop"
NUMBER_KEY = "sync.received.usage_changes.v1:laptop"
ABC = {"m:laptop:a": 100, "m:laptop:b": 20, "m:laptop:c": 30}
ABCD = {**ABC, "m:laptop:d": 7}
run_spoke_sync = setup_wizard.maybe_run_configured_spoke_sync

# What a 0.6.20 computer sends and a 0.6.20 hub answers. Recovery stays inside both.
REQUEST_0620 = {
    *("machine", "usageEvents", "unpricedEvents", "sessions", "agentRuns", "quotas"),
    *("replaceAgentRuns", "usageChanges", "usageContinuity", "providerCosts"),
}
CHANGES_0620 = {"version", "after", "through", "changes", "hasMore"}
CONTINUITY_0620 = {"stream", "afterMark", "marks", "revisions", "rebase"}
ACCEPTED_0620 = {
    *("ok", "machineId", "eventsWritten", "receivedAt", "tokenExpiresAt"),
    *("rotationRequired", "providerCostsAck", "usageChangeSeq", "usageChangesSkipped"),
    *("usageContinuity", "usageLegacyConflicts"),
}
REFUSED_0620 = {
    *("ok", "machineId", "eventsWritten", "usageChangeSeq", "usageContinuity"),
    *("usageRetry", "usageLegacyConflicts"),
}


def event(raw_id, tokens):
    counts = (tokens, 0, 0, 0, 1, None, None, 0.01)
    place = ("codex_local", "codex", "gpt-6-astra", STAMP, "fixture-session", "fixture")
    return UsageEvent(*place, *counts, raw_id, STAMP)


@pytest.fixture
def pair(tmp_path):
    local, hub = tmp_path / "local.db", tmp_path / "hub.db"
    initialize(local)
    initialize(hub)
    return local, hub, PricingEngine.load(ROOT / "pricing")


class Hub:
    """The real hub code on a temp database, behind the injected HTTP client."""

    def __init__(self, database, pricing):
        self.database, self.pricing = database, pricing
        self.before_reply = None
        self.batches = []

    def post(self, _url, *, json, **_kwargs):
        assert set(json) <= REQUEST_0620
        assert set(json["usageChanges"]) == CHANGES_0620
        assert set(json["usageContinuity"]) <= CONTINUITY_0620
        result = apply_sync_push(
            self.database, self.pricing, machine_id="laptop", body=json, now=NOW
        )
        self.batches.append((json, result))
        if self.before_reply:
            self.before_reply(json, result)
        return SimpleNamespace(status_code=200, json=lambda: result)

    def sent(self):
        return {
            change["raw_id"]
            for body, _ in self.batches
            for change in body["usageChanges"]["changes"]
        }

    def rebases(self):
        return [body["usageContinuity"].get("rebase") for body, _ in self.batches]


class StuckHub:
    """A hub that answers every request from the same older position."""

    def __init__(self, head):
        self.head, self.posts = head, 0

    def post(self, _url, *, json, **_kwargs):
        self.posts += 1
        reply = {"ok": True, "machineId": "laptop", "eventsWritten": 0}
        reply.update(usageChangeSeq=self.head["through"], usageContinuity=self.head)
        reply.update(usageRetry=True, usageLegacyConflicts=0)
        return SimpleNamespace(status_code=200, json=lambda: reply)


def sync(local, pricing, client):
    settings = SimpleNamespace(database_path=local)
    target = {"hub_url": HUB_URL, "token": TOKEN}
    return sync_once(settings, pricing, **target, collect_local=False, client=client)


def delivered(result):
    """The cycle was accepted and nothing is left waiting."""
    flags = ("usageRetry", "usageChangesPending", "usageRefused", "error")
    return result["ok"] is True and not any(result.get(flag) for flag in flags)


def add(local, *events):
    with connect(local) as db:
        for item in events:
            upsert_usage_event(db, item)


def add_quota(local, pct, minute):
    reading = {"provider_key": "claude-code", "limit_key": "weekly", "unit": "pct"}
    reading.update(label="Claude weekly window", source="claude_code_cache", pct=pct)
    with connect(local) as db:
        upsert_quota(db, **reading, polled_at=f"2026-11-09T11:{minute:02d}:00Z")


def weekly(pct):
    return ("claude-code", "weekly", pct, "sync:laptop:claude_code_cache")


def add_live_run(local, run_id):
    run = {"id": run_id, "name": "fixture run", "model_key": "gpt-6-astra"}
    with connect(local) as db:
        upsert_agent_run(db, **run, state="LIVE", started_at=STAMP, last_seen_at=STAMP)


def hub_rows(database):
    with connect(database) as db:
        rows = db.execute("SELECT raw_id, input_tokens FROM usage_events").fetchall()
    assert len(rows) == len({row[0] for row in rows})
    return dict(rows)


def hub_quotas(database):
    query = "SELECT provider_key, limit_key, pct, source FROM quotas ORDER BY polled_at"
    with connect(database) as db:
        return [tuple(row) for row in db.execute(query)]


def hub_runs(database):
    with connect(database) as db:
        return [row[0] for row in db.execute("SELECT id FROM agent_runs ORDER BY id")]


def hub_head(database):
    with connect(database) as db:
        return hub_usage_head(db, "laptop")


def cursor_matches_head(local, database):
    cursor, head = read_sync_cursor(local, HUB_URL), hub_head(database)
    with connect(local) as db:
        mark = journal_mark(db, cursor["change_seq"])
    position = (cursor["usage_stream"], cursor["change_seq"], mark)
    expected = (head["stream"], head["through"], head["mark"])
    return position == expected and "usage_rebase" not in cursor


def forget_acknowledged_checkpoints(local):
    """Leave the journal as 0.6.20 kept it: nothing before the acknowledged position."""
    position = read_sync_cursor(local, HUB_URL)["change_seq"]
    with connect(local) as db:
        db.execute("DELETE FROM usage_change_marks WHERE seq < ?", (position,))


def rolled_back(pair, tmp_path):
    """Three acknowledged changes; the hub is back at its backup of the first."""
    local, hub, pricing = pair
    client = Hub(hub, pricing)
    add(local, event("a", 100))
    assert delivered(sync(local, pricing, client))
    restored = backup_database(hub, tmp_path / "hub-restored.db")
    add(local, event("b", 20), event("c", 30))
    assert delivered(sync(local, pricing, client))
    assert hub_rows(hub) == ABC
    assert read_sync_cursor(local, HUB_URL)["change_seq"] == 3
    assert hub_head(restored)["through"] == 1
    return local, restored, pricing


def test_restored_hub_is_caught_up_without_user_action(pair, tmp_path):
    local, restored, pricing = rolled_back(pair, tmp_path)
    client = Hub(restored, pricing)
    add(local, event("d", 7))
    add_quota(local, 55.0, 30)
    add_live_run(local, "run-1")

    assert delivered(sync(local, pricing, client))

    assert hub_rows(restored) == ABCD
    assert hub_quotas(restored) == [weekly(55.0)]
    assert hub_runs(restored) == ["m:laptop:run-1"]
    assert cursor_matches_head(local, restored)
    assert hub_head(restored)["through"] == 4
    # Only what the hub lost travels again, on the same stream.
    assert client.sent() == {"b", "c", "d"}
    assert not any(client.rebases())
    # The next cycle is an ordinary one.
    posts = len(client.batches)
    again = sync(local, pricing, client)
    assert delivered(again) and again["eventsWritten"] == 0
    assert len(client.batches) == posts + 1
    assert hub_rows(restored) == ABCD


def test_restored_hub_receives_corrections_and_deletions_since_its_backup(
    pair, tmp_path
):
    local, hub, pricing = pair
    client = Hub(hub, pricing)
    add(local, event("kept", 100), event("removed", 20))
    sync(local, pricing, client)
    restored = backup_database(hub, tmp_path / "hub-restored.db")
    add(local, event("kept", 50), event("new", 30))
    with connect(local) as db:
        delete_event(db, "removed")
    sync(local, pricing, client)
    assert hub_rows(hub) == {"m:laptop:kept": 50, "m:laptop:new": 30}
    assert hub_rows(restored) == {"m:laptop:kept": 100, "m:laptop:removed": 20}

    assert delivered(sync(local, pricing, Hub(restored, pricing)))

    assert hub_rows(restored) == {"m:laptop:kept": 50, "m:laptop:new": 30}
    assert cursor_matches_head(local, restored)


def test_backup_older_than_the_kept_checkpoints_gets_everything_again(pair, tmp_path):
    local, restored, pricing = rolled_back(pair, tmp_path)
    forget_acknowledged_checkpoints(local)
    client = Hub(restored, pricing)
    add(local, event("d", 7))
    add_quota(local, 55.0, 30)
    add_live_run(local, "run-1")

    assert delivered(sync(local, pricing, client))

    assert hub_rows(restored) == ABCD
    assert hub_quotas(restored) == [weekly(55.0)]
    assert hub_runs(restored) == ["m:laptop:run-1"]
    assert cursor_matches_head(local, restored)
    # The hub's position cannot be proved in this journal, so every event travels
    # on a new branch that replaces the head the hub reported.
    assert client.sent() == {"a", "b", "c", "d"}
    assert any(client.rebases())
    again = sync(local, pricing, client)
    assert delivered(again) and again["eventsWritten"] == 0
    assert hub_rows(restored) == ABCD


@pytest.mark.parametrize("numeric_position", (None, 1))
def test_hub_without_a_checkpoint_for_this_computer_gets_everything_again(
    pair, tmp_path, numeric_position
):
    local, restored, pricing = rolled_back(pair, tmp_path)
    if numeric_position is None:
        # A backup from before this computer first synced.
        restored = tmp_path / "hub-before-first-sync.db"
        initialize(restored)
    else:
        # A backup from before hubs kept checkpoints holds only a number.
        with connect(restored) as db:
            db.execute("DELETE FROM app_meta WHERE key=?", (HEAD_KEY,))
            number = db.execute("SELECT value FROM app_meta WHERE key=?", (NUMBER_KEY,))
            assert number.fetchone()[0] == "1"
    add(local, event("d", 7))

    assert delivered(sync(local, pricing, Hub(restored, pricing)))

    assert hub_rows(restored) == ABCD
    assert cursor_matches_head(local, restored)


def test_hub_restored_to_a_first_sync_without_usage_gets_everything_again(
    pair, tmp_path
):
    local, hub, pricing = pair
    client = Hub(hub, pricing)
    assert delivered(sync(local, pricing, client))
    restored = backup_database(hub, tmp_path / "hub-restored.db")
    assert hub_head(restored)["through"] == 0 and hub_head(restored)["mark"] is None
    add(local, event("a", 100), event("b", 20))
    sync(local, pricing, client)
    add(local, event("c", 30))

    assert delivered(sync(local, pricing, Hub(restored, pricing)))

    assert hub_rows(restored) == ABC
    assert cursor_matches_head(local, restored)


@pytest.mark.parametrize("still_checking", ({}, {"legacyVerificationThrough": 3}))
def test_hub_restored_onto_another_branch_gets_everything_again(
    pair, tmp_path, still_checking
):
    local, restored, pricing = rolled_back(pair, tmp_path)
    head = {**hub_head(restored), "stream": "ab" * 16, **still_checking}
    with connect(restored) as db:
        update = "UPDATE app_meta SET value=? WHERE key=?"
        db.execute(update, (json.dumps(head), HEAD_KEY))
    client = Hub(restored, pricing)
    add(local, event("d", 7))

    assert delivered(sync(local, pricing, client))

    assert hub_rows(restored) == ABCD
    assert cursor_matches_head(local, restored)
    assert head in client.rebases()


@pytest.mark.parametrize("checkpoints_kept", (True, False))
def test_long_history_is_caught_up_over_several_requests(
    pair, tmp_path, checkpoints_kept
):
    local, hub, pricing = pair
    client = Hub(hub, pricing)
    add(local, *(event(f"early-{index}", 1) for index in range(10)))
    sync(local, pricing, client)
    restored = backup_database(hub, tmp_path / "hub-restored.db")
    add(local, *(event(f"late-{index}", 2) for index in range(1200)))
    assert delivered(sync(local, pricing, client))
    assert sum(hub_rows(hub).values()) == 10 + 2400
    if not checkpoints_kept:
        forget_acknowledged_checkpoints(local)
    client = Hub(restored, pricing)

    assert delivered(sync(local, pricing, client))

    assert hub_rows(restored) == hub_rows(hub)
    assert cursor_matches_head(local, restored)
    resent_early = {raw_id for raw_id in client.sent() if raw_id.startswith("early-")}
    assert len(resent_early) == (0 if checkpoints_kept else 10)
    assert len(client.batches) >= 3


@pytest.mark.parametrize("checkpoints_kept", (True, False))
def test_restored_hub_gets_provider_reported_charges_again(
    pair, tmp_path, checkpoints_kept
):
    local, hub, pricing = pair
    day = {"starting_at": "2026-11-08T00:00:00Z", "ending_at": "2026-11-09T00:00:00Z"}
    blank = {"project_id": None, "line_item": None, "model_key": None}

    def add_charge(letter, amount):
        bucket = {"source": "openai_admin", "raw_id": "openai-cost:" + letter * 64}
        bucket.update(cost_usd=amount, ingested_at="2026-11-09T12:00:00Z")
        with connect(local) as db:
            upsert_cost_bucket(db, ProviderCostBucket(**bucket, **day, **blank))

    def hub_charges(database):
        query = "SELECT raw_id, cost_usd FROM provider_cost_buckets"
        with connect(database) as db:
            return dict(db.execute(query))

    client = Hub(hub, pricing)
    add(local, event("a", 100))
    add_charge("a", 7.5)
    sync(local, pricing, client)
    restored = backup_database(hub, tmp_path / "hub-restored.db")
    add(local, event("b", 20))
    add_charge("b", 2.25)
    sync(local, pricing, client)
    both = {"m:laptop:openai-cost:" + "a" * 64: 7.5}
    both["m:laptop:openai-cost:" + "b" * 64] = 2.25
    assert hub_charges(hub) == both and len(hub_charges(restored)) == 1
    if not checkpoints_kept:
        forget_acknowledged_checkpoints(local)

    result = sync(local, pricing, Hub(restored, pricing))

    assert delivered(result) and not result.get("providerCostsPending")
    assert hub_charges(restored) == both
    assert hub_rows(restored) == {"m:laptop:a": 100, "m:laptop:b": 20}


@pytest.mark.parametrize("checkpoints_kept", (True, False))
def test_recovery_survives_a_lost_reply(pair, tmp_path, checkpoints_kept):
    local, restored, pricing = rolled_back(pair, tmp_path)
    if not checkpoints_kept:
        forget_acknowledged_checkpoints(local)
    client = Hub(restored, pricing)
    add(local, event("d", 7))

    def lose_first_accepted_reply(_body, reply):
        if not reply.get("usageRetry"):
            client.before_reply = None
            raise ConnectionError("simulated: the hub committed, the reply was lost")

    client.before_reply = lose_first_accepted_reply
    with pytest.raises(ConnectionError):
        sync(local, pricing, client)
    assert hub_rows(restored) == ABCD

    assert delivered(sync(local, pricing, client))

    assert hub_rows(restored) == ABCD
    assert cursor_matches_head(local, restored)


def test_refused_sync_is_not_ok_and_keeps_everything_queued(pair, tmp_path):
    local, restored, pricing = rolled_back(pair, tmp_path)
    stuck = StuckHub({**hub_head(restored), "mark": "0" * 32})
    add(local, event("d", 7))

    # One recovery attempt, then stop: a hub that never accepts is not asked in a loop.
    for expected_posts in (2, 3):
        result = sync(local, pricing, stuck)
        assert result["ok"] is False and result["error"] == "sync_failed"
        assert result["usageRefused"] is True and result["usageChangesPending"] is True
        assert result["eventsWritten"] == 0
        assert stuck.posts == expected_posts
    # Nothing was dropped: a hub that accepts again still receives all four events.
    client = Hub(restored, pricing)
    sync(local, pricing, client)
    assert delivered(sync(local, pricing, client))
    assert hub_rows(restored) == ABCD
    assert cursor_matches_head(local, restored)


def test_hub_that_keeps_reporting_older_positions_does_not_grow_the_journal(
    pair, tmp_path
):
    local, restored, pricing = rolled_back(pair, tmp_path)
    forget_acknowledged_checkpoints(local)
    head = hub_head(restored)

    def journal_size():
        with connect(local) as db:
            return db.execute("SELECT COUNT(*) FROM usage_change_marks").fetchone()[0]

    # Position 1 cannot be proved, so the two events without a later checkpoint
    # are journalled again; the third still has the one the hub last acknowledged.
    assert journal_size() == 1
    assert not sync(local, pricing, StuckHub({**head, "mark": "0" * 32}))["ok"]
    assert journal_size() == 3
    # An even older position needs nothing new: every event is already queued.
    older = StuckHub({**head, "through": 0, "mark": None})
    assert not sync(local, pricing, older)["ok"]
    assert read_sync_cursor(local, HUB_URL)["change_seq"] == 0
    assert journal_size() == 3
    assert delivered(sync(local, pricing, Hub(restored, pricing)))
    assert hub_rows(restored) == ABC


def test_refusal_with_an_unreadable_position_is_not_ok(pair):
    local, _hub, pricing = pair
    add(local, event("a", 100))
    reply = {"ok": True, "eventsWritten": 0, "usageRetry": True}
    reply["usageContinuity"] = {"through": "three"}

    class GarbledHub:
        def post(self, *_args, **_kwargs):
            return SimpleNamespace(status_code=200, json=lambda: reply)

    result = sync(local, pricing, GarbledHub())
    assert result["ok"] is False and result["usageRefused"] is True
    assert result["usageChangesPending"] is True
    assert read_sync_cursor(local, HUB_URL).get("change_seq", 0) == 0


def test_hub_older_than_checkpoints_still_counts_as_synced(pair):
    local, _hub, pricing = pair
    add(local, event("a", 100))
    add_quota(local, 40.0, 1)
    seen = []

    class EarlierHub:
        def post(self, _url, *, json, **_kwargs):
            seen.append(json)
            reply = {"ok": True, "eventsWritten": len(json["usageEvents"])}
            return SimpleNamespace(status_code=200, json=lambda: reply)

    result = sync(local, pricing, EarlierHub())
    assert result["ok"] is True and result["eventsWritten"] == 1
    assert not result.get("usageRefused") and "error" not in result
    assert result["usageChangesPending"] is True
    assert [len(body["quotas"]) for body in seen] == [1]


@pytest.fixture
def spoke(tmp_path):
    sync_backoff.reset_spoke_sync_backoff()
    keys = {"anthropic_admin_key": None, "openai_admin_key": None}
    tuning = {"cache_hit_threshold": 0.75, "over_routing_token_ceiling": 40000}
    paths = {"database_path": tmp_path / "spoke.db", "pricing_path": ROOT / "pricing"}
    settings = Settings(**paths, **keys, **tuning, timezone="UTC")
    initialize(settings.database_path)
    with connect(settings.database_path) as db:
        state = setup_wizard.read_setup_state(db)
        state.update(role="spoke", computerName="Laptop")
        state["spokeConfig"].update(hubUrl=HUB_URL, token=TOKEN, enabled=True)
        setup_wizard.write_setup_state(db, state)
    yield settings
    sync_backoff.reset_spoke_sync_backoff()


def spoke_config(settings, **changes):
    with connect(settings.database_path) as db:
        state = setup_wizard.read_setup_state(db)
        if changes:
            state["spokeConfig"].update(changes)
            setup_wizard.write_setup_state(db, state)
        return state["spokeConfig"]


def sync_notices(settings):
    with connect(settings.database_path) as db:
        state = setup_wizard.read_setup_state(db)
        where = {"connection": db, "database_path": settings.database_path}
        return freshness._sync_state(state, NOW, {"uptimeSeconds": 0}, **where)


def test_refused_cycle_is_a_sync_problem_until_the_hub_accepts_again(spoke, tmp_path):
    hub = tmp_path / "hub.db"
    initialize(hub)
    pricing = PricingEngine.load(ROOT / "pricing")
    local = spoke.database_path
    client = Hub(hub, pricing)
    add(local, event("a", 100))
    assert delivered(run_spoke_sync(spoke, pricing, client=client))
    restored = backup_database(hub, tmp_path / "hub-restored.db")
    add(local, event("b", 20), event("c", 30))
    assert delivered(run_spoke_sync(spoke, pricing, client=client))
    assert spoke_config(spoke)["lastSyncAt"]
    assert spoke_config(spoke)["lastSyncError"] is None
    status, notices = sync_notices(spoke)
    assert status["failing"] is False and notices == []

    earlier = "2026-11-09T11:59:00Z"
    spoke_config(spoke, lastSyncAt=earlier)
    add(local, event("d", 7))
    stuck = StuckHub({**hub_head(restored), "mark": "0" * 32})
    result = run_spoke_sync(spoke, pricing, client=stuck)

    assert result["ok"] is False and result["error"] == "sync_failed"
    assert result["usageRefused"] is True
    config = spoke_config(spoke)
    assert config["lastSyncAt"] == earlier
    assert config["lastSyncError"] == "sync_failed"
    assert config["usageRefused"] is True and config["usageChangesPending"] is True
    fingerprint = sync_backoff.token_fingerprint(TOKEN)
    backoff = sync_backoff.spoke_sync_backoff_status(local, HUB_URL, fingerprint)
    assert backoff["consecutiveFailures"] == 1 and backoff["lastError"] == "sync_failed"
    status, notices = sync_notices(spoke)
    assert status["failing"] is True and status["usageRefused"] is True
    assert status["lastError"] == "sync_failed"
    assert [notice["key"] for notice in notices] == ["hub"]
    detail = notices[0]["detail"]
    assert notices[0]["state"] == "failed"
    assert "did not accept" in detail and "restored from a backup" in detail
    assert "could not reach" not in detail and "Update the hub" not in detail

    # The backoff holds the next background cycle. A manual retry against a hub
    # that accepts clears the problem.
    assert run_spoke_sync(spoke, pricing, client=stuck) is None
    client = Hub(restored, pricing)
    assert run_spoke_sync(spoke, pricing, client=client, reset_backoff=True)["ok"]
    config = spoke_config(spoke)
    assert config["lastSyncError"] is None and config["lastSyncAt"] != earlier
    assert not config.get("usageRefused") and config["usageChangesPending"] is False
    status, notices = sync_notices(spoke)
    assert status["failing"] is False and "usageRefused" not in status
    assert notices == []
    assert hub_rows(restored) == ABCD


def test_other_sync_failure_clears_the_refusal_notice(spoke, monkeypatch):
    pricing = PricingEngine.load(ROOT / "pricing")
    spoke_config(spoke, lastSyncError="sync_failed", usageRefused=True)

    def unreachable(*_args, **_kwargs):
        raise OSError("simulated: no route to the hub")

    monkeypatch.setattr(setup_wizard, "sync_once", unreachable)
    failure = {"ok": False, "error": "hub_unreachable"}
    assert run_spoke_sync(spoke, pricing) == failure
    config = spoke_config(spoke)
    assert config["lastSyncError"] == "hub_unreachable"
    assert not config.get("usageRefused")
    _status, notices = sync_notices(spoke)
    assert [notice["key"] for notice in notices] == ["hub"]
    assert "could not reach its hub" in notices[0]["detail"]


def test_one_shot_cli_sync_exits_nonzero_when_the_hub_refuses(
    spoke, tmp_path, monkeypatch, capsys
):
    from spend_app import cli
    from spend_app import sync as sync_module

    token_file = tmp_path / "sync-token.txt"
    token_file.write_text(TOKEN + "\n", encoding="utf-8")
    argv = ["burnrate", "sync", "--token-file", str(token_file), "--once"]
    monkeypatch.setattr(cli, "load_settings", lambda: spoke)
    monkeypatch.setenv("BURNRATE_HUB_URL", HUB_URL)
    monkeypatch.setattr("sys.argv", argv)
    outcome = {}
    monkeypatch.setattr(sync_module, "sync_once", lambda *_a, **_k: dict(outcome))
    refused = {"ok": False, "error": "sync_failed", "usageRefused": True}
    for result, exit_code in ((refused, 2), ({"ok": True, "eventsWritten": 0}, 0)):
        outcome.clear()
        outcome.update(result)
        assert cli._main() == exit_code
        assert json.loads(capsys.readouterr().out) == result


def test_hub_that_needs_an_update_keeps_its_own_notice():
    config = {"enabled": True, "lastSyncAt": STAMP, "usageChangesPending": True}
    state = {"role": "spoke", "spokeConfig": config}
    status, notices = freshness._sync_state(state, NOW, {"uptimeSeconds": 0})
    assert status["failing"] is False
    assert [notice["key"] for notice in notices] == ["hub-upgrade"]


def test_lost_reply_does_not_drop_that_cycles_limit_readings_and_live_runs(pair):
    local, hub, pricing = pair
    client = Hub(hub, pricing)
    add(local, event("a", 100))
    add_quota(local, 40.0, 1)
    add_live_run(local, "run-old")
    sync(local, pricing, client)
    assert hub_quotas(hub) == [weekly(40.0)]

    def lose_reply(_body, _reply):
        client.before_reply = None
        raise ConnectionError("simulated: the hub committed, the reply was lost")

    add(local, event("b", 20))
    client.before_reply = lose_reply
    with pytest.raises(ConnectionError):
        sync(local, pricing, client)

    # A new reading and a changed run list, collected before the next cycle.
    add_quota(local, 72.0, 30)
    with connect(local) as db:
        db.execute("DELETE FROM agent_runs WHERE id='run-old'")
    add_live_run(local, "run-new")
    posts = len(client.batches)

    assert delivered(sync(local, pricing, client))

    (_first, refused), (retried, accepted) = client.batches[posts:]
    assert refused.get("usageRetry") and not accepted.get("usageRetry")
    assert [quota["pct"] for quota in retried["quotas"]] == [72.0]
    assert [run["id"] for run in retried["agentRuns"]] == ["run-new"]
    assert retried["replaceAgentRuns"] is True
    assert hub_quotas(hub)[-1] == weekly(72.0)
    assert hub_runs(hub) == ["m:laptop:run-new"]


def test_limit_readings_and_live_runs_still_travel_once_per_cycle(pair):
    local, hub, pricing = pair
    client = Hub(hub, pricing)
    add(local, *(event(f"bulk-{index}", 1) for index in range(1001)))
    add_quota(local, 40.0, 1)
    add_live_run(local, "run-1")

    assert delivered(sync(local, pricing, client))

    first, second = (body for body, _ in client.batches)
    assert len(first["quotas"]) == 1 and len(first["agentRuns"]) == 1
    assert first["replaceAgentRuns"] is True
    assert second["quotas"] == [] and second["agentRuns"] == []
    assert second["replaceAgentRuns"] is False
    assert len(hub_rows(hub)) == 1001 and hub_runs(hub) == ["m:laptop:run-1"]


def test_acknowledged_checkpoints_are_kept_up_to_a_bound(pair, monkeypatch):
    local, hub, pricing = pair
    client = Hub(hub, pricing)
    monkeypatch.setattr("spend_app.db.USAGE_MARKS_RETAINED", 2)
    for index in range(6):
        add(local, event(f"event-{index}", 1))
        sync(local, pricing, client)
    with connect(local) as db:
        prune_usage_changes(db)
        marks = db.execute("SELECT seq FROM usage_change_marks ORDER BY seq")
        assert [row[0] for row in marks] == [4, 5, 6]
        assert db.execute("SELECT COUNT(*) FROM usage_changes").fetchone()[0] == 0


def test_new_computer_and_0620_hub_exchange_only_what_0620_knows(pair, tmp_path):
    """Recovery changed only the computer's side, so this hub answers as 0.6.20 does."""
    local, hub, pricing = pair
    client = Hub(hub, pricing)
    add(local, event("a", 100))
    add_quota(local, 40.0, 1)
    result = sync(local, pricing, client)
    assert delivered(result) and result["eventsWritten"] == 1
    restored = backup_database(hub, tmp_path / "hub-restored.db")
    add(local, event("b", 20))
    sync(local, pricing, client)
    restored_client = Hub(restored, pricing)
    add(local, event("c", 30))
    assert delivered(sync(local, pricing, restored_client))
    assert hub_rows(restored) == ABC
    replies = [reply for _, reply in (*client.batches, *restored_client.batches)]
    assert any(reply.get("usageRetry") for reply in replies)
    for reply in replies:
        known = REFUSED_0620 if reply.get("usageRetry") else ACCEPTED_0620
        assert set(reply) <= known


def test_0620_computer_still_syncs_with_this_hub(pair):
    """Replay what a 0.6.20 computer sends, including its retry after a lost reply."""
    local, hub, pricing = pair

    def push(cursor, *, first=True):
        payload, next_cursor = export_sync_batch(local, cursor=cursor, limit=1000)
        if not first:
            payload.update(agentRuns=[], quotas=[], replaceAgentRuns=False)
        assert set(payload) <= REQUEST_0620
        target = {"machine_id": "laptop", "body": payload, "now": NOW}
        return payload, next_cursor, apply_sync_push(hub, pricing, **target)

    add(local, event("a", 100))
    add_quota(local, 40.0, 1)
    payload, cursor, reply = push(None)
    assert set(reply) <= ACCEPTED_0620
    assert reply["ok"] is True and reply["eventsWritten"] == 1
    assert reply["usageChangeSeq"] == cursor["change_seq"] == 1
    proof = payload["usageContinuity"]
    head = {"stream": proof["stream"], "through": 1, "mark": proof["marks"][-1][1]}
    assert reply["usageContinuity"] == head
    # The reply to the next push is lost. 0.6.20 pushes from its old position
    # and is told to retry from the hub's.
    add(local, event("b", 20))
    _lost, advanced, accepted = push(cursor)
    assert accepted["usageChangeSeq"] == advanced["change_seq"] == 2
    _payload, _next, refused = push(cursor)
    assert set(refused) == REFUSED_0620
    assert refused["ok"] is True and refused["usageRetry"] is True
    assert refused["eventsWritten"] == 0
    assert refused["usageContinuity"] == accepted["usageContinuity"]
    # It moves to the position the hub proved and sends the rest, without
    # limit readings or live runs.
    add(local, event("c", 30))
    _payload, _next, reply = push(advanced, first=False)
    assert reply["ok"] is True and "usageRetry" not in reply
    assert reply["usageChangeSeq"] == 3
    assert hub_rows(hub) == ABC
    assert hub_quotas(hub) == [weekly(40.0)]
