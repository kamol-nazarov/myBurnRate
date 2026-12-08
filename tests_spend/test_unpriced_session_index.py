"""Tests for idx_unpriced_usage_session (commit ac74e61).

The Traycer overlap check looks up native rows of a session in
unpriced_usage_events. Without an index on session_id that lookup scanned the
whole table once per Traycer session. These tests pin the index's creation,
its upgrade path for current databases, the query plan of the overlap check,
and the duplicate removal that depends on the same lookup.
"""

from __future__ import annotations

import re
from pathlib import Path

from spend_app.adapters.traycer_local import drop_native_duplicates
from spend_app.db import connect, initialize, schema_is_current

INDEX = "idx_unpriced_usage_session"

# The unpriced branch of _traycer_native_overlap_token (spend_app/adapters/traycer_local.py),
# with the table name written out. Keep it in step with that query.
OVERLAP_QUERY_UNPRICED = """
SELECT 1 FROM (
    SELECT DISTINCT session_id, tool_key
    FROM unpriced_usage_events
    WHERE source = 'traycer_local'
      AND session_id IS NOT NULL
      AND tool_key != 'opencode'
) t
WHERE EXISTS (
    SELECT 1 FROM unpriced_usage_events n
    WHERE n.session_id = t.session_id
      AND (n.tool_key = t.tool_key OR n.tool_key LIKE t.tool_key || '-%')
      AND n.source != 'traycer_local'
)
LIMIT 1
"""


def _index_names(connection) -> set[str]:
    return {
        row[0]
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
    }


def _insert_unpriced(connection, *, raw_id: str, source: str, tool_key: str, session_id: str) -> None:
    connection.execute(
        """
        INSERT INTO unpriced_usage_events(
            source, tool_key, model_key, occurred_at, session_id, project,
            input_tokens, cached_input_tokens, cache_write_tokens, output_tokens,
            raw_id, ingested_at
        ) VALUES (?, ?, 'model-x', '2026-12-01T00:00:00Z', ?, 'project',
                  10, 0, 0, 5, ?, '2026-12-01T00:00:00Z')
        """,
        (source, tool_key, session_id, raw_id),
    )


def test_fresh_database_has_unpriced_session_index(tmp_path: Path) -> None:
    database = tmp_path / "x.db"

    initialize(database)

    with connect(database) as connection:
        assert INDEX in _index_names(connection)
        columns = [
            row[2]
            for row in connection.execute(f"PRAGMA index_info('{INDEX}')")
        ]
    assert columns == ["session_id"]


def test_current_database_without_index_gains_it_on_next_initialize(tmp_path: Path) -> None:
    database = tmp_path / "x.db"
    initialize(database)
    with connect(database) as connection:
        connection.execute(f"DROP INDEX {INDEX}")
        connection.commit()
        assert INDEX not in _index_names(connection)
        # The version stamp still matches, so this database is current except for the index.
        # Without the index it is no longer recognised as current and takes the full path.
        assert not schema_is_current(connection)

    initialize(database)

    with connect(database) as connection:
        assert INDEX in _index_names(connection)
        assert schema_is_current(connection)


def test_overlap_check_searches_native_rows_by_session_index(tmp_path: Path) -> None:
    database = tmp_path / "x.db"
    initialize(database)

    with connect(database) as connection:
        _insert_unpriced(
            connection, raw_id="trc-1", source="traycer_local", tool_key="claude", session_id="S1"
        )
        _insert_unpriced(
            connection, raw_id="native-1", source="claude_local", tool_key="claude", session_id="S1"
        )
        plan = [
            row[3]
            for row in connection.execute(
                "EXPLAIN QUERY PLAN " + OVERLAP_QUERY_UNPRICED
            )
        ]

    plan_text = "\n".join(plan)
    assert "SCAN n" not in plan_text, plan_text
    # The wording of the correlated lookup varies by SQLite version: "SEARCH n EXISTS USING INDEX ..."
    # on Windows CPython's bundled SQLite, "SEARCH n USING INDEX ..." under a correlated scalar
    # subquery on the Linux and macOS runners. Both mean the index serves the lookup.
    assert re.search(
        rf"SEARCH n (EXISTS )?USING (COVERING )?INDEX {INDEX} \(session_id=\?\)", plan_text
    ), plan_text


def test_drop_native_duplicates_removes_only_sessions_with_native_rows(tmp_path: Path) -> None:
    database = tmp_path / "x.db"
    initialize(database)

    with connect(database) as connection:
        # Session S1 has a native row, so its Traycer row is a duplicate.
        _insert_unpriced(
            connection, raw_id="trc-dup", source="traycer_local", tool_key="claude", session_id="S1"
        )
        _insert_unpriced(
            connection, raw_id="native-1", source="claude_local", tool_key="claude", session_id="S1"
        )
        # Session S2 has no native row, so its Traycer row must stay.
        _insert_unpriced(
            connection, raw_id="trc-keep", source="traycer_local", tool_key="claude", session_id="S2"
        )

        drop_native_duplicates(connection)
        connection.commit()

        remaining = {
            row[0]
            for row in connection.execute("SELECT raw_id FROM unpriced_usage_events")
        }

    assert remaining == {"native-1", "trc-keep"}
