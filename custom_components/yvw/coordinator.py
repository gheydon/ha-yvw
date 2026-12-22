"""Poll the YVW portal and keep its session alive."""

from __future__ import annotations

import logging
import random
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any

from homeassistant.components.logbook import async_log_entry
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import BillingPeriod, UsageReading, YvwApi
from .const import (
    CATCHUP_RETRY,
    CONF_ADAPTIVE_START,
    CONF_CATCHUP_FROM_HOUR,
    CONF_CATCHUP_HOURS,
    CONF_CUSTOMER_TYPE,
    CONF_KEEPALIVE_MINUTES,
    CONF_METER_SERIAL,
    CONF_PROBE_ENABLED,
    CONF_PROBE_STEP_MINUTES,
    CONF_QUIET_UNDER_LITRES,
    DEFAULT_ADAPTIVE_START,
    DEFAULT_CATCHUP_FROM_HOUR,
    DEFAULT_CATCHUP_HOURS,
    DEFAULT_CUSTOMER_TYPE,
    DEFAULT_KEEPALIVE_MINUTES,
    DEFAULT_PROBE_STEP_MINUTES,
    DEFAULT_QUIET_UNDER_LITRES,
    DOMAIN,
    EVENT_AUTH_FAILED,
    EVENT_DAY_COMPLETE,
    EVENT_KEEPALIVE,
    EVENT_NEW_READINGS,
    FAILURE_RETRY,
    KEEPALIVE_JITTER,
    KEEPALIVE_RETRY,
    MAX_FAILURE_RETRY,
    MAX_HISTORY_DAYS,
    MAX_KEEPALIVE_MINUTES,
    MAX_PROBE_MINUTES,
    PROBE_SAFETY_MARGIN,
    QUIET_LOOKBACK_DAYS,
    STEADY_TOLERANCE,
    STEADY_TOLERANCE_FLOOR,
    UPDATE_INTERVAL,
    WATCHDOG_GRACE,
    WATCHDOG_INTERVAL,
)
from .cost import async_refresh_cost, cost_statistic_id_for, periods_including_open
from .exceptions import YvwAuthError, YvwError
from .probe import ProbeState, ProbeStore
from .schedule_store import LearnedStart, ScheduleStore, clock
from .statistics import async_hourly_litres, async_insert_statistics, statistic_id_for
from .tariff import CustomerType

_LOGGER = logging.getLogger(__name__)

type YvwConfigEntry = ConfigEntry[YvwCoordinator]


def _elapsed(start: datetime, end: datetime) -> timedelta:
    """Return the time that actually passes between two moments.

    Subtracting two aware datetimes that share a timezone compares clock faces
    and ignores the offset, so across a daylight saving change it answers an
    hour out. Everything here is a delay that Home Assistant will wait in real
    seconds, so the comparison has to be made in real time.
    """
    return end.astimezone(UTC) - start.astimezone(UTC)


@dataclass(slots=True)
class YvwData:
    """The most recent readings, for the sensor entities."""

    latest: UsageReading | None = None
    yesterday_complete: bool = False
    last_full_day: date | None = None
    last_full_day_litres: float | None = None
    last_full_day_hours: tuple[float, ...] = ()
    """That day's hourly figures, in order, for anything a total cannot answer.

    Whether the water ever stopped is the obvious one: two days can use the
    same amount, one of them in bursts with the meter still in between, the
    other by never quite stopping. Only the hours tell them apart.
    """

    quiet_hours_last_full_day: int | None = None
    """How many of that day's hours the water was effectively off."""

    hours_since_quiet: float | None = None
    """Hours between the last quiet hour and the latest hour on record.

    The figure a single day cannot give. A day that began at 9am with a leak
    still has its quiet morning, so it reads as an ordinary day and says
    nothing until the day after; counting from the last quiet hour instead
    notices the same leak as soon as the evening's hours arrive, and keeps
    counting if it has now been three days, which is a far louder thing to
    know than that yesterday had no quiet hours in it.

    ``None`` while nothing is stored yet. Capped at the lookback window: past
    that the answer stops being interesting and the query stops being cheap.
    """


class YvwCoordinator(DataUpdateCoordinator[YvwData]):
    """Fetch hourly readings, record them as statistics, and hold the session open."""

    config_entry: YvwConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: YvwConfigEntry,
        api: YvwApi,
        account_id: str,
        meter_serial: str,
        address: str,
        portal_tz: tzinfo,
        probe: ProbeStore,
        signed_in_at: datetime | None = None,
        schedule: ScheduleStore | None = None,
        statistic_id: str | None = None,
    ) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.api = api
        # The options this coordinator was built from, so that a later change
        # to the entry can be told apart from a change to the settings. Only
        # the latter is worth a reload.
        self.loaded_options = dict(config_entry.options)
        self.account_id = account_id
        self.meter_serial = meter_serial
        self.address = address
        # Told to the coordinator rather than worked out here, because an entry
        # that predates identity moving onto the account keeps the series it
        # has been writing to. Left unsaid it is the account's own.
        self.statistic_id = statistic_id or statistic_id_for(account_id)
        self._portal_tz = portal_tz
        self._probe = probe
        self._signed_in_at = signed_in_at
        self._schedule = schedule
        # The day the readings were last found, so a morning is only learned
        # from once however many times the coordinator runs.
        self._found_on: date | None = None
        # The day yesterday was last confirmed complete, and how many polls
        # have failed in a row. A failure cannot ask the data whether readings
        # are still owed: stale data claims yesterday is complete all day.
        self._complete_for: date | None = None
        self._failures = 0
        # A morning is only a measurement of when readings appear if nothing
        # interrupted the attempts. These say when this started running, and
        # the last day something did.
        self._started_at = datetime.now(self._portal_tz)
        self._disrupted_on: date | None = None
        self._cancel_keepalive: Callable[[], None] | None = None
        self._session_started: datetime | None = None
        self._last_contact: datetime | None = None
        # What the water costs is worked out from the billing periods, which
        # change once a quarter. Holding them avoids asking the portal for
        # something that cannot have moved since the last poll.
        self._billing_periods: list[BillingPeriod] = []
        self._priced_periods: list[BillingPeriod] = []
        self._next_meter_read: date | None = None
        self._last_keepalive: datetime | None = None
        self._session_dead = False
        self._expired_at: datetime | None = None
        # When the session last changed between working and not. A session that
        # is still good has been good since it was signed in, which is what the
        # user wants to see — not the time since Home Assistant last started.
        self._status_since: datetime = signed_in_at or dt_util.utcnow()
        self._cancel_watchdog: Callable[[], None] | None = None
        self._stall_reported = False

        @callback
        def _dummy_listener() -> None:
            """Keep the coordinator polling even when no entity is subscribed.

            The statistics import is the point of this integration, and it only
            runs from _async_update_data. Without a listener the coordinator
            would never be scheduled.
            """

        self.async_add_listener(_dummy_listener)

    # --- Keep-alive ---------------------------------------------------------

    @property
    def session_age(self) -> timedelta | None:
        """Return how long the current session has been alive."""
        return self._session_age()

    @property
    def signed_in_at(self) -> datetime | None:
        """Return when the user last signed in, if it was recorded."""
        return self._signed_in_at

    @property
    def session_active(self) -> bool:
        """Return whether the portal session is usable."""
        return not self._session_dead

    @property
    def status_since(self) -> datetime:
        """Return when the session last changed between working and not."""
        return self._status_since

    @callback
    def _async_set_session_dead(self, dead: bool) -> None:
        """Record a change in whether the session works, and say so.

        The sensor reads this from the coordinator, so nothing updates unless
        listeners are told — and a history of how long the session was up or
        down is only as good as the moment it was written.
        """
        if dead == self._session_dead:
            return
        self._session_dead = dead
        self._status_since = dt_util.utcnow()
        self._expired_at = dt_util.utcnow() if dead else None
        self.async_update_listeners()

    @property
    def expired_at(self) -> datetime | None:
        """Return when the session was found to have lapsed, if it has."""
        return self._expired_at

    @property
    def last_keepalive(self) -> datetime | None:
        """Return when the portal was last pinged to hold the session open."""
        return self._last_keepalive

    @property
    def last_contact(self) -> datetime | None:
        """Return when the portal was last successfully contacted."""
        return self._last_contact

    @property
    def keepalive_running(self) -> bool:
        """Return whether a keep-alive ping is currently scheduled."""
        return self._cancel_keepalive is not None

    @property
    def probe_state(self) -> ProbeState:
        """Return what has been measured about the session timeout."""
        return self._probe.get(self.config_entry.entry_id)

    @property
    def calibrating(self) -> bool:
        """Return whether the interval is being stretched to find the timeout."""
        return (
            bool(self.config_entry.options.get(CONF_PROBE_ENABLED))
            and not self.probe_state.concluded
        )

    @property
    def learning_start(self) -> bool:
        """Return whether the start steers itself."""
        return bool(self.config_entry.options.get(CONF_ADAPTIVE_START, DEFAULT_ADAPTIVE_START))

    @property
    def learned_start(self) -> LearnedStart | None:
        """Return the start learned from recent mornings, if any."""
        if self._schedule is None or not self.learning_start:
            return None
        return self._schedule.get(self.config_entry.entry_id)

    @property
    def catchup_from_minutes(self) -> int:
        """Return how far into the day the look for readings begins.

        The configured hour is where it starts from; once it has watched a few
        mornings it uses what it learned instead.
        """
        learned = self.learned_start
        if learned is not None:
            return learned.minutes
        return self.catchup_from_hour * 60

    @property
    def looking_from(self) -> str:
        """Return the time the daily look begins, learned or configured."""
        return clock(self.catchup_from_minutes)

    @property
    def next_window(self) -> datetime:
        """Return when the look for readings next begins."""
        now = datetime.now(self._portal_tz)
        return now + self._next_window(now)

    @property
    def catchup_from_hour(self) -> int:
        """Return the configured hour the daily look begins."""
        hour = self.config_entry.options.get(CONF_CATCHUP_FROM_HOUR, DEFAULT_CATCHUP_FROM_HOUR)
        return max(0, min(int(hour), 23))

    @property
    def catchup_hours(self) -> int:
        """Return how long to keep looking each morning."""
        hours = self.config_entry.options.get(CONF_CATCHUP_HOURS, DEFAULT_CATCHUP_HOURS)
        # Past midnight the window would run into the next day's, so it stops
        # at the end of the day it started.
        return max(1, min(int(hours), 24 - (self.catchup_from_minutes // 60)))

    @property
    def configured_interval_minutes(self) -> int:
        """Return the interval the user asked for."""
        return self.config_entry.options.get(CONF_KEEPALIVE_MINUTES, DEFAULT_KEEPALIVE_MINUTES)

    @property
    def keepalive_interval(self) -> timedelta:
        """Return how long to leave the session alone before touching it.

        While calibrating this climbs a step past the longest gap already
        survived, so each ping tests a slightly longer idle period than the last
        until one finds the session gone.
        """
        minutes = self.configured_interval_minutes
        if self.calibrating:
            step = self.config_entry.options.get(
                CONF_PROBE_STEP_MINUTES, DEFAULT_PROBE_STEP_MINUTES
            )
            minutes = max(minutes, self.probe_state.survived_minutes + step)
            # Measuring is allowed further than anyone should configure, or it
            # would only ever report the configurable ceiling back.
            return timedelta(minutes=min(minutes, MAX_PROBE_MINUTES))
        return timedelta(minutes=min(minutes, MAX_KEEPALIVE_MINUTES))

    @callback
    def async_start_keepalive(self) -> None:
        """Begin pinging the portal so the session does not idle out.

        Losing the session costs the user a verification round trip, so this runs far
        more often than the data poll. The interval is an option because the
        portal's real idle timeout is not published and is worth measuring.
        """
        if self._cancel_keepalive is not None:
            return
        if self._session_started is None:
            self._session_started = dt_util.utcnow()
        self._async_schedule_keepalive()

    @callback
    def _async_schedule_keepalive(self, delay: timedelta | None = None) -> None:
        """Arm the next ping.

        Without a delay this is a fresh interval, jittered a little shorter:
        exact clockwork is the one thing a person browsing their own usage never
        produces. A given delay is used as it stands, which is how a wake-up
        that turns out to be early asks for the remaining time rather than
        starting the wait over.
        """
        if delay is not None:
            seconds = max(1.0, delay.total_seconds())
        else:
            seconds = self.keepalive_interval.total_seconds()
            if not self.calibrating:
                # Jitter only shortens the gap; lengthening one could outlast
                # the timeout being measured.
                seconds = random.uniform(seconds * (1 - KEEPALIVE_JITTER), seconds)
        self._cancel_keepalive = async_call_later(self.hass, seconds, self._async_keepalive)

    @callback
    def async_stop_keepalive(self) -> None:
        """Stop pinging the portal."""
        if self._cancel_keepalive is not None:
            self._cancel_keepalive()
            self._cancel_keepalive = None

    @callback
    def async_start_watchdog(self) -> None:
        """Watch that the keep-alive is actually still running.

        Everything else here reports a session that has gone. Nothing reported a
        keep-alive that had simply stopped, and a stopped loop looks exactly
        like a healthy one until the readings quietly stop. This makes no
        requests: it only compares the clock against when the portal was last
        touched.
        """
        if self._cancel_watchdog is None:
            self._cancel_watchdog = async_track_time_interval(
                self.hass, self._async_watchdog, WATCHDOG_INTERVAL
            )

    @callback
    def async_stop_watchdog(self) -> None:
        """Stop watching."""
        if self._cancel_watchdog is not None:
            self._cancel_watchdog()
            self._cancel_watchdog = None

    async def _async_watchdog(self, _now: datetime) -> None:
        """Notice a keep-alive that has stopped, say so, and restart it.

        Also nudges the entities, so how long the session has been up or down
        keeps counting rather than freezing until the next poll.
        """
        self.async_update_listeners()
        if self._session_dead or self._last_contact is None:
            # Nothing to guard: the user has been asked to sign in again.
            return

        overdue_after = self.keepalive_interval * WATCHDOG_GRACE
        idle = dt_util.utcnow() - self._last_contact
        if idle <= overdue_after:
            self._stall_reported = False
            return

        if self._stall_reported:
            return
        self._stall_reported = True

        idle_minutes = round(idle.total_seconds() / 60)
        _LOGGER.error(
            "The keep-alive has not run for %s minutes, well past its %s interval. "
            "Restarting it; the session may already have lapsed",
            idle_minutes,
            self.keepalive_interval,
        )
        self._async_log_activity(
            f"keep-alive had stopped for {idle_minutes} minutes; restarting it"
        )
        self._async_fire_keepalive("stalled", idle_minutes)

        # Re-arm and try immediately: the session may still be saveable.
        self.async_stop_keepalive()
        self._async_schedule_keepalive(timedelta(seconds=1))

    async def _async_keepalive(self, _now: datetime) -> None:
        """Touch the portal so the session does not go idle.

        Whatever happens in here, the next ping is armed on the way out. A
        keep-alive that stops scheduling itself fails silently and looks exactly
        like a session the portal dropped, so the loop is kept alive even when
        something inside it misbehaves.
        """
        self._cancel_keepalive = None
        reschedule: timedelta | None = None

        try:
            # Any successful request resets the portal's idle clock, so a poll
            # that just ran has already done this ping's job. Skipping keeps the
            # request count to the minimum that holds the session open — but
            # only the time still owed is waited out. Starting a fresh interval
            # here would let the gap grow towards twice what was configured,
            # which is the opposite of the safety margin the setting provides.
            interval = self.keepalive_interval
            idle = dt_util.utcnow() - (self._last_contact or dt_util.utcnow())
            if self._last_contact is not None and idle < interval:
                reschedule = interval - idle
                return

            idle_minutes = round(idle.total_seconds() / 60)

            try:
                await self.api.async_ping(self.account_id)
                self._last_contact = self._last_keepalive = dt_util.utcnow()
                self._stall_reported = False
            except YvwAuthError:
                # Nothing will revive the session without the user, so stop
                # pinging a dead one and ask them to sign in again.
                _LOGGER.warning(
                    "The Yarra Valley Water session expired after %s of keep-alive "
                    "pings every %s; re-authentication is needed",
                    self._session_age(),
                    self.keepalive_interval,
                )
                if self.calibrating:
                    await self._async_conclude_calibration(idle_minutes)
                self._async_set_session_dead(True)
                self._async_fire_keepalive("expired", idle_minutes)
                self._async_fire_auth_failed("keepalive")
                self.config_entry.async_start_reauth(self.hass)
                return
            except YvwError as err:
                # A transient failure is not worth escalating, but it does mean
                # the session went untouched, so try again shortly rather than
                # after another whole interval.
                _LOGGER.debug("Keep-alive ping failed after %s min idle: %s", idle_minutes, err)
                self._async_fire_keepalive("failed", idle_minutes, error=str(err))
                reschedule = KEEPALIVE_RETRY
                return

            # Every ping that comes back proves the session survived that gap,
            # whether or not anyone asked for a measurement. Keeping it only
            # while calibrating threw the evidence away: the options screen
            # reported twenty-five minutes while the session was clearing an
            # hour every hour, and answering how long a session lasts meant
            # running a measurement that ends by costing a verification code.
            proved = await self._probe.async_record_survived(
                self.config_entry.entry_id, idle_minutes
            )
            if proved and not self.calibrating:
                _LOGGER.debug("Session has now survived %s minutes idle untouched", idle_minutes)

            if self.calibrating:
                next_minutes = round(self.keepalive_interval.total_seconds() / 60)
                _LOGGER.info(
                    "Session survived %s minutes idle; next test %s minutes",
                    idle_minutes,
                    next_minutes,
                )
                # While measuring, each ping is a result worth seeing without
                # reading a log file, so it goes in the logbook.
                self._async_log_activity(
                    f"session survived {idle_minutes} minutes idle, "
                    f"testing {next_minutes} minutes next"
                )
            if _LOGGER.isEnabledFor(logging.DEBUG):
                _LOGGER.debug(
                    "Keep-alive ok, session age %s, portal session clock: %s",
                    self._session_age(),
                    await self.api.async_probe_session_time(),
                )
            self._async_fire_keepalive("ok", idle_minutes)
            # The sensor reads this from the coordinator, so it has to be told.
            self.async_update_listeners()
        except Exception:
            # Anything unforeseen would otherwise end the loop without a word.
            # A request timing out lands here, and left the session untouched,
            # so it is retried soon rather than a whole interval later.
            _LOGGER.exception("Keep-alive failed unexpectedly; retrying shortly")
            reschedule = KEEPALIVE_RETRY
        finally:
            # A dead session is the one case where stopping is correct: the
            # reauth flow restarts this once the user has signed in.
            if self._session_dead:
                self._cancel_keepalive = None
            else:
                self._async_schedule_keepalive(reschedule)

    @callback
    def _async_log_activity(self, message: str) -> None:
        """Write a line to the logbook, so a run can be followed as it happens."""
        async_log_entry(self.hass, self.address, message, DOMAIN)

    async def _async_conclude_calibration(self, idle_minutes: int) -> None:
        """Record the gap that killed the session and settle on a safe interval."""
        age = self._session_age()
        state = await self._probe.async_record_failure(
            self.config_entry.entry_id,
            idle_minutes,
            round(age.total_seconds() / 60) if age else 0,
        )
        safe = max(1, int(state.survived_minutes * PROBE_SAFETY_MARGIN)) or 1
        _LOGGER.warning(
            "Session timeout found: %s. Keep-alive set to %s minutes and "
            "calibration switched off; sign in again to resume",
            state.summary,
            safe,
        )
        self._async_log_activity(
            f"session lapsed after {idle_minutes} minutes idle: {state.summary}. "
            f"Keep-alive set to {safe} minutes; sign in again to resume"
        )
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            options={
                **self.config_entry.options,
                CONF_PROBE_ENABLED: False,
                CONF_KEEPALIVE_MINUTES: safe,
            },
        )

    def _session_age(self) -> timedelta | None:
        """Return how long the current session has been alive."""
        if self._session_started is None:
            return None
        return dt_util.utcnow() - self._session_started

    # --- Polling ------------------------------------------------------------

    async def _async_update_data(self) -> YvwData:
        """Fetch readings, and choose when to look again whatever the outcome.

        Home Assistant re-arms the next poll from the interval left on the
        coordinator, so the failure path has to set one too. Without this it
        inherited whatever the last success chose — after a successful morning,
        a full day — and one timed-out request meant no further attempt until
        tomorrow, with every entity unavailable until then.
        """
        try:
            data = await self._async_poll()
        except ConfigEntryAuthFailed:
            # Only the user can fix this, and signing in again restarts polling.
            raise
        except Exception:
            self._failures += 1
            now = datetime.now(self._portal_tz)
            if self._in_window(now):
                self._disrupted_on = now.date()
            self.update_interval = self._after_failure()
            _LOGGER.debug(
                "Poll failed (%s in a row); looking again in %s",
                self._failures,
                self.update_interval,
            )
            raise
        self._failures = 0
        return data

    async def _async_poll(self) -> YvwData:
        """Fetch readings, append them to statistics, and summarise the latest.

        Only up to yesterday is asked for. The portal will serve whichever hours
        of today have finished, but how many that is depends on the time the
        morning's look happens to start, so today's chart would gain a stray bar
        on some days and not others. Yarra Valley Water's own site does not offer
        today either. Nothing is lost by waiting: those hours arrive tomorrow as
        part of a complete day.
        """
        yesterday = (datetime.now(self._portal_tz) - timedelta(days=1)).date()
        start_date = yesterday - timedelta(days=MAX_HISTORY_DAYS)

        try:
            readings = await self.api.async_get_hourly_usage(
                self.account_id, self.meter_serial, start_date, yesterday
            )
            if not readings:
                readings = await self._async_follow_a_replaced_meter(start_date, yesterday)
        except YvwAuthError as err:
            _LOGGER.warning(
                "The Yarra Valley Water session expired after %s; re-authentication is needed",
                self._session_age(),
            )
            self._async_set_session_dead(True)
            self.async_stop_keepalive()
            self._async_fire_auth_failed("poll")
            raise ConfigEntryAuthFailed(str(err)) from err
        except YvwError as err:
            raise UpdateFailed(str(err)) from err

        # A successful poll proves the session is healthy again, and counts as
        # contact for the purposes of the idle clock.
        self._async_set_session_dead(False)
        self._last_contact = dt_util.utcnow()
        self.async_start_keepalive()

        added = await async_insert_statistics(self.hass, self.statistic_id, self.address, readings)
        if added:
            _LOGGER.debug("Recorded %s new hourly readings for %s", len(added), self.meter_serial)
            self._async_fire_new_readings(added)

        # After the consumption is stored, never before: the cost series is
        # derived by reading those hours back.
        await self._async_refresh_cost(readings, added)

        data = self._summarise(readings)
        data = replace(data, hours_since_quiet=await self._async_hours_since_quiet(readings))
        # Tied to the hours having just been recorded, not to the day merely
        # looking complete: `added` is empty when a poll re-reads what is
        # already stored, so a restart re-summarising the same history
        # announces nothing and nobody is told twice about one day.
        if data.last_full_day is not None and any(
            reading.start.astimezone(self._portal_tz).date() == data.last_full_day
            for reading in added
        ):
            self._async_fire_day_complete(data)
        if data.yesterday_complete:
            # What a failure needs to know: whether today's readings are still
            # owed. Stale data cannot answer that, because it says yesterday was
            # complete right through tomorrow.
            self._complete_for = datetime.now(self._portal_tz).date()
        await self._async_learn_from(data)
        self.update_interval = self._next_poll(data)
        _LOGGER.debug(
            "Yesterday %s; next poll in %s",
            "complete" if data.yesterday_complete else "still incomplete",
            self.update_interval,
        )
        return data

    async def _async_follow_a_replaced_meter(
        self, start_date: date, end_date: date
    ) -> list[UsageReading]:
        """Re-fetch with the account's current meter if ours has been replaced.

        Yarra Valley Water replaces meters, and the account then has a
        different serial. The portal answers every usage request for the old
        one with "Not available" from then on, however the window is cut, so
        the integration would poll a meter that no longer exists forever while
        the portal's own site shows the readings.

        An empty window is the signature of that, and a narrow one: the window
        asked for is the whole thirty days the portal will serve, so nothing in
        it means nothing in a month, which no working meter produces. Only then
        is the account asked which meter it has now, and only a different
        answer is acted on. Anything else leaves the empty window alone — a
        poll finding nothing is a normal thing to happen on its own.

        What comes back is adopted for this coordinator and written to the
        entry, so a swap heals without waiting for a restart. Nothing else
        moves with it: the entities, the device and the statistics are all
        named for the account, which is the same account it always was. The
        one thing left stale is the serial shown on the device page, which is
        read when the entities are built and so is right again after the next
        restart.
        """
        try:
            site = await self.api.async_get_account(self.account_id)
        except YvwAuthError:
            # The session has lapsed, which says nothing about the meter.
            # Left to the caller, where it becomes a sign-in prompt — without
            # this the one recovery path the integration cannot do without
            # would be swallowed as a failed meter check.
            raise
        except YvwError as err:
            # Not being able to ask is not evidence either way, so the window
            # stays as empty as it was before the check.
            _LOGGER.debug("Could not check which meter the account has: %s", err)
            return []

        if not site.meter_serial or site.meter_serial == self.meter_serial:
            return []

        _LOGGER.warning(
            "The meter on account %s is now %s (was %s); following the new meter",
            self.account_id,
            site.meter_serial,
            self.meter_serial,
        )
        self.meter_serial = site.meter_serial
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_METER_SERIAL: site.meter_serial},
        )
        return await self.api.async_get_hourly_usage(
            self.account_id, self.meter_serial, start_date, end_date
        )

    async def _async_learn_from(self, data: YvwData) -> None:
        """Move tomorrow's start based on how long today's readings took.

        Only the moment they are first found says anything: later polls on the
        same day would report a shorter and shorter wait and drag the start
        earlier for no reason.
        """
        if self._schedule is None or not self.learning_start:
            return
        now = datetime.now(self._portal_tz)
        if not data.yesterday_complete or self._found_on == now.date():
            return
        if not self._in_window(now) or self._morning_was_interrupted(now):
            return
        self._found_on = now.date()

        took = now - self._morning(now)

        learned = await self._schedule.async_record(
            self.config_entry.entry_id,
            self.catchup_from_minutes,
            took,
            now.date(),
        )
        _LOGGER.debug(
            "Readings found %s after looking began; starting at %s tomorrow",
            took,
            learned.clock,
        )

    def _morning_was_interrupted(self, now: datetime) -> bool:
        """Return whether anything stopped today's attempts running as intended.

        How long the readings took to find only measures when they appeared if
        the attempts actually ran on cadence from the moment the window opened.
        A poll that failed, or a Home Assistant that was not running, breaks
        that: the elapsed time then measures the interruption instead. Learning
        from it moves the start for the wrong reason — a night the portal timed
        out taught this that the meter had begun publishing hours later.
        """
        return self._disrupted_on == now.date() or self._started_at > self._morning(now)

    def _next_poll(self, data: YvwData) -> timedelta:
        """Return how long to wait before looking for readings again.

        A day's readings appear the following morning, at no time the portal
        publishes. So rather than polling blindly around the clock, this looks
        from early morning every ten minutes until yesterday is complete, then
        waits until tomorrow. A day that never completes is given up on by
        mid-morning: retrying until midnight would only ask repeatedly for
        readings that are not coming.
        """
        now = datetime.now(self._portal_tz)

        if data.yesterday_complete:
            return self._until_tomorrow_morning(now)
        if self._in_window(now):
            return CATCHUP_RETRY
        return self._next_window(now)

    def _after_failure(self) -> timedelta:
        """Return how long to wait after a poll that did not get through.

        Readings still owed today are worth the window's own cadence: that is
        what the window is for, and it already stops itself by mid-morning. With
        nothing owed the only cost of waiting is that the entities stay
        unavailable, so this backs off instead of retrying hard — but never past
        the next window, which would miss the morning it was waiting for.
        """
        now = datetime.now(self._portal_tz)
        if self._complete_for != now.date() and self._in_window(now):
            return CATCHUP_RETRY
        backoff = min(FAILURE_RETRY * 2 ** (self._failures - 1), MAX_FAILURE_RETRY)
        return min(backoff, self._next_window(now))

    def _in_window(self, now: datetime) -> bool:
        """Return whether now is inside today's catch-up window."""
        opens = self._morning(now)
        if now < opens:
            return False
        return _elapsed(opens, now) < timedelta(hours=self.catchup_hours)

    def _next_window(self, now: datetime) -> timedelta:
        """Return the wait until the catch-up window next opens."""
        if now < self._morning(now):
            return _elapsed(now, self._morning(now))
        return self._until_tomorrow_morning(now)

    def _morning(self, now: datetime) -> datetime:
        """Return the start of today's catch-up window.

        A wall clock time: the look begins at the same reading of the clock all
        year, so it does not wander by an hour when daylight saving starts.
        """
        minutes = self.catchup_from_minutes
        return now.replace(hour=minutes // 60, minute=minutes % 60, second=0, microsecond=0)

    def _until_tomorrow_morning(self, now: datetime) -> timedelta:
        """Return the wait until the next catch-up window opens."""
        return _elapsed(now, self._morning(now + timedelta(days=1)))

    @callback
    def _async_fire(self, event_type: str, data: dict[str, Any]) -> None:
        """Fire an event, waiting for startup to finish if it has not.

        Config entries are set up before automations are listening, so an event
        fired during startup reaches nobody. A session found expired on the
        first poll after a restart is exactly that case, and is the one most
        worth being told about.
        """
        if self.hass.state is CoreState.running:
            self.hass.bus.async_fire(event_type, data)
            return

        @callback
        def _fire_when_started(_hass: HomeAssistant) -> None:
            self.hass.bus.async_fire(event_type, data)

        async_at_started(self.hass, _fire_when_started)

    @callback
    def _async_fire_keepalive(
        self, outcome: str, idle_minutes: int, error: str | None = None
    ) -> None:
        """Announce the result of a keep-alive attempt.

        Fired whether the ping worked, failed transiently, or found the session
        gone, so an automation can report each one without reading a log. Not
        fired when a wake-up is skipped because a poll already touched the
        portal — nothing was asked of it, so there is no outcome to report.
        """
        self._async_fire(
            EVENT_KEEPALIVE,
            {
                "entry_id": self.config_entry.entry_id,
                "account_id": self.account_id,
                "address": self.address,
                "outcome": outcome,
                "idle_minutes": idle_minutes,
                "next_minutes": round(self.keepalive_interval.total_seconds() / 60),
                "session_age": str(self._session_age()),
                "calibrating": self.calibrating,
                "measurement": self.probe_state.summary,
                "error": error,
            },
        )

    @callback
    def _async_fire_auth_failed(self, detected_by: str) -> None:
        """Announce that the session has lapsed and a person is needed.

        Recovering means signing in again with a verification code, so this is worth
        acting on rather than waiting to notice missing readings.
        """
        self._async_fire(
            EVENT_AUTH_FAILED,
            {
                "entry_id": self.config_entry.entry_id,
                "account_id": self.account_id,
                "meter_serial": self.meter_serial,
                "address": self.address,
                "detected_by": detected_by,
                "session_age": str(self._session_age()),
                "last_contact": (self._last_contact.isoformat() if self._last_contact else None),
            },
        )

    @callback
    def _async_fire_new_readings(self, added: list[UsageReading]) -> None:
        """Announce newly recorded hours so automations can act on them."""
        self._async_fire(
            EVENT_NEW_READINGS,
            {
                "entry_id": self.config_entry.entry_id,
                "account_id": self.account_id,
                "meter_serial": self.meter_serial,
                "address": self.address,
                "statistic_id": self.statistic_id,
                "count": len(added),
                "litres": round(sum(reading.litres for reading in added), 3),
                "first_hour": added[0].start.isoformat(),
                "last_hour": added[-1].start.isoformat(),
            },
        )

    @callback
    def _async_fire_day_complete(self, data: YvwData) -> None:
        """Announce a day whose hours are all in, and the shape of its use.

        The derived figures are carried alongside the hours because they are
        facts about the day rather than a judgement on it, and because working
        a minimum and its count out in a template is a great deal of ceremony
        for something already in hand. What counts as too many hours at the
        same figure is left to whoever is reading: a household that empties a
        rainwater tank overnight is not leaking, and this cannot know that.
        """
        hours = data.last_full_day_hours
        baseline = min(hours)
        under = self.quiet_under_litres
        tolerance = max(baseline * STEADY_TOLERANCE, STEADY_TOLERANCE_FLOOR)
        self._async_fire(
            EVENT_DAY_COMPLETE,
            {
                "entry_id": self.config_entry.entry_id,
                "account_id": self.account_id,
                "meter_serial": self.meter_serial,
                "address": self.address,
                "statistic_id": self.statistic_id,
                "day": data.last_full_day.isoformat() if data.last_full_day else None,
                "hours": list(hours),
                "litres": round(sum(hours), 3),
                # How often the meter saw nothing at all. A household that
                # sleeps leaves several of these; a leak leaves none.
                "zero_hours": sum(1 for litres in hours if litres == 0),
                # The quietest hour of the day, and how much of the day was
                # spent at exactly it. Water that never stops tends to stop at
                # the same figure hour after hour, which is the shape worth
                # noticing rather than the figure itself.
                "baseline_litres": baseline,
                "baseline_hours": sum(1 for litres in hours if litres == baseline),
                # The same three questions asked less literally, which is what
                # issue 5 was about. `zero_hours` and `baseline_hours` are kept
                # exactly as they were: the automation in the readme has been
                # reading them since 1.1.0 and changing what they mean would
                # alter what people's own automations do without telling them.
                #
                # How often the water was effectively off, rather than reading
                # a true nought.
                "quiet_hours": sum(1 for litres in hours if litres < under),
                "quiet_under_litres": under,
                # How much of the day sat at about the quietest figure. A leak
                # wanders with pressure and worsens as it goes, so hours either
                # side of the baseline are the same trickle and counting only
                # the identical ones undercounts it.
                "steady_hours": sum(1 for litres in hours if abs(litres - baseline) <= tolerance),
                "steady_within_litres": round(tolerance, 3),
                # And the figure a single day cannot give at all.
                "hours_since_quiet": data.hours_since_quiet,
            },
        )

    @property
    def portal_tz(self) -> tzinfo:
        """Return the timezone the portal reports its hours in.

        A day has to be cut where Yarra Valley Water cuts it, not where the
        server happens to be, or an hour lands in the wrong day and the counts
        drift by one against the portal's own figures.
        """
        return self._portal_tz

    @property
    def quiet_under_litres(self) -> float:
        """Return how little water in an hour still counts as the water being off."""
        return float(
            self.config_entry.options.get(CONF_QUIET_UNDER_LITRES, DEFAULT_QUIET_UNDER_LITRES)
        )

    @property
    def customer_type(self) -> CustomerType | None:
        """Return which rates price this address, or None to price nothing.

        None is the default and not a failure: the two residential tariffs are
        about a quarter apart, so an address whose owner has not said which one
        applies is better left unpriced than priced wrongly.
        """
        chosen = self.config_entry.options.get(CONF_CUSTOMER_TYPE, DEFAULT_CUSTOMER_TYPE)
        try:
            return CustomerType(chosen)
        except ValueError:
            return None

    async def _async_billing_periods(self) -> list[BillingPeriod]:
        """Return the meter reading periods, asking the portal only when needed.

        A period is a quarter long, so there is nothing to learn by asking every
        poll. The portal is asked when nothing is known yet, and again once the
        day it expected to read the meter has passed, which is when a new bill
        and a newly opened period become possible.
        """
        today = dt_util.now(self._portal_tz).date()
        stale = (
            not self._billing_periods
            or self._next_meter_read is None
            or today > self._next_meter_read
        )
        if stale:
            self._billing_periods = await self.api.async_get_billing_periods(self.account_id)
            site = await self.api.async_get_account(self.account_id)
            self._next_meter_read = site.next_meter_read
            _LOGGER.debug(
                "The portal has billed %s periods; the next read is due %s",
                len(self._billing_periods),
                self._next_meter_read,
            )
        return periods_including_open(self._billing_periods, self._next_meter_read)

    @property
    def cost_statistic_id(self) -> str:
        """Return the series the water's cost is recorded in."""
        return cost_statistic_id_for(self.statistic_id)

    async def _async_refresh_cost(
        self, readings: list[UsageReading], added: list[UsageReading]
    ) -> None:
        """Price the recorded hours, if this address has rates to price them by.

        Two things can make yesterday's figures wrong: new water, and a bill.
        New water is priced from the hour it arrived. A bill is the more
        interesting one — it states how long the period really was, which moves
        the step boundaries, so every hour in that period is priced again.
        """
        customer_type = self.customer_type
        if customer_type is None:
            return

        try:
            periods = await self._async_billing_periods()
        except YvwError as err:
            _LOGGER.debug("Could not read the billing periods: %s", err)
            return
        if not periods:
            return

        changed = [
            period
            for period in periods
            if period not in self._priced_periods
        ]
        self._priced_periods = periods

        starts: list[datetime] = []
        if changed:
            starts.append(
                datetime.combine(
                    min(period.start for period in changed) + timedelta(days=1),
                    time.min,
                    tzinfo=self._portal_tz,
                ).astimezone(UTC)
            )
        if added:
            starts.append(min(reading.start for reading in added).astimezone(UTC))
        if not starts:
            return

        priced = await async_refresh_cost(
            self.hass,
            cost_statistic_id=self.cost_statistic_id,
            consumption_statistic_id=self.statistic_id,
            address=self.address,
            currency=self.hass.config.currency,
            recompute_from=min(starts),
            in_hand=readings,
            periods=periods,
            customer_type=customer_type,
            portal_tz=self._portal_tz,
        )
        if priced:
            _LOGGER.debug("Priced %s hours of water for %s", priced, self.address)

    async def _async_hours_since_quiet(self, readings: list[UsageReading]) -> float | None:
        """Return how long it has been since an hour the water was off.

        Two sources, deliberately. The stored statistics reach back weeks and
        survive a restart, which a poll's own readings do not; the readings are
        the newest hours, which the statistics may not have caught up with yet,
        because recording them is queued and this runs the moment the poll
        finishes. Asking only the statistics raced that write and sometimes
        found nothing at all; asking only the readings cannot see past the
        poll's own window. Where both have an hour the reading wins, being what
        was just recorded from the portal.

        Measured to the end of the last hour on record, not to now: the portal
        publishes yesterday, so counting to the present would add however long
        it has been since the meter last reported and call that water running.
        """
        under = self.quiet_under_litres
        end = dt_util.utcnow()
        start = end - timedelta(days=QUIET_LOOKBACK_DAYS)

        hours: dict[datetime, float] = dict(
            await async_hourly_litres(self.hass, self.statistic_id, start, end)
        )
        hours.update(
            (reading.start.astimezone(UTC), reading.litres)
            for reading in readings
            if reading.start >= start
        )
        if not hours:
            return None

        ordered = sorted(hours.items())
        latest = ordered[-1][0]
        for moment, litres in reversed(ordered):
            if litres < under:
                # Both are hour starts, so an hour that was quiet and is also
                # the latest hour has had nothing follow it: the answer is
                # nought rather than minus one.
                return round((latest - moment).total_seconds() / 3600, 1)

        # Nothing quiet in the whole window. The window itself is the answer,
        # and it is a floor rather than a measurement: say so by returning it
        # rather than None, which would read as "not known yet".
        return float(QUIET_LOOKBACK_DAYS * 24)

    def _hours_in_day(self, day: date) -> int:
        """Return how many hours that day actually has where the meter is.

        Not always 24. The day daylight saving begins has 23 and the day it ends
        has 25, and a meter reporting hourly reports that many times. Treating
        every day as 24 would mean the short day never looked complete, so the
        morning would keep asking for an hour that does not exist, and the long
        day would never count as a full day either.

        The subtraction goes through UTC deliberately: two aware datetimes that
        share a timezone subtract by wall clock, which would always answer 24.
        """
        midnight = datetime.combine(day, time.min, tzinfo=self._portal_tz)
        next_midnight = datetime.combine(day + timedelta(days=1), time.min, tzinfo=self._portal_tz)
        return round(
            (next_midnight.astimezone(UTC) - midnight.astimezone(UTC)).total_seconds() / 3600
        )

    def _summarise(self, readings: list[UsageReading]) -> YvwData:
        if not readings:
            return YvwData()

        by_day: dict[date, list[UsageReading]] = {}
        for reading in readings:
            by_day.setdefault(reading.start.astimezone(self._portal_tz).date(), []).append(reading)

        # Only a day the meter reported in full is a meaningful daily total;
        # a partial day would read as a sudden drop in consumption.
        complete_days = [
            day for day, hours in by_day.items() if len(hours) >= self._hours_in_day(day)
        ]
        last_full_day = max(complete_days) if complete_days else None

        yesterday = (datetime.now(self._portal_tz) - timedelta(days=1)).date()
        # Rounded here rather than at the point of use: the portal's figures
        # arrive as floats, and two hours that metered the same trickle have
        # to compare equal for a steady baseline to be recognisable at all.
        full_day_hours = (
            tuple(
                round(hour.litres, 3)
                for hour in sorted(by_day[last_full_day], key=lambda hour: hour.start)
            )
            if last_full_day is not None
            else ()
        )
        under = self.quiet_under_litres
        return YvwData(
            latest=readings[-1],
            yesterday_complete=(len(by_day.get(yesterday, ())) >= self._hours_in_day(yesterday)),
            last_full_day=last_full_day,
            last_full_day_litres=(sum(full_day_hours) if last_full_day is not None else None),
            last_full_day_hours=full_day_hours,
            quiet_hours_last_full_day=(
                sum(1 for litres in full_day_hours if litres < under)
                if last_full_day is not None
                else None
            ),
        )
