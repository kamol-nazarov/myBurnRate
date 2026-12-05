"""Quota grouping, PAYG, and live-activity end-to-end API contract."""

from __future__ import annotations

import pytest

from tests_spend.test_build_prompt_harness import client_for, complete_world


@pytest.fixture(scope="module")
def summary_payload(tmp_path_factory) -> dict:
    database, _pricing = complete_world(tmp_path_factory.mktemp("bp_quota_activity"))
    with client_for(database) as client:
        response = client.get("/api/spend/summary", params={"window": "1d"})
        assert response.status_code == 200
        return response.json()


def test_capacity_inventory_ordering_payg_and_activity_states(summary_payload: dict) -> None:
    cards = summary_payload["capacity"]
    by_key = {card["providerKey"]: card for card in cards}
    for provider in ("claude-code", "grok", "codex", "opencode", "openrouter"):
        assert provider in by_key, provider
    assert "cursor" not in by_key
    assert by_key["claude-code"]["plan"] == "Claude Max"
    assert by_key["grok"]["plan"] == "SuperGrok Heavy"
    assert by_key["codex"]["plan"] == "ChatGPT Pro"
    assert by_key["opencode"]["plan"] == "Max"
    assert by_key["openrouter"]["plan"] in {"Pay as you go", "Pay-as-you-go", "pay as you go"}

    claude_keys = {row["limitKey"] for row in by_key["claude-code"]["rows"]}
    assert any(key in claude_keys for key in ("5h", "session", "five_hour"))
    assert "weekly" in claude_keys
    zai_labels = " ".join(row["label"] for row in by_key["opencode"]["rows"]).lower()
    assert ("5-hour" in zai_labels or "5h" in zai_labels) and "weekly" in zai_labels

    # Providers sort by peak descending with OpenRouter PAYG pinned last.
    assert cards[-1]["providerKey"] == "openrouter" and cards[-1]["isPayg"] is True
    assert by_key["openrouter"]["rows"][0]["resetsAt"] is None
    peaks = [card["peakPct"] for card in cards if not card["isPayg"] and card["peakPct"] is not None]
    assert peaks == sorted(peaks, reverse=True)
    for provider_key, primary_limit in (("claude-code", "5h"), ("opencode", "5h")):
        assert by_key[provider_key]["rows"][0]["limitKey"] == primary_limit
        assert by_key[provider_key]["rows"][0]["isPrimary"] is True

    states = {row["id"]: row["state"] for row in summary_payload["activity"]}
    assert states["run-live"].upper() in {"LIVE", "RUNNING"}
    assert states["run-idle"].upper().replace("_", " ") in {"NO DATA", "NODATA"}
