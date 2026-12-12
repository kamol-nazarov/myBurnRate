"""Codex pricing boundaries and compressed rollout replay using generated records."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from backports import zstd

from spend_app.adapters import codex_archives, codex_local, file_cache
from spend_app.connection_paths import Inspector, LocationError, approved
from spend_app.db import connect, initialize
from spend_app.pricing import PricingEngine, UnpricedModelError
from spend_app.providers import REGISTRY
from tests_spend.test_codex_local import write_session


def test_astra_rates_and_launch_boundary(pricing_engine):
    launch = datetime(2026, 12, 11, tzinfo=UTC)
    for key in (
        "gpt-6.3-astra",
        "opencode:gpt-6.3-astra",
        "opencode:openai/gpt-6.3-astra",
    ):
        with pytest.raises(UnpricedModelError):
            pricing_engine.resolve(key, launch - timedelta(microseconds=1))

        def price(tokens, key=key):
            return pricing_engine.compute(
                model_key=key,
                occurred_at=launch,
                input_tokens=tokens,
                cached_input_tokens=72000,
                cache_write_tokens=0,
                output_tokens=10000,
            )

        assert price(272000) == Decimal("2.0288")
        assert price(272001) == Decimal("3.857616")
        assert pricing_engine.compute(
            model_key=key,
            occurred_at=launch,
            input_tokens=0,
            cached_input_tokens=0,
            cache_write_tokens=20000,
            output_tokens=0,
        ) == Decimal("0.20")


def make_archive(folder: Path, *, keep=False):
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / "rollout-test.jsonl"
    write_session(f)
    packed = folder / (f.name + ".zst")
    packed.write_bytes(zstd.compress(f.read_bytes()))
    if not keep:
        f.unlink()
    return packed


def test_price_upgrade_promotes_captured_events_once_without_reparsing(
    tmp_path, pricing_engine
):
    f = tmp_path / "rollout.jsonl"
    write_session(f, model="gpt-6.3-astra")
    f.write_text(f.read_text().replace("2026-08-30", "2026-12-11"), encoding="utf-8")
    db = tmp_path / "usage.db"
    old = PricingEngine(
        [p for p in pricing_engine.prices if p.model_key != "gpt-6.3-astra"]
    )
    assert collect(db, old, tmp_path)["unpricedEventsWritten"] == 2
    promoted = collect(db, pricing_engine, tmp_path)
    assert promoted["filesSkippedUnchanged"] == 1 and promoted["eventsWritten"] == 2
    assert promoted["usageRowsChanged"] == 0 and promoted["repricedEvents"] == 2
    assert collect(db, pricing_engine, tmp_path)["eventsWritten"] == 0
    with connect(db) as c:
        assert not c.execute("SELECT 1 FROM pricing_gaps").fetchone()
        assert not c.execute("SELECT 1 FROM unpriced_usage_events").fetchone()
        assert tuple(
            c.execute(
                "SELECT count(*),sum(input_tokens+output_tokens+cache_write_tokens) FROM usage_events"
            ).fetchone()
        ) == (2, 1900)


def collect(db, pricing, root):
    return codex_local.ingest(
        database_path=db,
        pricing=pricing,
        session_glob=str(root / "**" / "*.jsonl"),
    )


@pytest.mark.parametrize("keep", [True, False])
def test_packed_replay_is_exactly_once(tmp_path, pricing_engine, keep):
    root = tmp_path / ".codex"
    packed = make_archive(root / "archived_sessions", keep=keep)
    db = tmp_path / "usage.db"
    meta = REGISTRY.get("codex_local").connection
    inspector = Inspector()
    assert inspector.normalize(str(packed), meta) == str(packed.resolve())
    with pytest.raises(LocationError):
        inspector.normalize(str(packed), REGISTRY.get("claude_local").connection)
    checked = inspector.inspect("codex_local", str(root), meta)
    assert checked["usableSample"]
    before = packed.read_bytes()
    with approved(root, 1, checked["patterns"]):
        first = collect(db, pricing_engine, root)
        assert first["status"] == "success", first
        assert first["eventsWritten"] == 2
        assert first["files"] == 1 + keep
        # Simulate a fresh process, including the shared warm-state registry.
        codex_local.clear_cache(db)
        file_cache.clear_cache(db)
        second = collect(db, pricing_engine, root)
        assert second["eventsWritten"] == 0
        assert second["filesSkippedUnchanged"] == 1 + keep
        full = zstd.decompress(before)
        packed.write_bytes(zstd.compress(full[:50]) + zstd.compress(full[50:]))
        assert collect(db, pricing_engine, root)["eventsWritten"] == 0
    with connect(db) as c:
        assert tuple(
            c.execute(
                "SELECT count(*),sum(input_tokens+cache_write_tokens+output_tokens) FROM usage_events"
            ).fetchone()
        ) == (2, 1900)
        assert not c.execute("SELECT 1 FROM unpriced_usage_events").fetchone()


def test_archive_only_default_home_and_single_file_scope(
    tmp_path, pricing_engine, monkeypatch
):
    from spend_app.connections import execute
    from tests_spend.test_harness_coverage_0623 import _settings

    home = tmp_path / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    db = tmp_path / "usage.db"
    initialize(db)
    make_archive(home / "archived_sessions")
    result = execute(
        _settings(db), pricing_engine, REGISTRY.get("codex_local"), codex_local.ingest
    )
    assert result["eventsWritten"] == 2, result
    plain = home / "only.jsonl"
    write_session(plain)
    with approved(plain):
        probe = codex_local.ingest(
            database_path=db, pricing=pricing_engine, session_glob=str(plain)
        )
    assert probe["files"] == 1 and probe["eventsWritten"] == 0


def test_cli_default_backfill_finds_archived_only_but_keeps_explicit_scope(
    tmp_path, monkeypatch, capsys
):
    import json
    import sys

    from spend_app import cli
    from tests_spend.test_harness_coverage_0623 import _settings

    db = tmp_path / "backfill.db"
    home = tmp_path / "custom-codex"
    make_archive(home / "archived_sessions")
    unrelated = home / "other.jsonl"
    write_session(unrelated)
    selected = tmp_path / "selected"
    selected.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(cli, "load_settings", lambda: _settings(db))
    base = ["burnrate", "backfill", "codex-local"]

    def run(*extra):
        monkeypatch.setattr(sys, "argv", [*base, *extra])
        assert cli.main() == 0
        return json.loads(capsys.readouterr().out)

    assert run("--session-glob", str(selected / "*.jsonl"))["eventsWritten"] == 0
    result = run()
    assert result["files"] == 1 and result["eventsWritten"] == 2
    replay = run()
    assert replay["filesSkippedUnchanged"] == 1 and replay["usageRowsChanged"] == 0


@pytest.mark.parametrize("problem", ["bad", "truncated", "record", "total"])
def test_archive_failure_isolated_and_retried(
    tmp_path, pricing_engine, monkeypatch, problem
):
    root = tmp_path / "sessions"
    packed = make_archive(root)
    good = packed.read_bytes()
    if problem == "bad":
        packed.write_bytes(b"broken secret should never be shown")
    elif problem == "truncated":
        packed.write_bytes(good[:-2])
    elif problem == "record":
        monkeypatch.setattr(codex_archives, "MAX_LINE", 128)
    else:
        monkeypatch.setattr(codex_archives, "MAX_DECOMPRESSED", 256)
    db = tmp_path / "usage.db"
    failed = collect(db, pricing_engine, root)
    assert failed["status"] == "partial" and failed["eventsWritten"] == 0
    assert "secret" not in str(failed) and "codex_archive_" in str(failed["issues"])
    assert collect(db, pricing_engine, root)["filesSkippedUnchanged"] == 0
    write_session(root / "healthy.jsonl")
    assert collect(db, pricing_engine, root)["eventsWritten"] == 2
    monkeypatch.undo()
    packed.write_bytes(good)
    repaired = collect(db, pricing_engine, root)
    assert repaired["status"] == "success" and repaired["eventsWritten"] == 0
    assert repaired["files"] == 1
