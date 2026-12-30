# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Check native room and floor targets on a simulated house via tests/run.sh."""

import asyncio
from types import MappingProxyType
from unittest.mock import patch

import test_ha


class RoomClient(test_ha.Client):
    """Three lights, an unassigned spare and two independent direct covers."""

    def db_write(self, db, start, data):
        self._check()
        assert (db, start, len(data)) == (10, 0, 1)
        old = self.plc.db[0]
        self.plc.db[0] = data[0]
        falling = old & ~data[0]
        if falling:
            self.plc.writes.append(falling)
            self.plc.db[1] ^= falling & 15
            self.plc.pa[2] ^= falling & 240
        return 0


async def exercise(hass, plc):
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import floor_registry as fr

    from custom_components.simatic.const import FORCE_READ_ONLY

    entries = hass.config_entries
    floors = fr.async_get(hass)
    areas = ar.async_get(hass)
    devices = dr.async_get(hass)
    registry = er.async_get(hass)
    upper = floors.async_create("Upper")
    lower = floors.async_create("Lower")
    study = areas.async_create("Study", floor_id=upper.floor_id)
    hall = areas.async_create("Hall", floor_id=upper.floor_id)
    kitchen = areas.async_create("Kitchen", floor_id=lower.floor_id)
    flow = await entries.flow.async_init("simatic", context={"source": "user"})
    data = {"host": "127.0.0.1", "rack": 0, "slot": 2}
    if not FORCE_READ_ONLY:
        data["write_mode"] = "byte"
    result = await entries.flow.async_configure(flow["flow_id"], user_input=data)
    await hass.async_block_till_done()
    entry = result["result"]
    await entries.async_unload(entry.entry_id)
    pending = []
    checks = []

    def check(title, actual, expected):
        assert actual == expected, (title, actual, expected)
        checks.append(title)
        print("OK", title)

    def add(kind, name, area, **config):
        sub = ConfigSubentry(
            subentry_type=kind,
            title=name,
            unique_id=None,
            data=MappingProxyType(dict(config, name=name)),
        )
        entries.async_add_subentry(entry, sub)
        pending.append((kind, sub.subentry_id, area))

    def channel(bit, byte):
        return {
            "db_number": 10,
            "start_offset": 0,
            "bit_offset": bit,
            "pulse_ms": 10,
            "sensor_start_offset": byte,
            "sensor_bit_offset": bit,
        }

    for bit, area in enumerate([study, hall, kitchen, None]):
        add(
            "light",
            f"Lamp {bit}",
            area,
            **channel(bit, 1),
            sensor_db_number=10,
            mode="pulse" if area is None else "toggle",
        )
    for bit, area in [(4, study), (6, kitchen)]:
        add(
            "cover",
            f"Blind {bit}",
            area,
            cover_source="direct",
            up=channel(bit, 2),
            down=channel(bit + 1, 2),
            estimate_position=False,
        )

    plc.db[1] = 15
    await entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for kind, uid, area in pending:
        entity_id = registry.async_get_entity_id(kind, "simatic", uid)
        assert entity_id and hass.states.get(entity_id).state != "unavailable"
        if area is not None:
            devices.async_update_device(
                registry.async_get(entity_id).device_id, area_id=area.id
            )
    await hass.async_block_till_done()
    check("Assigning four lights and two covers never writes", plc.writes, [])
    if not FORCE_READ_ONLY:

        async def run(action, **target):
            domain, service = action.split(".")
            await hass.services.async_call(domain, service, target, blocking=True)

        await run("light.turn_off", floor_id=upper.floor_id)
        check(
            "Upper floor selects both rooms, excludes lower and spare",
            (sorted(plc.writes), plc.db[1]),
            ([1, 2], 12),
        )
        await run("light.turn_off", floor_id=upper.floor_id)
        check("Repeated floor OFF creates no impulses", len(plc.writes), 2)
        await run("light.turn_on", area_id=study.id)
        check(
            "Room command reaches a single light", (plc.writes[-1], plc.db[1]), (1, 13)
        )
        await run("cover.close_cover", floor_id=upper.floor_id)
        check("Only upper blind starts", plc.pa[2], 32)
        await run("cover.stop_cover", area_id=study.id)
        check(
            "Room stop reaches only its active direction",
            (plc.pa[2], plc.writes[3:]),
            (0, [32, 32]),
        )
        await run("cover.open_cover", floor_id=lower.floor_id)
        await run("cover.stop_cover", floor_id=lower.floor_id)
        check(
            "Lower floor open and stop exclude upper blind",
            (plc.pa[2], plc.writes[5:]),
            (0, [64, 64]),
        )
    await entries.async_unload(entry.entry_id)
    check("Session closed", len(plc.online), 0)
    print(f"PASS {len(checks)} HA area checks")


if __name__ == "__main__":
    with (
        patch.object(test_ha, "Client", RoomClient),
        patch.object(test_ha, "exercise", exercise),
    ):
        asyncio.run(test_ha.main())
