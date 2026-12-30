# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""HA polling and manual motion on a synthetic PLC. Use tests/run.sh only."""

import asyncio
from types import MappingProxyType
from unittest.mock import patch

import test_ha


class Fixture(test_ha.Controller):
    """PA and two distinct data blocks deliberately share byte offsets."""

    def __init__(self):
        super().__init__()
        self.pa = bytearray(160)
        self.blocks = {db: bytearray(160) for db in (414, 415, 647)}
        self.pa[101] = 1 << 2
        self.pa[103] = 1 << 7
        self.blocks[414][101] = 1 << 6
        self.blocks[415][102] = 1 << 3


class TraceClient(test_ha.Client):
    """Record actual Snap7 read ranges separately for each connection."""

    def __init__(self, plc):
        super().__init__(plc)
        self.reads = []

    def read_area(self, area, db, start, size):
        self.reads.append((0, start, size))
        return super().read_area(area, db, start, size)

    def db_read(self, db, start, size):
        self._check()
        self.reads.append((db, start, size))
        return self.plc.blocks[db][start : start + size]

    def db_write(self, db, start, data):
        self._check()
        self.plc.writes.append((db, start, data[0]))
        assert (db, start, len(data)) == (647, 27, 1)
        falling = self.plc.blocks[db][start] & ~data[0]
        self.plc.blocks[db][start] = data[0]
        if falling == 1 << 4:
            self.plc.pa[102] ^= 1 << 5
        return 0


async def exercise(hass, plc):
    from homeassistant.components.cover import CoverEntityFeature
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
    endpoint = {"host": "127.0.0.2", "rack": 0, "slot": 2}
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

    def command(byte, bit):
        return {
            "db_number": 647,
            "start_offset": byte,
            "bit_offset": bit,
            "pulse_ms": 10,
        }

    def signal(byte, bit, db=None):
        data = {"sensor_start_offset": byte, "sensor_bit_offset": bit}
        if db is None:
            return dict(data, sensor_area="pa")
        return dict(data, sensor_area="db", sensor_db_number=db)

    lamp = add("light", "Studio", **command(17, 0), **signal(101, 2))
    nearby = add("switch", "Pump", **command(17, 1), **signal(103, 7))
    remote = add("switch", "Fan", **command(17, 2), **signal(139, 4))
    first = add("light", "Aisle", **command(17, 3), **signal(101, 6, 414))
    second = add("switch", "Valve", **command(17, 4), **signal(102, 3, 414))
    other = add("light", "Hall", **command(17, 5), **signal(102, 3, 415))
    unmonitored = add("light", "Pulse", **command(22, 6))
    button = add("button", "Bell", **command(25, 1))
    blind = add(
        "cover",
        "Skylight",
        cover_source="direct",
        up=dict(command(27, 4), sensor_start_offset=102, sensor_bit_offset=5),
        down=dict(command(27, 1), sensor_start_offset=102, sensor_bit_offset=2),
        estimate_position=True,
        target_position_enabled=True,
        height_cm=170.0,
        travel_up_s=3.0,
        travel_down_s=3.0,
        delay_up_s=0.0,
    )
    await entries.async_setup(key)
    await hass.async_block_till_done()

    def entity(uid):
        kind = entry.subentries[uid].subentry_type
        name = registry.async_get_entity_id(kind, "simatic", uid)
        assert name and hass.states.get(name) is not None, uid
        return name

    def state(uid):
        return hass.states.get(entity(uid)).state

    def attr(name):
        return hass.states.get(entity(blind)).attributes.get(name)

    async def call(action, **data):
        domain, service = action.split(".")
        await hass.services.async_call(
            domain, service, dict(data, entity_id=entity(blind)), blocking=True
        )

    async def scan(label, expected):
        # A forced HA update runs the normal grouped scan. Periodic scans may
        # also occur, but each complete pass must have exactly the same reads.
        (client,) = plc.online
        client.reads.clear()
        await call("homeassistant.update_entity")
        reads = list(client.reads)
        check(label, reads, expected * max(1, len(reads) // len(expected)))

    original = [(0, 101, 3), (0, 139, 1), (414, 101, 2), (415, 102, 1)]
    await scan("Merge adjacent PA and DB bytes without crossing holes or DBs", original)
    check(
        "PA bits decoded",
        [state(lamp), state(nearby), state(remote)],
        ["on", "on", "off"],
    )
    check(
        "Same offsets in two DBs",
        [state(first), state(second), state(other)],
        ["on", "off", "on"],
    )
    check(
        "No assumed status for a pulse or button",
        (state(unmonitored), state(button)),
        ("unknown", "unknown"),
    )
    check("No initial position", attr("current_position"), None)
    previous_id = entity(nearby)
    # Move the PA signal to the end of the contiguous DB414 range. Keeping
    # PA103 high proves the replacement reads its new source after HA reload.
    sub = entry.subentries[nearby]
    entries.async_update_subentry(
        entry, sub, data=dict(sub.data, **signal(103, 7, 414))
    )
    await hass.async_block_till_done()
    revised = [(0, 101, 2), (0, 139, 1), (414, 101, 3), (415, 102, 1)]
    await scan("Reconfigure shrinks PA range and expands DB range", revised)
    check(
        "Readdress keeps entity and drops stale bit",
        (entity(nearby), state(nearby)),
        (previous_id, "off"),
    )
    plc.blocks[414][103] = 1 << 7
    plc.blocks[415][102] = 0
    plc.pa[139] = 1 << 4
    await scan("Reads remain grouped after feedback changes", revised)
    check(
        "Updated DB and isolated PA states",
        [state(nearby), state(other), state(remote)],
        ["on", "off", "on"],
    )
    entries.async_remove_subentry(entry, remote)
    await hass.async_block_till_done()
    await scan("Removing a channel drops its PA range", [revised[0], *revised[2:]])
    check("Setup, status and configuration edits are passive", plc.writes, [])
    check(
        "Target capability obeys observation mode",
        bool(attr("supported_features") & CoverEntityFeature.SET_POSITION),
        not FORCE_READ_ONLY,
    )

    async def reject_target(origin, motion, same, opposite):
        before = list(plc.writes)
        for position in (same, opposite):
            try:
                await call("cover.set_cover_position", position=position)
            except HomeAssistantError as err:
                if not FORCE_READ_ONLY:
                    check(
                        f"{origin} rejects target {position}",
                        err.translation_key,
                        "manual_motion",
                    )
            else:
                raise AssertionError(f"Unexpected target during {origin}")
        # Wait beyond a potential ten-percent goal (0.3 s). A stale timer
        # would emit the same direction a second time and stop this drive.
        await asyncio.sleep(0.55)
        check(
            f"{origin} stays manual with no timer or pulse",
            (state(blind), attr("target_position"), plc.writes),
            (motion, None, before),
        )

    await call("simatic.set_estimated_position", position=70)
    plc.pa[102] = 1 << 2
    await call("homeassistant.update_entity")
    check("Wall motion on the configured PA bit", state(blind), "closing")
    await reject_target("Wall movement", "closing", same=60, opposite=80)
    plc.pa[102] = 0
    await call("homeassistant.update_entity")
    check("Wall movement updates the estimate", 0 < attr("current_position") < 70, True)
    check("Wall movement sends no commands", plc.writes, [])

    await call("simatic.set_estimated_position", position=30)
    if FORCE_READ_ONLY:
        try:
            await call("cover.open_cover")
        except HomeAssistantError as err:
            check("Read-only rejects opening", err.translation_key, "read_only")
        else:
            raise AssertionError("Observation mode accepted a start")
        check("Observation mode never writes", plc.writes, [])
    else:
        await call("cover.open_cover")
        pulse = [(647, 27, 16), (647, 27, 0)]
        check(
            "Manual open uses only its own command",
            (state(blind), plc.writes),
            ("opening", pulse),
        )
        await reject_target("Manual open", "opening", same=40, opposite=20)
        await call("cover.stop_cover")
        check(
            "Only explicit stop adds a pulse",
            (plc.pa[102], plc.writes),
            (0, pulse * 2),
        )

    await entries.async_unload(key)
    check("Session closed", len(plc.online), 0)
    print(f"PASS {len(checks)} HA scan checks")


if __name__ == "__main__":
    with (
        patch.object(test_ha, "Controller", Fixture),
        patch.object(test_ha, "Client", TraceClient),
        patch.object(test_ha, "exercise", exercise),
    ):
        asyncio.run(test_ha.main())
