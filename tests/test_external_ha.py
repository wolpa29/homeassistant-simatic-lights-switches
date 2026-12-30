# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""HA Core with external position entities and a loopback-only fake PLC."""

import asyncio
from time import monotonic
from types import MappingProxyType
from unittest.mock import patch

import test_ha
from test_target_ha import TwoDrives


async def exercise(hass, plc):
    from homeassistant.components.cover import CoverEntityFeature
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.const import ATTR_RESTORED
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import entity_registry as er

    from custom_components.simatic.const import FORCE_READ_ONLY

    checks = []

    def check(label, actual, expected):
        assert actual == expected, (label, actual, expected)
        checks.append(label)
        print("OK", label)

    async def wait_for(label, predicate, timeout=2):
        try:
            async with asyncio.timeout(timeout):
                while not predicate():
                    await asyncio.sleep(0.02)
        except TimeoutError as err:
            raise AssertionError((label, plc.writes, list(plc.pa))) from err

    entries = hass.config_entries
    registry = er.async_get(hass)
    flow = await entries.flow.async_init("simatic", context={"source": "user"})
    endpoint = {"host": "127.0.0.1", "rack": 0, "slot": 2}
    if not FORCE_READ_ONLY:
        endpoint["write_mode"] = "read_only"
    result = await entries.flow.async_configure(flow["flow_id"], user_input=endpoint)
    await hass.async_block_till_done()
    entry = result["result"]
    key = entry.entry_id
    await entries.async_unload(key)

    def add(kind, name, **config):
        sub = ConfigSubentry(
            data=MappingProxyType(dict(config, name=name)),
            subentry_type=kind,
            title=name,
            unique_id=None,
        )
        entries.async_add_subentry(entry, sub)
        return sub.subentry_id

    def channel(bit, pa, direction):
        return {
            "db_number": 10,
            "start_offset": 0,
            "bit_offset": bit,
            "pulse_ms": 10,
            "sensor_start_offset": pa,
            "sensor_bit_offset": direction,
        }

    source = "sensor.blind_open"
    inverse = "input_number.blind_closed"
    scaled = "sensor.blind_distance"
    settings = {
        "estimate_position": False,
        "position_entity": source,
        "position_closed": 0.0,
        "position_open": 100.0,
        "height_cm": 200.0,
        "sensor_max_age_s": 10,
        "target_position_enabled": True,
        "max_runtime_s": 90,
        "sensor_timeout_s": 3,
    }
    direct_id = add(
        "cover",
        "External",
        cover_source="direct",
        up=channel(1, 2, 0),
        down=channel(2, 2, 1),
        **settings,
    )
    up_id = add("switch", "Linked up", **channel(3, 3, 0))
    down_id = add("switch", "Linked down", **channel(4, 3, 1))
    linked_id = add(
        "cover",
        "Inverted",
        cover_source="existing",
        up_id=up_id,
        down_id=down_id,
        **dict(
            settings,
            position_entity=inverse,
            position_closed=100.0,
            position_open=0.0,
            height_cm=0.0,
            sensor_max_age_s=1,
            max_runtime_s=2,
        ),
    )
    display_id = add(
        "cover",
        "Display",
        cover_source="direct",
        up=channel(5, 4, 0),
        down=channel(6, 4, 1),
        estimate_position=False,
        position_entity=scaled,
        position_closed=50.0,
        position_open=250.0,
        height_cm=120.0,
        sensor_max_age_s=1,
        target_position_enabled=False,
    )

    async def report(sensor, raw):
        # A repeated value intentionally sends state_reported, not state_changed.
        if raw is None:
            hass.states.async_remove(sensor)
        else:
            hass.states.async_set(sensor, str(raw))
        await hass.async_block_till_done()

    await report(source, 22)
    await report(inverse, 75)
    await entries.async_setup(key)
    await hass.async_block_till_done()

    def entity(uid, domain="cover"):
        name = registry.async_get_entity_id(domain, "simatic", uid)
        assert name and hass.states.get(name) is not None, uid
        return name

    direct, linked, display = map(entity, (direct_id, linked_id, display_id))
    raw_up = entity(up_id, "switch")

    def attrs(name):
        return hass.states.get(name).attributes

    def target(name):
        return attrs(name).get("target_position")

    def actual(name):
        return attrs(name).get("current_position")

    def height(name):
        return attrs(name).get("opening_height_cm")

    def supports_targets(name):
        return bool(attrs(name)["supported_features"] & CoverEntityFeature.SET_POSITION)

    async def call(name, action, **data):
        domain, service = action.split(".")
        await hass.services.async_call(
            domain, service, dict(data, entity_id=name), blocking=True
        )

    async def move(name, position):
        await call(name, "cover.set_cover_position", position=position)

    async def blocked(name, label):
        before = list(plc.writes)
        try:
            await move(name, 70)
        except HomeAssistantError:
            pass
        check(label, (plc.writes, target(name)), (before, None))

    async def stopped(name, label, expected, timeout=2):
        pa = 2 if name == direct else 3
        await wait_for(label, lambda: plc.pa[pa] == 0 and target(name) is None, timeout)
        await hass.async_block_till_done()
        check(label, plc.writes, expected)
        plc.writes.clear()

    check("Read-only still shows sensor at setup", actual(direct), 22)
    check("Position source", attrs(direct)["position_source"], "external")
    check("Height from sensor", height(direct), 44.0)
    check("Inverted input number", actual(linked), 25)
    check("Height omitted for zero height", height(linked), None)
    check("Sensor not yet present", actual(display), None)
    check("Read-only hides SET_POSITION", supports_targets(direct), False)
    check("Read-only omits target attribute", "target_position" in attrs(direct), False)
    await blocked(direct, "Read-only rejects targets without a pulse")
    await report(source, 26)
    check("Live updates while observing", actual(direct), 26)
    await entries.async_unload(key)
    entries.async_update_entry(entry, data=dict(entry.data, write_mode="byte"))
    await entries.async_setup(key)
    await hass.async_block_till_done()
    check("No writes during setup or mode change", plc.writes, [])
    for name in (direct, linked):
        check(
            name + " configured target support",
            supports_targets(name),
            not FORCE_READ_ONLY,
        )
    check("Disabled target control", supports_targets(display), False)
    check("Disabled target hidden", "target_position" in attrs(display), False)
    await report(scaled, 100)
    check("Scaled sensor appears later", (actual(display), height(display)), (25, 30))
    await blocked(display, "Display-only reports never start a motor")
    try:
        await call(direct, "simatic.set_estimated_position", position=88)
    except HomeAssistantError:
        check("Calibration refused for external source", actual(direct), 26)
    else:
        raise AssertionError("External position accepted a calibration")

    # last_changed is older than the freshness limit. last_reported is recent.
    for _ in range(4):
        await asyncio.sleep(0.35)
        await report(scaled, 100)
    check("Unchanged reports stay fresh at rest", actual(display), 25)
    await wait_for("Idle reading expires", lambda: actual(display) is None, 2.5)
    check("Expired value clears cm", height(display), None)
    await report(scaled, 100)
    check("Identical fresh report revalidates", actual(display), 25)
    hass.states.async_set(scaled, "100", {ATTR_RESTORED: True})
    await hass.async_block_till_done()
    check("Restored state is not a measurement", actual(display), None)
    for raw in (49, 251, "NaN", "inf", "unknown", "unavailable", None):
        await report(scaled, 100)
        await report(scaled, raw)
        check(
            f"Invalid report {raw!r}", (actual(display), height(display)), (None, None)
        )
    await report(scaled, 250)
    check("Exact top of sensor scale", actual(display), 100)
    await report(scaled, 50)
    check("Exact bottom of sensor scale", actual(display), 0)
    check("Reports never actuate by themselves", plc.writes, [])
    if FORCE_READ_ONLY:
        await blocked(direct, "Read-only build ignores stored byte mode")
        await entries.async_unload(key)
        print(f"PASS {len(checks)} external HA checks (observation)")
        return

    await report(source, "unavailable")
    await blocked(direct, "Unavailable sensor blocks a target")
    await call(direct, "cover.open_cover")
    check("Manual open still works without sensor", plc.pa[2], 1)
    await call(direct, "cover.stop_cover")
    await stopped(direct, "Manual stop still works", [2, 0, 2, 0])
    await report(source, 22)
    await move(direct, 22)
    check("No twitch for same position", (plc.writes, target(direct)), ([], None))
    plc.pa[2] = 1
    await blocked(direct, "Cannot take over an existing wall trip")
    plc.pa[2] = 0
    await call(direct, "homeassistant.update_entity")

    await move(direct, 50)
    await move(direct, 74)
    check("Retarget without second start", (plc.writes, target(direct)), ([2, 0], 74))
    await report(source, 54)
    check("Previous target no longer stops", (plc.pa[2], actual(direct)), (1, 54))
    await report(source, 73)
    check("Before threshold", (plc.pa[2], target(direct)), (1, 74))
    await report(source, 76)
    await stopped(direct, "Crossing stops up once", [2, 0, 2, 0])
    check("Keep measured overshoot", (actual(direct), height(direct)), (76, 152))
    await report(source, 80)
    await move(direct, 40)
    await report(source, 42)
    check("Descending stays active above target", plc.pa[2], 2)
    await report(source, 39)
    await stopped(direct, "Crossing stops down once", [4, 0, 4, 0])
    check("Keep measured position after stop", actual(direct), 39)

    await move(direct, 70)
    await report(source, 36)
    await stopped(direct, "Opposite sensor progress stops owned leg", [2, 0, 2, 0])
    await move(direct, 85)
    await report(source, 55)
    await move(direct, 20)
    check("Replacement reverses after a stop", (plc.pa[2], target(direct)), (2, 20))
    await report(source, 19)
    await stopped(
        direct, "Only one start and stop in each direction", [2, 0, 2, 0, 4, 0, 4, 0]
    )

    # The last reading from the previous leg can arrive during the reversal
    # pause. The new downward leg starts from 57, not the pre-stop value of 55.
    await move(direct, 85)
    await report(source, 55)
    async with asyncio.TaskGroup() as group:
        group.create_task(move(direct, 20))
        await wait_for(
            "Idle between legs",
            lambda: plc.pa[2] == 0 and hass.states.get(direct).state == "open",
        )
        hass.states.async_set(source, "57")
        await wait_for("Coasting report received", lambda: actual(direct) == 57)
        check(
            "Coasting reported while stopped",
            (plc.pa[2], plc.writes),
            (0, [2, 0, 2, 0]),
        )
    await report(source, 56)
    check(
        "First downward measurement uses the post-stop reading",
        (plc.pa[2], target(direct), actual(direct), plc.writes),
        (2, 20, 56, [2, 0, 2, 0, 4, 0]),
    )
    await report(source, 19)
    await stopped(
        direct, "Reversed trip stops once at the crossing", [2, 0, 2, 0, 4, 0, 4, 0]
    )

    await report(source, 50)
    await move(direct, 90)
    reversal = asyncio.create_task(move(direct, 10))
    await wait_for("Waiting for reversal pause", lambda: plc.pa[2] == 0)
    hass.states.async_set(source, "unavailable")
    (result,) = await asyncio.gather(reversal, return_exceptions=True)
    check(
        "Reversal rejected on sensor loss", isinstance(result, HomeAssistantError), True
    )
    await stopped(direct, "No automatic restart without data", [2, 0, 2, 0])

    await report(inverse, 80)
    await move(linked, 60)
    check("Inverse source chooses up", (plc.pa[3], target(linked)), (1, 60))
    await report(inverse, 40)
    await stopped(linked, "Exact inverse threshold stops once", [8, 0, 8, 0])
    check("Inverse display after stop", actual(linked), 60)

    await report(source, 30)
    await move(direct, 80)
    await report(source, 47)
    await call(direct, "cover.stop_cover")
    await stopped(direct, "Manual HA stop cancels goal", [2, 0, 2, 0])
    check("Manual stop keeps sensor reading", actual(direct), 47)
    await report(source, 83)
    check("No stale target on later reports", plc.writes, [])
    await report(inverse, 75)
    await move(linked, 70)
    await call(raw_up, "switch.turn_on")
    await stopped(linked, "Raw linked switch overrides goal", [8, 0, 8, 0])

    await report(source, 20)
    await move(direct, 50)
    plc.pa[2] = 0
    await wait_for("Wall stop cancels", lambda: target(direct) is None)
    plc.pa[2] = 1
    await call(direct, "homeassistant.update_entity")
    await report(source, 52)
    check(
        "Old target cannot stop a later wall trip", (plc.pa[2], plc.writes), (1, [2, 0])
    )
    plc.pa[2] = 0
    await call(direct, "homeassistant.update_entity")
    plc.writes.clear()

    await move(direct, 75)
    plc.pa[2] = 2
    await report(source, "unknown")
    await wait_for("Opposite feedback cancels", lambda: target(direct) is None)
    check(
        "Sensor loss cannot stop opposite wall travel",
        (plc.pa[2], plc.writes),
        (2, [2, 0]),
    )
    plc.pa[2] = 0
    await call(direct, "homeassistant.update_entity")
    plc.writes.clear()

    await report(source, 80)
    await move(direct, 20)
    await report(source, None)
    await stopped(direct, "Sensor removal stops owned leg once", [4, 0, 4, 0])
    check(
        "Lost sensor clears position and height",
        (actual(direct), height(direct)),
        (None, None),
    )
    await report(source, 40)
    check(
        "Sensor recovery cannot resume target", (target(direct), plc.writes), (None, [])
    )
    await move(direct, 70)
    await report(source, "unavailable")
    await stopped(direct, "Unavailable sensor stops owned leg once", [2, 0, 2, 0])
    await report(source, 40)
    await call(direct, "cover.open_cover")
    await report(source, "unavailable")
    check(
        "Sensor loss cannot stop a manually operated drive",
        (plc.pa[2], plc.writes),
        (1, [2, 0]),
    )
    await call(direct, "cover.stop_cover")
    await stopped(direct, "Manual stop after sensor loss", [2, 0, 2, 0])

    # No reports at all. The freshness bound is shorter than either watchdog.
    await report(inverse, 15)
    await move(linked, 10)
    t0 = monotonic()
    await stopped(linked, "Stale reading stops owned leg", [16, 0, 16, 0], 3)
    check("Age limit acts before runtime limit", 0.7 <= monotonic() - t0 < 1.9, True)
    check("No fabricated position on expiry", actual(linked), None)
    await blocked(linked, "Stale sensor blocks new target")

    # A progress watchdog must ignore repeated measurements of the same value.
    await report(source, 20)
    await move(direct, 90)
    for _ in range(5):
        await asyncio.sleep(0.35)
        await report(source, 20)
    await report(source, 25)
    for _ in range(5):
        await asyncio.sleep(0.35)
        await report(source, 25)
    check("Actual progress extends timeout", (plc.pa[2], target(direct)), (1, 90))
    await stopped(direct, "Stagnation forces a single stop", [2, 0, 2, 0], 2.5)
    check("Timeout keeps last measured value", actual(direct), 25)

    # Progress refreshes the sensor, but must never extend maximum runtime.
    await report(inverse, 90)
    await move(linked, 90)
    t0 = monotonic()
    for raw in range(89, 80, -1):
        await asyncio.sleep(0.25)
        await report(inverse, raw)
        if raw == 86:
            await move(linked, 95)
            check("Replacement accepted during progress", target(linked), 95)
        if target(linked) is None:
            break
    await stopped(linked, "Absolute runtime ends moving target", [8, 0, 8, 0], 0.5)
    check("Maximum runtime overrides progress", 1.8 <= monotonic() - t0 < 2.8, True)

    # 29 / 100 * 100 is just below 29 and 7 / 100 * 100 just above 7.
    # Sensor thresholds must not depend on either artifact or UI rounding.
    await report(source, 22)
    for goal, before, direction, bit in ((29, 28.9, 1, 2), (7, 7.1, 2, 4)):
        await move(direct, goal)
        await report(source, before)
        check(
            f"Rounded display of {goal}% is not a crossing",
            (plc.pa[2], target(direct), actual(direct)),
            (direction, goal, goal),
        )
        await report(source, goal)
        await stopped(direct, f"Exact {goal}% stops before timeout", [bit, 0, bit, 0])

    await entries.async_unload(key)
    await report(inverse, 0)
    await report(source, 95)
    check("No command after unloading", plc.writes, [])
    check("No session left", len(plc.online), 0)
    print(f"PASS {len(checks)} external HA checks")


if __name__ == "__main__":
    # The shared harness requires only loopback and an empty tmpfs config.
    with (
        patch.object(test_ha, "Controller", TwoDrives),
        patch.object(test_ha, "exercise", exercise),
    ):
        asyncio.run(test_ha.main())
