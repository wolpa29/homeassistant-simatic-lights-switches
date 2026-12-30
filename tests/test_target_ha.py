# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""HA service tests for timed positions. Run via tests/run.sh test_target_ha.py."""

import asyncio
from time import monotonic
from types import MappingProxyType
from unittest.mock import patch

import test_ha


class TwoDrives(test_ha.Controller):
    """Direct drive on bits 1/2, linked drive on bits 3/4, stop by second pulse."""

    def __init__(self):
        super().__init__()
        self.edges = []
        self.ranges = []

    def write(self, control):
        falling = self.db[0] & ~control
        super().write(control)
        if falling:
            self.edges.append((falling, monotonic()))
        for direction in (1, 2):
            if falling & (direction << 3):
                self.pa[3] = 0 if self.pa[3] else direction


class RecordingClient(test_ha.Client):
    """Observe the blocks requested by the real hub and Snap7 transport."""

    def read_area(self, area, db, start, size):
        self.plc.ranges.append((start, size))
        return super().read_area(area, db, start, size)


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

    previous = {
        "estimate_position": True,
        "height_cm": 200.0,
        "travel_up_s": 2.0,
        "travel_down_s": 2.0,
        "delay_up_s": 0.2,
    }
    timing = dict(
        previous, target_position_enabled=True, delay_start_s=0.1, delay_down_s=0.3
    )
    legacy_id = add(
        "cover",
        "Previous",
        cover_source="direct",
        up=channel(5, 4, 0),
        down=channel(6, 4, 1),
        **previous,
    )
    direct_id = add(
        "cover",
        "Direct",
        cover_source="direct",
        up=channel(1, 2, 0),
        down=channel(2, 2, 1),
        **timing,
    )
    up_id = add("switch", "Linked up", **channel(3, 3, 0))
    down_id = add("switch", "Linked down", **channel(4, 3, 1))
    linked_id = add(
        "cover",
        "Linked",
        cover_source="existing",
        up_id=up_id,
        down_id=down_id,
        **timing,
    )
    await entries.async_setup(key)
    await hass.async_block_till_done()

    def entity(uid, domain="cover"):
        name = registry.async_get_entity_id(domain, "simatic", uid)
        assert name and hass.states.get(name) is not None, uid
        return name

    legacy, direct, linked = map(entity, (legacy_id, direct_id, linked_id))
    raw_up = entity(up_id, "switch")

    def attr(name, field):
        return hass.states.get(name).attributes.get(field)

    def target(name):
        return attr(name, "target_position")

    def actual(name):
        return attr(name, "current_position")

    def supports_targets(name):
        return bool(attr(name, "supported_features") & CoverEntityFeature.SET_POSITION)

    async def call(name, action, **data):
        domain, service = action.split(".")
        # Wait for the service, not for the pending stop of a whole trajectory.
        await hass.services.async_call(
            domain, service, dict(data, entity_id=name), blocking=True
        )

    async def reference(name, position):
        await call(name, "simatic.set_estimated_position", position=position)

    async def move(name, position):
        await call(name, "cover.set_cover_position", position=position)

    async def refresh():
        await call(direct, "homeassistant.update_entity")

    async def wait_for_idle(name, byte):
        async with asyncio.timeout(4):
            while (
                plc.pa[byte]
                or target(name) is not None
                or hass.states.get(name).state != "open"
            ):
                await asyncio.sleep(0.01)

    async def blocked(name, label):
        before = list(plc.writes)
        try:
            await move(name, 70)
        except HomeAssistantError:
            pass
        check(label, (plc.writes, target(name)), (before, None))

    check("Normal scan combines PA bytes 2 to 4", set(plc.ranges), {(2, 3)})
    check("Read-only hides SET_POSITION", supports_targets(direct), False)
    await reference(direct, 20)
    await blocked(direct, "Read-only rejects targets without a pulse")
    await entries.async_unload(key)
    entries.async_update_entry(entry, data=dict(entry.data, write_mode="byte"))
    await entries.async_setup(key)
    await hass.async_block_till_done()
    check("No pulses during setup, calibration or reload", plc.writes, [])
    await reference(legacy, 40)
    check("Beta 4 timings still support estimates", actual(legacy), 40)
    check("No implicit target control for Beta 4", supports_targets(legacy), False)
    await blocked(legacy, "Old estimate cannot issue a target")
    check("Direct cover opt-in", supports_targets(direct), not FORCE_READ_ONLY)
    check("Linked cover opt-in", supports_targets(linked), not FORCE_READ_ONLY)
    if FORCE_READ_ONLY:
        await blocked(direct, "Read-only build ignores stored byte mode")
        await entries.async_unload(key)
        print(f"PASS {len(checks)} HA target checks (observation)")
        return

    check("Linked blind starts without a reference", actual(linked), None)
    await blocked(linked, "Unknown position cannot drive a target")
    await reference(direct, 20)
    plc.pa[2] = 1
    await refresh()
    await blocked(direct, "A new target cannot take over a manual wall trip")
    plc.pa[2] = 0
    await refresh()
    await reference(direct, 49.75)
    await move(direct, 50)
    check(
        "Near target avoids a tiny motor pulse",
        (plc.writes, target(direct)),
        ([], None),
    )
    await reference(direct, 100)
    await reference(linked, 0)
    await move(direct, 100)
    check("Already at target does not pulse", (plc.writes, target(direct)), ([], None))

    # The shorter trip finishes first. Each timer must stop its own channel.
    plc.ranges.clear()
    await move(direct, 50)
    await move(linked, 30)
    check("Both targets visible", (target(direct), target(linked)), (50, 30))
    check("Independent outputs", list(plc.pa[2:4]), [2, 1])
    await wait_for_idle(linked, 3)
    check("Stopping the linked blind keeps direct active", target(direct), 50)
    await wait_for_idle(direct, 2)
    check("One start and one stop per drive", plc.writes, [4, 0, 8, 0, 8, 0, 4, 0])
    check("Active scan combines only PA bytes 2 and 3", (2, 2) in plc.ranges, True)
    plc.ranges.clear()
    await asyncio.sleep(0.5)
    check("No fast scans after both stops", set(plc.ranges) - {(2, 3)}, set())
    for name, mask, requested, seconds in (
        (direct, 4, 50, 1.4),
        (linked, 8, 30, 0.9),
    ):
        start, stop = [stamp for bit, stamp in plc.edges if bit == mask]
        elapsed = stop - start
        # Catch a skipped delay or stopping only on a one-second scan.
        assert seconds - 0.04 <= elapsed <= seconds + 0.24, (name, elapsed, seconds)
        check(
            name + " estimate near target",
            abs(actual(name) - requested) <= 12,
            True,
        )
        check(name + " cleared its target", target(name), None)

    await reference(direct, 20)
    before = len(plc.writes)
    await move(direct, 50)
    await move(direct, 85)
    check("Second target supersedes first", target(direct), 85)
    await wait_for_idle(direct, 2)
    check("Same-direction retarget has no restart", plc.writes[before:], [2, 0, 2, 0])
    check("Replacement stops near new target", abs(actual(direct) - 85) <= 12, True)

    await reference(direct, 100)
    before = len(plc.writes)
    await move(direct, 65)
    # During the initial 0.4 s the estimated opening is still 100%.
    await move(direct, 100)
    check("Current position as target stops once", plc.writes[before:], [4, 0, 4, 0])
    check("No target left after early stop", (plc.pa[2], target(direct)), (0, None))

    await reference(direct, 50)
    before = len(plc.writes)
    await move(direct, 80)
    await move(direct, 20)
    await wait_for_idle(direct, 2)
    check(
        "Opposite target stops before starting the other direction",
        plc.writes[before:],
        [2, 0, 2, 0, 4, 0, 4, 0],
    )
    check("Reversal stops near new target", abs(actual(direct) - 20) <= 12, True)

    for action in ("stop_cover", "open_cover", "set_cover_position"):
        await reference(direct, 50)
        before = len(plc.writes)
        await move(direct, 80)
        reverse = asyncio.create_task(move(direct, 20))
        async with asyncio.timeout(2):
            while plc.pa[2] != 0:
                await asyncio.sleep(0.01)
        # The original direction has stopped. Intervene before the other starts.
        override = asyncio.create_task(
            move(direct, 85)
            if action == "set_cover_position"
            else call(direct, "cover." + action)
        )
        results = await asyncio.gather(reverse, override, return_exceptions=True)
        for result in results:
            if result is not None and not isinstance(result, HomeAssistantError):
                raise result
        if action == "set_cover_position":
            check("Third target accepted during reversal", results[1], None)
            await wait_for_idle(direct, 2)
            check("Third target reached", abs(actual(direct) - 85) <= 12, True)
            check(
                "Only upward start and stop pulses for superseding target",
                plc.writes[before:],
                [2, 0, 2, 0, 2, 0, 2, 0],
            )
        elif action == "stop_cover":
            check("Manual stop during reversal succeeds", results[1], None)
            check("No restart after stop in reversal pause", plc.pa[2], 0)
        check(action + " during reversal disarms timer", target(direct), None)
        check(
            action + " during reversal prevents the queued down pulse",
            4 in plc.writes[before:],
            False,
        )
        if plc.pa[2]:
            await call(direct, "cover.stop_cover")

    # Test that a superseded timeout cannot stop a later manual trip, including
    # one travelling in the same direction as the stale target.
    await reference(direct, 20)
    before = len(plc.writes)
    await move(direct, 55)
    await call(direct, "cover.stop_cover")
    check("Manual stop cancels the target", (plc.pa[2], target(direct)), (0, None))
    check("Manual stop preserves the estimate", actual(direct) < 55, True)
    await call(direct, "cover.open_cover")
    await asyncio.sleep(1.0)
    check("No stale timer stops a manual trip", plc.writes[before:], [2, 0, 2, 0, 2, 0])
    await call(direct, "cover.stop_cover")

    await reference(direct, 80)
    before = len(plc.writes)
    await move(direct, 45)
    plc.pa[2] = 0
    await refresh()
    check("Observed wall stop clears the target", target(direct), None)
    check("Wall stop did not invent the requested value", actual(direct) > 45, True)
    plc.pa[2] = 2
    await refresh()
    await asyncio.sleep(1.0)
    check("Wall restart remains manual", (plc.writes[before:], plc.pa[2]), ([4, 0], 2))
    plc.pa[2] = 0
    await refresh()

    await reference(linked, 20)
    before = len(plc.writes)
    await move(linked, 55)
    await call(raw_up, "switch.turn_off")
    check("Raw linked stop cancels target", (plc.pa[3], target(linked)), (0, None))
    await asyncio.sleep(1.0)
    check("No correction after raw stop", plc.writes[before:], [8, 0, 8, 0])

    await reference(direct, 20)
    before = len(plc.writes)
    await move(direct, 55)
    # Do not publish the change. A timer must verify the direction itself.
    plc.pa[2] = 2
    await asyncio.sleep(1.0)
    check("No pulse after a foreign reversal", plc.writes[before:], [2, 0])
    check("Foreign trip remains active", (plc.pa[2], target(direct)), (2, None))
    plc.pa[2] = 0
    await refresh()

    await reference(direct, 80)
    before = len(plc.writes)
    await move(direct, 45)
    plc.pa[2] = 3
    await refresh()
    check(
        "Contradictory signals disable cover",
        hass.states.get(direct).state,
        "unavailable",
    )
    plc.pa[2] = 2
    await refresh()
    await asyncio.sleep(1.0)
    check(
        "No resumed target on recovery", (actual(direct), target(direct)), (None, None)
    )
    check("Fault does not trigger a late pulse", plc.writes[before:], [4, 0])
    plc.pa[2] = 0
    await refresh()

    await reference(direct, 80)
    before = len(plc.writes)
    await move(direct, 45)
    plc.read_fault = True
    await refresh()
    check("Lost PLC disables cover", hass.states.get(direct).state, "unavailable")
    plc.read_fault = False
    async with asyncio.timeout(8):
        while hass.states.get(direct).state == "unavailable":
            await asyncio.sleep(0.05)
    check("No target on reconnect", target(direct), None)
    check("No pulse replay on reconnect", plc.writes[before:], [4, 0])
    plc.pa[2] = 0
    await refresh()

    # Editing a different cover must defer the hub reload so that the old hub
    # can still deliver and confirm its timed stop. No private hub methods called.
    await reference(direct, 20)
    before = len(plc.writes)
    original_hub = entry.runtime_data
    await move(direct, 55)
    other = entry.subentries[legacy_id]
    entries.async_update_subentry(entry, other, data=dict(other.data, height_cm=180.0))
    await asyncio.sleep(0.2)
    check(
        "Unrelated settings edit keeps the running hub",
        entry.runtime_data is original_hub,
        True,
    )
    check("Target survives until stop", (plc.pa[2], target(direct)), (1, 55))
    async with asyncio.timeout(6):
        while entry.state.name != "LOADED" or entry.runtime_data in (
            original_hub,
            None,
        ):
            await asyncio.sleep(0.05)
        await hass.async_block_till_done()
    check("Deferred reload follows exactly one stop", plc.writes[before:], [2, 0, 2, 0])
    check("Deferred reload comes back idle", (plc.pa[2], target(direct)), (0, None))
    check(
        "Deferred reload retains final estimate", abs(actual(direct) - 55) <= 12, True
    )

    await reference(direct, 20)
    before = len(plc.writes)
    await move(direct, 55)
    await entries.async_reload(key)
    await hass.async_block_till_done()
    await asyncio.sleep(1.0)
    check(
        "Reload discards pending target",
        (actual(direct), target(direct)),
        (None, None),
    )
    check("No replay after reload", plc.writes[before:], [2, 0])
    await entries.async_unload(key)
    check("No connection left", len(plc.online), 0)
    print(f"PASS {len(checks)} HA target checks")


if __name__ == "__main__":
    # test_ha.main checks loopback-only networking and a fresh tmpfs /config,
    # bootstraps HA Core with skip_pip and intercepts the Snap7 client.
    with (
        patch.object(test_ha, "Controller", TwoDrives),
        patch.object(test_ha, "Client", RecordingClient),
        patch.object(test_ha, "exercise", exercise),
    ):
        asyncio.run(test_ha.main())
