"""Deterministic regressions for the independent review of the incremental sweeps (PR #85).

Each test builds two databases, applies the same operations to both, and compares every
accounting table after each step. One side runs the incremental sweeps, the other the full
sweeps of 857eb0b (``_use_baseline_sweeps``), so each case must give the full-sweep result.
"""

from __future__ import annotations

import math
import sqlite3
import threading
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from spend_app import db, scheduler
from spend_app.adapters import common, grok_native
from spend_app.adapters.common import UsageRow
from spend_app.timeutil import epoch_micros
from tests_spend.test_incremental_sweeps_compat import _unpriced_event
from tests_spend.test_incremental_sweeps_equivalence import (
    T_LATE,
    T_OPEN,
    _assert_dbs_equal,
    _engine_base,
    _engine_expanded,
    _use_baseline_sweeps,
)

PRICE = _engine_base()
DATE = T_OPEN + timedelta(days=1)


def _row(raw_id: str, model: str = "model-open", **kwargs) -> UsageRow:
    data = dict(
        source="grok_local", tool_key="grok", model_key=model, occurred_at=DATE,
        session_id="test-session", project=None, input_tokens=100, cached_input_tokens=10,
        cache_write_tokens=0, cache_write_1h_tokens=0, output_tokens=25, reasoning_tokens=None,
        cost_usd=None, raw_id=raw_id,
    )
    data.update(kwargs)
    return UsageRow(**data)


class Pair:
    """The same operations on an incremental database and a full-sweep one."""

    def __init__(self, tmp_path: Path) -> None:
        self.inc = tmp_path / "incremental.db"
        self.full = tmp_path / "full.db"
        for path in (self.inc, self.full):
            db.initialize(path)

    def persist(self, rows=(), pricing=PRICE, *, label="", **kwargs):
        results = []
        for path in (self.inc, self.full):
            with (_use_baseline_sweeps() if path == self.full else nullcontext()):
                results.append(
                    common.persist_rows(
                        database_path=path, pricing=pricing, source="grok_local",
                        usage_rows=rows, **kwargs,
                    )
                )
        self.compare(label or "persist", results)
        return results[0]

    def apply(self, fn, *, label=""):
        for path in (self.inc, self.full):
            with db.connect(path) as connection:
                fn(connection)
        self.compare(label or "direct write")

    def compare(self, label, results=None):
        _assert_dbs_equal(
            self.full, self.inc,
            base_ret=results[1] if results else None, new_ret=results[0] if results else None,
            step_label=label,
        )


@pytest.fixture
def pair(tmp_path):
    return Pair(tmp_path)


def test_a_recreated_promotion_trigger_does_not_strand_a_completed_row(pair):
    """#5: the trigger is missing while a row is completed in place; initialize recreates it."""
    pair.apply(lambda c: db.upsert_unpriced_event(c, _unpriced_event("late", telemetry_complete=False)))
    pair.persist(label="first sweep")

    def drop_then_complete(connection):
        connection.execute("DROP TRIGGER unpriced_pending_update")
        db.upsert_unpriced_event(connection, _unpriced_event("late", telemetry_complete=True, output_tokens=40))

    pair.apply(drop_then_complete)
    result = pair.persist(label="initialize recreates the trigger, old digest")
    assert result["eventsWritten"] == 1


def test_a_trigger_dropped_and_recreated_by_hand_forces_a_full_scan(pair):
    pair.apply(lambda c: db.upsert_unpriced_event(c, _unpriced_event("late", telemetry_complete=False)))
    pair.persist(label="first sweep")

    def swap_trigger(connection):
        sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='unpriced_pending_update'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER unpriced_pending_update")
        db.upsert_unpriced_event(connection, _unpriced_event("late", telemetry_complete=True))
        connection.execute(sql)  # identical definition, new object

    pair.apply(swap_trigger)
    assert pair.persist(label="same SQL, lost continuity")["eventsWritten"] == 1


def test_a_gap_repaired_inside_the_prepare_callback_leaves_no_stale_summary(pair):
    """#6: grok_native.reconcile deletes a covered per-call event and its gap in prepare."""
    call = _row("grok-local:synthetic-call", "supergrok:unknown")
    turn = _row(
        "grok-native-usage:synthetic-turn", occurred_at=DATE + timedelta(seconds=1),
        grok_turn_elapsed_ms=2000, cost_usd=0.0,
    )

    def prepare(connection, rows):
        return grok_native.reconcile(connection, rows, [])

    pair.persist([call], prepare=prepare, label="unpriced call")
    pair.persist([turn], prepare=prepare, label="covering turn")
    pair.persist(label="an empty pass after it")
    with closing(sqlite3.connect(pair.inc)) as connection:
        assert connection.execute("SELECT count(*) FROM pricing_gaps").fetchone()[0] == 0


def test_a_gap_deleted_by_finalize_is_summarised_by_the_next_sweep(pair):
    """#6: the admin finalize removes unscoped twins after the sweep ran."""
    pair.persist([_row("g1", "unknown-a"), _row("g2", "unknown-a")], label="two gaps")

    def finalize(connection):
        connection.execute("DELETE FROM pricing_gap_events WHERE raw_id='g1'")

    pair.persist(finalize=finalize, label="finalize deletes after the sweep")
    pair.persist(label="the next sweep catches up")


def test_an_explicit_lower_id_usage_row_clears_its_gap(pair):
    """#9: a maintenance insert into a used id slot stages a gap's raw_id below the sequence."""
    pair.persist([_row("priced"), _row("gap", "unknown-review-model")], label="seed")

    def restore_into_old_slot(connection):
        record = dict(connection.execute("SELECT * FROM usage_events WHERE raw_id='priced'").fetchone())
        connection.execute("DELETE FROM usage_events WHERE raw_id='priced'")
        record["raw_id"] = "gap"
        columns = tuple(record)
        connection.execute(
            f"INSERT INTO usage_events ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
            tuple(record[k] for k in columns),
        )
        connection.execute("DELETE FROM unpriced_usage_events WHERE raw_id='gap'")

    pair.apply(restore_into_old_slot)
    pair.persist(label="sweep after the explicit-id insert")
    with closing(sqlite3.connect(pair.inc)) as connection:
        assert connection.execute("SELECT count(*) FROM pricing_gap_events").fetchone()[0] == 0


def test_a_raw_id_rewrite_that_stages_a_gap_is_seen(pair):
    pair.persist([_row("priced"), _row("gap", "unknown-review-model")], label="seed")

    def rename(connection):
        connection.execute("DELETE FROM usage_events WHERE raw_id='priced'")
        connection.execute(
            "INSERT INTO usage_events(source,tool_key,model_key,occurred_at,session_id,input_tokens,cached_input_tokens,"
            "cache_write_tokens,output_tokens,computed_cost_usd,raw_id,ingested_at) "
            "VALUES('grok_local','grok','model-open','2026-06-02T00:00:00Z','s',1,0,0,1,0.0,'tmp-id','2026-06-02T00:00:00Z')"
        )
        connection.execute("UPDATE usage_events SET raw_id='gap' WHERE raw_id='tmp-id'")
        connection.execute("DELETE FROM unpriced_usage_events WHERE raw_id='gap'")

    pair.apply(rename)
    pair.persist(label="sweep after the raw_id rewrite")


def test_a_same_shape_gap_correction_updates_the_summary(pair):
    """#9: same count, same min and max rowid; only occurred_at changes."""
    pair.persist([_row("gap-one", "old-model"), _row("gap-two", "old-model")], label="seed")
    pair.apply(
        lambda c: c.execute("UPDATE pricing_gap_events SET occurred_at='2026-07-01T00:00:00Z' WHERE raw_id='gap-one'")
    )
    pair.persist(label="sweep after the correction")


def test_a_stale_derived_epoch_is_judged_like_the_full_sweep(pair):
    """#9: a good ISO date with a stale epoch must not be skipped because of which models are pending."""
    pair.apply(
        lambda c: db.upsert_unpriced_event(
            c, _unpriced_event("early-model", model_key="model-open",
                               occurred_at=T_OPEN - timedelta(days=10), telemetry_complete=True)
        )
    )
    pair.persist(label="establish an early floor")

    def late_with_stale_epoch(connection):
        db.upsert_unpriced_event(
            connection, _unpriced_event("late-card", model_key="model-late",
                                        occurred_at=T_LATE + timedelta(days=1), telemetry_complete=True)
        )
        connection.execute(
            "UPDATE unpriced_usage_events SET occurred_epoch_us=? WHERE raw_id='late-card'",
            (epoch_micros(T_LATE - timedelta(days=10)),),
        )

    pair.apply(late_with_stale_epoch)
    pair.persist(label="sweep with the stale epoch")


def test_every_new_object_is_required_before_a_schema_is_current(tmp_path):
    """#11: schema_is_current must notice a missing trigger or table."""
    path = tmp_path / "spend.db"
    db.initialize(path)
    for drop in ("DROP TRIGGER unpriced_pending_update", "DROP TRIGGER unpriced_pending_insert",
                 "DROP INDEX idx_pricing_gap_events_model"):
        db.initialize(path)  # healed by the previous round
        with db.connect(path) as connection:
            assert db.schema_is_current(connection)
            connection.execute(drop)
            assert not db.schema_is_current(connection), drop


def test_an_older_schema_version_gets_every_new_object_on_its_first_initialize(tmp_path):
    """#11: a schema 12 database takes the non-current branch that skips the base script."""
    path = tmp_path / "spend.db"
    db.initialize(path)
    with db.connect(path) as connection:
        for drop in ("DROP TRIGGER unpriced_pending_insert", "DROP TRIGGER unpriced_pending_update",
                     "DROP TABLE unpriced_pending", "DROP INDEX idx_pricing_gap_events_model"):
            connection.execute(drop)
        connection.execute("UPDATE app_meta SET value='12' WHERE key='schema_version'")
    db.initialize(path)
    with closing(sqlite3.connect(path)) as connection:
        names = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'unpriced_pending%' OR name LIKE '%pricing_gap%'"
        )}
    assert {"unpriced_pending", "unpriced_pending_insert", "unpriced_pending_update",
            "idx_pricing_gap_events_model"} <= names


@pytest.mark.parametrize("stored", ["nan", "NaN", "inf", "-inf"])
def test_a_nonfinite_stored_prune_time_counts_as_overdue(tmp_path, stored):
    """#12: NaN made every comparison false, so pruning never ran again."""
    path = tmp_path / "spend.db"
    db.initialize(path)
    with db.connect(path) as connection:
        connection.execute("INSERT INTO app_meta(key,value) VALUES(?,?)", (scheduler.PRUNE_KEY, stored))
        connection.execute("INSERT INTO usage_changes(raw_id) VALUES('a'),('a'),('a')")
    assert scheduler.prune_wait_seconds(path, now=1_000.0) == 0.0
    clock = scheduler.PruneClock()
    ran = [clock.after_pass(path, n * 300.0, now_wall=1_000.0 + n * 300.0) for n in range(4)]
    assert any(ran) and not math.isnan(clock.next_check_mono)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT count(*) FROM usage_changes").fetchone()[0] == 1


def test_a_mark_set_by_another_writer_while_the_sweep_runs_is_not_lost(tmp_path):
    """The sweep clears its dirty marks in its own transaction; SQLite serialises writers."""
    path = tmp_path / "spend.db"
    db.initialize(path)
    common.persist_rows(database_path=path, pricing=PRICE, source="grok_local",
                        usage_rows=[_row("gap-a", "unknown-a")])
    inside = threading.Event()
    release = threading.Event()
    other_done = threading.Event()

    def other_writer():
        inside.wait(10)
        with db.connect(path) as connection:  # waits for the sweep's write lock
            db.record_pricing_gap(connection, model_key="unknown-b", source="grok_local",
                                  occurred_at="2026-06-02T00:00:00Z", raw_id="gap-b")
        other_done.set()

    def finalize(connection):
        inside.set()
        release.wait(0.5)  # the other writer is blocked behind this transaction

    thread = threading.Thread(target=other_writer)
    thread.start()
    common.persist_rows(database_path=path, pricing=PRICE, source="grok_local", usage_rows=[], finalize=finalize)
    thread.join(10)
    assert other_done.is_set()
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT 1 FROM pricing_gap_events WHERE raw_id='gap-b'").fetchone()
    # The sweep that follows summarises the model the other writer touched.
    common.persist_rows(database_path=path, pricing=PRICE, source="grok_local", usage_rows=[])
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute(
            "SELECT occurrences FROM pricing_gaps WHERE model_key='unknown-b'"
        ).fetchone() == (1,)


def test_a_pricing_change_between_passes_never_reuses_the_old_digest(pair):
    """Pin: the digest used to trust the pending log is the one of the engine that scanned."""
    pair.apply(lambda c: db.upsert_unpriced_event(
        c, _unpriced_event("new-card", model_key="model-newcard", telemetry_complete=True,
                           occurred_at=T_OPEN + timedelta(days=2))))
    pair.persist(pricing=PRICE, label="before the card exists")
    pair.persist(pricing=_engine_expanded(), label="the card arrives")
    pair.persist(pricing=PRICE, label="back to the old engine")


def test_recreating_the_last_objects_in_order_is_still_a_lost_continuity(pair):
    """Objects dropped from the end of sqlite_master and recreated in order get their rowids back."""
    pair.persist([_row("priced"), _row("gap", "unknown-review-model")], label="seed")
    tail = [item for item in db.SWEEP_TRACKING if item[1].startswith("usage_events_gap_dirty")]

    def drop_write_recreate(connection):
        for _kind, name, _sql in reversed(tail):
            connection.execute(f"DROP TRIGGER {name}")
        # staged while the triggers are gone
        connection.execute("DELETE FROM usage_events WHERE raw_id='priced'")
        connection.execute(
            "INSERT INTO usage_events(source,tool_key,model_key,occurred_at,session_id,input_tokens,"
            "cached_input_tokens,cache_write_tokens,output_tokens,computed_cost_usd,raw_id,ingested_at) "
            "VALUES('grok_local','grok','model-open','2026-06-02T00:00:00Z','s',1,0,0,1,0.0,'gap','2026-06-02T00:00:00Z')"
        )
        connection.execute("DELETE FROM unpriced_usage_events WHERE raw_id='gap'")
        for _kind, _name, sql in tail:
            connection.execute(sql)

    pair.apply(drop_write_recreate)
    pair.persist(label="the sweep must not trust the recreated triggers")
    with closing(sqlite3.connect(pair.inc)) as connection:
        assert connection.execute("SELECT count(*) FROM pricing_gap_events").fetchone()[0] == 0
