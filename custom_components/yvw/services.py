"""Actions for asking the stored history questions a template cannot.

Consumption is written as external statistics, which the recorder keeps but
templates cannot read. That is the right place for it — it is what puts the
water on the Energy dashboard, backfilled to wherever the meter's history
began — but it leaves no way to ask a question of the past.

A sensor does not solve this on its own. Its history starts the day it is
created, so choosing a threshold from one means waiting weeks for the data to
accumulate, while the figures needed to choose it are already stored. An action
can read them now, which is what issue 5 asked for.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.selector import (
    ConfigEntrySelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    MAX_QUIET_UNDER_LITRES,
    SERVICE_GET_QUIET_HOURS,
)
from .statistics import async_hourly_litres

_LOGGER = logging.getLogger(__name__)

ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_DAYS = "days"
ATTR_QUIET_UNDER_LITRES = "quiet_under_litres"

DEFAULT_DAYS = 30

# A year is more than anyone needs to pick a threshold, and the meter's own
# history is usually shorter. It is a guard against asking for a decade by
# accident, not a judgement about what is useful.
MAX_DAYS = 366

GET_QUIET_HOURS_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): ConfigEntrySelector({"integration": DOMAIN}),
        vol.Optional(ATTR_DAYS, default=DEFAULT_DAYS): NumberSelector(
            NumberSelectorConfig(
                min=1,
                max=MAX_DAYS,
                step=1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="days",
            )
        ),
        # Left out, the entry's own setting is used, so the answer matches what
        # the sensors are reporting. Given, any figure can be tried against the
        # same history without changing the setting and waiting to see.
        vol.Optional(ATTR_QUIET_UNDER_LITRES): NumberSelector(
            NumberSelectorConfig(
                min=0,
                max=MAX_QUIET_UNDER_LITRES,
                step=0.1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="L",
            )
        ),
    }
)


async def _async_get_quiet_hours(call: ServiceCall) -> ServiceResponse:
    """Return how many hours the water was off, day by day."""
    hass = call.hass
    entry = hass.config_entries.async_get_entry(call.data[ATTR_CONFIG_ENTRY_ID])
    if entry is None or entry.domain != DOMAIN:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entry_not_found",
        )
    if entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entry_not_loaded",
            translation_placeholders={"title": entry.title},
        )

    coordinator = entry.runtime_data
    under = float(call.data.get(ATTR_QUIET_UNDER_LITRES, coordinator.quiet_under_litres))
    days = int(call.data[ATTR_DAYS])

    end = dt_util.utcnow()
    start = end - timedelta(days=days)
    hourly = await async_hourly_litres(hass, coordinator.statistic_id, start, end)

    # Grouped in the portal's own timezone, so a day is the day the portal
    # means. Hours the meter never reported are simply absent: a day with 23 of
    # them had an hour go missing, which is worth seeing rather than counting
    # as a quiet hour it never claimed to be.
    by_day: dict[date, list[float]] = {}
    for moment, litres in hourly:
        by_day.setdefault(moment.astimezone(coordinator.portal_tz).date(), []).append(litres)

    return {
        "statistic_id": coordinator.statistic_id,
        "quiet_under_litres": under,
        "days": [
            {
                "date": day.isoformat(),
                "hours_reported": len(litres),
                "quiet_hours": sum(1 for hour in litres if hour < under),
                "litres": round(sum(litres), 3),
                "lowest_hour_litres": round(min(litres), 3),
            }
            for day, litres in sorted(by_day.items())
        ],
    }


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the integration's actions.

    Registered once for the integration rather than per entry: the entry to ask
    about is an argument, which is how an action can be called before anyone
    knows which meter they mean.
    """
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_QUIET_HOURS,
        _async_get_quiet_hours,
        schema=GET_QUIET_HOURS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
