# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""PLC Control for S7 configuration lifecycle."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import service
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .hub import SimaticHub
from .validation import endpoint, validate_connection

PLATFORMS = [Platform.LIGHT, Platform.SWITCH, Platform.BUTTON, Platform.COVER]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Expose a local reference adjustment. This action never moves a motor."""
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        "set_estimated_position",
        entity_domain=Platform.COVER,
        schema={
            vol.Required("position"): vol.All(
                vol.Any(int, float), vol.Range(min=0, max=100)
            )
        },
        func="async_set_estimated_position",
    )
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry[SimaticHub]
) -> bool:
    """Connect only after checking stored settings. Never actuate during setup."""
    try:
        validate_connection(entry.data)
    except ValueError as err:
        raise ConfigEntryError(f"Invalid S7 PLC configuration: {err}") from err

    # Keep the 0.0.3 lookup used by local scripts. Reserve the endpoint before
    # awaiting I/O so duplicate persisted entries cannot open competing clients.
    hubs = hass.data.setdefault(DOMAIN, {})
    if any(other.endpoint == endpoint(entry.data) for other in hubs.values()):
        raise ConfigEntryError("This S7 PLC endpoint is already configured")
    hub = SimaticHub(hass, entry)
    entry.runtime_data = hubs[entry.entry_id] = hub
    try:
        await hub.coordinator.async_config_entry_first_refresh()
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        hubs.pop(entry.entry_id, None)
        await hub.async_close()
        raise

    async def stop(_event: Event) -> None:
        await hub.async_close()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop))
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: ConfigEntry[SimaticHub]
) -> bool:
    """Finish in-flight writes before closing the socket."""
    hub = entry.runtime_data
    hub.closing = True
    try:
        unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    except BaseException:
        hub.closing = False
        raise
    if not unloaded:
        hub.closing = False
        return False
    await hub.async_close()
    hass.data[DOMAIN].pop(entry.entry_id, None)
    return True


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """A settings edit must not discard the only timer for a running blind."""
    hub = entry.runtime_data
    if hub is None or hub.closing or hub.reload_pending:
        return
    hub.reload_pending = True
    try:
        await hub.async_wait_for_targets()
        if not hub.closing and entry.runtime_data is hub:
            await hass.config_entries.async_reload(entry.entry_id)
    finally:
        hub.reload_pending = False
