"""What Yarra Valley Water charges for the water that goes through the meter.

Prices are approved by the Essential Services Commission and change on 1 July,
so a tariff is a dated thing rather than a number. Water used in March is
charged at March's rate no matter when it is added up, which matters here
because the integration rewrites stretches of history when the portal revises
them: a repair must reprice those hours at the rate in force then, not today's.

The steps are not a daily allowance, which is the easiest thing to get wrong
about this tariff. The pricing handbook sets the first step at "440 litres
times the number of days in the meter reading period", so a whole quarter's
water is pooled and only then split across the steps. Charging each day on its
own is not the same sum and never costs less, because the steps rise: a garden
watered hard on four days of the month reaches step 3 on those days, where the
bill pools them with the quiet days and may not leave step 1 at all. For usage
that barely varies the two agree to within about a percent; for usage that
comes in bursts the daily reading can overstate the bill by a quarter.

Rates here are the residential ones. Concessions are a rebate applied to the
bill rather than a different tariff, so they do not appear. Prices before the
earliest table are not guessed at: see `tariff_on`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import StrEnum

LITRES_IN_A_KILOLITRE = 1000


class CustomerType(StrEnum):
    """Which set of rates an address is charged.

    Yarra Valley Water charges less per kilolitre where it is not also taking
    the sewage away, so this is not cosmetic: the step 1 rate differs by nearly
    a dollar.
    """

    WATER_AND_SEWER = "water_and_sewer"
    WATER_ONLY = "water_only"


@dataclass(frozen=True)
class Tariff:
    """One year's rates, and the day they took effect.

    The steps are given per day because that is how the handbook writes them.
    They become a volume only once multiplied by the days in the meter reading
    period, which is what `cost_of` does.
    """

    effective_from: date
    step_1_per_kilolitre: float
    step_2_per_kilolitre: float
    step_3_per_kilolitre: float
    step_1_litres_a_day: int = 440
    step_2_litres_a_day: int = 880


# Oldest first. Each 1 July adds an entry rather than editing one, so that a
# history repair still reaches the rate that applied at the time.
TARIFFS: dict[CustomerType, tuple[Tariff, ...]] = {
    CustomerType.WATER_AND_SEWER: (
        Tariff(date(2026, 7, 1), 3.8313, 5.0268, 5.8403),
    ),
    CustomerType.WATER_ONLY: (
        Tariff(date(2026, 7, 1), 2.8594, 3.6548, 5.4145),
    ),
}

EARLIEST_TARIFF = min(
    tariff.effective_from for rates in TARIFFS.values() for tariff in rates
)


def tariff_on(customer_type: CustomerType, day: date) -> Tariff | None:
    """The rates in force on `day`, or None if they predate the published ones.

    None rather than the oldest known rate, because pricing 2024's water at
    2026's rates would be wrong by whatever the increases since have been, and
    a figure that is quietly wrong is worse than one that is missing. The
    caller leaves the hour unpriced and says so.
    """
    in_force = [t for t in TARIFFS[customer_type] if t.effective_from <= day]
    return in_force[-1] if in_force else None


def _cost_up_to(volume_litres: float, days_in_period: int, tariff: Tariff) -> float:
    """What a period's water costs once `volume_litres` of it have been used."""
    first = tariff.step_1_litres_a_day * days_in_period
    second = tariff.step_2_litres_a_day * days_in_period
    step_1 = min(volume_litres, first)
    step_2 = min(max(volume_litres - first, 0.0), second - first)
    step_3 = max(volume_litres - second, 0.0)
    return (
        step_1 * tariff.step_1_per_kilolitre
        + step_2 * tariff.step_2_per_kilolitre
        + step_3 * tariff.step_3_per_kilolitre
    ) / LITRES_IN_A_KILOLITRE


def cost_of(
    litres: float,
    used_before: float,
    days_in_period: int,
    tariff: Tariff,
) -> float:
    """What `litres` cost, with `used_before` already used in the same period.

    Worked out as the difference between the period's bill before and after, so
    an hour that crosses a step boundary is split across the two rates without
    anything here having to know it happened.
    """
    if litres <= 0 or days_in_period <= 0:
        return 0.0
    before = _cost_up_to(used_before, days_in_period, tariff)
    after = _cost_up_to(used_before + litres, days_in_period, tariff)
    return after - before
