"""Guard against schema or app_meta drift between fresh single-tx init and full step-by-step init."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from spend_app import db

_RAW_TIMESTAMP_META_KEYS = frozenset({"auth_model.v1"})
_JSON_AT_META_KEYS = frozenset(
    {
        "repair.grok_call_dedupe.v1",
        "repair.ingest_error_redaction.v1",
        "repair.muse_rollup_cleanup.v1",
        "repair.organization_unscoped_twins.v1",
        "retired_usage.cursor.v1",
    }
)
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")


def _normalize_sql(sql: str | None) -> str | None:
    if sql is None:
        return None
    return " ".join(sql.split())


def _normalize_meta_value(key: str, value: str) -> object:
    if key in _RAW_TIMESTAMP_META_KEYS:
        assert _ISO_UTC_RE.match(value), f"Expected UTC timestamp in {key!r}, got {value!r}"
        return "<TIMESTAMP>"
    if key in _JSON_AT_META_KEYS:
        parsed = json.loads(value)
        assert isinstance(parsed, dict) and _ISO_UTC_RE.match(str(parsed.get("at", ""))), (
            f"Expected JSON dict with UTC 'at' in {key!r}, got {value!r}"
        )
        return {**parsed, "at": "<TIMESTAMP>"}
    return value


def _snapshot(path: Path) -> tuple[list[tuple[str, str, str | None]], dict[str, object]]:
    with sqlite3.connect(path) as connection:
        objects = [
            (kind, name, _normalize_sql(sql))
            for kind, name, sql in connection.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()
        ]
        meta = {
            key: _normalize_meta_value(key, value)
            for key, value in connection.execute(
                "SELECT key, value FROM app_meta ORDER BY key"
            ).fetchall()
        }
    return objects, meta


def test_fresh_fast_init_matches_full_step_by_step_init(tmp_path: Path, monkeypatch) -> None:
    fast_db = tmp_path / "fast.db"
    full_db = tmp_path / "full.db"

    used_fast = []
    real_fast = db._initialize_fresh_steps_in_one_tx

    def spy_fast(path: Path) -> bool:
        result = real_fast(path)
        used_fast.append(result)
        return result

    monkeypatch.setattr(db, "_initialize_fresh_steps_in_one_tx", spy_fast)
    db.initialize(fast_db)
    assert used_fast == [True]

    monkeypatch.setattr(db, "_initialize_fresh_steps_in_one_tx", lambda _path: False)
    db.initialize(full_db)

    fast_objects, fast_meta = _snapshot(fast_db)
    full_objects, full_meta = _snapshot(full_db)

    assert fast_objects == full_objects
    assert list(fast_meta) == list(full_meta)
    assert fast_meta == full_meta


def test_fast_init_steps_aside_when_another_initializer_already_ran_a_step(
    tmp_path: Path, monkeypatch
) -> None:
    # Two processes initialize one new file, e.g. the desktop and its tracker at first launch.
    # A created the file (so it takes the fast path); B saw an existing file and has committed
    # one ordinary step. A must finish the ordinary way, not collide on B's marker.
    from spend_app.provider_cost_sync import ensure_provider_cost_journal
    from spend_app.subscription_schema import upgrade_database

    racing_db = tmp_path / "racing.db"
    full_db = tmp_path / "full.db"
    upgrade_database(racing_db, db._initialize_base)  # A: the new file's base schema
    ensure_provider_cost_journal(racing_db)  # B: one ordinary step, committed
    assert db._initialize_fresh_steps_in_one_tx(racing_db) is False  # A steps aside
    db.initialize(racing_db)

    monkeypatch.setattr(db, "_initialize_fresh_steps_in_one_tx", lambda _path: False)
    db.initialize(full_db)
    assert _snapshot(racing_db) == _snapshot(full_db)
