import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from spend_app.pricing import PricingEngine, UnpricedModelError
from spend_app.reference_rates import compute as compute_reference_cost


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
)


def test_openai_sol_pricing_math_matches_spec_formula() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    cost = engine.compute(
        model_key="gpt-5.6-sol",
        occurred_at=datetime(2026, 8, 30, 12, tzinfo=UTC),
        input_tokens=1_000,
        cached_input_tokens=400,
        cache_write_tokens=100,
        output_tokens=200,
    )
    assert cost == Decimal("0.007060")


def test_alias_resolves_to_effective_price() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    resolved = engine.resolve("claude-opus-5[1m]", datetime(2026, 8, 30, 12, tzinfo=UTC))
    assert resolved.model_key == "claude-opus-5"
    assert resolved.cached_input_per_mtok == Decimal("0.5")


@pytest.mark.parametrize(
    "model,rates",
    [("gpt-6.2-astra", ("8", "0.4", "10", "40")), ("gpt-6.2-sol", ("2", "0.1", "2.5", "10"))],
)
def test_gpt62_documented_launch_rates_and_long_context(model, rates):
    engine = PricingEngine.load(ROOT / "pricing")
    day = datetime(2026, 11, 17, tzinfo=UTC)
    with pytest.raises(UnpricedModelError):
        engine.resolve(model, datetime(2026, 11, 16, 23, 59, tzinfo=UTC))
    rate = engine.resolve(model, day)
    assert (rate.input_per_mtok, rate.cached_input_per_mtok, rate.cache_write_per_mtok, rate.output_per_mtok) == tuple(map(Decimal, rates))
    assert (rate.long_context_threshold, rate.long_input_multiplier, rate.long_output_multiplier) == (272000, Decimal(2), Decimal("1.5"))


@pytest.mark.parametrize("key,day", [
    ("gemini-4-carbon", 13), ("gemini-4-hydrogen", 16),
    ("antigravity:gemini-4-hydrogen-xhigh", 12), ("antigravity:gemini-3.8-flash-tiered", 11),
])
def test_google_aliases_used_in_recorded_usage_are_priced(key, day):
    assert PricingEngine.load(ROOT / "pricing").resolve(key, datetime(2026, 11, day, tzinfo=UTC)).provider == "google"


def test_unpriced_model_fails_loudly() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    with pytest.raises(UnpricedModelError):
        engine.compute(
            model_key="unknown-model",
            occurred_at=datetime(2026, 8, 30, 12, tzinfo=UTC),
            input_tokens=1,
            cached_input_tokens=0,
            cache_write_tokens=0,
            output_tokens=1,
        )


def test_price_does_not_apply_before_effective_date() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    with pytest.raises(UnpricedModelError):
        engine.resolve("gpt-5.6-sol", datetime(2026, 8, 29, 23, 59, tzinfo=UTC))


def test_rejects_cached_input_above_total_input() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    with pytest.raises(ValueError):
        engine.compute(
            model_key="gpt-5.6-sol",
            occurred_at=datetime(2026, 8, 30, 12, tzinfo=UTC),
            input_tokens=100,
            cached_input_tokens=101,
            cache_write_tokens=0,
            output_tokens=0,
        )


def test_long_context_multiplier_uses_published_openai_rule() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    cost = engine.compute(
        model_key="gpt-5.6-sol",
        occurred_at=datetime(2026, 8, 30, 12, tzinfo=UTC),
        input_tokens=300_000,
        cached_input_tokens=200_000,
        cache_write_tokens=0,
        output_tokens=10_000,
    )
    # Input classes are 2x; output is 1.5x above the 272K threshold.
    assert cost == Decimal("1.260")


def test_anthropic_one_hour_cache_write_uses_distinct_rate() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    cost = engine.compute(
        model_key="claude-opus-5",
        occurred_at=datetime(2026, 8, 30, 12, tzinfo=UTC),
        input_tokens=0,
        cached_input_tokens=0,
        cache_write_tokens=100,
        cache_write_1h_tokens=100,
        output_tokens=0,
    )
    assert cost == Decimal("0.001")


def test_october_2026_cards_match_published_rates() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    opus = engine.resolve("claude-opus-5-5", datetime(2026, 10, 4, tzinfo=UTC))
    assert (
        opus.input_per_mtok,
        opus.cached_input_per_mtok,
        opus.cache_write_per_mtok,
        opus.cache_write_1h_per_mtok,
        opus.output_per_mtok,
        opus.long_context_threshold,
    ) == (Decimal("4"), Decimal("0.20"), Decimal("5"), Decimal("8"), Decimal("20"), None)
    assert opus.effective_from == datetime(2026, 9, 22, tzinfo=UTC)
    with pytest.raises(UnpricedModelError):
        engine.resolve("claude-opus-5-5", datetime(2026, 9, 21, tzinfo=UTC))

    sonnet = engine.resolve("claude-sonnet-5-5", datetime(2026, 10, 1, tzinfo=UTC))
    assert (
        sonnet.input_per_mtok,
        sonnet.cached_input_per_mtok,
        sonnet.cache_write_per_mtok,
        sonnet.cache_write_1h_per_mtok,
        sonnet.output_per_mtok,
    # Cache hits on Sonnet 5.5 are 0.05x base input (pricing page footnote 2).
    ) == (Decimal("2"), Decimal("0.10"), Decimal("2.50"), Decimal("4"), Decimal("10"))
    assert sonnet.effective_from == datetime(2026, 9, 28, tzinfo=UTC)

    haiku55 = engine.resolve("claude-haiku-5-5", datetime(2026, 10, 12, tzinfo=UTC))
    assert (
        haiku55.input_per_mtok,
        haiku55.cached_input_per_mtok,
        haiku55.cache_write_per_mtok,
        haiku55.cache_write_1h_per_mtok,
        haiku55.output_per_mtok,
        haiku55.long_context_threshold,
        haiku55.long_input_multiplier,
        haiku55.long_output_multiplier,
        haiku55.long_context_includes_cache_writes,
        haiku55.long_context_inclusive,
    ) == (
        Decimal("0.10"),
        Decimal("0.01"),
        Decimal("0.125"),
        Decimal("0.20"),
        Decimal("0.50"),
        100_000,
        Decimal("5"),
        Decimal("5"),
        True,
        False,
    )
    assert haiku55.effective_from == datetime(2026, 10, 7, tzinfo=UTC)
    with pytest.raises(UnpricedModelError):
        engine.resolve("claude-haiku-5-5", datetime(2026, 10, 6, tzinfo=UTC))
    at_cap = engine.compute(
        model_key="claude-haiku-5-5",
        occurred_at=datetime(2026, 10, 12, tzinfo=UTC),
        input_tokens=90_000,
        cached_input_tokens=0,
        cache_write_tokens=10_000,
        output_tokens=0,
    )
    over_cap = engine.compute(
        model_key="claude-haiku-5-5",
        occurred_at=datetime(2026, 10, 12, tzinfo=UTC),
        input_tokens=90_000,
        cached_input_tokens=0,
        cache_write_tokens=10_001,
        output_tokens=0,
    )
    # 90k input + 10k writes is exactly 100k and stays at $0.10 / $0.125.
    # One more write token prices the whole request at 5x.
    assert at_cap == Decimal("90_000") / Decimal("1000000") * Decimal("0.10") + Decimal(
        "10_000"
    ) / Decimal("1000000") * Decimal("0.125")
    assert over_cap == Decimal("5") * (
        Decimal("90_000") / Decimal("1000000") * Decimal("0.10")
        + Decimal("10_001") / Decimal("1000000") * Decimal("0.125")
    )

    haiku = engine.resolve("claude-haiku-4-5-20251001", datetime(2026, 10, 1, tzinfo=UTC))
    assert haiku.model_key == "claude-haiku-4-5"
    assert (
        haiku.input_per_mtok,
        haiku.cached_input_per_mtok,
        haiku.cache_write_per_mtok,
        haiku.cache_write_1h_per_mtok,
        haiku.output_per_mtok,
        haiku.long_context_threshold,
    ) == (Decimal("1"), Decimal("0.10"), Decimal("1.25"), Decimal("2"), Decimal("5"), None)

    sol = engine.resolve("gpt-6.1-sol", datetime(2026, 10, 2, tzinfo=UTC))
    assert (
        sol.input_per_mtok,
        sol.cached_input_per_mtok,
        sol.cache_write_per_mtok,
        sol.output_per_mtok,
        sol.long_context_threshold,
        sol.long_input_multiplier,
        sol.long_output_multiplier,
    ) == (
        Decimal("2"),
        Decimal("0.10"),
        Decimal("2.50"),
        Decimal("10"),
        272_000,
        Decimal("2"),
        Decimal("1.5"),
    )
    short = engine.compute(
        model_key="gpt-6.1-sol",
        occurred_at=datetime(2026, 10, 2, tzinfo=UTC),
        input_tokens=272_000,
        cached_input_tokens=0,
        cache_write_tokens=0,
        output_tokens=0,
    )
    long = engine.compute(
        model_key="gpt-6.1-sol",
        occurred_at=datetime(2026, 10, 2, tzinfo=UTC),
        input_tokens=272_001,
        cached_input_tokens=0,
        cache_write_tokens=0,
        output_tokens=0,
    )
    assert short == Decimal("272000") / MILLION * Decimal("2")
    assert long == Decimal("272001") / MILLION * Decimal("4")

    glm = engine.resolve("opencode:glm-5.3", datetime(2026, 9, 21, tzinfo=UTC))
    assert glm.model_key == "zcode:glm-5.3"
    assert (
        glm.input_per_mtok,
        glm.cached_input_per_mtok,
        glm.cache_write_per_mtok,
        glm.output_per_mtok,
    ) == (Decimal("1.40"), Decimal("0.26"), Decimal("0"), Decimal("4.40"))

    with pytest.raises(UnpricedModelError):
        engine.resolve("cursor:grok-bot-default", datetime(2026, 10, 7, tzinfo=UTC))


def test_sonnet_5_standard_price_is_the_official_intro_rate() -> None:
    # Primary fact from the official Anthropic pricing page: the $2/$10
    # introductory price became the standard price and the scheduled
    # 2026-09-01 increase to $3/$15 will not occur.
    engine = PricingEngine.load(ROOT / "pricing")
    kwargs = dict(
        input_tokens=1_000_000,
        cached_input_tokens=0,
        cache_write_tokens=0,
        output_tokens=1_000_000,
    )
    for occurred in (
        datetime(2026, 8, 31, 23, 59, 59, tzinfo=UTC),
        datetime(2026, 9, 1, 0, 0, 0, tzinfo=UTC),
        datetime(2026, 9, 10, 0, 0, 0, tzinfo=UTC),
    ):
        assert engine.compute(model_key="claude-sonnet-5", occurred_at=occurred, **kwargs) == (
            Decimal("2") + Decimal("10")
        )
        resolved = engine.resolve("claude-sonnet-5", occurred)
        assert resolved.input_per_mtok == Decimal("2")
        assert resolved.output_per_mtok == Decimal("10")
        assert resolved.cached_input_per_mtok == Decimal("0.2")
        assert resolved.cache_write_per_mtok == Decimal("2.5")
        assert resolved.cache_write_1h_per_mtok == Decimal("4")
        assert resolved.effective_to is None


def test_xai_long_context_tier_is_inclusive_at_200k() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    short = engine.compute(
        model_key="supergrok:grok-4.6",
        occurred_at=datetime(2026, 8, 30, 12, tzinfo=UTC),
        input_tokens=199_999,
        cached_input_tokens=0,
        cache_write_tokens=0,
        output_tokens=1_000,
    )
    assert short == Decimal("199999") / MILLION * Decimal("2") + Decimal("1000") / MILLION * Decimal("6")
    at_threshold = engine.compute(
        model_key="xai:grok-4.6",
        occurred_at=datetime(2026, 8, 30, 12, tzinfo=UTC),
        input_tokens=200_000,
        cached_input_tokens=0,
        cache_write_tokens=0,
        output_tokens=1_000,
    )
    # "Reaches the listed token threshold" is billed at the higher rate: 4/12.
    assert at_threshold == Decimal("200000") / MILLION * Decimal("4") + Decimal("1000") / MILLION * Decimal("12")
    price = engine.resolve("xai:grok-4.6", datetime(2026, 8, 30, 12, tzinfo=UTC))
    assert price.long_context_threshold == 200_000
    assert price.long_context_inclusive is True


def test_glm_flash_promo_and_list_rates_are_effective_dated() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    kwargs = dict(
        input_tokens=1_000_000,
        cached_input_tokens=0,
        cache_write_tokens=0,
        output_tokens=1_000_000,
    )
    promo_kwargs = dict(kwargs, occurred_at=datetime(2026, 8, 30, 12, tzinfo=UTC))
    # Official Z.AI promo card (and matching OpenRouter metadata): $0.075 in /
    # $0.25 out per MTok -> $0.325 for 1M in + 1M out.
    assert engine.compute(model_key="opencode:glm-5.3-flash", **promo_kwargs) == Decimal("0.325")
    assert engine.compute(model_key="openrouter:glm-5.3-flash", **promo_kwargs) == Decimal("0.325")

    last_promo = dict(kwargs, occurred_at=datetime(2026, 9, 9, 15, 59, 59, tzinfo=UTC))
    assert engine.compute(model_key="opencode:glm-5.3-flash", **last_promo) == Decimal("0.325")
    assert engine.compute(model_key="openrouter:glm-5.3-flash", **last_promo) == Decimal("0.325")

    boundary = datetime(2026, 9, 9, 16, 0, 0, tzinfo=UTC)
    list_kwargs = dict(kwargs, occurred_at=boundary)
    # Z.AI list rates apply from the promo boundary: $0.15 in / $0.50 out.
    assert engine.compute(model_key="opencode:glm-5.3-flash", **list_kwargs) == Decimal("0.65")
    resolved = engine.resolve("opencode:glm-5.3-flash", datetime(2026, 9, 10, tzinfo=UTC))
    assert resolved.cached_input_per_mtok == Decimal("0.03")
    assert resolved.effective_from == datetime(2026, 9, 9, 16, 0, 0, tzinfo=UTC)
    # The OpenRouter promo row must not silently apply past its recorded
    # boundary: unpriced until refreshed official metadata is recorded.
    with pytest.raises(UnpricedModelError):
        engine.resolve("openrouter:glm-5.3-flash", boundary)

    # Before the documented floor (official OpenRouter creation timestamp) the
    # model is unpriced rather than back-dated.
    before_floor = dict(kwargs, occurred_at=datetime(2026, 8, 26, 13, 59, 0, tzinfo=UTC))
    with pytest.raises(UnpricedModelError):
        engine.resolve("opencode:glm-5.3-flash", before_floor["occurred_at"])
    with pytest.raises(UnpricedModelError):
        engine.resolve("openrouter:glm-5.3-flash", before_floor["occurred_at"])


def test_openrouter_yaml_row_matches_recorded_official_fixture() -> None:
    fixture = json.loads(
        (ROOT / "tests_spend" / "fixtures" / "openrouter_models_glm53.json").read_text(
            encoding="utf-8"
        )
    )
    (model,) = fixture["data"]
    assert model["id"] == "z-ai/glm-5.3-flash"
    engine = PricingEngine.load(ROOT / "pricing")
    price = engine.resolve(
        "openrouter:glm-5.3-flash", datetime.fromtimestamp(model["created"], tz=UTC)
    )
    # Fixture per-token rates convert exactly to the YAML per-MTok rates.
    assert price.input_per_mtok == Decimal(model["pricing"]["prompt"]) * MILLION
    assert price.output_per_mtok == Decimal(model["pricing"]["completion"]) * MILLION
    assert price.cached_input_per_mtok == Decimal(model["pricing"]["input_cache_read"]) * MILLION
    assert price.cache_write_per_mtok == 0
    assert price.effective_from == datetime.fromtimestamp(model["created"], tz=UTC)
    assert price.is_exact is False
    assert price.provider == "openrouter"


def test_reference_wrapper_delegates_to_unified_engine() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    occurred = datetime(2026, 8, 30, 12, tzinfo=UTC)
    short_kwargs = dict(
        occurred_at=occurred,
        input_tokens=1_000,
        cached_input_tokens=900,
        cache_write_tokens=25,
        output_tokens=50,
    )
    wrapper_value, wrapper_rate = compute_reference_cost(
        model_key="cursor:grok-4.6", **short_kwargs
    )
    engine_value = engine.compute(
        model_key="cursor:grok-4.6", cache_write_1h_tokens=0, **short_kwargs
    )
    assert wrapper_value == engine_value
    # Official Cursor rates: fresh 100 @ $2, cached 900 @ $0.5, writes free, out 50 @ $6.
    assert wrapper_value == Decimal("0.00095")
    price = engine.resolve("cursor:grok-4.6", occurred)
    assert wrapper_rate is not None
    assert wrapper_rate.source_url == price.source_url
    assert wrapper_rate.label == "Cursor published usage rate"

    long_kwargs = dict(
        occurred_at=occurred,
        input_tokens=250_000,
        cached_input_tokens=0,
        cache_write_tokens=0,
        output_tokens=1_000,
    )
    wrapper_long, wrapper_long_rate = compute_reference_cost(
        model_key="supergrok:grok-4.6", **long_kwargs
    )
    assert wrapper_long == engine.compute(
        model_key="supergrok:grok-4.6", cache_write_1h_tokens=0, **long_kwargs
    )
    assert wrapper_long == Decimal("250000") / MILLION * Decimal("4") + Decimal("1000") / MILLION * Decimal("12")
    assert wrapper_long_rate is not None
    assert wrapper_long_rate.label == "xAI API-equivalent rate"
    assert wrapper_long_rate.source_url == "https://docs.x.ai/developers/pricing"

    glm_kwargs = dict(
        occurred_at=occurred,
        input_tokens=1_000_000,
        cached_input_tokens=0,
        cache_write_tokens=0,
        output_tokens=1_000_000,
    )
    for model_key, label in (
        ("opencode:glm-5.3-flash", "Z.AI published rate"),
        ("openrouter:glm-5.3-flash", "OpenRouter official model rate"),
    ):
        wrapper_glm, wrapper_glm_rate = compute_reference_cost(model_key=model_key, **glm_kwargs)
        assert wrapper_glm == engine.compute(
            model_key=model_key, cache_write_1h_tokens=0, **glm_kwargs
        )
        assert wrapper_glm == Decimal("0.325")
        assert wrapper_glm_rate is not None
        assert wrapper_glm_rate.label == label


def test_price_metadata_enables_is_exact_derivation() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    occurred = datetime(2026, 8, 30, 12, tzinfo=UTC)
    sol = engine.resolve("gpt-5.6-sol", occurred)
    assert sol.provider == "openai"
    assert sol.is_exact is True
    opus = engine.resolve("claude-opus-5", occurred)
    assert opus.provider == "anthropic"
    assert opus.is_exact is True
    for model_key, provider in (
        ("cursor:grok-4.6", "cursor"),
        ("cursor:composer-2.5", "cursor"),
        ("supergrok:grok-4.6", "xai"),
    ):
        price = engine.resolve(model_key, occurred)
        assert price.provider == provider
        assert price.is_exact is False


def test_every_priced_entry_is_official_effective_dated_and_nonnegative() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    assert engine.prices
    for price in engine.prices:
        if price.owner_asserted:
            # Owner-asserted cards are the one sanctioned exception to the
            # official-host rule; they must be derived and https, never exact.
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


def test_cursor_gemini_38_flash_matches_cursor_official_card() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    occurred = datetime(2026, 9, 2, 12, tzinfo=UTC)
    for model_key in ("cursor:gemini-3.8-flash", "cursor:gemini-3.8-flash-high"):
        price = engine.resolve(model_key, occurred)
        assert price.model_key == "cursor:gemini-3.8-flash"
        assert price.input_per_mtok == Decimal("0.75")
        assert price.cache_write_per_mtok == 0
        assert price.cached_input_per_mtok == Decimal("0.075")
        assert price.output_per_mtok == Decimal("3.50")
        assert price.source_url.startswith("https://cursor.com/")
        assert "openrouter.ai" not in price.source_url


def test_google_gemini_38_flash_cites_ai_google_dev_and_encodes_intro_window() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    intro = engine.resolve("antigravity:gemini-3.8-flash", datetime(2026, 9, 2, tzinfo=UTC))
    assert intro.source_url == "https://ai.google.dev/gemini-api/docs/pricing"
    assert intro.input_per_mtok == Decimal("0.75")
    assert intro.cached_input_per_mtok == Decimal("0.075")
    assert intro.cache_write_per_mtok == 0
    assert intro.output_per_mtok == Decimal("3.75")
    assert intro.effective_to == datetime(2027, 1, 1, tzinfo=UTC)
    high = engine.resolve("antigravity:gemini-3.8-flash-high", datetime(2026, 12, 31, 23, tzinfo=UTC))
    assert high.model_key == "antigravity:gemini-3.8-flash"
    assert high.output_per_mtok == Decimal("3.75")
    standard = engine.resolve("antigravity:gemini-3.8-flash", datetime(2027, 1, 1, tzinfo=UTC))
    assert standard.input_per_mtok == Decimal("1.50")
    assert standard.cached_input_per_mtok == Decimal("0.15")
    assert standard.cache_write_per_mtok == 0
    assert standard.output_per_mtok == Decimal("7.50")
    wrapper_value, wrapper_rate = compute_reference_cost(
        model_key="antigravity:gemini-3.8-flash",
        occurred_at=datetime(2026, 9, 2, tzinfo=UTC),
        input_tokens=1_000_000,
        cached_input_tokens=0,
        cache_write_tokens=0,
        output_tokens=1_000_000,
    )
    assert wrapper_value == Decimal("0.75") + Decimal("3.75")
    assert wrapper_rate is not None
    assert wrapper_rate.label == "Google API-equivalent rate"


def test_reference_rates_module_has_no_personal_plan_defaults() -> None:
    import spend_app.reference_rates as reference_rates

    assert not hasattr(reference_rates, "PLAN_REFERENCES")
    source = (ROOT / "spend_app" / "reference_rates.py").read_text(encoding="utf-8")
    assert "monthlyUsd" not in source
    assert "133.333" not in source


def test_no_third_party_rate_authority_in_pricing_sources() -> None:
    forbidden = ("requesty", "litellm", "helicone", "openrouter.ai/provider")
    for path in sorted((ROOT / "pricing").glob("*.yaml")):
        text = path.read_text(encoding="utf-8").lower()
        for marker in forbidden:
            assert marker not in text, f"{path.name} must not cite {marker}"
    google_text = (ROOT / "pricing" / "google.yaml").read_text(encoding="utf-8").lower()
    cursor_38 = [
        price
        for price in PricingEngine.load(ROOT / "pricing").prices
        if price.model_key == "cursor:gemini-3.8-flash"
    ]
    assert "openrouter.ai" not in google_text
    assert cursor_38 and all(price.source_url.startswith("https://cursor.com/") for price in cursor_38)
    wrapper_source = (ROOT / "spend_app" / "reference_rates.py").read_text(encoding="utf-8")
    # The wrapper must not duplicate rate literals: Decimal( appears only for MILLION.
    assert wrapper_source.count("Decimal(") == 1


def _write_engine(tmp_path: Path, documents: dict[str, str]) -> PricingEngine:
    for name, text in documents.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    return PricingEngine.load(tmp_path)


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


def test_load_rejects_negative_rate(tmp_path: Path) -> None:
    document = _MINIMAL_ROW.replace("input_per_mtok: 1", "input_per_mtok: -1")
    with pytest.raises(ValueError, match="nonnegative"):
        _write_engine(tmp_path, {"openai.yaml": document})


def test_load_rejects_overlapping_revisions_for_canonical_model(tmp_path: Path) -> None:
    document = (
        _MINIMAL_ROW
        + "  - model_key: m1\n"
        + "    input_per_mtok: 2\n"
        + "    cached_input_per_mtok: 0.1\n"
        + "    cache_write_per_mtok: 2.5\n"
        + "    output_per_mtok: 4\n"
        + "    effective_from: 2026-02-01T00:00:00Z\n"
        + "    source_url: https://developers.openai.com/api/docs/models/m1\n"
    )
    with pytest.raises(ValueError, match="overlapping revisions"):
        _write_engine(tmp_path, {"openai.yaml": document})


def test_load_rejects_invalid_effective_interval(tmp_path: Path) -> None:
    document = _MINIMAL_ROW.replace(
        "    source_url:",
        "    effective_to: 2025-12-31T00:00:00Z\n    source_url:",
    )
    with pytest.raises(ValueError, match="invalid effective interval"):
        _write_engine(tmp_path, {"openai.yaml": document})


def test_load_rejects_alias_colliding_with_canonical_model_key(tmp_path: Path) -> None:
    colliding = _MINIMAL_ROW.replace("model_key: m1", "model_key: m2").replace(
        "    input_per_mtok: 1",
        "    aliases: [m1]\n    input_per_mtok: 1",
    )
    with pytest.raises(ValueError, match="alias 'm1' collides"):
        _write_engine(tmp_path, {"openai.yaml": _MINIMAL_ROW, "other.yaml": colliding})


def test_load_rejects_ambiguous_alias_across_overlapping_windows(tmp_path: Path) -> None:
    second = _MINIMAL_ROW.replace("model_key: m1", "model_key: m2").replace(
        "    input_per_mtok: 1",
        "    aliases: [shared]\n    input_per_mtok: 1",
    )
    first = _MINIMAL_ROW.replace(
        "    input_per_mtok: 1",
        "    aliases: [shared]\n    input_per_mtok: 1",
    )
    with pytest.raises(ValueError, match="ambiguously"):
        _write_engine(tmp_path, {"openai.yaml": first, "other.yaml": second})


def test_load_rejects_unknown_exactness(tmp_path: Path) -> None:
    document = _MINIMAL_ROW.replace("exactness: exact", "exactness: guessed")
    with pytest.raises(ValueError, match="exactness"):
        _write_engine(tmp_path, {"openai.yaml": document})


def test_load_rejects_missing_provider(tmp_path: Path) -> None:
    document = _MINIMAL_ROW.replace("provider: openai\n", "")
    with pytest.raises(ValueError, match="provider"):
        _write_engine(tmp_path, {"openai.yaml": document})


def test_load_rejects_missing_official_source_url(tmp_path: Path) -> None:
    document = _MINIMAL_ROW.replace(
        "    source_url: https://developers.openai.com/api/docs/models/m1\n", ""
    )
    with pytest.raises(ValueError, match="source_url"):
        _write_engine(tmp_path, {"openai.yaml": document})


def test_luna_cites_its_own_model_page() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    price = engine.resolve("gpt-5.6-luna", datetime(2026, 8, 30, 12, tzinfo=UTC))
    assert price.source_url == "https://developers.openai.com/api/docs/models/gpt-5.6-luna"
    assert "/compare" not in price.source_url


def test_new_cursor_and_opencode_model_aliases_use_published_rates() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    when = datetime(2026, 9, 20, 20, tzinfo=UTC)
    cases = {
        "opencode:gpt-6-astra": ("gpt-6-astra", "openai", Decimal("10.00")),
        "opencode:grok-4.6": ("xai:grok-4.6", "xai", Decimal("2.00")),
        "cursor:muse-spark-1.3-max": ("cursor:muse-spark-1.3", "cursor", Decimal("1.25")),
        "opencode:muse-spark-1.3-1m": ("cursor:muse-spark-1.3", "cursor", Decimal("1.25")),
        "cursor:gpt-5.6-luna-medium": ("cursor:gpt-5.6-luna", "cursor", Decimal("0.20")),
        "opencode:gpt-5.6-luna-low": ("cursor:gpt-5.6-luna", "cursor", Decimal("0.20")),
        "cursor:cursor-grok-4.6-xhigh-fast": ("cursor:grok-4.6-fast", "cursor", Decimal("4.00")),
        "cursor:composer-2.5-fast": ("cursor:composer-2.5-fast", "cursor", Decimal("3.00")),
        "cursor:claude-opus-5-thinking-high": ("cursor:claude-opus-5", "cursor", Decimal("5.00")),
        "cursor:gpt-5.6-sol-medium": ("cursor:gpt-5.6-sol", "cursor", Decimal("4.00")),
        "zcode:glm-5.3": ("zcode:glm-5.3", "zai", Decimal("1.40")),
    }
    for alias, (canonical, provider, input_price) in cases.items():
        price = engine.resolve(alias, when)
        assert (price.model_key, price.provider, price.input_per_mtok) == (
            canonical,
            provider,
            input_price,
        )


def test_time_of_day_priced_models_remain_unpriced_until_the_card_format_can_represent_them() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    when = datetime(2026, 9, 20, 20, tzinfo=UTC)
    for model in ("opencode:deepseek-flash", "openrouter:deepseek/deepseek-v4.1-flash"):
        with pytest.raises(UnpricedModelError):
            engine.resolve(model, when)


def test_future_dated_zai_revision_names_official_announcement() -> None:
    engine = PricingEngine.load(ROOT / "pricing")
    price = engine.resolve("opencode:glm-5.3-flash", datetime(2026, 9, 9, 16, tzinfo=UTC))
    assert price.source_url.startswith("https://docs.z.ai/")
    assert price.effective_from == datetime(2026, 9, 9, 16, tzinfo=UTC)


def test_load_rejects_comparison_page_citation(tmp_path: Path) -> None:
    document = _MINIMAL_ROW.replace(
        "source_url: https://developers.openai.com/api/docs/models/m1",
        "source_url: https://developers.openai.com/api/docs/models/compare",
    )
    with pytest.raises(ValueError, match="comparison page"):
        _write_engine(tmp_path, {"openai.yaml": document})


def test_load_rejects_non_official_source_scheme(tmp_path: Path) -> None:
    document = _MINIMAL_ROW.replace(
        "source_url: https://developers.openai.com/api/docs/models/m1",
        "source_url: http://example.com/rates",
    )
    with pytest.raises(ValueError, match="official https"):
        _write_engine(tmp_path, {"openai.yaml": document})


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


def test_owner_asserted_card_loads_as_derived_without_official_host(tmp_path: Path) -> None:
    engine = _write_engine(tmp_path, {"owner.yaml": _OWNER_ASSERTED_ROW})
    price = engine.resolve("owner-model", datetime(2026, 9, 2, tzinfo=UTC))
    assert price.owner_asserted is True
    assert price.is_exact is False
    assert price.source_url == "https://example.invalid/models/owner-model"


def test_owner_asserted_card_requires_source_note(tmp_path: Path) -> None:
    document = _OWNER_ASSERTED_ROW.replace(
        "    source_note: figures supplied by the product owner on 2026-09-02", ""
    )
    with pytest.raises(ValueError, match="source_note"):
        _write_engine(tmp_path, {"owner.yaml": document})


def test_owner_asserted_card_can_never_be_exact(tmp_path: Path) -> None:
    document = _OWNER_ASSERTED_ROW.replace("exactness: derived", "exactness: exact")
    with pytest.raises(ValueError, match="owner-asserted"):
        _write_engine(tmp_path, {"owner.yaml": document})


def test_unofficial_host_still_rejected_without_owner_assertion(tmp_path: Path) -> None:
    document = _OWNER_ASSERTED_ROW.replace("source_policy: owner-asserted", "")
    with pytest.raises(ValueError, match="official"):
        _write_engine(tmp_path, {"owner.yaml": document})


def test_glm_5_4_pricing_and_display_labels() -> None:
    from spend_app.aggregate import display_model

    engine = PricingEngine.load(ROOT / "pricing")
    when_coding_plan = datetime(2026, 11, 25, 12, tzinfo=UTC)
    when_api = datetime(2026, 12, 5, 12, tzinfo=UTC)

    for key in (
        "zcode:glm-5.4",
        "opencode:glm-5.4",
        "opencode:z-ai/glm-5.4",
        "opencode:zhipuai/glm-5.4",
        "zai:glm-5.4",
        "glm-5.4",
    ):
        price = engine.resolve(key, when_coding_plan)
        assert (
            price.model_key,
            price.provider,
            price.input_per_mtok,
            price.cached_input_per_mtok,
            price.cache_write_per_mtok,
            price.output_per_mtok,
        ) == (
            "zcode:glm-5.4",
            "zai",
            Decimal("1.40"),
            Decimal("0.26"),
            Decimal("0.00"),
            Decimal("4.40"),
        )
        assert price.source_url.startswith("https://docs.z.ai/")

    go_price = engine.resolve("opencode-go:glm-5.4", when_api)
    assert (
        go_price.provider,
        go_price.input_per_mtok,
        go_price.cached_input_per_mtok,
        go_price.cache_write_per_mtok,
        go_price.output_per_mtok,
    ) == (
        "opencode-go",
        Decimal("1.40"),
        Decimal("0.26"),
        Decimal("0.00"),
        Decimal("4.40"),
    )

    for or_key in ("openrouter:z-ai/glm-5.4", "openrouter:glm-5.4"):
        or_price = engine.resolve(or_key, when_api)
        assert (
            or_price.model_key,
            or_price.provider,
            or_price.input_per_mtok,
            or_price.cached_input_per_mtok,
            or_price.cache_write_per_mtok,
            or_price.output_per_mtok,
        ) == (
            "openrouter:z-ai/glm-5.4",
            "openrouter",
            Decimal("1.20"),
            Decimal("0.22"),
            Decimal("0.00"),
            Decimal("4.00"),
        )

    assert display_model("opencode:glm-5.4") == "OpenCode GLM 5.4"
    assert display_model("opencode-go:glm-5.4") == "OpenCode Go GLM 5.4"
    assert display_model("zcode:glm-5.4") == "ZCode GLM 5.4"
    assert display_model("openrouter:z-ai/glm-5.4") == "OpenRouter GLM 5.4"

