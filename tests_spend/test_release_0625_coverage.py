"""Local, opt-in accuracy reports with no provider-side actions."""

import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

from fastapi.testclient import TestClient

from spend_app import cli, db, usage_coverage
from spend_app.adapters import claude_local
from spend_app.adapters.common import stable_id
from spend_app.api import create_app
from spend_app.timeutil import iso_utc
from tests_spend.local_client_fixture import local_client
from tests_spend.test_api import make_settings
from tests_spend.test_release_0625_calls import NOW, STAMP, qod


def _seed(path):
    db.initialize(path)
    row = db.UsageEvent(
        "codex_local",
        "codex",
        "gpt-6.2-astra",
        STAMP,
        "private-id",
        "secret-project",
        120,
        90,
        5,
        0,
        40,
        35,
        None,
        0.002,
        "unique-id",
        STAMP,
    )
    unpriced = db.UnpricedUsageEvent(
        "codex_local",
        "codex",
        "gpt-6.3-astra",
        STAMP,
        "private-id",
        "secret-project",
        1000,
        700,
        0,
        0,
        200,
        50,
        0,
        True,
        None,
        "staged",
        STAMP,
    )
    with db.connect(path) as c:
        for item in (
            row,
            replace(row, raw_id="m:remote:secret", input_tokens=990001),
            replace(row, raw_id="billing", source="openai_admin"),
            replace(
                row,
                raw_id="past",
                occurred_at=iso_utc(NOW - timedelta(days=7, microseconds=1)),
            ),
            replace(row, raw_id="future", occurred_at=iso_utc(NOW)),
        ):
            db.upsert_usage_event(c, item)
        db.upsert_unpriced_event(c, unpriced)
        db.upsert_unpriced_event(
            c,
            replace(
                unpriced,
                raw_id="incomplete",
                telemetry_complete=False,
                unclassified_tokens=37,
            ),
        )
        c.execute(
            "INSERT INTO ingest_runs(source,started_at,finished_at,status,error,events_written) VALUES(?,?,?,'partial',?,1)",
            ("codex_local", STAMP, STAMP, "Unpriced models: gpt-6.3-astra"),
        )


def test_local_coverage_keeps_boundaries_and_does_not_conflate_price_with_capture(
    tmp_path, pricing_engine
):
    path = tmp_path / "coverage.db"
    _seed(path)
    with db.connect_readonly(path) as c:
        report = usage_coverage.local_coverage(c, now=NOW)
        preview = usage_coverage.pricing_preview(
            c, pricing_engine, start=NOW - timedelta(days=7), end=NOW
        )
        assert not c.total_changes
    assert report["total"] == {
        "events": 3,
        "tokens": 2602,
        "pricedEvents": 1,
        "pendingRateEvents": 1,
        "pendingRateTokens": 1200,
        "incompleteEvents": 1,
    }
    codex = next(item for item in report["sources"] if item["source"] == "codex_local")
    assert codex["collection"] == "recorded"
    assert codex["missingRates"] == [
        {"model": "gpt-6.3-astra", "events": 1, "tokens": 1200}
    ]
    assert preview["events"] == 1 and preview["tokens"] == 1200
    assert float(preview["apiEquivalentUsd"]) == 0.01068
    assert all(
        needle not in json.dumps(report)
        for needle in ("secret", "private-id", "unique-id", "billing", "m:remote")
    )


def test_api_read_and_bounds(tmp_path):
    path = tmp_path / "coverage.db"
    _seed(path)
    app = create_app(make_settings(path), enable_scheduler=False, now=NOW)
    client = local_client(app, path)
    assert client.get("/api/spend/coverage?days=0").status_code == 422
    assert client.get("/api/spend/coverage").json()["total"]["events"] == 3
    assert TestClient(app).get("/api/spend/coverage").status_code in (401, 403)


def test_cli_preview_has_no_writes_even_with_historical_duplicate_pair(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "spend.db"
    root = tmp_path / "qoder"
    root.mkdir()
    db.initialize(path)
    log = root / "session.jsonl"
    log.write_text(
        "\n".join(
            json.dumps(x) for x in (qod(req=None, original=0.5, credits=0.5), qod())
        ),
        encoding="utf-8",
    )
    with db.connect(path) as c:
        for alias, charge in (("m", 0.5 / 75), ("r", 0.02)):
            db.upsert_usage_event(
                c,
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
                    charge,
                    0,
                    stable_id("qoder-local", "demo", alias),
                    STAMP,
                ),
            )
    with closing(sqlite3.connect(path)) as c:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = path.read_bytes(), log.read_bytes()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "burnrate",
            "coverage",
            "--database",
            str(path),
            "--compare-source",
            "qoder",
            "--location",
            str(root),
        ],
    )
    assert cli.main() == 0
    reply = capsys.readouterr().out
    assert str(tmp_path) not in reply
    assert json.loads(reply)["reconciliation"] == {
        "source": "qoder_local",
        "files": 1,
        "observations": 2,
        "unreadableFiles": 0,
        "unusable": 0,
        "limited": False,
        "newCalls": 0,
        "correctedCalls": 1,
        "duplicateRows": 1,
        "calls": 1,
        "issues": [],
    }
    assert before == (path.read_bytes(), log.read_bytes())


def test_cli_missing_database_does_not_create_one(tmp_path, monkeypatch, capsys):
    path = tmp_path / "not-created.db"
    monkeypatch.setattr(sys, "argv", ["burnrate", "coverage", "--database", str(path)])
    assert cli.main() == 2
    assert not path.exists() and str(path) not in capsys.readouterr().out


def test_standing_reasons_clear_without_retaining_content(tmp_path, pricing_engine):
    path = tmp_path / "report.db"
    log = tmp_path / "private-session.jsonl"
    log.write_text(
        '{"type":"assistant","message":{"usage":{"input_tokens":100}}}\n{"secret-partial"',
        encoding="utf-8",
    )

    def read():
        claude_local.ingest(
            database_path=path, pricing=pricing_engine, session_glob=str(log)
        )
        with db.connect_readonly(path) as c:
            result = usage_coverage.local_coverage(c, now=NOW)
            assert "secret-partial" not in str(result)
            assert "private-session" not in str(result)
            return next(x for x in result["sources"] if x["source"] == "claude_local")

    assert read()["reasons"] == {
        "claude_request_identity_missing": 1,
        "unfinished_tail": 1,
    }
    assert read()["reasons"] == {
        "claude_request_identity_missing": 1,
        "unfinished_tail": 1,
    }
    log.write_text('{"type":"user"}\n', encoding="utf-8")
    assert "reasons" not in read()


def test_read_only_transcript_preview_counts_distinct_identities(
    tmp_path, pricing_engine
):
    from backports import zstd

    from spend_app.adapters import codex_local
    from tests_spend.test_codex_local import write_session

    path = tmp_path / "coverage.db"
    db.initialize(path)
    home = tmp_path / ".codex"
    sessions = home / "sessions"
    archive = home / "archived_sessions"
    sessions.mkdir(parents=True)
    archive.mkdir()
    file = sessions / "rollout.jsonl"
    write_session(file)
    (archive / "rollout.jsonl.zst").write_bytes(zstd.compress(file.read_bytes()))
    with db.connect_readonly(path) as c:
        preview = usage_coverage.preview_calls(c, "codex_local", str(home))
        assert preview["files"] == 2 and preview["unmatched"] == 2
        assert preview["repeatedObservations"] == 2 and c.total_changes == 0
        assert "session-fixture" not in str(preview)
    codex_local.ingest(
        database_path=path, pricing=pricing_engine, session_glob=str(file)
    )
    with db.connect_readonly(path) as c:
        preview = usage_coverage.preview_calls(c, "codex_local", str(home))
        assert preview["matched"] == 2 and preview["unmatched"] == 0
        malformed = tmp_path / "bad.jsonl"
        malformed.write_text('{"secret-tail"', encoding="utf-8")
        preview = usage_coverage.preview_calls(c, "claude_local", str(malformed))
        assert preview["reasons"] == {"unfinished_tail": 1}
        assert "secret-tail" not in str(preview) and c.total_changes == 0


def test_call_evidence_survives_quiet_pass(tmp_path, pricing_engine):
    from tests_spend.test_release_0625_calls import ingest, qoder

    path = tmp_path / "spend.db"
    ingest(path, pricing_engine, qoder, qod(req=None), qod())

    def get_sample():
        with db.connect_readonly(path) as c:
            report = usage_coverage.local_coverage(c, now=NOW)
            item = next(x for x in report["sources"] if x["source"] == "qoder_local")
            return item["lastChangedRead"]

    observed = get_sample()
    assert (
        observed["observations"] == 2 and observed["calls"] == observed["merged"] == 1
    )
    assert observed["unresolved"] == 0
    ingest(path, pricing_engine, qoder, append=True)
    assert get_sample() == observed


def test_latest_failure_preserves_success_and_sync_clock(tmp_path):
    path = tmp_path / "coverage.db"
    _seed(path)
    with db.connect(path) as c:
        c.execute(
            "INSERT INTO ingest_runs(source,started_at,finished_at,status,error,events_written) "
            "VALUES('codex_local',?,?,'failed','private failure',0)",
            (iso_utc(NOW), iso_utc(NOW)),
        )
        config = {
            "enabled": True,
            "lastSyncAt": STAMP,
            "usageChangesPending": True,
            "hubUrl": "https://private.example.invalid",
            "token": "private",
        }
        c.execute(
            "INSERT OR REPLACE INTO app_meta(key,value) VALUES (?,?)",
            (db.SETUP_META_KEY, json.dumps({"role": "spoke", "spokeConfig": config})),
        )
    with db.connect_readonly(path) as c:
        report = usage_coverage.local_coverage(c, now=NOW)
        assert not c.total_changes
    codex = next(item for item in report["sources"] if item["source"] == "codex_local")
    assert codex["lastSuccessfulRead"] == STAMP
    assert codex["lastRead"] == iso_utc(NOW)
    assert codex["collection"] == "failed"
    assert report["sync"] == {"lastSyncAt": STAMP, "ageSeconds": 5400, "pending": True}
    assert "private" not in json.dumps(report)
