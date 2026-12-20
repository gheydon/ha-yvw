"""Tests for the actions that read the stored history.

The point of the action is that it answers for the whole backfill, not only for
the time since the sensors were created, so these go through the real
statistics rather than a stub.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder import Recorder
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.yvw.api import AccountInfo, UsageReading
from custom_components.yvw.const import (
    CONF_ACCOUNT_ID,
    CONF_ADDRESS,
    CONF_METER_SERIAL,
    CONF_QUIET_UNDER_LITRES,
    CONF_SID,
    DOMAIN,
    SERVICE_GET_QUIET_HOURS,
)

MELBOURNE = ZoneInfo("Australia/Melbourne")
ACCOUNT = "1234567890"
METER = "YAW0000001"
ADDRESS = "1 Example St, Suburb, Vic, 3000"

# Two days of hours, with one quiet hour in each. Which calendar day each falls
# in depends on the timezone and on when the test runs, so the assertions add
# the days up rather than naming them.
PATTERN = [0.0 if hour % 24 == 3 else 5.0 for hour in range(48)]


def recent(litres: list[float]) -> list[UsageReading]:
    """Return hours running up to the most recent complete one."""
    last = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    first = last - timedelta(hours=len(litres) - 1)
    return [
        UsageReading(start=first + timedelta(hours=index), litres=value)
        for index, value in enumerate(litres)
    ]


async def setup_entry(hass: HomeAssistant, **options) -> MockConfigEntry:
    """Set the integration up with two days of recent readings stored."""
    config_entry = MockConfigEntry(
        version=2,
        domain=DOMAIN,
        title=ADDRESS,
        unique_id=ACCOUNT,
        options=options,
        data={
            CONF_SID: "session",
            CONF_ACCOUNT_ID: ACCOUNT,
            CONF_METER_SERIAL: METER,
            CONF_ADDRESS: ADDRESS,
        },
    )
    config_entry.add_to_hass(hass)
    api = AsyncMock()
    api.async_get_account.return_value = AccountInfo(
        account_id=ACCOUNT, address=ADDRESS, meter_serial=METER, has_usage=True
    )
    api.async_get_hourly_usage.return_value = recent(PATTERN)
    api.async_ping.return_value = None
    with (
        patch("custom_components.yvw.YvwAuraClient"),
        patch("custom_components.yvw.YvwApi", return_value=api),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    return config_entry


async def test_the_action_is_registered(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """It belongs to the integration, so setting up an entry should offer it."""
    await setup_entry(hass)

    assert hass.services.has_service(DOMAIN, SERVICE_GET_QUIET_HOURS)


async def test_it_reports_quiet_hours_day_by_day(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """The counts needed to pick a threshold, from history already stored."""
    config_entry = await setup_entry(hass)

    answer = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_QUIET_HOURS,
        {"config_entry_id": config_entry.entry_id, "days": 7},
        blocking=True,
        return_response=True,
    )

    assert answer["quiet_under_litres"] == 1.0
    days = answer["days"]
    assert days, "two days of readings were stored"
    assert sum(day["hours_reported"] for day in days) == len(PATTERN)
    assert sum(day["quiet_hours"] for day in days) == PATTERN.count(0.0)
    # Sorted oldest first, so a chart or a template can read it in order.
    assert [day["date"] for day in days] == sorted(day["date"] for day in days)


async def test_a_threshold_can_be_tried_without_committing_to_it(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """The whole point: try a figure against your own history before settling.

    Choosing it from a sensor's history instead would mean waiting weeks for
    data the integration already holds.
    """
    config_entry = await setup_entry(hass)

    answer = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_QUIET_HOURS,
        {"config_entry_id": config_entry.entry_id, "days": 7, "quiet_under_litres": 6.0},
        blocking=True,
        return_response=True,
    )

    # Every hour counts as quiet at six litres, where only two did at one.
    assert answer["quiet_under_litres"] == 6.0
    assert sum(day["quiet_hours"] for day in answer["days"]) == len(PATTERN)
    # And the entry's own setting is untouched by having tried it.
    assert config_entry.options.get(CONF_QUIET_UNDER_LITRES) is None


async def test_the_entry_s_own_threshold_is_used_by_default(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Left out, the answer should match what the sensors are reporting."""
    config_entry = await setup_entry(hass, **{CONF_QUIET_UNDER_LITRES: 6.0})

    answer = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_QUIET_HOURS,
        {"config_entry_id": config_entry.entry_id, "days": 7},
        blocking=True,
        return_response=True,
    )

    assert answer["quiet_under_litres"] == 6.0
    assert sum(day["quiet_hours"] for day in answer["days"]) == len(PATTERN)


async def test_an_entry_that_is_not_there_says_so(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """A stale id in a saved script should fail with something readable."""
    await setup_entry(hass)

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_QUIET_HOURS,
            {"config_entry_id": "does-not-exist", "days": 7},
            blocking=True,
            return_response=True,
        )


async def test_an_unloaded_entry_says_so(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """An entry with no session behind it has nothing to answer with.

    Named rather than raised as an attribute error on runtime_data, since the
    likeliest reason to be asking is that something has gone wrong already.
    """
    config_entry = await setup_entry(hass)
    await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.NOT_LOADED

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_QUIET_HOURS,
            {"config_entry_id": config_entry.entry_id, "days": 7},
            blocking=True,
            return_response=True,
        )
