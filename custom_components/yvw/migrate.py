"""Moving an entry from being named for its meter to being named for its account.

Everything the integration creates used to be keyed on the meter serial: the
entities' unique ids, the device, and the external statistic the Water
dashboard reads. That was fine until a meter was replaced. Yarra Valley Water
swaps them, the account is then given a different serial, and anything derived
from the old one is suddenly derived from something that no longer exists — so
the next restart would build a second device with a fresh set of entities and
start the statistics again from zero, orphaning every card, automation and
dashboard that referred to the originals.

The account id does not change, so that is what it all hangs off now. Installs
made before this have to be moved across once, which is what this does.

The registries are re-keyed in place, so the entity ids, names and
customisations survive. The statistics are the exception: Home Assistant will
only rename a series it records itself, and moving an external one means
copying every hour across and deleting the original. A water history that has
been accruing since the meter went in is not worth risking to tidy up a name
nobody looks at, so the entry keeps the series it has and simply writes down
which one that is — which is also what stops it drifting again at the next
meter swap.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import CONF_ACCOUNT_ID, CONF_METER_SERIAL, CONF_STATISTIC_ID, DOMAIN
from .statistics import statistic_id_for

_LOGGER = logging.getLogger(__name__)


async def async_rekey_on_account(hass: HomeAssistant, entry: Any) -> None:
    """Move an entry's entities and device onto the account id.

    The statistics series stays where it is and is written into the entry, for
    the reason given at the top of this module.

    Written to be safe to abandon part way: each step checks what is there
    before changing it, and anything already moved is left alone. A step that
    cannot be taken is logged and skipped rather than raised, because failing
    the migration would leave the entry unloadable — worse than an install that
    keeps the identity it has.
    """
    account_id = entry.data.get(CONF_ACCOUNT_ID)
    meter_serial = entry.data.get(CONF_METER_SERIAL)
    if not account_id or not meter_serial or account_id == meter_serial:
        return

    _async_rekey_entities(hass, entry.entry_id, meter_serial, account_id)
    _async_rekey_device(hass, meter_serial, account_id)
    _async_pin_statistic_id(hass, entry, meter_serial)


def _async_rekey_entities(
    hass: HomeAssistant, entry_id: str, meter_serial: str, account_id: str
) -> None:
    """Rename the unique ids that were built from the meter serial.

    Only the prefix moves. The suffix is the entity's own key, so the entity id
    the user sees, its name, and anything customised about it all stay as they
    are: Home Assistant matches a registry entry by unique id, and renaming one
    in place is how an entity keeps its identity rather than being replaced by
    a new one.
    """
    registry = er.async_get(hass)
    prefix = f"{meter_serial}_"

    for entity in list(registry.entities.get_entries_for_config_entry_id(entry_id)):
        if not entity.unique_id.startswith(prefix):
            continue
        new_unique_id = f"{account_id}_{entity.unique_id.removeprefix(prefix)}"
        taken = registry.async_get_entity_id(entity.domain, DOMAIN, new_unique_id)
        if taken is not None:
            # Something already holds the name being moved to, so moving would
            # fail. Left where it is: a working entity under the old id beats
            # an entry that will not load.
            _LOGGER.warning(
                "Not renaming %s to %s: %s already uses it",
                entity.unique_id,
                new_unique_id,
                taken,
            )
            continue
        _LOGGER.debug(
            "Renaming %s from %s to %s", entity.entity_id, entity.unique_id, new_unique_id
        )
        registry.async_update_entity(entity.entity_id, new_unique_id=new_unique_id)


def _async_rekey_device(hass: HomeAssistant, meter_serial: str, account_id: str) -> None:
    """Point the device at the account instead of the meter."""
    registry = dr.async_get(hass)
    device = registry.async_get_device(identifiers={(DOMAIN, meter_serial)})
    if device is None:
        return
    if registry.async_get_device(identifiers={(DOMAIN, account_id)}) is not None:
        # Two devices cannot share an identifier, and merging them is not
        # something to attempt unasked.
        _LOGGER.warning("Not re-keying the device: one already exists for account %s", account_id)
        return
    _LOGGER.debug("Re-keying device %s onto account %s", device.id, account_id)
    registry.async_update_device(device.id, new_identifiers={(DOMAIN, account_id)})


def _async_pin_statistic_id(hass: HomeAssistant, entry: Any, meter_serial: str) -> None:
    """Write down the statistics series this entry has been recording to.

    Derived from the serial up to now, which is exactly the problem: a meter
    swap would change it and the Water dashboard would be left pointing at a
    series that stopped. Recorded here, it stays put whatever happens to the
    hardware.
    """
    if entry.data.get(CONF_STATISTIC_ID):
        return
    statistic_id = statistic_id_for(meter_serial)
    _LOGGER.debug(
        "Keeping the statistics series %s for account %s",
        statistic_id,
        entry.data.get(CONF_ACCOUNT_ID),
    )
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_STATISTIC_ID: statistic_id}
    )
