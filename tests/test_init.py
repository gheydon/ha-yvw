"""Tests for setting up and tearing down the integration."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from homeassistant.components.recorder import Recorder
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.yvw.api import AccountInfo, UsageReading
from custom_components.yvw.const import (
    CONF_ACCOUNT_ID,
    CONF_ADDRESS,
    CONF_KEEPALIVE_MINUTES,
    CONF_METER_SERIAL,
    CONF_SID,
    DOMAIN,
)

MELBOURNE = ZoneInfo("Australia/Melbourne")
ACCOUNT = "1234567890"
METER = "YAW0000001"
ADDRESS = "1 Example St, Suburb, Vic, 3000"


def entry(**kwargs) -> MockConfigEntry:
    # Version 2 is a current entry: one set up since identity moved onto
    # the account. Entries left at version 1 are migrated, which
    # tests/test_migrate.py covers.
    return MockConfigEntry(
        version=2,
        domain=DOMAIN,
        title=ADDRESS,
        unique_id=ACCOUNT,
        **kwargs,
        data={
            CONF_SID: "session",
            CONF_ACCOUNT_ID: ACCOUNT,
            CONF_METER_SERIAL: METER,
            CONF_ADDRESS: ADDRESS,
        },
    )


def readings() -> list[UsageReading]:
    start = datetime(2026, 8, 20, 0, 0, tzinfo=MELBOURNE)
    return [
        UsageReading(start=start + timedelta(hours=index), litres=float(index + 1))
        for index in range(24)
    ]


async def _setup(hass: HomeAssistant, config_entry: MockConfigEntry) -> AsyncMock:
    config_entry.add_to_hass(hass)
    api = AsyncMock()
    api.async_get_account.return_value = AccountInfo(
        account_id=ACCOUNT, address=ADDRESS, meter_serial=METER, has_usage=True
    )
    api.async_get_hourly_usage.return_value = readings()
    api.async_ping.return_value = None
    with (
        patch("custom_components.yvw.YvwAuraClient"),
        patch("custom_components.yvw.YvwApi", return_value=api),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    return api


async def test_setup_creates_the_sensors(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """The integration should come up and expose its sensors."""
    config_entry = entry()
    await _setup(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED

    states = {
        entity_id: hass.states.get(entity_id).state
        for entity_id in hass.states.async_entity_ids("sensor")
    }
    assert len(states) == 7
    assert states["sensor.1_example_st_suburb_vic_3000_latest_hourly_usage"] == "24.0"
    assert states["sensor.1_example_st_suburb_vic_3000_last_full_day_usage"] == "300.0"
    assert states["sensor.1_example_st_suburb_vic_3000_quiet_hours_in_the_last_full_day"] == "0"
    # The last reading is stamped when the meter reported: the end of the hour.
    assert states["sensor.1_example_st_suburb_vic_3000_last_reading"] == "2026-08-20T14:00:00+00:00"


async def test_setup_records_the_history(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Setting up should backfill the statistics the Water dashboard reads."""
    from homeassistant.components.recorder.statistics import statistics_during_period
    from homeassistant.util import dt as dt_util

    await _setup(hass, entry())

    stats = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {f"{DOMAIN}:water_consumption_{ACCOUNT}"},
        "hour",
        None,
        {"state", "sum"},
    )
    rows = stats[f"{DOMAIN}:water_consumption_{ACCOUNT}"]
    assert len(rows) == 24
    assert rows[-1]["sum"] == 300


async def test_unload_stops_the_keepalive(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Nothing should keep talking to the portal after removal."""
    config_entry = entry()
    await _setup(hass, config_entry)
    coordinator = config_entry.runtime_data
    assert coordinator.keepalive_running is True

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.NOT_LOADED
    assert coordinator.keepalive_running is False


async def test_the_keepalive_interval_option_is_honoured(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Raising the interval is how the portal is talked to less often."""
    config_entry = entry(options={CONF_KEEPALIVE_MINUTES: 45})
    await _setup(hass, config_entry)

    assert config_entry.runtime_data.keepalive_interval == timedelta(minutes=45)


async def test_removing_an_entry_forgets_its_measurement(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Measurements are keyed by entry, so a removed one would linger forever."""
    from custom_components.yvw.probe import ProbeStore

    config_entry = entry()
    await _setup(hass, config_entry)
    store = ProbeStore(hass)
    await store.async_load()
    await store.async_record_survived(config_entry.entry_id, 25)

    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()

    fresh = ProbeStore(hass)
    await fresh.async_load()
    assert fresh.get(config_entry.entry_id).survived_minutes == 0


async def test_following_a_replaced_meter_does_not_reload_the_entry(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """The serial is written back from inside the poll that found it.

    Home Assistant calls the entry's update listener for any change to the
    entry, data included, so a listener that reloads unconditionally would
    unload the coordinator in the middle of its own refresh and throw away the
    readings it had just gone and fetched. A swap found on a later poll is the
    case that matters: during the first one the listener is not attached yet.
    """
    config_entry = entry()
    api = await _setup(hass, config_entry)
    assert config_entry.data[CONF_METER_SERIAL] == METER

    # The meter is replaced while the integration is running: the old serial
    # stops being served and the account starts naming a new one.
    api.async_get_account.return_value = AccountInfo(
        account_id=ACCOUNT, address=ADDRESS, meter_serial="YAW0000002", has_usage=True
    )
    api.async_get_hourly_usage.return_value = None
    api.async_get_hourly_usage.side_effect = lambda _account, meter, _start, _end: (
        readings() if meter == "YAW0000002" else []
    )

    with patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    ) as reload:
        await config_entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        await async_wait_recording_done(hass)

    assert config_entry.data[CONF_METER_SERIAL] == "YAW0000002"
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.last_update_success is True
    reload.assert_not_called()


async def test_changing_an_option_still_reloads(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Which is what the update listener is there for."""
    config_entry = entry()
    await _setup(hass, config_entry)

    with patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    ) as reload:
        hass.config_entries.async_update_entry(
            config_entry, options={CONF_KEEPALIVE_MINUTES: 90}
        )
        await hass.async_block_till_done()

    reload.assert_called_once()
