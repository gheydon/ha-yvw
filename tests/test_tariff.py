"""Tests for the water rates and how a period's water is charged against them.

The step tariff is the easiest thing here to get subtly wrong, and wrong by a
quarter rather than by a rounding error. These pin the published numbers and
the one property the whole design rests on: that a period's water is pooled
before it is split across the steps.
"""

from __future__ import annotations

from datetime import date

import pytest

from custom_components.yvw.tariff import (
    TARIFFS,
    CustomerType,
    cost_of,
    tariff_on,
)

TODAY = date(2026, 12, 22)


def test_the_published_rates_are_what_the_handbook_says() -> None:
    """Taken from the 2026-27 pricing handbook, effective 1 July 2026."""
    both = tariff_on(CustomerType.WATER_AND_SEWER, TODAY)
    assert (both.step_1_per_kilolitre, both.step_2_per_kilolitre, both.step_3_per_kilolitre) == (
        3.8313,
        5.0268,
        5.8403,
    )
    water = tariff_on(CustomerType.WATER_ONLY, TODAY)
    assert (
        water.step_1_per_kilolitre,
        water.step_2_per_kilolitre,
        water.step_3_per_kilolitre,
    ) == (2.8594, 3.6548, 5.4145)
    # Same thresholds for both; only the rates differ.
    assert both.step_1_litres_a_day == water.step_1_litres_a_day == 440
    assert both.step_2_litres_a_day == water.step_2_litres_a_day == 880


def test_water_only_is_cheaper_at_every_step() -> None:
    """Which is why the customer type cannot be guessed at."""
    both = tariff_on(CustomerType.WATER_AND_SEWER, TODAY)
    water = tariff_on(CustomerType.WATER_ONLY, TODAY)
    assert water.step_1_per_kilolitre < both.step_1_per_kilolitre
    assert water.step_2_per_kilolitre < both.step_2_per_kilolitre
    assert water.step_3_per_kilolitre < both.step_3_per_kilolitre


@pytest.mark.parametrize("customer_type", list(CustomerType))
def test_water_used_before_the_published_rates_is_not_priced(
    customer_type: CustomerType,
) -> None:
    """A guessed price is worse than none: it would be wrong by every rise since."""
    assert tariff_on(customer_type, date(2024, 1, 1)) is None
    assert tariff_on(customer_type, date(2026, 6, 30)) is None
    # The day they took effect is priced, not the day after.
    assert tariff_on(customer_type, date(2026, 7, 1)) is not None


def test_each_years_rates_are_kept_rather_than_replaced() -> None:
    """A repair reprices old hours, so last year's rates have to stay reachable."""
    for rates in TARIFFS.values():
        assert list(rates) == sorted(rates, key=lambda t: t.effective_from)


def test_the_steps_are_measured_across_the_period_not_the_day() -> None:
    """440 litres times the days in the period, as the handbook puts it.

    Over 95 days the first step covers 41,800 litres, so 40,000 is still all at
    the cheapest rate however it was spread.
    """
    rates = tariff_on(CustomerType.WATER_AND_SEWER, TODAY)
    assert cost_of(40_000, 0, 95, rates) == pytest.approx(40 * 3.8313)


def test_an_hour_that_crosses_a_step_is_split_between_the_rates() -> None:
    """The boundary falls inside the hour, so the hour pays both rates."""
    rates = tariff_on(CustomerType.WATER_AND_SEWER, TODAY)
    boundary = 440 * 10  # 4,400 litres into a ten-day period.
    cost = cost_of(200, boundary - 100, 10, rates)
    assert cost == pytest.approx((100 * 3.8313 + 100 * 5.0268) / 1000)


def test_pricing_hour_by_hour_matches_pricing_the_period_at_once() -> None:
    """The property a running statistic depends on.

    The cost series is accumulated an hour at a time and can never go back and
    reconsider, so the sum of the parts has to equal the whole.
    """
    rates = tariff_on(CustomerType.WATER_AND_SEWER, TODAY)
    hours = [31.0, 2.5, 190.0, 7.25, 460.0, 0.0, 88.5] * 40
    running = 0.0
    piecemeal = 0.0
    for litres in hours:
        piecemeal += cost_of(litres, running, 90, rates)
        running += litres
    assert piecemeal == pytest.approx(cost_of(sum(hours), 0, 90, rates))


def test_charging_each_day_on_its_own_never_costs_less() -> None:
    """Why the per-day reading of the tariff had to be abandoned.

    The steps rise, so splitting a period into days and pricing each from zero
    can only push water up into dearer steps. For steady use the two nearly
    agree; for use that comes in bursts the daily reading overstates the bill
    badly, which is exactly the garden-watering case.
    """
    rates = tariff_on(CustomerType.WATER_AND_SEWER, TODAY)

    def as_billed(days: list[float]) -> float:
        return cost_of(sum(days), 0, len(days), rates)

    def day_by_day(days: list[float]) -> float:
        return sum(cost_of(litres, 0, 1, rates) for litres in days)

    steady = [520.0] * 29
    lumpy = [150.0] * 25 + [2500.0] * 4

    assert day_by_day(steady) >= as_billed(steady)
    assert day_by_day(lumpy) > as_billed(lumpy)
    # Within a whisker when usage barely varies...
    assert day_by_day(steady) == pytest.approx(as_billed(steady), rel=0.02)
    # ...and a quarter out when it does not.
    assert day_by_day(lumpy) > as_billed(lumpy) * 1.2


def test_a_longer_period_is_allowed_more_water_at_the_cheapest_rate() -> None:
    """85 and 95 day quarters are not charged the same for the same water."""
    rates = tariff_on(CustomerType.WATER_AND_SEWER, TODAY)
    water = 40_000.0
    assert cost_of(water, 0, 95, rates) < cost_of(water, 0, 85, rates)


def test_nothing_is_charged_for_nothing() -> None:
    rates = tariff_on(CustomerType.WATER_AND_SEWER, TODAY)
    assert cost_of(0, 1000, 90, rates) == 0.0
    assert cost_of(-5, 1000, 90, rates) == 0.0
    # A period of no days has no thresholds to charge against.
    assert cost_of(100, 0, 0, rates) == 0.0
