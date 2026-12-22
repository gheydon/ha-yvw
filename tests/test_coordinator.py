"""Tests for polling behaviour."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder import Recorder
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.yvw.api import AccountInfo, BillingPeriod, UsageReading
from custom_components.yvw.const import (
    CATCHUP_RETRY,
    CONF_ACCOUNT_ID,
    CONF_ADAPTIVE_START,
    CONF_ADDRESS,
    CONF_CATCHUP_FROM_HOUR,
    CONF_CATCHUP_HOURS,
    CONF_CUSTOMER_TYPE,
    CONF_KEEPALIVE_MINUTES,
    CONF_METER_SERIAL,
    CONF_PROBE_ENABLED,
    CONF_PROBE_STEP_MINUTES,
    CONF_QUIET_UNDER_LITRES,
    CONF_SID,
    DOMAIN,
    EVENT_AUTH_FAILED,
    EVENT_DAY_COMPLETE,
    EVENT_KEEPALIVE,
    EVENT_NEW_READINGS,
    FAILURE_RETRY,
    KEEPALIVE_RETRY,
    MAX_FAILURE_RETRY,
    MAX_HISTORY_DAYS,
    MAX_KEEPALIVE_MINUTES,
    MAX_PROBE_MINUTES,
    QUIET_LOOKBACK_DAYS,
    UPDATE_INTERVAL,
)
from custom_components.yvw.coordinator import YvwCoordinator, YvwData
from custom_components.yvw.exceptions import YvwAuthError, YvwError
from custom_components.yvw.probe import ProbeState, ProbeStore
from custom_components.yvw.tariff import CustomerType

MELBOURNE = ZoneInfo("Australia/Melbourne")
ACCOUNT = "1234567890"
METER = "YAW0000001"
ADDRESS = "1 Example St, Suburb, Vic, 3000"


class StubApi:
    """Stand in for the portal."""

    def __init__(
        self,
        readings: list[UsageReading] | None = None,
        error=None,
        meter_serial: str = METER,
        readings_by_meter: dict[str, list[UsageReading]] | None = None,
        account_error=None,
    ) -> None:
        self.readings = readings or []
        self.error = error
        self.account_error = account_error
        self.accounts_asked = 0
        self.pings = 0
        self.windows: list[tuple] = []
        self.meter_serial = meter_serial
        self.readings_by_meter = readings_by_meter or {}
        self.meters_asked: list[str] = []
        self.billing_periods: list[BillingPeriod] = []
        self.next_meter_read: date | None = None
        self.bills_asked = 0

    async def async_get_hourly_usage(self, account_id, meter_serial, start_date, end_date):
        self.windows.append((start_date, end_date))
        self.meters_asked.append(meter_serial)
        if self.error:
            raise self.error
        if meter_serial in self.readings_by_meter:
            return self.readings_by_meter[meter_serial]
        return self.readings

    async def async_get_account(self, account_id: str) -> AccountInfo:
        self.accounts_asked += 1
        if self.account_error:
            raise self.account_error
        return AccountInfo(
            account_id=account_id,
            address=ADDRESS,
            meter_serial=self.meter_serial,
            has_usage=True,
            next_meter_read=self.next_meter_read,
        )

    async def async_get_billing_periods(self, account_id: str) -> list[BillingPeriod]:
        self.bills_asked += 1
        return list(self.billing_periods)

    async def async_ping(self, account_id: str) -> None:
        self.pings += 1

    async def async_probe_session_time(self) -> str | None:
        return None


def build_coordinator(
    hass: HomeAssistant, api: StubApi, options: dict | None = None
) -> YvwCoordinator:
    entry = MockConfigEntry(
        version=2,
        domain=DOMAIN,
        data={
            CONF_SID: "session",
            CONF_ACCOUNT_ID: ACCOUNT,
            CONF_METER_SERIAL: METER,
            CONF_ADDRESS: ADDRESS,
        },
        unique_id=ACCOUNT,
        options=options or {},
    )
    entry.add_to_hass(hass)
    return YvwCoordinator(
        hass,
        entry,
        api,
        ACCOUNT,
        METER,
        ADDRESS,
        portal_tz=MELBOURNE,
        probe=ProbeStore(hass),
    )


def hourly(count: int, litres: float = 10.0) -> list[UsageReading]:
    start = datetime(2026, 8, 20, 0, 0, tzinfo=MELBOURNE)
    return [
        UsageReading(start=start + timedelta(hours=index), litres=litres) for index in range(count)
    ]


def day_of(litres: list[float], on: date = date(2026, 8, 20)) -> list[UsageReading]:
    """Return one named day's hours, with the figures given."""
    midnight = datetime(on.year, on.month, on.day, tzinfo=MELBOURNE)
    return [
        UsageReading(start=midnight + timedelta(hours=hour), litres=value)
        for hour, value in enumerate(litres)
    ]


# A day that sleeps: nothing at all for most of the night.
QUIET_NIGHT = [0.0] * 6 + [45.0, 120.0, 60.0] + [0.0, 0.0, 30.0] + [0.0] * 9 + [25.0, 10.0, 0.0]
# The same household with something running: never nothing, and the same
# trickle hour after hour in between the real use.
NEVER_STOPS = [1.5] * 6 + [46.5, 121.5, 61.5] + [1.5, 1.5, 31.5] + [1.5] * 9 + [26.5, 11.5, 1.5]


# A leak that wanders, which is what issue 5 pointed out a real one does:
# pressure moves through the day and a split worsens, so the trickle is around
# the same figure rather than exactly it.
WANDERS = [1.5, 1.6, 1.4, 1.55] * 5 + [45.0, 120.0, 60.0, 30.0]


def hours_ending_now(litres: list[float]) -> list[UsageReading]:
    """Return hours running up to the most recent complete one.

    Anything measured against the lookback window has to sit inside it, and the
    window ends at the present. A fixed date in the fixtures would fall out of
    the window the moment it aged a month, which is a test that passes until it
    quietly does not.
    """
    last = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    first = last - timedelta(hours=len(litres) - 1)
    return [
        UsageReading(start=first + timedelta(hours=index), litres=value)
        for index, value in enumerate(litres)
    ]


async def test_hours_since_quiet_counts_from_the_last_quiet_hour(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The figure a single day cannot give, and the one that notices early."""
    coordinator = build_coordinator(hass, StubApi(hours_ending_now([0.0, 5.0, 5.0, 5.0])))

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)

    # Quiet four hours back, three hours of use since.
    assert coordinator.data.hours_since_quiet == 3.0


async def test_a_trickle_under_the_threshold_still_counts_as_stopped(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Holding out for a true nought was the complaint in issue 5.

    A meter reading 0.4 L for an hour has stopped by any measure that matters;
    that figure is its own resolution rather than a flow.
    """
    coordinator = build_coordinator(hass, StubApi(hours_ending_now([0.4, 5.0, 5.0])))

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)

    assert coordinator.data.hours_since_quiet == 2.0


async def test_the_threshold_can_be_raised(recorder_mock: Recorder, hass: HomeAssistant) -> None:
    """A house whose meter always reads a little needs its own figure."""
    coordinator = build_coordinator(
        hass,
        StubApi(hours_ending_now([4.0, 50.0, 50.0])),
        {CONF_QUIET_UNDER_LITRES: 5.0},
    )

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)

    assert coordinator.quiet_under_litres == 5.0
    assert coordinator.data.hours_since_quiet == 2.0


async def test_a_window_with_nothing_quiet_in_it_reports_the_window(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The window's length is a floor, not a measurement, and saying so beats None.

    None reads as "not known yet", which is the opposite of what a month of
    water that never stopped means.
    """
    coordinator = build_coordinator(hass, StubApi(hours_ending_now([50.0] * 6)))

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)

    assert coordinator.data.hours_since_quiet == QUIET_LOOKBACK_DAYS * 24


async def test_hours_since_quiet_is_unknown_with_nothing_stored(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Before any history arrives there is nothing to count from."""
    coordinator = build_coordinator(hass, StubApi([]))

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)

    assert coordinator.data.hours_since_quiet is None


async def test_the_figure_is_ready_on_the_poll_that_recorded_the_hours(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Recording is queued, so the poll that writes the hours cannot read them back.

    Asking the statistics alone raced that write: the newest hours were not in
    the database yet, so a fresh install reported nothing at all until some
    later poll. Hence the readings being merged in, and hence this test not
    waiting for the recorder.
    """
    coordinator = build_coordinator(hass, StubApi(hours_ending_now([0.0, 5.0, 5.0])))

    await coordinator.async_refresh()

    assert coordinator.data.hours_since_quiet == 2.0


async def test_the_event_keeps_the_fields_it_always_had(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The readme's automation has read these since 1.1.0.

    Changing what they mean would alter what people's own automations do
    without anything telling them, so the new figures sit alongside them.
    """
    events: list[Event] = []
    hass.bus.async_listen(EVENT_DAY_COMPLETE, events.append)
    coordinator = build_coordinator(hass, StubApi(day_of(NEVER_STOPS)))

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    await hass.async_block_till_done()

    data = events[0].data
    assert data["zero_hours"] == 0
    assert data["baseline_litres"] == 1.5
    assert data["baseline_hours"] == NEVER_STOPS.count(1.5)


async def test_the_event_counts_hours_the_water_was_off(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """A trickle is not nothing, but it is the water being off."""
    events: list[Event] = []
    hass.bus.async_listen(EVENT_DAY_COMPLETE, events.append)
    coordinator = build_coordinator(
        hass, StubApi(day_of(NEVER_STOPS)), {CONF_QUIET_UNDER_LITRES: 2.0}
    )

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    await hass.async_block_till_done()

    data = events[0].data
    # Nothing reads a true nought, so the old count sees a leak all day...
    assert data["zero_hours"] == 0
    # ...while the new one sees an ordinary house whose meter never quite rests.
    assert data["quiet_hours"] == NEVER_STOPS.count(1.5)
    assert data["quiet_under_litres"] == 2.0


async def test_steady_hours_lets_a_leak_wander(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Demanding the identical figure hour after hour describes a machine.

    The substance of issue 5: a real leak moves with pressure and worsens, so
    counting only the hours that match exactly undercounts it badly.
    """
    events: list[Event] = []
    hass.bus.async_listen(EVENT_DAY_COMPLETE, events.append)
    coordinator = build_coordinator(hass, StubApi(day_of(WANDERS)))

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    await hass.async_block_till_done()

    data = events[0].data
    # Exactly the quietest figure: five hours out of twenty-four, which reads
    # as nothing much.
    assert data["baseline_litres"] == 1.4
    assert data["baseline_hours"] == 5
    # About the quietest figure: twenty hours, which reads as a leak.
    assert data["steady_hours"] == 20
    assert data["steady_within_litres"] == 0.5


async def test_a_complete_day_fires_an_event(recorder_mock: Recorder, hass: HomeAssistant) -> None:
    """A day's hours are what answers questions a daily total cannot."""
    events: list[Event] = []
    hass.bus.async_listen(EVENT_DAY_COMPLETE, events.append)
    coordinator = build_coordinator(hass, StubApi(day_of(QUIET_NIGHT)))

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    await hass.async_block_till_done()

    assert len(events) == 1
    data = events[0].data
    assert data["day"] == "2026-08-20"
    assert data["hours"] == QUIET_NIGHT
    assert data["litres"] == round(sum(QUIET_NIGHT), 3)
    assert data["meter_serial"] == METER


async def test_a_day_that_sleeps_reports_its_quiet_hours(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Hours of nothing are the ordinary case, and the one to tell apart."""
    events: list[Event] = []
    hass.bus.async_listen(EVENT_DAY_COMPLETE, events.append)
    coordinator = build_coordinator(hass, StubApi(day_of(QUIET_NIGHT)))

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    await hass.async_block_till_done()

    data = events[0].data
    assert data["zero_hours"] == QUIET_NIGHT.count(0.0)
    assert data["baseline_litres"] == 0
    assert data["baseline_hours"] == QUIET_NIGHT.count(0.0)


async def test_a_day_that_never_stops_reports_its_baseline(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Water that never stops, at the same figure hour after hour, is a leak."""
    events: list[Event] = []
    hass.bus.async_listen(EVENT_DAY_COMPLETE, events.append)
    coordinator = build_coordinator(hass, StubApi(day_of(NEVER_STOPS)))

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    await hass.async_block_till_done()

    data = events[0].data
    assert data["zero_hours"] == 0
    assert data["baseline_litres"] == 1.5
    assert data["baseline_hours"] == NEVER_STOPS.count(1.5)


async def test_an_unfinished_day_announces_nothing(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Half a day cannot say whether the water stopped in the half not seen."""
    events: list[Event] = []
    hass.bus.async_listen(EVENT_DAY_COMPLETE, events.append)
    coordinator = build_coordinator(hass, StubApi(day_of(QUIET_NIGHT[:12])))

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    await hass.async_block_till_done()

    assert events == []


async def test_a_day_is_announced_once(recorder_mock: Recorder, hass: HomeAssistant) -> None:
    """Every poll re-reads the same month, and nobody wants telling twice."""
    coordinator = build_coordinator(hass, StubApi(day_of(NEVER_STOPS)))
    await coordinator.async_refresh()
    await async_wait_recording_done(hass)

    events: list[Event] = []
    hass.bus.async_listen(EVENT_DAY_COMPLETE, events.append)
    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    await hass.async_block_till_done()

    assert events == []


async def test_new_readings_fire_an_event(recorder_mock: Recorder, hass: HomeAssistant) -> None:
    """Automations need a trigger for freshly recorded consumption."""
    events: list[Event] = []
    hass.bus.async_listen(EVENT_NEW_READINGS, events.append)
    coordinator = build_coordinator(hass, StubApi(hourly(3)))

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    await hass.async_block_till_done()

    assert len(events) == 1
    data = events[0].data
    assert data["count"] == 3
    assert data["litres"] == 30
    assert data["meter_serial"] == METER
    # Named for the account, so that replacing the meter does not start a
    # second series the dashboard knows nothing about.
    assert data["statistic_id"] == f"{DOMAIN}:water_consumption_{ACCOUNT}"
    assert data["first_hour"] == "2026-08-20T00:00:00+10:00"
    assert data["last_hour"] == "2026-08-20T02:00:00+10:00"


async def test_no_event_when_nothing_is_new(recorder_mock: Recorder, hass: HomeAssistant) -> None:
    """Every poll re-reads 30 days, so most polls add nothing."""
    events: list[Event] = []
    coordinator = build_coordinator(hass, StubApi(hourly(2)))
    await coordinator.async_refresh()
    await async_wait_recording_done(hass)

    hass.bus.async_listen(EVENT_NEW_READINGS, events.append)
    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    await hass.async_block_till_done()

    assert events == []


async def test_a_dead_session_asks_for_reauthentication(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """A lapsed session must surface, not be recorded as no usage."""
    coordinator = build_coordinator(hass, StubApi(error=YvwAuthError("gone")))

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()

    assert coordinator.keepalive_running is False


async def test_a_dead_session_fires_an_event(recorder_mock: Recorder, hass: HomeAssistant) -> None:
    """Recovering needs a person and an SMS code, so it is worth notifying."""
    events: list[Event] = []
    hass.bus.async_listen(EVENT_AUTH_FAILED, events.append)
    coordinator = build_coordinator(hass, StubApi(error=YvwAuthError("gone")))

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["detected_by"] == "poll"
    assert events[0].data["meter_serial"] == METER
    assert events[0].data["address"] == ADDRESS


async def test_a_keepalive_that_finds_a_dead_session_fires_the_event(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Most lapses are noticed by the keep-alive, not by a poll."""
    events: list[Event] = []
    hass.bus.async_listen(EVENT_AUTH_FAILED, events.append)
    api = StubApi()
    api.async_ping = _raise_auth_error
    coordinator = build_coordinator(hass, api)

    await coordinator._async_keepalive(datetime.now(MELBOURNE))
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["detected_by"] == "keepalive"
    assert coordinator.keepalive_running is False


async def _raise_auth_error(account_id: str) -> None:
    raise YvwAuthError("gone")


async def test_a_poll_counts_as_contact_so_no_ping_is_needed(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Pinging right after a poll would be a wasted request."""
    api = StubApi(hourly(1))
    coordinator = build_coordinator(hass, api)
    await coordinator.async_refresh()
    await async_wait_recording_done(hass)

    await coordinator._async_keepalive(datetime.now(MELBOURNE))

    assert api.pings == 0


async def test_only_complete_days_are_totalled(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """A partial day would read as a sudden drop in consumption."""
    coordinator = build_coordinator(hass, StubApi(hourly(24)))

    await coordinator.async_refresh()

    assert coordinator.data.last_full_day == date(2026, 8, 20)
    assert coordinator.data.last_full_day_litres == 240


# --- Calibration -----------------------------------------------------------


def test_the_interval_is_the_configured_one_when_not_calibrating(
    hass: HomeAssistant,
) -> None:
    """Nothing should stretch unless asked to."""
    coordinator = build_coordinator(hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 10})

    assert coordinator.calibrating is False
    assert coordinator.keepalive_interval == timedelta(minutes=10)


def test_calibration_tests_a_longer_gap_than_the_last_one_survived(
    hass: HomeAssistant,
) -> None:
    """Each round has to reach further than the last or it learns nothing."""
    coordinator = build_coordinator(
        hass,
        StubApi(),
        {CONF_KEEPALIVE_MINUTES: 10, CONF_PROBE_ENABLED: True, CONF_PROBE_STEP_MINUTES: 5},
    )
    coordinator.probe_state.survived_minutes = 40

    assert coordinator.calibrating is True
    assert coordinator.keepalive_interval == timedelta(minutes=45)


def test_calibration_never_exceeds_the_maximum(hass: HomeAssistant) -> None:
    """A session that never lapses must not stretch without bound."""
    coordinator = build_coordinator(
        hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 10, CONF_PROBE_ENABLED: True}
    )
    coordinator.probe_state.survived_minutes = MAX_PROBE_MINUTES + 100

    assert coordinator.keepalive_interval == timedelta(minutes=MAX_PROBE_MINUTES)


def test_a_concluded_measurement_stops_calibrating(hass: HomeAssistant) -> None:
    """Once the timeout is bracketed there is nothing left to measure."""
    coordinator = build_coordinator(
        hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 10, CONF_PROBE_ENABLED: True}
    )
    state = coordinator.probe_state
    state.survived_minutes = 40
    state.failed_minutes = 45

    assert coordinator.calibrating is False
    assert coordinator.keepalive_interval == timedelta(minutes=10)


def test_the_finding_brackets_the_timeout() -> None:
    """The answer is a range: the longest survived and the gap that failed."""
    state = ProbeState(survived_minutes=40, failed_minutes=45, failed_session_age_minutes=300)

    assert state.concluded is True
    assert "between 40 and 45" in state.summary


async def test_concluding_settles_on_an_interval_inside_the_timeout(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Sitting on the boundary would lapse again; back off inside it."""
    api = StubApi()
    api.async_ping = _raise_auth_error
    coordinator = build_coordinator(
        hass, api, {CONF_KEEPALIVE_MINUTES: 10, CONF_PROBE_ENABLED: True}
    )
    coordinator.probe_state.survived_minutes = 40
    coordinator._last_contact = dt_util.utcnow() - timedelta(minutes=45)

    await coordinator._async_keepalive(datetime.now(MELBOURNE))
    await hass.async_block_till_done()

    state = coordinator.probe_state
    assert state.failed_minutes == 45
    # Calibration switches itself off and keeps clear of the boundary.
    assert coordinator.config_entry.options[CONF_PROBE_ENABLED] is False
    assert coordinator.config_entry.options[CONF_KEEPALIVE_MINUTES] == 30


# --- Keep-alive scheduling --------------------------------------------------


async def test_an_early_wakeup_waits_only_the_time_still_owed(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """A poll resets the portal's idle clock, so a ping due now can be skipped.

    Starting a fresh interval when that happens lets the real gap grow towards
    twice the configured one, which is how a session lapses despite a keep-alive
    that looks correctly configured.
    """
    api = StubApi()
    coordinator = build_coordinator(hass, api, {CONF_KEEPALIVE_MINUTES: 10})
    coordinator._last_contact = dt_util.utcnow() - timedelta(minutes=8)

    delays: list[float] = []
    with patch(
        "custom_components.yvw.coordinator.async_call_later",
        side_effect=lambda hass, delay, action: delays.append(delay),
    ):
        await coordinator._async_keepalive(datetime.now(MELBOURNE))

    assert api.pings == 0
    # Two minutes still owed, not another ten.
    assert 100 <= delays[0] <= 130


async def test_a_due_ping_is_sent_and_the_next_is_a_full_interval(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Once the interval really has elapsed, touch the portal."""
    api = StubApi()
    coordinator = build_coordinator(hass, api, {CONF_KEEPALIVE_MINUTES: 10})
    coordinator._last_contact = dt_util.utcnow() - timedelta(minutes=11)

    delays: list[float] = []
    with patch(
        "custom_components.yvw.coordinator.async_call_later",
        side_effect=lambda hass, delay, action: delays.append(delay),
    ):
        await coordinator._async_keepalive(datetime.now(MELBOURNE))

    assert api.pings == 1
    # A fresh interval, jittered no longer than the setting.
    assert 8 * 60 <= delays[0] <= 10 * 60


async def test_calibration_does_not_jitter_the_interval(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Shortening a measured gap would understate the timeout."""
    coordinator = build_coordinator(
        hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 20, CONF_PROBE_ENABLED: True}
    )

    delays: list[float] = []
    with patch(
        "custom_components.yvw.coordinator.async_call_later",
        side_effect=lambda hass, delay, action: delays.append(delay),
    ):
        coordinator._async_schedule_keepalive()

    assert delays[0] == 20 * 60


async def test_a_successful_ping_reports_its_outcome(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Every attempt should be followable without reading a log."""
    events: list[Event] = []
    hass.bus.async_listen(EVENT_KEEPALIVE, events.append)
    coordinator = build_coordinator(hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 10})
    coordinator._last_contact = dt_util.utcnow() - timedelta(minutes=11)

    await coordinator._async_keepalive(datetime.now(MELBOURNE))
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["outcome"] == "ok"
    assert events[0].data["idle_minutes"] == 11
    assert events[0].data["next_minutes"] == 10


async def test_an_expired_session_reports_its_outcome(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """The last message of a calibration run is the one that matters."""
    events: list[Event] = []
    hass.bus.async_listen(EVENT_KEEPALIVE, events.append)
    api = StubApi()
    api.async_ping = _raise_auth_error
    coordinator = build_coordinator(hass, api, {CONF_KEEPALIVE_MINUTES: 10})
    coordinator._last_contact = dt_util.utcnow() - timedelta(minutes=12)

    await coordinator._async_keepalive(datetime.now(MELBOURNE))
    await hass.async_block_till_done()

    assert [e.data["outcome"] for e in events] == ["expired"]
    assert events[0].data["idle_minutes"] == 12


async def test_a_skipped_wakeup_reports_nothing(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Nothing was asked of the portal, so there is no outcome to report."""
    events: list[Event] = []
    hass.bus.async_listen(EVENT_KEEPALIVE, events.append)
    coordinator = build_coordinator(hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 10})
    coordinator._last_contact = dt_util.utcnow() - timedelta(minutes=2)

    await coordinator._async_keepalive(datetime.now(MELBOURNE))
    await hass.async_block_till_done()

    assert events == []


async def test_a_successful_ping_updates_the_sensor(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The sensor reads the time from the coordinator, so it has to be told.

    Without this it sits at unknown for the life of the entry, which is exactly
    how a keep-alive that is working can look like one that never runs.
    """
    coordinator = build_coordinator(hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 10})
    coordinator._last_contact = dt_util.utcnow() - timedelta(minutes=11)
    updates: list[None] = []
    coordinator.async_add_listener(lambda: updates.append(None))

    await coordinator._async_keepalive(datetime.now(MELBOURNE))

    assert coordinator.last_keepalive is not None
    assert updates, "listeners were never told the ping happened"


async def test_an_unexpected_error_still_arms_the_next_ping(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """A loop that stops scheduling itself fails silently.

    That is indistinguishable from a session the portal dropped, so anything
    unforeseen must still leave the next ping armed.
    """
    api = StubApi()

    async def explode(account_id: str) -> None:
        raise RuntimeError("something unforeseen")

    api.async_ping = explode
    coordinator = build_coordinator(hass, api, {CONF_KEEPALIVE_MINUTES: 10})
    coordinator._last_contact = dt_util.utcnow() - timedelta(minutes=11)

    delays: list[float] = []
    with patch(
        "custom_components.yvw.coordinator.async_call_later",
        side_effect=lambda hass, delay, action: delays.append(delay),
    ):
        await coordinator._async_keepalive(datetime.now(MELBOURNE))

    assert delays, "the loop stopped after an unexpected error"


async def test_a_failed_ping_is_retried_soon_not_a_whole_interval_later(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """A failed ping leaves the session untouched.

    Waiting the full interval again doubles the idle gap, which risks losing a
    session that was fine and, while measuring, reports a gap far longer than
    the one being tested.
    """
    api = StubApi()

    async def refuse(account_id: str) -> None:
        raise YvwError("portal had a moment")

    api.async_ping = refuse
    coordinator = build_coordinator(hass, api, {CONF_KEEPALIVE_MINUTES: 60})
    coordinator._last_contact = dt_util.utcnow() - timedelta(minutes=61)

    delays: list[float] = []
    with patch(
        "custom_components.yvw.coordinator.async_call_later",
        side_effect=lambda hass, delay, action: delays.append(delay),
    ):
        await coordinator._async_keepalive(datetime.now(MELBOURNE))

    assert delays[0] == KEEPALIVE_RETRY.total_seconds()


async def test_a_timed_out_ping_is_also_retried_soon(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """A request timeout is what stopped the loop overnight."""
    api = StubApi()

    async def time_out(account_id: str) -> None:
        raise TimeoutError

    api.async_ping = time_out
    coordinator = build_coordinator(hass, api, {CONF_KEEPALIVE_MINUTES: 60})
    coordinator._last_contact = dt_util.utcnow() - timedelta(minutes=61)

    delays: list[float] = []
    with patch(
        "custom_components.yvw.coordinator.async_call_later",
        side_effect=lambda hass, delay, action: delays.append(delay),
    ):
        await coordinator._async_keepalive(datetime.now(MELBOURNE))

    assert delays[0] == KEEPALIVE_RETRY.total_seconds()


async def test_an_expiry_found_during_startup_still_reaches_automations(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Config entries set up before automations are listening.

    A session found expired on the first poll after a restart is exactly that
    case, and is the one most worth being told about — firing it into an empty
    bus loses the alert entirely.
    """
    hass.set_state(CoreState.starting)
    events: list[Event] = []
    hass.bus.async_listen(EVENT_AUTH_FAILED, events.append)
    coordinator = build_coordinator(hass, StubApi(error=YvwAuthError("gone")))

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert events == [], "fired before anything could be listening"

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["detected_by"] == "poll"


# --- Watchdog ---------------------------------------------------------------


async def test_the_watchdog_says_nothing_while_the_keepalive_is_running(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """It must be silent in the normal case or it is just noise."""
    events: list[Event] = []
    hass.bus.async_listen(EVENT_KEEPALIVE, events.append)
    coordinator = build_coordinator(hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 30})
    coordinator._last_contact = dt_util.utcnow() - timedelta(minutes=20)

    await coordinator._async_watchdog(datetime.now(MELBOURNE))
    await hass.async_block_till_done()

    assert events == []


async def test_the_watchdog_reports_a_keepalive_that_has_stopped(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """A stopped loop looks exactly like a healthy one until readings stop.

    This is what happened overnight: no pings for nearly seven hours, and
    nothing said so.
    """
    events: list[Event] = []
    hass.bus.async_listen(EVENT_KEEPALIVE, events.append)
    coordinator = build_coordinator(hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 30})
    coordinator._last_contact = dt_util.utcnow() - timedelta(hours=7)

    await coordinator._async_watchdog(datetime.now(MELBOURNE))
    await hass.async_block_till_done()

    assert [e.data["outcome"] for e in events] == ["stalled"]
    assert events[0].data["idle_minutes"] == 420


async def test_the_watchdog_reports_a_stall_once_not_every_tick(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """It runs every few minutes; repeating itself would be noise."""
    events: list[Event] = []
    hass.bus.async_listen(EVENT_KEEPALIVE, events.append)
    coordinator = build_coordinator(hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 30})
    coordinator._last_contact = dt_util.utcnow() - timedelta(hours=7)

    for _ in range(3):
        await coordinator._async_watchdog(datetime.now(MELBOURNE))
    await hass.async_block_till_done()

    assert len(events) == 1


async def test_the_watchdog_restarts_the_keepalive(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Reporting a stall without fixing it leaves the session to lapse."""
    coordinator = build_coordinator(hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 30})
    coordinator._last_contact = dt_util.utcnow() - timedelta(hours=7)

    delays: list[float] = []
    with patch(
        "custom_components.yvw.coordinator.async_call_later",
        side_effect=lambda hass, delay, action: delays.append(delay),
    ):
        await coordinator._async_watchdog(datetime.now(MELBOURNE))

    assert delays and delays[0] <= 1, "the keep-alive was not restarted"


async def test_the_watchdog_leaves_a_dead_session_alone(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The user has already been asked to sign in; nagging adds nothing."""
    events: list[Event] = []
    hass.bus.async_listen(EVENT_KEEPALIVE, events.append)
    coordinator = build_coordinator(hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 30})
    coordinator._last_contact = dt_util.utcnow() - timedelta(hours=7)
    coordinator._session_dead = True

    await coordinator._async_watchdog(datetime.now(MELBOURNE))
    await hass.async_block_till_done()

    assert events == []


def test_calibration_may_climb_past_what_anyone_can_configure(
    hass: HomeAssistant,
) -> None:
    """Stopping at the configurable ceiling would only report that ceiling.

    The point of measuring is to find where the limit actually is, which means
    testing gaps longer than anyone would sensibly run.
    """
    coordinator = build_coordinator(
        hass,
        StubApi(),
        {CONF_KEEPALIVE_MINUTES: 60, CONF_PROBE_ENABLED: True, CONF_PROBE_STEP_MINUTES: 15},
    )
    coordinator.probe_state.survived_minutes = MAX_KEEPALIVE_MINUTES

    assert coordinator.keepalive_interval == timedelta(minutes=MAX_KEEPALIVE_MINUTES + 15)


def test_a_configured_interval_is_still_capped(hass: HomeAssistant) -> None:
    """Only measuring gets the longer leash."""
    coordinator = build_coordinator(
        hass, StubApi(), {CONF_KEEPALIVE_MINUTES: MAX_KEEPALIVE_MINUTES + 500}
    )

    assert coordinator.keepalive_interval == timedelta(minutes=MAX_KEEPALIVE_MINUTES)


# --- Aiming the poll at when readings appear --------------------------------


def _at(hass: HomeAssistant, hour: int, complete: bool, options: dict | None = None) -> timedelta:
    """Return the wait chosen at a given hour, for a given state of yesterday."""
    coordinator = build_coordinator(hass, StubApi(), options)
    moment = datetime(2026, 8, 30, hour, 0, tzinfo=MELBOURNE)
    with patch("custom_components.yvw.coordinator.datetime") as clock:
        clock.now.return_value = moment
        return coordinator._next_poll(YvwData(yesterday_complete=complete))


def test_before_the_morning_window_it_waits_for_it(hass: HomeAssistant) -> None:
    """Readings for a day are not there at three in the morning."""
    assert _at(hass, 3, complete=False) == timedelta(hours=1)


def test_during_the_window_it_tries_every_ten_minutes(hass: HomeAssistant) -> None:
    """The portal publishes at no time it announces, so keep looking."""
    assert _at(hass, 7, complete=False) == CATCHUP_RETRY


def test_once_yesterday_is_complete_it_stops_until_tomorrow(
    hass: HomeAssistant,
) -> None:
    """Having got what it came for, asking again is wasted traffic."""
    assert _at(hass, 7, complete=True) == timedelta(hours=21)


def test_a_day_that_never_completes_is_given_up_on(hass: HomeAssistant) -> None:
    """A meter that reported only part of a day is not going to finish it.

    Retrying every ten minutes until midnight would ask over eighty times for
    readings that are never coming.
    """
    assert _at(hass, 12, complete=False) == timedelta(hours=16)


async def test_a_poll_sets_the_next_one_from_what_it_found(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The schedule follows the data rather than a fixed clock."""
    coordinator = build_coordinator(hass, StubApi())

    await coordinator._async_update_data()

    # The stub returns a partial day, so it should be in catch-up or waiting,
    # never the old blind twelve hours.
    assert coordinator.update_interval != UPDATE_INTERVAL


async def test_losing_the_session_updates_the_entities(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """The sensor reads the state from here, so it has to be told it changed.

    Without this the session sensor keeps saying active until the next poll,
    and the history of when it went down is wrong by however long that was.
    """
    coordinator = build_coordinator(hass, StubApi(error=YvwAuthError("gone")))
    updates: list[None] = []
    coordinator.async_add_listener(lambda: updates.append(None))

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()

    assert coordinator.session_active is False
    assert updates, "the entities were never told the session had gone"


async def test_the_time_in_state_restarts_when_the_session_does(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """History should show how long it was down, then how long it has been up."""
    coordinator = build_coordinator(hass, StubApi(error=YvwAuthError("gone")))
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()
    went_down = coordinator.status_since

    coordinator.api = StubApi()
    await coordinator._async_update_data()

    assert coordinator.session_active is True
    # Both transitions land in the same microsecond under test, so the check is
    # that the clock was restarted at all, not that time passed.
    assert coordinator.status_since >= went_down
    assert coordinator.expired_at is None


def test_the_hour_it_starts_looking_can_be_moved(hass: HomeAssistant) -> None:
    """Some meters publish earlier than others, and waiting gains nothing."""
    assert _at(hass, 3, complete=False, options={CONF_CATCHUP_FROM_HOUR: 2}) == (CATCHUP_RETRY)
    assert _at(hass, 3, complete=False, options={CONF_CATCHUP_FROM_HOUR: 6}) == (timedelta(hours=3))


def test_the_window_stops_at_the_end_of_the_day_it_started(
    hass: HomeAssistant,
) -> None:
    """Running past midnight would collide with the next day's window."""
    coordinator = build_coordinator(
        hass, StubApi(), {CONF_CATCHUP_FROM_HOUR: 22, CONF_CATCHUP_HOURS: 12}
    )

    assert coordinator.catchup_hours == 2


def test_how_long_to_keep_looking_can_be_changed(hass: HomeAssistant) -> None:
    """A meter that publishes late needs a longer window than one that does not."""
    # Default is four in the morning for six hours, so ten is too late.
    assert _at(hass, 10, complete=False) == timedelta(hours=18)
    # Given ten hours it is still within the window.
    assert _at(hass, 10, complete=False, options={CONF_CATCHUP_HOURS: 10}) == (CATCHUP_RETRY)


def test_a_restart_does_not_look_like_a_new_session(hass: HomeAssistant) -> None:
    """How long the session has been good spans restarts.

    Starting the clock at startup would report a fortnight-old session as being
    a few minutes old every time Home Assistant is restarted.
    """
    signed_in = dt_util.utcnow() - timedelta(days=3)
    entry = MockConfigEntry(domain=DOMAIN, unique_id=ACCOUNT, options={})
    entry.add_to_hass(hass)
    coordinator = YvwCoordinator(
        hass,
        entry,
        StubApi(),
        ACCOUNT,
        METER,
        ADDRESS,
        portal_tz=MELBOURNE,
        probe=ProbeStore(hass),
        signed_in_at=signed_in,
    )

    assert coordinator.status_since == signed_in
    assert coordinator.signed_in_at == signed_in


def test_without_a_recorded_sign_in_the_clock_starts_now(
    hass: HomeAssistant,
) -> None:
    """Entries made before the sign-in time was recorded still work."""
    coordinator = build_coordinator(hass, StubApi())

    assert coordinator.status_since is not None
    assert coordinator.signed_in_at is None


async def test_only_the_first_find_of_the_day_teaches(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Later polls would each report a shorter wait than the last.

    Learning from every one would drag the start earlier for no reason.
    """
    from custom_components.yvw.schedule_store import ScheduleStore

    schedule = ScheduleStore(hass)
    await schedule.async_load()
    entry = MockConfigEntry(domain=DOMAIN, unique_id=ACCOUNT, options={})
    entry.add_to_hass(hass)
    coordinator = YvwCoordinator(
        hass,
        entry,
        StubApi(),
        ACCOUNT,
        METER,
        ADDRESS,
        portal_tz=MELBOURNE,
        probe=ProbeStore(hass),
        schedule=schedule,
    )

    recorded: list[timedelta] = []
    original = schedule.async_record

    async def counted(entry_id, minutes, took, today):
        recorded.append(took)
        return await original(entry_id, minutes, took, today)

    schedule.async_record = counted

    # Inside a window that nothing interrupted, which is the only time a
    # morning counts as a measurement at all.
    moment = datetime(2026, 8, 30, 5, 0, tzinfo=MELBOURNE)
    coordinator._started_at = moment - timedelta(hours=6)
    with patch("custom_components.yvw.coordinator.datetime") as clock:
        clock.now.return_value = moment
        await coordinator._async_learn_from(YvwData(yesterday_complete=True))
        await coordinator._async_learn_from(YvwData(yesterday_complete=True))

    assert len(recorded) == 1


async def test_nothing_is_learned_when_learning_is_off(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Someone who has set an hour deliberately should keep it."""
    from custom_components.yvw.schedule_store import ScheduleStore

    schedule = ScheduleStore(hass)
    await schedule.async_load()
    entry = MockConfigEntry(domain=DOMAIN, unique_id=ACCOUNT, options={CONF_ADAPTIVE_START: False})
    entry.add_to_hass(hass)
    coordinator = YvwCoordinator(
        hass,
        entry,
        StubApi(),
        ACCOUNT,
        METER,
        ADDRESS,
        portal_tz=MELBOURNE,
        probe=ProbeStore(hass),
        schedule=schedule,
    )

    await coordinator._async_learn_from(YvwData(yesterday_complete=True))

    assert schedule.get(entry.entry_id) is None
    assert coordinator.catchup_from_minutes == coordinator.catchup_from_hour * 60


# --- Recovering from a failed poll ------------------------------------------


async def _fail_at(
    hass: HomeAssistant,
    hour: int,
    *,
    error: Exception,
    previous: timedelta,
    failures: int = 1,
) -> timedelta:
    """Fail a poll at a given hour and return the wait it arms next."""
    coordinator = build_coordinator(hass, StubApi(error=error))
    coordinator.update_interval = previous
    moment = datetime(2026, 8, 30, hour, 0, tzinfo=MELBOURNE)
    with patch("custom_components.yvw.coordinator.datetime") as clock:
        clock.now.return_value = moment
        for _ in range(failures):
            with pytest.raises(UpdateFailed):
                await coordinator._async_update_data()
    return coordinator.update_interval


async def test_a_failed_poll_inside_the_window_tries_again_in_ten_minutes(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The interval is only recalculated on success, so a failure inherited it.

    Home Assistant re-arms the next poll from update_interval whatever the
    outcome. After a successful morning that interval is a full day, so one
    timed-out request left the integration not looking again until tomorrow —
    entities unavailable and a day of readings missed for a blip that lasted
    forty-five seconds.
    """
    armed = await _fail_at(
        hass, 7, error=YvwError("portal timed out"), previous=timedelta(hours=24)
    )

    assert armed == CATCHUP_RETRY


async def test_a_failure_outside_the_window_does_not_wait_a_whole_day(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Nothing is owed, but everything is unavailable until a poll succeeds."""
    armed = await _fail_at(hass, 12, error=YvwError("portal down"), previous=timedelta(hours=16))

    assert armed == FAILURE_RETRY


async def test_repeated_failures_back_off_but_stay_bounded(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """A portal that is down for hours should not be asked every half hour.

    Nor should the wait grow without limit: the cap is what brings the entities
    back promptly once it recovers.
    """
    armed = await _fail_at(
        hass,
        12,
        error=YvwError("portal down"),
        previous=timedelta(hours=16),
        failures=6,
    )

    assert armed == MAX_FAILURE_RETRY


async def test_backing_off_never_overshoots_the_next_window(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Waiting past the window would miss the morning it was backing off for."""
    armed = await _fail_at(
        hass,
        3,
        error=YvwError("portal down"),
        previous=timedelta(hours=24),
        failures=4,
    )

    # The window opens at four, an hour away — that, not a two hour backoff.
    assert armed == timedelta(hours=1)


async def test_a_recovered_poll_forgets_the_backoff(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Otherwise the next failure would start from the old ladder."""
    api = StubApi(error=YvwError("portal down"))
    coordinator = build_coordinator(hass, api)
    moment = datetime(2026, 8, 30, 12, 0, tzinfo=MELBOURNE)

    with patch("custom_components.yvw.coordinator.datetime") as clock:
        clock.now.return_value = moment
        for _ in range(4):
            with pytest.raises(UpdateFailed):
                await coordinator._async_update_data()
        api.error = None
        await coordinator._async_update_data()

        api.error = YvwError("portal down again")
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    assert coordinator.update_interval == FAILURE_RETRY


async def test_a_session_that_expires_is_not_retried_on_a_backoff(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Nothing but the user can fix it, and reauth restarts polling."""
    coordinator = build_coordinator(hass, StubApi(error=YvwAuthError("expired")))
    coordinator.update_interval = timedelta(hours=24)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()

    assert coordinator.update_interval == timedelta(hours=24)


async def test_the_session_sensor_still_reports_when_a_poll_fails(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """It answers the question a failed poll raises, so it must not go with it.

    Everything else going unavailable is right — the readings are stale. This
    one says whether the session is gone or the portal merely hiccuped, which is
    exactly what you look for when readings stop.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SID: "session",
            CONF_ACCOUNT_ID: ACCOUNT,
            CONF_METER_SERIAL: METER,
            CONF_ADDRESS: ADDRESS,
        },
        unique_id=ACCOUNT,
    )
    entry.add_to_hass(hass)

    with patch("custom_components.yvw.YvwApi", return_value=StubApi(hourly(24))):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator = entry.runtime_data
        coordinator.api = StubApi(error=YvwError("portal timed out"))
        await coordinator.async_refresh()
        await hass.async_block_till_done()

    assert coordinator.last_update_success is False
    session = hass.states.get("sensor.1_example_st_suburb_vic_3000_session")
    assert session is not None
    assert session.state == "active"


# --- Evidence from ordinary running -----------------------------------------


async def test_an_ordinary_keepalive_records_the_gap_it_survived(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Every ping that comes back proves the session lasted that long.

    Keeping that only while calibrating threw the evidence away: the options
    screen reported twenty-five minutes while the session was clearing an hour
    every hour, and answering "how long does a session last" meant running a
    measurement that costs a verification code.
    """
    probe = ProbeStore(hass)
    coordinator = build_coordinator(hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 60})
    coordinator._probe = probe
    coordinator._last_contact = dt_util.utcnow() - timedelta(minutes=61)

    assert coordinator.calibrating is False
    await coordinator._async_keepalive(datetime.now(MELBOURNE))

    assert probe.get(coordinator.config_entry.entry_id).survived_minutes == 61


async def test_a_shorter_gap_does_not_lower_the_best(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The figure is the longest gap proven, not the most recent one."""
    probe = ProbeStore(hass)
    coordinator = build_coordinator(hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 10})
    coordinator._probe = probe
    await probe.async_record_survived(coordinator.config_entry.entry_id, 120)
    coordinator._last_contact = dt_util.utcnow() - timedelta(minutes=11)

    await coordinator._async_keepalive(datetime.now(MELBOURNE))

    assert probe.get(coordinator.config_entry.entry_id).survived_minutes == 120


async def test_an_ordinary_keepalive_stays_out_of_the_logbook(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Recording it is not a reason to narrate it; only a run being watched is."""
    coordinator = build_coordinator(hass, StubApi(), {CONF_KEEPALIVE_MINUTES: 60})
    coordinator._probe = ProbeStore(hass)
    coordinator._last_contact = dt_util.utcnow() - timedelta(minutes=61)

    with patch("custom_components.yvw.coordinator.async_log_entry") as logbook:
        await coordinator._async_keepalive(datetime.now(MELBOURNE))

    logbook.assert_not_called()


# --- Only an undisturbed morning is a measurement ---------------------------


async def _learn_at(
    hass: HomeAssistant, hour: int, *, failed_first: bool = False, started: int = 0
) -> int | None:
    """Run a morning and return the start it learned, if it learned one."""
    from custom_components.yvw.schedule_store import ScheduleStore

    schedule = ScheduleStore(hass)
    await schedule.async_load()
    coordinator = build_coordinator(hass, StubApi(), {CONF_CATCHUP_FROM_HOUR: 3})
    coordinator._schedule = schedule
    coordinator._started_at = datetime(2026, 8, 30, started, 0, tzinfo=MELBOURNE)

    moment = datetime(2026, 8, 30, hour, 0, tzinfo=MELBOURNE)
    with patch("custom_components.yvw.coordinator.datetime") as clock:
        clock.now.return_value = moment
        if failed_first:
            coordinator.api = StubApi(error=YvwError("portal timed out"))
            with pytest.raises(UpdateFailed):
                await coordinator._async_update_data()
            coordinator.api = StubApi()
        await coordinator._async_learn_from(YvwData(yesterday_complete=True))

    learned = schedule.get(coordinator.config_entry.entry_id)
    return learned.minutes if learned else None


async def test_an_undisturbed_morning_is_learned_from(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The ordinary case still teaches it."""
    assert await _learn_at(hass, 3) == 2 * 60 + 30


async def test_a_morning_with_a_failed_poll_teaches_nothing(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """How long it took then measures the outage, not when readings appeared.

    This is what happened on the night the poll timed out: the readings were
    found hours later by a forced refresh, and that was recorded as the meter
    publishing late.
    """
    assert await _learn_at(hass, 5, failed_first=True) is None


async def test_a_find_outside_the_window_teaches_nothing(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """No scheduled attempt is running, so this is somebody forcing a refresh."""
    assert await _learn_at(hass, 14) is None


async def test_a_morning_home_assistant_slept_through_teaches_nothing(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Nothing was looking when the window opened, so the elapsed time is idle."""
    assert await _learn_at(hass, 6, started=5) is None


async def test_the_start_time_is_an_entity_not_just_a_dialog(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """It moves on its own, so it is worth seeing without opening the options."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SID: "session",
            CONF_ACCOUNT_ID: ACCOUNT,
            CONF_METER_SERIAL: METER,
            CONF_ADDRESS: ADDRESS,
        },
        unique_id=ACCOUNT,
        options={CONF_CATCHUP_FROM_HOUR: 3},
    )
    entry.add_to_hass(hass)

    with patch("custom_components.yvw.YvwApi", return_value=StubApi(hourly(24))):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    looking = hass.states.get("sensor.1_example_st_suburb_vic_3000_looking_for_readings_from")
    assert looking is not None
    assert looking.state == "3.0"
    assert looking.attributes["clock"] == "03:00"
    assert looking.attributes["learned"] is False
    assert looking.attributes["configured_from_hour"] == 3
    assert looking.attributes["next_window"]


async def test_the_start_time_entity_shows_what_was_learned(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """The learned time is the one actually in use, so it is the one shown."""
    from custom_components.yvw.stores import async_load_stores

    # Taken from the shared stores rather than patched in, because loading them
    # here caches them and the entry's own setup then reuses these. That also
    # exercises the sharing instead of working around it.
    schedule = (await async_load_stores(hass)).schedule
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SID: "session",
            CONF_ACCOUNT_ID: ACCOUNT,
            CONF_METER_SERIAL: METER,
            CONF_ADDRESS: ADDRESS,
        },
        unique_id=ACCOUNT,
        options={CONF_CATCHUP_FROM_HOUR: 1},
    )
    entry.add_to_hass(hass)
    await schedule.async_record(entry.entry_id, 150, timedelta(hours=2), date(2026, 9, 13))

    with (
        patch("custom_components.yvw.YvwApi", return_value=StubApi(hourly(24))),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    looking = hass.states.get("sensor.1_example_st_suburb_vic_3000_looking_for_readings_from")
    assert looking.state == "3.0"
    assert looking.attributes["clock"] == "03:00"
    assert looking.attributes["learned"] is True
    assert looking.attributes["last_moved_on"] == "2026-09-13"


async def test_the_start_time_is_a_number_so_it_can_be_graphed(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """A clock face cannot be plotted, and the trend is the point of it.

    It moves half an hour at a time; which way, and how far it has got, is what
    the sensor is for. So the state is hours after midnight and the readable
    form is an attribute.
    """
    from custom_components.yvw.stores import async_load_stores

    # Taken from the shared stores rather than patched in, because loading them
    # here caches them and the entry's own setup then reuses these. That also
    # exercises the sharing instead of working around it.
    schedule = (await async_load_stores(hass)).schedule
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SID: "session",
            CONF_ACCOUNT_ID: ACCOUNT,
            CONF_METER_SERIAL: METER,
            CONF_ADDRESS: ADDRESS,
        },
        unique_id=ACCOUNT,
        options={CONF_CATCHUP_FROM_HOUR: 2},
    )
    entry.add_to_hass(hass)
    # Half past midnight, the smallest step above the floor.
    await schedule.async_record(entry.entry_id, 60, timedelta(seconds=1), date(2026, 9, 23))

    with (
        patch("custom_components.yvw.YvwApi", return_value=StubApi(hourly(24))),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    looking = hass.states.get("sensor.1_example_st_suburb_vic_3000_looking_for_readings_from")
    assert float(looking.state) == 0.5
    assert looking.attributes["clock"] == "00:30"
    assert looking.attributes["unit_of_measurement"] == "h"
    assert looking.attributes["state_class"] == "measurement"


# --- Days that are not twenty-four hours long -------------------------------


def _readings_for(day: date, hours: int) -> list[UsageReading]:
    """Return one reading per actual hour of a local day.

    The stepping is done in UTC on purpose. Adding an hour to a wall-clock time
    skips or repeats the daylight saving hour rather than advancing real time,
    which is the very confusion these tests exist to guard against.
    """
    start = datetime.combine(day, datetime.min.time(), tzinfo=MELBOURNE).astimezone(UTC)
    return [
        UsageReading(start=(start + timedelta(hours=i)).astimezone(MELBOURNE), litres=10.0)
        for i in range(hours)
    ]


def test_the_day_daylight_saving_starts_is_twenty_three_hours(
    hass: HomeAssistant,
) -> None:
    """Melbourne's clocks go forward on 4 October 2026, so that day is short."""
    coordinator = build_coordinator(hass, StubApi())

    assert coordinator._hours_in_day(date(2026, 10, 4)) == 23
    assert coordinator._hours_in_day(date(2026, 10, 3)) == 24
    assert coordinator._hours_in_day(date(2026, 10, 5)) == 24


def test_the_day_daylight_saving_ends_is_twenty_five_hours(
    hass: HomeAssistant,
) -> None:
    """And back again in April, when the day gains an hour."""
    coordinator = build_coordinator(hass, StubApi())

    assert coordinator._hours_in_day(date(2027, 4, 4)) == 25


async def test_a_short_day_still_counts_as_complete(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The meter cannot report an hour the clock skipped.

    Demanding twenty-four would leave the morning asking every ten minutes for
    an hour that never existed, and the day would never be totalled.
    """
    short = date(2026, 10, 4)
    coordinator = build_coordinator(hass, StubApi())

    with patch("custom_components.yvw.coordinator.datetime") as clock:
        clock.now.return_value = datetime(2026, 10, 5, 3, 0, tzinfo=MELBOURNE)
        clock.combine = datetime.combine
        clock.min = datetime.min
        data = coordinator._summarise(_readings_for(short, 23))

    assert data.yesterday_complete is True
    assert data.last_full_day == short
    assert data.last_full_day_litres == 230.0


async def test_a_long_day_counts_as_complete_too(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Twenty-five readings is a full day in April, not an oddity to discard."""
    long_day = date(2027, 4, 4)
    coordinator = build_coordinator(hass, StubApi())

    with patch("custom_components.yvw.coordinator.datetime") as clock:
        clock.now.return_value = datetime(2027, 4, 5, 3, 0, tzinfo=MELBOURNE)
        clock.combine = datetime.combine
        clock.min = datetime.min
        data = coordinator._summarise(_readings_for(long_day, 25))

    assert data.yesterday_complete is True
    assert data.last_full_day == long_day


async def test_an_ordinary_day_still_needs_all_its_hours(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The short-day allowance must not let a genuinely partial day through."""
    ordinary = date(2026, 9, 23)
    coordinator = build_coordinator(hass, StubApi())

    with patch("custom_components.yvw.coordinator.datetime") as clock:
        clock.now.return_value = datetime(2026, 9, 24, 3, 0, tzinfo=MELBOURNE)
        clock.combine = datetime.combine
        clock.min = datetime.min
        data = coordinator._summarise(_readings_for(ordinary, 23))

    assert data.yesterday_complete is False
    assert data.last_full_day is None


async def test_today_is_never_asked_for(recorder_mock: Recorder, hass: HomeAssistant) -> None:
    """How much of today the portal has depends on the hour the look begins.

    Asking for it would put a bar on today's chart on some days and not others,
    for no gain: those hours arrive tomorrow as a complete day. Yarra Valley
    Water's own site does not offer today either.
    """
    api = StubApi()
    coordinator = build_coordinator(hass, api)
    moment = datetime(2026, 10, 5, 1, 30, tzinfo=MELBOURNE)

    with patch("custom_components.yvw.coordinator.datetime") as clock:
        clock.now.return_value = moment
        await coordinator._async_update_data()

    start, end = api.windows[-1]
    assert end == date(2026, 10, 4), "the window must stop at yesterday"
    assert start == date(2026, 10, 4) - timedelta(days=MAX_HISTORY_DAYS)


async def test_the_window_still_covers_the_portals_whole_horizon(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Ending a day earlier must not shorten how far back a gap can be healed."""
    api = StubApi()
    coordinator = build_coordinator(hass, api)
    moment = datetime(2026, 10, 5, 1, 30, tzinfo=MELBOURNE)

    with patch("custom_components.yvw.coordinator.datetime") as clock:
        clock.now.return_value = moment
        await coordinator._async_update_data()

    start, end = api.windows[-1]
    assert (end - start).days == MAX_HISTORY_DAYS


# --- The window keeps local time across a daylight saving change ------------


def _wait_at(hass: HomeAssistant, moment: datetime, start_hour: int) -> timedelta:
    """Return the wait to tomorrow's window, computed at a given moment."""
    coordinator = build_coordinator(hass, StubApi(), {CONF_CATCHUP_FROM_HOUR: start_hour})
    with patch("custom_components.yvw.coordinator.datetime") as clock:
        clock.now.return_value = moment
        return coordinator._until_tomorrow_morning(moment)


def test_the_wait_to_tomorrow_is_real_time_not_clock_time(hass: HomeAssistant) -> None:
    """Home Assistant waits the delay in real seconds, so it must be real time.

    On the night clocks go forward an hour of the clock never happens, so the
    wait to the same reading of the clock tomorrow is an hour shorter. Measured
    on the clock face it would be an hour too long and the morning would open at
    02:00 instead of 01:00.
    """
    forward = _wait_at(hass, datetime(2026, 10, 4, 1, 5, tzinfo=MELBOURNE), 1)
    assert forward == timedelta(hours=22, minutes=55)


def test_the_wait_is_an_hour_longer_when_clocks_go_back(hass: HomeAssistant) -> None:
    """And in April the day gains an hour, so the wait is longer."""
    back = _wait_at(hass, datetime(2027, 4, 4, 1, 5, tzinfo=MELBOURNE), 1)
    assert back == timedelta(days=1, minutes=55)


def test_an_ordinary_night_waits_the_usual_day(hass: HomeAssistant) -> None:
    """Nothing changes on the other three hundred and sixty three nights."""
    ordinary = _wait_at(hass, datetime(2026, 9, 20, 1, 5, tzinfo=MELBOURNE), 1)
    assert ordinary == timedelta(hours=23, minutes=55)


def test_the_window_lasts_its_full_hours_on_a_short_day(hass: HomeAssistant) -> None:
    """Six hours of looking means six real hours, not six hours of the clock.

    Measured on the clock face the window would close an hour early on the day
    the clocks go forward, cutting six attempts off the morning that most needs
    them.
    """
    coordinator = build_coordinator(
        hass, StubApi(), {CONF_CATCHUP_FROM_HOUR: 1, CONF_CATCHUP_HOURS: 6}
    )
    # The window opens 01:00 AEST and runs six real hours, to 08:00 AEDT. On the
    # clock face that reads as seven hours, because one of them never happened.
    assert coordinator._in_window(datetime(2026, 10, 4, 7, 30, tzinfo=MELBOURNE)) is True
    assert coordinator._in_window(datetime(2026, 10, 4, 8, 0, tzinfo=MELBOURNE)) is False
    # Before it opens is still outside.
    assert coordinator._in_window(datetime(2026, 10, 4, 0, 30, tzinfo=MELBOURNE)) is False


async def test_an_empty_poll_follows_a_replaced_meter(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """When the account has a new meter, the poll adopts it rather than reporting nothing."""
    api = StubApi(meter_serial="YAW0000002", readings_by_meter={"YAW0000002": hourly(3)})
    coordinator = build_coordinator(hass, api)

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    await hass.async_block_till_done()

    assert api.meters_asked == [METER, "YAW0000002"]
    assert coordinator.meter_serial == "YAW0000002"
    assert coordinator.config_entry.data[CONF_METER_SERIAL] == "YAW0000002"
    assert coordinator.data.latest is not None


async def test_an_empty_poll_with_the_same_meter_stays_empty(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """No readings and no meter change is simply a day the portal has nothing for."""
    api = StubApi()
    coordinator = build_coordinator(hass, api)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert api.meters_asked == [METER]
    assert coordinator.meter_serial == METER
    assert coordinator.data.latest is None


async def test_a_lapsed_session_found_while_checking_the_meter_asks_for_a_sign_in(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The reauthentication prompt is the one recovery path that cannot be swallowed.

    An empty window sends the coordinator to ask which meter the account has,
    and that request can be the one that discovers the session is gone. Treated
    as a failed meter check it would surface as "no readings" and nobody would
    ever be asked to sign in again.
    """
    api = StubApi(account_error=YvwAuthError("session expired"))
    coordinator = build_coordinator(hass, api)
    fired: list[Event] = []
    hass.bus.async_listen(EVENT_AUTH_FAILED, fired.append)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert api.accounts_asked == 1
    assert len(fired) == 1
    assert coordinator.session_active is False


async def test_an_unreachable_portal_while_checking_the_meter_leaves_the_window_empty(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Not being able to ask is not evidence the meter changed, nor a reason to fail.

    The readings themselves arrived, so the poll succeeded; only the extra
    question did not. Raising here would take every entity unavailable over a
    second request that was never needed.
    """
    api = StubApi(account_error=YvwError("the portal is down"))
    coordinator = build_coordinator(hass, api)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert api.accounts_asked == 1
    assert coordinator.last_update_success is True
    assert coordinator.meter_serial == METER
    assert coordinator.data.latest is None


async def test_a_meter_that_changed_but_still_has_nothing_is_not_an_error(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """A new meter with no readings yet is followed, and reports nothing for now."""
    api = StubApi(meter_serial="YAW0000002")
    coordinator = build_coordinator(hass, api)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert api.meters_asked == [METER, "YAW0000002"]
    assert coordinator.meter_serial == "YAW0000002"
    assert coordinator.last_update_success is True
    assert coordinator.data.latest is None


async def test_the_account_is_only_asked_when_the_window_comes_back_empty(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """A poll that found readings must not cost a second request."""
    api = StubApi(hourly(3))
    coordinator = build_coordinator(hass, api)

    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    await hass.async_block_till_done()

    assert api.accounts_asked == 0
    assert api.meters_asked == [METER]


async def _cost_rows(hass: HomeAssistant, statistic_id: str) -> list[dict]:
    from homeassistant.components.recorder.statistics import statistics_during_period
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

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


def _priced_api() -> StubApi:
    """An account whose water falls inside a known, closed billing period."""
    api = StubApi(hours_ending_now([500.0] * 6))
    today = dt_util.now(MELBOURNE).date()
    api.billing_periods = [
        BillingPeriod(start=today - timedelta(days=60), end=today + timedelta(days=30))
    ]
    api.next_meter_read = today + timedelta(days=30)
    return api


async def test_water_is_not_priced_until_a_customer_type_is_chosen(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The two tariffs are a quarter apart, so the default guesses at neither.

    An unpriced dashboard is a missing figure; a wrongly priced one is a figure
    the owner has no reason to doubt.
    """
    api = _priced_api()
    coordinator = build_coordinator(hass, api)

    await coordinator.async_refresh()

    assert await _cost_rows(hass, coordinator.cost_statistic_id) == []
    assert api.bills_asked == 0, "the portal is not even asked when nothing is priced"


async def test_choosing_a_customer_type_records_what_the_water_cost(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    api = _priced_api()
    coordinator = build_coordinator(
        hass, api, {CONF_CUSTOMER_TYPE: CustomerType.WATER_AND_SEWER.value}
    )

    await coordinator.async_refresh()

    rows = await _cost_rows(hass, coordinator.cost_statistic_id)
    assert len(rows) == 6
    assert rows[-1]["sum"] > 0
    # Six hours of half a cubic metre each, all inside the opening step.
    assert rows[-1]["sum"] == pytest.approx(3.0 * 3.8313, abs=0.01)


async def test_the_cost_series_sits_beside_the_consumption_one(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """So both can be picked on the Water dashboard without hunting."""
    coordinator = build_coordinator(hass, _priced_api())
    assert coordinator.statistic_id.startswith("yvw:water_consumption_")
    assert coordinator.cost_statistic_id.startswith("yvw:water_cost_")
    assert coordinator.cost_statistic_id.removeprefix(
        "yvw:water_cost_"
    ) == coordinator.statistic_id.removeprefix("yvw:water_consumption_")


async def test_water_only_costs_less_than_water_and_sewer(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Which is the whole reason the choice is put to the owner."""
    both = build_coordinator(
        hass, _priced_api(), {CONF_CUSTOMER_TYPE: CustomerType.WATER_AND_SEWER.value}
    )
    await both.async_refresh()
    dearer = (await _cost_rows(hass, both.cost_statistic_id))[-1]["sum"]

    only = build_coordinator(
        hass, _priced_api(), {CONF_CUSTOMER_TYPE: CustomerType.WATER_ONLY.value}
    )
    await only.async_refresh()
    cheaper = (await _cost_rows(hass, only.cost_statistic_id))[-1]["sum"]

    assert cheaper < dearer


async def test_a_portal_that_will_not_say_what_it_billed_still_records_the_water(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Costs are a convenience; the readings are the point.

    If the billing page changes shape or the call fails, the poll must still
    succeed and the consumption must still be recorded.
    """
    api = _priced_api()
    api.billing_periods = []
    api.next_meter_read = None
    coordinator = build_coordinator(
        hass, api, {CONF_CUSTOMER_TYPE: CustomerType.WATER_AND_SEWER.value}
    )

    await coordinator.async_refresh()

    assert coordinator.last_update_success
    assert await _cost_rows(hass, coordinator.statistic_id), "the litres are still there"
    assert await _cost_rows(hass, coordinator.cost_statistic_id) == []
