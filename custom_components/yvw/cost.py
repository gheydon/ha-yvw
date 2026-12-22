"""Turn recorded water consumption into what that water costs.

The cost series is derived rather than fetched. The portal never says what an
hour cost — it only says how much water went through the meter — so this reads
back the consumption statistics that have already been written and prices them.
Deriving it that way means the repair the consumption series already does is
inherited for free: put the litres right and the dollars follow.

Pricing cannot be done an hour at a time. Water is charged in rising steps
measured across a whole meter reading period, so what an hour costs depends on
how much water the period had already used before it. Each hour is therefore
priced in order from the start of its period, carrying the running volume
along, and an hour that takes the period across a step boundary is split
between the two rates.

Only closed periods can be priced exactly, because only a bill says how long
a period actually was. The period still open is priced against the date the
portal expects to read the meter next, which fixes its length and so keeps the
figures from wandering day to day. When the bill finally lands and names a
different date, the period changes length and every hour in it is priced
again — which is the right answer arriving late rather than a wrong one being
left alone.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta, tzinfo

from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.core import HomeAssistant

from .api import BillingPeriod, UsageReading
from .const import DOMAIN
from .statistics import async_hourly_litres, async_total_before
from .tariff import CustomerType, cost_of, tariff_on

_LOGGER = logging.getLogger(__name__)


def cost_statistic_id_for(consumption_statistic_id: str) -> str:
    """Name the cost series after the consumption series it is derived from.

    The two sit together in the statistics list, and the cost series inherits
    whatever the consumption one is called — which since the meter-following
    change is the account rather than a serial that can be replaced.
    """
    _, _, tail = consumption_statistic_id.partition(":")
    return f"{DOMAIN}:{tail.replace('water_consumption', 'water_cost', 1)}"


def _metadata(statistic_id: str, address: str, currency: str) -> StatisticMetaData:
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=f"{address} water cost",
        source=DOMAIN,
        statistic_id=statistic_id,
        # Money converts to nothing, but the key has to be there: Home
        # Assistant warns when it is missing and stops accepting it without.
        unit_class=None,
        unit_of_measurement=currency,
    )


def periods_including_open(
    billed: Sequence[BillingPeriod], next_meter_read: date | None
) -> list[BillingPeriod]:
    """Add the period still in progress to the ones already billed.

    It runs from the last bill's closing read to the next one due. Without
    either date its length is unknown, and a period of unknown length cannot be
    priced at all, so it is left out rather than guessed at.
    """
    periods = sorted(billed, key=lambda period: period.start)
    if not periods or next_meter_read is None:
        return periods
    open_from = periods[-1].end
    if next_meter_read <= open_from:
        return periods
    return [*periods, BillingPeriod(start=open_from, end=next_meter_read)]


def _period_for(periods: Sequence[BillingPeriod], day: date) -> BillingPeriod | None:
    for period in periods:
        if period.covers(day):
            return period
    return None


async def async_refresh_cost(
    hass: HomeAssistant,
    *,
    cost_statistic_id: str,
    consumption_statistic_id: str,
    address: str,
    currency: str,
    recompute_from: datetime,
    in_hand: Sequence[UsageReading] = (),
    periods: Sequence[BillingPeriod],
    customer_type: CustomerType,
    portal_tz: tzinfo,
) -> int:
    """Price every recorded hour from `recompute_from` on, and return how many.

    Pricing restarts at the beginning of whichever period `recompute_from`
    falls in, because an hour's cost depends on the water used before it in the
    same period and a running volume cannot be picked up halfway.
    """
    if not periods:
        _LOGGER.debug("No billing periods are known, so nothing can be priced yet")
        return 0

    first_day = recompute_from.astimezone(portal_tz).date()
    period = _period_for(periods, first_day)
    if period is None:
        _LOGGER.debug("No billing period covers %s, so nothing is priced there", first_day)
        return 0

    # The period's water starts the day after the read that opened it.
    window_start = datetime.combine(
        period.start + timedelta(days=1), time.min, tzinfo=portal_tz
    ).astimezone(UTC)
    window_end = datetime.now(UTC) + timedelta(hours=1)

    # Both sources, because the recorder writes statistics from a queue: the
    # hours this poll just stored are not readable yet, and pricing would trail
    # a poll behind for want of them. The poll's own readings are the portal's
    # current truth for the hours they cover, so they win where the two meet —
    # which is also what reprices an hour the portal has since revised.
    litres_by_hour = dict(
        await async_hourly_litres(hass, consumption_statistic_id, window_start, window_end)
    )
    litres_by_hour.update(
        (reading.start.astimezone(UTC), reading.litres)
        for reading in in_hand
        if window_start <= reading.start.astimezone(UTC) <= window_end
    )
    if not litres_by_hour:
        return 0
    hours = sorted(litres_by_hour.items())

    running_sum, _ = await async_total_before(hass, cost_statistic_id, window_start)

    rows: list[StatisticData] = []
    used_in_period = 0.0
    current = period
    unpriced = 0

    for moment, litres in hours:
        day = moment.astimezone(portal_tz).date()
        if not current.covers(day):
            found = _period_for(periods, day)
            if found is None:
                # Past the last period the portal knows about. Stop rather than
                # price it against a length nobody has stated.
                unpriced += 1
                continue
            if found is not current:
                current = found
                used_in_period = 0.0

        rates = tariff_on(customer_type, day)
        if rates is None:
            unpriced += 1
            continue

        money = cost_of(litres, used_in_period, current.days, rates)
        used_in_period += litres
        running_sum += money
        rows.append(StatisticData(start=moment, state=round(money, 4), sum=round(running_sum, 4)))

    if unpriced:
        _LOGGER.debug(
            "Left %s hours unpriced: no published tariff or billing period covers them",
            unpriced,
        )
    if not rows:
        return 0

    _LOGGER.debug(
        "Pricing %s hours into %s (through %s)", len(rows), cost_statistic_id, rows[-1]["start"]
    )
    async_add_external_statistics(hass, _metadata(cost_statistic_id, address, currency), rows)
    return len(rows)
