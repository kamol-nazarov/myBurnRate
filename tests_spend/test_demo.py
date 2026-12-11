"""``burnrate demo``: a made-up month that looks like a real one."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from spend_app import demo
from spend_app.api import create_app
from spend_app.config import Settings
from spend_app.db import connect
from tests_spend.local_client_fixture import local_client

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 22, 18, 30, tzinfo=UTC)


def _settings(database: Path) -> Settings:
    return Settings(
        database_path=database,
        pricing_path=ROOT / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="America/New_York",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40000,
    )


import pytest


@pytest.fixture(scope="module")
def seeded_demo(tmp_path_factory):
    database = tmp_path_factory.mktemp("demo_shared") / "spend.db"
    info = demo.seed(database, now=NOW)
    return database, info


def test_seed_prices_every_row_and_spreads_them_over_two_computers(seeded_demo) -> None:
    database, info = seeded_demo
    with connect(database) as connection:
        events = connection.execute("SELECT COUNT(*), COUNT(DISTINCT project) FROM usage_events").fetchone()
        unpriced = connection.execute("SELECT COUNT(*) FROM unpriced_usage_events").fetchone()[0]
        laptop = connection.execute(
            "SELECT COUNT(*) FROM usage_events WHERE raw_id LIKE ?", (f"m:{info['laptop']}:%",)
        ).fetchone()[0]
        running = connection.execute("SELECT COUNT(*) FROM agent_runs WHERE state='running'").fetchone()[0]
    assert events[0] > 1000 and events[1] == len(demo.PROJECTS)
    assert unpriced == 0
    assert 0 < laptop < events[0]
    assert running == len(demo.AGENTS)


def test_the_same_seed_draws_the_same_month(seeded_demo, tmp_path: Path) -> None:
    first_db, _ = seeded_demo
    second_db = tmp_path / "b" / "spend.db"
    second_db.parent.mkdir()
    demo.seed(second_db, now=NOW)
    totals = []
    for database in (first_db, second_db):
        with connect(database) as connection:
            totals.append(connection.execute("SELECT COUNT(*), SUM(output_tokens) FROM usage_events").fetchone())
    assert totals[0] == totals[1]


def test_seed_shows_not_used_today_antigravity_qoder_credits_and_quota_note(seeded_demo) -> None:
    database, _ = seeded_demo
    with connect(database) as connection:
        qoder = connection.execute(
            "SELECT COUNT(*), SUM(input_tokens + output_tokens), SUM(cost_usd) "
            "FROM usage_events WHERE tool_key='qoder'"
        ).fetchone()
        antigravity_today = connection.execute(
            "SELECT COUNT(*) FROM usage_events WHERE tool_key='antigravity' "
            "AND occurred_at >= '2026-10-22'"
        ).fetchone()[0]
        antigravity_week = connection.execute(
            "SELECT COUNT(*) FROM usage_events WHERE tool_key='antigravity'"
        ).fetchone()[0]
        quota = connection.execute(
            "SELECT unit, label FROM quotas WHERE provider_key='antigravity'"
        ).fetchall()
    assert qoder[0] == 48 and qoder[1] == 0 and qoder[2] > 0
    assert antigravity_week == 36 and antigravity_today == 0
    assert len(quota) == 4 and all(unit == "unavailable" for unit, _label in quota)
    assert all("Update the Antigravity CLI (agy) to see quota here." in label
               for _unit, label in quota)


def test_desktop_demo_fixtures_carry_the_same_states() -> None:
    from spend_app.native_desktop import DemoClient, demo_hud

    today_keys = {t["key"] for t in DemoClient().snapshot("today", "all")["tools"]}
    week_keys = {t["key"] for t in DemoClient().snapshot("week", "all")["tools"]}
    assert {"antigravity", "qoder", "openrouter"} <= week_keys
    assert not ({"antigravity", "qoder", "openrouter"} & today_keys)
    antigravity = next(
        card for card in demo_hud()["capacity"] if card["providerKey"] == "antigravity"
    )
    assert len(antigravity["rows"]) == 4
    assert {row["limitKey"]: row["pct"] for row in antigravity["rows"]} == {
        "gemini-weekly": 23.0, "gemini-5h": 1.0, "3p-weekly": 0.0, "3p-5h": 0.0,
    }
    assert all("RuntimeError" not in row["label"] for row in antigravity["rows"])


def test_the_demo_hud_shows_meters_repos_and_a_week_worth_more_than_its_plans(seeded_demo) -> None:
    database, _ = seeded_demo
    client = local_client(create_app(_settings(database), enable_scheduler=False, now=NOW), database)
    hud = client.get("/api/spend/hud", params={"machine": "all"}).json()
    meters = {(card["providerKey"], row["limitKey"]): row["pct"] for card in hud["capacity"] for row in card["rows"]}
    assert meters[("claude-code", "weekly")] == 61.0 and meters[("codex", "weekly")] == 38.0
    usage = client.get("/api/spend/hud/usage", params={"machine": "all"}).json()
    assert usage["repos"]["rows"] and usage["navigation"]["todayUsd"] > 0
    week = client.get("/api/spend/share/week", params={"machine": "all"}).json()
    assert week["usd"] > week["planUsd"] > 0
    assert week["tools"][0]["name"] == "Claude Code"
    setup = client.get("/api/setup/state").json()["setup"]
    assert setup["completed"] and setup["computerName"] == "Studio PC"


def test_demo_mode_reads_and_moves_nothing_on_this_computer(seeded_demo, monkeypatch) -> None:
    from spend_app import quotas

    monkeypatch.setenv("BURNRATE_DEMO", "1")
    monkeypatch.setattr(quotas, "poll_quotas", lambda **_: (_ for _ in ()).throw(AssertionError("polled")))
    database, _ = seeded_demo
    client = local_client(create_app(_settings(database), enable_scheduler=False, now=NOW), database)
    assert client.post("/api/hud/native", json={"action": "resize"}).json() == {"ok": False, "reason": "demo"}
    assert client.post("/api/spend/quotas/refresh").json()["providersPolled"] == 0
