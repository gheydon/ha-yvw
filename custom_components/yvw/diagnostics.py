"""Diagnostics for the Yarra Valley Water integration.

The portal is undocumented, so working out why something misbehaves — a session
that lapses sooner than expected, or a login covering several properties —
means looking at what the portal actually returned. This gathers that in one
download.

Credentials and personal details are redacted: diagnostics get attached to bug
reports. What survives is the shape of the responses and the timing of the
session, which is what the questions are actually about.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .api import account_ids_in
from .const import (
    CONF_ACCOUNT_ID,
    CONF_ADDRESS,
    CONF_COOKIES,
    CONF_METER_SERIAL,
    CONF_SID,
    CONF_STATISTIC_ID,
)
from .coordinator import YvwConfigEntry
from .exceptions import YvwError

_LOGGER = logging.getLogger(__name__)

TO_REDACT = {
    CONF_COOKIES,
    CONF_SID,
    CONF_ACCOUNT_ID,
    CONF_ADDRESS,
    CONF_METER_SERIAL,
    # Built from the meter serial on an entry old enough to have one, so
    # publishing it would publish the serial the rest of this list hides.
    CONF_STATISTIC_ID,
    "accountId",
    "accountNumber",
    "address",
    "addressline1",
    "billDeliveryEmailAddress",
    "customers",
    "meterBadgeNumber",
    "meterNumber",
    "meterSerialNumber",
    "postcode",
    "premiseId",
    "propertyNumber",
    "serviceLocationId",
    "servicePointId",
    "servicePointInformation",
    "suburb",
}

# The token is a CSRF credential; only its non-secret claims are useful here.
SAFE_TOKEN_CLAIMS = ("typ", "alg", "iat", "exp")


def _token_claims(token: str) -> dict[str, Any]:
    """Decode a token's header, keeping only the claims that are not secrets."""
    segment = token.split(".")[0]
    segment += "=" * (-len(segment) % 4)
    try:
        header = json.loads(base64.urlsafe_b64decode(segment))
    except (ValueError, binascii.Error):
        return {"decoded": False}
    claims: dict[str, Any] = {name: header[name] for name in SAFE_TOKEN_CLAIMS if name in header}
    claims["decoded"] = True
    # exp of 0 means the token itself never expires; the session governs it.
    claims["expires"] = bool(header.get("exp"))
    return claims


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: YvwConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    aura = coordinator.api.client.aura

    diagnostics: dict[str, Any] = {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "session": {
            "age": str(coordinator.session_age),
            "last_contact": (
                coordinator.last_contact.isoformat() if coordinator.last_contact else None
            ),
            "now": dt_util.utcnow().isoformat(),
            "keepalive_interval": str(coordinator.keepalive_interval),
            "update_interval": str(coordinator.update_interval),
            "keepalive_running": coordinator.keepalive_running,
            "calibrating": coordinator.calibrating,
            "timeout_measurement": coordinator.probe_state.summary,
        },
        "aura": {
            "context_loaded": aura is not None,
            "fwuid": aura.context.get("fwuid") if aura else None,
            "app": aura.context.get("app") if aura else None,
            "token": _token_claims(aura.token) if aura else None,
        },
        "schedule": {
            "looking_from": coordinator.looking_from,
            "learned": coordinator.learned_start is not None,
            "learning": coordinator.learning_start,
            "last_moved_on": coordinator.learned_start.learned_on
            if coordinator.learned_start
            else None,
            "configured_from_hour": coordinator.catchup_from_hour,
            "hours_to_look": coordinator.catchup_hours,
        },
        "readings": {
            "latest_hour": (
                coordinator.data.latest.start.isoformat()
                if coordinator.data and coordinator.data.latest
                else None
            ),
            "last_full_day": (
                coordinator.data.last_full_day.isoformat()
                if coordinator.data and coordinator.data.last_full_day
                else None
            ),
        },
    }

    # The cached session payload is where a login's other properties would be
    # listed. Nobody involved here has a multi-property login to test against,
    # so this reports the payload's shape in enough detail to work out how to
    # read it, while keeping the numbers themselves out of the file.
    try:
        diagnostics["cache_payload"] = _describe_cache(await coordinator.api.async_raw_cache())
    except YvwError as err:
        diagnostics["cache_payload"] = {"error": str(err)}

    try:
        diagnostics["account"] = async_redact_data(
            await coordinator.api.async_raw_account(coordinator.account_id), TO_REDACT
        )
    except YvwError as err:
        diagnostics["account"] = {"error": str(err)}

    diagnostics["session"]["portal_clock"] = await coordinator.api.async_probe_session_time()

    return diagnostics


def _describe_cache(value: Any) -> dict[str, Any]:
    """Describe the cached session payload without leaking its contents."""
    described: dict[str, Any] = {
        "type": type(value).__name__,
        "accounts_discovered": len(account_ids_in(value)),
    }

    if isinstance(value, str):
        described["length"] = len(value)
        described["is_bare_account_id"] = value.strip().isdigit()
        try:
            value = json.loads(value)
        except ValueError:
            # An opaque blob could contain anything, so report only that it did
            # not parse. If discovery ever fails here, this is the line to chase.
            described["parses_as_json"] = False
            return described
        described["parses_as_json"] = True

    if isinstance(value, dict | list):
        described["structure"] = _shape(value)

    return described


def _shape(value: Any, depth: int = 0) -> Any:
    """Describe a value's structure without any of its contents.

    Redaction was the wrong tool here. It works from a list of keys known to
    matter, which is a denylist: the portal's payload is not ours, nobody has
    catalogued it, and anything sensitive filed under a key that is not on the
    list passes straight through into a file people attach to public issues.
    Keys and types answer every question this section exists to answer, and
    cannot carry a credential whatever the portal decides to put in there.
    """
    if depth > 6:
        # Deep enough to describe anything worth describing, and a guard
        # against a payload that refers to itself.
        return "..."
    if isinstance(value, dict):
        return {str(key): _shape(item, depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        # One sample describes a homogeneous list, which these are; the length
        # is the part that varies and is reported separately.
        return [_shape(value[0], depth + 1), f"... {len(value)} items"] if value else []
    return type(value).__name__
