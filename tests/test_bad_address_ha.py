# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Bad S7 items must not disarm unrelated timed stops in HA Core."""

import asyncio
from types import MappingProxyType
from unittest.mock import patch

import test_ha
from test_target_ha import TwoDrives


class ItemClient(test_ha.Client):
    """Reject one button address and, on demand, one direct PA read."""

    reject_pa = False

    def db_read(self, db, start, size):
        from snap7.error import S7ProtocolError

        if (db, start, size) == (885, 41, 1):
            raise S7ProtocolError("Read operation failed: Item not available (0x0a)")
        return super().db_read(db, start, size)

    def read_area(self, area, db, start, size):
        from snap7.error import S7ProtocolError

        if self.reject_pa and (start, size) == (3, 1):
            raise S7ProtocolError("Read operation failed: Invalid address (0x05)")
        return super().read_area(area, db, start, size)


async def exercise(hass, plc):
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import entity_registry as er

    from custom_components.simatic.const import FORCE_READ_ONLY

    checks = []

    def check(label, actual, expected):
        assert actual == expected, (label, actual, expected)
        checks.append(label)
        print("OK", label)

    entries = hass.config_entries
    registry = er.async_get(hass)
    flow = await entries.flow.async_init("simatic", context={"source": "user"})
    endpoint = {"host": "127.0.0.1", "rack": 0, "slot": 2}
    if not FORCE_READ_ONLY:
        endpoint["write_mode"] = "byte"
    result = await entries.flow.async_configure(flow["flow_id"], user_input=endpoint)
    await hass.async_block_till_done()
    entry = result["result"]
    key = entry.entry_id
    await entries.async_unload(key)

    def add(kind, name, **data):
        sub = ConfigSubentry(
            data=MappingProxyType(dict(data, name=name)),
            subentry_type=kind,
            title=name,
            unique_id=None,
        )
        entries.async_add_subentry(entry, sub)
        return sub.subentry_id

    def drive(name, bit, pa):
        def direction(offset):
            return {
                "db_number": 10,
                "start_offset": 0,
                "bit_offset": bit + offset,
                "sensor_start_offset": pa,
                "sensor_bit_offset": offset,
                "pulse_ms": 10,
            }

        return add(
            "cover",
            name,
            cover_source="direct",
            up=direction(0),
            down=direction(1),
            estimate_position=True,
            target_position_enabled=True,
            height_cm=170.0,
            travel_up_s=3.0,
            travel_down_s=3.0,
            delay_up_s=0.0,
        )

    good = drive("West", 1, 2)
    bad = drive("East", 3, 3)
    bell = add("button", "Bell", db_number=885, start_offset=41, bit_offset=6)
    await entries.async_setup(key)
    await hass.async_block_till_done()
    (client,) = plc.online
    connections = plc.connections.copy()

    def entity(uid):
        name = registry.async_get_entity_id(
            entry.subentries[uid].subentry_type, "simatic", uid
        )
        assert name and hass.states.get(name) is not None, uid
        return name

    def target(uid):
        return hass.states.get(entity(uid)).attributes.get("target_position")

    async def call(uid, action, **data):
        domain, service = action.split(".")
        await hass.services.async_call(
            domain, service, dict(data, entity_id=entity(uid)), blocking=True
        )

    async def rejects(uid, action, expected, **data):
        try:
            await call(uid, action, **data)
        except HomeAssistantError as err:
            check(f"{action} reports {expected}", err.translation_key, expected)
        else:
            raise AssertionError(f"Unexpected success of {action}")

    for uid in (good, bad):
        await call(uid, "simatic.set_estimated_position", position=0)

    if FORCE_READ_ONLY:
        await rejects(bell, "button.press", "read_only")
        client.reject_pa = True
        await rejects(
            bad, "simatic.set_estimated_position", "invalid_device", position=15
        )
        check(
            "Healthy blind remains usable",
            hass.states.get(entity(good)).state,
            "closed",
        )
        check("Observation makes no writes", plc.writes, [])
    else:
        await call(good, "cover.set_cover_position", position=65)
        await call(bad, "cover.set_cover_position", position=35)
        await rejects(bell, "button.press", "invalid_device")
        check(
            "Button has not affected either timer",
            (target(good), target(bad)),
            (65, 35),
        )
        check("Rejected control read causes no write", plc.writes, [2, 0, 8, 0])

        # A re-target reads its direction pair directly. In contrast the
        # periodic and fast scans each combine PA2 and PA3 into one request.
        client.reject_pa = True
        await rejects(bad, "cover.set_cover_position", "invalid_device", position=55)
        check(
            "Only the unreadable drive is unavailable",
            hass.states.get(entity(bad)).state,
            "unavailable",
        )
        check("Other goal remains armed", target(good), 65)
        client.reject_pa = False
        await call(good, "homeassistant.update_entity")
        check("Recovered drive has no stale goal", target(bad), None)
        async with asyncio.timeout(5):
            while plc.pa[2] or target(good) is not None:
                await asyncio.sleep(0.02)
        check("Exactly one stop, on the healthy drive", plc.writes, [2, 0, 8, 0, 2, 0])
        check("No blind retry after recovery", list(plc.pa[2:4]), [0, 1])

    check(
        "No disconnect or reconnect",
        (plc.online, plc.connections),
        ({client}, connections),
    )
    await entries.async_unload(key)
    check("Session closed", len(plc.online), 0)
    print(f"PASS {len(checks)} HA address checks")


if __name__ == "__main__":
    with (
        patch.object(test_ha, "Controller", TwoDrives),
        patch.object(test_ha, "Client", ItemClient),
        patch.object(test_ha, "exercise", exercise),
    ):
        asyncio.run(test_ha.main())
