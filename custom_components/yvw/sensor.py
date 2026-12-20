"""Sensors summarising the most recent Yarra Valley Water readings.

These are for display only. Historical consumption reaches the Water dashboard
through the external statistics written by ``statistics.py``; pointing the
dashboard at these entities as well would count the same water twice.
"""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfTime, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import QUIET_LOOKBACK_DAYS
from .coordinator import YvwConfigEntry, YvwCoordinator
from .entity import YvwEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: YvwConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Yarra Valley Water sensors."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            LatestHourlyUsageSensor(coordinator),
            LastFullDayUsageSensor(coordinator),
            LastReadingSensor(coordinator),
            SessionStatusSensor(coordinator),
            CatchupStartSensor(coordinator),
            HoursSinceQuietSensor(coordinator),
            QuietHoursSensor(coordinator),
        ]
    )


class LatestHourlyUsageSensor(YvwEntity, SensorEntity):
    """Consumption during the most recent hour the meter reported."""

    _attr_native_unit_of_measurement = UnitOfVolume.LITERS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: YvwCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "latest_hourly_usage")

    @property
    def native_value(self) -> float | None:
        """Return the litres used in that hour."""
        latest = self.coordinator.data.latest
        return latest.litres if latest else None

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """Return which hour the reading covers."""
        latest = self.coordinator.data.latest
        if latest is None:
            return None
        return {
            "hour_starting": latest.start.isoformat(),
            "hour_ending": latest.end.isoformat(),
        }


class LastFullDayUsageSensor(YvwEntity, SensorEntity):
    """Consumption across the most recent day the meter reported in full."""

    _attr_native_unit_of_measurement = UnitOfVolume.LITERS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: YvwCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "last_full_day_usage")

    @property
    def native_value(self) -> float | None:
        """Return the litres used that day."""
        return self.coordinator.data.last_full_day_litres

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """Return which day the total covers."""
        day = self.coordinator.data.last_full_day
        if day is None:
            return None
        return {"date": day.isoformat()}


class HoursSinceQuietSensor(YvwEntity, SensorEntity):
    """How long it has been since an hour the water was off.

    The one figure here that reaches across days, and the useful one for
    noticing a leak early. A day that started with a leak at 9am still had its
    quiet morning, so counting quiet hours within the day says nothing until
    the day after; counting from the last quiet hour notices it that evening,
    and keeps climbing if it has now been three days.

    Being an entity rather than only an event, its own history accumulates in
    the recorder, so it can be charted and compared without any of this having
    to be worked out in a template.
    """

    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: YvwCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "hours_since_quiet")

    @property
    def native_value(self) -> float | None:
        """Return the hours since the water was last off."""
        return self.coordinator.data.hours_since_quiet

    @property
    def extra_state_attributes(self) -> dict[str, float | int | bool] | None:
        """Return what the figure was measured against.

        The threshold travels with the reading because the reading cannot be
        judged without it, and because changing the option changes the history
        from that point on: a chart with a step in it is otherwise a mystery.
        """
        hours = self.coordinator.data.hours_since_quiet
        if hours is None:
            return None
        return {
            "quiet_under_litres": self.coordinator.quiet_under_litres,
            "lookback_days": QUIET_LOOKBACK_DAYS,
            # True once nothing quiet remains in the window, where the figure
            # stops being a measurement and becomes the window's own length.
            "at_lookback_limit": hours >= QUIET_LOOKBACK_DAYS * 24,
        }


class QuietHoursSensor(YvwEntity, SensorEntity):
    """How many hours of the last full day the water was off.

    Separate from the figure above because it answers a different question:
    not how long since the water stopped, but how much of a day it spends
    stopped. That is the one worth watching to pick a threshold, which is why
    issue 5 asked for it as history rather than only as an event.
    """

    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: YvwCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "quiet_hours")

    @property
    def native_value(self) -> int | None:
        """Return the number of quiet hours in that day."""
        return self.coordinator.data.quiet_hours_last_full_day

    @property
    def extra_state_attributes(self) -> dict[str, str | float] | None:
        """Return which day it covers and the threshold it used."""
        data = self.coordinator.data
        if data.last_full_day is None:
            return None
        return {
            "date": data.last_full_day.isoformat(),
            "quiet_under_litres": self.coordinator.quiet_under_litres,
        }


class LastReadingSensor(YvwEntity, SensorEntity):
    """When the meter last reported."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: YvwCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "last_reading")

    @property
    def native_value(self) -> datetime | None:
        """Return when the meter last reported.

        That is the end of the hour it covers, not the start: the reading for
        the 23:00 hour is taken at midnight.
        """
        latest = self.coordinator.data.latest
        if latest is None:
            return None
        return latest.end


class SessionStatusSensor(YvwEntity, SensorEntity):
    """Whether the portal session is usable, and the story around it.

    Whether the sign-in still works — when it was established, how old it is,
    and when it lapsed if it has. Losing a session needs a person and a verification
    code, so it is worth being able to see at a glance rather than inferring it
    from readings that stopped.
    """

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["active", "expired"]

    def __init__(self, coordinator: YvwCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "session_status")

    @property
    def available(self) -> bool:
        """Always report, even when the last poll failed.

        A failed poll takes every other entity unavailable with it, which is
        right: their readings are stale. This one is the opposite. It answers the
        question a failed poll raises — is the session gone, or was that just the
        portal? — from state held here rather than from anything the poll
        returned, so going unavailable hides the one thing worth knowing.
        """
        return True

    @property
    def native_value(self) -> str:
        """Return whether the session still works."""
        return "active" if self.coordinator.session_active else "expired"

    @property
    def extra_state_attributes(self) -> dict[str, str | float | None]:
        """Return how long it has been this way, and the story around it."""
        coordinator = self.coordinator
        signed_in = coordinator.signed_in_at
        age = dt_util.utcnow() - signed_in if signed_in else None
        # Measured from the sign-in rather than from startup, so a restart does
        # not appear to be the session having only just begun. Rounded to whole
        # hours on purpose: counting in minutes would write a new history row
        # every time the entity is refreshed, for a number nobody reads that
        # precisely.
        in_state = dt_util.utcnow() - coordinator.status_since
        return {
            "since": coordinator.status_since.isoformat(),
            "hours_in_state": int(in_state.total_seconds() // 3600),
            "signed_in_at": signed_in.isoformat() if signed_in else None,
            "session_age": str(age).split(".")[0] if age else None,
            "expired_at": (coordinator.expired_at.isoformat() if coordinator.expired_at else None),
            "last_contact": (
                coordinator.last_contact.isoformat() if coordinator.last_contact else None
            ),
            "last_keepalive": (
                coordinator.last_keepalive.isoformat() if coordinator.last_keepalive else None
            ),
            "keepalive_interval": str(coordinator.keepalive_interval),
            "next_poll": str(coordinator.update_interval),
        }


class CatchupStartSensor(YvwEntity, SensorEntity):
    """The time each morning's look for yesterday's readings begins.

    Normally this is learned rather than configured, and it moves on its own as
    the meter's publishing time drifts. That makes it worth seeing without
    opening the options dialog: readings arriving late, or a morning of wasted
    attempts, are both answered by where this got to.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: YvwCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "catchup_start")

    @property
    def available(self) -> bool:
        """Always report: this is the schedule, not anything a poll returned."""
        return True

    @property
    def native_value(self) -> float:
        """Return the time the look begins, in hours after midnight.

        A number rather than a clock face, because the point of this sensor is
        the trend: it moves half an hour at a time and what matters is which way
        and how far it has got. A graph of "02:30" cannot show that, so the
        clock reading lives in an attribute instead.
        """
        return round(self.coordinator.catchup_from_minutes / 60, 4)

    @property
    def extra_state_attributes(self) -> dict[str, str | int | bool | None]:
        """Return where that time came from, and when it last moved."""
        learned = self.coordinator.learned_start
        return {
            "clock": self.coordinator.looking_from,
            "learned": learned is not None,
            "learning": self.coordinator.learning_start,
            "last_moved_on": learned.learned_on if learned else None,
            "configured_from_hour": self.coordinator.catchup_from_hour,
            "hours_to_look": self.coordinator.catchup_hours,
            "next_window": self.coordinator.next_window.isoformat(),
        }
