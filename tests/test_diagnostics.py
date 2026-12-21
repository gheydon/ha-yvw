"""Tests for the diagnostics download.

The session is a live credential, so whether it appears in a file people share
must follow the setting exactly.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from homeassistant.components.recorder import Recorder
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.yvw.api import UsageReading
from custom_components.yvw.aura import AuraContext
from custom_components.yvw.const import (
    CONF_ACCOUNT_ID,
    CONF_ADDRESS,
    CONF_METER_SERIAL,
    CONF_SID,
    DOMAIN,
)
from custom_components.yvw.diagnostics import async_get_config_entry_diagnostics

MELBOURNE = ZoneInfo("Australia/Melbourne")
SID = "a-live-session-value"


async def _setup(hass: HomeAssistant, options: dict | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(
        version=2,
        domain=DOMAIN,
        unique_id="1234567890",
        options=options or {},
        data={
            CONF_SID: SID,
            CONF_ACCOUNT_ID: "1234567890",
            CONF_METER_SERIAL: "YAW0000001",
            CONF_ADDRESS: "1 Example St, Suburb, Vic, 3000",
        },
    )
    entry.add_to_hass(hass)
    api = AsyncMock()
    start = datetime(2026, 8, 20, 0, 0, tzinfo=MELBOURNE)
    api.async_get_hourly_usage.return_value = [
        UsageReading(start=start + timedelta(hours=i), litres=1.0) for i in range(3)
    ]
    api.async_raw_cache.return_value = "1234567890"
    api.async_raw_account.return_value = {"accountSearchResponse": [{"accountId": "x"}]}
    api.async_probe_session_time.return_value = None
    header = (
        base64.urlsafe_b64encode(
            json.dumps({"typ": "JWT", "alg": "HS256", "iat": 1, "exp": 0}).encode()
        )
        .decode()
        .rstrip("=")
    )
    api.client = MagicMock()
    api.client.aura = AuraContext(
        context={"fwuid": "FW1", "app": "siteforce:communityApp"},
        token=f"{header}.body.signature",
    )
    with (
        patch("custom_components.yvw.YvwAuraClient"),
        patch("custom_components.yvw.YvwApi", return_value=api),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    return entry


async def test_the_session_is_never_in_the_file(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """There is no setting that puts it there, which is the point.

    It used to be available behind an option that defaulted to off, announced
    with warnings. That was not enough: these files get attached to public
    issues, and a warning aimed at whoever downloads it does nothing about
    whoever reads it afterwards. Anyone holding a live sid can use the account
    until the session lapses, so the only safe amount in the file is none.
    """
    entry = await _setup(hass)

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert SID not in repr(result)
    assert "development_session" not in result


async def test_no_option_can_put_the_session_back(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """An entry carrying the old option must not be honoured.

    Removing it from the schema stops it being set, but an entry configured
    before this still has it stored until its options are next saved.
    """
    entry = await _setup(hass, {"include_session_in_diagnostics": True})

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert SID not in repr(result)
    assert "development_session" not in result
    assert not [key for key in result if "READ THIS FIRST" in key]


async def test_the_account_details_are_redacted(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Personal details stay out of the file."""
    entry = await _setup(hass)

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["entry"]["data"][CONF_ADDRESS] == "**REDACTED**"
    assert result["entry"]["data"][CONF_METER_SERIAL] == "**REDACTED**"


async def test_the_schedule_says_when_it_is_looking(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """The start now moves on its own, so the file has to say where it got to.

    Without it the only way to find out is to read .storage from a shell, which
    is no use to somebody attaching a download to an issue — and the schedule is
    the first thing to check when readings arrive late or not at all.
    """
    entry = await _setup(hass)

    result = await async_get_config_entry_diagnostics(hass, entry)

    schedule = result["schedule"]
    assert schedule["looking_from"] == "04:00"
    assert schedule["learned"] is False
    assert schedule["learning"] is True
    assert schedule["hours_to_look"] == 6
