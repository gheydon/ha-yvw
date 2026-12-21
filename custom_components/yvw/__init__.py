"""The Yarra Valley Water integration."""

from __future__ import annotations

import logging

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .api import YvwApi
from .aura import YvwAuraClient
from .const import (
    CONF_ACCOUNT_ID,
    CONF_ADDRESS,
    CONF_COOKIES,
    CONF_METER_SERIAL,
    CONF_SID,
    CONF_SIGNED_IN_AT,
    PORTAL_TIMEZONE,
)
from .coordinator import YvwConfigEntry, YvwCoordinator
from .migrate import async_rekey_on_account
from .services import async_setup_services
from .statistics import statistic_id_in
from .stores import async_load_stores

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's actions.

    They belong to the integration rather than to any one meter, and they have
    to exist whether or not an entry has finished loading: an action that only
    appears once a session is live is missing exactly when someone is trying to
    work out why it is not.
    """
    async_setup_services(hass)
    # Loaded here rather than per entry, because one instance of each is the
    # whole point: see stores.py. This runs once, before any entry, so nothing
    # can race to build them.
    await async_load_stores(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: YvwConfigEntry) -> bool:
    """Set up Yarra Valley Water from a config entry."""
    # A dedicated session keeps the portal's cookies out of the shared jar.
    session = async_create_clientsession(hass)
    stores = await async_load_stores(hass)
    contexts = stores.contexts

    async def _remember(aura) -> None:
        await contexts.async_save(entry.entry_id, aura)

    kept = contexts.get(entry.entry_id)
    # Which of these happens decides whether a restart needs the user, so it is
    # worth saying plainly rather than leaving it to be inferred from silence.
    _LOGGER.debug(
        "Starting %s",
        "from the context kept before the last shutdown"
        if kept
        else "with no kept context; a portal page will have to be loaded",
    )

    client = YvwAuraClient(
        session,
        entry.data[CONF_SID],
        entry.data.get(CONF_COOKIES),
        context=kept,
        on_context=_remember,
    )

    # Readings are timestamped in the portal's local time, not UTC.
    portal_tz = await dt_util.async_get_time_zone(PORTAL_TIMEZONE)
    if portal_tz is None:  # pragma: no cover - the tz database always has this
        raise RuntimeError(f"Unknown timezone {PORTAL_TIMEZONE}")

    probe = stores.probe
    schedule = stores.schedule

    coordinator = YvwCoordinator(
        hass,
        entry,
        YvwApi(client, portal_tz),
        account_id=entry.data[CONF_ACCOUNT_ID],
        meter_serial=entry.data[CONF_METER_SERIAL],
        address=entry.data[CONF_ADDRESS],
        portal_tz=portal_tz,
        probe=probe,
        schedule=schedule,
        signed_in_at=dt_util.parse_datetime(entry.data.get(CONF_SIGNED_IN_AT) or ""),
        statistic_id=statistic_id_in(entry.data),
    )

    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    entry.async_on_unload(coordinator.async_stop_keepalive)
    entry.async_on_unload(coordinator.async_stop_watchdog)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    coordinator.async_start_keepalive()
    coordinator.async_start_watchdog()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: YvwConfigEntry) -> bool:
    """Bring an older config entry up to date.

    Runs before setup, which is what makes it the right place to re-key the
    registries: the entities are rebuilt from the entry as soon as the platform
    loads, so anything renamed afterwards would already have been duplicated.
    """
    if entry.version > 2:
        # Written by a newer release and then downgraded. Home Assistant calls
        # this for a version it has never seen, and nothing here knows what
        # that version changed, so the entry is refused rather than guessed at.
        return False

    if entry.version < 2:
        await async_rekey_on_account(hass, entry)
        hass.config_entries.async_update_entry(entry, version=2)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: YvwConfigEntry) -> bool:
    """Unload a Yarra Valley Water config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_reload_entry(hass: HomeAssistant, entry: YvwConfigEntry) -> None:
    """Reload when the options change, so a new interval takes effect.

    Only the options. Home Assistant calls this for any change to the entry,
    and the entry's data changes while the integration is running: a meter
    being replaced is written back the moment it is noticed, from inside the
    poll that noticed it. Reloading for that would unload the coordinator in
    the middle of its own refresh and throw away the readings it had just gone
    and fetched.
    """
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is not None and dict(entry.options) == coordinator.loaded_options:
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: YvwConfigEntry) -> None:
    """Forget anything kept for an entry being removed.

    Through the shared stores, so that the entry is forgotten by the instances
    the remaining entries are using. Loading a second instance here, as this
    once did, dropped the entry from that copy and left every live one still
    holding it — and the next save from any of those wrote it back out, token
    and all, for an entry the user had deleted.
    """
    stores = await async_load_stores(hass)
    await stores.probe.async_forget(entry.entry_id)
    await stores.contexts.async_forget(entry.entry_id)
    await stores.schedule.async_forget(entry.entry_id)
