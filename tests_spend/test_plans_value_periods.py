"""Unit tests for Plans & Value period bounds and configured-cost accrual."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from spend_app.plans_value_periods import (
    PeriodBounds,
    accrue_plans_cost,
    accrue_term_cost,
    period_bounds,
    resolve_period_bounds,
    term_effective_window,
)
from spend_app.subscriptions import daily_cost
from spend_app.timeutil import local_day

UTC = timezone.utc
NY = ZoneInfo("America/New_York")


# ---------------------------------------------------------------------------
# Period resolution
# ---------------------------------------------------------------------------


def test_this_month_from_local_month_start_through_as_of():
    # asOf = Sep 9 00:00 America/New_York → half-open [Sep 1, Sep 9)
    as_of = datetime(2026, 9, 9, 0, 0, tzinfo=NY).astimezone(UTC)
    start, end, local_start, local_end = resolve_period_bounds("this_month", as_of, NY)

    assert start == datetime(2026, 9, 1, 4, tzinfo=UTC)  # EDT midnight
    assert end == as_of
    assert local_start == date(2026, 9, 1)
    assert local_end == date(2026, 9, 8)


def test_this_month_partial_day_includes_as_of_local_date():
    as_of = datetime(2026, 9, 9, 12, 0, tzinfo=NY).astimezone(UTC)
    start, end, local_start, local_end = resolve_period_bounds("this_month", as_of, NY)
    assert start == datetime(2026, 9, 1, 4, tzinfo=UTC)
    assert end == as_of
    assert local_start == date(2026, 9, 1)
    assert local_end == date(2026, 9, 9)


def test_last_month_is_prior_full_calendar_month():
    as_of = datetime(2026, 9, 9, 18, 0, tzinfo=UTC)
    start, end, local_start, local_end = resolve_period_bounds("last_month", as_of, NY)
    assert start == datetime(2026, 8, 1, 4, tzinfo=UTC)
    assert end == datetime(2026, 9, 1, 4, tzinfo=UTC)
    assert local_start == date(2026, 8, 1)
    assert local_end == date(2026, 8, 31)


def test_last_month_across_year_boundary():
    as_of = datetime(2026, 1, 15, 12, 0, tzinfo=NY).astimezone(UTC)
    start, end, local_start, local_end = resolve_period_bounds("last_month", as_of, NY)
    # EST: Jan 1 midnight = 05:00 UTC; Dec 1 midnight = 05:00 UTC
    assert start == datetime(2025, 12, 1, 5, tzinfo=UTC)
    assert end == datetime(2026, 1, 1, 5, tzinfo=UTC)
    assert local_start == date(2025, 12, 1)
    assert local_end == date(2025, 12, 31)


def test_period_bounds_dataclass_matches_tuple():
    as_of = datetime(2026, 9, 9, 0, 0, tzinfo=NY).astimezone(UTC)
    bounds = period_bounds("this_month", as_of, NY)
    assert isinstance(bounds, PeriodBounds)
    assert bounds.as_tuple() == resolve_period_bounds("this_month", as_of, NY)


def test_unsupported_period_key_raises():
    with pytest.raises(ValueError, match="unsupported period"):
        resolve_period_bounds("ytd", datetime(2026, 9, 1, tzinfo=UTC), NY)


def test_this_cycle_is_not_resolved_as_a_calendar_month():
    with pytest.raises(ValueError, match="unsupported period"):
        resolve_period_bounds("this_cycle", datetime(2026, 9, 9, tzinfo=UTC), NY)


def test_cycle_window_prefers_weekly_over_five_hour():
    from spend_app.plans_value_periods import cycle_window_for_limits

    as_of = datetime(2026, 9, 9, 12, tzinfo=UTC)
    weekly_reset = as_of + timedelta(days=2)
    session_reset = as_of + timedelta(hours=3)
    window = cycle_window_for_limits(
        [("5h", session_reset), ("weekly", weekly_reset.isoformat())],
        as_of,
    )
    assert window is not None
    assert window.limit_key == "weekly"
    assert window.resets_at == weekly_reset
    assert window.start_utc == weekly_reset - timedelta(days=7)
    assert window.end_utc == as_of


def test_cycle_window_uses_five_hour_when_it_is_the_only_future_reset():
    from spend_app.plans_value_periods import cycle_window_for_limits

    as_of = datetime(2026, 9, 9, 12, tzinfo=UTC)
    session_reset = as_of + timedelta(hours=3)
    window = cycle_window_for_limits([("5h", session_reset)], as_of)
    assert window is not None
    assert window.limit_key == "5h"
    assert window.start_utc == session_reset - timedelta(hours=5)


def test_cycle_window_ignores_resets_without_a_known_duration_or_in_the_past():
    from spend_app.plans_value_periods import cycle_window_for_limits

    as_of = datetime(2026, 9, 9, 12, tzinfo=UTC)
    assert cycle_window_for_limits(
        [("cursor_models", as_of + timedelta(days=10))], as_of
    ) is None
    assert cycle_window_for_limits(
        [("weekly", as_of - timedelta(hours=1))], as_of
    ) is None
    assert cycle_window_for_limits([("weekly", None)], as_of) is None


def test_naive_as_of_treated_as_utc():
    as_of = datetime(2026, 9, 9, 4, 0, 0)  # naive == UTC Sep 9 04:00 == NY Sep 9 00:00
    start, end, local_start, local_end = resolve_period_bounds("this_month", as_of, NY)
    assert end == datetime(2026, 9, 9, 4, 0, tzinfo=UTC)
    assert local_end == date(2026, 9, 8)


# ---------------------------------------------------------------------------
# Term effective windows
# ---------------------------------------------------------------------------


def test_term_window_open_ended():
    start, end = term_effective_window(date(2026, 9, 1), None, NY)
    assert start == datetime(2026, 9, 1, 4, tzinfo=UTC)
    assert end is None


def test_term_window_inclusive_end_becomes_next_local_midnight():
    start, end = term_effective_window(date(2026, 9, 1), date(2026, 9, 30), NY)
    assert start == datetime(2026, 9, 1, 4, tzinfo=UTC)
    assert end == datetime(2026, 10, 1, 4, tzinfo=UTC)


def test_term_window_single_day():
    start, end = term_effective_window(date(2026, 9, 15), date(2026, 9, 15), NY)
    assert start == datetime(2026, 9, 15, 4, tzinfo=UTC)
    assert end == datetime(2026, 9, 16, 4, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Consolidated accrual table (independently specified literal expected Decimals)
# ---------------------------------------------------------------------------

ACCRUAL_CASES = [
    # (id, amount, cadence, term_start, term_end, win_start_utc, win_end_utc, tz, expected_decimal)
    ("sep_8d_monthly", "300", "monthly", date(2026, 9, 1), None, datetime(2026, 9, 1, 4, tzinfo=UTC), datetime(2026, 9, 9, 4, tzinfo=UTC), NY, Decimal("80")),
    ("aug_3d_monthly", "310", "monthly", date(2026, 8, 1), None, datetime(2026, 8, 1, 4, tzinfo=UTC), datetime(2026, 8, 4, 4, tzinfo=UTC), NY, Decimal("30")),
    ("q3_3d_quarterly", "400", "quarterly", date(2026, 8, 1), None, datetime(2026, 8, 1, 4, tzinfo=UTC), datetime(2026, 8, 4, 4, tzinfo=UTC), NY, Decimal("1200") / Decimal(92)),
    ("nonleap_3d_annual", "365", "annual", date(2026, 1, 1), None, datetime(2026, 8, 1, 4, tzinfo=UTC), datetime(2026, 8, 4, 4, tzinfo=UTC), NY, Decimal("3")),
    ("leap_feb29_annual", "366", "annual", date(2024, 1, 1), None, datetime(2024, 2, 29, 5, tzinfo=UTC), datetime(2024, 3, 1, 5, tzinfo=UTC), NY, Decimal("1")),
    ("leap_feb29_monthly", "29", "monthly", date(2024, 2, 1), None, datetime(2024, 2, 29, 0, tzinfo=UTC), datetime(2024, 3, 1, 0, tzinfo=UTC), UTC, Decimal("1")),
    ("nonleap_feb_monthly", "28", "monthly", date(2026, 2, 1), None, datetime(2026, 2, 1, 0, tzinfo=UTC), datetime(2026, 2, 2, 0, tzinfo=UTC), UTC, Decimal("1")),
    ("partial_half_day", "300", "monthly", date(2026, 9, 1), None, datetime(2026, 9, 1, 16, tzinfo=UTC), datetime(2026, 9, 2, 4, tzinfo=UTC), NY, Decimal("5")),
    ("dst_23h_full", "310", "monthly", date(2026, 3, 1), None, datetime(2026, 3, 8, 5, tzinfo=UTC), datetime(2026, 3, 9, 4, tzinfo=UTC), NY, Decimal("10")),
    ("dst_23h_half", "310", "monthly", date(2026, 3, 1), None, datetime(2026, 3, 8, 5, tzinfo=UTC), datetime(2026, 3, 8, 16, 30, tzinfo=UTC), NY, Decimal("5")),
    ("dst_25h_full", "300", "monthly", date(2026, 11, 1), None, datetime(2026, 11, 1, 4, tzinfo=UTC), datetime(2026, 11, 2, 5, tzinfo=UTC), NY, Decimal("10")),
    ("dst_25h_half", "300", "monthly", date(2026, 11, 1), None, datetime(2026, 11, 1, 4, tzinfo=UTC), datetime(2026, 11, 1, 16, 30, tzinfo=UTC), NY, Decimal("5")),
    ("ended_5d_overlap", "300", "monthly", date(2026, 8, 1), date(2026, 9, 5), datetime(2026, 9, 1, 4, tzinfo=UTC), datetime(2026, 9, 10, 4, tzinfo=UTC), NY, Decimal("50")),
    ("future_term_inert", "300", "monthly", date(2026, 10, 1), None, datetime(2026, 9, 1, 4, tzinfo=UTC), datetime(2026, 9, 9, 4, tzinfo=UTC), NY, Decimal("0")),
    ("before_term_start", "300", "monthly", date(2026, 9, 2), None, datetime(2026, 9, 1, 4, tzinfo=UTC), datetime(2026, 9, 2, 4, tzinfo=UTC), NY, Decimal("0")),
    ("empty_window", "300", "monthly", date(2026, 9, 1), None, datetime(2026, 9, 1, 4, tzinfo=UTC), datetime(2026, 9, 1, 4, tzinfo=UTC), NY, Decimal("0")),
]


@pytest.mark.parametrize(
    "case_id,amount,cadence,term_start,term_end,win_start,win_end,tz,expected",
    ACCRUAL_CASES,
    ids=[row[0] for row in ACCRUAL_CASES],
)
def test_accrue_term_cost_table(
    case_id, amount, cadence, term_start, term_end, win_start, win_end, tz, expected
):
    accrued = accrue_term_cost(Decimal(amount), cadence, term_start, term_end, win_start, win_end, tz)
    assert accrued == expected, case_id


def test_dst_local_day_durations_and_unrounded_intermediate_precision():
    assert local_day(date(2026, 3, 8), NY).duration == timedelta(hours=23)
    assert local_day(date(2026, 11, 1), NY).duration == timedelta(hours=25)
    # 3 days of $100/30 keeps full Decimal precision (not rounded per day to $3.33 x 3 = $9.99).
    accrued = accrue_term_cost(
        Decimal("100"),
        "monthly",
        date(2026, 9, 1),
        None,
        datetime(2026, 9, 1, 4, tzinfo=UTC),
        datetime(2026, 9, 4, 4, tzinfo=UTC),
        NY,
    )
    assert abs(accrued - Decimal("10")) < Decimal("1e-25")
    assert accrued != Decimal("9.99")
    assert daily_cost(366, "annual", date(2024, 2, 29)) == Decimal("1")
    assert daily_cost(28, "monthly", date(2026, 2, 1)) == Decimal("1")
    assert daily_cost(29, "monthly", date(2024, 2, 29)) == Decimal("1")


def test_case1_and_case6_accrue_plans_cost_across_price_change():
    as_of = datetime(2026, 9, 9, 0, 0, tzinfo=NY).astimezone(UTC)
    start, end, _, _ = resolve_period_bounds("this_month", as_of, NY)
    assert accrue_plans_cost(
        [{"amount_usd": 300, "cadence": "monthly", "start_date": "2026-09-01", "end_date": None}],
        start,
        end,
        NY,
    ) == Decimal("80")

    # $200/30 x 15 (= $100) + $300/30 x 5 (= $50) = $150 exact literal total.
    terms = [
        {"amount_usd": "200", "cadence": "monthly", "start_date": date(2026, 9, 1), "end_date": date(2026, 9, 15)},
        {"amount_usd": Decimal("300"), "cadence": "monthly", "start_date": "2026-09-16", "end_date": None},
    ]
    accrued = accrue_plans_cost(
        terms,
        datetime(2026, 9, 1, 4, tzinfo=UTC),
        datetime(2026, 9, 21, 4, tzinfo=UTC),
        NY,
    )
    assert abs(accrued - Decimal("150")) < Decimal("1e-25")
