# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Stateless momentary actions with no invented on/off feedback."""

from homeassistant.components.button import ButtonEntity

from .entity import SimaticEntity, add_channels

PARALLEL_UPDATES = 0


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    add_channels(entry, async_add_entities, "button", SimaticButton)


class SimaticButton(SimaticEntity, ButtonEntity):
    """Always emit one pulse for one press."""

    async def async_press(self) -> None:
        await self.hub.async_command(self.subentry_id, True)
