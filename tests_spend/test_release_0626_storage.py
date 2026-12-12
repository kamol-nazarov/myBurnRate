"""The compact source registry must round-trip all historic identity and alias keys."""

import json
import sqlite3

import pytest

from spend_app import db, usage_codec
from spend_app.adapters.usage_repair import read_meta, write_meta
from tests_spend.test_release_0625_calls import cop, copilot, events, ingest, restart

DIGEST = bytes(range(32))


def key(source, kind=0):
    return f"usage.{'identity' if kind else 'alias'}.v1:{source}:{DIGEST.hex()}"


def test_canonical_codes_and_noncanonical_text_never_collide(tmp_path):
    path = tmp_path / "keys.db"
    db.initialize(path)
    assigned = [
        "claude",
        "codex",
        "opencode",
        "antigravity",
        "zcode",
        "traycer",
        "grok",
        "muse",
        "copilot",
        "qoder",
        "minimax",
    ]
    codes = {name + "_local": bytes([index]) for index, name in enumerate(assigned, 1)}
    for name, code in codes.items():
        assert usage_codec.SOURCE_CODES[name] == code
        assert usage_codec.decode_source(code) == name
    sources = [*codes, "unknown", chr(1), "1", "Codex_local", "custom-工作"]
    with db.connect(path) as c:
        for kind in (0, 1):
            for source in sources:
                value = {"sequence": 42, "cost": None, "source": source, "kind": kind}
                write_meta(c, key(source, kind), value)
                writes = c.total_changes
                write_meta(c, key(source, kind), value)
                assert c.total_changes == writes
        raw = list(c.execute("SELECT kind,source,digest FROM usage_keys"))
        assert len(raw) == 2 * len(sources)
        for kind, stored, digest in raw:
            assert digest == DIGEST
            name = usage_codec.decode_source(stored)
            assert stored == codes.get(name, name)
            assert read_meta(c, key(name, kind), None) == {
                "sequence": 42,
                "cost": None,
                "source": name,
                "kind": kind,
            }


def test_upgrade_after_v2_pass_preserves_current_writer_and_backup(tmp_path):
    path = tmp_path / "keys.db"
    db.initialize(path)
    source = "codex_local"
    k = key(source)
    with db.connect(path) as c:
        c.execute("UPDATE app_meta SET value='15' WHERE key='schema_version'")
        c.execute(
            "INSERT OR REPLACE INTO app_meta(key,value) VALUES('usage_keys.compact.v2','{}')"
        )
        write_meta(c, k, {"count": 10})
        assert c.execute("SELECT source from usage_keys").fetchone()[0] == source
    assert db.compact_usage_keys_step(path) == 0
    db._clear_database_caches(path)
    db.initialize(path)
    backups = list((tmp_path / "backups").glob("*.db"))
    assert len(backups) == 1
    with db.connect_readonly(backups[0]) as old:
        assert read_meta(old, k, None) == {"count": 10}
        assert (
            old.execute(
                "SELECT value FROM app_meta WHERE key='schema_version'"
            ).fetchone()[0]
            == "15"
        )
    with db.connect(path) as c:
        write_meta(c, k, {"count": 11})
        assert c.execute("SELECT count(*) FROM usage_keys").fetchone()[0] == 1
    assert db.compact_usage_keys_step(path) == 1
    with db.connect(path) as c:
        assert read_meta(c, k, None) == {"count": 11}
        write_meta(c, k, {"count": 12})
        # A leftover legacy copy from a previous process must lose to the newer row.
        c.execute(
            "INSERT OR REPLACE INTO app_meta(key,value) VALUES(?,?)",
            (k, json.dumps({"count": 8})),
        )
        c.execute("DELETE FROM app_meta WHERE key=?", (db.USAGE_KEYS_MARKER,))
    db._clear_database_caches(path)
    assert db.migrate_usage_keys_step(path) == 1
    with db.connect(path) as c:
        (row,) = c.execute("SELECT source,digest FROM usage_keys")
        assert tuple(row) == (b"\x02", DIGEST)
        assert read_meta(c, k, None) == {"count": 12}
        assert c.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def test_mid_batch_abort_rolls_back_key_and_cursor_together(tmp_path):
    path = tmp_path / "abort.db"
    db.initialize(path)
    with db.connect(path) as c:
        for i in range(4):
            c.execute(
                "INSERT INTO usage_keys VALUES(0,'claude_local',?,?)",
                (bytes([i]) * 32, json.dumps({"i": i})),
            )
        c.execute("""CREATE TRIGGER simulate_stop BEFORE UPDATE ON usage_keys
            WHEN hex(substr(OLD.digest,1,1))='02' BEGIN SELECT raise(ABORT,'stop'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="stop"):
        db.compact_usage_keys_step(path)
    with db.connect(path) as c:
        assert (
            c.execute(
                "SELECT COUNT(*) FROM usage_keys WHERE typeof(source)='text'"
            ).fetchone()[0]
            == 4
        )
        assert not c.execute(
            "SELECT 1 FROM app_meta WHERE key=?", (db.USAGE_KEYS_COMPACT_CURSOR_KEY,)
        ).fetchone()
        c.execute("DROP TRIGGER simulate_stop")
    assert db.compact_usage_keys_step(path) == 4
    assert db.compact_usage_keys_step(path) == 0
    with db.connect_readonly(path) as c:
        for i in range(4):
            k = "usage.alias.v1:claude_local:" + (bytes([i]) * 32).hex()
            assert read_meta(c, k, None) == {"i": i}


def test_partial_call_across_conversion_keeps_measured_token_classes(
    tmp_path, pricing_engine
):
    path = tmp_path / "calls.db"
    ingest(path, pricing_engine, copilot, cop(seq=None, thin=True))
    (old,) = events(path)
    with db.connect(path) as c:
        c.execute("UPDATE usage_keys SET source='copilot_local'")
    assert db.compact_usage_keys_step(path, limit=1) == 1
    restart(path, copilot)
    ingest(path, pricing_engine, copilot, cop(), name="final")
    while db.compact_usage_keys_step(path, limit=1):
        pass
    restart(path, copilot)
    ingest(path, pricing_engine, copilot, cop(seq=None, thin=True), name="replay")
    (after,) = events(path)
    assert after["raw_id"] == old["raw_id"]
    assert after["input_tokens"] + after["output_tokens"] == 101000


def test_first_start_and_ddl_still_initialize_inside_a_pass(tmp_path, monkeypatch):
    from spend_app.ingest import scheduled_pass

    path = tmp_path / "pass.db"
    original = db._initialize_steps
    calls = []

    def record(p):
        calls.append(p)
        original(p)

    monkeypatch.setattr(db, "_initialize_steps", record)
    with scheduled_pass():
        db.initialize(path)
        db.initialize(path)
        assert calls == [path]
        with db.connect(path) as c:
            c.execute("DROP TRIGGER admin_audit_no_delete")
        db.initialize(path)
        with db.connect_readonly(path) as c:
            assert c.execute(
                "SELECT 1 FROM sqlite_master WHERE name='admin_audit_no_delete'"
            ).fetchone()
        assert calls == [path, path]
    with scheduled_pass():
        db.initialize(path)
        assert calls == [path] * 3


def test_newer_schema_takes_over_between_sources(tmp_path):
    from spend_app.ingest import scheduled_pass

    path = tmp_path / "handoff.db"
    with scheduled_pass():
        db.initialize(path)
        with db.connect(path) as c:
            c.execute(
                "UPDATE app_meta SET value=? WHERE key='schema_version'",
                (str(db.SCHEMA_VERSION + 1),),
            )
        with pytest.raises(db.schema_handoff.DatabaseUpgradedError):
            db.initialize(path)
