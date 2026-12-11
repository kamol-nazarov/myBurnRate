"""L1: the standalone HUD capacity must not offer Antigravity placeholder
windows when its quota cannot be read, and must carry the real agy windows
with the card's own numbers when it can.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from spend_app.api import create_app
from spend_app.config import Settings
from spend_app.db import (
    UsageEvent,
    connect,
    initialize,
    upsert_quota,
    upsert_usage_event,
)
from spend_app.hud_data import (
    apply_antigravity_hud_quota,
    live_snapshot,
    recorded_usage,
)
from spend_app.pricing import PricingEngine
from spend_app.wealthfront.providers import merge_provider_entries
from tests_spend.local_client_fixture import local_client

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 11, 16, tzinfo=UTC)
UPDATE_NOTE = "Update the Antigravity CLI (agy) to see quota here."
TRANSIENT_NOTE = "Antigravity quota is temporarily unavailable."
AGY_ROWS = (
    ("gemini-weekly", "Antigravity Gemini models · Weekly remaining", 30.0, NOW + timedelta(days=4)),
    ("gemini-5h", "Antigravity Gemini models · Five-hour remaining", 5.0, NOW + timedelta(hours=3)),
    ("3p-weekly", "Antigravity Claude/GPT models · Weekly remaining", 0.0, NOW + timedelta(days=5)),
    ("3p-5h", "Antigravity Claude/GPT models · Five-hour remaining", 0.0, NOW + timedelta(hours=4)),
)


def _event(connection, tool_key, model_key):
    upsert_usage_event(connection, UsageEvent(
        source="test", tool_key=tool_key, model_key=model_key,
        occurred_at=(NOW - timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
        session_id="s", project=None, input_tokens=1000, cached_input_tokens=0,
        cache_write_tokens=0, cache_write_1h_tokens=0, output_tokens=100,
        reasoning_tokens=None, cost_usd=None, computed_cost_usd=0,
        raw_id=f"{tool_key}-ev", ingested_at=NOW.isoformat().replace("+00:00", "Z")))


def _settings(tmp_path, antigravity: str, grok: str = "available"):
    settings = Settings(database_path=tmp_path / "hud.db", pricing_path=ROOT / "pricing",
                        anthropic_admin_key=None, openai_admin_key=None, timezone="UTC",
                        cache_hit_threshold=0.75, over_routing_token_ceiling=40000)
    initialize(settings.database_path)
    with connect(settings.database_path) as connection:
        # Recent usage puts both providers "in use", so their cards appear.
        _event(connection, "antigravity", "antigravity:gemini-3-pro")
        _event(connection, "grok", "grok-build")
        if antigravity == "unavailable":
            for limit_key, label, _pct, _reset in AGY_ROWS:
                upsert_quota(connection, provider_key="antigravity", limit_key=limit_key,
                             label=f"{label} — {UPDATE_NOTE}", unit="unavailable", pct=None,
                             used=None, allowance=None, is_payg=False, resets_at=None,
                             source="antigravity_local_rpc", polled_at=NOW.isoformat())
        elif antigravity == "available":
            for limit_key, label, pct, reset in AGY_ROWS:
                upsert_quota(connection, provider_key="antigravity", limit_key=limit_key,
                             label=label, unit="pct", pct=pct, used=None, allowance=None,
                             is_payg=False, resets_at=reset.isoformat(),
                             source="antigravity_local_rpc", polled_at=NOW.isoformat())
        elif antigravity == "mixed":
            limit_key, label, pct, reset = AGY_ROWS[0]
            upsert_quota(connection, provider_key="antigravity", limit_key=limit_key,
                         label=label, unit="pct", pct=pct, used=None, allowance=None,
                         is_payg=False, resets_at=reset.isoformat(),
                         source="antigravity_local_rpc", polled_at=NOW.isoformat())
            for limit_key, label, _pct, _reset in AGY_ROWS[1:]:
                upsert_quota(connection, provider_key="antigravity", limit_key=limit_key,
                             label=f"{label} — {UPDATE_NOTE}", unit="unavailable", pct=None,
                             used=None, allowance=None, is_payg=False, resets_at=None,
                             source="antigravity_local_rpc", polled_at=NOW.isoformat())
        # antigravity "none": no quota rows at all (filler-window path).
        if grok == "unavailable":
            upsert_quota(connection, provider_key="grok", limit_key="weekly",
                         label="Grok Build weekly — Grok Build provider quota is unavailable.",
                         unit="unavailable", pct=None, used=None, allowance=None,
                         is_payg=False, resets_at=None, source="grok_local",
                         polled_at=NOW.isoformat())
        else:
            upsert_quota(connection, provider_key="grok", limit_key="weekly",
                         label="Grok Build weekly", unit="pct", pct=12.0, used=None,
                         allowance=None, is_payg=False,
                         resets_at=(NOW + timedelta(days=4)).isoformat(),
                         source="grok_local", polled_at=NOW.isoformat())
    return settings


def _card(capacity, key):
    return next(card for card in capacity if card["providerKey"] == key)


def _merged(settings, capacity):
    pricing = PricingEngine.load(settings.pricing_path)
    usage = recorded_usage(settings, pricing, now=NOW)
    return merge_provider_entries(
        {"tools": []}, hud={"capacity": capacity}, hud_usage=usage,
        today_report={"tools": []}, week_report={"tools": []}, now=NOW)


def test_hud_unavailable_antigravity_has_no_windows_only_the_note(tmp_path):
    settings = _settings(tmp_path, "unavailable")
    capacity = live_snapshot(settings, now=NOW)["capacity"]
    card = _card(capacity, "antigravity")
    assert card["rows"] == []
    assert card["quotaNote"] == UPDATE_NOTE
    # Nothing anywhere in the HUD payload carries placeholder semantics
    # for Antigravity: no rows, and no window-token lanes.
    pricing = PricingEngine.load(settings.pricing_path)
    assert "antigravity" not in recorded_usage(settings, pricing, now=NOW)["windowTokens"]
    # The card keeps the exact behaviour it had before the HUD fix.
    merged = _merged(settings, capacity)
    antigravity = next(p for p in merged if p["key"] == "antigravity")
    assert antigravity["quotaNote"] == UPDATE_NOTE
    assert antigravity["windows"] == []


def test_hud_antigravity_without_any_quota_snapshot_hides_filler_windows(tmp_path):
    settings = _settings(tmp_path, "none")
    capacity = live_snapshot(settings, now=NOW)["capacity"]
    card = _card(capacity, "antigravity")
    assert card["rows"] == []
    assert card["quotaNote"] == TRANSIENT_NOTE
    merged = _merged(settings, capacity)
    antigravity = next(p for p in merged if p["key"] == "antigravity")
    assert antigravity["quotaNote"] == TRANSIENT_NOTE
    assert antigravity["windows"] == []


def test_hud_available_antigravity_matches_card_numbers(tmp_path):
    settings = _settings(tmp_path, "available")
    capacity = live_snapshot(settings, now=NOW)["capacity"]
    card = _card(capacity, "antigravity")
    assert "quotaNote" not in card
    hud_rows = {row["limitKey"]: row for row in card["rows"]}
    assert set(hud_rows) == {limit_key for limit_key, *_ in AGY_ROWS}

    merged = _merged(settings, capacity)
    antigravity = next(p for p in merged if p["key"] == "antigravity")
    assert "quotaNote" not in antigravity
    for window in antigravity["windows"]:
        row = hud_rows[window["limitKey"]]
        assert window["remainingPct"] == 100.0 - row["pct"]
        assert window["resetsAt"] == row["resetsAt"]
    pricing = PricingEngine.load(settings.pricing_path)
    tokens = recorded_usage(settings, pricing, now=NOW)["windowTokens"]["antigravity"]
    assert set(tokens) == set(hud_rows)


def test_hud_mixed_antigravity_keeps_every_row(tmp_path):
    # One measured pool keeps the card's mixed shape on every surface:
    # the measured window plus the unavailable ones, unchanged.
    settings = _settings(tmp_path, "mixed")
    capacity = live_snapshot(settings, now=NOW)["capacity"]
    card = _card(capacity, "antigravity")
    assert "quotaNote" not in card
    assert {row["limitKey"] for row in card["rows"]} == {k for k, *_ in AGY_ROWS}
    merged = _merged(settings, capacity)
    antigravity = next(p for p in merged if p["key"] == "antigravity")
    assert "quotaNote" not in antigravity
    assert len(antigravity["windows"]) == 4


def test_hud_other_providers_unchanged_when_antigravity_unavailable(tmp_path):
    settings = _settings(tmp_path, "unavailable", grok="unavailable")
    capacity = live_snapshot(settings, now=NOW)["capacity"]
    grok = _card(capacity, "grok")
    assert len(grok["rows"]) == 1
    assert grok["rows"][0]["unit"] == "unavailable"
    assert grok["rows"][0]["pct"] is None
    assert "quotaNote" not in grok


def test_apply_antigravity_hud_quota_is_idempotent():
    capacity = [{
        "providerKey": "antigravity",
        "rows": [
            {"limitKey": "gemini-weekly",
             "label": f"Antigravity Gemini models · Weekly remaining — {UPDATE_NOTE}",
             "pct": None, "unit": "unavailable", "used": None},
        ],
    }]
    once = apply_antigravity_hud_quota(capacity)
    twice = apply_antigravity_hud_quota(once)
    assert once == twice
    assert once[0]["rows"] == []
    assert once[0]["quotaNote"] == UPDATE_NOTE
    # The input card objects are not rewritten in place.
    assert capacity[0]["rows"]


def test_hub_hud_payload_is_sanitized_for_older_hubs(tmp_path, monkeypatch):
    settings = _settings(tmp_path, "unavailable")

    def fake_fetch(_settings, path, _params=None, **_kwargs):
        if path != "/api/spend/hud":
            return None
        # The shape an older hub sends: unavailable rows, no quotaNote.
        return {
            "status": "live",
            "capacity": [
                {"providerKey": "antigravity", "providerName": "Antigravity",
                 "plan": "Google AI", "isPayg": False, "rows": [
                     {"limitKey": limit_key, "label": f"{label} — {UPDATE_NOTE}",
                      "pct": None, "unit": "unavailable", "used": None,
                      "allowance": None, "resetsAt": None}
                     for limit_key, label, _pct, _reset in AGY_ROWS]},
                {"providerKey": "grok", "providerName": "Grok Build", "rows": [
                    {"limitKey": "weekly", "label": "Grok Build weekly", "pct": 12.0,
                     "unit": "pct", "used": None, "allowance": None,
                     "resetsAt": (NOW + timedelta(days=4)).isoformat()}]},
            ],
        }

    monkeypatch.setattr("spend_app.sync.fetch_from_configured_hub", fake_fetch)
    app = create_app(settings, enable_scheduler=False, now=NOW)
    with local_client(app, settings.database_path) as client:
        payload = client.get("/api/spend/hud").json()
    antigravity = _card(payload["capacity"], "antigravity")
    assert antigravity["rows"] == []
    assert antigravity["quotaNote"] == UPDATE_NOTE
    grok = _card(payload["capacity"], "grok")
    assert grok["rows"][0]["pct"] == 12.0
    assert "quotaNote" not in grok
