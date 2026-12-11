"""WS4b: silent stalls and vanished stores alert once per episode, on every surface."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spend_app import notify, usage_evidence
from spend_app.attention_store import Repository, Service
from spend_app.db import connect, initialize
from spend_app.diagnostics import source_reports

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


def iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


class Prices:
    prices = ()
    _index = {}


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "spend.db"
    initialize(path)
    return path


def seed_config(db_path: Path, *, legacy=(), bindings=None) -> None:
    value = json.dumps({"legacy": list(legacy), "bindings": bindings or {}})
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO app_meta(key, value) VALUES('connections.v1', ?)",
            (value,),
        )


def add_run(
    db_path: Path, source: str, status: str, finished: datetime, *, events=0, error=None
) -> None:
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written, error) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (source, iso(finished), iso(finished), status, events, error),
        )


def add_usage(db_path: Path, source: str, ingested: datetime, tag: str) -> None:
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO usage_events(source, tool_key, model_key, occurred_at, input_tokens, "
            "output_tokens, computed_cost_usd, raw_id, ingested_at) VALUES (?, 'tool', 'model', ?, 10, 5, 0, ?, ?)",
            (source, iso(ingested), f"raw-{tag}", iso(ingested)),
        )


def fake_probe(*, exists=True, newest=None, complete=True):
    def probe(source, binding=None):
        return {
            "exists": exists,
            "newest_input_at": newest,
            "complete": complete,
            "probe_ms": 1.0,
        }

    return probe


def service_for(db_path: Path, clock: list) -> Service:
    return Service(Repository(db_path), Prices(), "UTC", lambda: clock[0])


def items(service: Service, code: str) -> list[dict]:
    return [item for item in service.read()["current"] if item["reasonCode"] == code]


def stall_world(db_path: Path):
    """codex recorded at T0, files changed at T0+1h, passes since record nothing."""
    t0 = NOW - 3 * HOUR
    add_usage(db_path, "codex_local", t0, "c1")
    add_run(db_path, "codex_local", "success", t0, events=1)
    add_run(db_path, "codex_local", "success", t0 + 2 * HOUR)
    newest = t0 + HOUR
    return t0, newest


def test_stall_opens_once_stays_single_and_closes_on_recovery(db_path, monkeypatch):
    seed_config(db_path, legacy=["codex_local"])
    t0, newest = stall_world(db_path)
    monkeypatch.setattr(usage_evidence, "probe_source", fake_probe(newest=newest))
    clock = [NOW]
    service = service_for(db_path, clock)
    assert service.evaluate()
    [item] = items(service, "source_stalled")
    assert item["severity"] == 1 and item["evidence"]["source"] == "codex_local"
    item_id = item["id"]
    # Still stalled a minute later: same single item, no duplicate episode.
    add_run(db_path, "codex_local", "success", NOW + timedelta(seconds=30))
    clock[0] = NOW + timedelta(seconds=30)
    assert service.evaluate()
    assert [again["id"] for again in items(service, "source_stalled")] == [item_id]
    # Recovery: a pass records usage again.
    recovered = NOW + HOUR
    add_usage(db_path, "codex_local", recovered, "c2")
    add_run(db_path, "codex_local", "success", recovered, events=1)
    clock[0] = recovered
    assert service.evaluate()
    assert items(service, "source_stalled") == []
    assert service.read()["history"][0]["reasonCode"] == "recovered"


def test_stall_guard_ignores_a_change_moments_after_the_last_record(
    db_path, monkeypatch
):
    seed_config(db_path, legacy=["codex_local"])
    t0, _newest = stall_world(db_path)
    # Input changed 25 s after the last record (the Antigravity case), then silence.
    monkeypatch.setattr(
        usage_evidence, "probe_source", fake_probe(newest=t0 + timedelta(seconds=25))
    )
    service = service_for(db_path, [NOW])
    assert service.evaluate()
    assert items(service, "source_stalled") == []


def gone_world(db_path: Path):
    """traycer recorded on 3 recent days, then its store vanished."""
    add_run(db_path, "traycer_local", "success", NOW - 4 * timedelta(days=1))
    for index, days_ago in enumerate((3, 2, 1)):
        add_usage(
            db_path, "traycer_local", NOW - days_ago * timedelta(days=1), f"t{index}"
        )
    gone = NOW - timedelta(days=1) + HOUR
    add_run(
        db_path,
        "traycer_local",
        "skipped",
        gone,
        error="Default local source was not detected.",
    )
    add_run(
        db_path,
        "traycer_local",
        "skipped",
        NOW - timedelta(minutes=30),
        error="Default local source was not detected.",
    )
    return gone


def test_store_gone_opens_once_and_closes_when_the_store_returns(db_path, monkeypatch):
    seed_config(db_path, legacy=["traycer_local"])
    gone = gone_world(db_path)
    probe = {"current": fake_probe(exists=False)}
    monkeypatch.setattr(
        usage_evidence, "probe_source", lambda s, b=None: probe["current"](s, b)
    )
    clock = [NOW]
    service = service_for(db_path, clock)
    assert service.evaluate()
    [item] = items(service, "source_store_gone")
    assert item["evidence"]["goneSince"] == iso(gone)
    assert service.evaluate()
    assert [again["id"] for again in items(service, "source_store_gone")] == [
        item["id"]
    ]
    # The store comes back and a pass runs again.
    probe["current"] = fake_probe(exists=True, newest=NOW)
    add_run(db_path, "traycer_local", "success", NOW)
    assert service.evaluate()
    assert items(service, "source_store_gone") == []
    assert service.read()["history"][0]["reasonCode"] == "recovered"


def test_store_gone_since_uses_first_coalesced_run_start(db_path, monkeypatch):
    # WS1a coalesces repeated identical no-op runs: one row, started_at early,
    # finished_at advancing. goneSince must stay at the first sighting.
    seed_config(db_path, legacy=["traycer_local"])
    first_seen = NOW - timedelta(days=1) + HOUR
    add_run(db_path, "traycer_local", "success", NOW - 4 * timedelta(days=1))
    for index, days_ago in enumerate((3, 2, 1)):
        add_usage(
            db_path, "traycer_local", NOW - days_ago * timedelta(days=1), f"g{index}"
        )
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written, error) "
            "VALUES ('traycer_local', ?, ?, 'skipped', 0, 'Default local source was not detected.')",
            (iso(first_seen), iso(NOW - timedelta(minutes=30))),
        )
        evaluation = usage_evidence.evaluate_source(
            connection, "traycer_local", now=NOW, probe=fake_probe(exists=False)
        )
    assert evaluation["state"] == "store_gone"
    assert evaluation["gone_since"] == first_seen


def test_no_history_and_unused_tools_never_alert(db_path, monkeypatch):
    seed_config(db_path, legacy=["copilot_local"])
    add_run(db_path, "copilot_local", "success", NOW - HOUR)
    monkeypatch.setattr(
        usage_evidence, "probe_source", fake_probe(newest=NOW - 2 * HOUR)
    )
    service = service_for(db_path, [NOW])
    assert service.evaluate()
    assert (
        items(service, "source_stalled") == []
        and items(service, "source_store_gone") == []
    )
    with connect(db_path) as connection:
        evaluation = usage_evidence.evaluate_source(
            connection, "copilot_local", now=NOW
        )
    assert (
        evaluation["known"]
        and evaluation["state"] is None
        and evaluation["last_recorded_at"] is None
    )


def test_disabled_binding_never_alerts(db_path, monkeypatch):
    binding = {"enabled": False, "revision": 1, "state": "disabled", "location": ""}
    seed_config(db_path, bindings={"muse_local": binding})
    add_usage(db_path, "muse_local", NOW - timedelta(days=1), "m1")
    add_run(
        db_path,
        "muse_local",
        "skipped",
        NOW - HOUR,
        error="Default local source was not detected.",
    )
    monkeypatch.setattr(usage_evidence, "probe_source", fake_probe(exists=False))
    service = service_for(db_path, [NOW])
    assert service.evaluate()
    assert items(service, "source_store_gone") == []


def test_partial_walk_and_probe_errors_never_breach(db_path, monkeypatch):
    seed_config(db_path, legacy=["codex_local"])
    _t0, newest = stall_world(db_path)
    with connect(db_path) as connection:
        partial = usage_evidence.evaluate_source(
            connection,
            "codex_local",
            now=NOW,
            probe=fake_probe(newest=newest, complete=False),
        )
        assert partial["state"] is None

        def boom(source, binding=None):
            raise OSError("unreadable")

        failed = usage_evidence.evaluate_source(
            connection, "codex_local", now=NOW, probe=boom
        )
    assert failed["known"] is False and failed["state"] is None


def at(hour: int, minute: int = 0, *, day: datetime = NOW) -> datetime:
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0)


def test_source_toast_wording_once_per_episode_quiet_and_switch():
    stall = {
        "source": "antigravity_local",
        "label": "Antigravity",
        "state": "stalled",
        "newest_input_at": at(15, 40),
        "last_recorded_at": at(14, 30),
    }
    [condition] = notify.source_conditions([stall], NOW)
    assert condition["titles"]["source"] == "Antigravity isn't being recorded"
    assert condition["body"] == (
        "It was used at 3:40 PM, but BURNRATE has recorded "
        "nothing from it since 2:30 PM."
    )
    state = notify._blank()
    assert state["kinds"]["source"] is True
    [note] = notify.decide([condition], state, now=NOW, quiet=False)
    assert note["kind"] == "source"
    assert notify.decide([condition], state, now=NOW, quiet=False) == []
    # Recovery ends the episode; stalling again notifies again.
    assert notify.decide([], state, now=NOW, quiet=False) == []
    assert len(notify.decide([condition], state, now=NOW, quiet=False)) == 1
    # Quiet hours hold it back without consuming the episode.
    quiet_state = notify._blank()
    assert notify.decide([condition], quiet_state, now=NOW, quiet=True) == []
    assert quiet_state["fired"] == {}
    # The Setup Check switch silences the kind.
    off = notify._blank()
    off["kinds"]["source"] = False
    assert notify.decide([condition], off, now=NOW, quiet=False) == []


def test_store_gone_toast_wording():
    gone = {
        "source": "traycer_local",
        "label": "Traycer",
        "state": "store_gone",
        "gone_since": at(21, 30, day=NOW - timedelta(days=1)),
        "last_attempt_at": at(9),
    }
    [condition] = notify.source_conditions([gone], at(9))
    assert condition["titles"]["source"] == "Traycer's data folder is gone"
    assert (
        condition["body"]
        == "Since 9:30 PM yesterday, its usage is no longer being collected."
    )


def test_diagnostics_states(db_path, monkeypatch):
    seed_config(db_path, legacy=["codex_local", "traycer_local"])
    _t0, newest = stall_world(db_path)
    gone_world(db_path)
    probes = {
        "codex_local": fake_probe(newest=newest),
        "traycer_local": fake_probe(exists=False),
    }
    monkeypatch.setattr(
        usage_evidence,
        "probe_source",
        lambda s, b=None: probes.get(s, fake_probe())(s, b),
    )
    with connect(db_path) as connection:
        reports = {
            row["source"]: row
            for row in source_reports(connection, NOW, {"codex_local": True})
        }
    assert reports["codex_local"]["state"] == "stalled"
    assert "recorded nothing" in reports["codex_local"]["reason"]
    assert reports["traycer_local"]["state"] == "store_gone"
    assert "missing since" in reports["traycer_local"]["reason"]


def test_walk_probe_and_table_max_probe(tmp_path):
    root = tmp_path / "sessions"
    root.mkdir()
    older = root / "a.jsonl"
    newer = root / "b.jsonl"
    older.write_text("x", encoding="utf-8")
    newer.write_text("y", encoding="utf-8")
    stamp = NOW.timestamp()
    import os

    os.utime(older, (stamp - 7200, stamp - 7200))
    os.utime(newer, (stamp - 3600, stamp - 3600))
    walked = usage_evidence._walk_probe(
        root, ("**/*.jsonl",), frozenset(), False, False
    )
    assert walked["exists"] and walked["complete"]
    assert walked["newest_input_at"] == datetime.fromtimestamp(stamp - 3600, UTC)
    assert (
        usage_evidence._walk_probe(
            tmp_path / "absent", ("**/*.jsonl",), frozenset(), False, False
        )["exists"]
        is False
    )

    store = tmp_path / "source.db"
    with sqlite3.connect(store) as connection:
        connection.execute(
            "CREATE TABLE local_runtime_token_usage (id INTEGER, ts INTEGER)"
        )
        connection.execute(
            "INSERT INTO local_runtime_token_usage VALUES (1, ?)",
            (int((NOW - HOUR).timestamp() * 1000),),
        )
    assert (
        usage_evidence._table_max(store, "local_runtime_token_usage", "ts")
        == NOW - HOUR
    )


def test_probe_cache_reuses_within_ttl(tmp_path, monkeypatch):
    root = tmp_path / "session-state"
    root.mkdir()
    (root / "events.jsonl").write_text("{}", encoding="utf-8")
    usage_evidence.clear_cache()
    binding = {"location": str(root)}
    first = usage_evidence.probe_source("copilot_local", binding)
    second = usage_evidence.probe_source("copilot_local", binding)
    assert first["exists"] and second["cached"] and second["probe_ms"] == 0.0
    usage_evidence.clear_cache()


def test_stall_detected_when_latest_run_is_partial_with_zero_rows(db_path, monkeypatch):
    seed_config(db_path, legacy=["claude_local"])
    t0 = NOW - 3 * HOUR
    add_usage(db_path, "claude_local", t0, "cl1")
    add_run(db_path, "claude_local", "success", t0, events=1)
    add_run(
        db_path,
        "claude_local",
        "partial",
        NOW - timedelta(minutes=30),
        error="claude_partial_source_metadata",
    )
    monkeypatch.setattr(usage_evidence, "probe_source", fake_probe(newest=t0 + HOUR))
    service = service_for(db_path, [NOW])
    assert service.evaluate()
    assert [
        item["evidence"]["source"] for item in items(service, "source_stalled")
    ] == ["claude_local"]


def test_source_toast_multi_day_wording():
    day_one = NOW - timedelta(days=2)
    stall = {
        "source": "antigravity_local",
        "label": "Antigravity",
        "state": "stalled",
        "newest_input_at": at(15, 40, day=NOW - timedelta(days=1)),
        "last_recorded_at": at(14, 30, day=day_one),
    }
    [condition] = notify.source_conditions([stall], at(16, 30))
    assert condition["body"] == (
        "It was used at 3:40 PM yesterday, but BURNRATE has recorded "
        "nothing from it since Dec 9 at 2:30 PM."
    )


def test_diagnostics_reason_uses_multi_day_wording(db_path, monkeypatch):
    seed_config(db_path, legacy=["codex_local"])
    last = at(14, 30, day=NOW - timedelta(days=2))
    newest = at(15, 40, day=NOW - timedelta(days=1))
    add_usage(db_path, "codex_local", last, "d1")
    add_run(db_path, "codex_local", "success", last, events=1)
    add_run(db_path, "codex_local", "success", at(11))
    monkeypatch.setattr(usage_evidence, "probe_source", fake_probe(newest=newest))
    with connect(db_path) as connection:
        row = next(
            r
            for r in source_reports(connection, NOW, {"codex_local": True})
            if r["source"] == "codex_local"
        )
    assert row["state"] == "stalled"
    assert "changed at 3:40 PM yesterday" in row["reason"]
    assert "since Dec 9 at 2:30 PM" in row["reason"]


def test_every_local_probe_root_derives_from_the_registry_default(
    tmp_path, monkeypatch
):
    from spend_app import connections, providers

    usage_evidence.clear_cache()
    root = tmp_path / "registry-root"
    root.mkdir()
    seen = []

    def fake_default(spec, settings):
        seen.append(spec.key)
        return str(root)

    monkeypatch.setattr(connections, "default_location", fake_default)
    monkeypatch.setattr(
        providers,
        "default_t3_antigravity_acp_glob",
        lambda: str(root / "*" / "antigravity-acp" / "conversations" / "*.db"),
    )
    local = providers.REGISTRY.local_ingest()
    for spec in local:
        result = usage_evidence.probe_source(spec.key)
        assert result["root"] == str(root), spec.key
    assert set(seen) == {spec.key for spec in local} - {"antigravity_local"}
    usage_evidence.clear_cache()


# ---- L5: evidence reads only this computer's rows, through the partial indexes ----


def add_synced_usage(
    db_path: Path, source: str, ingested: datetime, tag: str, *, machine="work-computer"
) -> None:
    """A row the hub copied from another computer; its raw_id carries that machine's prefix."""
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO usage_events(source, tool_key, model_key, occurred_at, input_tokens, "
            "output_tokens, computed_cost_usd, raw_id, ingested_at) "
            "VALUES (?, 'tool', 'model', ?, 10, 5, 0, ?, ?)",
            (source, iso(ingested), f"m:{machine}:raw-{tag}", iso(ingested)),
        )


def add_synced_unpriced(
    db_path: Path, source: str, ingested: datetime, tag: str, *, machine="work-computer"
) -> None:
    """The same, for the table that holds rows with no price yet."""
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO unpriced_usage_events(source, tool_key, model_key, occurred_at, "
            "input_tokens, cached_input_tokens, cache_write_tokens, output_tokens, raw_id, "
            "ingested_at) VALUES (?, 'tool', 'model', ?, 10, 0, 0, 5, ?, ?)",
            (source, iso(ingested), f"m:{machine}:raw-{tag}", iso(ingested)),
        )


def test_synced_rows_do_not_count_as_local_recording(db_path, monkeypatch):
    # This computer last recorded 3 h ago and then went quiet; another computer
    # synced its own claude usage 10 min ago. That row must not pass for ours,
    # which would hide the local stall (now - last_recorded < STALL_AFTER).
    seed_config(db_path, legacy=["claude_local"])
    t0 = NOW - 3 * HOUR
    add_usage(db_path, "claude_local", t0, "c1")
    add_run(db_path, "claude_local", "success", t0, events=1)
    add_run(db_path, "claude_local", "success", NOW - timedelta(minutes=30))
    add_synced_usage(db_path, "claude_local", NOW - timedelta(minutes=10), "s1")
    add_synced_unpriced(db_path, "claude_local", NOW - timedelta(minutes=9), "s2")
    monkeypatch.setattr(usage_evidence, "probe_source", fake_probe(newest=t0 + HOUR))
    service = service_for(db_path, [NOW])
    assert service.evaluate()
    [item] = items(service, "source_stalled")
    assert item["evidence"]["lastRecordedAt"] == iso(t0)
    with connect(db_path) as connection:
        evaluation = usage_evidence.evaluate_source(
            connection, "claude_local", now=NOW, probe=fake_probe(newest=t0 + HOUR)
        )
    assert evaluation["last_recorded_at"] == t0
    assert evaluation["state"] == "stalled"


def test_synced_days_do_not_satisfy_the_store_gone_history(db_path):
    # Store-gone needs three days of local recording. Two local days plus three
    # days only another computer recorded is not this computer's history.
    seed_config(db_path, legacy=["muse_local"])
    for index, days_ago in enumerate((9, 8)):
        add_usage(
            db_path, "muse_local", NOW - days_ago * timedelta(days=1), f"l{index}"
        )
    for index, days_ago in enumerate((3, 2, 1)):
        add_synced_usage(
            db_path, "muse_local", NOW - days_ago * timedelta(days=1), f"s{index}"
        )
    add_run(db_path, "muse_local", "success", NOW - 10 * timedelta(days=1))
    add_run(
        db_path,
        "muse_local",
        "skipped",
        NOW - timedelta(minutes=30),
        error="Default local source was not detected.",
    )
    with connect(db_path) as connection:
        evaluation = usage_evidence.evaluate_source(
            connection, "muse_local", now=NOW, probe=fake_probe(exists=False)
        )
    assert evaluation["active_days"] == 2
    assert evaluation["state"] is None


def test_evidence_queries_seek_the_local_history_indexes(db_path):
    # The evidence indexes are partial on raw_id NOT LIKE 'm:%'. A query that omits
    # that predicate cannot use them and scans both event tables once per source on
    # every attention pass; pin the plan so a predicate change cannot lose it.
    indexes = {
        "usage_events": "idx_usage_events_local_source_ingested",
        "unpriced_usage_events": "idx_unpriced_usage_local_source_ingested",
    }
    with connect(db_path) as connection:
        for raw_id in ("raw-1", "m:work-computer:raw-2"):
            connection.execute(
                "INSERT INTO usage_events(source, tool_key, model_key, occurred_at, input_tokens, "
                "output_tokens, computed_cost_usd, raw_id, ingested_at) VALUES "
                "('codex_local', 'tool', 'model', ?, 10, 5, 0, ?, ?)",
                (iso(NOW - HOUR), raw_id, iso(NOW - HOUR)),
            )
        cases = [
            (
                "last recorded",
                usage_evidence._LAST_RECORDED_SQL,
                ("codex_local", "codex_local"),
                list(indexes),
            )
        ]
        for table in indexes:
            cases.append(
                (
                    f"active days {table}",
                    usage_evidence._active_day_query(table),
                    ("codex_local", iso(NOW - timedelta(days=15))),
                    [table],
                )
            )
        plans = [
            (
                label,
                tables,
                [
                    row[3]
                    for row in connection.execute("EXPLAIN QUERY PLAN " + sql, params)
                ],
            )
            for label, sql, params, tables in cases
        ]

    for label, tables, plan in plans:
        text = "\n".join(plan)
        for table in tables:
            assert f"SCAN {table}" not in text, (label, table, text)
            # Wording varies by SQLite build: SEARCH <table> USING [COVERING] INDEX ...
            assert re.search(
                rf"SEARCH {table} USING (COVERING )?INDEX {indexes[table]} \(source=\?",
                text,
            ), (label, table, text)
