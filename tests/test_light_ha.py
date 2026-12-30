# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""HA light commands against a synthetic PLC. Run via tests/run.sh only."""

import asyncio
from types import MappingProxyType
from unittest.mock import patch

import test_ha


class Lamps(test_ha.Controller):
    """Four active-low status signals share two bytes. Commands are active high."""

    def __init__(self):
        super().__init__()
        self.off = bytearray(8)
        self.db[0] = 128
        self.off[5] = 1
        self.db[1] = 8 | 32
        self.pa[2] = 16 | 64
        self.respond = True


class LightClient(test_ha.Client):
    def db_read(self, db, start, size):
        if db == 11:
            self._check()
            return self.plc.off[start : start + size]
        return super().db_read(db, start, size)

    def db_write(self, db, start, data):
        self._check()
        plc = self.plc
        assert (db, start) in ((10, 0), (11, 5))
        (value,) = data
        block = plc.db if db == 10 else plc.off
        falling = block[start] & ~value
        block[start] = value
        plc.writes.append((db, start, value))
        if not plc.respond:
            return 0
        if db == 11:
            if falling & 128:
                plc.db[1] |= 8
        else:
            # Separate ON, single toggle, maintained bit and raw pulse.
            if falling & 1:
                plc.db[1] &= ~8
            if falling & 2:
                plc.pa[2] ^= 16
            if value & 4:
                plc.db[1] &= ~32
            else:
                plc.db[1] |= 32
            if falling & 8:
                plc.pa[2] ^= 64
        return 0


async def exercise(hass, plc):
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import entity_registry as er

    from custom_components.simatic.const import FORCE_READ_ONLY
    from custom_components.simatic.validation import validate_device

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

    def add(kind, data):
        sub = ConfigSubentry(
            data=MappingProxyType(data),
            subentry_type=kind,
            title=data["name"],
            unique_id=None,
        )
        entries.async_add_subentry(entry, sub)
        return sub.subentry_id

    def entity(uid):
        kind = entry.subentries[uid].subentry_type
        name = registry.async_get_entity_id(kind, "simatic", uid)
        assert name and hass.states.get(name) is not None, uid
        return name

    def state(uid):
        return hass.states.get(entity(uid)).state

    async def call(uid, action):
        domain, service = action.split(".")
        await hass.services.async_call(
            domain, service, {"entity_id": entity(uid)}, blocking=True
        )

    async def reject(uid, action, reason):
        try:
            await call(uid, action)
        except HomeAssistantError as err:
            check(
                f"{entity(uid)} {action} reports {reason}", err.translation_key, reason
            )
        else:
            raise AssertionError(f"Unexpected success of {action}")

    off = {"db_number": 11, "start_offset": 5, "bit_offset": 7}
    control = {"db_number": 10, "start_offset": 0}
    db = {
        "sensor_area": "db",
        "sensor_db_number": 10,
        "sensor_start_offset": 1,
        "invert_feedback": True,
    }
    pa = {"sensor_area": "pa", "sensor_start_offset": 2, "invert_feedback": True}
    pair = dict(
        control,
        **db,
        name="Hall",
        mode="separate",
        bit_offset=0,
        off_control=off,
        sensor_bit_offset=3,
        pulse_ms=10,
        confirm_timeout=0.1,
    )
    for bad in (
        {"off_control": None},
        {"off_control": {"bit_offset": 2}},
        {"off_control": dict(off, bit_offset=True)},
        {"off_control": dict(off, bit_offset=8)},
        {"off_control": dict(control, bit_offset=0)},
        {"confirm_timeout": True},
        {"confirm_timeout": float("nan")},
        {"confirm_timeout": 0.01},
        {"confirm_timeout": 30.1},
        {"invert_feedback": 1},
        {"invert_feedback": "false"},
    ):
        try:
            validate_device("light", pair | bad)
        except ValueError as err:
            check(f"Malformed light refused {bad}", bool(str(err)), True)
        else:
            raise AssertionError(f"Accepted invalid persisted value {bad}")

    split = add("light", pair)
    single = add(
        "light",
        dict(
            control,
            **pa,
            name="Desk",
            mode="toggle",
            bit_offset=1,
            sensor_bit_offset=4,
            confirm_timeout=0.1,
        ),
    )
    level = add(
        "light",
        dict(
            control,
            **db,
            name="Kitchen",
            mode="level",
            bit_offset=2,
            sensor_bit_offset=5,
            confirm_timeout=30,
        ),
    )
    raw = add(
        "light",
        dict(
            control, **pa, name="Pulse", mode="pulse", bit_offset=3, sensor_bit_offset=6
        ),
    )
    await entries.async_setup(key)
    await hass.async_block_till_done()
    check(
        "All inverted DB and PA lamps initially off",
        [state(uid) for uid in (split, single, level, raw)],
        ["off"] * 4,
    )
    plc.db[1] &= ~8
    plc.pa[2] &= ~16
    await call(split, "homeassistant.update_entity")
    check(
        "Shared scan reports two wall presses independently",
        [state(uid) for uid in (split, single, level, raw)],
        ["on", "on", "off", "off"],
    )
    check("Setup and wall presses issue no commands", plc.writes, [])
    if FORCE_READ_ONLY:
        for action in ("light.turn_on", "light.turn_off", "light.toggle"):
            await reject(split, action, "read_only")
        check("Observation never writes either bit", plc.writes, [])
    else:
        start = [(10, 0, 129), (10, 0, 128)]
        stop = [(11, 5, 129), (11, 5, 1)]
        toggle = [(10, 0, 130), (10, 0, 128)]
        await call(split, "light.turn_on")
        await call(single, "light.turn_on")
        check("Confirmed inverted ON does not pulse", plc.writes, [])
        await call(split, "light.turn_off")
        await call(split, "light.turn_off")
        check(
            "OFF pulses only its configured DB once",
            (plc.writes, state(split)),
            (stop, "off"),
        )
        await call(split, "light.toggle")
        check(
            "Toggle uses ON and preserves adjacent bits",
            (plc.writes, state(split)),
            (stop + start, "on"),
        )
        plc.db[1] |= 8
        await call(split, "light.turn_off")
        check(
            "Wall switch wins before next poll",
            (plc.writes, state(split)),
            (stop + start, "off"),
        )
        plc.writes.clear()
        await call(single, "light.toggle")
        check("Inverted PA toggle", (plc.writes, state(single)), (toggle, "off"))
        await call(level, "light.turn_on")
        check(
            "Level command keeps active-high polarity",
            (plc.db[0], state(level)),
            (132, "on"),
        )
        await call(level, "light.turn_off")
        check("Level releases normally", (plc.db[0], state(level)), (128, "off"))
        await call(raw, "light.turn_off")
        check("Raw OFF remains a pulse with inverted feedback", state(raw), "on")

        plc.writes.clear()
        plc.off[5] |= 128
        await reject(split, "light.turn_on", "control_busy")
        check("High opposing bit is never cleared", (plc.off[5], plc.writes), (129, []))
        plc.off[5] = 1
        for uid, expected, block, offset, mask in (
            (split, start, plc.db, 1, 8),
            (single, toggle, plc.pa, 2, 16),
        ):
            plc.respond = False
            plc.writes.clear()
            # The configured 0.1 s timeout must win over the 2.5 s default.
            async with asyncio.timeout(2):
                await reject(uid, "light.turn_on", "no_feedback")
                await reject(uid, "light.turn_on", "no_feedback")
            check("No second pulse without acknowledgement", plc.writes, expected)
            block[offset] &= ~mask
            await call(uid, "homeassistant.update_entity")
            check("Late inverted acknowledgement accepted", state(uid), "on")
            # Return to OFF before the next command. Only the shared scan
            # saw the intermediate acknowledgement.
            block[offset] |= mask
            plc.respond = True
            await call(uid, "light.turn_on")
            check(
                "New ON after late confirmation",
                (plc.writes, state(uid)),
                (expected * 2, "on"),
            )

    # Persisted collisions must also be detected when the wizard was bypassed.
    before = plc.writes.copy()
    alias = add("button", dict(off, name="Other"))
    await hass.async_block_till_done()
    check(
        "Both OFF address owners quarantined",
        (state(split), state(alias)),
        ("unavailable", "unavailable"),
    )
    check("Other lights unaffected", state(single), "on")
    entries.async_remove_subentry(entry, alias)
    await hass.async_block_till_done()
    check("Conflict resolution restores light", state(split), "on")
    check("Reload and repair emit no commands", plc.writes, before)
    await entries.async_unload(key)
    check("Session closed", len(plc.online), 0)
    print(f"PASS {len(checks)} HA light checks")


if __name__ == "__main__":
    with (
        patch.object(test_ha, "Controller", Lamps),
        patch.object(test_ha, "Client", LightClient),
        patch.object(test_ha, "exercise", exercise),
    ):
        asyncio.run(test_ha.main())
