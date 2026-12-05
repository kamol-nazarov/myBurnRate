"""Tests for Wave 2C: 8-harness onboarding, inline plan confirmation, pricing refresh API, and actionable recovery UI."""

from __future__ import annotations

import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from spend_app import native_onboarding
from spend_app.api import create_app
from spend_app.config import Settings
from spend_app.db import (
    UnpricedUsageEvent,
    connect,
    initialize,
    record_pricing_gap,
    upsert_unpriced_event,
)
from spend_app.sync import STREAM_BROKER
from spend_app.ui.build import check_wealthfront_ui
from spend_app.wealthfront.providers import merge_provider_entries
from tests_spend.local_client_fixture import local_client

ROOT = Path(__file__).resolve().parents[1]
UI_HTML = ROOT / "spend_app" / "wealthfront_ui.html"


# ---------------------------------------------------------------------------
# 1. Existence-only 8-harness onboarding probe & payload
# ---------------------------------------------------------------------------


def test_probe_tools_covers_all_eight_harnesses_strictly_existence_only(
    tmp_path: Path, monkeypatch
) -> None:
    def forbidden(*_args, **_kwargs):
        raise AssertionError("probe_tools must never open, read, or list files")

    monkeypatch.setattr("builtins.open", forbidden)
    monkeypatch.setattr(Path, "read_text", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    monkeypatch.setattr(Path, "iterdir", forbidden)

    assert len(native_onboarding.HEADLINE_TOOLS) == 3
    assert len(native_onboarding.LOCAL_TOOLS) == 8

    # Empty home + empty PATH -> all 8 False
    empty = native_onboarding.probe_tools(
        which=lambda _name: None, env={}, home=tmp_path
    )
    assert empty == {
        "claude_local": False,
        "codex_local": False,
        "opencode_local": False,
        "zcode_local": False,
        "grok_local": False,
        "traycer_local": False,
        "muse_local": False,
        "antigravity_local": False,
    }

    # Create folders via env overrides and default locations
    claude_dir = tmp_path / "custom-claude"
    codex_dir = tmp_path / "custom-codex"
    xdg_dir = tmp_path / "xdg-data"
    grok_dir = tmp_path / "custom-grok"
    for folder in (
        claude_dir,
        codex_dir,
        xdg_dir / "opencode",
        tmp_path / ".zcode",
        grok_dir,
        tmp_path / ".traycer",
        xdg_dir / "muse",
        tmp_path / "BURNRATE-imports" / "antigravity",
    ):
        folder.mkdir(parents=True)

    found = native_onboarding.probe_tools(
        which=lambda _name: None,
        env={
            "CLAUDE_CONFIG_DIR": str(claude_dir),
            "CODEX_HOME": str(codex_dir),
            "XDG_DATA_HOME": str(xdg_dir),
            "GROK_HOME": str(grok_dir),
        },
        home=tmp_path,
    )
    assert all(found.values()), found

    # Verify alternate Antigravity AppData folder works existence-only too
    alt_home = tmp_path / "alt-home"
    (alt_home / "AppData" / "Roaming" / "Antigravity").mkdir(parents=True)
    alt_found = native_onboarding.probe_tools(
        which=lambda name: "/usr/bin/zcode" if name == "zcode" else None,
        env={},
        home=alt_home,
    )
    assert alt_found["antigravity_local"] is True
    assert alt_found["zcode_local"] is True
    assert alt_found["claude_local"] is False


def test_build_onboarding_data_emits_rich_fields_and_detected_profiles(
    tmp_path: Path,
) -> None:
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".zcode").mkdir()
    (tmp_path / "BURNRATE-imports" / "antigravity").mkdir(parents=True)

    class _Client:
        def request(self, path: str):
            if path == "/api/connections":
                return {
                    "connections": [
                        {
                            "source": "claude_local",
                            "name": "Claude Code",
                            "kind": "local",
                            "state": "receiving_usage",
                            "location": "~/.claude",
                            "revision": 7,
                            "profiles": [
                                {"key": "default", "state": "receiving", "revision": 7}
                            ],
                            "detected": [
                                {
                                    "candidateId": "cand-work",
                                    "folder": "~/.claude-work",
                                    "plan": "Claude Max 20x",
                                    "sameAccountAs": None,
                                }
                            ],
                        },
                        {
                            "source": "codex_local",
                            "name": "Codex",
                            "kind": "local",
                            "state": "not_connected",
                            "location": "~/.codex",
                            "revision": 2,
                        },
                        {
                            "source": "zcode_local",
                            "name": "ZCode",
                            "kind": "local",
                            "state": "not_connected",
                            "location": "~/.zcode",
                            "revision": 1,
                        },
                    ]
                }
            if path == "/api/setup/state":
                return {"setup": {"spokeConfig": {"enabled": False}}}
            return {}

    payload = native_onboarding.build_onboarding_data(
        _Client(), which=lambda _name: None, env={}, home=tmp_path
    )
    assert payload["ok"] is True
    assert len(payload["tools"]) == 8
    by_src = {t["source"]: t for t in payload["tools"]}

    required_keys = {
        "source",
        "name",
        "brand",
        "headline",
        "manualOnly",
        "detected",
        "active",
        "canConnect",
        "location",
        "revision",
        "detail",
        "detectedProfiles",
    }
    for tool in payload["tools"]:
        assert required_keys <= set(tool.keys())

    # Headline flags
    assert by_src["claude_local"]["headline"] is True
    assert by_src["codex_local"]["headline"] is True
    assert by_src["opencode_local"]["headline"] is True
    assert by_src["zcode_local"]["headline"] is False
    assert by_src["antigravity_local"]["headline"] is False

    # Active tool cannot quick-connect; preserves revision and detectedProfiles
    assert by_src["claude_local"]["active"] is True
    assert by_src["claude_local"]["canConnect"] is False
    assert by_src["claude_local"]["revision"] == 7
    assert by_src["claude_local"]["detectedProfiles"] == [
        {
            "candidateId": "cand-work",
            "folder": "~/.claude-work",
            "plan": "Claude Max 20x",
            "sameAccountAs": None,
        }
    ]

    # Detected non-active non-manual tools canConnect
    assert by_src["codex_local"]["canConnect"] is True
    assert by_src["codex_local"]["location"] == "~/.codex"
    assert by_src["codex_local"]["revision"] == 2
    assert by_src["zcode_local"]["canConnect"] is True
    assert by_src["zcode_local"]["location"] == "~/.zcode"

    # Manual-only Antigravity detected -> manualOnly=True, canConnect=False
    assert by_src["antigravity_local"]["detected"] is True
    assert by_src["antigravity_local"]["manualOnly"] is True
    assert by_src["antigravity_local"]["canConnect"] is False

    # Undetected tool -> canConnect=False
    assert by_src["muse_local"]["detected"] is False
    assert by_src["muse_local"]["canConnect"] is False


def test_build_setup_scan_data_forwards_plans_active_and_suggestions() -> None:
    expected_plans = {
        "active": [
            {
                "tool_key": "claude-code",
                "name": "Claude Max 20x",
                "amount_usd": 200.0,
                "cadence": "monthly",
            }
        ],
        "suggestions": [
            {
                "lane": "codex",
                "tool_key": "codex",
                "name": "ChatGPT Plus",
                "amount_usd": 20.0,
                "cadence": "monthly",
                "basis": "Detected from Codex session meter",
            }
        ],
    }

    class _Client:
        def request(self, path: str):
            if path == "/api/setup/check":
                return {
                    "lanes": [],
                    "usageOnly": [],
                    "notFound": [],
                    "consent": [],
                    "plans": expected_plans,
                    "checkedAt": "2026-12-05T00:00:00Z",
                }
            return {}

    result = native_onboarding.build_setup_scan_data(_Client(), demo=False)
    assert result["ok"] is True
    assert result["plans"] == expected_plans

    # Demo payload also exposes structured plans
    demo = native_onboarding.demo_setup_scan_data()
    assert demo["plans"] == {"active": [], "suggestions": []}


# ---------------------------------------------------------------------------
# 2. POST /api/spend/pricing/refresh
# ---------------------------------------------------------------------------


def _make_pricing_settings(database: Path, pricing_dir: Path) -> Settings:
    return Settings(
        database_path=database,
        pricing_path=pricing_dir,
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40000,
    )


def test_pricing_refresh_enforces_auth_and_csrf_and_reprices_atomically(
    tmp_path: Path, monkeypatch
) -> None:
    pricing_dir = tmp_path / "pricing"
    shutil.copytree(ROOT / "pricing", pricing_dir)
    database = tmp_path / "spend.db"
    initialize(database)

    fixed_now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
    occurred = (fixed_now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    ingested = fixed_now.isoformat().replace("+00:00", "Z")

    # Seed three unpriced rows:
    # 1. newly-covered-model (telemetry_complete=1) -> will be repriced after YAML added
    # 2. truly-unknown-model (telemetry_complete=1) -> stays in unpriced_usage_events
    # 3. newly-covered-model (telemetry_complete=0) -> incomplete telemetry stays unpriced
    with connect(database) as conn:
        for raw_id, model_key, complete in (
            ("evt-will-price", "synthetic-model-9", True),
            ("evt-still-unknown", "truly-unknown-model-v99", True),
            ("evt-incomplete", "synthetic-model-9", False),
        ):
            upsert_unpriced_event(
                conn,
                UnpricedUsageEvent(
                    source="codex_local",
                    tool_key="codex",
                    model_key=model_key,
                    occurred_at=occurred,
                    session_id="sess-1",
                    project="proj-alpha",
                    input_tokens=1_000_000,
                    cached_input_tokens=0,
                    cache_write_tokens=0,
                    cache_write_1h_tokens=0,
                    output_tokens=500_000,
                    reasoning_tokens=None,
                    unclassified_tokens=0 if complete else 10,
                    telemetry_complete=complete,
                    cost_usd=None,
                    raw_id=raw_id,
                    ingested_at=ingested,
                ),
            )
            record_pricing_gap(
                conn,
                model_key=model_key,
                source="codex_local",
                occurred_at=occurred,
                raw_id=raw_id,
            )

    app = create_app(
        _make_pricing_settings(database, pricing_dir),
        enable_scheduler=False,
        now=fixed_now,
    )
    anon = TestClient(app)
    authed = local_client(app, database)

    # 1. Auth enforced
    res_unauth = anon.post(
        "/api/spend/pricing/refresh",
        headers={"X-BURNRATE-Request": "1"},
    )
    assert res_unauth.status_code == 401

    # 2. CSRF header enforced even when authenticated
    res_no_csrf = authed.post("/api/spend/pricing/refresh")
    assert res_no_csrf.status_code == 403

    # Prime summary cache BEFORE adding the new rate card
    before_summary = authed.get("/api/spend/summary?window=1d").json()
    assert before_summary["totals"]["trackedValue"] is None

    # Add a new rate card YAML covering synthetic-model-9 with an upcoming effective_to
    expires_iso = (fixed_now + timedelta(days=20)).isoformat().replace("+00:00", "Z")
    (pricing_dir / "zzz_synthetic.yaml").write_text(
        "\n".join(
            [
                "provider: openai",
                "exactness: exact",
                "prices:",
                "  - model_key: synthetic-model-9",
                "    input_per_mtok: 2.00",
                "    cached_input_per_mtok: 0.50",
                "    cache_write_per_mtok: 2.00",
                "    output_per_mtok: 8.00",
                "    effective_from: 2026-01-01T00:00:00Z",
                f"    effective_to: {expires_iso}",
                "    source_url: https://developers.openai.com/api/docs/pricing",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Spy on STREAM_BROKER.publish to confirm pricing_refresh publication
    published: list[dict] = []
    real_publish = STREAM_BROKER.publish

    def _spy_publish(payload: dict) -> None:
        published.append(dict(payload))
        real_publish(payload)

    monkeypatch.setattr(STREAM_BROKER, "publish", _spy_publish)
    res = authed.post(
        "/api/spend/pricing/refresh",
        headers={"X-BURNRATE-Request": "1"},
    )

    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["repriced"] == 1
    assert body["remainingUnpriced"] == 1
    assert "truly-unknown-model-v99" in body["remainingUnpricedModels"]
    assert "synthetic-model-9" not in body["remainingUnpricedModels"]
    assert any(
        item.get("modelKey") == "synthetic-model-9" for item in body["expiringSoon"]
    )

    assert any(item.get("type") == "pricing_refresh" for item in published)

    # Verify DB state atomicity:
    # evt-will-price moved to usage_events with exact computed cost ($2 + $4 = $6)
    with connect(database) as conn:
        priced_rows = conn.execute(
            "SELECT raw_id, model_key, computed_cost_usd, session_id, project FROM usage_events"
        ).fetchall()
        unpriced_rows = conn.execute(
            "SELECT raw_id, model_key, telemetry_complete FROM unpriced_usage_events ORDER BY raw_id"
        ).fetchall()

    assert len(priced_rows) == 1
    assert priced_rows[0]["raw_id"] == "evt-will-price"
    assert priced_rows[0]["model_key"] == "synthetic-model-9"
    assert abs(float(priced_rows[0]["computed_cost_usd"]) - 6.0) < 1e-6
    assert priced_rows[0]["session_id"] == "sess-1"
    assert priced_rows[0]["project"] == "proj-alpha"

    assert [r["raw_id"] for r in unpriced_rows] == [
        "evt-incomplete",
        "evt-still-unknown",
    ]

    # Verify cache invalidation & in-place pricing update: summary immediately shows $6.00 knownValue
    after_summary = authed.get("/api/spend/summary?window=1d").json()
    assert after_summary["totals"]["knownValue"] is not None
    assert abs(float(after_summary["totals"]["knownValue"]) - 6.0) < 1e-4


# ---------------------------------------------------------------------------
# 3. merge_provider_entries() authError & sourceKey
# ---------------------------------------------------------------------------


def test_merge_provider_entries_sets_auth_error_and_source_key() -> None:
    report = {
        "tools": [
            {
                "key": "api:openai_admin",
                "name": "OpenAI organization API",
                "tokens": 500,
                "valueUsd": 1.25,
                "organization": True,
                "models": [],
            },
            {
                "key": "api:anthropic_admin",
                "name": "Anthropic organization API",
                "tokens": 200,
                "valueUsd": 0.50,
                "organization": True,
                "models": [],
            },
        ]
    }
    hud = {
        "capacity": [
            {
                "providerKey": "openrouter",
                "title": "OpenRouter",
                "isPayg": True,
                "rows": [
                    {
                        "limitKey": "balance",
                        "label": "Balance — OpenRouter rejected the key.",
                        "unit": "usd",
                        "unavailable": True,
                    }
                ],
            },
            {
                "providerKey": "deepseek",
                "title": "DeepSeek",
                "isPayg": True,
                "rows": [
                    {
                        "limitKey": "balance",
                        "label": "Balance — Timed out waiting for server",
                        "unit": "usd",
                        "unavailable": True,
                    }
                ],
            },
            {
                "providerKey": "claude-code",
                "title": "Claude Code",
                "plan": "Claude Max",
                "rows": [
                    {
                        "limitKey": "5h",
                        "label": "5-hour",
                        "unit": "pct",
                        "pct": 25.0,
                        "unavailable": False,
                    }
                ],
            },
        ]
    }
    connections = [
        {
            "source": "openrouter",
            "kind": "api",
            "state": "needs_attention",
            "detail": "OpenRouter rejected the key.",
            "profiles": [{"key": "default", "state": "needs_attention", "name": "Default"}],
        },
        {
            "source": "deepseek",
            "kind": "api",
            "state": "needs_attention",
            "detail": "Network request timed out.",
            "profiles": [{"key": "default", "state": "needs_attention", "name": "Default"}],
        },
        {
            "source": "openai_admin",
            "kind": "api",
            "state": "needs_attention",
            "detail": "HTTP 401 authentication failed.",
            "profiles": [{"key": "default", "state": "needs_attention", "name": "Default"}],
        },
        {
            "source": "anthropic_admin",
            "kind": "api",
            "state": "receiving_usage",
            "detail": "OK",
            "profiles": [{"key": "default", "state": "receiving", "name": "Default"}],
        },
    ]

    merged = merge_provider_entries(
        report,
        hud=hud,
        connections=connections,
        now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC),
    )
    by_key = {p["key"]: p for p in merged}

    # OpenRouter: rejected key -> authError=True, sourceKey="openrouter"
    assert by_key["openrouter"]["authError"] is True
    assert by_key["openrouter"]["sourceKey"] == "openrouter"

    # DeepSeek: timeout (non-auth) -> authError=False, sourceKey="deepseek"
    assert by_key["deepseek"]["authError"] is False
    assert by_key["deepseek"]["sourceKey"] == "deepseek"

    # OpenAI Admin org feed: 401 auth failed -> authError=True, sourceKey="openai_admin"
    assert by_key["api:openai_admin"]["authError"] is True
    assert by_key["api:openai_admin"]["sourceKey"] == "openai_admin"

    # Anthropic Admin org feed: healthy -> authError=False, sourceKey="anthropic_admin"
    assert by_key["api:anthropic_admin"]["authError"] is False
    assert by_key["api:anthropic_admin"]["sourceKey"] == "anthropic_admin"

    # Claude Code (local source) -> authError=False, sourceKey=None (API sources only)
    assert by_key["claude-code"]["authError"] is False
    assert by_key["claude-code"]["sourceKey"] is None

    # Balance window rejection without connections still sets authError + sourceKey
    no_conn_merged = merge_provider_entries(
        {"tools": []},
        hud={
            "capacity": [
                {
                    "providerKey": "deepseek",
                    "title": "DeepSeek",
                    "isPayg": True,
                    "rows": [
                        {
                            "limitKey": "balance",
                            "label": "Balance — HTTP 403 Forbidden",
                            "unit": "usd",
                            "unavailable": True,
                        }
                    ],
                }
            ]
        },
        connections=None,
        now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC),
    )
    assert no_conn_merged[0]["authError"] is True
    assert no_conn_merged[0]["sourceKey"] == "deepseek"


def test_provider_auth_info_restricts_to_api_sources_and_catches_admin_credential_errors() -> None:
    report = {
        "tools": [
            {
                "key": "api:openai_admin",
                "name": "OpenAI organization API",
                "tokens": 100,
                "valueUsd": 0.25,
                "organization": True,
                "models": [],
            },
            {
                "key": "api:anthropic_admin",
                "name": "Anthropic organization API",
                "tokens": 100,
                "valueUsd": 0.25,
                "organization": True,
                "models": [],
            },
        ]
    }
    hud = {
        "capacity": [
            {
                "providerKey": "zcode",
                "title": "Z.AI Coding Plan",
                "rows": [
                    {
                        "limitKey": "5h",
                        "label": "5-hour — HTTP 401 rejected the key",
                        "unit": "pct",
                        "unavailable": True,
                    }
                ],
            },
            {
                "providerKey": "opencode",
                "title": "OpenCode",
                "rows": [
                    {
                        "limitKey": "5h",
                        "label": "5-hour — authentication failed (HTTP 403)",
                        "unit": "pct",
                        "unavailable": True,
                    }
                ],
            },
            {
                "providerKey": "claude-code",
                "title": "Claude Code",
                "rows": [
                    {
                        "limitKey": "5h",
                        "label": "5-hour — HTTP 401 unauthorized",
                        "unit": "pct",
                        "unavailable": True,
                    }
                ],
            },
            {
                "providerKey": "codex",
                "title": "Codex",
                "rows": [
                    {
                        "limitKey": "5h",
                        "label": "5-hour — invalid api key",
                        "unit": "pct",
                        "unavailable": True,
                    }
                ],
            },
        ]
    }
    connections = [
        {
            "source": "zcode_local",
            "kind": "local",
            "state": "needs_attention",
            "detail": "HTTP 401 rejected the key",
            "profiles": [{"key": "default", "state": "error", "name": "Default"}],
        },
        {
            "source": "opencode_local",
            "kind": "opencode",
            "state": "needs_attention",
            "detail": "HTTP 403 Forbidden",
            "profiles": [{"key": "default", "state": "error", "name": "Default"}],
        },
        {
            "source": "claude_local",
            "kind": "jsonl",
            "state": "needs_attention",
            "detail": "HTTP 401 Unauthorized",
            "profiles": [{"key": "default", "state": "error", "name": "Default"}],
        },
        {
            "source": "codex_local",
            "kind": "jsonl",
            "state": "needs_attention",
            "detail": "authentication failed",
            "profiles": [{"key": "default", "state": "error", "name": "Default"}],
        },
        {
            "source": "openai_admin",
            "kind": "api",
            "state": "needs_attention",
            "detail": "Connected provider rejected the credential or its read scope.",
            "profiles": [{"key": "default", "state": "needs_attention", "name": "Default"}],
        },
        {
            "source": "anthropic_admin",
            "kind": "api",
            "state": "needs_attention",
            "detail": "Anthropic rejected the credential (HTTP 403).",
            "profiles": [{"key": "default", "state": "needs_attention", "name": "Default"}],
        },
    ]
    merged = merge_provider_entries(
        report,
        hud=hud,
        connections=connections,
        now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC),
    )
    by_key = {p["key"]: p for p in merged}

    # Local folder sources NEVER trigger authError or API sourceKey
    for local_key in ("zcode", "opencode", "claude-code", "codex"):
        assert by_key[local_key]["authError"] is False, local_key
        assert by_key[local_key]["sourceKey"] is None, local_key

    # Admin API sources surface authError=True + sourceKey on credential/scope/401/403 failures
    assert by_key["api:openai_admin"]["authError"] is True
    assert by_key["api:openai_admin"]["sourceKey"] == "openai_admin"
    assert by_key["api:anthropic_admin"]["authError"] is True
    assert by_key["api:anthropic_admin"]["sourceKey"] == "anthropic_admin"


def test_native_onboarding_env_whitespace_antigravity_cross_platform_and_path_masking(
    tmp_path: Path, monkeypatch
) -> None:
    def forbidden(*_args, **_kwargs):
        raise AssertionError("probe_tools must never open, read, or list files")

    monkeypatch.setattr("builtins.open", forbidden)
    monkeypatch.setattr(Path, "read_text", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    monkeypatch.setattr(Path, "iterdir", forbidden)

    # Whitespace-only env vars fall back to default paths; leading/trailing spaces & ~ are handled
    (tmp_path / ".claude").mkdir()
    (tmp_path / "tilde-codex").mkdir()
    (tmp_path / "xdg-trimmed" / "opencode").mkdir(parents=True)
    (tmp_path / ".grok").mkdir()
    found = native_onboarding.probe_tools(
        which=lambda _name: None,
        env={
            "CLAUDE_CONFIG_DIR": "   ",
            "CODEX_HOME": "  ~/tilde-codex  ",
            "XDG_DATA_HOME": f"  {tmp_path / 'xdg-trimmed'}  ",
            "GROK_HOME": "\t\n ",
        },
        home=tmp_path,
    )
    assert found["claude_local"] is True
    assert found["codex_local"] is True
    assert found["opencode_local"] is True
    assert found["grok_local"] is True

    # Antigravity macOS and Linux default folders work strictly existence-only
    mac_home = tmp_path / "mac-home"
    (mac_home / "Library" / "Application Support" / "Antigravity").mkdir(parents=True)
    assert native_onboarding.probe_tools(which=lambda _n: None, env={}, home=mac_home)[
        "antigravity_local"
    ] is True

    linux_home = tmp_path / "linux-home"
    (linux_home / ".config" / "Antigravity").mkdir(parents=True)
    assert native_onboarding.probe_tools(which=lambda _n: None, env={}, home=linux_home)[
        "antigravity_local"
    ] is True

    # _default_location_display normalizes .. and case-insensitive Windows home paths
    win_home = Path(r"C:\Users\Alice")
    assert (
        native_onboarding._default_location_display(
            "claude", {"CLAUDE_CONFIG_DIR": r"c:\users\alice\sub\..\.claude"}, win_home
        )
        == "~/.claude"
    )
    assert (
        native_onboarding._default_location_display(
            "codex", {"CODEX_HOME": str(tmp_path / "sub" / ".." / ".codex")}, tmp_path
        )
        == "~/.codex"
    )


def test_build_onboarding_data_can_connect_guards_and_default_profile_revision(
    tmp_path: Path,
) -> None:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".traycer").mkdir()
    # Intentionally do NOT create .zcode or .grok on disk (detected via which() only)

    class _Client:
        def request(self, path: str):
            if path == "/api/connections":
                return {
                    "connections": [
                        {
                            "source": "claude_local",
                            "state": "externally_managed",
                            "location": "~/.claude",
                            "profiles": [
                                {"key": "claude-code-work", "state": "added", "revision": 99},
                                {"key": "default", "state": "externally_managed", "revision": 4},
                            ],
                        },
                        {
                            "source": "codex_local",
                            "state": "disabled",
                            "location": "~/.codex",
                            "profiles": [
                                {"key": "codex-alt", "state": "disabled", "revision": 88},
                                {"key": "default", "state": "disabled", "revision": 6},
                            ],
                        },
                        {
                            "source": "zcode_local",
                            "state": "not_connected",
                            "location": "~/.zcode",
                            "profiles": [
                                {"key": "default", "state": "not_found", "revision": 0}
                            ],
                            "detected": [],
                        },
                        {
                            "source": "grok_local",
                            "state": "not_connected",
                            "location": "~/.grok",
                            "profiles": [
                                {"key": "default", "state": "not_found", "revision": 0}
                            ],
                            "detected": [
                                {
                                    "candidateId": "cand-grok",
                                    "folder": "~/.grok-work",
                                    "plan": None,
                                    "sameAccountAs": None,
                                }
                            ],
                        },
                        {
                            "source": "traycer_local",
                            "state": "not_connected",
                            "location": "~/.traycer",
                            "profiles": [
                                {"key": "traycer-extra", "state": "not_found", "revision": 9},
                                {"key": "default", "state": "not_found", "revision": 3},
                            ],
                        },
                    ]
                }
            return {"setup": {}}

    which = {"zcode": "/usr/bin/zcode", "grok": "/usr/bin/grok"}.get
    payload = native_onboarding.build_onboarding_data(
        _Client(), which=which, env={}, home=tmp_path
    )
    by_src = {t["source"]: t for t in payload["tools"]}

    # externally_managed and disabled -> canConnect=False; _row_revision prefers default profile
    assert by_src["claude_local"]["canConnect"] is False
    assert by_src["claude_local"]["revision"] == 4
    assert by_src["codex_local"]["canConnect"] is False
    assert by_src["codex_local"]["revision"] == 6

    # which()-only with NO data folder on disk and NO candidate -> detected=True, canConnect=False, manualOnly=True
    assert by_src["zcode_local"]["detected"] is True
    assert by_src["zcode_local"]["canConnect"] is False
    assert by_src["zcode_local"]["manualOnly"] is True

    # which()-only with NO default folder + 1 non-default detected profile -> detected=True, canConnect=False, manualOnly=False
    assert by_src["grok_local"]["detected"] is True
    assert by_src["grok_local"]["canConnect"] is False
    assert by_src["grok_local"]["manualOnly"] is False
    assert len(by_src["grok_local"]["detectedProfiles"]) == 1

    # Folder on disk + non-blocked state -> canConnect=True, manualOnly=False; prefers default profile revision (3, not 9)
    assert by_src["traycer_local"]["canConnect"] is True
    assert by_src["traycer_local"]["manualOnly"] is False
    assert by_src["traycer_local"]["revision"] == 3

    # NO CLI on PATH and NO default folder, ONLY 1 non-default detected profile -> detected=True, canConnect=False, manualOnly=False
    class _ProfileOnlyClient:
        def request(self, path: str):
            if path == "/api/connections":
                return {
                    "connections": [
                        {
                            "source": "claude_local",
                            "state": "not_connected",
                            "location": "~/.claude",
                            "profiles": [{"key": "default", "state": "not_found", "revision": 0}],
                            "detected": [
                                {
                                    "candidateId": "cand-work-only",
                                    "folder": "~/.claude-work",
                                    "plan": "Max",
                                    "sameAccountAs": None,
                                }
                            ],
                        }
                    ]
                }
            return {"setup": {}}

    profile_only_home = tmp_path / "profile-only-home"
    profile_only_home.mkdir()
    profile_only_payload = native_onboarding.build_onboarding_data(
        _ProfileOnlyClient(), which=lambda _name: None, env={}, home=profile_only_home
    )
    po_claude = {t["source"]: t for t in profile_only_payload["tools"]}["claude_local"]
    assert po_claude["detected"] is True
    assert po_claude["canConnect"] is False
    assert po_claude["manualOnly"] is False
    assert len(po_claude["detectedProfiles"]) == 1

    # Service error -> canConnect=False for every tool even when folders exist on disk
    class _FailingClient:
        def request(self, _path: str):
            raise RuntimeError("service offline")

    err_payload = native_onboarding.build_onboarding_data(
        _FailingClient(), which=which, env={}, home=tmp_path
    )
    assert err_payload["ok"] is False
    assert all(t["canConnect"] is False for t in err_payload["tools"])


# ---------------------------------------------------------------------------
# 4. UI bundle freshness, security/style invariants, and feature wiring
# ---------------------------------------------------------------------------


def test_ui_bundle_freshness_invariants_and_wave2c_controls() -> None:
    assert check_wealthfront_ui(), "wealthfront_ui.html is out of date with spend_app/ui/"
    html = UI_HTML.read_text(encoding="utf-8")

    # Security invariant: zero interpolated inline event handlers
    handlers = re.findall(
        r"""\bon[a-z]+\s*=\s*(?:"[^"]*"|'[^']*')""", html, re.IGNORECASE
    )
    assert [h for h in handlers if "${" in h] == []

    # Font floor invariant (>= 10.5px)
    sizes = [float(v) for v in re.findall(r"font-size:\s*([\d.]+)px", html)]
    assert sizes and min(sizes) >= 10.5

    # CSS token / zero literal colors outside token blocks
    from tests_spend.test_wealthfront_ui import _outside_token_blocks

    outside_tokens = _outside_token_blocks(html)
    assert re.findall(r"(?<![&\w])#[0-9a-fA-F]{3,8}\b", outside_tokens) == []
    assert re.findall(r"\b(?:rgba?|hsla?)\(", outside_tokens) == []
    assert (
        re.findall(
            r":\s*(?:white|black|red|blue|green|gray|grey|orange|purple)\s*[;}\"']",
            outside_tokens,
        )
        == []
    )

    # Redaction invariant verbatim
    assert 'syncErrMap[syncErrRaw] || "Sync failed"' in html

    # Theme & host invariants
    assert html.count('data-theme-pref="system"') == 1
    assert "window.burnrateHost" in html

    # Item #6 onboarding + inline plan confirmation
    for marker in (
        "connect_all_detected",
        "data-ob-connect-all",
        "data-ob-connect-source",
        "More supported tools",
        "data-ob-plan-confirm",
        "data-ob-plan-dismiss",
        "data-ob-plan-price",
        "confirm_suggested_plan",
        "quickPlanPriceInput",
    ):
        assert marker in html, f"missing Item #6 UI marker: {marker}"

    # Item #7 actionable recovery UI
    for marker in (
        "Sign in again",
        "Retry sync now",
        "pendingEvents",
        "nextRetrySeconds",
        "circuitOpen",
        "Restart service",
        "restart_service",
        "Update API key",
        "openUpdateApiKey",
        "Refresh pricing",
        "refresh_pricing",
        '<button class="subtotal-pill" id="subtotalPill"',
        'id="h9RefreshPricingBtn"',
        'id="diagRefreshPricingBtn"',
    ):
        assert marker in html, f"missing Item #7 UI marker: {marker}"

    # Item #8 hotkey + health check & repair + support bundle export
    for marker in (
        "Quick-peek hotkey",
        "hotkey_state",
        "set_quick_peek_hotkey",
        "Ctrl+Alt+B",
        "Ctrl+Shift+B",
        "Win+Alt+B",
        "Run health check &amp; repair",
        "run_diagnostics_health",
        "run_diagnostics_repair",
        "all_safe",
        "Export support bundle (.zip)",
        "export_support_bundle",
        'id="diagRunHealthRepairBtn"',
        'id="diagExportBundleBtn"',
        'id="settingsHealthRepairBtn"',
        'id="settingsExportBundleBtn"',
    ):
        assert marker in html, f"missing Item #8 UI marker: {marker}"


# ---------------------------------------------------------------------------
# 5. Headless Chrome interactive verification of Wave 2C UI flows
# ---------------------------------------------------------------------------


def _build_eight_tool_onboarding() -> dict:
    return {
        "ok": True,
        "tools": [
            {
                "source": "claude_local",
                "name": "Claude Code",
                "brand": "claude",
                "headline": True,
                "manualOnly": False,
                "detected": True,
                "active": True,
                "canConnect": False,
                "location": "~/.claude",
                "revision": 1,
                "detail": "Receiving usage",
                "detectedProfiles": [],
            },
            {
                "source": "codex_local",
                "name": "Codex",
                "brand": "codex",
                "headline": True,
                "manualOnly": False,
                "detected": True,
                "active": False,
                "canConnect": True,
                "location": "~/.codex",
                "revision": 2,
                "detail": "Found on this PC, not connected yet",
                "detectedProfiles": [],
            },
            {
                "source": "opencode_local",
                "name": "OpenCode",
                "brand": "opencode-go",
                "headline": True,
                "manualOnly": False,
                "detected": False,
                "active": False,
                "canConnect": False,
                "location": "~/.local/share/opencode",
                "revision": 0,
                "detail": "Not found on this PC",
                "detectedProfiles": [],
            },
            {
                "source": "zcode_local",
                "name": "ZCode",
                "brand": "zcode",
                "headline": False,
                "manualOnly": False,
                "detected": True,
                "active": False,
                "canConnect": True,
                "location": "~/.zcode",
                "revision": 0,
                "detail": "Found on this PC, not connected yet",
                "detectedProfiles": [],
            },
            {
                "source": "grok_local",
                "name": "Grok Build",
                "brand": "grok",
                "headline": False,
                "manualOnly": False,
                "detected": False,
                "active": False,
                "canConnect": False,
                "location": "~/.grok",
                "revision": 0,
                "detail": "Not found on this PC",
                "detectedProfiles": [],
            },
            {
                "source": "traycer_local",
                "name": "Traycer",
                "brand": "traycer",
                "headline": False,
                "manualOnly": False,
                "detected": False,
                "active": False,
                "canConnect": False,
                "location": "~/.traycer",
                "revision": 0,
                "detail": "Not found on this PC",
                "detectedProfiles": [],
            },
            {
                "source": "muse_local",
                "name": "Muse Code",
                "brand": "muse",
                "headline": False,
                "manualOnly": False,
                "detected": False,
                "active": False,
                "canConnect": False,
                "location": "~/.local/share/muse",
                "revision": 0,
                "detail": "Not found on this PC",
                "detectedProfiles": [],
            },
            {
                "source": "antigravity_local",
                "name": "Antigravity",
                "brand": "antigravity",
                "headline": False,
                "manualOnly": True,
                "detected": False,
                "active": False,
                "canConnect": False,
                "location": "~/BURNRATE-imports/antigravity",
                "revision": 0,
                "detail": "Not found on this PC",
                "detectedProfiles": [],
            },
        ],
        "apiSources": [],
        "hubConnected": False,
    }


@pytest.mark.browser
def test_browser_onboarding_connect_all_more_tools_and_inline_plan_confirmation(
    tmp_path: Path,
) -> None:
    from tests_spend.test_wealthfront_ui import (
        CHROME,
        FAST,
        build_page,
        empty_report,
        probe,
    )

    if not CHROME.is_file():
        pytest.skip(f"Chrome not installed at {CHROME}")

    api_js = """
    window.__wave2c = { connectAll: 0, confirmed: [] };
    api.get_setup_scan = async function () {
      return {
        ok: true, lanes: [], usageOnly: [], notFound: [], consent: [],
        plans: {
          active: [],
          suggestions: [{
            lane: "codex", tool_key: "codex", name: "ChatGPT Plus",
            amount_usd: 20, cadence: "monthly", basis: "Detected from Codex meter"
          }]
        },
        checkedAt: "2026-12-05T00:00:00Z", progress: { heartbeat: {}, sources: [] },
        sources: [], sourceDetails: {}
      };
    };
    api.connect_all_detected = async function () {
      window.__wave2c.connectAll++;
      return { ok: true, connected: ["codex_local", "zcode_local"], skipped: [], failed: [] };
    };
    api.confirm_suggested_plan = async function (sug) {
      window.__wave2c.confirmed.push(sug);
      return { ok: true, result: {} };
    };
    """
    probe_js = """
    await until(() => document.getElementById('obConnectAllBtn'));
    const out = {};
    out.connectAllLabel = document.getElementById('obConnectAllBtn').textContent.trim();
    const more = document.querySelector('.ob-more-tools');
    out.moreCollapsed = !!more && !more.open;
    out.moreSummary = more ? more.querySelector('summary').textContent.trim() : '';
    const priceInput = document.querySelector('[data-ob-plan-price="codex"]');
    out.hasPlanCard = !!priceInput;
    priceInput.value = '25';
    priceInput.dispatchEvent(new Event('input', { bubbles: true }));
    document.querySelector('[data-ob-plan-confirm="codex"]').click();
    await wait(50);
    out.confirmed = window.__wave2c.confirmed;
    document.getElementById('obConnectAllBtn').click();
    await wait(50);
    out.connectAllCalls = window.__wave2c.connectAll;
    out.toast = document.getElementById('toast').textContent;
    report(out);
    """
    html = build_page(
        pref="dark",
        report=empty_report(),
        onboarding=_build_eight_tool_onboarding(),
        api_js=api_js,
        probe=probe_js,
        extra_css=FAST,
    )
    res = probe(html, 420, tmp_path, height=900)
    assert res["connectAllLabel"] == "Connect all detected (2)"
    assert res["moreCollapsed"] is True
    assert "More supported tools (4)" in res["moreSummary"]
    assert res["hasPlanCard"] is True
    assert len(res["confirmed"]) == 1
    assert res["confirmed"][0]["amount_usd"] == 25
    assert res["connectAllCalls"] == 1
    assert "Connected 2" in res["toast"]


@pytest.mark.browser
def test_browser_recovery_hotkey_health_repair_and_export_controls(
    tmp_path: Path,
) -> None:
    from tests_spend.test_wealthfront_ui import (
        CHROME,
        FAST,
        build_page,
        demo_report,
        probe,
    )

    if not CHROME.is_file():
        pytest.skip(f"Chrome not installed at {CHROME}")

    rep = demo_report()
    rep["total"]["complete"] = False
    rep["providers"][0]["authError"] = True
    rep["providers"][0]["sourceKey"] = "openrouter"
    rep["sync"] = {
        "lastError": "hub_unreachable",
        "pendingEvents": 7,
        "nextRetrySeconds": 45,
        "circuitOpen": True,
    }

    settings_payload = {
        "ok": True,
        "connections": [
            {
                "source": "openrouter",
                "name": "OpenRouter balance",
                "kind": "api",
                "state": "needs_attention",
                "detail": "OpenRouter rejected the key.",
                "revision": 3,
                "credentialHelp": "Paste key",
                "profiles": [{"key": "default", "state": "needs_attention", "revision": 3}],
                "detected": [],
            }
        ],
        "machines": [],
        "setup": {},
    }

    api_js = """
    window.__rec = { restarted: 0, pricing: 0, health: 0, repair: [], exported: 0, hotkeys: [], syncRetried: 0 };
    api.restart_service = async function () { window.__rec.restarted++; return { ok: true, port: 9123 }; };
    api.refresh_pricing = async function () {
      window.__rec.pricing++;
      return { ok: true, repriced: 3, remainingUnpriced: 0, expiringSoon: [], updateAvailable: false };
    };
    api.trigger_sync = async function () { window.__rec.syncRetried++; return { ok: true }; };
    api.hotkey_state = async function () {
      return {
        ok: true, supported: true, enabled: false, shortcut: "off", registered: false, conflict: false,
        presets: [
          { id: "off", label: "Disabled" },
          { id: "ctrl+alt+b", label: "Ctrl+Alt+B" },
          { id: "ctrl+shift+b", label: "Ctrl+Shift+B" },
          { id: "win+alt+b", label: "Win+Alt+B" }
        ]
      };
    };
    api.set_quick_peek_hotkey = async function (sc) {
      window.__rec.hotkeys.push(sc);
      return {
        ok: false, supported: true, enabled: false, shortcut: "off", registered: false, conflict: true,
        error: "Shortcut is already used by another app.",
        presets: [
          { id: "off", label: "Disabled" },
          { id: "ctrl+alt+b", label: "Ctrl+Alt+B" },
          { id: "ctrl+shift+b", label: "Ctrl+Shift+B" },
          { id: "win+alt+b", label: "Win+Alt+B" }
        ]
      };
    };
    api.run_diagnostics_health = async function () {
      window.__rec.health++;
      return {
        ok: true, checkedAt: "2026-12-05T00:00:00Z",
        checks: [{ id: "wal", name: "WAL size", status: "warn", detail: "WAL large" }],
        dbSizeBytes: 204800, walSizeBytes: 65536, unpricedModels: 2, lastRecovery: null
      };
    };
    api.run_diagnostics_repair = async function (action) {
      window.__rec.repair.push(action);
      return {
        ok: true,
        actions: [{ id: "checkpoint_wal", ok: true, detail: "Checkpointed 12/12 WAL page(s)." }],
        health: {
          ok: true, checkedAt: "2026-12-05T00:00:01Z",
          checks: [{ id: "wal", name: "WAL size", status: "ok", detail: "WAL healthy" }],
          dbSizeBytes: 204800, walSizeBytes: 0, unpricedModels: 0, lastRecovery: null
        }
      };
    };
    api.export_support_bundle = async function () {
      window.__rec.exported++;
      return { ok: true, cancelled: false, filename: "/tmp/burnrate-support-2026.zip", bytes: 4096 };
    };
    """
    probe_js = """
    await until(() => document.querySelector('.provider-row'));
    const out = {};

    // 1. Notice banner shows Retry sync now + pending/retry badges
    const notice = document.getElementById('noticeBanner');
    out.noticeHasPending = notice.textContent.includes('7 pending events');
    out.noticeHasRetry = notice.textContent.includes('Next retry in');
    document.getElementById('noticeRetrySyncBtn').click();
    await wait(40);
    out.syncRetried = window.__rec.syncRetried;

    // 2. Subtotal pill triggers refresh_pricing
    document.getElementById('subtotalPill').click();
    await wait(40);
    out.pricingCalls = window.__rec.pricing;
    out.pricingToast = document.getElementById('toast').textContent;

    // 3. APP-901 banner renders Restart service and calls restart_service
    showLoadError({ code: 'APP-901', error: 'Service down' }, 'Fallback');
    await wait(20);
    const restartBtn = document.getElementById('errorRestartServiceBtn');
    out.hasRestartBtn = !!restartBtn;
    restartBtn.click();
    await wait(50);
    out.restarted = window.__rec.restarted;
    out.errHiddenAfterRestart = document.getElementById('errorBanner').hidden;

    // 4. Provider authError Update API key opens Settings->Sources focused on #srcInput_openrouter
    const apiKeyBtn = document.querySelector('[data-recovery-action="update_api_key"]');
    out.hasProviderApiKeyBtn = !!apiKeyBtn;
    apiKeyBtn.click();
    await wait(60);
    out.focusedInputId = document.activeElement ? document.activeElement.id : '';
    const orRow = document.querySelector('#cfg_openrouter')?.closest('.source-row');
    out.needsAttentionWarnClass = !!(orRow && orRow.querySelector('.state-badge.warn'));

    // 5. Settings -> General: Quick-peek hotkey conflict + health repair + export bundle
    setSettingsTab('general');
    await wait(60);
    const hkBtn = document.getElementById('quickPeekHotkeySelect');
    out.hasHotkeySelect = !!hkBtn;
    await selectQuickPeekHotkey('ctrl+alt+b');
    await wait(40);
    out.hotkeyCalls = window.__rec.hotkeys;
    out.hotkeyConflictText = (document.getElementById('quickPeekHotkeyStatus') || {}).textContent || '';

    document.getElementById('settingsHealthRepairBtn').click();
    await wait(60);
    out.healthCalls = window.__rec.health;
    out.repairActions = window.__rec.repair;
    out.healthHtmlText = (document.getElementById('h11DiagnosticsSlot') || {}).textContent || '';

    document.getElementById('settingsExportBundleBtn').click();
    await wait(50);
    out.exported = window.__rec.exported;
    out.exportToast = document.getElementById('toast').textContent;

    report(out);
    """
    html = build_page(
        pref="light",
        report=rep,
        init={"demo": False},
        settings=settings_payload,
        api_js=api_js,
        probe=probe_js,
        extra_css=FAST,
    )
    res = probe(html, 440, tmp_path, height=900)
    assert res["noticeHasPending"] is True
    assert res["noticeHasRetry"] is True
    assert res["syncRetried"] == 1
    assert res["pricingCalls"] == 1
    assert "Repriced 3" in res["pricingToast"]
    assert res["hasRestartBtn"] is True
    assert res["restarted"] == 1
    assert res["errHiddenAfterRestart"] is True
    assert res["hasProviderApiKeyBtn"] is True
    assert res["focusedInputId"] == "srcInput_openrouter"
    assert res["needsAttentionWarnClass"] is True
    assert res["hasHotkeySelect"] is True
    assert res["hotkeyCalls"] == ["ctrl+alt+b"]
    assert "already used" in res["hotkeyConflictText"]
    assert res["healthCalls"] == 1
    assert res["repairActions"] == ["all_safe"]
    assert "0 unpriced models" in res["healthHtmlText"]
    assert "Checkpointed 12/12 WAL page(s)." in res["healthHtmlText"]
    assert res["exported"] == 1
    assert "burnrate-support-2026.zip" in res["exportToast"]


@pytest.mark.browser
def test_browser_onboarding_edge_cases_plan_validation_more_open_manual_only_and_failed_toast(
    tmp_path: Path,
) -> None:
    from tests_spend.test_wealthfront_ui import (
        CHROME,
        FAST,
        build_page,
        empty_report,
        probe,
    )

    if not CHROME.is_file():
        pytest.skip(f"Chrome not installed at {CHROME}")

    onboarding = _build_eight_tool_onboarding()
    # Claude has 1 eligible detected profile + 1 duplicate (only eligible counts!)
    onboarding["tools"][0]["detectedProfiles"] = [
        {"candidateId": "cand-work", "folder": "~/.claude-work", "plan": "Max", "sameAccountAs": None},
        {"candidateId": "cand-dup", "folder": "~/.claude-dup", "plan": None, "sameAccountAs": "default"},
    ]
    # Antigravity is detected manualOnly -> must still render in scan && scan.ok branch
    onboarding["tools"][7]["detected"] = True
    onboarding["tools"][7]["detail"] = "Found on this PC — import manually in Settings"

    api_js = """
    window.__ob = { confirmed: [], connectAllCalls: 0 };
    api.get_setup_scan = async function () {
      await new Promise(r => setTimeout(r, 40));
      return {
        ok: true, lanes: [], usageOnly: [], notFound: [], consent: [],
        plans: {
          active: [],
          suggestions: [{
            lane: "codex", tool_key: "codex", name: "ChatGPT Plus",
            amount_usd: 20, cadence: "monthly", basis: "Detected from Codex meter"
          }]
        },
        checkedAt: "2026-12-05T00:00:00Z", progress: { heartbeat: {}, sources: [] },
        sources: [], sourceDetails: {}
      };
    };
    api.confirm_suggested_plan = async function (sug) {
      window.__ob.confirmed.push(sug);
      return { ok: true, result: {} };
    };
    api.connect_all_detected = async function () {
      window.__ob.connectAllCalls++;
      return {
        ok: false,
        connected: [],
        skipped: [],
        failed: [{ source: "codex_local", error: "Folder unreadable on disk." }]
      };
    };
    """
    probe_js = """
    await until(() => document.getElementById('obConnectAllBtn'));
    const out = {};

    // HIGH-20: connectAllBar counts 2 canConnect + 1 eligible detectedProfile = 3 (duplicate ignored)
    out.connectAllLabel = document.getElementById('obConnectAllBtn').textContent.trim();

    // HIGH-20: detected manualOnly Antigravity rendered in scan && scan.ok branch
    const obText = document.getElementById('providerList').textContent;
    out.hasManualAntigravity = obText.includes('Antigravity') && obText.includes('import manually in Settings');

    // MED-8: opening .ob-more-tools persists across renderOnboarding() refresh ticks and rebuildOnboarding()
    const more = document.querySelector('.ob-more-tools');
    more.open = true;
    more.dispatchEvent(new Event('toggle'));
    await wait(10);
    renderOnboarding();
    out.moreOpenAfterRenderTick = !!document.querySelector('.ob-more-tools')?.open;
    rebuildOnboarding();
    out.moreOpenAfterRebuild = !!document.querySelector('.ob-more-tools')?.open;

    // HIGH-18: empty, 0.001, and >1000000 rejected without falling back to sug.amount_usd
    const priceInput = document.querySelector('[data-ob-plan-price="codex"]');
    const confirmBtn = document.querySelector('[data-ob-plan-confirm="codex"]');
    priceInput.value = '';
    priceInput.dispatchEvent(new Event('input', { bubbles: true }));
    confirmBtn.click();
    await wait(15);
    out.emptyRejected = window.__ob.confirmed.length === 0;
    out.emptyInlineErr = !document.querySelector('[data-ob-plan-err="codex"]').hidden;

    priceInput.value = '0.001';
    priceInput.dispatchEvent(new Event('input', { bubbles: true }));
    confirmBtn.click();
    await wait(15);
    out.threeDecimalsRejected = window.__ob.confirmed.length === 0;

    priceInput.value = '1000000.01';
    priceInput.dispatchEvent(new Event('input', { bubbles: true }));
    confirmBtn.click();
    await wait(15);
    out.overMaxRejected = window.__ob.confirmed.length === 0;

    // Valid price + rapid double-click while h11RefreshSetupScan is in-flight only submits once
    priceInput.value = '19.99';
    priceInput.dispatchEvent(new Event('input', { bubbles: true }));
    confirmBtn.click();
    await wait(5);
    const busyDuringReload = !!state.onboarding.planBusyKey;
    document.querySelector('[data-ob-plan-confirm="codex"]')?.click();
    await wait(90);
    out.busyDuringReload = busyDuringReload;
    out.confirmedAfterValid = window.__ob.confirmed;
    out.busyClearedAfterReload = state.onboarding.planBusyKey === '';

    // HIGH-20: connect_all_detected failure surfaces res.failed[0].error
    document.getElementById('obConnectAllBtn').click();
    await wait(40);
    out.failedToast = document.getElementById('toast').textContent;

    report(out);
    """
    html = build_page(
        pref="dark",
        report=empty_report(),
        onboarding=onboarding,
        api_js=api_js,
        probe=probe_js,
        extra_css=FAST,
    )
    res = probe(html, 420, tmp_path, height=900)
    assert res["connectAllLabel"] == "Connect all detected (3)"
    assert res["hasManualAntigravity"] is True
    assert res["moreOpenAfterRenderTick"] is True
    assert res["moreOpenAfterRebuild"] is True
    assert res["emptyRejected"] is True
    assert res["emptyInlineErr"] is True
    assert res["threeDecimalsRejected"] is True
    assert res["overMaxRejected"] is True
    assert res["busyDuringReload"] is True
    assert len(res["confirmedAfterValid"]) == 1
    assert res["confirmedAfterValid"][0]["amount_usd"] == 19.99
    assert res["busyClearedAfterReload"] is True
    assert "Folder unreadable on disk." in res["failedToast"]


@pytest.mark.browser
def test_browser_recovery_sync_classification_reauth_guards_hotkey_health_and_diagnostics(
    tmp_path: Path,
) -> None:
    from tests_spend.test_wealthfront_ui import (
        CHROME,
        FAST,
        build_page,
        demo_report,
        probe,
    )

    if not CHROME.is_file():
        pytest.skip(f"Chrome not installed at {CHROME}")

    rep = demo_report()
    rep["warning"] = "Showing this computer only. Reconnect your hub to see all computers."
    rep["sync"] = {
        "lastError": "hub_unreachable",
        "pendingEvents": 4,
        "nextRetrySeconds": 30,
        "circuitOpen": False,
    }

    settings_payload = {
        "ok": True,
        "hasOwnerSession": True,
        "hubMode": "cloud",
        "accountEmail": "alice@example.com",
        "connections": [],
        "machines": [],
        "setup": {
            "account": {"email": "alice@example.com"},
            "spokeConfig": {
                "enabled": True,
                "hubConfigured": True,
                "hubMode": "cloud",
                "lastSyncError": "toString",
            },
        },
    }

    api_js = """
    window.__r1 = { syncCalls: 0, repairCalls: 0, hotkeyCalls: 0, planConfirmed: [] };
    api.cloud_login = async function () { return { ok: true }; };
    api.cloud_redeem_pairing_code = async function () { return { ok: true }; };
    api.trigger_sync = async function () {
      window.__r1.syncCalls++;
      await new Promise(r => setTimeout(r, 35));
      return {
        ok: true,
        triggeredAt: "2026-12-05T01:00:00Z",
        setup: {
          account: { email: "alice@example.com" },
          spokeConfig: { enabled: true, hubConfigured: true, hubMode: "cloud", lastSyncError: null, pendingEvents: 0 }
        },
        machines: []
      };
    };
    api.refresh_pricing = async function () {
      return { ok: true, repriced: 0, remainingUnpriced: 0, expiringSoon: [], updateAvailable: true };
    };
    api.hotkey_state = async function () {
      return {
        ok: true, supported: true, enabled: true, shortcut: "ctrl+alt+b", registered: true, conflict: false,
        presets: [
          { id: "off", label: "Off" },
          { id: "ctrl+alt+b", label: "Ctrl+Alt+B" },
          { id: "ctrl+shift+b", label: "Ctrl+Shift+B" }
        ]
      };
    };
    api.set_quick_peek_hotkey = async function (sc) {
      window.__r1.hotkeyCalls++;
      if (sc === "ctrl+shift+b") {
        throw new Error("bridge exploded");
      }
      return {
        ok: true, supported: true, enabled: true, shortcut: sc, registered: false, conflict: false,
        presets: [
          { id: "off", label: "Off" },
          { id: "ctrl+alt+b", label: "Ctrl+Alt+B" },
          { id: "ctrl+shift+b", label: "Ctrl+Shift+B" }
        ]
      };
    };
    api.run_diagnostics_health = async function () {
      return { ok: false, error: "Health endpoint busy." };
    };
    api.run_diagnostics_repair = async function () {
      window.__r1.repairCalls++;
      return {
        ok: false,
        error: "Reindex skipped.",
        actions: [{ id: "checkpoint_wal", ok: true, detail: "Checkpointed WAL." }],
        health: {
          ok: true, checkedAt: "2026-12-05T01:00:00Z",
          checks: [{ id: "wal", name: "WAL", status: "ok", detail: "OK" }],
          dbSizeBytes: 1024, walSizeBytes: 0, unpricedModels: 0
        }
      };
    };
    api.export_support_bundle = async function () {
      return { ok: false, error: "Disk full." };
    };
    api.get_setup_check = async function () {
      return {
        ok: true,
        check: {
          plans: {
            suggestions: [{ lane: "claude-code", tool_key: "claude-code", name: "Claude Max", amount_usd: 100, cadence: "monthly" }]
          }
        }
      };
    };
    api.confirm_suggested_plan = async function (sug) {
      window.__r1.planConfirmed.push(sug);
      return { ok: true };
    };
    """
    probe_js = """
    await until(() => document.querySelector('.provider-row'));
    const out = {};

    // HIGH-16: hub_unreachable with generic "Reconnect your hub" warning -> Retry sync now (NOT Sign in again!)
    out.hasRetryBtn = !!document.getElementById('noticeRetrySyncBtn');
    out.hasSignInBtn = !!document.getElementById('noticeSignInBtn');

    // HIGH-16: healthy data.sync clears stale cached state.diagnosticsData.freshness.sync
    state.diagnosticsData = {
      freshness: {
        status: "warn",
        sync: { failing: true, lastError: "hub_unreachable", circuitOpen: true, pendingEvents: 5 },
        issues: [
          { kind: "sync", key: "hub", short: "Hub sync", state: "stale", severity: "warn", detail: "Sync stale" },
          { kind: "sync", key: "hub_version", short: "Hub version", state: "stale", severity: "warn", detail: "Version skew" }
        ]
      },
      health: { ingest: [], quotas: [] }
    };

    // LOW-11: Diagnostics sync CTAs scoped strictly to kind===sync && key===hub (and includes state==='stale')
    renderDiagnosticsView();
    const diagItems = Array.from(document.querySelectorAll('#diagFreshnessList .diag-item'));
    out.hubSyncHasRetry = !!diagItems[0]?.querySelector('[data-recovery-action="retry_sync"]');
    out.nonHubSyncHasRetry = !!diagItems[1]?.querySelector('[data-recovery-action="retry_sync"]');

    // HIGH-16 + MED-10: retryHubSyncNow shares syncTrigger.busy guard and clears cached freshness.sync even when !diagnosticsOpen
    state.diagnosticsOpen = false;
    const p1 = retryHubSyncNow(document.getElementById('noticeRetrySyncBtn'));
    const p2 = h11TriggerSync();
    await Promise.all([p1, p2]);
    out.sharedBusySyncCalls = window.__r1.syncCalls;
    out.diagSyncClearedWhileClosed = state.diagnosticsData.freshness.sync.failing === false && state.diagnosticsData.freshness.sync.lastError === null;

    // Healthy data.sync clears stale cached diagnostics sync
    state.diagnosticsData.freshness.sync = { failing: true, lastError: "hub_unreachable", circuitOpen: true };
    const cleanRep = Object.assign({}, state.report, { warning: "", sync: { lastError: null, failing: false, circuitOpen: false } });
    renderReport(cleanRep, false);
    out.healthySyncClearedDiag = state.diagnosticsData.freshness.sync.lastError === null && state.diagnosticsData.freshness.sync.failing === false;

    // LOW-12: refresh_pricing with remainingUnpriced===0 and updateAvailable===true says "Pricing is up to date"
    await triggerRefreshPricing();
    out.pricingUpToDateToast = document.getElementById('toast').textContent;

    // HIGH-18: HUD quick-plan banner rejects 0.001 and empty without fallback
    await checkSuggestedPlan(true);
    const qpInp = document.getElementById('quickPlanPriceInput');
    const qpBtn = document.getElementById('quickPlanConfirmBtn');
    qpInp.value = '0.001';
    qpBtn.click();
    await wait(15);
    out.qpThreeDecRejected = window.__r1.planConfirmed.length === 0 && !document.getElementById('quickPlanError').hidden;

    // LOW-13: syncErrMap / syncCodeMap handle "toString" safely (Object.hasOwn)
    state.settingsData = Object.assign({}, state.settingsData, {
      setup: { account: { email: "alice@example.com" }, spokeConfig: { enabled: true, hubConfigured: true, hubMode: "cloud", lastSyncError: "toString" } },
      syncState: {}
    });
    const ctxInfo = h5AccountContextData();
    out.protoSafeCode = ctxInfo.syncErrCode;
    out.protoSafeMsg = ctxInfo.syncErrMsg;

    // MED-9: h5RenderErrBanner does NOT render Sign in again without allowSyncActions, DOES with allowSyncActions
    const noActHtml = h5RenderErrBanner({ code: "AUTH-101", message: "Wrong password" });
    const withActHtml = h5RenderErrBanner({ code: "AUTH-101", message: "Rejected", rawError: "hub_rejected" }, { allowSyncActions: true });
    out.loginErrHasNoSignInCta = !noActHtml.includes('Sign in again');
    out.syncErrHasSignInCta = withActHtml.includes('Sign in again');

    // MED-9: openRecoverySignIn resets cloudResetOpen and h5IsCloudMode honors setCloudTarget during forceReauthSignIn
    state.cloudResetOpen = true;
    await openRecoverySignIn();
    out.cloudResetCleared = state.cloudResetOpen === false;
    setCloudTarget('self_hosted');
    out.reauthSwitchedToSelfHosted = h5IsCloudMode('settings') === false;
    setCloudTarget('cloud');
    out.reauthSwitchedToCloud = h5IsCloudMode('settings') === true;

    // MED-7: General tab hotkey focus preservation, rejection rollback, and unregistered toast
    setSettingsTab('general');
    await wait(40);
    const hkBtnBefore = document.getElementById('quickPeekHotkeySelect');
    hkBtnBefore.focus();
    patchGeneralSettingsInPlace();
    out.hkSameNodeWhenUnchanged = document.getElementById('quickPeekHotkeySelect') === hkBtnBefore;
    out.hkFocusKept = document.activeElement === hkBtnBefore;

    await selectQuickPeekHotkey('ctrl+shift+b'); // rejects -> must keep ctrl+alt+b + enabled:true + set error
    out.hkKeptAfterReject = state.quickPeekHotkey.shortcut === 'ctrl+alt+b' && state.quickPeekHotkey.enabled === true && !!state.quickPeekHotkey.error;

    await selectQuickPeekHotkey('ctrl+alt+b'); // ok:true, registered:false -> must NOT say "set to"
    out.hkUnregisteredToast = document.getElementById('toast').textContent;

    // MED-10: healthRes.ok === false must NOT auto-run repair even with stale failed checks
    state.diagHealth.data = { checks: [{ id: "wal", status: "warn", detail: "stale" }] };
    await runHealthCheckAndRepair(null, false);
    out.repairSkippedOnHealthFail = window.__r1.repairCalls === 0 && state.diagHealth.error === "Health endpoint busy.";

    // MED-10: repairOnly applies repairRes.health and repairRes.actions even when repairRes.ok === false
    await runHealthCheckAndRepair(null, true);
    out.partialRepairApplied = window.__r1.repairCalls === 1 && state.diagHealth.lastActions.length === 1 && state.diagHealth.data.walSizeBytes === 0;

    // MED-10: export failure renders .err + role="alert"
    await triggerExportSupportBundle();
    const expEl = document.getElementById('settingsExportStatus');
    out.exportErrClass = !!(expEl && expEl.classList.contains('err') && expEl.getAttribute('role') === 'alert');

    report(out);
    """
    html = build_page(
        pref="dark",
        report=rep,
        init={"demo": False},
        settings=settings_payload,
        api_js=api_js,
        probe=probe_js,
        extra_css=FAST,
    )
    res = probe(html, 440, tmp_path, height=900)
    assert res["hasRetryBtn"] is True
    assert res["hasSignInBtn"] is False
    assert res["hubSyncHasRetry"] is True
    assert res["nonHubSyncHasRetry"] is False
    assert res["sharedBusySyncCalls"] == 1
    assert res["diagSyncClearedWhileClosed"] is True
    assert res["healthySyncClearedDiag"] is True
    assert res["pricingUpToDateToast"] == "Pricing is up to date"
    assert res["qpThreeDecRejected"] is True
    assert res["protoSafeCode"] == "SYNC-201"
    assert res["protoSafeMsg"] == "Sync failed"
    assert res["loginErrHasNoSignInCta"] is True
    assert res["syncErrHasSignInCta"] is True
    assert res["cloudResetCleared"] is True
    assert res["reauthSwitchedToSelfHosted"] is True
    assert res["reauthSwitchedToCloud"] is True
    assert res["hkSameNodeWhenUnchanged"] is True
    assert res["hkFocusKept"] is True
    assert res["hkKeptAfterReject"] is True
    assert "Quick-peek hotkey set to" not in res["hkUnregisteredToast"]
    assert res["repairSkippedOnHealthFail"] is True
    assert res["partialRepairApplied"] is True
    assert res["exportErrClass"] is True


# ---------------------------------------------------------------------------
# 6. Round 2 regression tests (Defects 1–10)
# ---------------------------------------------------------------------------


def test_round2_admin_api_401_403_end_to_end_and_expired_key_phrases(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace
    from uuid import uuid4
    from spend_app import connections
    from spend_app.adapters.common import failed_result, public_error

    monkeypatch.delenv("BURNRATE_DEBUG_ERRORS", raising=False)

    database = tmp_path / "admin-auth.db"
    initialize(database)
    settings = _make_pricing_settings(database, ROOT / "pricing")

    class _FakeVault:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        def available(self) -> bool:
            return True

        def put(self, secret: str, ref: str | None = None) -> str:
            key = ref or f"ref-{len(self.values) + 1}"
            self.values[key] = secret
            return key

        def get(self, ref: str) -> str:
            return self.values[ref]

        def delete(self, ref: str) -> None:
            self.values.pop(ref, None)

    store = connections.Store(database)
    svc = connections.Service(
        settings,
        store=store,
        vault=_FakeVault(),
        probe=lambda *_args, **_kwargs: None,
    )

    for idx, src in enumerate(("openai_admin", "anthropic_admin", "openrouter"), start=1):
        svc.mutate(
            {
                "source": src,
                "mode": "api",
                "secret": f"sk-test-secret-{idx}",
                "operation": "connect",
                "revision": 0,
                "requestId": str(uuid4()),
            }
        )

    # Real 401/403 exceptions flow through public_error -> failed_result -> record_completion -> Service.list() -> merge_provider_entries
    exc_401 = RuntimeError("HTTP 401 unauthorized sk-leak-401")
    exc_401.response = SimpleNamespace(status_code=401)  # type: ignore[attr-defined]
    res_401 = failed_result(
        database_path=database,
        source="openai_admin",
        reason=public_error(exc_401),
    )
    connections.record_completion(store, "openai_admin", 1, res_401)

    exc_403 = RuntimeError("HTTP 403 forbidden sk-leak-403")
    exc_403.response = SimpleNamespace(status_code=403)  # type: ignore[attr-defined]
    res_403 = failed_result(
        database_path=database,
        source="anthropic_admin",
        reason=public_error(exc_403),
    )
    connections.record_completion(store, "anthropic_admin", 1, res_403)

    # Arbitrary raw exception string (even if it mentions 401 or a secret) is NEVER passed through record_completion
    res_raw = failed_result(
        database_path=database,
        source="openrouter",
        reason="Raw upstream trace HTTP 401 sk-raw-secret-999",
    )
    connections.record_completion(store, "openrouter", 1, res_raw)

    conns = svc.list()["connections"]
    by_src = {c["source"]: c for c in conns}
    assert by_src["openai_admin"]["state"] == "needs_attention"
    assert (
        by_src["openai_admin"]["detail"]
        == "Connected provider rejected the credential or its read scope."
    )
    assert by_src["anthropic_admin"]["state"] == "needs_attention"
    assert (
        by_src["anthropic_admin"]["detail"]
        == "Connected provider rejected the credential or its read scope."
    )
    assert "sk-raw-secret-999" not in str(by_src["openrouter"]["detail"])
    assert str(by_src["openrouter"]["detail"]).startswith("Import unavailable.")

    report = {
        "tools": [
            {
                "key": "api:openai_admin",
                "name": "OpenAI organization API",
                "tokens": 100,
                "valueUsd": 0.5,
                "organization": True,
                "models": [],
            },
            {
                "key": "api:anthropic_admin",
                "name": "Anthropic organization API",
                "tokens": 100,
                "valueUsd": 0.5,
                "organization": True,
                "models": [],
            },
            {
                "key": "openrouter",
                "name": "OpenRouter",
                "tokens": 10,
                "valueUsd": 0.1,
                "organization": False,
                "models": [],
            },
        ]
    }
    merged = merge_provider_entries(
        report,
        hud=None,
        connections=conns,
        now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC),
    )
    by_key = {p["key"]: p for p in merged}
    assert by_key["api:openai_admin"]["authError"] is True
    assert by_key["api:openai_admin"]["sourceKey"] == "openai_admin"
    assert by_key["api:anthropic_admin"]["authError"] is True
    assert by_key["api:anthropic_admin"]["sourceKey"] == "anthropic_admin"
    assert by_key["openrouter"]["authError"] is False

    # Expired-key wording phrases in _AUTH_ERROR_PHRASES all trigger authError=True
    for phrase in (
        "Key expired — create a new key.",
        "API key expired.",
        "The expired key cannot be used.",
        "Expired API key detected.",
        "Token expired.",
        "Credential expired.",
    ):
        exp_merged = merge_provider_entries(
            {"tools": [report["tools"][0]]},
            hud=None,
            connections=[
                {
                    "source": "openai_admin",
                    "kind": "api",
                    "state": "needs_attention",
                    "detail": phrase,
                    "profiles": [{"key": "default", "state": "needs_attention"}],
                }
            ],
            now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC),
        )
        assert exp_merged[0]["authError"] is True, phrase


@pytest.mark.browser
def test_browser_round2_onboarding_profile_connect_polling_deferral_and_summary_focus(
    tmp_path: Path,
) -> None:
    from tests_spend.test_wealthfront_ui import (
        CHROME,
        FAST,
        build_page,
        empty_report,
        probe,
    )

    if not CHROME.is_file():
        pytest.skip(f"Chrome not installed at {CHROME}")

    # Tool with NO default folder (canConnect=False, manualOnly=False) + 1 non-default detected profile
    onboarding = _build_eight_tool_onboarding()
    for t in onboarding["tools"]:
        t["detected"] = False
        t["active"] = False
        t["canConnect"] = False
        t["detectedProfiles"] = []
    # grok_local is index 4: no default folder, 1 eligible profile + 1 duplicate
    onboarding["tools"][4]["detected"] = True
    onboarding["tools"][4]["manualOnly"] = False
    onboarding["tools"][4]["detail"] = "Found on this PC, not connected yet"
    onboarding["tools"][4]["detectedProfiles"] = [
        {"candidateId": "cand-grok", "folder": "~/.grok-work", "plan": None, "sameAccountAs": None},
        {"candidateId": "cand-dup", "folder": "~/.grok-dup", "plan": None, "sameAccountAs": "default"},
    ]

    api_js = """
    window.__r2ob = { addProfileCalls: [], connectSourceCalls: [], scanTicks: 0, obVersion: 1 };
    api.connect_all_detected = async function () { return { ok: true, connected: [], skipped: [], failed: [] }; };
    api.add_profile = async function (source, candId, loc, name) {
      window.__r2ob.addProfileCalls.push([source, candId, loc, name]);
      return { ok: true, connection: {} };
    };
    api.connect_source = async function () {
      window.__r2ob.connectSourceCalls.push(Array.from(arguments));
      return { ok: true };
    };
    api.confirm_suggested_plan = async function (sug) {
      window.__r2ob.planConfirmed = sug;
      window.__r2ob.planRemoved = true;
      return { ok: true };
    };
    api.get_setup_check = async function () {
      return {
        ok: true,
        check: {
          plans: {
            suggestions: window.__r2ob.planRemoved ? [] : [{
              lane: "codex", tool_key: "codex", name: "ChatGPT Plus",
              amount_usd: 20, cadence: "monthly", basis: "Detected from Codex"
            }]
          }
        }
      };
    };
    api.get_setup_scan = async function () {
      window.__r2ob.scanTicks++;
      return {
        ok: true, lanes: [], usageOnly: [], notFound: [], consent: [],
        plans: {
          active: [],
          suggestions: window.__r2ob.planRemoved ? [] : [{
            lane: "codex", tool_key: "codex", name: "ChatGPT Plus",
            amount_usd: 20, cadence: "monthly", basis: "Detected from Codex"
          }]
        },
        checkedAt: "2026-12-05T00:00:" + String(window.__r2ob.scanTicks).padStart(2, "0") + "Z",
        progress: { heartbeat: {}, sources: [] },
        sources: [], sourceDetails: {}
      };
    };
    const origGetOb = api.get_onboarding_data;
    api.get_onboarding_data = async function () {
      const base = await origGetOb();
      if (window.__r2ob.obVersion > 1) {
        const clone = JSON.parse(JSON.stringify(base));
        clone.tools[1].detected = true;
        clone.tools[1].canConnect = true;
        return clone;
      }
      return base;
    };
    """
    probe_js = """
    await until(() => document.getElementById('obConnectAllBtn') && document.getElementById('obHubAccountUser'));
    const out = {};

    // Defect 1: connectAllCount is 1 (not double-counted as 2!), and grok_local renders a per-tool Connect button
    out.connectAllLabel = document.getElementById('obConnectAllBtn').textContent.trim();
    const grokBtn = document.querySelector('[data-ob-connect-source="grok_local"]');
    out.hasGrokConnectBtn = !!grokBtn;

    // Defect 8a: 15s poll with changing scan.checkedAt does NOT change ob.sig or rebuild DOM
    const userInputBefore = document.getElementById('obHubAccountUser');
    const sigBefore = state.onboarding.sig;
    await loadOnboarding();
    out.sigUnchangedOnCheckedAtTick = state.onboarding.sig === sigBefore;
    out.sameInputNodeOnCheckedAtTick = document.getElementById('obHubAccountUser') === userInputBefore;

    // Defect 8b: While focused in onboarding Hub/Cloud input, even a real data change defers rebuildOnboarding until blur
    userInputBefore.focus();
    userInputBefore.value = 'alice@corp.local';
    window.__r2ob.obVersion = 2;
    await loadOnboarding();
    out.deferredWhileFocused = state.onboarding.pendingRebuild === true;
    out.sameInputNodeWhileTyping = document.getElementById('obHubAccountUser') === userInputBefore;
    out.typedValuePreserved = document.getElementById('obHubAccountUser').value === 'alice@corp.local';
    out.stillFocusedWhileTyping = document.activeElement === userInputBefore;
    userInputBefore.blur();
    await wait(30);
    out.flushedAfterBlur = state.onboarding.pendingRebuild === false;
    out.updatedCountAfterBlur = document.getElementById('obConnectAllBtn')?.textContent.trim();

    // Reset back to version 1 for Defect 1 click test
    window.__r2ob.obVersion = 1;
    await loadOnboarding();

    // Defect 8c: <summary data-ob-more-summary="1"> preserves keyboard focus across rebuildOnboarding()
    const summaryEl = document.querySelector('[data-ob-more-summary="1"]');
    out.hasSummaryAttr = !!summaryEl;
    summaryEl.focus();
    rebuildOnboarding();
    out.summaryFocusPreserved = !!(document.activeElement && document.activeElement.getAttribute('data-ob-more-summary') === '1');

    // Defect 7 (onboarding -> #hudQuickPlan sync): render #hudQuickPlan, then dismiss via onboarding -> #hudQuickPlan clears immediately
    await checkSuggestedPlan(true);
    out.hudPlanVisibleBeforeDismiss = !document.getElementById('hudQuickPlan').hidden;
    document.querySelector('[data-ob-plan-dismiss="codex"]').click();
    await wait(30);
    out.hudPlanHiddenAfterObDismiss = document.getElementById('hudQuickPlan').hidden;

    // Clear dismissed plans & re-show both, then confirm via onboarding -> #hudQuickPlan clears
    localStorage.removeItem('burnrate:hud-dismissed-plans');
    rebuildOnboarding();
    await checkSuggestedPlan(true);
    out.hudPlanVisibleBeforeConfirm = !document.getElementById('hudQuickPlan').hidden;
    document.querySelector('[data-ob-plan-confirm="codex"]').click();
    await wait(60);
    out.hudPlanHiddenAfterObConfirm = document.getElementById('hudQuickPlan').hidden;

    // Defect 1: clicking grok_local Connect calls add_profile (NOT connect_source!)
    document.querySelector('[data-ob-connect-source="grok_local"]').click();
    await wait(60);
    out.addProfileCalls = window.__r2ob.addProfileCalls;
    out.connectSourceCalls = window.__r2ob.connectSourceCalls;

    report(out);
    """
    html = build_page(
        pref="dark",
        report=empty_report(),
        onboarding=onboarding,
        api_js=api_js,
        probe=probe_js,
        extra_css=FAST,
    )
    res = probe(html, 440, tmp_path, height=960)
    assert res["connectAllLabel"] == "Connect all detected (1)"
    assert res["hasGrokConnectBtn"] is True
    assert res["sigUnchangedOnCheckedAtTick"] is True
    assert res["sameInputNodeOnCheckedAtTick"] is True
    assert res["deferredWhileFocused"] is True
    assert res["sameInputNodeWhileTyping"] is True
    assert res["typedValuePreserved"] is True
    assert res["stillFocusedWhileTyping"] is True
    assert res["flushedAfterBlur"] is True
    assert res["updatedCountAfterBlur"] == "Connect all detected (2)"
    assert res["hasSummaryAttr"] is True
    assert res["summaryFocusPreserved"] is True
    assert res["hudPlanVisibleBeforeDismiss"] is True
    assert res["hudPlanHiddenAfterObDismiss"] is True
    assert res["hudPlanVisibleBeforeConfirm"] is True
    assert res["hudPlanHiddenAfterObConfirm"] is True
    assert res["addProfileCalls"] == [["grok_local", "cand-grok", "~/.grok-work", ""]]
    assert res["connectSourceCalls"] == []


@pytest.mark.browser
def test_browser_round2_reauth_sync_cards_signout_quickplan_repairs_and_diag_focus(
    tmp_path: Path,
) -> None:
    from tests_spend.test_wealthfront_ui import (
        CHROME,
        FAST,
        build_page,
        demo_report,
        probe,
    )

    if not CHROME.is_file():
        pytest.skip(f"Chrome not installed at {CHROME}")

    rep = demo_report()
    rep["sync"] = {"lastError": "hub_rejected", "failing": True, "pendingEvents": 2}

    settings_payload = {
        "ok": True,
        "hasOwnerSession": True,
        "hubMode": "self_hosted",
        "accountEmail": "ops@corp.local",
        "connections": [],
        "machines": [
            {"id": "m-desk", "name": "Office-PC", "isCurrent": True, "online": True},
            {"id": "m-lap", "name": "Travel-Laptop", "isCurrent": False, "online": True},
        ],
        "setup": {
            "account": {"email": "ops@corp.local", "machineId": "m-desk"},
            "spokeConfig": {
                "enabled": True,
                "hubConfigured": True,
                "hubMode": "self_hosted",
                "lastSyncError": "hub_rejected",
            },
        },
    }

    api_js = """
    window.__r2 = { syncMode: "fail", settingsResp: null, reportSync: null };
    api.cloud_login = async function () { return { ok: true }; };
    api.sign_in = async function (email, pass, comp, url) {
      window.__r2.settingsResp = {
        ok: true,
        hasOwnerSession: true,
        hubMode: "self_hosted",
        accountEmail: email,
        connections: [],
        machines: [
          { id: "m-desk", name: "Office-PC", isCurrent: true, online: true },
          { id: "m-lap", name: "Travel-Laptop", isCurrent: false, online: true }
        ],
        setup: {
          account: { email: email, machineId: "m-desk" },
          spokeConfig: { enabled: true, hubConfigured: true, hubMode: "self_hosted" }
        }
      };
      window.__r2.reportSync = { lastError: null, failing: false, circuitOpen: false, pendingEvents: 0 };
      return {
        ok: true,
        account: { email: email, machineId: "m-desk" },
        computerName: comp || "Office-PC",
        machines: window.__r2.settingsResp.machines,
        syncStarted: true
      };
    };
    api.sign_out = async function () {
      window.__r2.settingsResp = {
        ok: true, hasOwnerSession: false, hubMode: "cloud", accountEmail: "",
        connections: [], machines: [], setup: { account: {}, spokeConfig: { enabled: false } }
      };
      window.__r2.reportSync = null;
      return { ok: true };
    };
    api.cloud_delete_account = async function () {
      window.__r2.settingsResp = {
        ok: true, hasOwnerSession: false, hubMode: "cloud", accountEmail: "",
        connections: [], machines: [], setup: { account: {}, spokeConfig: { enabled: false } }
      };
      window.__r2.reportSync = null;
      return { ok: true };
    };
    const origGetSettings = api.get_settings_data;
    api.get_settings_data = async function () {
      if (window.__r2.settingsResp) return JSON.parse(JSON.stringify(window.__r2.settingsResp));
      return await origGetSettings();
    };
    const origFetch = api.fetch_usage;
    api.fetch_usage = async function (p, m, r) {
      const res = await origFetch(p, m, r);
      if (res && res.report && window.__r2.reportSync !== undefined) {
        res.report.sync = window.__r2.reportSync;
        res.report.warning = "";
      }
      return res;
    };
    api.trigger_sync = async function () {
      if (window.__r2.syncMode === "fail") {
        return {
          ok: false,
          code: "NET-001",
          error: "Could not reach hub.",
          rawError: "hub_unreachable",
          setup: {
            account: { email: "ops@corp.local", machineId: "m-desk" },
            spokeConfig: {
              enabled: true, hubConfigured: true, hubMode: "self_hosted",
              lastSyncError: "hub_unreachable", pendingEvents: 6, nextRetrySeconds: 45
            }
          },
          machines: []
        };
      }
      return {
        ok: true,
        triggeredAt: "2026-12-05T02:00:00Z",
        setup: {
          account: { email: "ops@corp.local", machineId: "m-desk" },
          spokeConfig: { enabled: true, hubConfigured: true, hubMode: "self_hosted", lastSyncError: null, pendingEvents: 0 }
        },
        machines: [
          { id: "m-desk", name: "Office-PC", isCurrent: true, online: true },
          { id: "m-lap", name: "Travel-Laptop", isCurrent: false, online: true }
        ]
      };
    };
    api.get_setup_check = async function () {
      return {
        ok: true,
        check: {
          plans: {
            suggestions: [{
              lane: "claude-code", tool_key: "claude-code", name: "Claude Max",
              amount_usd: 100, cadence: "monthly", basis: "Based on usage"
            }]
          }
        }
      };
    };
    api.run_diagnostics_health = async function () { return { ok: true, checks: [] }; };
    api.run_diagnostics_repair = async function () { return { ok: true, actions: [] }; };
    """
    probe_js = """
    await until(() => document.querySelector('.provider-row') && document.getElementById('noticeSignInBtn'));
    const out = {};

    // Seed stale diagnosticsData with hub_rejected before self-hosted re-auth
    state.diagnosticsData = {
      freshness: {
        status: "alarm",
        sync: { failing: true, lastError: "hub_rejected", pendingEvents: 2 },
        issues: [{ kind: "sync", key: "hub", detail: "Hub rejected" }]
      }
    };

    // Defect 3: Self-hosted hub re-auth clears lastSyncError, diagnosticsData, report.sync, HUD banner, and Settings card
    await openRecoverySignIn();
    setCloudTarget('self_hosted');
    document.getElementById('hubAccountUser').value = 'ops@corp.local';
    document.getElementById('hubAccountPass').value = 'correct-horse-battery';
    await submitHubAccount('settings');
    await wait(50);
    out.reauthSpokeErrCleared = !(state.settingsData.setup.spokeConfig && state.settingsData.setup.spokeConfig.lastSyncError);
    out.reauthDiagCleared = state.diagnosticsData === null;
    out.reauthNoticeDropped = !document.getElementById('noticeSignInBtn') && !document.getElementById('noticeBanner').textContent.includes('Hub rejected');
    out.reauthCardDropped = !document.getElementById('h5AccountCard').textContent.includes('Hub rejected');

    // Defect 4: applySyncResultToCachedState ignores empty setup {} and local-only machine placeholder [{"id":"local"}]
    applySyncResultToCachedState({
      ok: false, code: "NET-001", error: "Unreachable", rawError: "hub_unreachable",
      setup: {},
      machines: [{ id: "local", name: "This computer" }]
    });
    out.setupPreservedOnEmpty = state.settingsData.setup.account.email === "ops@corp.local";
    out.machinesPreservedOnLocalPlaceholder = state.settingsData.machines.map(m => m.id).join(",") === "m-desk,m-lap";
    applySyncResultToCachedState({
      ok: true, setup: {}, machines: []
    });
    out.machinesPreservedOnEmptyArray = state.settingsData.machines.map(m => m.id).join(",") === "m-desk,m-lap";

    // Defect 5: h11TriggerSync refreshes #h5AccountCard on BOTH failure and success paths
    window.__r2.syncMode = "fail";
    await h11TriggerSync();
    await wait(30);
    const cardAfterFail = document.getElementById('h5AccountCard').textContent;
    out.cardShowsSyncIssueOnFail = cardAfterFail.includes('Sync issue') && cardAfterFail.includes('Retry sync now') && cardAfterFail.includes('6 pending events');

    window.__r2.syncMode = "ok";
    await h11TriggerSync();
    await wait(30);
    const cardAfterOk = document.getElementById('h5AccountCard').textContent;
    out.cardShowsSyncingOnOk = cardAfterOk.includes('Syncing') && !cardAfterOk.includes('Sync issue') && !cardAfterOk.includes('Retry sync now');

    // Defect 6a: renderReport with explicit sync: null clears stale state.diagnosticsData.freshness.sync and never resurrects ghost banner
    state.diagnosticsData = {
      freshness: {
        sync: { failing: true, lastError: "hub_rejected" },
        issues: [{ kind: "sync", key: "hub", detail: "Hub rejected" }]
      }
    };
    renderReport(Object.assign({}, state.report, { warning: "", sync: null }), false);
    out.standaloneClearedDiagSync = state.diagnosticsData.freshness.sync === null;
    out.standaloneNoGhostBanner = !document.getElementById('noticeSignInBtn') && !document.getElementById('noticeBanner').textContent.includes('Hub rejected');

    // Defect 6b: h5SignOut clears state.diagnosticsData, state.report.sync, and ghost banner
    state.diagnosticsData = { freshness: { sync: { failing: true, lastError: "hub_unreachable" } } };
    state.report.sync = { lastError: "hub_unreachable", failing: true };
    renderNoticeBanner(state.report);
    await h5SignOut();
    await wait(40);
    out.signOutDiagCleared = state.diagnosticsData === null;
    out.signOutReportSyncCleared = state.report.sync === null;
    out.signOutNoGhostBanner = !document.getElementById('noticeRetrySyncBtn');

    // Defect 6c: cloudSubmitDeleteAccount clears state.diagnosticsData, state.report.sync, and ghost banner
    state.diagnosticsData = { freshness: { sync: { failing: true, lastError: "hub_rejected" } } };
    state.report.sync = { lastError: "hub_rejected", failing: true };
    renderNoticeBanner(state.report);
    await cloudSubmitDeleteAccount();
    await wait(40);
    out.deleteAcctDiagCleared = state.diagnosticsData === null;
    out.deleteAcctReportSyncCleared = state.report.sync === null;
    out.deleteAcctNoGhostBanner = !document.getElementById('noticeSignInBtn');

    // Defect 9 & 10: diagHealthSummaryHtml splits applied vs failed repairs; h11PatchDiagnosticsCard preserves focus
    setSettingsTab('general');
    await wait(40);
    state.diagHealth.data = { checks: [{ id: "wal", name: "WAL", status: "ok", detail: "OK" }], dbSizeBytes: 1024, walSizeBytes: 0 };
    state.diagHealth.lastActions = [
      { id: "checkpoint_wal", ok: true, detail: "WAL checkpointed" },
      { id: "reindex", ok: false, detail: "Database locked" }
    ];
    h11PatchDiagnosticsCard();
    const diagSlot = document.getElementById('h11DiagnosticsSlot');
    const appliedEl = diagSlot.querySelector('.diag-note');
    const failedEl = diagSlot.querySelector('.h11-status-line.err');
    out.appliedOnlyShowsOk = !!(appliedEl && appliedEl.textContent.includes('Repairs applied: WAL checkpointed') && !appliedEl.textContent.includes('Database locked'));
    out.failedShowsErr = !!(failedEl && failedEl.textContent.includes('Repairs failed: Database locked'));

    // Only failed action -> NO "Repairs applied:" line at all
    state.diagHealth.lastActions = [{ id: "reindex", ok: false, detail: "Database locked" }];
    h11PatchDiagnosticsCard();
    out.onlyFailedHidesApplied = !document.getElementById('h11DiagnosticsSlot').textContent.includes('Repairs applied:')
      && document.getElementById('h11DiagnosticsSlot').textContent.includes('Repairs failed: Database locked');

    // Defect 10: focus preserved on both id-based button and data-recovery-action button across h11PatchDiagnosticsCard()
    document.getElementById('settingsHealthRepairBtn').focus();
    h11PatchDiagnosticsCard();
    out.diagFocusPreservedId = document.activeElement && document.activeElement.id === 'settingsHealthRepairBtn';

    const safeRepairBtn = document.querySelector('#h11DiagnosticsSlot [data-recovery-action="run_safe_repair"]');
    safeRepairBtn.focus();
    h11PatchDiagnosticsCard();
    out.diagFocusPreservedAction = !!(document.activeElement && document.activeElement.dataset.recoveryAction === 'run_safe_repair');

    closeSettings(false);
    setActiveViewTab('plans');

    // Defect 7: #hudQuickPlan preserves focus (even before typing), edited dirty price input across non-forced polls, and respects state.savingQuickPlan
    await checkSuggestedPlan(true);
    const qpInp = document.getElementById('quickPlanPriceInput');
    qpInp.focus();
    state.lastPlanCheckAt = 0;
    await checkSuggestedPlan(false);
    out.qpFocusPreservedClean = document.getElementById('quickPlanPriceInput') === qpInp && document.activeElement === qpInp;

    qpInp.value = '125';
    qpInp.dispatchEvent(new Event('input', { bubbles: true }));
    state.lastPlanCheckAt = 0;
    await checkSuggestedPlan(false);
    out.qpSameNodeFocused = document.getElementById('quickPlanPriceInput') === qpInp;
    out.qpValuePreservedFocused = document.getElementById('quickPlanPriceInput').value === '125';
    out.qpFocusPreserved = document.activeElement === qpInp;

    // Still preserved when blurred if dirty
    qpInp.blur();
    state.lastPlanCheckAt = 0;
    await checkSuggestedPlan(false);
    out.qpValuePreservedDirtyBlurred = document.getElementById('quickPlanPriceInput').value === '125';

    // state.savingQuickPlan blocks forced re-render too
    state.savingQuickPlan = true;
    await checkSuggestedPlan(true);
    out.qpBlockedWhileSaving = document.getElementById('quickPlanPriceInput') === qpInp && qpInp.value === '125';
    state.savingQuickPlan = false;

    report(out);
    """
    html = build_page(
        pref="dark",
        report=rep,
        init={"demo": False},
        settings=settings_payload,
        api_js=api_js,
        probe=probe_js,
        extra_css=FAST,
    )
    res = probe(html, 440, tmp_path, height=960)
    assert res["reauthSpokeErrCleared"] is True
    assert res["reauthDiagCleared"] is True
    assert res["reauthNoticeDropped"] is True
    assert res["reauthCardDropped"] is True
    assert res["setupPreservedOnEmpty"] is True
    assert res["machinesPreservedOnLocalPlaceholder"] is True
    assert res["machinesPreservedOnEmptyArray"] is True
    assert res["cardShowsSyncIssueOnFail"] is True
    assert res["cardShowsSyncingOnOk"] is True
    assert res["standaloneClearedDiagSync"] is True
    assert res["standaloneNoGhostBanner"] is True
    assert res["signOutDiagCleared"] is True
    assert res["signOutReportSyncCleared"] is True
    assert res["signOutNoGhostBanner"] is True
    assert res["deleteAcctDiagCleared"] is True
    assert res["deleteAcctReportSyncCleared"] is True
    assert res["deleteAcctNoGhostBanner"] is True
    assert res["appliedOnlyShowsOk"] is True
    assert res["failedShowsErr"] is True
    assert res["onlyFailedHidesApplied"] is True
    assert res["diagFocusPreservedId"] is True
    assert res["diagFocusPreservedAction"] is True
    assert res["qpFocusPreservedClean"] is True
    assert res["qpSameNodeFocused"] is True
    assert res["qpValuePreservedFocused"] is True
    assert res["qpFocusPreserved"] is True
    assert res["qpValuePreservedDirtyBlurred"] is True
    assert res["qpBlockedWhileSaving"] is True


# ---------------------------------------------------------------------------
# 7. Round 3 Audit 3 regression tests (Defects 1–6)
# ---------------------------------------------------------------------------


@pytest.mark.browser
def test_browser_round3_onboarding_focus_click_sig_pairing_otp_and_manual_only(
    tmp_path: Path,
) -> None:
    from tests_spend.test_wealthfront_ui import (
        CHROME,
        FAST,
        build_page,
        empty_report,
        probe,
    )

    if not CHROME.is_file():
        pytest.skip(f"Chrome not installed at {CHROME}")

    onboarding = _build_eight_tool_onboarding()
    for t in onboarding["tools"]:
        t["detected"] = False
        t["active"] = False
        t["canConnect"] = False
        t["detectedProfiles"] = []
    # codex_local (index 1): detectable + connectable -> count 1
    onboarding["tools"][1]["detected"] = True
    onboarding["tools"][1]["canConnect"] = True
    # antigravity_local (index 7): manualOnly=True with detectedProfiles -> MUST NOT be counted
    onboarding["tools"][7]["detected"] = True
    onboarding["tools"][7]["manualOnly"] = True
    onboarding["tools"][7]["canConnect"] = False
    onboarding["tools"][7]["detectedProfiles"] = [
        {"candidateId": "cand-ag", "folder": "~/.config/Antigravity-2", "plan": None, "sameAccountAs": None}
    ]

    api_js = """
    window.__r3 = {
      scanTicks: 0,
      obVer: 1,
      pairCalls: [],
      otpCalls: [],
    };
    api.connect_all_detected = async function () {
      return { ok: true, connected: [], skipped: [], failed: [] };
    };
    api.cloud_login = async function () { return { ok: true }; };
    api.sign_out = async function () { return { ok: true }; };
    api.get_settings_data = async function () {
      return { ok: false, error: "Temporary settings error" };
    };
    api.cloud_redeem_pairing_code = async function (code, comp) {
      window.__r3.pairCalls.push([code, comp]);
      return {
        ok: true,
        mode: "cloud",
        paired: true,
        passwordAuthenticated: false,
        account: { email: "paired@example.com", machineId: "m-pair" },
        computerName: comp || "Paired-PC",
        machines: [{ id: "m-pair", name: comp || "Paired-PC", isCurrent: true, online: true }],
        syncStarted: true
      };
    };
    api.cloud_register_verify = async function (email, code, comp) {
      window.__r3.otpCalls.push([email, code, comp]);
      return {
        ok: true,
        mode: "cloud",
        paired: false,
        passwordAuthenticated: true,
        account: { email: email, machineId: "m-otp" },
        computerName: comp || "OTP-PC",
        machines: [{ id: "m-otp", name: comp || "OTP-PC", isCurrent: true, online: true }],
        syncStarted: true
      };
    };
    api.get_setup_scan = async function () {
      window.__r3.scanTicks++;
      return {
        ok: true,
        lanes: [],
        usageOnly: [],
        notFound: [],
        consent: [],
        plans: { active: [], suggestions: [] },
        checkedAt: "2026-12-05T05:00:" + String(window.__r3.scanTicks).padStart(2, "0") + "Z",
        progress: {
          heartbeat: {
            uptimeSeconds: 100 + window.__r3.scanTicks,
            lastPassAgeSeconds: window.__r3.scanTicks
          },
          sources: [{ source: "codex_local", ageSeconds: window.__r3.scanTicks }]
        },
        sources: [],
        sourceDetails: {}
      };
    };
    const origGetOb = api.get_onboarding_data;
    api.get_onboarding_data = async function () {
      const base = await origGetOb();
      if (window.__r3.obVer > 1) {
        const clone = JSON.parse(JSON.stringify(base));
        clone.tools[0].detected = true;
        clone.tools[0].canConnect = true;
        return clone;
      }
      return base;
    };
    """

    probe_js = """
    await until(() => document.getElementById('obConnectAllBtn') && document.getElementById('obHubAccountUser'));
    const out = {};

    // Defect 6: manualOnly tool's detectedProfiles excluded from eligibleProfileCount / Connect all detected
    out.connectAllLabel = document.getElementById('obConnectAllBtn').textContent.trim();

    // Defect 3: changing scan.checkedAt AND scan.progress.heartbeat keeps onboardingSig identical and avoids DOM rebuild
    const sig1 = state.onboarding.sig;
    const node1 = document.getElementById('obHubAccountUser');
    await loadOnboarding();
    out.sigUnchangedOnProgressTick = state.onboarding.sig === sig1;
    out.sameNodeOnProgressTick = document.getElementById('obHubAccountUser') === node1;

    // Defect 1a: Typing into un-drafted #ob_cloudPairCodeInput, arming pendingRebuild, and Tabbing to #obHubSignInBtn preserves value
    setAccountAuthMode('pair');
    await until(() => document.getElementById('ob_cloudPairCodeInput') && document.getElementById('obHubSignInBtn'));
    const pairInput = document.getElementById('ob_cloudPairCodeInput');
    const pairBtn = document.getElementById('obHubSignInBtn');
    pairInput.focus();
    pairInput.value = 'K7M4-P9QX';
    pairInput.dispatchEvent(new Event('input', { bubbles: true }));
    window.__r3.obVer = 2;
    await loadOnboarding();
    out.pendingArmedForPair = state.onboarding.pendingRebuild === true;
    pairBtn.focus();
    await wait(30);
    out.pairValuePreservedOnTabToBtn = document.getElementById('ob_cloudPairCodeInput') === pairInput
      && document.getElementById('ob_cloudPairCodeInput').value === 'K7M4-P9QX';
    out.submitBtnRemainedFocused = document.activeElement === pairBtn;

    // Also blurring outside .h5-ob-account preserves dirty un-drafted pairing input
    pairBtn.blur();
    await wait(30);
    out.pairValuePreservedOnOuterBlur = document.getElementById('ob_cloudPairCodeInput') === pairInput
      && document.getElementById('ob_cloudPairCodeInput').value === 'K7M4-P9QX';

    // Defect 1b: Mouse click sequence (mousedown -> blur/focusout -> mouseup -> click) with pendingRebuild invokes cloud_redeem_pairing_code
    pairInput.focus();
    state.onboarding.pendingRebuild = true;
    pairBtn.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }));
    pairInput.blur();
    await wait(25);
    out.pairValueSurvivedMousedownBlur = document.getElementById('ob_cloudPairCodeInput') === pairInput
      && document.getElementById('ob_cloudPairCodeInput').value === 'K7M4-P9QX';
    pairBtn.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true }));
    pairBtn.click();
    await until(() => document.querySelector('#providerList .h5-ob-account [data-cloud-signed-in="1"]'));
    await wait(25);
    out.clickInvokedPairCode = window.__r3.pairCalls.length === 1 && window.__r3.pairCalls[0][0] === 'K7M4-P9QX';
    out.signedInAfterClickPair = !!document.querySelector('#providerList .h5-ob-account [data-cloud-signed-in="1"]')
      && state.onboarding.data.hubConnected === true
      && state.onboarding.data.hasOwnerSession === true
      && state.accountBusy === false;

    // Defect 4a: Pairing submitted via Enter inside #ob_cloudPairCodeInput immediately transitions to signed-in
    state.onboarding.data = Object.assign({}, state.onboarding.data, {
      hubConnected: false,
      hasOwnerSession: false,
      accountEmail: "",
      machines: [],
      syncState: null
    });
    state.settingsData = null;
    state.accountAuthMode = "pair";
    rebuildOnboarding({ force: true });
    await until(() => document.getElementById('ob_cloudPairCodeInput'));
    const pairInput2 = document.getElementById('ob_cloudPairCodeInput');
    pairInput2.focus();
    pairInput2.value = 'M9R2-X4QP';
    pairInput2.dispatchEvent(new Event('input', { bubbles: true }));
    pairInput2.form.requestSubmit();
    await until(() => document.querySelector('#providerList .h5-ob-account [data-cloud-signed-in="1"]'));
    await wait(25);
    const obTextAfterPairEnter = document.querySelector('#providerList .h5-ob-account').textContent;
    out.enterPairSucceeded = window.__r3.pairCalls.length === 2
      && window.__r3.pairCalls[1][0] === 'M9R2-X4QP'
      && state.accountBusy === false
      && !document.getElementById('obHubSignInBtn')
      && obTextAfterPairEnter.includes('paired@example.com');

    // Defect 4b: OTP verify submitted via Enter inside #ob_cloudVerifyCodeInput immediately transitions to signed-in
    state.onboarding.data = Object.assign({}, state.onboarding.data, {
      hubConnected: false,
      hasOwnerSession: false,
      accountEmail: "",
      machines: [],
      syncState: null
    });
    state.settingsData = null;
    state.accountAuthMode = "register";
    state.cloudOtpPending = true;
    state.cloudOtpEmail = "newuser@example.com";
    rebuildOnboarding({ force: true });
    await until(() => document.getElementById('ob_cloudVerifyCodeInput'));
    const otpInput = document.getElementById('ob_cloudVerifyCodeInput');
    otpInput.focus();
    otpInput.value = '654321';
    otpInput.dispatchEvent(new Event('input', { bubbles: true }));
    otpInput.form.requestSubmit();
    await until(() => document.querySelector('#providerList .h5-ob-account [data-cloud-signed-in="1"]'));
    await wait(25);
    const obTextAfterOtpEnter = document.querySelector('#providerList .h5-ob-account').textContent;
    out.enterOtpSucceeded = window.__r3.otpCalls.length === 1
      && window.__r3.otpCalls[0][0] === 'newuser@example.com'
      && window.__r3.otpCalls[0][1] === '654321'
      && state.accountBusy === false
      && state.cloudOtpPending === false
      && state.onboarding.data.hubConnected === true
      && !document.getElementById('obHubSignInBtn')
      && obTextAfterOtpEnter.includes('newuser@example.com');

    report(out);
    """

    html = build_page(
        pref="dark",
        report=empty_report(),
        onboarding=onboarding,
        api_js=api_js,
        probe=probe_js,
        extra_css=FAST,
    )
    res = probe(html, 440, tmp_path, height=960)
    assert res["connectAllLabel"] == "Connect all detected (1)"
    assert res["sigUnchangedOnProgressTick"] is True
    assert res["sameNodeOnProgressTick"] is True
    assert res["pendingArmedForPair"] is True
    assert res["pairValuePreservedOnTabToBtn"] is True
    assert res["submitBtnRemainedFocused"] is True
    assert res["pairValuePreservedOnOuterBlur"] is True
    assert res["pairValueSurvivedMousedownBlur"] is True
    assert res["clickInvokedPairCode"] is True
    assert res["signedInAfterClickPair"] is True
    assert res["enterPairSucceeded"] is True
    assert res["enterOtpSucceeded"] is True


@pytest.mark.browser
def test_browser_round3_cloud_delete_onboarding_reset_and_standalone_sync_diag(
    tmp_path: Path,
) -> None:
    from tests_spend.test_wealthfront_ui import (
        CHROME,
        FAST,
        build_page,
        demo_report,
        probe,
    )

    if not CHROME.is_file():
        pytest.skip(f"Chrome not installed at {CHROME}")

    rep = demo_report()
    settings_payload = {
        "ok": True,
        "hasOwnerSession": True,
        "hubMode": "cloud",
        "passwordAuthenticated": True,
        "accountEmail": "alice@example.com",
        "connections": [],
        "machines": [
            {"id": "m-desk", "name": "Office-PC", "isCurrent": True, "online": True}
        ],
        "setup": {
            "account": {"email": "alice@example.com", "machineId": "m-desk"},
            "spokeConfig": {
                "enabled": True,
                "hubConfigured": True,
                "hasOwnerSession": True,
                "hubMode": "cloud",
            },
        },
    }

    api_js = """
    window.__r3d = { deleteCalls: [], failSettings: false };
    api.cloud_login = async function () { return { ok: true }; };
    api.cloud_delete_account = async function (pw, confirm) {
      window.__r3d.deleteCalls.push([pw, confirm]);
      window.__r3d.failSettings = true;
      return { ok: true };
    };
    const origGetSettings = api.get_settings_data;
    api.get_settings_data = async function () {
      if (window.__r3d.failSettings) {
        return { ok: false, error: "Temporary refresh failure" };
      }
      return await origGetSettings();
    };
    """

    probe_js = """
    await until(() => document.querySelector('.provider-row'));
    const out = {};

    // Defect 2: cloudSubmitDeleteAccount resets pre-populated state.onboarding.data and renders signed-out card even when refreshSettingsData fails
    state.onboarding.data = {
      ok: true,
      hubConnected: true,
      hasOwnerSession: true,
      hubMode: "cloud",
      accountEmail: "alice@example.com",
      machines: [{ id: "m-desk", name: "Office-PC", isCurrent: true, online: true }],
      syncState: { status: "ok", code: null, message: null },
      setup: {
        account: { email: "alice@example.com", machineId: "m-desk" },
        spokeConfig: { enabled: true, hasOwnerSession: true, hubConfigured: true }
      }
    };
    await openSettings('computers');
    await until(() => document.querySelector('#h5AccountCard [data-cloud-signed-in="1"]'));
    cloudToggleDeleteAccount();
    await until(() => document.getElementById('cloudDeleteForm'));
    document.getElementById('cloudDeletePass').value = 'super-secret-password';
    document.getElementById('cloudDeleteConfirm').value = 'DELETE';
    await cloudSubmitDeleteAccount();
    await wait(30);

    out.deleteCalled = window.__r3d.deleteCalls.length === 1 && window.__r3d.deleteCalls[0][1] === 'DELETE';
    out.obHubReset = state.onboarding.data.hubConnected === false
      && state.onboarding.data.hasOwnerSession === false
      && state.onboarding.data.accountEmail === ""
      && Array.isArray(state.onboarding.data.machines)
      && state.onboarding.data.machines.length === 0
      && state.onboarding.data.syncState === null;
    out.deleteBusyCleared = state.cloudDeleteBusy === false && state.accountBusy === false;
    out.settingsRenderedSignedOut = !!document.querySelector('#h5AccountCard [data-cloud-signed-in="0"]')
      && !document.getElementById('cloudDeleteForm')
      && !!document.getElementById('hubAccountUser');

    closeSettings(false);

    // Defect 5: spoke lastSyncAt updates cachedSync, and standalone role:"local" report.sync nulls freshness.sync and clears Diagnostics "Hub sync ... ago"
    state.diagnosticsData = {
      freshness: {
        status: "warn",
        ingest: { lastPassSeconds: 0.9, lastPassAgeSeconds: 12 },
        sync: { failing: true, ageSeconds: 600, lastError: "hub_unreachable", pendingEvents: 3 },
        issues: [
          { kind: "sync", key: "hub", short: "Hub sync", state: "stale", severity: "warn", detail: "Hub sync stale" }
        ]
      },
      health: { ingest: [], quotas: [] }
    };
    state.diagnosticsOpen = true;
    renderDiagnosticsView();
    out.diagHadHubSyncBefore = document.getElementById('diagFreshnessNote').textContent.includes('Hub sync');

    // Healthy spoke report.sync with lastSyncAt (production key) updates cachedSync.lastSyncAt and lastSuccessAt
    renderReport(Object.assign({}, state.report, {
      warning: "",
      sync: {
        role: "spoke",
        lastSyncAt: "2026-12-05T05:10:00Z",
        lastError: null,
        pendingEvents: 0,
        nextRetrySeconds: null,
        circuitOpen: false,
        failing: false
      }
    }), false);
    out.spokeSyncedLastSyncAt = state.diagnosticsData.freshness.sync
      && state.diagnosticsData.freshness.sync.lastSyncAt === "2026-12-05T05:10:00Z"
      && state.diagnosticsData.freshness.sync.lastSuccessAt === "2026-12-05T05:10:00Z"
      && state.diagnosticsData.freshness.sync.failing === false;

    // Production standalone report.sync ({role:"local", ...}) nulls freshness.sync and removes "Hub sync ... ago" from Diagnostics
    state.diagnosticsData.freshness.issues = [
      { kind: "sync", key: "hub", short: "Hub sync", state: "stale", severity: "warn", detail: "Stale hub sync" }
    ];
    renderReport(Object.assign({}, state.report, {
      warning: "",
      sync: {
        role: "local",
        lastSyncAt: null,
        lastError: null,
        pendingEvents: 0,
        nextRetrySeconds: null,
        circuitOpen: false,
        failing: false
      }
    }), false);
    out.standaloneNulledFreshnessSync = state.diagnosticsData.freshness.sync === null;
    out.standaloneClearedHubIssues = state.diagnosticsData.freshness.issues.length === 0;
    out.diagNoHubSyncAfterStandalone = !document.getElementById('diagFreshnessNote').textContent.includes('Hub sync');

    report(out);
    """

    html = build_page(
        pref="dark",
        report=rep,
        init={"demo": False},
        settings=settings_payload,
        api_js=api_js,
        probe=probe_js,
        extra_css=FAST,
    )
    res = probe(html, 440, tmp_path, height=960)
    assert res["deleteCalled"] is True
    assert res["obHubReset"] is True
    assert res["deleteBusyCleared"] is True
    assert res["settingsRenderedSignedOut"] is True
    assert res["diagHadHubSyncBefore"] is True
    assert res["spokeSyncedLastSyncAt"] is True
    assert res["standaloneNulledFreshnessSync"] is True
    assert res["standaloneClearedHubIssues"] is True
    assert res["diagNoHubSyncAfterStandalone"] is True


# ---------------------------------------------------------------------------
# 8. Round 4 Audit 3 regression tests (Defects 2–6)
# ---------------------------------------------------------------------------


@pytest.mark.browser
def test_browser_round4_onboarding_pointer_click_expired_session_and_reset_busy(
    tmp_path: Path,
) -> None:
    from tests_spend.test_wealthfront_ui import (
        CHROME,
        FAST,
        build_page,
        empty_report,
        probe,
    )

    if not CHROME.is_file():
        pytest.skip(f"Chrome not installed at {CHROME}")

    onboarding = _build_eight_tool_onboarding()
    for t in onboarding["tools"]:
        t["detected"] = False
        t["active"] = False
        t["canConnect"] = False
        t["detectedProfiles"] = []
    onboarding["tools"][1]["detected"] = True
    onboarding["tools"][1]["canConnect"] = True

    settings_payload = {
        "ok": True,
        "hasOwnerSession": True,
        "hubMode": "cloud",
        "passwordAuthenticated": True,
        "accountEmail": "expired@example.com",
        "connections": [],
        "machines": [],
        "setup": {
            "account": {"email": "expired@example.com", "machineId": "m-old"},
            "spokeConfig": {
                "enabled": True,
                "hubConfigured": True,
                "hasOwnerSession": True,
                "hubMode": "cloud",
                "ownerSessionExpiresAt": "2020-01-01T00:00:00Z",
            },
        },
    }

    api_js = """
    window.__r4a = {
      connectAllCalls: 0,
      loginCalls: 0,
      pairCalls: 0,
      failSettings: false,
      resetReqResolve: null,
      resetConfirmResolve: null,
    };
    api.connect_all_detected = async function () {
      window.__r4a.connectAllCalls++;
      return { ok: true, connected: [], skipped: [], failed: [] };
    };
    api.cloud_login = async function (email, pass, comp) {
      window.__r4a.loginCalls++;
      return {
        ok: true,
        mode: "cloud",
        account: { email: email, machineId: "m-new" },
        computerName: comp || "New-PC",
        machines: [{ id: "m-new", name: comp || "New-PC", isCurrent: true, online: true }],
        syncStarted: true
      };
    };
    api.cloud_redeem_pairing_code = async function (code, comp) {
      window.__r4a.pairCalls++;
      return {
        ok: true,
        mode: "cloud",
        paired: true,
        passwordAuthenticated: false,
        ownerSessionExpiresAt: "2099-01-01T00:00:00Z",
        account: { email: "paired-fresh@example.com", machineId: "m-pair" },
        computerName: comp || "Pair-PC",
        machines: [{ id: "m-pair", name: comp || "Pair-PC", isCurrent: true, online: true }],
        syncStarted: true
      };
    };
    api.cloud_password_reset_request = function (email) {
      return new Promise((resolve) => {
        window.__r4a.resetReqResolve = resolve;
      });
    };
    api.cloud_password_reset_confirm = function (email, code, newPass, disc) {
      return new Promise((resolve) => {
        window.__r4a.resetConfirmResolve = resolve;
      });
    };
    api.sign_out = async function () { return { ok: true }; };
    const origGetSettings = api.get_settings_data;
    api.get_settings_data = async function () {
      if (window.__r4a.failSettings) {
        return { ok: false, error: "Temporary settings error" };
      }
      return await origGetSettings();
    };
    api.get_setup_scan = async function () {
      return {
        ok: true,
        lanes: [],
        usageOnly: [],
        notFound: [],
        consent: [],
        plans: { active: [], suggestions: [] },
        checkedAt: "2026-12-05T06:00:00Z",
        sources: [],
        sourceDetails: {}
      };
    };
    """

    probe_js = """
    await until(() => document.getElementById('obConnectAllBtn') && document.getElementById('obHubAccountUser'));
    const out = {};

    // Defect 2a: Clicking #obConnectAllBtn OUTSIDE .h5-ob-account while focused in #obHubAccountUser
    // with pendingRebuild=true MUST NOT detach the button before click fires connect_all_detected.
    const userInput = document.getElementById('obHubAccountUser');
    const connectBtn = document.getElementById('obConnectAllBtn');
    userInput.focus();
    state.onboarding.pendingRebuild = true;
    connectBtn.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }));
    userInput.blur();
    await wait(25);
    out.btnAliveAfterMousedownBlur = document.getElementById('obConnectAllBtn') === connectBtn
      && connectBtn.isConnected === true
      && state.onboarding.pointerInAccount === true;
    connectBtn.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true }));
    connectBtn.click();
    await until(() => window.__r4a.connectAllCalls === 1 && !state.onboarding.connectAllBusy && document.getElementById('obConnectAllBtn') && document.getElementById('obHubAccountUser'));
    await wait(20);
    out.connectAllFired = window.__r4a.connectAllCalls === 1;

    // Defect 2b: Stale pointerClearTimer from a previous mouseup is cancelled by a rapid second mousedown
    const userInput2 = document.getElementById('obHubAccountUser');
    const connectBtn2 = document.getElementById('obConnectAllBtn');
    userInput2.focus();
    state.onboarding.pendingRebuild = true;
    connectBtn2.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }));
    connectBtn2.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true }));
    // Synchronously start a second press BEFORE the 0ms timer from the first mouseup executes
    connectBtn2.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }));
    userInput2.blur();
    await wait(25);
    out.staleTimerCancelled = state.onboarding.pointerInAccount === true
      && document.getElementById('obConnectAllBtn') === connectBtn2
      && connectBtn2.isConnected === true;
    window.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true }));
    await wait(25);
    out.pendingFlushedAfterRelease = state.onboarding.pointerInAccount === false
      && state.onboarding.pendingRebuild === false;

    // Defect 6: Password-reset form reflects state.cloudResetBusy during in-place patch
    cloudTogglePasswordReset(true);
    await until(() => document.getElementById('ob_cloudResetEmailInput'));
    document.getElementById('ob_cloudResetEmailInput').value = 'reset@example.com';
    const reqPromise = cloudSubmitPasswordReset('onboarding');
    await wait(10);
    const resetFormReq = document.querySelector('#providerList .h5-ob-account form[data-cloud-ctx="onboarding"]');
    const reqBackBtn = resetFormReq.querySelector('.h5-actions button[type="button"]');
    const reqSubBtn = resetFormReq.querySelector('.h5-actions button[type="submit"]');
    out.resetReqBusyPatched = state.cloudResetBusy === true
      && reqSubBtn.disabled === true
      && reqSubBtn.textContent.trim() === 'Working…'
      && reqBackBtn.disabled === true;
    window.__r4a.resetReqResolve({ ok: false, code: 'CLOUD-503', error: 'Email temporarily busy' });
    await reqPromise;
    await wait(15);
    out.resetReqRestoredOnErr = state.cloudResetBusy === false
      && reqSubBtn.disabled === false
      && reqSubBtn.textContent.trim() === 'Send reset code'
      && reqBackBtn.disabled === false
      && resetFormReq.textContent.includes('CLOUD-503');

    // Also test confirm step busy & restore
    const reqPromise2 = cloudSubmitPasswordReset('onboarding');
    await wait(10);
    window.__r4a.resetReqResolve({ ok: true });
    await reqPromise2;
    await until(() => document.getElementById('ob_cloudResetCode'));
    document.getElementById('ob_cloudResetCode').value = '123456';
    document.getElementById('ob_cloudResetNewPass').value = 'new-valid-password-123';
    const confPromise = cloudSubmitPasswordReset('onboarding');
    await wait(10);
    const resetFormConf = document.querySelector('#providerList .h5-ob-account form[data-cloud-ctx="onboarding"]');
    const confBackBtn = resetFormConf.querySelector('.h5-actions button[type="button"]');
    const confSubBtn = resetFormConf.querySelector('.h5-actions button[type="submit"]');
    out.resetConfirmBusyPatched = state.cloudResetBusy === true
      && confSubBtn.disabled === true
      && confSubBtn.textContent.trim() === 'Working…'
      && confBackBtn.disabled === true;
    window.__r4a.resetConfirmResolve({ ok: false, code: 'AUTH-108', error: 'Invalid code' });
    await confPromise;
    await wait(15);
    out.resetConfirmRestoredOnErr = state.cloudResetBusy === false
      && confSubBtn.disabled === false
      && confSubBtn.textContent.trim() === 'Reset password'
      && confBackBtn.disabled === false
      && resetFormConf.textContent.includes('AUTH-108');
    cloudTogglePasswordReset(false);
    await until(() => document.getElementById('obHubAccountUser'));

    // Defect 3a: Expired ownerSessionExpiresAt in settingsData AND onboarding.data is cleared on re-sign-in
    // so Onboarding transitions cleanly into the signed-in card (even when get_settings_data fails)
    await refreshSettingsData();
    window.__r4a.failSettings = true;
    state.onboarding.data = Object.assign({}, state.onboarding.data, {
      hubConnected: true,
      hasOwnerSession: true,
      setup: {
        account: { email: 'expired@example.com', machineId: 'm-old' },
        spokeConfig: {
          enabled: true,
          hubConfigured: true,
          hasOwnerSession: true,
          hubMode: 'cloud',
          ownerSessionExpiresAt: '2020-01-01T00:00:00Z'
        }
      }
    });
    rebuildOnboarding({ force: true });
    await until(() => document.getElementById('obHubAccountUser'));
    out.expiredInitiallySignedOut = !!document.querySelector('#providerList .h5-ob-account [data-cloud-signed-in="0"]');

    document.getElementById('obHubAccountUser').value = 'renewed@example.com';
    document.getElementById('obHubAccountPass').value = 'valid-renew-password-123';
    document.getElementById('obHubAccountComp').value = 'Renew-PC';
    await submitHubAccount('onboarding');
    await until(() => document.querySelector('#providerList .h5-ob-account [data-cloud-signed-in="1"]'));
    await wait(25);
    out.resignInClearedSettingsExpiry = !('ownerSessionExpiresAt' in (state.settingsData.setup.spokeConfig || {}));
    out.resignInClearedObExpiry = !('ownerSessionExpiresAt' in (state.onboarding.data.setup.spokeConfig || {}));
    out.resignInRenderedSignedIn = !!document.querySelector('#providerList .h5-ob-account [data-cloud-signed-in="1"]')
      && document.querySelector('#providerList .h5-ob-account').textContent.includes('renewed@example.com');

    // Defect 3b: Pairing with expired ownerSessionExpiresAt replaces it with fresh expiry from response
    state.settingsData.setup.spokeConfig.ownerSessionExpiresAt = '2020-01-01T00:00:00Z';
    state.onboarding.data.setup.spokeConfig.ownerSessionExpiresAt = '2020-01-01T00:00:00Z';
    state.accountAuthMode = 'pair';
    rebuildOnboarding({ force: true });
    await until(() => document.getElementById('ob_cloudPairCodeInput'));
    document.getElementById('ob_cloudPairCodeInput').value = 'PAIR-CODE';
    await submitHubAccount('onboarding');
    await until(() => document.querySelector('#providerList .h5-ob-account [data-cloud-signed-in="1"]'));
    await wait(25);
    out.pairUpdatedSettingsExpiry = state.settingsData.setup.spokeConfig.ownerSessionExpiresAt === '2099-01-01T00:00:00Z';
    out.pairUpdatedObExpiry = state.onboarding.data.setup.spokeConfig.ownerSessionExpiresAt === '2099-01-01T00:00:00Z';
    out.pairRenderedSignedIn = !!document.querySelector('#providerList .h5-ob-account [data-cloud-signed-in="1"]')
      && document.querySelector('#providerList .h5-ob-account').textContent.includes('paired-fresh@example.com');

    report(out);
    """

    html = build_page(
        pref="dark",
        report=empty_report(),
        init={"demo": False},
        onboarding=onboarding,
        settings=settings_payload,
        api_js=api_js,
        probe=probe_js,
        extra_css=FAST,
    )
    res = probe(html, 440, tmp_path, height=960)
    assert res["btnAliveAfterMousedownBlur"] is True
    assert res["connectAllFired"] is True
    assert res["staleTimerCancelled"] is True
    assert res["pendingFlushedAfterRelease"] is True
    assert res["resetReqBusyPatched"] is True
    assert res["resetReqRestoredOnErr"] is True
    assert res["resetConfirmBusyPatched"] is True
    assert res["resetConfirmRestoredOnErr"] is True
    assert res["expiredInitiallySignedOut"] is True
    assert res["resignInClearedSettingsExpiry"] is True
    assert res["resignInClearedObExpiry"] is True
    assert res["resignInRenderedSignedIn"] is True
    assert res["pairUpdatedSettingsExpiry"] is True
    assert res["pairUpdatedObExpiry"] is True
    assert res["pairRenderedSignedIn"] is True


@pytest.mark.browser
def test_browser_round4_onboarding_signout_after_settings_and_delete_banner(
    tmp_path: Path,
) -> None:
    from tests_spend.test_wealthfront_ui import (
        CHROME,
        FAST,
        build_page,
        empty_report,
        probe,
    )

    if not CHROME.is_file():
        pytest.skip(f"Chrome not installed at {CHROME}")

    onboarding = _build_eight_tool_onboarding()
    onboarding["hubConnected"] = True
    onboarding["hasOwnerSession"] = True
    onboarding["hubMode"] = "cloud"
    onboarding["accountEmail"] = "alice@example.com"
    onboarding["machines"] = [
        {"id": "m-desk", "name": "Office-PC", "isCurrent": True, "online": True}
    ]

    settings_payload = {
        "ok": True,
        "hasOwnerSession": True,
        "hubMode": "cloud",
        "passwordAuthenticated": True,
        "accountEmail": "alice@example.com",
        "connections": [],
        "machines": [
            {"id": "m-desk", "name": "Office-PC", "isCurrent": True, "online": True}
        ],
        "setup": {
            "account": {"email": "alice@example.com", "machineId": "m-desk"},
            "spokeConfig": {
                "enabled": True,
                "hubConfigured": True,
                "hasOwnerSession": True,
                "hubMode": "cloud",
            },
        },
    }

    api_js = """
    window.__r4b = {
      signOutResolve: null,
      throwSettings: false,
    };
    api.cloud_login = async function () { return { ok: true }; };
    api.cloud_delete_account = async function (pw, confirm) {
      return {
        ok: false,
        code: "APP-901",
        error: "Type DELETE to permanently delete your cloud account."
      };
    };
    api.sign_out = function () {
      return new Promise((resolve) => {
        window.__r4b.signOutResolve = resolve;
      });
    };
    const origGetSettings = api.get_settings_data;
    api.get_settings_data = async function () {
      if (window.__r4b.throwSettings) {
        throw new Error("Transient refreshSettingsData exception");
      }
      return await origGetSettings();
    };
    api.get_setup_scan = async function () {
      return {
        ok: true,
        lanes: [],
        usageOnly: [],
        notFound: [],
        consent: [],
        plans: { active: [], suggestions: [] },
        checkedAt: "2026-12-05T06:00:00Z",
        sources: [],
        sourceDetails: {}
      };
    };
    """

    probe_js = """
    await until(() => document.getElementById('ob_h5SignOutBtn'));
    const out = {};

    // Defect 5: Delete-account "Type DELETE" APP-901 validation error NEVER renders "Restart service"
    await openSettings('computers');
    await until(() => document.getElementById('h5SignOutBtn') && document.getElementById('cloudDeleteToggleBtn'));
    cloudToggleDeleteAccount();
    await until(() => document.getElementById('cloudDeleteForm'));
    document.getElementById('cloudDeletePass').value = 'test-password-12345';
    document.getElementById('cloudDeleteConfirm').value = 'NOPE';
    await cloudSubmitDeleteAccount();
    await wait(20);
    const delErr = document.querySelector('#h5AccountCard [data-drawer-err="delete"]');
    out.deleteErrVisible = !!(delErr && delErr.textContent.includes('Type DELETE'));
    out.deleteErrNoRestartBtn = !(delErr && delErr.querySelector('[data-recovery-action="restart_service"]'));

    // Also verify h5RenderErrBanner guards directly
    const directTypeDel = h5RenderErrBanner({ code: 'APP-901', message: 'Type DELETE to confirm permanent account deletion.' });
    const directNoRestart = h5RenderErrBanner({ code: 'APP-901', message: 'Generic failure.' }, { allowRestart: false });
    const directRealApp901 = h5RenderErrBanner({ code: 'APP-901', message: 'Background service is down.' });
    out.directTypeDelNoRestart = !directTypeDel.includes('restart_service');
    out.directOptNoRestart = !directNoRestart.includes('restart_service');
    out.directRealApp901HasRestart = directRealApp901.includes('restart_service');

    cloudToggleDeleteAccount();
    await wait(15);

    // Defect 4: Close Settings -> Computers (leaving hidden #h5AccountCard & #h5SignOutBtn in #sheetBody),
    // then click #ob_h5SignOutBtn in Onboarding when sign_out() fails.
    closeSettings(false);
    await wait(20);
    out.hiddenSettingsCardStillInDom = !!document.getElementById('h5AccountCard') && !!document.getElementById('h5SignOutBtn');
    out.settingsClosed = state.settingsOpen === false;

    const obSignOutBtn = document.getElementById('ob_h5SignOutBtn');
    obSignOutBtn.click();
    await wait(15);
    const obSignOutBtnBusy = document.getElementById('ob_h5SignOutBtn');
    out.obBtnShowsBusy = state.signOutBusy === true
      && !!obSignOutBtnBusy
      && obSignOutBtnBusy.disabled === true
      && obSignOutBtnBusy.textContent.trim() === 'Signing out…';

    // Reject/fail sign_out -> error MUST render visibly in Onboarding, not get swallowed by hidden #h5AccountCard
    window.__r4b.signOutResolve({ ok: false, code: 'HUB-501', error: 'Hub sign-out failed.' });
    await until(() => state.signOutBusy === false);
    await wait(25);
    const obSignOutBtnAfterErr = document.getElementById('ob_h5SignOutBtn');
    const obErrBanner = document.querySelector('#providerList .h5-ob-account .h5-err');
    out.obBtnRestoredAfterErr = !!obSignOutBtnAfterErr
      && obSignOutBtnAfterErr.disabled === false
      && obSignOutBtnAfterErr.textContent.trim() === 'Sign out'
      && state.accountBusy === false;
    out.obErrRenderedVisibly = !!(obErrBanner
      && obErrBanner.textContent.includes('Hub sign-out failed.')
      && obErrBanner.textContent.includes('Error HUB-501'));

    // Also verify successful sign-out when refreshSettingsData throws does not overwrite success with error
    window.__r4b.throwSettings = true;
    obSignOutBtnAfterErr.click();
    await wait(15);
    window.__r4b.signOutResolve({ ok: true });
    await until(() => document.querySelector('#providerList .h5-ob-account [data-cloud-signed-in="0"]'));
    await wait(25);
    out.signOutCleanWhenRefreshThrows = state.signOutBusy === false
      && state.accountBusy === false
      && state.accountError === null
      && !!document.querySelector('#providerList .h5-ob-account [data-cloud-signed-in="0"]');

    report(out);
    """

    html = build_page(
        pref="dark",
        report=empty_report(),
        init={"demo": False},
        onboarding=onboarding,
        settings=settings_payload,
        api_js=api_js,
        probe=probe_js,
        extra_css=FAST,
    )
    res = probe(html, 440, tmp_path, height=960)
    assert res["deleteErrVisible"] is True
    assert res["deleteErrNoRestartBtn"] is True
    assert res["directTypeDelNoRestart"] is True
    assert res["directOptNoRestart"] is True
    assert res["directRealApp901HasRestart"] is True
    assert res["hiddenSettingsCardStillInDom"] is True
    assert res["settingsClosed"] is True
    assert res["obBtnShowsBusy"] is True
    assert res["obBtnRestoredAfterErr"] is True
    assert res["obErrRenderedVisibly"] is True
    assert res["signOutCleanWhenRefreshThrows"] is True


# ---------------------------------------------------------------------------
# 9. Round 5 Audit 2 regression tests (All 7 UI/Onboarding defects)
# ---------------------------------------------------------------------------


@pytest.mark.browser
def test_browser_round5_guarded_computers_and_sync_fallbacks_and_machine_removal_sync(
    tmp_path: Path,
) -> None:
    from tests_spend.test_wealthfront_ui import (
        CHROME,
        FAST,
        build_page,
        empty_report,
        probe,
    )

    if not CHROME.is_file():
        pytest.skip(f"Chrome not installed at {CHROME}")

    onboarding = _build_eight_tool_onboarding()
    onboarding["hubConnected"] = True
    onboarding["hasOwnerSession"] = True
    onboarding["hubMode"] = "cloud"
    onboarding["accountEmail"] = "alice@example.com"
    onboarding["machines"] = [
        {"id": "m-desk", "name": "Office-PC", "isCurrent": True, "online": True},
        {"id": "m-lap", "name": "Laptop-2", "isCurrent": False, "online": True},
        {"id": "m-mac", "name": "Mac-Mini", "isCurrent": False, "online": False},
    ]

    settings_payload = {
        "ok": True,
        "hasOwnerSession": True,
        "hubMode": "cloud",
        "passwordAuthenticated": True,
        "accountEmail": "alice@example.com",
        "connections": [
            {
                "source": "openrouter",
                "name": "OpenRouter balance",
                "kind": "api",
                "state": "not_connected",
                "detail": "Not connected",
                "revision": 1,
                "credentialHelp": "Paste OpenRouter key",
                "profiles": [{"key": "default", "state": "not_connected", "revision": 1}],
                "detected": [],
            }
        ],
        "machines": [
            {"id": "m-desk", "name": "Office-PC", "isCurrent": True, "online": True},
            {"id": "m-lap", "name": "Laptop-2", "isCurrent": False, "online": True},
            {"id": "m-mac", "name": "Mac-Mini", "isCurrent": False, "online": False},
        ],
        "setup": {
            "account": {"email": "alice@example.com", "machineId": "m-desk"},
            "spokeConfig": {
                "enabled": True,
                "hubConfigured": True,
                "hasOwnerSession": True,
                "hubMode": "cloud",
            },
        },
    }

    api_js = """
    window.__r5a = {
      pairResolve: null,
      syncResolve: null,
      pwResolve: null,
      removeResolve: null,
    };
    api.cloud_login = async function () { return { ok: true }; };
    api.cloud_create_pairing_code = function () {
      return new Promise((resolve) => { window.__r5a.pairResolve = resolve; });
    };
    api.trigger_sync = function () {
      return new Promise((resolve) => { window.__r5a.syncResolve = resolve; });
    };
    api.change_password = function () {
      return new Promise((resolve) => { window.__r5a.pwResolve = resolve; });
    };
    api.remove_computer = function () {
      return new Promise((resolve) => { window.__r5a.removeResolve = resolve; });
    };
    api.get_setup_scan = async function () {
      return {
        ok: true,
        lanes: [],
        usageOnly: [],
        notFound: [],
        consent: [],
        plans: { active: [], suggestions: [] },
        checkedAt: "2026-12-05T06:00:00Z",
        sources: [],
        sourceDetails: {}
      };
    };
    """

    probe_js = """
    await until(() => document.querySelector('#providerList .h5-ob-account [data-cloud-signed-in="1"]'));
    const out = {};

    // Wrap renderSettingsBody to count unintended repaints
    window.__r5RenderCount = 0;
    const origRenderSettingsBody = renderSettingsBody;
    renderSettingsBody = function () {
      window.__r5RenderCount++;
      return origRenderSettingsBody.apply(this, arguments);
    };

    // Defect 6 (LOW #3): Removing a computer in Settings -> Computers mirrors updated machines onto
    // state.onboarding.data.machines, updates sig, and rebuilds Onboarding mounted behind Settings
    out.obHadLaptopBeforeRemove = document.querySelector('#providerList .h5-ob-account').textContent.includes('Laptop-2');
    await openSettings('computers');
    await until(() => document.querySelector('#h5AccountCard [data-h5-remove-ask="m-lap"]'));
    const remPromise1 = h5ConfirmRemoveComputer('m-lap');
    await wait(10);
    window.__r5a.removeResolve({
      ok: true,
      machines: [
        { id: "m-desk", name: "Office-PC", isCurrent: true, online: true },
        { id: "m-mac", name: "Mac-Mini", isCurrent: false, online: false }
      ]
    });
    await remPromise1;
    await wait(20);
    const obTextAfterRem = document.querySelector('#providerList .h5-ob-account').textContent;
    out.obMachinesSynced = Array.isArray(state.onboarding.data.machines)
      && state.onboarding.data.machines.map(m => m.id).join(',') === 'm-desk,m-mac';
    out.obSigSynced = state.onboarding.sig === onboardingSig(state.onboarding.data);
    out.obDomDroppedLaptop = !obTextAfterRem.includes('Laptop-2') && obTextAfterRem.includes('Office-PC');

    // Defect 1a (MEDIUM #1): Async Computers RPCs (cloudGeneratePairingCode, h11TriggerSync,
    // h5SubmitChangePassword, h5ConfirmRemoveComputer) resolving after switching to Settings -> Sources
    // MUST NOT call renderSettingsBody() or wipe unsaved text in #srcInput_openrouter
    const pairPromise = cloudGeneratePairingCode();
    await wait(10);
    const syncPromise1 = h11TriggerSync();
    await wait(10);
    h5ToggleChangePassword();
    await until(() => document.getElementById('h5CurPass'));
    document.getElementById('h5CurPass').value = 'old-valid-pass-123';
    document.getElementById('h5NewPass').value = 'new-valid-pass-456';
    document.getElementById('h5ConfirmPass').value = 'new-valid-pass-456';
    const pwPromise = h5SubmitChangePassword();
    await wait(10);
    const remPromise2 = h5ConfirmRemoveComputer('m-mac');
    await wait(10);

    // Switch to Sources tab and type unsaved key into #srcInput_openrouter
    setSettingsTab('sources');
    await until(() => document.getElementById('cfg_openrouter'));
    document.getElementById('cfg_openrouter').click();
    await until(() => document.getElementById('srcInput_openrouter'));
    const srcInp = document.getElementById('srcInput_openrouter');
    srcInp.value = 'sk-or-unsaved-draft-999';
    const rendersBeforeSourcesResolve = window.__r5RenderCount;

    window.__r5a.pairResolve({ ok: true, code: 'ABCD-1234' });
    await pairPromise;
    window.__r5a.syncResolve({ ok: true, triggeredAt: '2026-12-05T06:30:00Z' });
    await syncPromise1;
    window.__r5a.pwResolve({ ok: true });
    await pwPromise;
    window.__r5a.removeResolve({
      ok: true,
      machines: [{ id: "m-desk", name: "Office-PC", isCurrent: true, online: true }]
    });
    await remPromise2;
    await wait(25);

    out.sourcesNotRepainted = window.__r5RenderCount === rendersBeforeSourcesResolve;
    out.srcInputSameNode = document.getElementById('srcInput_openrouter') === srcInp;
    out.srcInputValuePreserved = document.getElementById('srcInput_openrouter').value === 'sk-or-unsaved-draft-999';

    // Also verify h11TriggerSync starting AND failing while already on Sources never repaints Sources
    const syncPromiseSources = h11TriggerSync();
    await wait(10);
    window.__r5a.syncResolve({ ok: false, code: 'SYNC-201', error: 'Transient error' });
    await syncPromiseSources;
    await wait(20);
    out.syncErrOnSourcesNotRepainted = window.__r5RenderCount === rendersBeforeSourcesResolve
      && document.getElementById('srcInput_openrouter') === srcInp
      && document.getElementById('srcInput_openrouter').value === 'sk-or-unsaved-draft-999';

    // Defect 1b (MEDIUM #1): Async cloudGeneratePairingCode & h11TriggerSync resolving after closing Settings
    // MUST NOT call renderSettingsBody() or mutate closed #sheetBody
    setSettingsTab('computers');
    await until(() => document.getElementById('cloudAddComputerBtn') && document.getElementById('h11SyncSlot'));
    const pairPromiseClosed = cloudGeneratePairingCode();
    await wait(10);
    const syncPromiseClosed = h11TriggerSync();
    await wait(10);
    closeSettings(false);
    await wait(15);
    const rendersAfterClose = window.__r5RenderCount;
    const closedSheetHtml = document.getElementById('sheetBody').innerHTML;

    window.__r5a.pairResolve({ ok: true, code: 'WXYZ-9999' });
    await pairPromiseClosed;
    window.__r5a.syncResolve({ ok: true, triggeredAt: '2026-12-05T06:35:00Z' });
    await syncPromiseClosed;
    await wait(20);

    out.closedSettingsNotRepainted = window.__r5RenderCount === rendersAfterClose;
    out.closedSheetBodyUnchanged = document.getElementById('sheetBody').innerHTML === closedSheetHtml;

    report(out);
    """

    html = build_page(
        pref="dark",
        report=empty_report(),
        init={"demo": False},
        onboarding=onboarding,
        settings=settings_payload,
        api_js=api_js,
        probe=probe_js,
        extra_css=FAST,
    )
    res = probe(html, 440, tmp_path, height=960)
    assert res["obHadLaptopBeforeRemove"] is True
    assert res["obMachinesSynced"] is True
    assert res["obSigSynced"] is True
    assert res["obDomDroppedLaptop"] is True
    assert res["sourcesNotRepainted"] is True
    assert res["srcInputSameNode"] is True
    assert res["srcInputValuePreserved"] is True
    assert res["syncErrOnSourcesNotRepainted"] is True
    assert res["closedSettingsNotRepainted"] is True
    assert res["closedSheetBodyUnchanged"] is True


@pytest.mark.browser
def test_browser_round5_right_click_pointer_guard_forced_actions_draft_preservation_and_low_fixes(
    tmp_path: Path,
) -> None:
    from tests_spend.test_wealthfront_ui import (
        CHROME,
        FAST,
        build_page,
        empty_report,
        probe,
    )

    if not CHROME.is_file():
        pytest.skip(f"Chrome not installed at {CHROME}")

    onboarding = _build_eight_tool_onboarding()
    onboarding["hubConnected"] = True
    onboarding["hasOwnerSession"] = True
    onboarding["hubMode"] = "cloud"
    onboarding["accountEmail"] = "expired-boot@example.com"
    onboarding["setup"] = {
        "account": {"email": "expired-boot@example.com", "machineId": "m-exp"},
        "spokeConfig": {
            "enabled": True,
            "hubConfigured": True,
            "hasOwnerSession": True,
            "hubMode": "cloud",
            "ownerSessionExpiresAt": "2020-01-01T00:00:00Z",
        },
    }
    onboarding["apiSources"] = [
        {
            "source": "openrouter",
            "name": "OpenRouter",
            "brand": "openrouter",
            "connected": False,
            "revision": 1,
            "credentialHelp": "Paste OpenRouter API key",
        }
    ]

    api_js = """
    window.__r5b = {
      scanCalls: 0,
      deferCalls: 0,
      verifyResolve: null,
    };
    api.cloud_login = async function () { return { ok: true }; };
    api.cloud_register_start = async function (email, pass) {
      return { ok: true, email: email };
    };
    api.cloud_register_verify = function (email, code, comp) {
      return new Promise((resolve) => { window.__r5b.verifyResolve = resolve; });
    };
    api.run_setup_scan = async function () {
      window.__r5b.scanCalls++;
      return { ok: true, started: "2026-12-05T06:40:00Z" };
    };
    api.defer_onboarding = async function () {
      window.__r5b.deferCalls++;
      return { ok: true };
    };
    api.get_setup_scan = async function () {
      return {
        ok: true,
        lanes: [],
        usageOnly: [],
        notFound: [],
        consent: [],
        plans: {
          active: [],
          suggestions: [{
            lane: "codex",
            tool_key: "codex",
            name: "ChatGPT Plus",
            amount_usd: 20,
            cadence: "monthly",
            basis: "Detected from Codex meter"
          }]
        },
        checkedAt: "2026-12-05T06:00:00Z",
        sources: [],
        sourceDetails: {}
      };
    };
    """

    probe_js = """
    await until(() => document.querySelector('#providerList .h5-ob-account') && document.querySelector('[data-ob-toggle="openrouter"]'));
    const out = {};

    // Defect 4 (LOW #1): On initial Onboarding boot before Settings is loaded (settingsData.setup.spokeConfig absent/empty),
    // h5AccountContextData() falls back to obData.setup.spokeConfig so expired ownerSessionExpiresAt
    // evaluates signedIn=false and renders the signed-out card.
    const initSpoke = state.settingsData && state.settingsData.setup && state.settingsData.setup.spokeConfig;
    out.settingsSpokeInitiallyEmpty = !initSpoke || Object.keys(initSpoke).length === 0;
    out.expiredOnBootSignedOut = h5AccountContextData().signedIn === false
      && !!document.querySelector('#providerList .h5-ob-account [data-cloud-signed-in="0"]');
    state.settingsData.setup.spokeConfig = {};
    out.emptySpokeFallsBackToOb = h5AccountContextData().signedIn === false;

    // Defect 7 (LOW #4): Window resize resyncs .h5-seg-thumb inside #providerList .h5-ob-account
    // (even though #onboardingPanel does not exist in DOM)
    out.noLegacyOnboardingPanel = document.getElementById('onboardingPanel') === null;
    const obSegThumb = document.querySelector('#providerList .h5-ob-account .h5-seg .h5-seg-thumb');
    obSegThumb.style.width = '';
    obSegThumb.style.transform = '';
    window.dispatchEvent(new Event('resize'));
    await wait(60);
    out.resizeSyncedObSegThumb = !!obSegThumb.style.width
      && obSegThumb.style.transform.includes('translate3d(');

    // Defect 2 (MEDIUM #2): Right-click (button: 2, pointerdown + mousedown + contextmenu, NO mouseup)
    // inside #providerList MUST NOT leave state.onboarding.pointerInAccount stuck true, and Escape/rebuilds work immediately
    document.querySelector('[data-ob-toggle="openrouter"]').click();
    await until(() => document.getElementById('obPanel_openrouter') && !document.getElementById('obPanel_openrouter').hidden);
    const listTarget = document.querySelector('#providerList .h5-ob-account');
    listTarget.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, button: 2 }));
    listTarget.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, button: 2 }));
    listTarget.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, button: 2 }));
    out.pointerNotStuckOnRightClick = state.onboarding.pointerInAccount === false;

    // Non-forced rebuildOnboarding works immediately after right-click (not deferred)
    state.onboarding.pendingRebuild = false;
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    await wait(15);
    out.escapeWorkedAfterRightClick = state.onboarding.expanded === null
      && document.getElementById('obPanel_openrouter').hidden === true;

    // Also verify primary press followed by dragend (no mouseup) clears pointerInAccount
    const listTarget2 = document.querySelector('#providerList .h5-ob-account');
    listTarget2.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, button: 0 }));
    out.primaryPressSetPointer = state.onboarding.pointerInAccount === true;
    window.dispatchEvent(new Event('dragend', { bubbles: true }));
    await wait(15);
    out.dragendClearedPointer = state.onboarding.pointerInAccount === false;

    // Primary press followed by contextmenu (macOS Ctrl-click, no mouseup) clears pointerInAccount
    listTarget2.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, button: 0 }));
    window.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true }));
    await wait(15);
    out.contextmenuClearedPointer = state.onboarding.pointerInAccount === false;

    // Defect 3 (MEDIUM #3): Type pairing code into dirty undrafted #ob_cloudPairCodeInput,
    // verify non-forced background rebuilds are STILL deferred, while explicit user actions
    // ([data-ob-toggle], Escape, [data-ob-plan-dismiss], [data-ob-scan], [data-ob-defer])
    // execute visibly immediately AND preserve #ob_cloudPairCodeInput.value!
    setAccountAuthMode('pair');
    await until(() => document.getElementById('ob_cloudPairCodeInput'));
    const pairInp = document.getElementById('ob_cloudPairCodeInput');
    pairInp.value = 'K7M4-P9QX';
    pairInp.dispatchEvent(new Event('input', { bubbles: true }));
    out.pairDirtyFlagged = pairInp.dataset.obDirty === '1';

    // Background non-forced rebuild MUST still be deferred while dirty undrafted input exists
    rebuildOnboarding();
    out.bgPollStillDeferred = state.onboarding.pendingRebuild === true
      && document.getElementById('ob_cloudPairCodeInput') === pairInp;

    // Click [data-ob-toggle="openrouter"] ("Add key") -> executes immediately AND preserves pair code
    document.querySelector('[data-ob-toggle="openrouter"]').click();
    await wait(20);
    const panelAfterToggle = document.getElementById('obPanel_openrouter');
    const pairAfterToggle = document.getElementById('ob_cloudPairCodeInput');
    out.toggleExecutedWithDirtyPair = state.onboarding.expanded === 'openrouter'
      && !!panelAfterToggle && panelAfterToggle.hidden === false;
    out.pairPreservedAfterToggle = !!pairAfterToggle
      && pairAfterToggle.value === 'K7M4-P9QX'
      && pairAfterToggle.dataset.obDirty === '1';

    // Escape closes expanded API panel immediately AND preserves pair code
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    await wait(20);
    out.escapeClosedWithDirtyPair = state.onboarding.expanded === null
      && document.getElementById('obPanel_openrouter').hidden === true
      && document.getElementById('ob_cloudPairCodeInput').value === 'K7M4-P9QX';

    // Click [data-ob-plan-dismiss="codex"] -> removes plan card immediately AND preserves pair code
    out.planCardPresentBeforeDismiss = !!document.querySelector('[data-ob-plan-lane="codex"]');
    document.querySelector('[data-ob-plan-dismiss="codex"]').click();
    await wait(20);
    const pairAfterDismiss = document.getElementById('ob_cloudPairCodeInput');
    out.planDismissedWithDirtyPair = !document.querySelector('[data-ob-plan-lane="codex"]');
    out.pairPreservedAfterDismiss = !!pairAfterDismiss
      && pairAfterDismiss.value === 'K7M4-P9QX'
      && pairAfterDismiss.dataset.obDirty === '1';

    // Explicit [data-ob-scan] and [data-ob-defer] also execute visibly AND preserve pair code
    document.querySelector('[data-ob-scan]').click();
    await wait(30);
    out.scanRanWithDirtyPair = window.__r5b.scanCalls === 1
      && document.getElementById('ob_cloudPairCodeInput').value === 'K7M4-P9QX';
    document.querySelector('[data-ob-defer]').click();
    await wait(30);
    out.deferRanWithDirtyPair = window.__r5b.deferCalls === 1
      && (document.getElementById('obScanStatus')?.textContent || '').includes('Setup paused')
      && document.getElementById('ob_cloudPairCodeInput').value === 'K7M4-P9QX';

    // Defect 5 (LOW #2): OTP "Back" button disabled during state.accountBusy & cloudCancelOtpStep() guarded
    setAccountAuthMode('register');
    await until(() => document.getElementById('obHubAccountUser'));
    document.getElementById('obHubAccountUser').value = 'newuser@example.com';
    document.getElementById('obHubAccountPass').value = 'valid-long-password-123';
    await submitHubAccount('onboarding');
    await until(() => document.getElementById('ob_cloudVerifyCodeInput'));
    document.getElementById('ob_cloudVerifyCodeInput').value = '654321';

    const verifyPromise = submitHubAccount('onboarding');
    await wait(15);
    const otpBackBusy = document.querySelector('#providerList .h5-ob-account button[onclick*="cloudCancelOtpStep"]');
    out.otpBackDisabledWhileBusy = state.accountBusy === true && !!otpBackBusy && otpBackBusy.disabled === true;
    // Direct call to cloudCancelOtpStep() while busy MUST be a no-op
    cloudCancelOtpStep();
    out.cancelOtpGuardedWhileBusy = state.cloudOtpPending === true;

    window.__r5b.verifyResolve({ ok: false, code: 'AUTH-108', error: 'Invalid verification code' });
    await verifyPromise;
    await wait(15);
    const otpBackAfterErr = document.querySelector('#providerList .h5-ob-account button[onclick*="cloudCancelOtpStep"]');
    out.otpBackReenabledAfterErr = state.accountBusy === false && !!otpBackAfterErr && otpBackAfterErr.disabled === false;
    cloudCancelOtpStep();
    await wait(15);
    out.cancelOtpWorksWhenIdle = state.cloudOtpPending === false && !!document.getElementById('obHubAccountUser');

    report(out);
    """

    html = build_page(
        pref="dark",
        report=empty_report(),
        init={"demo": False},
        onboarding=onboarding,
        api_js=api_js,
        probe=probe_js,
        extra_css=FAST,
    )
    res = probe(html, 440, tmp_path, height=960)
    assert res["settingsSpokeInitiallyEmpty"] is True
    assert res["expiredOnBootSignedOut"] is True
    assert res["emptySpokeFallsBackToOb"] is True
    assert res["noLegacyOnboardingPanel"] is True
    assert res["resizeSyncedObSegThumb"] is True
    assert res["pointerNotStuckOnRightClick"] is True
    assert res["escapeWorkedAfterRightClick"] is True
    assert res["primaryPressSetPointer"] is True
    assert res["dragendClearedPointer"] is True
    assert res["contextmenuClearedPointer"] is True
    assert res["pairDirtyFlagged"] is True
    assert res["bgPollStillDeferred"] is True
    assert res["toggleExecutedWithDirtyPair"] is True
    assert res["pairPreservedAfterToggle"] is True
    assert res["escapeClosedWithDirtyPair"] is True
    assert res["planCardPresentBeforeDismiss"] is True
    assert res["planDismissedWithDirtyPair"] is True
    assert res["pairPreservedAfterDismiss"] is True
    assert res["scanRanWithDirtyPair"] is True
    assert res["deferRanWithDirtyPair"] is True
    assert res["otpBackDisabledWhileBusy"] is True
    assert res["cancelOtpGuardedWhileBusy"] is True
    assert res["otpBackReenabledAfterErr"] is True
    assert res["cancelOtpWorksWhenIdle"] is True


# ---------------------------------------------------------------------------
# 10. Round 6 Audit 2 regression tests (All 6 UI/Onboarding live-Chrome fixes)
# ---------------------------------------------------------------------------


@pytest.mark.browser
def test_browser_round6_onboarding_connect_race_and_escape_guard(
    tmp_path: Path,
) -> None:
    from tests_spend.test_wealthfront_ui import (
        CHROME,
        FAST,
        build_page,
        empty_report,
        probe,
    )

    if not CHROME.is_file():
        pytest.skip(f"Chrome not installed at {CHROME}")

    onboarding = _build_eight_tool_onboarding()
    onboarding["hubConnected"] = False
    onboarding["hasOwnerSession"] = False
    onboarding["hubMode"] = "cloud"
    onboarding["apiSources"] = [
        {
            "source": "openrouter",
            "name": "OpenRouter",
            "brand": "openrouter",
            "connected": False,
            "revision": 1,
            "credentialHelp": "Paste OpenRouter API key",
        },
        {
            "source": "deepseek",
            "name": "DeepSeek",
            "brand": "deepseek",
            "connected": False,
            "revision": 1,
            "credentialHelp": "Paste DeepSeek API key",
        },
    ]

    api_js = """
    window.__r6a = {
      connectedApis: {},
      connectedTools: {},
      fetchUsageMode: "empty",
      deferOnboardingFetch: false,
      pendingObResolvers: [],
      obFetchCalls: 0,
    };
    api.cloud_login = async function () { return { ok: true }; };
    api.connect_source = async function (source, isApi, cred, rev) {
      if (isApi) window.__r6a.connectedApis[source] = true;
      else window.__r6a.connectedTools[source] = true;
      return { ok: true };
    };
    api.connect_all_detected = async function () {
      window.__r6a.connectedTools["codex_local"] = true;
      return { ok: true, connected: ["codex_local"], failed: [] };
    };
    api.fetch_usage = async function () {
      if (window.__r6a.fetchUsageMode === "fail") {
        return { ok: false, code: "APP-901", error: "Service unavailable" };
      }
      return {
        ok: true,
        report: {
          scope: "local",
          period: "today",
          total: { valueUsd: 0, tokens: 0, complete: true },
          series: [],
          tools: [],
          providers: [],
          machines: []
        }
      };
    };
    const origGetOnboarding = api.get_onboarding_data;
    api.get_onboarding_data = function () {
      window.__r6a.obFetchCalls++;
      const buildNext = async () => {
        const base = JSON.parse(JSON.stringify(await origGetOnboarding()));
        base.apiSources = (base.apiSources || []).map(a =>
          Object.assign({}, a, { connected: !!window.__r6a.connectedApis[a.source] })
        );
        base.tools = (base.tools || []).map(t =>
          window.__r6a.connectedTools[t.source]
            ? Object.assign({}, t, { active: true, canConnect: false })
            : t
        );
        return base;
      };
      if (window.__r6a.deferOnboardingFetch) {
        return new Promise((resolve) => {
          window.__r6a.pendingObResolvers.push(async () => resolve(await buildNext()));
        });
      }
      return buildNext();
    };
    api.get_setup_scan = async function () {
      return {
        ok: true,
        lanes: [],
        usageOnly: [],
        notFound: [],
        consent: [],
        plans: { active: [], suggestions: [] },
        checkedAt: "2026-12-05T07:00:00Z",
        sources: [],
        sourceDetails: {}
      };
    };
    """

    probe_js = """
    await until(() => document.querySelector('#providerList .h5-ob-account') && document.querySelector('[data-ob-toggle="openrouter"]'));
    const out = {};

    // Track whether .ob-loading is EVER painted inside #providerList during our interactions
    window.__r6SawSpinner = false;
    const obs = new MutationObserver(() => {
      if (document.querySelector('#providerList .ob-loading')) {
        window.__r6SawSpinner = true;
      }
    });
    obs.observe(document.getElementById('providerList'), { childList: true, subtree: true });

    // Set dirty undrafted #ob_cloudPairCodeInput
    setAccountAuthMode('pair');
    await until(() => document.getElementById('ob_cloudPairCodeInput'));
    const pairEl = document.getElementById('ob_cloudPairCodeInput');
    pairEl.value = 'K7M4-P9QX';
    pairEl.dispatchEvent(new Event('input', { bubbles: true }));

    // Defect 1 Path A: connectOnboardingSource('openrouter') with fetch_usage returning 0 providers
    // and get_onboarding_data delayed in flight MUST await ob.fetchPromise, never flash .ob-loading,
    // preserve dirty #ob_cloudPairCodeInput, and show OpenRouter as Connected.
    document.querySelector('[data-ob-toggle="openrouter"]').click();
    await until(() => document.getElementById('obKey_openrouter'));
    document.getElementById('obKey_openrouter').value = 'sk-or-test-key-123';
    window.__r6a.fetchUsageMode = 'empty';
    window.__r6a.deferOnboardingFetch = true;
    const connAPromise = connectOnboardingSource('openrouter');
    await until(() => window.__r6a.pendingObResolvers.length >= 1);
    await wait(25);
    out.pathAAwaitsInFlightFetch = state.onboarding.fetching === true
      && !!document.querySelector('#providerList .h5-ob-account')
      && !document.querySelector('#providerList .ob-loading')
      && document.getElementById('ob_cloudPairCodeInput')?.value === 'K7M4-P9QX';

    // Resolve delayed get_onboarding_data -> connectOnboardingSource finishes cleanly
    window.__r6a.deferOnboardingFetch = false;
    while (window.__r6a.pendingObResolvers.length) {
      await window.__r6a.pendingObResolvers.shift()();
    }
    await connAPromise;
    await wait(20);
    out.pathAStatusReady = state.onboarding.status === 'ready';
    out.pathANoSpinner = !document.querySelector('#providerList .ob-loading');
    out.pathAPairPreserved = document.getElementById('ob_cloudPairCodeInput')?.value === 'K7M4-P9QX'
      && document.getElementById('ob_cloudPairCodeInput')?.dataset.obDirty === '1';
    out.pathAOpenRouterConnected = !document.querySelector('[data-ob-toggle="openrouter"]')
      && document.getElementById('providerList').textContent.includes('Connected');

    // Defect 1 Path B: fetch_usage FAILING during connectOnboardingSource('deepseek') MUST NOT
    // strand .ob-loading; it awaits loadOnboarding(), stays ready, and preserves dirty pair code.
    document.querySelector('[data-ob-toggle="deepseek"]').click();
    await until(() => document.getElementById('obKey_deepseek'));
    document.getElementById('obKey_deepseek').value = 'sk-ds-test-key-456';
    window.__r6a.fetchUsageMode = 'fail';
    window.__r6a.deferOnboardingFetch = false;
    await connectOnboardingSource('deepseek');
    await wait(25);
    out.pathBStatusReady = state.onboarding.status === 'ready' && state.onboarding.fetching === false;
    out.pathBNoStrandedSpinner = !document.querySelector('#providerList .ob-loading')
      && !!document.querySelector('#providerList .h5-ob-account');
    out.pathBPairPreserved = document.getElementById('ob_cloudPairCodeInput')?.value === 'K7M4-P9QX';
    out.pathBDeepSeekConnected = !document.querySelector('[data-ob-toggle="deepseek"]');

    // Defect 1 concurrent in-flight loadOnboarding + connectAllDetectedTools:
    // Start a stale background loadOnboarding(), then run connectAllDetectedTools() while it is in flight.
    // loadOnboarding() MUST await the in-flight promise AND kick off a fresh post-connect fetch.
    window.__r6a.fetchUsageMode = 'empty';
    window.__r6a.deferOnboardingFetch = true;
    const staleBgPromise = loadOnboarding();
    await until(() => window.__r6a.pendingObResolvers.length === 1);
    const connectAllPromise = connectAllDetectedTools();
    await wait(20);
    // Resolve stale background fetch first; fresh post-connect fetch should then be queued
    window.__r6a.deferOnboardingFetch = false;
    await window.__r6a.pendingObResolvers.shift()();
    await staleBgPromise;
    await connectAllPromise;
    await wait(25);
    const codexTool = (state.onboarding.data.tools || []).find(t => t.source === 'codex_local');
    out.connectAllGotFreshData = !!(codexTool && codexTool.active === true)
      && state.onboarding.status === 'ready'
      && document.getElementById('ob_cloudPairCodeInput')?.value === 'K7M4-P9QX';
    out.neverSawLoadingSpinner = window.__r6SawSpinner === false;
    obs.disconnect();

    // Defect 6 (LOW #6): Live provider cards clear state.onboarding.expanded AND Escape never overwrites live provider cards
    state.onboarding.expanded = 'openrouter';
    renderReport({
      scope: 'local',
      period: 'today',
      total: { valueUsd: 12.5, tokens: 50000, complete: true },
      series: [],
      tools: [],
      providers: [{
        key: 'claude-code',
        name: 'Claude Code',
        plan: 'Claude Max',
        tokens: 50000,
        valueUsd: 12.5,
        complete: true,
        windows: [{ limitKey: '5h', label: '5-hour', remainingPct: 68, unit: 'pct', resetsAt: '2099-01-01T00:00:00Z' }],
        urgency: { level: 'ok', limitKey: '5h' },
        models: []
      }],
      machines: []
    }, false);
    await wait(20);
    out.expandedClearedOnLiveReport = state.onboarding.expanded === null
      && !!document.querySelector('#providerList .provider-item[data-key="claude-code"]');

    // Even if state.onboarding.expanded is somehow stale while live cards are mounted,
    // pressing Escape MUST NOT call rebuildOnboarding() or overwrite live provider cards!
    state.onboarding.expanded = 'openrouter';
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    await wait(20);
    out.escapeKeptLiveProviderCards = !!document.querySelector('#providerList .provider-item[data-key="claude-code"]')
      && !document.querySelector('#providerList .ob')
      && state.onboarding.expanded === null;

    report(out);
    """

    html = build_page(
        pref="dark",
        report=empty_report(),
        init={"demo": False},
        onboarding=onboarding,
        api_js=api_js,
        probe=probe_js,
        extra_css=FAST,
    )
    res = probe(html, 440, tmp_path, height=960)
    assert res["pathAAwaitsInFlightFetch"] is True
    assert res["pathAStatusReady"] is True
    assert res["pathANoSpinner"] is True
    assert res["pathAPairPreserved"] is True
    assert res["pathAOpenRouterConnected"] is True
    assert res["pathBStatusReady"] is True
    assert res["pathBNoStrandedSpinner"] is True
    assert res["pathBPairPreserved"] is True
    assert res["pathBDeepSeekConnected"] is True
    assert res["connectAllGotFreshData"] is True
    assert res["neverSawLoadingSpinner"] is True
    assert res["expandedClearedOnLiveReport"] is True
    assert res["escapeKeptLiveProviderCards"] is True


@pytest.mark.browser
def test_browser_round6_settings_tab_guards_sources_draft_and_cloud_busy_lock(
    tmp_path: Path,
) -> None:
    from tests_spend.test_wealthfront_ui import (
        CHROME,
        FAST,
        build_page,
        empty_report,
        probe,
    )

    if not CHROME.is_file():
        pytest.skip(f"Chrome not installed at {CHROME}")

    onboarding = _build_eight_tool_onboarding()
    onboarding["hubConnected"] = True
    onboarding["hasOwnerSession"] = True
    onboarding["hubMode"] = "cloud"
    onboarding["accountEmail"] = "alice@example.com"
    onboarding["machines"] = [
        {"id": "m-desk", "name": "Office-PC", "isCurrent": True, "online": True}
    ]

    settings_payload = {
        "ok": True,
        "hasOwnerSession": True,
        "hubMode": "cloud",
        "passwordAuthenticated": True,
        "accountEmail": "alice@example.com",
        "connections": [
            {
                "source": "openrouter",
                "name": "OpenRouter balance",
                "kind": "api",
                "state": "not_connected",
                "detail": "Not connected",
                "revision": 1,
                "credentialHelp": "Paste OpenRouter key",
                "profiles": [{"key": "default", "state": "not_connected", "revision": 1}],
                "detected": [],
            }
        ],
        "machines": [
            {"id": "m-desk", "name": "Office-PC", "isCurrent": True, "online": True}
        ],
        "setup": {
            "account": {"email": "alice@example.com", "machineId": "m-desk"},
            "spokeConfig": {
                "enabled": True,
                "hubConfigured": True,
                "hasOwnerSession": True,
                "hubMode": "cloud",
            },
        },
    }

    api_js = """
    window.__r6b = {
      syncResolve: null,
      settingsResolve: null,
      deferSettings: false,
      settingsVersion: 1,
      scanCount: 0,
      updateResolve: null,
      hotkeyResolve: null,
      alertsResolve: null,
      orderResolve: null,
      verifyResolve: null,
      loginResolve: null,
      resetResolve: null,
      signedIn: true,
    };
    api.cloud_login = function () {
      return new Promise((resolve) => { window.__r6b.loginResolve = resolve; });
    };
    api.cloud_register_start = async function (email, pass) {
      return { ok: true, email };
    };
    api.cloud_register_verify = function () {
      return new Promise((resolve) => { window.__r6b.verifyResolve = resolve; });
    };
    api.cloud_password_reset_request = function () {
      return new Promise((resolve) => { window.__r6b.resetResolve = resolve; });
    };
    api.sign_out = async function () {
      window.__r6b.signedIn = false;
      return { ok: true };
    };
    api.cloud_delete_account = async function () {
      window.__r6b.signedIn = false;
      return { ok: true };
    };
    api.trigger_sync = function () {
      return new Promise((resolve) => { window.__r6b.syncResolve = resolve; });
    };
    api.check_for_update = function () {
      return new Promise((resolve) => { window.__r6b.updateResolve = resolve; });
    };
    api.hotkey_state = async function () {
      return {
        supported: true,
        enabled: true,
        shortcut: "ctrl+alt+b",
        registered: true,
        conflict: false,
        presets: [
          { id: "off", label: "Off" },
          { id: "ctrl+alt+b", label: "Ctrl+Alt+B" },
          { id: "ctrl+shift+b", label: "Ctrl+Shift+B" }
        ]
      };
    };
    api.set_quick_peek_hotkey = function () {
      return new Promise((resolve) => { window.__r6b.hotkeyResolve = resolve; });
    };
    api.set_low_quota_alerts = function () {
      return new Promise((resolve) => { window.__r6b.alertsResolve = resolve; });
    };
    api.save_provider_order = function () {
      return new Promise((resolve) => { window.__r6b.orderResolve = resolve; });
    };
    api.connect_source = async function (source) {
      window.__r6b.openrouterConnected = true;
      return { ok: true };
    };
    const origGetSettings = api.get_settings_data;
    api.get_settings_data = function () {
      const buildSettings = async () => {
        const base = JSON.parse(JSON.stringify(await origGetSettings()));
        base.hasOwnerSession = window.__r6b.signedIn;
        if (!window.__r6b.signedIn) {
          base.accountEmail = "";
          base.machines = [];
          base.setup.account = {};
          base.setup.spokeConfig.enabled = false;
          base.setup.spokeConfig.hasOwnerSession = false;
        }
        if (window.__r6b.openrouterConnected) {
          base.connections[0].state = "connected";
          base.connections[0].detail = "Connected";
        } else {
          base.connections[0].detail = "Not connected (v" + window.__r6b.settingsVersion + ")";
        }
        return base;
      };
      if (window.__r6b.deferSettings) {
        return new Promise((resolve) => {
          window.__r6b.settingsResolve = async () => resolve(await buildSettings());
        });
      }
      return buildSettings();
    };
    api.get_setup_scan = async function () {
      window.__r6b.scanCount++;
      return {
        ok: true,
        lanes: [],
        usageOnly: [],
        notFound: ["ToolScanPass" + window.__r6b.scanCount],
        consent: [],
        plans: { active: [], suggestions: [] },
        checkedAt: "2026-12-05T07:0" + window.__r6b.scanCount + ":00Z",
        sources: [],
        sourceDetails: {}
      };
    };
    api.get_setup_progress = async function () {
      return {
        ok: true,
        heartbeat: { lastPassAt: "2026-12-05T06:00:00Z" },
        sources: [{ source: "codex_local", name: "Codex", status: "running", finishedAt: "" }]
      };
    };
    """

    probe_js = """
    await until(() => document.querySelector('#providerList .h5-ob-account [data-cloud-signed-in="1"]'));
    const out = {};

    window.__r6RenderCount = 0;
    const origRenderSettingsBody = renderSettingsBody;
    renderSettingsBody = function () {
      window.__r6RenderCount++;
      return origRenderSettingsBody.apply(this, arguments);
    };

    // Defect 2 (MEDIUM #2): In-flight h11TriggerSync() resolving after switching to Settings -> General
    // MUST NOT call renderSettingsBody() or repaint #generalSettingsCard
    await openSettings('computers');
    await until(() => document.getElementById('h11SyncSlot'));
    const syncP = h11TriggerSync();
    await wait(10);
    setSettingsTab('general');
    await until(() => document.getElementById('generalSettingsCard'));
    const genCardBefore = document.getElementById('generalSettingsCard');
    const rendersBeforeSync = window.__r6RenderCount;
    window.__r6b.syncResolve({ ok: true, triggeredAt: '2026-12-05T07:10:00Z' });
    await syncP;
    await wait(20);
    out.syncSuccessDidNotRepaintGeneral = window.__r6RenderCount === rendersBeforeSync
      && document.getElementById('generalSettingsCard') === genCardBefore;

    // Also verify sync error while on General does not repaint General
    const syncErrP = h11TriggerSync();
    await wait(10);
    window.__r6b.syncResolve({ ok: false, code: 'SYNC-201', error: 'Transient error' });
    await syncErrP;
    await wait(20);
    out.syncErrorDidNotRepaintGeneral = window.__r6RenderCount === rendersBeforeSync
      && document.getElementById('generalSettingsCard') === genCardBefore;

    // Defect 3 (MEDIUM #3): Unsaved key in #srcInput_openrouter on Settings -> Sources survives BOTH
    // a delayed refreshSettingsData() AND background h11RefreshSetupScan() / h11PollSetupProgress(),
    // while #h11SourcesScanCard still updates in place!
    setSettingsTab('sources');
    await until(() => document.getElementById('cfg_openrouter') && document.getElementById('h11SourcesScanCard'));
    document.getElementById('cfg_openrouter').click();
    await until(() => document.getElementById('srcInput_openrouter'));
    const srcInputNode = document.getElementById('srcInput_openrouter');
    srcInputNode.focus();
    srcInputNode.value = 'sk-or-unsaved-draft-r6';
    srcInputNode.blur(); // must remain protected even when blurred because value is non-empty!

    const rendersBeforeSourcesBg = window.__r6RenderCount;
    window.__r6b.deferSettings = true;
    window.__r6b.settingsVersion = 2;
    const delayedRefreshP = refreshSettingsData();
    await until(() => typeof window.__r6b.settingsResolve === 'function');
    window.__r6b.deferSettings = false;
    await window.__r6b.settingsResolve();
    await delayedRefreshP;
    await wait(20);
    out.delayedRefreshPreservedDraft = window.__r6RenderCount === rendersBeforeSourcesBg
      && document.getElementById('srcInput_openrouter') === srcInputNode
      && document.getElementById('srcInput_openrouter').value === 'sk-or-unsaved-draft-r6'
      && state.settingsData.connections[0].detail === 'Not connected (v2)';

    // Background scan refresh & progress poll patch ONLY #h11SourcesScanCard in place
    state.setupScan.startedAt = '2026-12-05T07:00:00Z';
    state.setupScan.pollStarted = Date.now();
    await h11PollSetupProgress();
    await wait(15);
    const progressTextVisible = (document.getElementById('h11SourcesScanCard')?.textContent || '').includes('Reading your tools');
    await h11RefreshSetupScan(true);
    await wait(15);
    const scanUpdatedInPlace = (document.getElementById('h11SourcesScanCard')?.textContent || '').includes('ToolScanPass' + window.__r6b.scanCount);
    out.scanAndPollPreservedDraft = window.__r6RenderCount === rendersBeforeSourcesBg
      && document.getElementById('srcInput_openrouter') === srcInputNode
      && document.getElementById('srcInput_openrouter').value === 'sk-or-unsaved-draft-r6'
      && progressTextVisible
      && scanUpdatedInPlace;

    // Defect 4 (MEDIUM #4): In-flight General RPCs (checkForUpdates, selectQuickPeekHotkey,
    // toggleLowQuotaAlerts, resetProviderOrder) resolving after switching to Sources or closing Settings
    // MUST NEVER wipe #srcInput_openrouter or repaint closed Settings!
    state.providerOrder = ['claude-code'];
    setSettingsTab('general');
    await until(() => document.getElementById('updCheckBtn') && document.getElementById('quickPeekHotkeySelect'));
    const updP = checkForUpdates();
    const hkP = selectQuickPeekHotkey('ctrl+shift+b');
    const alertsP = toggleLowQuotaAlerts();
    const orderP = resetProviderOrder();
    await wait(15);

    // Switch to Sources and type unsaved key
    setSettingsTab('sources');
    await until(() => document.getElementById('srcInput_openrouter'));
    const srcInp2 = document.getElementById('srcInput_openrouter');
    srcInp2.value = 'draft-openrouter-value-general';
    const rendersBeforeGenResolve = window.__r6RenderCount;

    window.__r6b.updateResolve({ ok: true, available: true, version: '9.9.9', notes: 'New', canInstall: false });
    window.__r6b.hotkeyResolve({ ok: true, supported: true, enabled: true, shortcut: 'ctrl+shift+b', registered: true, conflict: false });
    window.__r6b.alertsResolve({ ok: true, lowQuotaAlerts: false });
    window.__r6b.orderResolve({ ok: true });
    await Promise.all([updP, hkP, alertsP, orderP]);
    await wait(25);
    out.generalRpcsDidNotWipeSources = window.__r6RenderCount === rendersBeforeGenResolve
      && document.getElementById('srcInput_openrouter') === srcInp2
      && document.getElementById('srcInput_openrouter').value === 'draft-openrouter-value-general';

    // Also verify saving the source clears editingSource and allows refreshSettingsData() to re-render
    await saveSource('openrouter', 'api', 1, 'default', 'openrouter');
    await wait(20);
    out.saveSourceClosedEditor = state.editingSource === null
      && !document.getElementById('srcInput_openrouter')
      && (document.getElementById('sheetBody')?.textContent || '').includes('connected');

    // Verify in-flight General RPCs resolving after closing Settings NEVER repaint or mutate #sheetBody
    setSettingsTab('general');
    await until(() => document.getElementById('updCheckBtn') && document.getElementById('quickPeekHotkeySelect'));
    const updClosedP = checkForUpdates();
    const hkClosedP = selectQuickPeekHotkey('ctrl+alt+b');
    await wait(15);
    closeSettings(false);
    await wait(15);
    const rendersAfterClose = window.__r6RenderCount;
    const closedHtml = document.getElementById('sheetBody').innerHTML;
    window.__r6b.updateResolve({ ok: true, available: false, version: '9.9.9' });
    window.__r6b.hotkeyResolve({ ok: true, supported: true, enabled: true, shortcut: 'ctrl+alt+b', registered: true, conflict: false });
    await Promise.all([updClosedP, hkClosedP]);
    await wait(20);
    out.generalRpcsDidNotMutateClosedSettings = window.__r6RenderCount === rendersAfterClose
      && document.getElementById('sheetBody').innerHTML === closedHtml;

    // Defect 5 (MEDIUM #5): Sign-out resets stale cloudResetOpen & cloudOtpPending cleanly;
    // segmented target/mode tabs and Forgot password? are disabled and guarded during accountBusy / cloudResetBusy;
    // clicking segmented tabs during in-flight cloud_register_verify does NOT destroy OTP step!
    await openSettings('computers');
    await until(() => document.getElementById('h5SignOutBtn'));
    state.cloudResetOpen = true;
    state.cloudOtpPending = true;
    await h5SignOut();
    await until(() => document.querySelector('#h5AccountCard [data-cloud-signed-in="0"]'));
    await wait(20);
    out.signOutResetCloudFlags = state.cloudResetOpen === false
      && state.cloudOtpPending === false
      && !!document.getElementById('hubAccountUser')
      && !document.getElementById('cloudResetEmailInput');

    // Verify Forgot password? is disabled & guarded while cloud_login is in flight
    document.getElementById('hubAccountUser').value = 'alice@example.com';
    document.getElementById('hubAccountPass').value = 'valid-long-password-123';
    const loginP = submitHubAccount('settings');
    await wait(15);
    const forgotBtnBusy = document.querySelector('#h5AccountCard button[onclick*="cloudTogglePasswordReset"]');
    out.forgotDisabledDuringLogin = state.accountBusy === true
      && !!forgotBtnBusy && forgotBtnBusy.disabled === true
      && document.getElementById('authMode_register').disabled === true
      && document.getElementById('targetSelfHosted').disabled === true;
    cloudTogglePasswordReset(true);
    out.forgotGuardedDuringLogin = state.cloudResetOpen === false;
    window.__r6b.loginResolve({ ok: false, code: 'AUTH-101', error: 'Invalid credentials' });
    await loginP;
    await wait(15);
    const forgotBtnIdle = document.querySelector('#h5AccountCard button[onclick*="cloudTogglePasswordReset"]');
    out.forgotReenabledAfterLoginErr = state.accountBusy === false
      && !!forgotBtnIdle && forgotBtnIdle.disabled === false
      && document.getElementById('authMode_register').disabled === false;

    // Start registration -> enter OTP step -> start in-flight cloud_register_verify
    setAccountAuthMode('register');
    await until(() => document.getElementById('hubAccountUser'));
    document.getElementById('hubAccountUser').value = 'newuser@example.com';
    document.getElementById('hubAccountPass').value = 'valid-long-password-123';
    await submitHubAccount('settings');
    await until(() => document.getElementById('cloudVerifyCodeInput'));
    const otpInp = document.getElementById('cloudVerifyCodeInput');
    otpInp.value = '123456';

    const verifyP = submitHubAccount('settings');
    await wait(15);
    out.segTabsDisabledDuringOtpVerify = state.accountBusy === true
      && document.getElementById('authMode_login').disabled === true
      && document.getElementById('authMode_register').disabled === true
      && document.getElementById('authMode_pair').disabled === true
      && document.getElementById('targetCloud').disabled === true
      && document.getElementById('targetSelfHosted').disabled === true
      && document.getElementById('ob_authMode_login').disabled === true
      && document.getElementById('ob_targetSelfHosted').disabled === true;

    // Clicking segmented tabs AND invoking setters directly while busy MUST NOT destroy OTP step
    document.getElementById('authMode_login').click();
    document.getElementById('targetSelfHosted').click();
    setAccountAuthMode('login');
    setCloudTarget('self_hosted');
    cloudTogglePasswordReset(true);
    await wait(15);
    out.otpSurvivedClicksWhileBusy = state.accountAuthMode === 'register'
      && state.cloudTarget !== 'self_hosted'
      && state.cloudOtpPending === true
      && state.cloudResetOpen === false
      && document.getElementById('cloudVerifyCodeInput') === otpInp
      && document.getElementById('cloudVerifyCodeInput').value === '123456';

    window.__r6b.verifyResolve({ ok: false, code: 'AUTH-108', error: 'Code expired' });
    await verifyP;
    await wait(15);
    out.segTabsReenabledAfterVerifyErr = state.accountBusy === false
      && document.getElementById('authMode_login').disabled === false
      && document.getElementById('targetSelfHosted').disabled === false;

    // Verify cloudResetBusy also guards mode/target/reset toggles
    setAccountAuthMode('login');
    await until(() => document.querySelector('#h5AccountCard button[onclick*="cloudTogglePasswordReset"]'));
    cloudTogglePasswordReset(true);
    await until(() => document.getElementById('cloudResetEmailInput'));
    document.getElementById('cloudResetEmailInput').value = 'alice@example.com';
    const resetP = cloudSubmitPasswordReset('settings');
    await wait(15);
    setAccountAuthMode('register');
    setCloudTarget('self_hosted');
    cloudTogglePasswordReset(false);
    out.resetBusyGuardedToggles = state.cloudResetBusy === true
      && state.cloudResetOpen === true
      && state.accountAuthMode === 'login';
    window.__r6b.resetResolve({ ok: false, code: 'HUB-501', error: 'Try again' });
    await resetP;
    await wait(15);
    cloudTogglePasswordReset(false);
    await wait(15);

    // Verify cloudSubmitDeleteAccount resets stale cloudResetOpen & cloudOtpPending cleanly
    window.__r6b.signedIn = true;
    state.settingsData.hasOwnerSession = true;
    state.settingsData.setup.spokeConfig.enabled = true;
    state.settingsData.setup.spokeConfig.hasOwnerSession = true;
    renderSettingsBody();
    await until(() => document.getElementById('cloudDeleteToggleBtn'));
    cloudToggleDeleteAccount();
    await until(() => document.getElementById('cloudDeleteForm'));
    document.getElementById('cloudDeletePass').value = 'valid-long-password-123';
    document.getElementById('cloudDeleteConfirm').value = 'DELETE';
    state.cloudResetOpen = true;
    state.cloudOtpPending = true;
    await cloudSubmitDeleteAccount();
    await until(() => document.querySelector('#h5AccountCard [data-cloud-signed-in="0"]'));
    await wait(20);
    out.deleteAccountResetCloudFlags = state.cloudResetOpen === false
      && state.cloudOtpPending === false
      && !!document.getElementById('hubAccountUser')
      && !document.getElementById('cloudResetEmailInput');

    report(out);
    """

    html = build_page(
        pref="dark",
        report=empty_report(),
        init={"demo": False},
        onboarding=onboarding,
        settings=settings_payload,
        api_js=api_js,
        probe=probe_js,
        extra_css=FAST,
    )
    res = probe(html, 440, tmp_path, height=960)
    assert res["syncSuccessDidNotRepaintGeneral"] is True
    assert res["syncErrorDidNotRepaintGeneral"] is True
    assert res["delayedRefreshPreservedDraft"] is True
    assert res["scanAndPollPreservedDraft"] is True
    assert res["generalRpcsDidNotWipeSources"] is True
    assert res["saveSourceClosedEditor"] is True
    assert res["generalRpcsDidNotMutateClosedSettings"] is True
    assert res["signOutResetCloudFlags"] is True
    assert res["forgotDisabledDuringLogin"] is True
    assert res["forgotGuardedDuringLogin"] is True
    assert res["forgotReenabledAfterLoginErr"] is True
    assert res["segTabsDisabledDuringOtpVerify"] is True
    assert res["otpSurvivedClicksWhileBusy"] is True
    assert res["segTabsReenabledAfterVerifyErr"] is True
    assert res["resetBusyGuardedToggles"] is True
    assert res["deleteAccountResetCloudFlags"] is True
