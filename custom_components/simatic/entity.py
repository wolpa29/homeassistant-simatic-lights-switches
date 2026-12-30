# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Shared state handling for PLC Control for S7 entities."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .hub import SimaticHub


class SimaticEntity(CoordinatorEntity):
    """Retain the existing unique ID when users rename or readdress a channel."""

    def __init__(self, hub: SimaticHub, subentry: ConfigSubentry) -> None:
        super().__init__(hub.coordinator)
        self.hub = hub
        self.subentry_id = self._attr_unique_id = subentry.subentry_id
        self._attr_name = subentry.data.get("name") or subentry.title
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self.subentry_id)},
            name=self._attr_name,
        )

    @property
    def available(self) -> bool:
        return (
            super().available
            and not self.hub.closing
            and self.subentry_id not in self.hub.invalid
        )

    async def async_update(self) -> None:
        """Explicit HA updates may be status checks immediately following a pulse."""
        if self.enabled:
            await self.hub.async_refresh()


class SimaticOutput(SimaticEntity):
    """Use the same command handling for a light or a switch."""

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        channel = self.hub.channels[self.subentry_id]
        return channel.feedback is None or self.is_on is not None

    @property
    def is_on(self) -> bool | None:
        return self.hub.status(self.subentry_id)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.hub.async_command(self.subentry_id, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.hub.async_command(self.subentry_id, False)

    async def async_toggle(self, **kwargs: Any) -> None:
        """Resolve the target from the live bit, not the last HA poll."""
        await self.hub.async_command(self.subentry_id, None)


def add_channels(
    entry: ConfigEntry[SimaticHub],
    add: AddConfigEntryEntitiesCallback,
    kind: str,
    cls: type[SimaticEntity],
) -> None:
    for sub in entry.subentries.values():
        if sub.subentry_type == kind:
            add([cls(entry.runtime_data, sub)], config_subentry_id=sub.subentry_id)
