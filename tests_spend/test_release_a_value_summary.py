"""Release A acceptance fixtures: value/coverage and plan math (A09/A10).

The golden fixture from the task cards: one priced event with reference value
$10 over 1,000,000 priced tokens; one unpriced event with 500,000 measured
tokens; configured cost $2. Expected: reference value $10 with partial
coverage, 500,000 unpriced tokens, configured cost $2 reported separately;
never $12 as usage value; the priced-subset average is $10/Mtok with its
denominator and coverage stated.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from spend_app.plans_value import assemble_group_valuation
from spend_app.plans_value_groups import build_groups
from spend_app.plans_value_periods import accrue_term_cost
from spend_app.value_summary import ValueSummary, ratio_with_coverage

UTC = timezone.utc


def test_golden_mixed_pricing_fixture():
    summary = ValueSummary()
    summary.add_priced(Decimal("10"), 1_000_000)
    summary.add_unpriced(500_000, model="mystery/model", complete=True)
    summary.set_configured_cost(Decimal("2"))
    summary.measured_tokens = 1_500_000
    # Reference value is $10, never $12.
    assert summary.usage_value == Decimal("10")
    assert summary.usage_value != Decimal("10") + Decimal("2")
    assert summary.configured_cost == Decimal("2")
    coverage = summary.coverage()
    assert coverage["usageValueKnown"] is True
    assert coverage["usageValueComplete"] is False
    assert coverage["usageValueBasis"] == "known-subtotal"
    assert coverage["unpricedTokens"] == 500_000
    assert coverage["unpricedModels"] == ["mystery/model"]
    # Subset average: $10 per million over the priced denominator only.
    assert summary.priced_subset_average_per_million == Decimal("10")
    assert coverage["pricedSubsetAvgPerMTok"] == 10.0
    # Lower bound only against the complete positive configured cost.
    verdict = ratio_with_coverage(summary, Decimal("2"))
    assert verdict["basis"] == "lower_bound"
    assert verdict["value"] == 5.0
    # Incomplete cost denominator -> unavailable, not a lower bound.
    incomplete = ratio_with_coverage(summary, Decimal("2"), denominator_complete=False)
    assert incomplete["basis"] == "unavailable"


def test_all_unpriced_shows_unavailable_not_zero():
    summary = ValueSummary()
    summary.add_unpriced(1000, model="x")
    assert summary.usage_value is None
    assert summary.coverage()["usageValueKnown"] is False


def test_exact_zero_is_preserved_against_absent():
    summary = ValueSummary()
    summary.add_priced(Decimal(0), 0)  # documented zero price
    assert summary.usage_value == Decimal(0)
    assert summary.priced_subset_average_per_million is None  # zero tokens priced


def test_provider_charges_stay_separate_from_reference_value():
    summary = ValueSummary()
    summary.add_priced(Decimal("3"))
    summary.add_reported_charge(Decimal("7.50"))
    assert summary.usage_value == Decimal("3")
    assert summary.reported_charges == Decimal("7.50")


def test_negative_contributions_rejected():
    summary = ValueSummary()
    for call in (
        lambda: summary.add_priced(Decimal(-1)),
        lambda: summary.add_reported_charge(Decimal(-5)),
        lambda: summary.set_configured_cost(Decimal(-2)),
    ):
        try:
            call()
        except ValueError:
            continue
        raise AssertionError("negative monetary input must be rejected")


def test_no_events_ratio_unavailable():
    summary = ValueSummary()
    summary.set_configured_cost(Decimal("5"))
    verdict = ratio_with_coverage(summary, Decimal("5"))
    assert verdict["basis"] == "unavailable"


# ---------------------------------------------------------------------------
# A10 plan comparison mathematics (via plans_value_periods / plans_value_groups / plans_value).
# ---------------------------------------------------------------------------

NY = ZoneInfo("America/New_York")
SEP_1_2026 = datetime(2026, 9, 1, 4, tzinfo=UTC)  # local midnight in New York


def test_hypothetical_100dollar_september_plan_three_day_ratio():
    """Task-card fixture: $100 September plan; after three complete days,
    $30 of reference usage corresponds to ~$10 accrued and a 3x same-period
    ratio — never comparing against the full $100 month cost."""
    start, end = SEP_1_2026, SEP_1_2026 + timedelta(days=3)
    plan = {
        "plan_id": 1,
        "tool_key": "codex",
        "name": "ChatGPT Pro",
        "amount_usd": Decimal("100"),
        "cadence": "monthly",
        "start_date": date(2026, 9, 1),
    }
    groups = build_groups([plan], start, end, NY)
    assert len(groups) == 1
    assert Decimal("9.90") < groups[0].accrued_cost <= Decimal("10.00")
    row = assemble_group_valuation(
        groups[0],
        [{"tool_key": "codex", "computed_cost_usd": Decimal("30"), "input_tokens": 1_000_000, "occurred_at": start}],
        [],
        [],
    )
    assert row["multipleBasis"] == "ratio"
    assert 2.9 < row["multiple"] < 3.1


def test_thirty_one_day_month_and_leap_year_accrual_sums_to_price():
    jan_start = datetime(2026, 1, 1, 5, tzinfo=UTC)
    jan_end = datetime(2026, 2, 1, 5, tzinfo=UTC)
    feb_start = datetime(2024, 2, 1, 5, tzinfo=UTC)
    feb_end = datetime(2024, 3, 1, 5, tzinfo=UTC)
    january = accrue_term_cost(Decimal("100"), "monthly", date(2026, 1, 1), date(2026, 12, 31), jan_start, jan_end, NY)
    february = accrue_term_cost(Decimal("100"), "monthly", date(2024, 1, 1), date(2024, 12, 31), feb_start, feb_end, NY)
    assert abs(january - Decimal("100")) < Decimal("0.000001")
    assert abs(february - Decimal("100")) < Decimal("0.000001")


def test_future_plan_and_end_date_are_inert():
    plans = [
        {"plan_id": 1, "tool_key": "codex", "name": "Future", "amount_usd": Decimal("100"), "cadence": "monthly", "start_date": date(2026, 10, 1)},
        {"plan_id": 2, "tool_key": "grok", "name": "Retired", "amount_usd": Decimal("80"), "cadence": "monthly", "start_date": date(2026, 1, 1), "end_date": date(2026, 8, 31)},
    ]
    assert build_groups(plans, SEP_1_2026, SEP_1_2026 + timedelta(days=5), NY) == []


def test_zero_cost_plan_never_yields_a_ratio():
    start, end = SEP_1_2026, SEP_1_2026 + timedelta(days=3)
    plan = {"plan_id": 1, "tool_key": "opencode", "name": "Free tier", "amount_usd": Decimal("0"), "cadence": "monthly", "start_date": date(2026, 9, 1)}
    groups = build_groups([plan], start, end, NY)
    row = assemble_group_valuation(
        groups[0],
        [{"tool_key": "opencode", "computed_cost_usd": Decimal("12"), "input_tokens": 100_000, "occurred_at": start}],
        [],
        [],
    )
    assert row["multipleBasis"] == "unavailable"
    assert row["multiple"] is None
