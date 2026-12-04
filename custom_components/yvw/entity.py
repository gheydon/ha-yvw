"""Shared entity base for the Yarra Valley Water integration."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import YvwCoordinator


class YvwEntity(CoordinatorEntity[YvwCoordinator]):
    """An entity backed by one water account."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: YvwCoordinator, key: str) -> None:
        """Initialise the entity.

        Identity hangs off the account rather than the meter. A meter is
        replaceable — Yarra Valley Water swaps them, and the account then has a
        different serial — and anything keyed on the serial would come back
        after a swap as a second device with a fresh set of entities, leaving
        every card and automation pointing at ids that no longer exist. The
        account id outlives the hardware, so it is what the entities are named
        for; the serial is still reported, as the property of the device it
        actually is.
        """
        super().__init__(coordinator)
        self._attr_translation_key = key
        self._attr_unique_id = f"{coordinator.account_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.account_id)},
            manufacturer="Yarra Valley Water",
            model="Digital water meter",
            name=coordinator.address,
            serial_number=coordinator.meter_serial,
            configuration_url="https://myaccount.yvw.com.au/myaccount/s/usage",
        )
