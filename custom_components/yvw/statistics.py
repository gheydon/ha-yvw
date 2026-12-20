"""Import metered readings into Home Assistant's long-term statistics.

The portal publishes consumption a day or so after the fact, so the readings can
never be recorded as they happen. Instead they are written straight into the
statistics tables as external statistics, timestamped with the hour they
actually belong to. That is what makes past usage show up on the Water
dashboard, and it is what lets the integration heal gaps after Home Assistant
has been offline.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import VolumeConverter

from .api import UsageReading
from .const import (
    CONF_ACCOUNT_ID,
    CONF_STATISTIC_ID,
    DOMAIN,
    MAX_HISTORY_DAYS,
)

_LOGGER = logging.getLogger(__name__)

_UNSAFE_ID_CHARS = re.compile(r"[^a-z0-9_]")


def statistic_id_for(identifier: str) -> str:
    """Return the external statistic id an identifier gives.

    The identifier is the account's, for anything new. The series is a record
    of water used at a property, which continues across the meter being
    replaced, and a swap must not start a second one: the sum is cumulative, so
    a new series would begin again at zero and the Water dashboard would have
    to be pointed somewhere else to see it.

    It still takes whatever it is given, because the migration needs it to work
    out the name an older entry was using when the serial was the identifier.
    """
    slug = _UNSAFE_ID_CHARS.sub("_", identifier.lower())
    return f"{DOMAIN}:water_consumption_{slug}"


def statistic_id_in(data: Mapping[str, Any]) -> str:
    """Return the series an entry records to.

    Normally the account's, which is what a new entry gets. An entry set up
    before identity moved off the meter serial names the series it has been
    writing to all along, and that is used instead so its history continues
    where it is.
    """
    return data.get(CONF_STATISTIC_ID) or statistic_id_for(data[CONF_ACCOUNT_ID])


def _metadata(statistic_id: str, address: str) -> StatisticMetaData:
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=f"{address} water consumption",
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_class=VolumeConverter.UNIT_CLASS,
        unit_of_measurement=UnitOfVolume.LITERS,
    )


async def async_insert_statistics(
    hass: HomeAssistant,
    statistic_id: str,
    address: str,
    readings: list[UsageReading],
) -> list[UsageReading]:
    """Record readings into the meter's statistics and return the ones added.

    Normally this only appends: readings at or before the newest stored hour are
    skipped, so a poll overlapping what is already recorded costs nothing.

    But the portal is re-read over a rolling window every time, which means a
    stretch of history that went in wrong can be put right rather than left
    there. If any hour in the window disagrees with what is stored, or is
    missing from it, everything from that hour onwards is written again with the
    running total recalculated. Appending alone could never repair that, because
    a sum that is short stays short for every hour that follows it.
    """
    if not readings:
        return []

    last_stats = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, statistic_id, True, {"sum"}
    )

    if last_stats and last_stats.get(statistic_id):
        last_row = last_stats[statistic_id][0]
        running_sum = float(last_row.get("sum") or 0.0)
        last_start = last_row["start"]
    else:
        _LOGGER.debug("No existing statistics for %s; starting a new series", statistic_id)
        running_sum = 0.0
        last_start = None

    ordered = sorted(readings, key=lambda item: item.start)
    repair_from = await _async_first_disagreement(hass, statistic_id, ordered)

    if repair_from is not None:
        running_sum, last_start = await _async_total_before(hass, statistic_id, repair_from)
        _LOGGER.warning(
            "Rewriting %s from %s: the stored history disagrees with the portal there",
            statistic_id,
            repair_from,
        )

    statistics: list[StatisticData] = []
    added: list[UsageReading] = []
    for reading in ordered:
        if last_start is not None and reading.start.timestamp() <= last_start:
            continue
        running_sum += reading.litres
        added.append(reading)
        statistics.append(StatisticData(start=reading.start, state=reading.litres, sum=running_sum))

    if not statistics:
        return []

    _LOGGER.debug(
        "Adding %s hourly statistics to %s (through %s)",
        len(statistics),
        statistic_id,
        statistics[-1]["start"],
    )
    async_add_external_statistics(hass, _metadata(statistic_id, address), statistics)
    return added


async def _async_stored_rows(
    hass: HomeAssistant, statistic_id: str, start: datetime, end: datetime
) -> list[dict]:
    """Return the hourly rows already stored for a window."""
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        end,
        {statistic_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return rows.get(statistic_id, [])


async def async_hourly_litres(
    hass: HomeAssistant, statistic_id: str, start: datetime, end: datetime
) -> list[tuple[datetime, float]]:
    """Return (hour, litres) for every hour stored in a window, oldest first.

    The readings a poll holds reach back hours, not weeks, so anything that
    spans days has to be asked of the statistics instead. They are the better
    source anyway: complete, already backfilled to wherever the meter's history
    began, and unaffected by a restart.

    Hours the meter never reported are absent rather than zero. A gap is not a
    quiet hour — the meter saying nothing and the meter saying nothing happened
    are different claims, and only the second one is evidence.
    """
    rows = await _async_stored_rows(hass, statistic_id, start, end)
    hours: list[tuple[datetime, float]] = []
    for row in rows:
        state = row.get("state")
        if state is None:
            continue
        hours.append((dt_util.utc_from_timestamp(row["start"]), float(state)))
    hours.sort()
    return hours


async def _async_first_disagreement(
    hass: HomeAssistant, statistic_id: str, ordered: list[UsageReading]
) -> datetime | None:
    """Return the first hour the stored history does not match the portal.

    Only hours the portal has actually reported are compared. A stored hour with
    nothing against it is left alone: the meter not reporting an hour is normal
    and is not the same as the record being wrong.
    """
    first = ordered[0].start
    # The window end is exclusive, so reach past the last hour to see it.
    last = ordered[-1].start + timedelta(hours=1)
    stored = await _async_stored_rows(hass, statistic_id, first, last)
    if not stored:
        return None

    by_start = {row["start"]: row for row in stored}
    for reading in ordered:
        row = by_start.get(reading.start.timestamp())
        if row is None:
            # Nothing stored yet for this hour. Only a problem if later hours
            # are stored, which would mean this one was skipped rather than
            # simply not reached yet.
            if reading.start.timestamp() < max(by_start):
                return reading.start
            continue
        state = row.get("state")
        if state is None or abs(float(state) - reading.litres) > 0.001:
            return reading.start
    return None


async def _async_total_before(
    hass: HomeAssistant, statistic_id: str, moment: datetime
) -> tuple[float, float | None]:
    """Return the running total and hour immediately before a point in time."""
    window_start = moment - timedelta(days=MAX_HISTORY_DAYS + 1)
    rows = await _async_stored_rows(hass, statistic_id, window_start, moment)
    earlier = [row for row in rows if row["start"] < moment.timestamp()]
    if not earlier:
        return 0.0, None
    last = max(earlier, key=lambda row: row["start"])
    return float(last.get("sum") or 0.0), last["start"]
