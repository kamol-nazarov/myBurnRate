"""Consolidated pricing engine, rate-card catalog, boundary, and schema-validation tests.

Every expected cost in PRICING_COMPUTE_CASES is an independently specified
literal Decimal derived directly from published provider rate cards — never
computed via the engine or helper under test.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
import json
from pathlib import Path

import pytest

from spend_app import aggregate
from spend_app.adapters.common import event_is_exact
from spend_app.pricing import PricingEngine, UnpricedModelError


ROOT = Path(__file__).resolve().parents[1]
MILLION = Decimal("1000000")

_OFFICIAL_SOURCE_HOSTS = (
    "https://www.inceptionlabs.ai/",
    "https://developers.openai.com/",
    "https://platform.claude.com/",
    "https://cursor.com/",
    "https://docs.x.ai/",
    "https://docs.z.ai/",
    "https://openrouter.ai/",
    "https://ai.google.dev/",
    "https://opencode.ai/",
    "https://api-docs.deepseek.com/",
    "https://dev.meta.ai/",
    "https://research.meta.ai/",
    "https://docs.github.com/",
)


def _ts(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


# ---------------------------------------------------------------------------
# 1. Consolidated token-pricing fixture table (independent literal expected USD)
#    Tuple: (id, model_key, occurred_at_iso, in_tok, cached_tok, cw_tok, cw1h_tok, out_tok, expected_usd, expected_parts)
# ---------------------------------------------------------------------------

PRICING_COMPUTE_CASES = [
    # OpenAI: 4-class formula + exclusive >272k long-context tier (2x in / 1.5x out)
    ("gpt56_sol_base", "gpt-5.6-sol", "2026-08-30T12:00:00Z", 1_000, 400, 100, 0, 200, Decimal("0.00706"), None),
    ("gpt56_sol_long", "gpt-5.6-sol", "2026-08-30T12:00:00Z", 300_000, 200_000, 0, 0, 10_000, Decimal("1.26"), None),
    (
        "gpt6_astra_base",
        "gpt-6-astra",
        "2026-09-04T20:42:18.748Z",
        100_000,
        90_000,
        10_000,
        0,
        10_000,
        Decimal("0.815"),
        {
            "fresh_input": Decimal("0.10"),
            "cached_input": Decimal("0.09"),
            "cache_write": Decimal("0.125"),
            "output": Decimal("0.50"),
        },
    ),
    ("gpt6_astra_272k_cap", "gpt-6-astra", "2026-09-04T20:42:18.748Z", 272_000, 0, 0, 0, 100_000, Decimal("7.72"), None),
    ("gpt6_astra_272k_over", "gpt-6-astra", "2026-09-04T20:42:18.748Z", 272_001, 0, 0, 0, 100_000, Decimal("12.94002"), None),
    ("gpt6_sol_short", "gpt-6-sol", "2026-10-26T05:00:00Z", 200_000, 190_000, 0, 0, 1_000, Decimal("0.068"), None),
    ("gpt6_sol_long", "gpt-6-sol", "2026-10-26T05:00:00Z", 300_000, 290_000, 0, 0, 1_000, Decimal("0.171"), None),
    ("gpt6_luna_272k_cap", "gpt-6-luna", "2026-09-22T00:00:00Z", 272_000, 200_000, 1_000, 0, 1_000, Decimal("0.009825"), None),
    ("gpt6_luna_272k_over", "gpt-6-luna", "2026-09-22T00:00:00Z", 272_001, 200_000, 1_000, 0, 1_000, Decimal("0.0194002"), None),
    ("gpt61_sol_272k_cap", "gpt-6.1-sol", "2026-10-02T00:00:00Z", 272_000, 0, 0, 0, 0, Decimal("0.544"), None),
    ("gpt61_sol_272k_over", "gpt-6.1-sol", "2026-10-02T00:00:00Z", 272_001, 0, 0, 0, 0, Decimal("1.088004"), None),
    ("gpt61_terra_short", "gpt-6.1-terra", "2026-10-26T20:00:00Z", 200_000, 190_000, 1_000, 0, 2_000, Decimal("0.03075"), None),
    ("gpt61_terra_long", "gpt-6.1-terra", "2026-10-26T20:00:00Z", 300_000, 290_000, 0, 0, 2_000, Decimal("0.064"), None),
    ("gpt62_astra_base", "gpt-6.2-astra", "2026-11-17T00:00:00Z", 100_000, 50_000, 10_000, 0, 10_000, Decimal("0.92"), None),
    ("gpt62_sol_long", "gpt-6.2-sol", "2026-11-17T00:00:00Z", 300_000, 200_000, 0, 0, 10_000, Decimal("0.59"), None),
    # Anthropic: distinct 5m + 1h cache writes, Haiku 5.5 cache-write-inclusive 100k boundary (5x), Fable 5.1/5.2, Mythos 5.2, Sonnet 5
    ("opus5_1h_write", "claude-opus-5", "2026-08-30T12:00:00Z", 0, 0, 100, 100, 0, Decimal("0.001"), None),
    ("sonnet5_std_aug", "claude-sonnet-5", "2026-08-31T23:59:59Z", 1_000_000, 0, 0, 0, 1_000_000, Decimal("12"), None),
    ("sonnet5_std_sep1", "claude-sonnet-5", "2026-09-01T00:00:00Z", 1_000_000, 0, 0, 0, 1_000_000, Decimal("12"), None),
    ("sonnet5_std_sep10", "claude-sonnet-5", "2026-09-10T00:00:00Z", 1_000_000, 0, 0, 0, 1_000_000, Decimal("12"), None),
    ("haiku55_100k_cap", "claude-haiku-5-5", "2026-10-12T00:00:00Z", 90_000, 0, 10_000, 0, 0, Decimal("0.01025"), None),
    ("haiku55_100k_over", "claude-haiku-5-5", "2026-10-12T00:00:00Z", 90_000, 0, 10_001, 0, 0, Decimal("0.051250625"), None),
    ("haiku45_mixed_5m_1h", "opencode:anthropic/claude-haiku-4.5", "2026-11-09T00:00:00Z", 100_000, 80_000, 10_000, 2_000, 10_000, Decimal("0.092"), None),
    ("fable51_1h_write", "claude-fable-5-1", "2026-09-01T19:50:41Z", 39_302, 39_300, 22_799, 22_799, 167, Decimal("0.474175"), None),
    (
        "fable52_no_surcharge",
        "claude-fable-5-2",
        "2026-11-09T00:00:00Z",
        600_000,
        500_000,
        100_000,
        50_000,
        100_000,
        Decimal("6.2"),
        {
            "fresh_input": Decimal("0.8"),
            "cached_input": Decimal("0.1"),
            "cache_write": Decimal("1.3"),
            "output": Decimal("4"),
        },
    ),
    ("mythos52_launch", "claude-mythos-5-2", "2026-11-09T00:00:00Z", 2_000_000, 1_000_000, 1_000_000, 0, 1_000_000, Decimal("58.20"), None),
    ("ag_opus55_high", "antigravity:claude-opus-5-5-high", "2026-11-09T00:00:00Z", 100_000, 80_000, 0, 0, 10_000, Decimal("0.296"), None),
    # xAI / SuperGrok / Cursor: INCLUSIVE >=200k threshold
    ("grok46_199999_short", "supergrok:grok-4.6", "2026-08-30T12:00:00Z", 199_999, 0, 0, 0, 1_000, Decimal("0.405998"), None),
    ("grok46_200k_incl", "xai:grok-4.6", "2026-08-30T12:00:00Z", 200_000, 0, 0, 0, 1_000, Decimal("0.812"), None),
    ("cursor_grok46", "cursor:grok-4.6", "2026-08-30T12:00:00Z", 1_000, 900, 25, 0, 50, Decimal("0.00095"), None),
    ("grok47_build_long", "supergrok:grok-4.7-build", "2026-10-26T04:59:00Z", 203_612, 202_880, 0, 0, 1_058, Decimal("0.218504"), None),
    ("grok47_short", "supergrok:grok-4.7", "2026-10-26T04:59:00Z", 100_000, 90_000, 0, 0, 1_000, Decimal("0.071"), None),
    ("grok47_fast_short", "supergrok:grok-4.7-build-fast", "2026-10-26T04:59:00Z", 28_000, 1_664, 0, 0, 1_000, Decimal("0.119008"), None),
    # Google / Antigravity: intro-to-standard scheduled date flips + effort aliases
    ("g38_flash_intro", "antigravity:gemini-3.8-flash", "2026-09-02T00:00:00Z", 1_000_000, 0, 0, 0, 1_000_000, Decimal("4.50"), None),
    ("g38_flash_std", "antigravity:gemini-3.8-flash", "2027-01-01T00:00:00Z", 1_000_000, 0, 0, 0, 1_000_000, Decimal("9.00"), None),
    ("g4_argon_intro", "antigravity:gemini-4-argon", "2026-11-30T23:59:59Z", 100_000, 80_000, 0, 0, 1_000, Decimal("0.058"), None),
    ("g4_argon_low_intro", "antigravity:gemini-4-argon-low", "2026-11-30T23:59:59Z", 100_000, 80_000, 0, 0, 1_000, Decimal("0.058"), None),
    ("g4_argon_high_std", "antigravity:gemini-4-argon-high", "2026-12-01T00:00:00Z", 100_000, 80_000, 0, 0, 1_000, Decimal("0.116"), None),
    ("g4_carbon_intro", "antigravity:gemini-4-carbon", "2026-11-30T23:59:59Z", 100_000, 80_000, 0, 0, 1_000, Decimal("0.058"), None),
    ("g4_carbon_med_std", "antigravity:gemini-4-carbon-medium", "2026-12-01T00:00:00Z", 100_000, 80_000, 0, 0, 1_000, Decimal("0.116"), None),
    ("g4_neon_xhigh", "antigravity:gemini-4-neon-xhigh", "2026-11-18T00:00:00Z", 2_000_000, 1_000_000, 0, 0, 1_000_000, Decimal("18.15"), None),
    # Meta / Muse: standard + Ember exclusive >200k (3x, counting cached input)
    ("muse_ember_base", "muse:muse-ember-1.0", "2026-11-09T12:00:00Z", 100_000, 1_000, 0, 0, 1_000, Decimal("0.010404"), None),
    ("muse_ember_200k_cap", "muse:muse-ember-1.0", "2026-11-09T12:00:00Z", 200_000, 200_000, 0, 0, 1_000, Decimal("0.0013"), None),
    ("muse_ember_200k_over", "muse:muse-ember-1.0", "2026-11-09T12:00:00Z", 200_001, 200_001, 0, 0, 1_000, Decimal("0.003900012"), None),
    ("muse_spark", "muse:muse-spark-1.3", "2026-11-09T12:00:00Z", 100_000, 1_000, 0, 0, 1_000, Decimal("0.12815"), None),
    ("muse_wonder", "muse:muse-wonder-1.0", "2026-11-09T12:00:00Z", 100_000, 1_000, 0, 0, 1_000, Decimal("0.4162"), None),
    # Launch-period rows (Sep 2 Spark 1.3 / Oct 12 Wonder 1.0) carry the same
    # evidenced input/output rates as the 2026-11-09 verification rows.
    ("muse_spark_launch", "muse:muse-spark-1.3", "2026-10-01T12:00:00Z", 100_000, 1_000, 0, 0, 1_000, Decimal("0.12815"), None),
    ("muse_wonder_launch", "muse:muse-wonder-1.0", "2026-10-16T12:00:00Z", 100_000, 1_000, 0, 0, 1_000, Decimal("0.4162"), None),
    # DeepSeek: UTC weekday peak hours [1,4) & [6,10) 2x vs off-peak & Saturday
    ("ds_flash_off_0447", "opencode-go:deepseek-v4.1-flash", "2026-10-26T04:47:00Z", 13_655, 6_144, 0, 0, 80, Decimal("0.001193082"), None),
    ("ds_flash_peak_0700", "opencode-go:deepseek-v4.1-flash", "2026-10-26T07:00:00Z", 13_655, 6_144, 0, 0, 80, Decimal("0.002386164"), None),
    ("ds_flash_peak_0359", "opencode:deepseek-flash", "2026-10-26T03:59:00Z", 13_655, 6_144, 0, 0, 80, Decimal("0.002386164"), None),
    ("ds_flash_off_1000", "opencode:deepseek-flash", "2026-10-26T10:00:00Z", 13_655, 6_144, 0, 0, 80, Decimal("0.001193082"), None),
    ("ds_flash_sat_0700", "opencode:deepseek-flash", "2026-10-31T07:00:00Z", 13_655, 6_144, 0, 0, 80, Decimal("0.001193082"), None),
    ("ds_v4pro_off", "deepseek:deepseek-v4-pro", "2026-11-19T17:00:00Z", 2_000_000, 1_000_000, 0, 0, 1_000_000, Decimal("2.662"), None),
    ("ds_v4pro_peak", "deepseek:deepseek-v4-pro", "2026-11-19T08:00:00Z", 2_000_000, 1_000_000, 0, 0, 1_000_000, Decimal("5.324"), None),
    # Z.AI / OpenRouter / OpenCode Go / Inception: promo-to-list + verified 4-class + GLM 5.4
    ("glm53f_zai_promo", "opencode:glm-5.3-flash", "2026-09-09T15:59:59Z", 1_000_000, 0, 0, 0, 1_000_000, Decimal("0.325"), None),
    ("glm53f_or_promo", "openrouter:glm-5.3-flash", "2026-09-09T15:59:59Z", 1_000_000, 0, 0, 0, 1_000_000, Decimal("0.325"), None),
    ("glm53f_zai_list", "opencode:glm-5.3-flash", "2026-09-09T16:00:00Z", 1_000_000, 0, 0, 0, 1_000_000, Decimal("0.65"), None),
    ("glm54_zai", "zcode:glm-5.4", "2026-11-25T12:00:00Z", 1_000_000, 500_000, 0, 0, 1_000_000, Decimal("5.23"), None),
    ("glm54_openrouter", "openrouter:z-ai/glm-5.4", "2026-12-05T12:00:00Z", 1_000_000, 500_000, 0, 0, 1_000_000, Decimal("4.71"), None),
    ("mercury3_launch", "opencode:inception/mercury-3", "2026-10-19T00:00:00Z", 1_000_000, 900_000, 0, 0, 100_000, Decimal("0.054"), None),
    ("verified_gpt54m", "opencode:gpt-5.4-mini", "2026-11-09T00:00:00Z", 110_000, 100_000, 1_000, 0, 120_000, Decimal("0.555"), None),
    ("verified_kimi", "opencode-go:kimi-k3.1-pro", "2026-11-09T00:00:00Z", 110_000, 100_000, 1_000, 0, 120_000, Decimal("1.242"), None),
    ("verified_grok420", "opencode:grok-4.20-0309-non-reasoning", "2026-11-09T00:00:00Z", 110_000, 100_000, 1_000, 0, 120_000, Decimal("0.3325"), None),
    ("verified_or_ds", "openrouter:deepseek/deepseek-v4.1-flash", "2026-11-09T00:00:00Z", 110_000, 100_000, 1_000, 0, 120_000, Decimal("0.07035"), None),
    ("verified_or_glm", "openrouter:glm-5.3-flash", "2026-11-09T00:00:00Z", 110_000, 100_000, 1_000, 0, 120_000, Decimal("0.0645"), None),
]


@pytest.mark.parametrize(
    "case_id,model_key,at_iso,in_tok,cached_tok,cw_tok,cw1h_tok,out_tok,expected_usd,expected_parts",
    PRICING_COMPUTE_CASES,
    ids=[row[0] for row in PRICING_COMPUTE_CASES],
)
def test_pricing_compute_table(
    pricing_engine: PricingEngine,
    case_id: str,
    model_key: str,
    at_iso: str,
    in_tok: int,
    cached_tok: int,
    cw_tok: int,
    cw1h_tok: int,
    out_tok: int,
    expected_usd: Decimal,
    expected_parts: dict[str, Decimal] | None,
) -> None:
    when = _ts(at_iso)
    cost = pricing_engine.compute(
        model_key=model_key,
        occurred_at=when,
        input_tokens=in_tok,
        cached_input_tokens=cached_tok,
        cache_write_tokens=cw_tok,
        cache_write_1h_tokens=cw1h_tok,
        output_tokens=out_tok,
    )
    assert cost == expected_usd, case_id
    if expected_parts is not None:
        _, parts, _ = pricing_engine.price_and_components(
            model_key=model_key,
            occurred_at=when,
            input_tokens=in_tok,
            cached_input_tokens=cached_tok,
            cache_write_tokens=cw_tok,
            cache_write_1h_tokens=cw1h_tok,
            output_tokens=out_tok,
        )
        assert parts == expected_parts, case_id
        assert sum(parts.values()) == expected_usd


# ---------------------------------------------------------------------------
# 2. Alias resolution, provider exactness metadata, and effective-date floors
# ---------------------------------------------------------------------------

# Tuple: (alias, at_iso, expected_canonical, expected_provider, expected_is_exact, pre_effective_iso_or_None)
PRICING_ALIAS_AND_BOUNDARY_CASES = [
    ("gpt-5.6-sol", "2026-08-30T12:00:00Z", "gpt-5.6-sol", "openai", True, "2026-08-29T23:59:00Z"),
    ("gpt-5.6-luna", "2026-08-30T12:00:00Z", "gpt-5.6-luna", "openai", True, None),
    ("gpt-6-astra", "2026-09-04T20:42:18.748Z", "gpt-6-astra", "openai", True, "2026-09-04T20:42:18.747999Z"),
    ("gpt-6-luna", "2026-09-22T00:00:00Z", "gpt-6-luna", "openai", True, "2026-09-21T23:59:59.999999Z"),
    ("gpt-6.2-astra", "2026-11-17T00:00:00Z", "gpt-6.2-astra", "openai", True, "2026-11-16T23:59:00Z"),
    ("gpt-6.2-sol", "2026-11-17T00:00:00Z", "gpt-6.2-sol", "openai", True, "2026-11-16T23:59:00Z"),
    ("claude-opus-5[1m]", "2026-08-30T12:00:00Z", "claude-opus-5", "anthropic", True, None),
    ("claude-opus-5-5", "2026-10-04T00:00:00Z", "claude-opus-5-5", "anthropic", True, "2026-09-21T00:00:00Z"),
    ("claude-sonnet-5-5", "2026-10-01T00:00:00Z", "claude-sonnet-5-5", "anthropic", True, None),
    ("claude-haiku-5-5", "2026-10-12T00:00:00Z", "claude-haiku-5-5", "anthropic", True, "2026-10-06T00:00:00Z"),
    ("claude-haiku-4-5-20251001", "2026-10-01T00:00:00Z", "claude-haiku-4-5", "anthropic", True, None),
    ("claude-fable-5-2", "2026-11-09T00:00:00Z", "claude-fable-5-2", "anthropic", True, "2026-11-08T23:59:59.999999Z"),
    ("claude-mythos-5-2", "2026-11-09T00:00:00Z", "claude-mythos-5-2", "anthropic", True, "2026-11-08T23:59:59.999999Z"),
    ("opencode:anthropic/claude-mythos-5-2", "2026-11-09T00:00:00Z", "claude-mythos-5-2", "anthropic", True, None),
    ("cursor:grok-4.6", "2026-08-30T12:00:00Z", "cursor:grok-4.6", "cursor", False, None),
    ("cursor:composer-2.5", "2026-08-30T12:00:00Z", "cursor:composer-2.5", "cursor", False, None),
    ("cursor:gemini-3.8-flash-high", "2026-09-02T12:00:00Z", "cursor:gemini-3.8-flash", "cursor", False, None),
    ("supergrok:grok-4.6", "2026-08-30T12:00:00Z", "xai:grok-4.6", "xai", False, None),
    ("antigravity:gemini-3.8-flash-high", "2026-12-31T23:00:00Z", "antigravity:gemini-3.8-flash", "google", False, None),
    ("antigravity:gemini-4-argon", "2026-11-09T00:00:00Z", "antigravity:gemini-4-argon", "google", False, "2026-10-12T00:00:00Z"),
    ("antigravity:gemini-4-carbon", "2026-11-10T00:00:00Z", "antigravity:gemini-4-carbon", "google", False, "2026-11-09T23:59:59Z"),
    ("antigravity:gemini-4-neon", "2026-11-18T00:00:00Z", "antigravity:gemini-4-neon", "google", False, "2026-11-17T23:59:59.999999Z"),
    ("antigravity:gemini-4-hydrogen-tiered-high", "2026-11-18T00:00:00Z", "antigravity:gemini-4-hydrogen", "google", False, None),
    ("gemini-4-carbon", "2026-11-13T00:00:00Z", "antigravity:gemini-4-carbon", "google", False, None),
    ("gemini-4-hydrogen", "2026-11-16T00:00:00Z", "antigravity:gemini-4-hydrogen", "google", False, None),
    ("antigravity:gemini-3.8-flash-tiered", "2026-11-11T00:00:00Z", "antigravity:gemini-3.8-flash", "google", False, None),
    ("muse:muse-ember-1.0", "2026-11-09T12:00:00Z", "muse:muse-ember-1.0", "meta", False, "2026-11-08T23:59:00Z"),
    # Pre-launch instants moved from the 2026-11-09 verification floor to the
    # evidenced launch dates (Spark 1.3: 2026-09-02, Wonder 1.0: 2026-10-12).
    ("muse:muse-spark-1.3", "2026-11-09T12:00:00Z", "muse:muse-spark-1.3", "meta", False, "2026-09-01T23:59:00Z"),
    ("muse:muse-wonder-1.0", "2026-11-09T12:00:00Z", "muse:muse-wonder-1.0", "meta", False, "2026-10-11T23:59:00Z"),
    ("opencode:inception/mercury-3", "2026-10-19T00:00:00Z", "inception:mercury-3", "inception", False, "2026-10-18T23:59:59.999999Z"),
    ("opencode:glm-5.3", "2026-09-21T00:00:00Z", "zcode:glm-5.3", "zai", False, None),
    ("opencode:glm-5.3-flash", "2026-09-10T00:00:00Z", "opencode:glm-5.3-flash", "zai", False, "2026-08-26T13:59:00Z"),
    ("openrouter:glm-5.3-flash", "2026-08-30T12:00:00Z", "openrouter:glm-5.3-flash", "openrouter", False, "2026-08-26T13:59:00Z"),
    ("opencode:glm-5.4", "2026-11-25T12:00:00Z", "zcode:glm-5.4", "zai", False, None),
    ("opencode:z-ai/glm-5.4", "2026-11-25T12:00:00Z", "zcode:glm-5.4", "zai", False, None),
    ("opencode:zhipuai/glm-5.4", "2026-11-25T12:00:00Z", "zcode:glm-5.4", "zai", False, None),
    ("zai:glm-5.4", "2026-11-25T12:00:00Z", "zcode:glm-5.4", "zai", False, None),
    ("glm-5.4", "2026-11-25T12:00:00Z", "zcode:glm-5.4", "zai", False, None),
    ("opencode-go:glm-5.4", "2026-12-05T12:00:00Z", "opencode-go:glm-5.4", "opencode-go", False, None),
    ("openrouter:glm-5.4", "2026-12-05T12:00:00Z", "openrouter:z-ai/glm-5.4", "openrouter", False, None),
    # Explicit harness aliases -> canonical rate cards
    ("opencode:gpt-5.6-sol", "2026-11-09T00:00:00Z", "gpt-5.6-sol", "openai", True, None),
    ("opencode:gpt-6-sol", "2026-11-09T00:00:00Z", "gpt-6-sol", "openai", True, None),
    ("opencode:gpt-6-astra", "2026-09-20T20:00:00Z", "gpt-6-astra", "openai", True, None),
    ("opencode:gpt-6-luna", "2026-11-09T00:00:00Z", "gpt-6-luna", "openai", True, None),
    ("opencode:openai/gpt-6-luna", "2026-11-09T00:00:00Z", "gpt-6-luna", "openai", True, None),
    ("opencode:grok-4.6", "2026-09-20T20:00:00Z", "xai:grok-4.6", "xai", False, None),
    ("opencode:grok-4.7", "2026-11-09T00:00:00Z", "xai:grok-4.7", "xai", False, None),
    ("opencode:composer-2.5", "2026-11-09T00:00:00Z", "cursor:composer-2.5", "cursor", False, None),
    ("opencode:composer-2.5-fast", "2026-11-09T00:00:00Z", "cursor:composer-2.5-fast", "cursor", False, None),
    ("cursor:muse-spark-1.3-max", "2026-09-20T20:00:00Z", "cursor:muse-spark-1.3", "cursor", False, None),
    ("opencode:muse-spark-1.3-1m", "2026-09-20T20:00:00Z", "cursor:muse-spark-1.3", "cursor", False, None),
    ("cursor:gpt-5.6-luna-medium", "2026-09-20T20:00:00Z", "cursor:gpt-5.6-luna", "cursor", False, None),
    ("opencode:gpt-5.6-luna-low", "2026-09-20T20:00:00Z", "cursor:gpt-5.6-luna", "cursor", False, None),
    ("cursor:cursor-grok-4.6-xhigh-fast", "2026-09-20T20:00:00Z", "cursor:grok-4.6-fast", "cursor", False, None),
    ("cursor:claude-opus-5-thinking-high", "2026-09-20T20:00:00Z", "cursor:claude-opus-5", "cursor", False, None),
    ("cursor:gpt-5.6-sol-medium", "2026-09-20T20:00:00Z", "cursor:gpt-5.6-sol", "cursor", False, None),
    ("opencode:z-ai/glm-5.3-flash", "2026-11-09T00:00:00Z", "opencode:glm-5.3-flash", "zai", False, None),
    ("opencode:deepseek/deepseek-v4.1-flash-1017", "2026-11-09T00:00:00Z", "deepseek:deepseek-flash", "deepseek", False, None),
    ("opencode:deepseek-v4.1-flash", "2026-11-18T00:00:00Z", "deepseek:deepseek-flash", "deepseek", False, None),
    # Verified Nov-9 launch boundaries (must not backdate)
    ("opencode:gpt-5.4-mini", "2026-11-09T00:00:00Z", "gpt-5.4-mini", "openai", True, "2026-11-08T23:59:59.999999Z"),
    ("opencode-go:kimi-k3.1-pro", "2026-11-09T00:00:00Z", "opencode-go:kimi-k3.1-pro", "opencode-go", False, "2026-11-08T23:59:59.999999Z"),
    ("opencode:grok-4.20-0309-non-reasoning", "2026-11-09T00:00:00Z", "xai:grok-4.20-0309-non-reasoning", "xai", False, "2026-11-08T23:59:59.999999Z"),
    ("openrouter:deepseek/deepseek-v4.1-flash", "2026-11-09T00:00:00Z", "openrouter:deepseek/deepseek-v4.1-flash", "openrouter", False, "2026-11-08T23:59:59.999999Z"),
    ("openrouter:glm-5.3-flash", "2026-11-09T00:00:00Z", "openrouter:glm-5.3-flash", "openrouter", False, "2026-11-08T23:59:59.999999Z"),
]


def test_pricing_aliases_exactness_and_effective_boundaries(pricing_engine: PricingEngine) -> None:
    for alias, at_iso, canonical, provider, is_exact, pre_iso in PRICING_ALIAS_AND_BOUNDARY_CASES:
        price = pricing_engine.resolve(alias, _ts(at_iso))
        assert (price.model_key, price.provider, price.is_exact) == (canonical, provider, is_exact), alias
        if pre_iso is not None:
            with pytest.raises(UnpricedModelError, match="."):
                pricing_engine.resolve(alias, _ts(pre_iso))

    # Spark and Wonder carry no long-context premium; Luna cites its own model page;
    # adding Fable 5.2 never rewrites Fable 5.1; popular proprietary/OSS models resolve.
    for no_lc in ("muse:muse-spark-1.3", "muse:muse-wonder-1.0"):
        assert pricing_engine.resolve(no_lc, _ts("2026-11-09T12:00:00Z")).long_context_threshold is None
    luna = pricing_engine.resolve("gpt-5.6-luna", _ts("2026-08-30T12:00:00Z"))
    assert luna.source_url == "https://developers.openai.com/api/docs/models/gpt-5.6-luna"
    assert "/compare" not in luna.source_url
    assert pricing_engine.resolve("claude-fable-5-1", _ts("2026-11-09T00:00:00Z")).input_per_mtok == Decimal("10")
    for key in (
        "gpt-5.4",
        "o3",
        "xai:grok-build-0.1",
        "zcode:glm-5",
        "openrouter:qwen/qwen3-coder",
        "opencode:qwen3-coder",
        "openrouter:meta-llama/llama-4-maverick",
        "opencode:devstral-2512",
        "antigravity:gpt-oss-120b",
        "openrouter:moonshotai/kimi-k3.1-pro",
        "openrouter:minimax/minimax-m3.1-flash",
        "openrouter:google/gemma-4-31b-it",
    ):
        rate = pricing_engine.resolve(key, _ts("2026-11-19T00:00:00Z"))
        assert rate.input_per_mtok >= 0 and rate.output_per_mtok >= 0
        assert rate.source_url.startswith("https://")


def test_pricing_unpriced_models_and_expired_promos_fail_loudly(pricing_engine: PricingEngine) -> None:
    unpriced_cases = [
        ("unknown-model", "2026-08-30T12:00:00Z"),
        ("cursor:grok-bot-default", "2026-10-07T00:00:00Z"),
        ("opencode:deepseek-flash", "2026-09-20T20:00:00Z"),
        ("openrouter:deepseek/deepseek-v4.1-flash", "2026-09-20T20:00:00Z"),
        ("openrouter:glm-5.3-flash", "2026-09-09T16:00:00Z"),
        ("muse:muse-wonder-full-1.0", "2026-11-09T12:00:00Z"),
        ("muse:unknown", "2026-11-09T12:00:00Z"),
        ("muse:muse-spark-1.3-contributor", "2026-11-09T12:00:00Z"),
        ("unknown", "2026-11-09T00:00:00Z"),
        ("opencode:union-alpha", "2026-11-09T00:00:00Z"),
        ("opencode:stealth/union-alpha", "2026-11-09T00:00:00Z"),
        ("opencode:glm-5.3-highspeed", "2026-11-09T00:00:00Z"),
    ]
    for model_key, at_iso in unpriced_cases:
        with pytest.raises(UnpricedModelError):
            pricing_engine.resolve(model_key, _ts(at_iso))
    with pytest.raises(UnpricedModelError):
        pricing_engine.compute(
            model_key="unknown-model",
            occurred_at=_ts("2026-08-30T12:00:00Z"),
            input_tokens=1,
            cached_input_tokens=0,
            cache_write_tokens=0,
            output_tokens=1,
        )


def test_muse_launch_period_pricing(pricing_engine: PricingEngine) -> None:
    # Spark 1.3 launched 2026-09-02 and Wonder 1.0 on 2026-10-12 at the same
    # input/output rates the pricing page verified on 2026-11-09, so usage in
    # the launch-to-verification window prices on the launch-period rows.
    # (Wonder is exercised at 2026-10-16, after its launch; 2026-10-01
    # precedes it and stays unpriced, pinned below.)
    spark = pricing_engine.compute(
        model_key="muse:muse-spark-1.3",
        occurred_at=_ts("2026-10-01T12:00:00Z"),
        input_tokens=100_000,
        cached_input_tokens=1_000,
        cache_write_tokens=0,
        output_tokens=1_000,
    )
    assert spark == Decimal("0.12815")
    wonder = pricing_engine.compute(
        model_key="muse:muse-wonder-1.0",
        occurred_at=_ts("2026-10-16T12:00:00Z"),
        input_tokens=100_000,
        cached_input_tokens=1_000,
        cache_write_tokens=0,
        output_tokens=1_000,
    )
    assert wonder == Decimal("0.4162")
    launch_rows = {
        (price.model_key, price.effective_from.isoformat()): price
        for price in pricing_engine.prices
        if price.model_key in ("muse:muse-spark-1.3", "muse:muse-wonder-1.0")
    }
    assert launch_rows[("muse:muse-spark-1.3", "2026-09-02T00:00:00+00:00")].source_url == (
        "https://dev.meta.ai/resources/blog/build-with-muse-spark"
    )
    assert launch_rows[("muse:muse-wonder-1.0", "2026-10-12T00:00:00+00:00")].source_url == (
        "https://dev.meta.ai/resources/blog/build-with-muse-wonder"
    )
    # Before each evidenced launch date the models stay unpriced, and Muse
    # Wonder Full (subscription-only, no API token price) stays unpriced at
    # every date.
    for model_key, at_iso in (
        ("muse:muse-spark-1.3", "2026-09-01T23:59:00Z"),
        ("muse:muse-wonder-1.0", "2026-10-01T12:00:00Z"),
        ("muse:muse-wonder-1.0", "2026-10-11T23:59:00Z"),
        ("muse:muse-wonder-full-1.0", "2026-10-16T12:00:00Z"),
        ("muse:muse-wonder-full-1.0", "2026-11-09T12:00:00Z"),
    ):
        with pytest.raises(UnpricedModelError):
            pricing_engine.resolve(model_key, _ts(at_iso))


def test_rejects_cached_input_above_total_input(pricing_engine: PricingEngine) -> None:
    with pytest.raises(ValueError):
        pricing_engine.compute(
            model_key="gpt-5.6-sol",
            occurred_at=_ts("2026-08-30T12:00:00Z"),
            input_tokens=100,
            cached_input_tokens=101,
            cache_write_tokens=0,
            output_tokens=0,
        )


def test_effort_aliases_preserve_stored_model_key_and_display_labels(pricing_engine: PricingEngine) -> None:
    release = _ts("2026-11-09T00:00:00Z")
    for suffix in ("", "-low", "-medium", "-high"):
        model = "antigravity:claude-opus-5-5" + suffix
        price = pricing_engine.resolve(model, release)
        assert price == pricing_engine.resolve("claude-opus-5-5", release)
        assert not event_is_exact("antigravity_local", price)
    event = {
        "source": "antigravity_local",
        "tool_key": "antigravity",
        "model_key": "antigravity:claude-opus-5-5-high",
        "occurred_at": release.isoformat(),
        "input_tokens": 100_000,
        "cached_input_tokens": 80_000,
        "cache_write_tokens": 0,
        "output_tokens": 10_000,
        "cost_usd": None,
    }
    enriched = aggregate._enrich([event], pricing_engine, _cache=False)[0]
    assert enriched["spend"] == Decimal("0.296")
    assert enriched["model_key"] == "antigravity:claude-opus-5-5-high"
    assert not aggregate._event_is_exact(enriched)

    for model_key, label in (
        ("gpt-6-astra", "GPT-6 Astra"),
        ("claude-mythos-5-2", "Claude Mythos 5.2"),
        ("gemini-4-hydrogen", "Gemini 4 Hydrogen"),
        ("gemini-4-neon", "Gemini 4 Neon"),
        ("muse:muse-wonder-full-1.0", "Muse Wonder Full 1.0"),
        ("opencode:glm-5.4", "OpenCode GLM 5.4"),
        ("opencode-go:glm-5.4", "OpenCode Go GLM 5.4"),
        ("zcode:glm-5.4", "ZCode GLM 5.4"),
        ("openrouter:z-ai/glm-5.4", "OpenRouter GLM 5.4"),
    ):
        assert aggregate.display_model(model_key) == label
    assert ("codex", "gpt-6-astra", "GPT-6 Astra") in aggregate.COVERAGE_TARGETS


def test_explicit_free_one_hour_cache_rate_is_respected(pricing_engine: PricingEngine) -> None:
    now = _ts("2026-08-30T12:00:00Z")
    card = replace(
        pricing_engine.resolve("claude-opus-5", now),
        aliases=(),
        cache_write_per_mtok=Decimal(10),
        cache_write_1h_per_mtok=Decimal(0),
    )
    engine = PricingEngine([card])
    assert (
        engine.compute(
            model_key=card.model_key,
            occurred_at=now,
            input_tokens=0,
            cached_input_tokens=0,
            cache_write_tokens=100,
            cache_write_1h_tokens=100,
            output_tokens=0,
        )
        == Decimal("0")
    )


def test_pricing_index_resolves_exactly_like_a_linear_scan(pricing_engine: PricingEngine) -> None:
    probes = [_ts("2026-01-15T00:00:00Z"), _ts("2026-07-01T00:00:00Z"), _ts("2026-09-01T00:00:00Z")]
    keys = {p.model_key for p in pricing_engine.prices} | {a for p in pricing_engine.prices for a in p.aliases}
    for key in sorted(keys):
        for when in probes:
            linear = [
                p
                for p in pricing_engine.prices
                if (key == p.model_key or key in p.aliases)
                and p.effective_from <= when
                and (p.effective_to is None or when < p.effective_to)
            ]
            if not linear:
                with pytest.raises(UnpricedModelError):
                    pricing_engine.resolve(key, when)
            else:
                assert pricing_engine.resolve(key, when) == max(linear, key=lambda p: p.effective_from)


# ---------------------------------------------------------------------------
# 3. Official source policy, OpenRouter fixture parity, and reference wrapper
# ---------------------------------------------------------------------------


def test_openrouter_yaml_row_matches_recorded_official_fixture(pricing_engine: PricingEngine) -> None:
    fixture = json.loads(
        (ROOT / "tests_spend" / "fixtures" / "openrouter_models_glm53.json").read_text(encoding="utf-8")
    )
    (model,) = fixture["data"]
    assert model["id"] == "z-ai/glm-5.3-flash"
    price = pricing_engine.resolve(
        "openrouter:glm-5.3-flash", datetime.fromtimestamp(model["created"], tz=UTC)
    )
    assert price.input_per_mtok == Decimal(model["pricing"]["prompt"]) * MILLION
    assert price.output_per_mtok == Decimal(model["pricing"]["completion"]) * MILLION
    assert price.cached_input_per_mtok == Decimal(model["pricing"]["input_cache_read"]) * MILLION
    assert price.cache_write_per_mtok == 0
    assert price.effective_from == datetime.fromtimestamp(model["created"], tz=UTC)
    assert price.is_exact is False
    assert price.provider == "openrouter"


def test_derived_reference_cards_compute_via_unified_engine(pricing_engine: PricingEngine) -> None:
    cases = [
        (
            "cursor:grok-4.6",
            "2026-08-30T12:00:00Z",
            1_000,
            900,
            25,
            50,
            Decimal("0.00095"),
            "cursor",
            None,
        ),
        (
            "supergrok:grok-4.6",
            "2026-08-30T12:00:00Z",
            250_000,
            0,
            0,
            1_000,
            Decimal("1.012"),
            "xai",
            "https://docs.x.ai/developers/pricing",
        ),
        (
            "opencode:glm-5.3-flash",
            "2026-08-30T12:00:00Z",
            1_000_000,
            0,
            0,
            1_000_000,
            Decimal("0.325"),
            "zai",
            None,
        ),
        (
            "openrouter:glm-5.3-flash",
            "2026-08-30T12:00:00Z",
            1_000_000,
            0,
            0,
            1_000_000,
            Decimal("0.325"),
            "openrouter",
            None,
        ),
        (
            "antigravity:gemini-3.8-flash",
            "2026-09-02T00:00:00Z",
            1_000_000,
            0,
            0,
            1_000_000,
            Decimal("4.50"),
            "google",
            "https://ai.google.dev/gemini-api/docs/pricing",
        ),
    ]
    for model_key, at_iso, in_tok, cached_tok, cw_tok, out_tok, expected, provider, expected_url in cases:
        occurred = _ts(at_iso)
        price = pricing_engine.resolve(model_key, occurred)
        computed = pricing_engine.compute(
            model_key=model_key,
            occurred_at=occurred,
            input_tokens=in_tok,
            cached_input_tokens=cached_tok,
            cache_write_tokens=cw_tok,
            cache_write_1h_tokens=0,
            output_tokens=out_tok,
        )
        assert computed == expected
        assert price.provider == provider
        if expected_url is not None:
            assert price.source_url == expected_url


def test_every_priced_entry_is_official_effective_dated_and_nonnegative(pricing_engine: PricingEngine) -> None:
    assert pricing_engine.prices
    for price in pricing_engine.prices:
        if price.owner_asserted:
            assert price.is_exact is False
            assert price.source_url.startswith("https://")
        else:
            assert price.source_url.startswith(_OFFICIAL_SOURCE_HOSTS)
        assert price.provider
        assert price.effective_to is None or price.effective_from < price.effective_to
        for rate in (
            price.input_per_mtok,
            price.cached_input_per_mtok,
            price.cache_write_per_mtok,
            price.output_per_mtok,
            price.long_input_multiplier,
            price.long_output_multiplier,
        ):
            assert rate >= 0
        assert price.cache_write_1h_per_mtok is None or price.cache_write_1h_per_mtok >= 0
        if price.long_context_threshold is not None:
            assert price.long_context_threshold > 0


def test_no_third_party_rate_authority_in_pricing_sources(pricing_engine: PricingEngine) -> None:
    forbidden = ("requesty", "litellm", "helicone", "openrouter.ai/provider")
    for path in sorted((ROOT / "pricing").glob("*.yaml")):
        text = path.read_text(encoding="utf-8").lower()
        for marker in forbidden:
            assert marker not in text, f"{path.name} must not cite {marker}"
    google_text = (ROOT / "pricing" / "google.yaml").read_text(encoding="utf-8").lower()
    cursor_38 = [p for p in pricing_engine.prices if p.model_key == "cursor:gemini-3.8-flash"]
    assert "openrouter.ai" not in google_text
    assert cursor_38 and all(p.source_url.startswith("https://cursor.com/") for p in cursor_38)


# ---------------------------------------------------------------------------
# 4. Pricing card YAML schema validation (parametrized table)
# ---------------------------------------------------------------------------

_MINIMAL_ROW = """
provider: openai
exactness: exact
prices:
  - model_key: m1
    input_per_mtok: 1
    cached_input_per_mtok: 0.1
    cache_write_per_mtok: 1.25
    output_per_mtok: 2
    effective_from: 2026-01-01T00:00:00Z
    source_url: https://developers.openai.com/api/docs/models/m1
"""

_OWNER_ASSERTED_ROW = """
provider: openai
exactness: derived
source_policy: owner-asserted
prices:
  - model_key: owner-model
    input_per_mtok: 2.5
    cached_input_per_mtok: 0.25
    cache_write_per_mtok: 3.125
    output_per_mtok: 15
    effective_from: 2026-09-01T00:00:00Z
    source_url: https://example.invalid/models/owner-model
    source_note: figures supplied by the product owner on 2026-09-02
"""


def _write_engine(tmp_path: Path, documents: dict[str, str]) -> PricingEngine:
    for name, text in documents.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    return PricingEngine.load(tmp_path)


def _peak_doc(fields: dict) -> str:
    return json.dumps(
        {
            "provider": "deepseek",
            "exactness": "derived",
            "prices": [
                {
                    "model_key": "deepseek:test",
                    "input_per_mtok": 1,
                    "cached_input_per_mtok": 0.1,
                    "cache_write_per_mtok": 0,
                    "output_per_mtok": 2,
                    "effective_from": "2026-10-01T00:00:00Z",
                    "source_url": "https://api-docs.deepseek.com/quick_start/pricing/",
                    **fields,
                }
            ],
        }
    )


PRICING_VALIDATION_CASES = [
    ("negative_rate", {"openai.yaml": _MINIMAL_ROW.replace("input_per_mtok: 1", "input_per_mtok: -1")}, "nonnegative"),
    (
        "overlapping_revisions",
        {
            "openai.yaml": _MINIMAL_ROW
            + "  - model_key: m1\n    input_per_mtok: 2\n    cached_input_per_mtok: 0.1\n"
            + "    cache_write_per_mtok: 2.5\n    output_per_mtok: 4\n"
            + "    effective_from: 2026-02-01T00:00:00Z\n"
            + "    source_url: https://developers.openai.com/api/docs/models/m1\n"
        },
        "overlapping revisions",
    ),
    (
        "invalid_effective_interval",
        {
            "openai.yaml": _MINIMAL_ROW.replace(
                "    source_url:",
                "    effective_to: 2025-12-31T00:00:00Z\n    source_url:",
            )
        },
        "invalid effective interval",
    ),
    (
        "alias_collides_canonical",
        {
            "openai.yaml": _MINIMAL_ROW,
            "other.yaml": _MINIMAL_ROW.replace("model_key: m1", "model_key: m2").replace(
                "    input_per_mtok: 1",
                "    aliases: [m1]\n    input_per_mtok: 1",
            ),
        },
        "alias 'm1' collides",
    ),
    (
        "ambiguous_alias_overlap",
        {
            "openai.yaml": _MINIMAL_ROW.replace("    input_per_mtok: 1", "    aliases: [shared]\n    input_per_mtok: 1"),
            "other.yaml": _MINIMAL_ROW.replace("model_key: m1", "model_key: m2").replace(
                "    input_per_mtok: 1",
                "    aliases: [shared]\n    input_per_mtok: 1",
            ),
        },
        "ambiguously",
    ),
    ("unknown_exactness", {"openai.yaml": _MINIMAL_ROW.replace("exactness: exact", "exactness: guessed")}, "exactness"),
    ("missing_provider", {"openai.yaml": _MINIMAL_ROW.replace("provider: openai\n", "")}, "provider"),
    (
        "missing_source_url",
        {"openai.yaml": _MINIMAL_ROW.replace("    source_url: https://developers.openai.com/api/docs/models/m1\n", "")},
        "source_url",
    ),
    (
        "comparison_page_citation",
        {
            "openai.yaml": _MINIMAL_ROW.replace(
                "source_url: https://developers.openai.com/api/docs/models/m1",
                "source_url: https://developers.openai.com/api/docs/models/compare",
            )
        },
        "comparison page",
    ),
    (
        "http_non_official_scheme",
        {
            "openai.yaml": _MINIMAL_ROW.replace(
                "source_url: https://developers.openai.com/api/docs/models/m1",
                "source_url: http://example.com/rates",
            )
        },
        "official https",
    ),
    (
        "owner_asserted_missing_note",
        {"owner.yaml": _OWNER_ASSERTED_ROW.replace("    source_note: figures supplied by the product owner on 2026-09-02", "")},
        "source_note",
    ),
    (
        "owner_asserted_exact_forbidden",
        {"owner.yaml": _OWNER_ASSERTED_ROW.replace("exactness: derived", "exactness: exact")},
        "owner-asserted",
    ),
    (
        "unofficial_host_without_policy",
        {"owner.yaml": _OWNER_ASSERTED_ROW.replace("source_policy: owner-asserted", "")},
        "official",
    ),
    ("peak_missing_weekdays", {"deepseek.yaml": _peak_doc({"peak_hours_utc": [[1, 4]]})}, "peak_weekdays"),
    (
        "peak_reversed_hours",
        {"deepseek.yaml": _peak_doc({"peak_hours_utc": [[4, 1]], "peak_weekdays": ["mon"], "peak_multiplier": 2})},
        "start < end",
    ),
    (
        "peak_bad_weekday",
        {"deepseek.yaml": _peak_doc({"peak_hours_utc": [[1, 4]], "peak_weekdays": ["someday"], "peak_multiplier": 2})},
        "weekday names",
    ),
    ("peak_multiplier_without_hours", {"deepseek.yaml": _peak_doc({"peak_multiplier": 2})}, "need peak_hours_utc"),
    ("nonfinite_nan", {"openai.yaml": _MINIMAL_ROW.replace("input_per_mtok: 1", "input_per_mtok: 'NaN'")}, "input_per_mtok"),
    ("nonfinite_snan", {"openai.yaml": _MINIMAL_ROW.replace("input_per_mtok: 1", "input_per_mtok: 'sNaN'")}, "input_per_mtok"),
    ("nonfinite_inf", {"openai.yaml": _MINIMAL_ROW.replace("input_per_mtok: 1", "input_per_mtok: 'Infinity'")}, "input_per_mtok"),
    ("nonfinite_ninf", {"openai.yaml": _MINIMAL_ROW.replace("input_per_mtok: 1", "input_per_mtok: '-Infinity'")}, "input_per_mtok"),
]


@pytest.mark.parametrize(
    "case_id,docs,match",
    PRICING_VALIDATION_CASES,
    ids=[row[0] for row in PRICING_VALIDATION_CASES],
)
def test_pricing_yaml_schema_validation(tmp_path: Path, case_id: str, docs: dict[str, str], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        _write_engine(tmp_path, docs)


def test_owner_asserted_card_loads_as_derived_without_official_host(tmp_path: Path) -> None:
    engine = _write_engine(tmp_path, {"owner.yaml": _OWNER_ASSERTED_ROW})
    price = engine.resolve("owner-model", _ts("2026-09-02T00:00:00Z"))
    assert price.owner_asserted is True
    assert price.is_exact is False
    assert price.source_url == "https://example.invalid/models/owner-model"
