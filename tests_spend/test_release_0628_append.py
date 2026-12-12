"""Compare incremental Codex reads with the full reducer after each mutation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from spend_app.adapters import codex_append, codex_local, common
from spend_app.db import connect_readonly


def line(kind, payload, second=0):
    return (
        json.dumps(
            dict(
                type=kind, timestamp=f"2026-12-08T00:00:{second:02d}Z", payload=payload
            )
        )
        + "\n"
    ).encode()


def context(model="gpt-5.3-codex", turn="first"):
    return line("turn_context", {"model": model, "turn_id": turn})


def usage(i, *, cumulative=None, last=1, request=None, coarse=False):
    def vector(n):
        if coarse:
            return {"total_tokens": n * 120}
        return dict(
            input_tokens=100 * n,
            cached_input_tokens=25 * n,
            cache_write_input_tokens=0,
            output_tokens=n * 20,
            reasoning_output_tokens=n * 3,
            total_tokens=n * 120,
        )

    info = {}
    if last is not None:
        info["last_token_usage"] = vector(last)
    if cumulative is not None:
        info["total_token_usage"] = vector(cumulative)
    return line("event_msg", dict(type="token_count", request_id=request, info=info), i)


def header(**extra):
    return (
        line("session_meta", dict(id="test", originator="codex_cli_rs", **extra))
        + line("response_item", {"message": "private-transcript" * 4400})
        + context()
    )


def ingest(db, folder, pricing):
    return codex_local.ingest(
        database_path=db, session_glob=str(folder / "*.jsonl"), pricing=pricing
    )


def facts(db):
    with connect_readonly(db) as c:
        data = []
        for t in ("usage_events", "unpriced_usage_events", "sessions"):
            data.append(
                [
                    {k: v for k, v in dict(r).items() if k not in {"id", "ingested_at"}}
                    for r in c.execute(
                        f"SELECT * FROM {t} ORDER BY "
                        + ("raw_id" if t != "sessions" else "session_id")
                    )
                ]
            )
        data.append(
            [
                tuple(r)
                for r in c.execute(
                    "SELECT * FROM usage_keys ORDER BY kind,source,digest"
                )
            ]
        )
        data.append(
            [
                tuple(r)
                for r in c.execute(
                    "SELECT key,value FROM app_meta WHERE key LIKE 'codex.counter-ranges%' ORDER BY key"
                )
            ]
        )
        return data


@pytest.fixture
def compare(tmp_path, pricing_engine):
    fast, slow = tmp_path / "fast.db", tmp_path / "slow.db"
    file = tmp_path / "turns.jsonl"

    def check():
        result = ingest(fast, tmp_path, pricing_engine)
        codex_append.clear(slow)
        baseline = ingest(slow, tmp_path, pricing_engine)
        assert result["status"] != "failed" and baseline["status"] != "failed"
        assert result["eventsSeen"] == baseline["eventsSeen"]
        assert facts(fast) == facts(slow)
        return result

    yield file, fast, check
    codex_local.clear_cache(fast)
    codex_local.clear_cache(slow)


def append(path, raw):
    with path.open("ab") as stream:
        stream.write(raw)


@pytest.mark.parametrize(
    "endings",
    [
        [usage(1, cumulative=1), usage(2, cumulative=2), usage(3, cumulative=3)],
        [usage(1), usage(1), usage(1), usage(3, cumulative=4)],
        [
            usage(1, cumulative=1),
            usage(2),
            usage(3, cumulative=3),
            usage(4, cumulative=4),
        ],
        [usage(1, cumulative=1), usage(2, cumulative=1), usage(3, cumulative=2)],
        [
            usage(1, cumulative=1, coarse=True),
            usage(2, cumulative=1),
            usage(3, cumulative=2),
        ],
        [
            usage(1, cumulative=2, last=2),
            usage(2, cumulative=1),
            usage(3, cumulative=2),
        ],
        [usage(1, cumulative=1), context("gpt-5.2", "next"), usage(3, cumulative=2)],
        [
            usage(1, cumulative=1),
            usage(2, cumulative=2),
            usage(1, cumulative=1),
            usage(4, cumulative=3),
        ],
        [usage(1, request="a"), usage(2, request="b"), usage(3, request="a", last=2)],
        [
            usage(1, cumulative=1, request="a"),
            usage(2, cumulative=2, request="b"),
            usage(3, cumulative=3),
        ],
        [usage(1, cumulative=1), b'{"corrupt":\n', usage(2, cumulative=2)],
    ],
)
def test_full_replay_parity(compare, endings):
    path, db, check = compare
    path.write_bytes(header() + endings[0])
    check()
    for suffix in endings[1:]:
        prior = path.stat().st_size
        append(path, suffix)
        result = check()
        if result["filesResumed"]:
            assert result["prefixBytesVerified"] == prior
            assert result["bytesDecoded"] == len(suffix)
    assert b"private-transcript" not in db.read_bytes()


def test_clean_restart_and_torn_tail(compare):
    path, db, check = compare
    path.write_bytes(header() + usage(1, cumulative=1))
    check()
    append(path, usage(2, cumulative=2))
    assert check()["filesResumed"] == 1
    assert check()["filesSkippedUnchanged"] == 1
    codex_local.clear_cache(db)
    append(path, usage(3, cumulative=3))
    assert check()["filesResumed"] == 0
    raw = usage(4, cumulative=4)
    append(path, raw[:39])
    assert check()["quarantined"] > 0
    append(path, raw[39:])
    check()
    assert len(facts(db)[0]) == 4


@pytest.mark.parametrize(
    "change", ["replace", "truncate", "rewrite_middle", "compressed", "unterminated"]
)
def test_replacement_and_archive_overlap(compare, change):
    path, db, check = compare
    original = (
        header()
        + usage(1, cumulative=1)
        + line("response_item", {"message": "x" * 10000})
    )
    path.write_bytes(original.rstrip() if change == "unterminated" else original)
    check()
    if change == "replace":
        new = path.with_suffix(".tmp")
        new.write_bytes(original + usage(2, cumulative=2))
        new.replace(path)
    elif change == "truncate":
        path.write_bytes(header() + usage(1, cumulative=1))
    elif change == "rewrite_middle":
        path.write_bytes(
            original.replace(b"gpt-5.3-codex", b"gpt-5.2-codex")
            + usage(2, cumulative=2)
        )
    elif change == "compressed":
        from backports import zstd

        Path(str(path) + ".zst").write_bytes(zstd.compress(original))
        append(path, usage(2, cumulative=2))
    else:
        append(path, b"\n" + usage(2, cumulative=2))
    r = check()
    if change != "compressed":
        assert r["filesResumed"] == 0
    assert len(facts(db)[0]) == (1 if change == "truncate" else 2)


def test_rollback_does_not_advance(compare, monkeypatch, pricing_engine):
    path, db, check = compare
    path.write_bytes(header() + usage(1, cumulative=1))
    check()
    append(path, usage(2, cumulative=2))
    original = common.persist_rows

    def fail(**kw):
        def abort(connection):
            raise RuntimeError("cancel synthetic transaction")

        return original(**{**kw, "finalize": abort})

    with monkeypatch.context() as m:
        m.setattr(common, "persist_rows", fail)
        assert ingest(db, path.parent, pricing_engine)["status"] == "failed"
    assert len(facts(db)[0]) == 1
    append(path, usage(3, cumulative=3))
    assert check()["filesResumed"] == 1
    assert len(facts(db)[0]) == 3


def test_writer_keeps_appending_during_parse(compare, monkeypatch):
    path, db, check = compare
    path.write_bytes(header() + usage(1, cumulative=1))
    check()
    append(path, usage(2, cumulative=2))
    real = codex_append.reduce_records

    def grow(*args, **kwargs):
        append(path, usage(3, cumulative=3))
        return real(*args, **kwargs)

    from spend_app.pricing import PricingEngine

    prices = PricingEngine.load(Path(__file__).resolve().parents[1] / "pricing")
    with monkeypatch.context() as m:
        m.setattr(codex_append, "reduce_records", grow)
        result = ingest(db, path.parent, prices)
        assert result["filesResumed"] == 1 and len(facts(db)[0]) == 2
    assert check()["filesResumed"] == 1
    assert len(facts(db)[0]) == 3


def test_stable_partial_preserves_diagnostics(compare):
    path, db, check = compare
    path.write_bytes(header() + b"not json\n" + usage(1, cumulative=1))
    result = check()
    steady = check()
    assert result["quarantined"] == steady["quarantined"] == 1
    assert "codex_partial_source_metadata" in steady["issues"]
    assert steady["bytesDecoded"] == 0
    append(path, usage(2, cumulative=2))
    assert check()["filesResumed"] == 1
    assert len(facts(db)[0]) == 2


def test_replay_fork_uses_own_counter_baseline(compare):
    path, db, check = compare
    path.write_bytes(header(forked_from_id="parent") + usage(1, cumulative=10))
    check()
    assert not facts(db)[0]
    start = line(
        "event_msg",
        {"type": "task_started", "turn_id": "child", "started_at": 1800000000},
        2,
    )
    append(path, start + context(turn="child") + usage(3, cumulative=11))
    assert check()["filesResumed"] == 0
    append(path, usage(4, cumulative=12))
    assert check()["filesResumed"] == 1
    assert sum(item["input_tokens"] for item in facts(db)[0]) == 200


def test_bounded_session_cache_and_explicit_clear(compare, monkeypatch):
    path, db, check = compare
    monkeypatch.setattr(codex_append, "_MAX_KEYS", 2)
    path.write_bytes(header() + usage(1, cumulative=1) + usage(2, cumulative=2))
    check()
    append(path, usage(3, cumulative=3))
    assert check()["filesResumed"] == 1
    append(path, usage(4, cumulative=4))
    assert check()["filesResumed"] == 0
    assert len(facts(db)[0]) == 4


def test_interleaved_boundaries_match_full_reducer():
    """Split deterministic mixed streams at many offsets, including stale revisions."""
    import random
    from dataclasses import replace

    from spend_app.adapters.codex_records import (
        ReplayRequired,
        RolloutState,
        reduce_records,
    )
    from spend_app.source_health import SourceHealth

    rng = random.Random(628)
    replayed = 0
    resumed = 0
    for stream in range(20):
        base = [json.loads(header().splitlines()[0]), json.loads(context())]
        health = SourceHealth()
        cut = RolloutState()
        received = {}
        for i in range(1, 32):
            count = rng.randrange(1, 10)
            chunk = [
                json.loads(
                    usage(
                        i,
                        cumulative=count if rng.randrange(3) else None,
                        request=("id" + str(rng.randrange(4)))
                        if rng.randrange(3) == 1
                        else None,
                    )
                )
            ]
            if i % 7 == 0:
                chunk.insert(0, json.loads(context("gpt-5.2", str(i))))
            base.extend(chunk)
            full_health = SourceHealth()
            session, full = reduce_records(base, full_health, "test")
            stage = replace(cut)
            try:
                now, delta = reduce_records(
                    base if i == 1 else chunk, health, "test", checkpoint=stage
                )
                resumed += 1
            except ReplayRequired:
                health = SourceHealth()
                stage = RolloutState()
                now, delta = reduce_records(base, health, "test", checkpoint=stage)
                received.clear()
                replayed += 1
            received.update((o.row.raw_id, o) for o in delta)
            assert now == session
            assert health == full_health
            assert list(received.values()) == full, (stream, i)
            cut = stage
    assert resumed > 500 and replayed > 0
