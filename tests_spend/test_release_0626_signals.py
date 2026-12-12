"""File signals can advance one scheduled check, without changing measured activity."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from spend_app import cadence, connections, scheduler, source_signals
from spend_app.source_signals import SourceSignals, _target, configured_targets
from tests_spend.test_cadence import (
    _local_job,
    _pass,
    _quiet_scheduler_parts,
    _recording_sources,
    settings_for,
)


def _local_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for var in ("CLAUDE_CONFIG_DIR", "XDG_DATA_HOME", "GROK_HOME", "CODEX_HOME"):
        monkeypatch.delenv(var, raising=False)
    return home


def test_only_changed_lane_runs_and_no_writes_stay_idle():
    clock = [0]
    c = cadence.SourceCadence(clock=lambda: clock[0])
    sources = ("codex_local", "claude_local")
    lanes = ("codex_local:office",)
    c.observe(c.plan(sources, lanes), {})
    clock[0] = 15
    p = c.plan(sources, lanes, changed={*lanes, "not-a-source"})
    assert p.due == lanes and p.deferred == sources
    c.observe(p, {})
    clock[0] += 15
    assert c.plan(sources, lanes).due == ()
    clock[0] = 300
    assert c.plan(sources, lanes).due == sources
    clock[0] += 15
    assert c.plan(sources, lanes).due == (*sources, *lanes)


def test_exact_file_wal_disabled_and_custom_scopes(tmp_path, monkeypatch):
    home = _local_home(tmp_path, monkeypatch)
    settings = SimpleNamespace(database_path=tmp_path / "db")
    codex = home / ".codex"
    logs = codex / "sessions"
    archive = codex / "archived_sessions"
    archive.mkdir(parents=True)
    monkeypatch.setattr(connections.Store, "read", lambda self: {"bindings": {}})
    assert [t.path for t in configured_targets(settings, [])] == [archive]
    logs.mkdir()
    selected = logs / "selected.jsonl"
    selected.touch()
    (logs / "not-selected.jsonl").touch()
    records = {"codex_local": {"location": str(selected), "enabled": True}}
    monkeypatch.setattr(connections.Store, "read", lambda self: {"bindings": records})
    assert [t.path for t in configured_targets(settings, [])] == [selected]
    records["codex_local"]["enabled"] = False
    assert list(configured_targets(settings, [])) == []
    db = tmp_path / "usage.db"
    wal = tmp_path / "usage.db-wal"
    db.touch()
    wal.touch()
    records["opencode_local"] = {"location": str(db), "enabled": True}
    watched = SourceSignals()
    try:
        assert not watched.take_changes(settings, [])
        wal.write_bytes(b"opaque")
        assert watched.take_changes(settings, []) == {"opencode_local"}
        assert watched.take_changes(settings, []) == set()
    finally:
        watched.close()


@pytest.mark.skipif(os.name != "nt", reason="requires Windows directory notifications")
def test_nested_writes_coalesce_rearm_and_close(tmp_path):
    root = tmp_path / "transcripts"
    leaf = root / "2026" / "11"
    leaf.mkdir(parents=True)
    log = leaf / "rollout.jsonl"
    log.touch()
    watcher = SourceSignals()
    try:

        def poll():
            return watcher.poll([_target("codex_local:extra", root)])

        assert not poll()
        assert len(watcher._signals) == 1
        signal = next(iter(watcher._signals.values()))
        log.write_bytes(b"one")
        log.write_bytes(b"another")
        assert poll() == {"codex_local:extra"}
        assert not poll()
        log.write_bytes(b"three")
        assert poll() == {"codex_local:extra"}
        assert not watcher.poll([])
        assert signal.handle is None
        assert not watcher._signals
    finally:
        watcher.close()


def test_one_signal_advances_only_the_configured_collector(
    tmp_path, monkeypatch, pricing_engine
):
    _quiet_scheduler_parts(monkeypatch)
    passes = _recording_sources(monkeypatch)
    settings = settings_for(tmp_path)
    log = tmp_path / "selected.jsonl"
    log.touch()
    monkeypatch.setattr(
        source_signals,
        "configured_targets",
        lambda *args: [_target("claude_local", log)],
    )
    service = scheduler.create_scheduler(settings, pricing_engine)
    clock = [3000.0]
    job = _local_job(service, clock)
    try:
        _pass(job, clock, 0)
        _pass(job, clock)
        assert not passes[-1]
        log.write_bytes(b"private")
        _pass(job, clock)
        assert passes[-1] == ["claude_local"]
        _pass(job, clock)
        assert not passes[-1]

        # Registration failure cannot prevent the scheduled fallback.
        def fail(*_):
            raise OSError

        monkeypatch.setattr(source_signals, "configured_targets", fail)
        _pass(job, clock, 300)
        assert "claude_local" in passes[-1]
    finally:
        service.shutdown(wait=False)
    assert not service.source_signals._targets


def test_target_limit_and_close(tmp_path):
    paths = [tmp_path / str(n) for n in range(source_signals.MAX_TARGETS + 1)]
    for path in paths:
        path.touch()
    signals = SourceSignals()
    signals.poll(_target("source", p) for p in paths)
    assert len(signals._targets) == source_signals.MAX_TARGETS
    signals.close()
    signals.poll([_target("source", paths[0])])
    assert not signals._signals and not signals._targets


def test_only_observed_usage_wakes_a_source(tmp_path, pricing_engine, monkeypatch):
    from dataclasses import replace
    from datetime import UTC, datetime

    from spend_app import db, ingest, ingest_runner
    from spend_app.adapters.common import UsageRow, persist_rows
    from spend_app.pricing import PricingEngine

    path = tmp_path / "activity.db"
    event = UsageRow(
        "codex_local",
        "codex",
        "gpt-6.3-astra",
        datetime(2026, 12, 11, 14, tzinfo=UTC),
        "s",
        None,
        1000,
        100,
        0,
        0,
        12,
        None,
        None,
        "codex:a",
    )
    older = PricingEngine(
        [p for p in pricing_engine.prices if p.model_key != event.model_key]
    )

    def run(rows=(), *, source=event.source, pricing=pricing_engine, **kwargs):
        with ingest.scheduled_pass():
            return persist_rows(
                database_path=path,
                pricing=pricing,
                source=source,
                usage_rows=rows,
                **kwargs,
            )

    unpriced = run([event], pricing=older)
    assert unpriced["usageRowsChanged"] == unpriced["unpricedEventsWritten"] == 1
    quiet = run(source="claude_local")
    assert quiet["usageRowsChanged"] == 0
    assert quiet["eventsWritten"] == quiet["repricedEvents"] == 1
    assert run([event])["usageRowsChanged"] == 0
    correction = replace(event, output_tokens=23)
    changed = run([correction, correction])
    assert changed["usageRowsChanged"] == 1 and changed["eventsWritten"] == 0
    assert run([correction])["usageRowsChanged"] == 0
    assert run([correction])["usageRowsChanged"] == 0
    with db.connect_readonly(path) as conn:
        records = conn.execute(
            "SELECT source,events_written,usage_rows_changed FROM ingest_runs ORDER BY id"
        )
        assert [tuple(r) for r in records] == [
            ("codex_local", 0, 1),
            ("claude_local", 1, 0),
            ("codex_local", 0, 0),
            ("codex_local", 0, 1),
            ("codex_local", 0, 0),
        ]
    assert set(cadence.last_writes(path)) == {"codex_local"}
    from spend_app.usage_coverage import local_coverage

    with db.connect_readonly(path) as conn:
        all_sources = local_coverage(conn, now=event.occurred_at)["sources"]
        sources = {item["source"]: item for item in all_sources}
        assert sources["codex_local"]["lastChangedBatch"]["rows"] == 1
        assert "lastChangedBatch" not in sources["claude_local"]
        assert not conn.total_changes
    observed = {}
    wakeups = []
    results = {"codex_local": changed, "claude_local": quiet}
    monkeypatch.setattr(
        connections, "execute", lambda _s, _p, spec, *_: results[spec.key]
    )
    ingest_runner.run_ingest_specs(
        [(SimpleNamespace(key=k, ingest=object()), {}) for k in results],
        settings=SimpleNamespace(database_path=path),
        results=observed,
        on_source_written=lambda key, *_: wakeups.append(key),
    )
    assert wakeups == ["codex_local"]
    assert [r["written"] for r in observed.values()] == [1, 0]


def test_journal_includes_table_moves_and_final_repairs_once(tmp_path, pricing_engine):
    from dataclasses import replace
    from datetime import UTC, datetime

    from spend_app import db
    from spend_app.adapters.common import UsageRow, persist_rows
    from spend_app.pricing import PricingEngine

    path = tmp_path / "edits.db"
    row = UsageRow(
        "codex_local",
        "codex",
        "gpt-6.3-astra",
        datetime(2026, 12, 11, 14, tzinfo=UTC),
        "s",
        None,
        1000,
        100,
        0,
        0,
        12,
        None,
        None,
        "keep",
    )
    old = PricingEngine(
        [p for p in pricing_engine.prices if p.model_key != row.model_key]
    )
    shared = {"source": row.source, "database_path": path}
    incomplete = persist_rows(
        **shared,
        pricing=pricing_engine,
        usage_rows=[replace(row, telemetry_complete=False)],
    )
    assert incomplete["usageRowsChanged"] == incomplete["coverageGapsWritten"] == 1
    persist_rows(**shared, pricing=old, usage_rows=[replace(row, raw_id="price")])
    persist_rows(**shared, pricing=old, usage_rows=[replace(row, raw_id="stale")])

    def prepare(c, rows):
        c.execute("DELETE FROM unpriced_usage_events WHERE raw_id='stale'")
        return rows

    def finalize(c):
        c.execute("UPDATE usage_events SET output_tokens=88 WHERE raw_id='keep'")
        c.execute("DELETE FROM usage_events WHERE raw_id='other'")

    result = persist_rows(
        **shared,
        pricing=pricing_engine,
        usage_rows=[row, replace(row, raw_id="other")],
        prepare=prepare,
        finalize=finalize,
    )
    assert result["repricedEvents"] == 1
    assert result["usageRowsChanged"] == 3
    with db.connect_readonly(path) as c:
        assert [
            r[0] for r in c.execute("SELECT raw_id FROM usage_events ORDER BY raw_id")
        ] == ["keep", "price"]


def test_mixed_batch_results_and_replayed_counters(tmp_path):
    from spend_app import db, ingest_runner
    from spend_app.adapters import file_cache, opencode_granular, unchanged

    path = tmp_path / "replay.db"
    db.initialize(path)
    merged = [
        {
            "status": "success",
            "eventsWritten": 9,
            "usageRowsChanged": 0,
            "repricedEvents": 9,
        },
        {
            "status": "success",
            "eventsWritten": 1,
            "unpricedEventsWritten": 2,
            "coverageGapsWritten": 1,
        },
        {"status": "success", "eventsWritten": 0, "usageRowsChanged": 2},
    ]
    for merge in (file_cache.merge_results, opencode_granular.combine_results):
        record = merge(merged)
        assert record["eventsWritten"] == 10 and record["repricedEvents"] == 9
        assert ingest_runner.usage_writes(record) == 6
    key = (str(path), "sample")
    unchanged.remember(path, "grok_local", key, (), record)
    replay = unchanged.replay(path, "grok_local", key, ())
    assert replay["unchanged"] and replay["repricedEvents"] == 0
    assert ingest_runner.usage_writes(replay) == 0
