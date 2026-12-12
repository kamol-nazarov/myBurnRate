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
