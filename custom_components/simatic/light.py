# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""On/off lights with one or two pulse inputs, a maintained bit or a raw pulse."""

from homeassistant.components.light import ColorMode, LightEntity

from .entity import SimaticOutput, add_channels

PARALLEL_UPDATES = 0


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    add_channels(entry, async_add_entities, "light", SimaticLight)


class SimaticLight(SimaticOutput, LightEntity):
    """A light with a stable subentry ID."""

    _attr_supported_color_modes = frozenset({ColorMode.ONOFF})
    _attr_color_mode = ColorMode.ONOFF
