"""Tests for moving an older entry off the meter serial and onto the account.

The point of the migration is that nothing visible changes. An install that has
been running for months has entity ids in dashboards, automations pointing at
them, and a water history on the Water dashboard, all of it keyed on a serial
that a meter swap can take away.

So these tests are mostly about what survives. The registries are re-keyed in
place, which is what keeps an entity rather than replacing it. The statistics
are not touched at all — an external series cannot be renamed, only copied and
deleted — so what is checked there is that the history stays where it is and
that the entry writes down which series that was, since a migration that
quietly starts counting again from zero is worse than no migration at all.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import VolumeConverter
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.yvw.api import AccountInfo, UsageReading
from custom_components.yvw.const import (
    CONF_ACCOUNT_ID,
    CONF_ADDRESS,
    CONF_METER_SERIAL,
    CONF_SID,
    CONF_STATISTIC_ID,
    DOMAIN,
)
from custom_components.yvw.statistics import statistic_id_for, statistic_id_in

MELBOURNE = ZoneInfo("Australia/Melbourne")
ACCOUNT = "1234567890"
METER = "YAW0000001"
ADDRESS = "1 Example St, Suburb, Vic, 3000"

OLD_STATISTIC = statistic_id_for(METER)
NEW_STATISTIC = statistic_id_for(ACCOUNT)


def entry(version: int = 1) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=ADDRESS,
        unique_id=ACCOUNT,
        version=version,
        data={
            CONF_SID: "session",
            CONF_ACCOUNT_ID: ACCOUNT,
            CONF_METER_SERIAL: METER,
            CONF_ADDRESS: ADDRESS,
        },
    )


def _as_it_was(hass: HomeAssistant, config_entry: MockConfigEntry) -> er.RegistryEntry:
    """Register a device and an entity the way version 1 would have."""
    devices = dr.async_get(hass)
    device = devices.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, METER)},
        manufacturer="Yarra Valley Water",
        name=ADDRESS,
    )
    entities = er.async_get(hass)
    return entities.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{METER}_last_reading",
        config_entry=config_entry,
        device_id=device.id,
        suggested_object_id="water_last_reading",
    )


async def _record_old_statistics(hass: HomeAssistant, hours: int = 3) -> None:
    """Put some history under the old, serial-derived name."""
    start = datetime(2026, 8, 20, 0, 0, tzinfo=MELBOURNE)
    running = 0.0
    rows = []
    for index in range(hours):
        running += 10.0
        rows.append(
            StatisticData(start=start + timedelta(hours=index), state=10.0, sum=running)
        )
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"{ADDRESS} water consumption",
            source=DOMAIN,
            statistic_id=OLD_STATISTIC,
            unit_class=VolumeConverter.UNIT_CLASS,
            unit_of_measurement=UnitOfVolume.LITERS,
        ),
        rows,
    )
    await async_wait_recording_done(hass)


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


async def _setup(hass: HomeAssistant, config_entry: MockConfigEntry) -> AsyncMock:
    api = AsyncMock()
    api.async_get_account.return_value = AccountInfo(
        account_id=ACCOUNT, address=ADDRESS, meter_serial=METER, has_usage=True
    )
    api.async_get_hourly_usage.return_value = [
        UsageReading(start=datetime(2026, 8, 21, 0, 0, tzinfo=MELBOURNE), litres=5.0)
    ]
    api.async_ping.return_value = None
    with (
        patch("custom_components.yvw.YvwAuraClient"),
        patch("custom_components.yvw.YvwApi", return_value=api),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    return api


async def test_the_entity_keeps_its_id_and_gains_the_account_as_its_name(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Renaming the unique id in place is what stops the entity being replaced."""
    config_entry = entry()
    config_entry.add_to_hass(hass)
    before = _as_it_was(hass, config_entry)

    await _setup(hass, config_entry)

    entities = er.async_get(hass)
    after = entities.async_get(before.entity_id)
    assert after is not None, "the entity was replaced rather than renamed"
    assert after.unique_id == f"{ACCOUNT}_last_reading"
    # Nothing a dashboard or automation refers to has moved.
    assert after.entity_id == before.entity_id


async def test_the_device_follows_the_account(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """One device, re-keyed; not a second one beside the first."""
    config_entry = entry()
    config_entry.add_to_hass(hass)
    _as_it_was(hass, config_entry)

    await _setup(hass, config_entry)

    devices = dr.async_get(hass)
    assert devices.async_get_device(identifiers={(DOMAIN, METER)}) is None
    moved = devices.async_get_device(identifiers={(DOMAIN, ACCOUNT)})
    assert moved is not None
    assert len(dr.async_entries_for_config_entry(devices, config_entry.entry_id)) == 1


async def test_the_recorded_history_is_left_where_it_is(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """The series the entry has been writing to keeps receiving readings.

    Home Assistant will only rename a statistics series it records itself, so
    an external one can be moved only by copying every hour across and
    deleting the original. Years of water history is not worth that risk, so
    the entry keeps the name it has — and the sum carries on from where it was
    rather than starting again.
    """
    await _record_old_statistics(hass)
    assert len(await _stored(hass, OLD_STATISTIC)) == 3

    config_entry = entry()
    config_entry.add_to_hass(hass)
    await _setup(hass, config_entry)

    rows = await _stored(hass, OLD_STATISTIC)
    # The three hours that were there, plus the one this setup polled.
    assert len(rows) == 4
    assert rows[2]["sum"] == 30
    assert rows[3]["sum"] == 35
    # Nothing was started under the account's name beside it.
    assert await _stored(hass, NEW_STATISTIC) == []


async def test_the_series_is_written_into_the_entry(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Recorded explicitly, so the next meter swap cannot move it."""
    config_entry = entry()
    config_entry.add_to_hass(hass)

    await _setup(hass, config_entry)

    assert config_entry.data[CONF_STATISTIC_ID] == OLD_STATISTIC


async def test_a_meter_swap_after_migrating_does_not_move_the_series(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """The point of pinning it: the dashboard keeps reading the same series.

    This is the case that used to break. The serial changes, so anything still
    derived from it would change with it, and the Water dashboard would be
    pointing at a series that quietly stopped being written to.
    """
    config_entry = entry()
    config_entry.add_to_hass(hass)
    await _setup(hass, config_entry)

    coordinator = config_entry.runtime_data
    coordinator.meter_serial = "YAW0000002"
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_METER_SERIAL: "YAW0000002"}
    )

    assert coordinator.statistic_id == OLD_STATISTIC
    assert statistic_id_in(config_entry.data) == OLD_STATISTIC


async def test_a_new_entry_records_against_its_account(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Nothing to keep, so it gets the name that outlives the hardware."""
    config_entry = entry(version=2)
    config_entry.add_to_hass(hass)

    await _setup(hass, config_entry)

    assert CONF_STATISTIC_ID not in config_entry.data
    assert config_entry.runtime_data.statistic_id == NEW_STATISTIC
    assert len(await _stored(hass, NEW_STATISTIC)) == 1


async def test_the_entry_is_only_migrated_once(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """A second run must not try to move what has already moved."""
    config_entry = entry()
    config_entry.add_to_hass(hass)
    _as_it_was(hass, config_entry)

    await _setup(hass, config_entry)
    assert config_entry.version == 2

    entities = er.async_get(hass)
    unique_ids = {
        item.unique_id
        for item in entities.entities.get_entries_for_config_entry_id(config_entry.entry_id)
    }
    assert f"{ACCOUNT}_last_reading" in unique_ids
    assert f"{METER}_last_reading" not in unique_ids


async def test_an_entity_already_on_the_account_name_is_not_disturbed(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Two entities cannot share a unique id, so a clash is reported, not forced."""
    config_entry = entry()
    config_entry.add_to_hass(hass)
    before = _as_it_was(hass, config_entry)
    entities = er.async_get(hass)
    squatter = entities.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{ACCOUNT}_last_reading",
        config_entry=config_entry,
        suggested_object_id="water_last_reading_2",
    )

    await _setup(hass, config_entry)

    # Both are still there, each with the id it had.
    assert entities.async_get(before.entity_id).unique_id == f"{METER}_last_reading"
    assert entities.async_get(squatter.entity_id).unique_id == f"{ACCOUNT}_last_reading"


async def test_a_current_entry_is_left_as_it_is(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Nothing to move, and no statistics to go looking for."""
    config_entry = entry(version=2)
    config_entry.add_to_hass(hass)

    with patch("custom_components.yvw.async_rekey_on_account") as rekey:
        await _setup(hass, config_entry)

    rekey.assert_not_called()
