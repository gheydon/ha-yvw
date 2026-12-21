"""The stores shared between config entries.

Each of these keeps a dictionary keyed by config entry and writes the whole
dictionary to one file. That is fine for any number of entries and wrong for
any number of *instances*: an instance only knows what was in the file when it
loaded plus what it has been told since, and saving writes exactly that over
everything. Two entries each with their own instance therefore take turns
discarding each other's work, and whichever saved last is all that survives a
restart. A removed entry can come back the same way, token included, written
out again by an instance that still remembers it.

Keying the files by entry would also solve it, but it would mean migrating
everyone's existing storage to a new layout to fix a bug in the reading of it.
Sharing one instance per file fixes it where it is, and the files stay as they
are.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .context_store import ContextStore
from .probe import ProbeStore
from .schedule_store import ScheduleStore

DATA_STORES = "stores"


@dataclass(slots=True)
class SharedStores:
    """The one instance of each store, for every entry to use."""

    contexts: ContextStore
    probe: ProbeStore
    schedule: ScheduleStore


async def async_load_stores(hass: HomeAssistant) -> SharedStores:
    """Return the shared stores, loading them the first time.

    Built from ``async_setup``, which Home Assistant runs once and before any
    entry, so by the time entries are being set up there is nothing left to
    decide and no two of them can race to create these.
    """
    data = hass.data.setdefault(DOMAIN, {})
    stores: SharedStores | None = data.get(DATA_STORES)
    if stores is None:
        stores = SharedStores(ContextStore(hass), ProbeStore(hass), ScheduleStore(hass))
        await asyncio.gather(
            stores.contexts.async_load(),
            stores.probe.async_load(),
            stores.schedule.async_load(),
        )
        data[DATA_STORES] = stores
    return stores
