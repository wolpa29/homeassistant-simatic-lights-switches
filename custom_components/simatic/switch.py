# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Switches, including the original momentary blind controls."""

from homeassistant.components.switch import SwitchEntity

from .entity import SimaticOutput, add_channels

PARALLEL_UPDATES = 0


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    add_channels(entry, async_add_entities, "switch", SimaticSwitch)


class SimaticSwitch(SimaticOutput, SwitchEntity):
    """A configurable output. Existing switches remain press-on-both-actions."""
