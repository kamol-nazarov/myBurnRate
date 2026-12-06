"""Null vs zero and ≈ placement from the original prompt."""

from __future__ import annotations

import pytest

from tests_spend.test_build_prompt_harness import client_for, complete_world, gap_world


@pytest.fixture(scope="module")
def world_clients(tmp_path_factory):
    complete_db, _ = complete_world(tmp_path_factory.mktemp("bp_nza_complete"))
    gap_db, _ = gap_world(tmp_path_factory.mktemp("bp_nza_gap"))
    with client_for(complete_db) as complete_client, client_for(gap_db) as gap_client:
        yield complete_client, gap_client


def test_unpriced_model_is_none_never_zero_or_guessed(world_clients) -> None:
    _complete, gap = world_clients
    body = gap.get("/api/spend/summary", params={"window": "1d"}).json()
    unlisted = next(model for model in body["models"] if model["key"] == "opencode:unlisted-model")
    assert unlisted["tokens"] == 1_050
    assert unlisted["value"] is None
    assert unlisted["value"] != 0
    assert unlisted["valueMarker"] is None
    assert body["totals"]["trackedValue"] is None
    health = gap.get("/api/spend/health").json()
    assert "opencode:unlisted-model" in health["pricingGaps"]


def test_unavailable_quota_and_payg_openrouter_never_report_fake_zero(world_clients) -> None:
    complete, _gap = world_clients
    body = complete.get("/api/spend/summary", params={"window": "1d"}).json()
    assert not any(card["providerKey"] == "cursor" for card in body["capacity"])
    openrouter = next(card for card in body["capacity"] if card["providerKey"] == "openrouter")
    assert openrouter["isPayg"] is True
    assert openrouter["peakPct"] is None
    assert openrouter["peakPct"] != 0
    assert openrouter["monthToDateUsd"] is not None
    row = openrouter["rows"][0]
    assert row["pct"] is None and row["pct"] != 0
    assert row["allowance"] is None


def test_approx_marker_tracks_exact_vs_derived_models_in_live_summary(world_clients) -> None:
    complete, _gap = world_clients
    body = complete.get("/api/spend/summary", params={"window": "1d"}).json()
    by_model = {model["key"]: model for model in body["models"]}
    assert by_model["gpt-5.6-sol"]["isExact"] is True
    assert by_model["gpt-5.6-sol"]["valueMarker"] is None
    assert by_model["cursor:grok-4.6"]["isExact"] is False
    assert by_model["cursor:grok-4.6"]["value"] is not None
    assert by_model["cursor:grok-4.6"]["valueMarker"] == "≈"


def test_factual_zero_quota_stays_zero_and_is_distinct_from_unavailable(world_clients) -> None:
    complete, _gap = world_clients
    body = complete.get("/api/spend/summary", params={"window": "1d"}).json()
    zai = next(card for card in body["capacity"] if card["providerKey"] == "opencode")
    five = next(row for row in zai["rows"] if row["limitKey"] in {"5h", "five_hour"} or "5-hour" in row["label"])
    assert five["pct"] == 0 or five["pct"] == 0.0
    assert five["used"] == 0 or five["used"] == 0.0
    assert five["allowance"] == 30000
    openrouter = next(card for card in body["capacity"] if card["providerKey"] == "openrouter")
    other = openrouter["rows"][0]
    assert other["pct"] is None
    assert five["pct"] != other["pct"]
