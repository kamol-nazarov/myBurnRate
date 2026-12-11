"""WS3: compact per-session dedup state (zlib BLOB in app_meta), skip, migration, copies.

The two families are accounting-critical dedup state. These tests prove the storage
change is invisible to accounting: a value reads back exactly, in either stored form;
a write that changes nothing writes nothing; the migration is stepwise and resumable
and never leaves a value missing; and every path that copies or scans app_meta works.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
import zlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from spend_app import collector, db, scheduler, session_state
from spend_app.adapters import event_identity, opencode_granular, profiles_local
from spend_app.adapters.common import UsageRow, stable_id
from spend_app.adapters.opencode_schema import Message
from spend_app.adapters.usage_repair import read_meta, write_meta
from spend_app.auth_model import Principal
from spend_app.config import ROOT, Settings
from spend_app.db import UsageEvent

CODEX = "codex.counter-ranges.v1:"
OPENCODE = "opencode.granular.v1:"
STATE_KEYS = [CODEX + stable_id(f"ses_{i}", "initial") for i in range(3)] + [
    OPENCODE + stable_id(f"ses_{i}", "provider-a") for i in range(3)
]
# Keys of other writers: JSON text before and after.
OTHER_KEYS = {
    "opencode.providers.retag:v1": True,
    "opencode.cumulative-repair-scan:v2": {"after": "", "done": False},
    "connections.v2": {"version": 2, "requests": {}},
}
T0 = datetime(2026, 9, 1, 10, tzinfo=UTC)
T1 = datetime(2026, 9, 1, 10, 5, tzinfo=UTC)
WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE")


def _codex_value(count: int) -> dict:
    return {
        f"codex-counter:{i:064x}": [i * 1000, i * 1000 + 1500] for i in range(count)
    }


def _opencode_value(count: int) -> dict:
    revisions = {
        f"opencode-message:{i:064x}": [1796911869753.0 + i, 1, 1] for i in range(count)
    }
    names = (
        "input_tokens",
        "cached_input_tokens",
        "cache_write_tokens",
        "output_tokens",
        "unclassified_tokens",
    )
    return {
        "allocations": {
            "opencode-message:" + "0" * 64: {
                "basis": {name: 100 * i for i, name in enumerate(names)},
                "used": {name: 10 * i for i, name in enumerate(names)},
                "costBasis": "0.000123",
                "costUsed": "0",
            }
        },
        "revisions": revisions,
        "starts": {key: "2026-12-10T14:11:08.312000+00:00" for key in revisions},
    }


EDGE_CASES = {
    "none": None,
    "yes": True,
    "no": False,
    "zero": 1,
    "one": 1.0,
    "negative_zero": -0.0,
    "small": 5e-324,
    "huge": 10**25,
    "text": "é中\U0001f600",
    "empty_text": "",
    "nested": [1, [2, [3, {"a": []}]]],
    "empty": {},
}


def _settings(path: Path) -> Settings:
    return Settings(
        database_path=path,
        pricing_path=ROOT / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40_000,
        logs_path=path.parent / "logs",
    )


def _db(path: Path) -> Path:
    db.initialize(path)
    return path


def _raw(path: Path) -> dict:
    """Every app_meta row as stored."""
    with db.connect_readonly(path) as connection:
        return dict(connection.execute("SELECT key, value FROM app_meta").fetchall())


def _stored(path: Path, key: str):
    return _raw(path).get(key)


def _decoded(path: Path) -> dict:
    """Every state key read through read_meta (None when a key has no row)."""
    with db.connect_readonly(path) as connection:
        return {key: read_meta(connection, key, None) for key in STATE_KEYS}


def _expected(values: dict) -> dict:
    return {key: values.get(key) for key in STATE_KEYS}


def _seed_text(path: Path, values: dict) -> None:
    """Store values the way schema 13 did: JSON text with the default separators."""
    with db.connect(path) as connection:
        for key, value in values.items():
            connection.execute(
                "INSERT INTO app_meta(key,value) VALUES(?,?)",
                (key, json.dumps(value, sort_keys=True)),
            )


def _as_text(path: Path, keys) -> None:
    """Put stored values back into the schema 13 form."""
    with db.connect(path) as connection:
        for key in keys:
            text = json.dumps(read_meta(connection, key, None), sort_keys=True)
            connection.execute("UPDATE app_meta SET value=? WHERE key=?", (text, key))


def _writes(statements: list[str]) -> list[str]:
    return [
        sql for sql in statements if sql.lstrip().upper().startswith(WRITE_PREFIXES)
    ]


def _opens_a_write_transaction(statements: list[str]) -> bool:
    return any(sql.strip().upper() == "BEGIN IMMEDIATE" for sql in statements)


def _trace_new_connections(monkeypatch) -> list[str]:
    """Collect every SQL statement of connections opened from now on in this test."""
    statements: list[str] = []
    connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    return statements


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def test_values_are_stored_compressed_and_read_back_exactly(tmp_path: Path):
    path = _db(tmp_path / "spend.db")
    values = {
        STATE_KEYS[0]: _codex_value(300),
        STATE_KEYS[3]: _opencode_value(200),
        STATE_KEYS[1]: {},
        STATE_KEYS[4]: {"revisions": {}, "allocations": {}},
        STATE_KEYS[2]: EDGE_CASES,
    }
    with db.connect(path) as connection:
        for key, value in values.items():
            assert write_meta(connection, key, value) is True
    raw = _raw(path)
    for key, value in values.items():
        assert isinstance(raw[key], bytes), key
        assert zlib.decompress(raw[key]) == session_state.canonical(value).encode(
            "utf-8"
        )
        got = _decoded(path)[key]
        # Canonical text compared, so 1 and 1.0 or -0.0 and 0.0 would not count as equal.
        assert session_state.canonical(got) == session_state.canonical(value)
        assert got == value
    assert len(raw[STATE_KEYS[0]]) < len(json.dumps(values[STATE_KEYS[0]])) / 3
    assert len(raw[STATE_KEYS[3]]) < len(json.dumps(values[STATE_KEYS[3]])) / 3


def test_other_keys_keep_their_json_text_form(tmp_path: Path):
    path = _db(tmp_path / "spend.db")
    with db.connect(path) as connection:
        for key, value in OTHER_KEYS.items():
            assert not session_state.is_state_key(key)
            write_meta(connection, key, value)
    raw = _raw(path)
    with db.connect_readonly(path) as connection:
        for key, value in OTHER_KEYS.items():
            assert raw[key] == json.dumps(value, sort_keys=True)
            assert read_meta(connection, key, None) == value
        # A missing key still gives the caller's default.
        assert read_meta(connection, CODEX + "missing", {"revisions": {}}) == {
            "revisions": {}
        }


def test_an_identical_write_writes_nothing(tmp_path: Path):
    path = _db(tmp_path / "spend.db")
    value = _opencode_value(50)
    with db.connect(path) as connection:
        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        assert write_meta(connection, STATE_KEYS[3], value) is True
        assert len(_writes(statements)) == 1
        connection.set_trace_callback(None)

    with db.connect(path) as connection:
        statements = []
        connection.set_trace_callback(statements.append)
        changes = connection.total_changes
        # The same content built again equals what is stored: nothing is written.
        same = json.loads(session_state.canonical(value))
        assert write_meta(connection, STATE_KEYS[3], same) is False
        assert connection.total_changes == changes
        assert _writes(statements) == []

        changed = {
            **value,
            "revisions": {
                **value["revisions"],
                "opencode-message:" + "f" * 64: [1.0, 0, 1],
            },
        }
        assert write_meta(connection, STATE_KEYS[3], changed) is True
        assert connection.total_changes == changes + 1
        assert len(_writes(statements)) == 1
    assert _decoded(path)[STATE_KEYS[3]] == changed


def test_a_value_stored_as_text_is_read_and_then_rewritten_in_place(tmp_path: Path):
    path = _db(tmp_path / "spend.db")
    value = _codex_value(40)
    _seed_text(path, {STATE_KEYS[0]: value})
    assert isinstance(_stored(path, STATE_KEYS[0]), str)
    assert _decoded(path)[STATE_KEYS[0]] == value
    with db.connect(path) as connection:
        # The same object the stored text holds, but not the bytes of the compact form:
        # stored again, now compressed. From then on the same value writes nothing.
        assert write_meta(connection, STATE_KEYS[0], value) is True
        assert write_meta(connection, STATE_KEYS[0], value) is False
    assert isinstance(_stored(path, STATE_KEYS[0]), bytes)
    assert _decoded(path)[STATE_KEYS[0]] == value


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def test_step_converts_in_bounded_steps_and_every_read_sees_old_or_new(tmp_path: Path):
    path = _db(tmp_path / "spend.db")
    values = {
        STATE_KEYS[0]: _codex_value(120),
        STATE_KEYS[1]: _codex_value(121),
        STATE_KEYS[3]: _opencode_value(45),
        STATE_KEYS[4]: _opencode_value(46),
    }
    _seed_text(path, values)
    with db.connect(path) as connection:
        for key, other in OTHER_KEYS.items():
            write_meta(connection, key, other)
    others = {key: value for key, value in _raw(path).items() if key not in values}
    # A budget that fits one value and never two: one value per step.
    budget = max(len(json.dumps(value)) for value in values.values()) + 1
    compressed: list[set] = []
    calls = 0
    while True:
        converted = session_state.migrate_step(path, budget=budget)
        calls += 1
        raw = _raw(path)
        assert converted in (0, 1)
        assert _decoded(path) == _expected(values)
        assert {key: raw[key] for key in others} == others
        compressed.append(
            {key for key, value in raw.items() if isinstance(value, bytes)}
        )
        if converted == 0:
            break
        assert session_state.MARKER not in raw
        assert calls <= len(values)
    assert calls == len(values) + 1
    assert compressed[0] and compressed[-1] == set(values)
    assert all(a <= b for a, b in itertools.pairwise(compressed))
    assert json.loads(raw[session_state.MARKER])["left"] == 0


def test_step_resumes_after_an_interrupted_step(tmp_path: Path, monkeypatch):
    path = _db(tmp_path / "spend.db")
    values = {STATE_KEYS[i]: _codex_value(20 + i) for i in range(3)}
    values.update({STATE_KEYS[i]: _opencode_value(10 + i) for i in range(3, 6)})
    _seed_text(path, values)
    real_encode = session_state.encode
    encoded = [0]

    def power_cut(text: str) -> bytes:
        encoded[0] += 1
        if encoded[0] == 3:
            raise RuntimeError("power cut")
        return real_encode(text)

    monkeypatch.setattr(session_state, "encode", power_cut)
    with pytest.raises(RuntimeError, match="power cut"):
        session_state.migrate_step(path)
    monkeypatch.setattr(session_state, "encode", real_encode)
    # The interrupted transaction was rolled back whole: nothing is half-done.
    raw = _raw(path)
    assert all(isinstance(raw[key], str) for key in values)
    assert session_state.MARKER not in raw
    assert _decoded(path) == _expected(values)

    steps = 0
    while session_state.migrate_step(path):
        steps += 1
        assert _decoded(path) == _expected(values)
    assert steps == 1
    raw = _raw(path)
    assert all(isinstance(raw[key], bytes) for key in values)
    assert json.loads(raw[session_state.MARKER])["left"] == 0
    assert _decoded(path) == _expected(values)


def test_step_leaves_a_value_that_is_not_json_as_it_is_and_stops_retrying(
    tmp_path: Path, monkeypatch
):
    path = _db(tmp_path / "spend.db")
    good = _codex_value(5)
    _seed_text(path, {STATE_KEYS[0]: good})
    with db.connect(path) as connection:
        connection.execute(
            "INSERT INTO app_meta(key,value) VALUES(?,?)", (STATE_KEYS[1], "not json")
        )
    assert session_state.migrate_step(path) == 1
    assert session_state.migrate_step(path) == 0
    raw = _raw(path)
    assert raw[STATE_KEYS[1]] == "not json"
    assert json.loads(raw[session_state.MARKER])["left"] == 1
    with db.connect_readonly(path) as connection:
        assert read_meta(connection, STATE_KEYS[0], None) == good
        with pytest.raises(ValueError):
            read_meta(connection, STATE_KEYS[1], None)  # it fails as it always did

    # Done: a later call only looks the marker up.
    statements = _trace_new_connections(monkeypatch)
    assert session_state.migrate_step(path) == 0
    assert _writes(statements) == [] and not _opens_a_write_transaction(statements)
    assert any(session_state.MARKER in sql for sql in statements)


def test_step_on_a_missing_or_fresh_database(tmp_path: Path, monkeypatch):
    missing = tmp_path / "missing.db"
    assert session_state.migrate_step(missing) == 0
    assert not missing.exists()
    fresh = _db(tmp_path / "fresh.db")
    assert session_state.migrate_step(fresh) == 0
    assert json.loads(_raw(fresh)[session_state.MARKER])["left"] == 0
    statements = _trace_new_connections(monkeypatch)
    assert session_state.migrate_step(fresh) == 0
    assert _writes(statements) == [] and not _opens_a_write_transaction(statements)


def test_collection_pass_runs_the_step(tmp_path: Path, monkeypatch):
    settings = _settings(tmp_path / "spend.db")
    _seed_text(_db(settings.database_path), {STATE_KEYS[0]: _codex_value(30)})
    monkeypatch.setattr(scheduler, "_run_ingest_specs", lambda *_a, **_k: None)
    monkeypatch.setattr(
        profiles_local, "ingest", lambda **_k: {"written": 0, "status": "skipped"}
    )
    summary = collector.run_local_pass(settings, object())
    assert summary["errors"] == []
    assert isinstance(_stored(settings.database_path, STATE_KEYS[0]), bytes)
    assert _decoded(settings.database_path)[STATE_KEYS[0]] == _codex_value(30)


def test_a_failing_step_is_reported_and_the_collection_pass_goes_on(
    tmp_path: Path, monkeypatch
):
    settings = _settings(tmp_path / "spend.db")
    _db(settings.database_path)

    def broken(_path):
        raise RuntimeError("disk")

    monkeypatch.setattr(session_state, "migrate_step", broken)
    monkeypatch.setattr(scheduler, "_run_ingest_specs", lambda *_a, **_k: None)
    monkeypatch.setattr(
        profiles_local, "ingest", lambda **_k: {"written": 0, "status": "skipped"}
    )
    summary = collector.run_local_pass(settings, object())
    assert summary["errors"] == ["session state migration step failed (RuntimeError)"]
    assert summary["results"]["profiles_local"] == {"written": 0, "status": "skipped"}


def test_in_process_pass_runs_the_step(tmp_path: Path, monkeypatch):
    settings = _settings(tmp_path / "spend.db")
    _seed_text(_db(settings.database_path), {STATE_KEYS[0]: _codex_value(30)})
    monkeypatch.setattr(scheduler, "_run_ingest_specs", lambda *_a, **_k: None)
    monkeypatch.setattr("spend_app.collector.run_profile_pass", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "spend_app.setup_wizard.maybe_run_configured_spoke_sync", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        db,
        "maintenance_checkpoint_and_optimize",
        lambda *_a, **_k: {
            "ok": True,
            "mode": "PASSIVE",
            "busy": 0,
            "walPages": 0,
            "checkpointedPages": 0,
        },
    )
    monkeypatch.setattr(db, "maybe_create_verified_backup", lambda *_a, **_k: None)
    instance = scheduler.create_scheduler(settings, object())
    jobs = {job.id: job for job in instance.get_jobs()}
    jobs["local-ingest"].func()  # raises when any part of the pass fails
    assert isinstance(_stored(settings.database_path, STATE_KEYS[0]), bytes)
    assert _decoded(settings.database_path)[STATE_KEYS[0]] == _codex_value(30)


# ---------------------------------------------------------------------------
# The collectors that read and write the state see the same thing in either form
# ---------------------------------------------------------------------------


def _row(
    raw_id: str, source: str, tool_key: str, model_key: str, tokens: int, when: datetime
) -> UsageRow:
    return UsageRow(
        source=source,
        tool_key=tool_key,
        model_key=model_key,
        occurred_at=when,
        session_id="ses_9",
        project=None,
        input_tokens=tokens,
        cached_input_tokens=0,
        cache_write_tokens=0,
        cache_write_1h_tokens=0,
        output_tokens=0,
        reasoning_tokens=None,
        cost_usd=None,
        raw_id=raw_id,
    )


def _signature(rows) -> list:
    return [(row.raw_id, row.input_tokens, row.occurred_at.isoformat()) for row in rows]


def _counter_reconciliations(path: Path, *, as_text: bool):
    scope = stable_id("ses_9", "initial")
    key = CODEX + scope

    def counter(
        hex_digit: str, start: int, end: int, tokens: int
    ) -> event_identity.Observation:
        row = _row(
            "codex-counter:" + hex_digit * 64,
            "codex_local",
            "codex",
            "gpt-5",
            tokens,
            T0,
        )
        return event_identity.Observation(
            row,
            (),
            float(start),
            "cumulative_delta",
            components=(
                ("counter_scope", scope),
                ("counter_start", start),
                ("counter_end", end),
            ),
        )

    first = [counter("1", 0, 100, 100)]
    # The interval counted before, the next one, and a fragment that overlaps both.
    later = [counter("2", 100, 150, 50), counter("3", 0, 150, 150)]
    _db(path)
    with db.connect(path) as connection:
        saved = event_identity.reconcile(connection, list(first))
    if as_text:
        _as_text(path, [key])
    with db.connect(path) as connection:
        issues: list[str] = []
        again = event_identity.reconcile(connection, first + later, issues)
        return (
            _signature(saved),
            _signature(again),
            issues,
            read_meta(connection, key, None),
        )


def test_counter_reconciliation_is_the_same_from_either_stored_form(tmp_path: Path):
    from_text = _counter_reconciliations(tmp_path / "text.db", as_text=True)
    from_blob = _counter_reconciliations(tmp_path / "blob.db", as_text=False)
    assert from_text[0] == [("codex-counter:" + "1" * 64, 100, T0.isoformat())]
    assert [row[0] for row in from_text[1]] == [
        "codex-counter:" + "1" * 64,
        "codex-counter:" + "2" * 64,
    ]
    assert from_text[2] == [
        "codex_overlapping_counter_fragment_requires_complete_history"
    ]
    assert from_text[3] == {
        "codex-counter:" + "1" * 64: [0, 100],
        "codex-counter:" + "2" * 64: [100, 150],
    }
    assert from_text == from_blob


def _message_reconciliations(path: Path, *, as_text: bool):
    key = OPENCODE + stable_id("ses_9", "provider-a")

    def message(hex_digit: str, tokens: int, started: datetime) -> Message:
        row = _row(
            "opencode-message:" + hex_digit * 64,
            "opencode_local",
            "opencode:provider-a",
            "opencode:model-a",
            tokens,
            started,
        )
        return Message(
            row=row,
            provider="provider-a",
            message_id=row.raw_id,
            revision=1.0,
            format="v2",
            started_at=started,
        )

    first = [message("1", 100, T0)]
    second = first + [message("2", 50, T1), message("3", 70, T0)]
    _db(path)
    with db.connect(path) as connection:
        saved = opencode_granular.reconcile_messages(connection, list(first), [])
    if as_text:
        _as_text(path, [key])
    with db.connect(path) as connection:
        issues: list[str] = []
        again = opencode_granular.reconcile_messages(connection, second, issues)
        return (
            _signature(saved),
            _signature(again),
            issues,
            read_meta(connection, key, None),
        )


def test_message_reconciliation_is_the_same_from_either_stored_form(tmp_path: Path):
    from_text = _message_reconciliations(tmp_path / "text.db", as_text=True)
    from_blob = _message_reconciliations(tmp_path / "blob.db", as_text=False)
    assert [row[1] for row in from_text[0]] == [100]
    assert [row[1] for row in from_text[1]] == [100, 50, 70]
    assert from_text[2] == []
    assert list(from_text[3]["revisions"]) == [
        "opencode-message:" + digit * 64 for digit in "123"
    ]
    assert from_text == from_blob


# ---------------------------------------------------------------------------
# Every path that copies or scans app_meta
# ---------------------------------------------------------------------------


def _with_values(path: Path) -> dict:
    """One compressed value and one still stored as text, as a database has both in a migration."""
    _db(path)
    values = {STATE_KEYS[0]: _codex_value(60), STATE_KEYS[1]: _codex_value(5)}
    with db.connect(path) as connection:
        write_meta(connection, STATE_KEYS[0], values[STATE_KEYS[0]])
    _seed_text(path, {STATE_KEYS[1]: values[STATE_KEYS[1]]})
    return values


def _assert_decodes(path: Path, values: dict) -> None:
    with db.connect_readonly(path) as connection:
        for key, value in values.items():
            assert read_meta(connection, key, None) == value, key


def test_backup_copy_keeps_the_values_readable(tmp_path: Path):
    path = tmp_path / "spend.db"
    values = _with_values(path)
    copy = tmp_path / "backups" / "copy.db"
    db.backup_database(path, copy)
    _assert_decodes(copy, values)
    with db.connect_readonly(copy) as connection:
        forms = [
            type(
                connection.execute(
                    "SELECT value FROM app_meta WHERE key=?", (key,)
                ).fetchone()[0]
            )
            for key in values
        ]
    assert forms == [bytes, str]  # copied as stored


def test_verified_backup_and_restore_keep_the_values_readable(tmp_path: Path):
    path = tmp_path / "spend.db"
    values = _with_values(path)
    backup = db.maybe_create_verified_backup(path, interval_seconds=0)
    assert backup is not None and backup.name.startswith("auto-verified-")
    _assert_decodes(backup, values)

    # The live file is lost after its first page.
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for side in ("-wal", "-shm"):
        Path(f"{path}{side}").unlink(missing_ok=True)
    size = path.stat().st_size
    with open(path, "r+b") as handle:
        handle.seek(4096)
        handle.write(b"\xde\xad\xbe\xef" * ((size - 4096) // 4))
    db._clear_database_caches(path)

    result = db.recover_corrupt_database(path)
    assert (
        result["action"] == "restored_backup" and result["restoredFrom"] == backup.name
    )
    _assert_decodes(path, values)


def test_cloud_backup_keeps_the_values_readable(tmp_path: Path):
    from spend_app.cloud import backup as cloud_backup

    path = tmp_path / "spend.db"
    values = _with_values(path)
    copy = tmp_path / "cloud-copy.db"
    cloud_backup._backup_sqlite(path, copy)
    _assert_decodes(copy, values)


def test_machine_data_delete_keeps_the_values_readable(tmp_path: Path):
    from spend_app.machine_data import delete_machine_data
    from spend_app.sync import register_machine, revoke_machine

    path = tmp_path / "data" / "spend.db"
    values = _with_values(path)
    gone = register_machine(path, name="Stolen laptop", os_name="Windows 11")[
        "machine"
    ]["id"]
    with db.connect(path) as connection:
        db.upsert_usage_event(
            connection,
            UsageEvent(
                source="claude_local",
                tool_key="claude-code",
                model_key="anthropic:claude-sonnet-4-6",
                occurred_at="2026-12-01T10:00:00Z",
                session_id="s",
                project="northwind",
                input_tokens=1000,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=500,
                reasoning_tokens=None,
                cost_usd=None,
                computed_cost_usd=1.25,
                raw_id=f"m:{gone}:evt-1",
                ingested_at="2026-12-01T10:00:01Z",
            ),
        )
    revoke_machine(path, machine_id=gone)
    # A copy made before the delete: it is dropped and replaced by one that reflects the delete.
    stale = db.maybe_create_verified_backup(path, interval_seconds=0)
    assert stale is not None
    result = delete_machine_data(path, gone, actor=Principal("system", "local-cli"))
    assert result["ok"] is True and result["freshBackup"] not in (None, stale.name)
    assert not stale.exists()
    _assert_decodes(path, values)  # after the delete's VACUUM
    _assert_decodes(path.parent / "backups" / result["freshBackup"], values)


def test_hub_export_ships_events_only_and_leaves_the_values_alone(tmp_path: Path):
    from spend_app.sync import export_sync_batch

    path = tmp_path / "spend.db"
    values = _with_values(path)
    before = {key: _stored(path, key) for key in values}
    batch, _cursor = export_sync_batch(path)
    shipped = json.dumps(batch, default=str)
    assert "codex-counter" not in shipped
    assert all(key not in shipped for key in values)
    assert {key: _stored(path, key) for key in values} == before


def test_support_bundle_metadata_read_leaves_the_values_alone(tmp_path: Path):
    from spend_app.diagnostics_repair import _read_readonly_bundle_metadata

    path = tmp_path / "spend.db"
    values = _with_values(path)
    before = {key: _stored(path, key) for key in values}
    _setup, recent_runs, beat, _hub_urls = _read_readonly_bundle_metadata(
        _settings(path), now_dt=datetime(2026, 12, 10, 20, tzinfo=UTC)
    )
    assert isinstance(recent_runs, list) and isinstance(beat, dict)
    assert {key: _stored(path, key) for key in values} == before


def test_sql_dump_round_trip(tmp_path: Path):
    path = tmp_path / "spend.db"
    values = _with_values(path)
    source = sqlite3.connect(path)
    try:
        dump = "\n".join(source.iterdump())
    finally:
        source.close()
    # The compressed value travels as a hex BLOB literal.
    assert "X'" + _stored(path, STATE_KEYS[0]).hex().upper()[:16] in dump.upper()
    target = sqlite3.connect(tmp_path / "dump.db")
    try:
        target.executescript(dump)
        for key, value in values.items():
            assert read_meta(target, key, None) == value
    finally:
        target.close()


def test_other_app_meta_scans_and_steps_leave_the_values_alone(tmp_path: Path):
    from spend_app.adapters.opencode_cumulative_repair import _unresolved_count

    path = tmp_path / "spend.db"
    values = _with_values(path)
    before = _raw(path)
    with db.connect(path) as connection:
        db.prune_retention_tables(connection, now="2026-12-10T20:00:00Z")
        assert _unresolved_count(connection) == 0
    assert db.migrate_usage_keys_step(path) == 0
    assert db.compact_usage_keys_steps(path) == 0
    after = _raw(path)
    assert {key: after[key] for key in values} == {key: before[key] for key in values}
    _assert_decodes(path, values)


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def test_code_a_schema_back_refuses_the_migrated_database(tmp_path: Path, monkeypatch):
    assert db.SCHEMA_VERSION == 14
    path = _db(tmp_path / "spend.db")
    _seed_text(path, {STATE_KEYS[0]: _codex_value(30)})
    while session_state.migrate_step(path):
        pass
    before = _raw(path)
    monkeypatch.setattr(db, "SCHEMA_VERSION", db.SCHEMA_VERSION - 1)  # what 0.6.23 is
    with pytest.raises(RuntimeError, match="newer schema"):
        db.initialize(path)
    assert _raw(path) == before
