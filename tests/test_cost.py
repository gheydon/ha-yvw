"""Tests for the derived water cost series.

The cost of an hour is not a property of that hour. It depends on how much
water the billing period had already used, so these check the accumulation and
the boundaries rather than individual multiplications, which test_tariff covers.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.yvw.api import BillingPeriod, UsageReading
from custom_components.yvw.cost import (
    async_refresh_cost,
    cost_statistic_id_for,
    periods_including_open,
)
from custom_components.yvw.statistics import async_insert_statistics
from custom_components.yvw.tariff import CustomerType, cost_of, tariff_on

MELBOURNE = ZoneInfo("Australia/Melbourne")
ACCOUNT = "1234567890"
CONSUMPTION = f"yvw:water_consumption_{ACCOUNT}"
COST = f"yvw:water_cost_{ACCOUNT}"
ADDRESS = "1 Example St, Suburb, Vic, 3000"

# A period well inside the published rates.
PERIOD = BillingPeriod(start=date(2026, 8, 31), end=date(2026, 12, 3))


async def _stored(hass: HomeAssistant, statistic_id: str) -> list[dict]:
    await async_wait_recording_done(hass)
    stats = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {statistic_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return stats.get(statistic_id, [])


async def _record(hass: HomeAssistant, first: datetime, litres: list[float]) -> None:
    readings = [
        UsageReading(start=first + timedelta(hours=index), litres=value)
        for index, value in enumerate(litres)
    ]
    await async_insert_statistics(hass, CONSUMPTION, ADDRESS, readings)
    await async_wait_recording_done(hass)


async def _price(hass: HomeAssistant, when: datetime, **kwargs) -> int:
    return await async_refresh_cost(
        hass,
        cost_statistic_id=COST,
        consumption_statistic_id=CONSUMPTION,
        address=ADDRESS,
        currency="AUD",
        recompute_from=when,
        periods=kwargs.pop("periods", [PERIOD]),
        customer_type=kwargs.pop("customer_type", CustomerType.WATER_AND_SEWER),
        portal_tz=MELBOURNE,
    )


def test_the_cost_series_is_named_after_the_consumption_series() -> None:
    """They sit together in the statistics list, whatever the account is called."""
    assert cost_statistic_id_for("yvw:water_consumption_1234567890") == (
        "yvw:water_cost_1234567890"
    )
    # Installs from before the meter-following change are still named for a serial.
    assert cost_statistic_id_for("yvw:water_consumption_yaw0000001") == (
        "yvw:water_cost_yaw0000001"
    )


def test_the_period_in_progress_is_added_to_the_billed_ones() -> None:
    """It runs from the last bill's closing read to the next read due."""
    periods = periods_including_open([PERIOD], date(2027, 3, 5))
    assert len(periods) == 2
    assert periods[-1] == BillingPeriod(start=PERIOD.end, end=date(2027, 3, 5))
    assert periods[-1].days == 92


def test_a_period_of_unknown_length_is_left_out_rather_than_guessed() -> None:
    """Without the next read date there is no length, and so no thresholds."""
    assert periods_including_open([PERIOD], None) == [PERIOD]
    # A read date that has already been billed opens nothing.
    assert periods_including_open([PERIOD], PERIOD.end) == [PERIOD]
    assert periods_including_open([], date(2027, 3, 5)) == []


async def test_the_period_length_sets_the_step_rather_than_the_day(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """A single enormous day stays at the cheapest rate if the period allows it.

    4,000 litres in one day is nine times the 440 the steps are written in, and
    a per-day reading would charge most of it at step 3. Pooled across a 94-day
    period it is nowhere near the first boundary.
    """
    first = datetime(2026, 9, 1, 0, 0, tzinfo=MELBOURNE)
    await _record(hass, first, [1000.0] * 4)
    assert await _price(hass, first) == 4

    rows = await _stored(hass, COST)
    assert len(rows) == 4
    rates = tariff_on(CustomerType.WATER_AND_SEWER, date(2026, 9, 1))
    assert rows[-1]["sum"] == pytest.approx(4 * 1000 * rates.step_1_per_kilolitre / 1000, abs=1e-3)


async def test_water_is_charged_more_once_the_period_passes_a_step(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The same hour costs more later in a period than it did early on."""
    first = datetime(2026, 9, 1, 0, 0, tzinfo=MELBOURNE)
    # A short period, so the boundary is reached within the test's hours.
    short = BillingPeriod(start=date(2026, 8, 31), end=date(2026, 9, 10))
    await _record(hass, first, [5000.0] * 4)
    assert await _price(hass, first, periods=[short]) == 4

    rows = await _stored(hass, COST)
    hourly = [row["state"] for row in rows]
    assert hourly[0] < hourly[-1], "the later hour should have reached a dearer step"
    # And the total matches pricing the whole volume in one go.
    rates = tariff_on(CustomerType.WATER_AND_SEWER, date(2026, 9, 1))
    assert rows[-1]["sum"] == pytest.approx(cost_of(20_000, 0, short.days, rates), abs=1e-3)


async def test_the_running_volume_restarts_with_each_period(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """A new period starts at the cheapest step again, as a new bill does."""
    # The first period covers 1 September alone, the second from 2 September.
    one = BillingPeriod(start=date(2026, 8, 31), end=date(2026, 9, 1))
    two = BillingPeriod(start=date(2026, 9, 1), end=date(2026, 9, 5))
    first = datetime(2026, 9, 1, 0, 0, tzinfo=MELBOURNE)
    # Enough on the first day to climb the steps, then the same again after the
    # period turns over.
    await _record(hass, first, [3000.0] * 24 + [3000.0] * 24)
    assert await _price(hass, first, periods=[one, two]) > 0

    rows = await _stored(hass, COST)
    # The first hour of the second period is back at the opening rate, so it
    # costs less than the last hour of the first.
    last_of_one = rows[23]["state"]
    first_of_two = rows[24]["state"]
    assert first_of_two < last_of_one


async def test_hours_no_period_covers_are_left_unpriced(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Rather than charged against a length nobody has stated."""
    first = datetime(2026, 9, 1, 0, 0, tzinfo=MELBOURNE)
    await _record(hass, first, [100.0] * 4)
    # A period that ends before these hours begin.
    stale = BillingPeriod(start=date(2026, 5, 1), end=date(2026, 7, 31))
    assert await _price(hass, first, periods=[stale]) == 0
    assert await _stored(hass, COST) == []


async def test_nothing_is_priced_without_a_period(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    first = datetime(2026, 9, 1, 0, 0, tzinfo=MELBOURNE)
    await _record(hass, first, [100.0] * 4)
    assert await _price(hass, first, periods=[]) == 0
    assert await _stored(hass, COST) == []


async def test_water_used_before_the_published_rates_is_not_priced(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The portal's history can reach back further than the rates do."""
    first = datetime(2026, 6, 1, 0, 0, tzinfo=MELBOURNE)
    await _record(hass, first, [100.0] * 4)
    old = BillingPeriod(start=date(2026, 5, 1), end=date(2026, 7, 31))
    assert await _price(hass, first, periods=[old]) == 0
    assert await _stored(hass, COST) == []


async def test_a_bill_that_changes_the_period_reprices_its_hours(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The whole reason the open period is priced provisionally.

    While the period is open its length is what the portal expects. When the
    bill lands saying it ran longer, the steps sit further out and every hour
    in it is worth less than it was.
    """
    first = datetime(2026, 9, 1, 0, 0, tzinfo=MELBOURNE)
    await _record(hass, first, [5000.0] * 6)

    expected = BillingPeriod(start=date(2026, 8, 31), end=date(2026, 9, 8))
    await _price(hass, first, periods=[expected])
    provisional = (await _stored(hass, COST))[-1]["sum"]

    actual = BillingPeriod(start=date(2026, 8, 31), end=date(2026, 9, 14))
    await _price(hass, first, periods=[actual])
    final = (await _stored(hass, COST))[-1]["sum"]

    assert final < provisional, "a longer period allows more water at the cheaper step"
    rates = tariff_on(CustomerType.WATER_AND_SEWER, date(2026, 9, 1))
    assert final == pytest.approx(cost_of(30_000, 0, actual.days, rates), abs=1e-3)


async def test_pricing_twice_does_not_double_the_total(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Statistics are written by hour, so a repeat must overwrite, not append."""
    first = datetime(2026, 9, 1, 0, 0, tzinfo=MELBOURNE)
    await _record(hass, first, [500.0] * 5)
    await _price(hass, first)
    once = await _stored(hass, COST)
    await _price(hass, first)
    twice = await _stored(hass, COST)
    assert len(twice) == len(once)
    assert twice[-1]["sum"] == pytest.approx(once[-1]["sum"])


async def test_hours_are_priced_on_the_poll_that_recorded_them(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Deliberately without waiting for the recorder to catch up.

    Statistics are written from a queue, so the hours a poll has just stored
    cannot be read back during that same poll. Pricing therefore takes the
    poll's own readings as well as the stored ones; without that it would trail
    a poll behind, and a fresh install would show no cost at all until the next
    one came round.
    """
    first = datetime(2026, 9, 1, 0, 0, tzinfo=MELBOURNE)
    readings = [
        UsageReading(start=first + timedelta(hours=index), litres=250.0) for index in range(4)
    ]
    await async_insert_statistics(hass, CONSUMPTION, ADDRESS, readings)

    priced = await async_refresh_cost(
        hass,
        cost_statistic_id=COST,
        consumption_statistic_id=CONSUMPTION,
        address=ADDRESS,
        currency="AUD",
        recompute_from=first,
        in_hand=readings,
        periods=[PERIOD],
        customer_type=CustomerType.WATER_AND_SEWER,
        portal_tz=MELBOURNE,
    )

    assert priced == 4, "the hours in hand should have been priced without a round trip"


async def test_the_portals_latest_reading_wins_over_the_stored_one(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """A revised hour is repriced, not left at what it first looked like."""
    first = datetime(2026, 9, 1, 0, 0, tzinfo=MELBOURNE)
    await _record(hass, first, [100.0, 100.0])
    await _price(hass, first)
    before = (await _stored(hass, COST))[-1]["sum"]

    revised = [
        UsageReading(start=first, litres=100.0),
        UsageReading(start=first + timedelta(hours=1), litres=900.0),
    ]
    await async_refresh_cost(
        hass,
        cost_statistic_id=COST,
        consumption_statistic_id=CONSUMPTION,
        address=ADDRESS,
        currency="AUD",
        recompute_from=first,
        in_hand=revised,
        periods=[PERIOD],
        customer_type=CustomerType.WATER_AND_SEWER,
        portal_tz=MELBOURNE,
    )

    assert (await _stored(hass, COST))[-1]["sum"] > before
