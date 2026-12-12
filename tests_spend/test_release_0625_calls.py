"""Per-call replay, credit evidence, migration and sync under synthetic profiles."""

import json
import sqlite3
from datetime import UTC, datetime
from itertools import permutations

import pytest

from spend_app import db, native_usage
from spend_app.adapters import (
    copilot_local as copilot,
)
from spend_app.adapters import (
    file_cache,
)
from spend_app.adapters import (
    qoder_local as qoder,
)
from spend_app.adapters.common import stable_id
from spend_app.credit_usage import decode_credit
from spend_app.sync import apply_sync_push, export_sync_batch
from spend_app.sync_validation import validate_usage
from spend_app.wealthfront.providers import _credits_for_entry
from tests_spend.test_harness_coverage_0623 import _settings

NOW = datetime(2026, 12, 11, 16, 30, tzinfo=UTC)
STAMP = "2026-12-11T15:00:00Z"


def cop(
    *, seq=4, uid="one", eid="entry", thin=False, parts=None, metered=True, sid="demo"
):
    usage = {
        "model": "mai-code-2-flash",
        "accounting": {"sequence": seq, "usageId": uid, "sourceSessionId": sid},
        "copilotUsage": {"tokenDetails": [{"tokenType": "input", "tokenCount": 20000}]},
    }
    if not thin:
        usage.update(
            inputTokens=20000,
            cacheReadTokens=80000,
            outputTokens=1000,
            reasoningTokens=250,
        )
    if parts is not None:
        usage["copilotUsage"]["tokenDetails"] = parts
    if metered:
        usage["copilotUsage"]["totalNanoAiu"] = 165000000
    return {
        "type": "session.usage_record",
        "id": eid,
        "timestamp": STAMP,
        "data": {"usage": usage},
    }


def qod(
    *,
    req="r",
    mid="m",
    uid="u",
    original=1.5,
    credits=1.2,
    billable=True,
    tokens=0,
    sid="demo",
):
    return {
        "type": "assistant",
        "sessionId": sid,
        "uuid": uid,
        "timestamp": STAMP,
        "message": {
            "id": mid,
            "model": "qmodel_latest",
            "usage": {
                "input_tokens": tokens,
                "output_tokens": 0,
                "request_id": req,
                "billable": billable,
                "credits": credits,
                "original_credits": original,
            },
        },
    }


def ingest(path, engine, adapter, *rows, name="events", append=False):
    log = path.parent / (name + ".jsonl")
    with log.open("a" if append else "w", encoding="utf-8") as out:
        for row in rows:
            out.write(json.dumps(row) + "\n")
    result = adapter.ingest(database_path=path, pricing=engine, session_glob=str(log))
    assert result["status"] != "failed", result
    return result


def events(path):
    with db.connect(path) as conn:
        return [
            dict(row)
            for table in ("usage_events", "unpriced_usage_events")
            for row in conn.execute(f"SELECT * FROM {table} ORDER BY raw_id")
        ]


def restart(path, adapter):
    file_cache.clear_cache(path)
    adapter.clear_cache(path)


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("later", ["together", "append", "other", "rotated"])
def test_copilot_thin_and_full_duplicates(tmp_path, pricing_engine, first, later):
    path = tmp_path / "spend.db"
    a, b = (
        cop(thin=first, eid="a", metered=first),
        cop(thin=not first, eid="b", metered=not first),
    )
    if later == "together":
        result = ingest(path, pricing_engine, copilot, a, b)
        assert result["duplicatesRemoved"] == 1
    else:
        result = ingest(path, pricing_engine, copilot, a)
        if first:
            assert result["status"] == "partial"
            assert not events(path)[0]["telemetry_complete"]
        restart(path, copilot)
        result = ingest(
            path,
            pricing_engine,
            copilot,
            b,
            name="second" if later == "other" else "events",
            append=later == "append",
        )
    assert result["status"] == "success"
    (row,) = events(path)
    assert (
        row["input_tokens"],
        row["cached_input_tokens"],
        row["output_tokens"],
        row["reasoning_tokens"],
    ) == (100000, 80000, 1000, 250)
    assert row["cost_usd"] == pytest.approx(0.00165)
    with db.connect(path) as conn:
        assert not conn.execute("SELECT 1 FROM coverage_gap_events").fetchone()


@pytest.mark.parametrize(
    "adapter,weak,strong",
    [
        (copilot, cop(seq=None), cop()),
        (copilot, cop(seq=None, uid=None), cop()),
        (qoder, qod(req=None, original=0.5, credits=0.5), qod()),
        (qoder, qod(req=None, mid=None, original=0.5, credits=0.5), qod()),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_ids_arrive_late_and_replay_across_files(
    tmp_path, pricing_engine, adapter, weak, strong, reverse
):
    path = tmp_path / "spend.db"
    order = [weak, strong] if not reverse else [strong, weak]
    ingest(path, pricing_engine, adapter, order[0])
    first_id = events(path)[0]["raw_id"]
    for n, row in enumerate([order[1], weak, strong]):
        restart(path, adapter)
        ingest(path, pricing_engine, adapter, row, name=f"retry{n}")
        (item,) = events(path)
        assert item["raw_id"] == first_id
        assert item["cost_usd"] == pytest.approx(0.02 if adapter is qoder else 0.00165)


@pytest.mark.parametrize(
    "adapter,first,second",
    [(qoder, qod(), qod(req="r2")), (copilot, cop(), cop(seq=5))],
)
def test_shared_fallback_never_collapses_distinct_calls(
    tmp_path, pricing_engine, adapter, first, second
):
    path = tmp_path / "spend.db"
    result = ingest(path, pricing_engine, adapter, first, second)
    assert len(events(path)) == 2
    assert result["status"] == "partial"
    assert any("ambiguous_call_identity" in x for x in result["issues"])


def test_same_source_id_on_two_profiles_stays_separate(tmp_path, pricing_engine):
    path = tmp_path / "spend.db"
    ingest(path, pricing_engine, copilot, cop())
    t = db.TOOL_KEY_OVERRIDES.set({"copilot": "copilot-work"})
    try:
        ingest(path, pricing_engine, copilot, cop(), name="other-profile")
    finally:
        db.TOOL_KEY_OVERRIDES.reset(t)
    assert {r["tool_key"] for r in events(path)} == {"copilot", "copilot-work"}


def test_copilot_partial_detail_rate_and_measured_zero(tmp_path, pricing_engine):
    path = tmp_path / "spend.db"
    record = cop(
        parts=[
            {"tokenType": "input", "tokenCount": 0, "batchSize": 10, "costPerBatch": 5}
        ],
        metered=False,
    )
    result = ingest(path, pricing_engine, copilot, record)
    assert "copilot_conflicting_token_counts" in result["issues"]
    (row,) = events(path)
    assert row["input_tokens"] == row["cached_input_tokens"] == 80000
    assert row["cost_usd"] is None


def test_legacy_pair_repair_and_sync_tombstone(tmp_path, pricing_engine):
    path = tmp_path / "spend.db"
    hub = tmp_path / "hub.db"
    db.initialize(path)
    db.initialize(hub)
    with db.connect(path) as conn:
        for value in ("m", "r"):
            db.upsert_usage_event(
                conn,
                db.UsageEvent(
                    "qoder_local",
                    "qoder",
                    "qoder:qwen4-max",
                    STAMP,
                    "demo",
                    None,
                    0,
                    0,
                    0,
                    0,
                    0,
                    None,
                    0.02,
                    0,
                    stable_id("qoder-local", "demo", value),
                    STAMP,
                ),
            )

    def send(cursor):
        packet, cursor = export_sync_batch(path, cursor=cursor)
        apply_sync_push(hub, pricing_engine, machine_id="pc", body=packet, now=NOW)
        return cursor

    cursor = send(None)
    assert len(events(hub)) == 2
    result = ingest(
        path, pricing_engine, qoder, qod(req=None, original=0.5, credits=0.5), qod()
    )
    assert result["usageRowsChanged"] == 2 and result["eventsWritten"] == 0
    from spend_app.usage_coverage import local_coverage

    with db.connect_readonly(path) as conn:
        sources = local_coverage(conn, now=NOW)["sources"]
        read = next(s for s in sources if s["source"] == "qoder_local")[
            "lastChangedRead"
        ]
        assert (read["newCalls"], read["correctedCalls"], read["duplicateRows"]) == (
            0,
            1,
            1,
        )
    assert len(events(path)) == 1
    send(cursor)
    (row,) = events(hub)
    assert row["cost_usd"] == pytest.approx(0.02)
    assert str(decode_credit(row["credit_usage"]).billed_credits) == "1.2"


def test_credits_survive_mixed_period_including_legacy_unknown(
    tmp_path, pricing_engine
):
    path = tmp_path / "spend.db"
    ingest(
        path,
        pricing_engine,
        qoder,
        qod(billable=False),
        qod(req="discount", mid="d", uid="d"),
        qod(req="full", mid="f", uid="f", credits=1.5),
        qod(req="tokens", mid="tok", uid="tok", original=0, credits=0, tokens=400),
    )

    def report():
        return native_usage.usage_report(
            _settings(path), pricing_engine, period="all", now=NOW
        )

    total = report()["total"]
    assert total["tokens"] == 400
    assert total["credits"] == 4.5 and total["billedCredits"] == pytest.approx(2.7)
    assert _credits_for_entry("qoder", report()["tools"][0]) == 4.5
    with db.connect(path) as conn:
        conn.execute(
            "UPDATE usage_events SET credit_usage=NULL WHERE credit_usage IS NOT NULL"
        )
    after = report()["total"]
    assert after["credits"] == pytest.approx(4.5)
    assert after["billedCredits"] is None and after["unknownBilledCreditEvents"] == 3


@pytest.mark.parametrize(
    "invalid",
    [
        '[true,"NaN",null]',
        '[true,"-2","1"]',
        '{"extra":"x"}',
        '["x",null,null]',
        "text",
        [True, "0", "0"],
    ],
)
def test_reject_non_numeric_credit_payloads(invalid):
    with pytest.raises(ValueError, match="credit"):
        validate_usage(
            {
                "raw_id": "x",
                "tool_key": "qoder",
                "model_key": "qoder:x",
                "occurred_at": STAMP,
                "credit_usage": invalid,
                "source": "qoder_local",
            },
            NOW,
        )


def test_v14_to_v15_preserves_rows(tmp_path, pricing_engine):
    path = tmp_path / "spend.db"
    ingest(path, pricing_engine, qoder, qod())
    (before,) = events(path)
    before.pop("credit_usage")
    with sqlite3.connect(path) as connection:
        for table in ("usage_events", "unpriced_usage_events"):
            connection.execute(f"ALTER TABLE {table} DROP COLUMN credit_usage")
        connection.execute("UPDATE app_meta SET value='14' WHERE key='schema_version'")
    db.initialize(path)
    db.initialize(path)
    (after,) = events(path)
    assert after.pop("credit_usage") is None
    assert before == after


@pytest.mark.parametrize("order", tuple(permutations(range(3))))
@pytest.mark.parametrize("provider", ["copilot", "qoder"])
def test_transitive_alias_replays_keep_the_full_measurement(
    tmp_path, pricing_engine, order, provider
):
    if provider == "copilot":
        adapter = copilot
        frames = [cop(seq=None, uid=None, thin=True), cop(seq=None), cop(eid="alt")]
    else:
        adapter = qoder
        frames = [
            qod(req=None, mid=None, original=0.2, credits=0.2),
            qod(req=None, original=0.7),
            qod(uid="fresh"),
        ]
    path = tmp_path / "spend.db"
    for index in order + order[::-1]:
        restart(path, adapter)
        ingest(path, pricing_engine, adapter, frames[index], name=f"frame{index}")
    (row,) = events(path)
    if provider == "copilot":
        assert row["input_tokens"] + row["output_tokens"] == 101000
        assert row["cost_usd"] == pytest.approx(0.00165)
    else:
        assert row["cost_usd"] == pytest.approx(0.02)


def test_credit_and_tokens_on_different_frames(tmp_path, pricing_engine):
    path = tmp_path / "spend.db"
    ingest(path, pricing_engine, qoder, qod(), qod(original=0, credits=0, tokens=100))
    (row,) = events(path)
    assert row["input_tokens"] == 100 and row["cost_usd"] is None
    assert str(decode_credit(row["credit_usage"]).billed_credits) == "1.2"


@pytest.mark.parametrize("reverse", [False, True])
def test_qoder_complementary_token_fields_and_credit_only_frame(
    tmp_path, pricing_engine, reverse
):
    path = tmp_path / "spend.db"
    a = qod(tokens=301, credits=None, original=None)
    b = qod(credits=None, original=None)
    del a["message"]["usage"]["output_tokens"]
    usage = b["message"]["usage"]
    del usage["input_tokens"]
    usage.update(
        output_tokens=70,
        cache_read_input_tokens=123,
        cache_creation_input_tokens=20,
        cache_creation={"ephemeral_1h_input_tokens": 11},
    )
    first, second = (b, a) if reverse else (a, b)
    result = ingest(path, pricing_engine, qoder, first, qod())
    assert "qoder_incomplete_usage" in result["issues"]
    assert events(path)[0]["telemetry_complete"] == 0
    restart(path, qoder)
    ingest(path, pricing_engine, qoder, second, name="part2")
    for frame in (first, second, qod()):
        restart(path, qoder)
        ingest(path, pricing_engine, qoder, frame, name="retry")
        (row,) = events(path)
        assert row["input_tokens"] == 424 and row["cached_input_tokens"] == 123
        assert row["output_tokens"] == 70
        assert row["cache_write_tokens"] == 20 and row["cache_write_1h_tokens"] == 11
        assert row["cost_usd"] is None
        assert str(decode_credit(row["credit_usage"]).billed_credits) == "1.2"
        assert "telemetry_complete" not in row


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("mode", ["charge_only", "missing_flag"])
def test_same_call_can_complete_split_billing_evidence(
    tmp_path, pricing_engine, reverse, mode
):
    path = tmp_path / "credits.db"
    pair = (
        (qod(credits=None, billable=None), qod(original=None))
        if mode == "charge_only"
        else (qod(credits=None), qod(billable=None))
    )
    if reverse:
        pair = pair[::-1]
    ingest(path, pricing_engine, qoder, pair[0])
    restart(path, qoder)
    ingest(path, pricing_engine, qoder, pair[1], name="other")
    for frames in (pair, pair[::-1], (pair[0],)):
        restart(path, qoder)
        replay = ingest(path, pricing_engine, qoder, *frames, name="replay")
        (row,) = events(path)
        credit = decode_credit(row["credit_usage"])
        assert replay["usageRowsChanged"] == 0
        assert str(credit.list_credits) == "1.5"
        assert str(credit.billed_credits) == "1.2"
        assert row["cost_usd"] == pytest.approx(0.02)


@pytest.mark.parametrize("other", [qod(credits=1.1), qod(billable=False)])
@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_charge_remains_unknown_after_restarts_until_newer_measurement(
    tmp_path, pricing_engine, other, reverse
):
    path = tmp_path / "credits.db"
    a, b = (qod(), other) if reverse else (other, qod())
    ingest(path, pricing_engine, qoder, a)
    for i, frame in enumerate((b, a, b)):
        restart(path, qoder)
        res = ingest(path, pricing_engine, qoder, frame, name=f"retry{i}")
        assert "qoder_conflicting_credit_readings" in res["issues"]
        (row,) = events(path)
        credit = decode_credit(row["credit_usage"])
        assert credit.billed_credits is None
        assert str(credit.list_credits) == "1.5"
        assert row["cost_usd"] == pytest.approx(0.02)
    total = native_usage.usage_report(
        _settings(path), pricing_engine, period="all", now=NOW
    )["total"]
    assert total["billedCredits"] is None and total["unknownBilledCreditEvents"] == 1
    later = qod(credits=0, billable=False)
    later["timestamp"] = "2026-12-11T15:05:00Z"
    restart(path, qoder)
    clean = ingest(path, pricing_engine, qoder, later, name="later")
    assert clean["usageRowsChanged"] == 1 and not clean["issues"]
    (row,) = events(path)
    assert decode_credit(row["credit_usage"]).billed_credits == 0


def test_distinct_timestamps_do_not_fabricate_a_charge(tmp_path, pricing_engine):
    path = tmp_path / "credits.db"
    final = qod(credits=None, billable=None)
    final["timestamp"] = "2026-12-11T15:05:00Z"
    token_frame = qod(tokens=100, original=None, credits=None)
    ingest(path, pricing_engine, qoder, final, token_frame)
    restart(path, qoder)
    ingest(path, pricing_engine, qoder, qod(original=None), name="charge")
    (row,) = events(path)
    credit = decode_credit(row["credit_usage"])
    assert credit.billed_credits is None and str(credit.list_credits) == "1.5"
    assert row["input_tokens"] == 100 and row["cost_usd"] is None
