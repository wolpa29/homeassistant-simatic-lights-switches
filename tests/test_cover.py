# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Simulate paired PA feedback and delayed edges without connecting to a PLC."""

from __future__ import annotations

import asyncio
import socket
import unittest
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import patch

if {iface for _, iface in socket.if_nameindex()} != {"lo"} or any(
    Path("/config").iterdir()
):
    raise SystemExit("Run via tests/run.sh inside the network-isolated container.")

from homeassistant.config_entries import ConfigSubentry
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.simatic import cover

IDLE = (False, False)
UP = (True, False)
DOWN = (False, True)
BOTH = (True, True)


def subentry(key, kind, **data):
    return ConfigSubentry(
        subentry_id=key,
        subentry_type=kind,
        title=key,
        unique_id=None,
        data=MappingProxyType({"name": key, **data}),
    )


def pair():
    switches = {
        key: subentry(
            key,
            "switch",
            db_number=1,
            start_offset=2,
            bit_offset=bit,
            sensor_start_offset=3,
            sensor_bit_offset=bit,
        )
        for bit, key in enumerate(("up", "down"))
    }
    switches["blind"] = subentry("blind", "cover", up_id="up", down_id="down")
    return switches


class FakeHub:
    """A fresh read sees the actual motion, even when the cache is stale."""

    def __init__(self):
        self.coordinator = SimpleNamespace(last_update_success=True)
        self.invalid = set()
        self.closing = False
        self.actual = self.cached = IDLE
        self.pulses = []
        self.pulse_sent = asyncio.Event()
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.ignore = False
        self.fail_read = False
        self.force_change = None
        self.reserved = set()

    @contextmanager
    def reserve_directions(self, up, down):
        if self.reserved & {up, down}:
            raise HomeAssistantError("Raw command already running")
        self.reserved.update((up, down))
        try:
            yield
        finally:
            self.reserved.difference_update((up, down))

    def status(self, sid):
        return self.cached[("up", "down").index(sid)]

    async def async_directions(self, up, down):
        assert (up, down) == ("up", "down")
        if self.fail_read:
            raise HomeAssistantError("Disconnected")
        self.cached = self.actual
        return self.actual

    async def async_direction_pulse(
        self, up, down, target, expected, *, cancel_start=None
    ):
        assert self.reserved == {up, down}
        self.last_start_guard = cancel_start
        self.waiting.set()
        await self.release.wait()
        if cancel_start and cancel_start.is_set():
            raise HomeAssistantError("Start cancelled before write")
        if self.force_change is not None:
            self.actual = self.force_change
        if self.actual != expected or self.closing:
            raise HomeAssistantError("Changed just before write")
        direction = {up: UP, down: DOWN}[target]
        assert self.actual in (direction, IDLE)
        self.pulses.append(target)
        self.pulse_sent.set()
        if not self.ignore:
            self.actual = direction if self.actual == IDLE else IDLE


class CoverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(
            patch.multiple(
                cover, _POLL_INTERVAL=0.005, _REVERSE_PAUSE=0.05, _CONFIRM_TIMEOUT=0.3
            )
        )
        self.hub = FakeHub()
        self.entries = pair()
        self.blind = self.build()

    def build(self):
        return cover.SimaticCover(self.hub, self.entries["blind"], self.entries)

    async def start(self, action):
        task = asyncio.create_task(action())
        await asyncio.wait_for(self.hub.pulse_sent.wait(), timeout=1)
        return task

    async def test_no_invented_end_position(self):
        self.assertIsNone(self.blind.state)
        self.assertTrue(self.blind.available)
        self.assertIsNone(self.blind.current_cover_position)
        self.assertIsNone(self.blind.is_closed)
        self.assertEqual(self.blind.supported_features, 11)
        self.hub.cached = UP
        self.assertEqual(self.blind.state, "opening")
        self.hub.cached = DOWN
        self.assertEqual(self.blind.state, "closing")
        self.hub.cached = IDLE
        self.assertIsNone(self.blind.state)

    async def test_legacy_switches_remain_valid(self):
        self.entries["up"] = subentry(
            "up",
            "switch",
            db_number=1,
            start_offset=2,
            bit_offset=0,
            sensor_db_number=0,
            sensor_start_offset=3,
            sensor_bit_offset=0,
        )
        self.assertTrue(self.build().available)

    async def test_orphan_never_operates(self):
        del self.entries["down"]
        blind = self.build()
        self.assertFalse(blind.available)
        with self.assertRaises(HomeAssistantError):
            await blind.async_open_cover()
        self.assertFalse(self.hub.pulses)

    async def test_shared_motion_bit_never_drives_or_stops_a_group(self):
        self.entries["floor"] = subentry(
            "floor",
            "switch",
            db_number=2,
            start_offset=0,
            bit_offset=0,
            sensor_db_number=0,
            sensor_start_offset=3,
            sensor_bit_offset=1,
        )
        self.hub.actual = self.hub.cached = DOWN
        for down_id in ("down", "floor"):
            self.entries["blind"] = subentry(
                "blind", "cover", up_id="up", down_id=down_id
            )
            blind = self.build()
            self.assertFalse(blind.available)
            for action in (
                blind.async_open_cover,
                blind.async_close_cover,
                blind.async_stop_cover,
            ):
                with self.assertRaises(HomeAssistantError):
                    await action()
        self.assertFalse(self.hub.pulses)

    async def test_shared_signals_on_another_drive_do_not_disable_this_one(self):
        for db in (2, 3):
            key = f"switch{db}"
            self.entries[key] = subentry(
                key,
                "switch",
                db_number=db,
                start_offset=0,
                bit_offset=0,
                sensor_start_offset=3,
                sensor_bit_offset=6,
            )
        self.assertTrue(self.build().available)

    async def test_quarantined_direction_disables_cover(self):
        self.hub.invalid.add("up")
        self.assertFalse(self.blind.available)
        with self.assertRaises(HomeAssistantError):
            await self.blind.async_close_cover()
        self.assertFalse(self.hub.pulses)

    async def test_inconsistent_or_missing_feedback(self):
        for pair in (BOTH, (True, None), (None, None)):
            self.hub.actual = self.hub.cached = pair
            self.assertFalse(self.blind.available)
            self.assertIsNone(self.blind.state)
            for action in (
                self.blind.async_open_cover,
                self.blind.async_close_cover,
                self.blind.async_stop_cover,
            ):
                with self.assertRaises(HomeAssistantError):
                    await action()
        self.assertFalse(self.hub.pulses)

    async def test_read_error_no_write(self):
        self.hub.cached = UP
        self.hub.fail_read = True
        with self.assertRaises(HomeAssistantError):
            await self.blind.async_stop_cover()
        self.assertFalse(self.hub.pulses)

    async def test_actions_read_fresh_feedback_and_do_not_repeat(self):
        self.hub.cached = UP
        await self.blind.async_stop_cover()
        self.assertFalse(self.hub.pulses)
        for method in (self.blind.async_open_cover, self.blind.async_close_cover):
            await method()
            await method()
            await self.blind.async_stop_cover()
            await self.blind.async_stop_cover()
        self.assertEqual(self.hub.pulses, ["up", "up", "down", "down"])

    async def test_toggle_only_stops(self):
        with self.assertRaises(ServiceValidationError):
            await self.blind.async_toggle()
        self.hub.actual = DOWN
        await self.blind.async_toggle()
        self.assertEqual(self.hub.pulses, ["down"])

    async def test_reverse_waits_for_confirmed_stop(self):
        self.hub.actual = UP
        task = await self.start(self.blind.async_close_cover)
        self.assertEqual(self.hub.actual, IDLE)
        self.assertEqual(self.hub.pulses, ["up"])
        await task
        self.assertEqual(self.hub.pulses, ["up", "down"])
        self.assertEqual(self.hub.actual, DOWN)

    async def test_separate_stop_then_close_waits_for_reversal(self):
        loop = asyncio.get_running_loop()
        await self.blind.async_open_cover()
        stopped = loop.time()
        await self.blind.async_stop_cover()
        self.assertEqual(self.hub.actual, IDLE)
        await self.blind.async_close_cover()
        self.assertGreaterEqual(loop.time() - stopped, cover._REVERSE_PAUSE)
        self.assertEqual(self.hub.pulses, ["up", "up", "down"])

    async def test_only_remaining_pause_after_separate_stop(self):
        # Advance the clock without yielding to a real timer. After 30 ms of
        # idle time a fresh command owes only 20 ms of the 50 ms interval.
        loop = asyncio.get_running_loop()
        self.blind.hass = SimpleNamespace(loop=loop)
        self.hub.actual = UP
        with patch.object(loop, "time", return_value=100.0) as clock:
            await self.blind.async_stop_cover()
            clock.return_value += 0.03

            async def advance(seconds):
                self.assertEqual(self.hub.pulses, ["up"])
                self.assertGreater(seconds, 0)
                self.assertLess(clock.return_value, 100.06)
                clock.return_value += seconds

            with patch.object(cover.asyncio, "sleep", advance):
                await self.blind.async_close_cover()
            self.assertAlmostEqual(clock.return_value, 100.05)
        self.assertEqual(self.hub.pulses, ["up", "down"])

    async def test_stop_cancels_pending_close_after_separate_stop(self):
        self.hub.actual = UP
        await self.blind.async_stop_cover()
        close = asyncio.create_task(self.blind.async_close_cover())
        await asyncio.sleep(0)
        await self.blind.async_stop_cover()
        await close
        self.assertEqual(self.hub.pulses, ["up"])
        self.assertEqual(self.hub.actual, IDLE)

    async def test_observed_wall_stop_preserves_reversal_pause(self):
        loop = asyncio.get_running_loop()
        self.blind.hass = SimpleNamespace(loop=loop)
        self.hub.actual = self.hub.cached = UP
        self.blind._sample()
        self.hub.actual = self.hub.cached = IDLE
        stopped = loop.time()
        self.blind._sample()
        await self.blind.async_close_cover()
        self.assertGreaterEqual(loop.time() - stopped, cover._REVERSE_PAUSE)
        self.assertEqual(self.hub.pulses, ["down"])

    async def test_stop_during_pause_cancels_reversal(self):
        self.hub.actual = DOWN
        task = await self.start(self.blind.async_open_cover)
        await self.blind.async_stop_cover()
        await task
        self.assertEqual(self.hub.pulses, ["down"])
        self.assertEqual(self.hub.actual, IDLE)

    async def test_foreign_movement_cancels_reversal(self):
        self.hub.actual = UP
        task = await self.start(self.blind.async_close_cover)
        self.hub.actual = DOWN
        with self.assertRaises(HomeAssistantError):
            await task
        self.assertEqual(self.hub.pulses, ["up"])

    async def test_stop_before_start_reaches_hub(self):
        self.hub.release.clear()
        start = asyncio.create_task(self.blind.async_open_cover())
        await asyncio.wait_for(self.hub.waiting.wait(), timeout=1)
        stop = asyncio.create_task(self.blind.async_stop_cover())
        await asyncio.sleep(0)
        self.hub.release.set()
        with self.assertRaises(HomeAssistantError):
            await start
        await stop
        self.assertFalse(self.hub.pulses)

    async def test_stop_during_delayed_start(self):
        self.hub.ignore = True
        start = await self.start(self.blind.async_open_cover)
        stop = asyncio.create_task(self.blind.async_stop_cover())
        await asyncio.sleep(0)
        self.hub.actual = UP
        self.hub.ignore = False
        await asyncio.gather(start, stop)
        self.assertEqual(self.hub.pulses, ["up", "up"])
        self.assertEqual(self.hub.actual, IDLE)

    async def test_stop_during_delayed_stop_is_coalesced(self):
        self.hub.actual = UP
        self.hub.ignore = True
        reverse = await self.start(self.blind.async_close_cover)
        stop = asyncio.create_task(self.blind.async_stop_cover())
        await asyncio.sleep(0)
        self.hub.actual = IDLE
        await asyncio.gather(reverse, stop)
        self.assertEqual(self.hub.pulses, ["up"])

    async def test_no_repeat_when_start_or_stop_unconfirmed(self):
        with patch.object(cover, "_CONFIRM_TIMEOUT", 0):
            self.hub.ignore = True
            for actual in (IDLE, DOWN):
                self.hub.actual = actual
                with self.assertRaises(HomeAssistantError) as raised:
                    await self.blind.async_open_cover()
                self.assertEqual(raised.exception.translation_key, "cover_timeout")
        self.assertEqual(self.hub.pulses, ["up", "down"])

    async def test_duplicate_start_and_competing_direction(self):
        self.hub.ignore = True
        first = await self.start(self.blind.async_open_cover)
        second = asyncio.create_task(self.blind.async_open_cover())
        await asyncio.sleep(0)
        with self.assertRaises(HomeAssistantError):
            await self.blind.async_close_cover()
        self.hub.actual = UP
        await asyncio.gather(first, second)
        self.assertEqual(self.hub.pulses, ["up"])

    async def test_change_at_write_rejected(self):
        self.hub.force_change = DOWN
        with self.assertRaises(HomeAssistantError):
            await self.blind.async_open_cover()
        self.assertFalse(self.hub.pulses)

    async def test_service_cancel_invalidates_waiting_executor_guard(self):
        self.hub.release.clear()
        start = asyncio.create_task(self.blind.async_open_cover())
        await asyncio.wait_for(self.hub.waiting.wait(), timeout=1)
        guard = self.hub.last_start_guard
        self.assertFalse(guard.is_set())
        start.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await start
        self.assertTrue(guard.is_set())
        self.hub.release.set()
        await self.blind.async_close_cover()
        self.assertTrue(guard.is_set())
        self.assertEqual(self.hub.pulses, ["down"])

    async def test_raw_buttons_reserved_only_during_command(self):
        self.hub.actual = UP
        task = await self.start(self.blind.async_close_cover)
        self.assertEqual(self.hub.reserved, {"up", "down"})
        await self.blind.async_stop_cover()
        await task
        self.assertFalse(self.hub.reserved)
        self.hub.fail_read = True
        with self.assertRaises(HomeAssistantError):
            await self.blind.async_open_cover()
        self.assertFalse(self.hub.reserved)

    async def test_active_raw_switch_prevents_interleaving(self):
        self.hub.reserved.add("down")
        with self.assertRaises(HomeAssistantError):
            await self.blind.async_open_cover()
        self.assertFalse(self.hub.pulses)
        self.assertEqual(self.hub.reserved, {"down"})

    async def test_unload_during_reversal(self):
        self.hub.actual = UP
        task = await self.start(self.blind.async_close_cover)
        self.hub.closing = True
        with self.assertRaises(HomeAssistantError):
            await task
        self.assertEqual(self.hub.pulses, ["up"])


class TargetHub(FakeHub):
    """Control the gap between deciding to send and the final write guard."""

    writable = True
    reload_pending = False
    endpoint = ("127.0.0.1", 0, 2)

    def __init__(self):
        super().__init__()
        self.channels = {
            sid: SimpleNamespace(control=(1, 2, i), feedback=(0, 3, i), pulse_ms=100)
            for i, sid in enumerate(("up", "down"))
        }
        self.watch = None

    @asynccontextmanager
    async def target_operation(self):
        yield

    def watch_target(self, up, down, callback):
        assert self.watch is None
        self.watch = callback
        return lambda: setattr(self, "watch", None)


class TargetRaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.object(cover.SimaticCover, "async_write_ha_state"))
        self.hub = TargetHub()
        entries = pair()
        entries["blind"] = subentry(
            "blind",
            "cover",
            up_id="up",
            down_id="down",
            estimate_position=True,
            height_cm=200,
            travel_up_s=5,
            travel_down_s=5,
            delay_up_s=0.5,
            target_position_enabled=True,
        )
        self.blind = cover.SimaticCover(self.hub, entries["blind"], entries)
        self.blind.hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            async_create_task=lambda coro, name: asyncio.create_task(coro, name=name),
        )
        self.blind._estimate.calibrate(20)
        self.blind._sample()
        self.addCleanup(self.blind._removed)

    def observe(self, direction):
        self.hub.actual = self.hub.cached = direction
        self.blind._sample()

    async def blocked_pulse(self, coro):
        self.hub.waiting.clear()
        self.hub.release.clear()
        task = asyncio.create_task(coro)
        await asyncio.wait_for(self.hub.waiting.wait(), timeout=1)
        return task

    async def test_observed_wall_restart_before_timed_write(self):
        await self.blind.async_set_cover_position(position=74)
        goal = self.blind._goal
        # A wall stop and restart occur while the final stop is queued.
        stop = await self.blocked_pulse(self.blind._stop_goal(goal))
        self.observe(IDLE)
        self.observe(UP)
        self.hub.release.set()
        with self.assertRaises(HomeAssistantError):
            await stop
        self.assertEqual(self.hub.pulses, ["up"])
        self.assertIsNone(self.hub.watch)
        self.assertTrue(goal.timer.cancelled())

    async def test_estimate_lost_during_reversal_stop_forbids_restart(self):
        await self.blind.async_set_cover_position(position=74)
        pulse = self.hub.async_direction_pulse

        async def late_stop(*args, **kwargs):
            await pulse(*args, **kwargs)
            if self.hub.actual == IDLE:
                # The stop is confirmed after a gap longer than the model permits.
                self.blind._estimate._last -= 5
                self.observe(IDLE)

        self.hub.async_direction_pulse = late_stop
        with (
            patch.object(cover, "_REVERSE_PAUSE", 0),
            self.assertRaises(HomeAssistantError),
        ):
            await self.blind.async_set_cover_position(position=5)
        self.assertEqual(self.hub.pulses, ["up", "up"])
        self.assertEqual(self.hub.actual, IDLE)
        self.assertIsNone(self.blind.current_cover_position)
        self.assertIsNone(self.hub.watch)

    async def test_target_clears_only_after_final_idle_confirmation(self):
        await self.blind.async_set_cover_position(position=74)
        goal = self.blind._goal
        entered = asyncio.Event()
        release = asyncio.Event()
        read = self.hub.async_directions

        async def hold_final_read(up, down):
            if self.hub.actual == IDLE:
                # The hub publishes a fresh sample before _pulse's final read.
                self.observe(IDLE)
                entered.set()
                await release.wait()
            return await read(up, down)

        self.hub.async_directions = hold_final_read
        stop = asyncio.create_task(self.blind._stop_goal(goal))
        await asyncio.wait_for(entered.wait(), timeout=1)
        self.assertIs(self.blind._goal, goal)
        release.set()
        await stop
        self.assertIsNone(self.blind._goal)
        await self.blind.async_set_estimated_position(60)
        self.assertEqual(self.blind.current_cover_position, 60)

    async def test_wall_trip_before_start_write(self):
        start = await self.blocked_pulse(
            self.blind.async_set_cover_position(position=75)
        )
        self.observe(DOWN)
        self.observe(IDLE)
        self.hub.release.set()
        with self.assertRaises(HomeAssistantError):
            await start
        self.assertFalse(self.hub.pulses)

    async def test_manual_ui_during_start_write(self):
        start = await self.blocked_pulse(
            self.blind.async_set_cover_position(position=75)
        )
        with self.assertRaises(HomeAssistantError):
            await self.blind.async_close_cover()
        self.hub.release.set()
        with self.assertRaises(HomeAssistantError):
            await start
        self.assertFalse(self.hub.pulses)

    async def test_superseded_callback_cannot_stop_new_target(self):
        await self.blind.async_set_cover_position(position=50)
        old = self.blind._goal
        await self.blind.async_set_cover_position(position=80)
        await self.blind._finish_goal(old)
        self.assertTrue(old.timer.cancelled())
        self.assertEqual(self.hub.pulses, ["up"])
        self.assertEqual(self.blind.extra_state_attributes["target_position"], 80)

    async def test_unload_before_write_invalidates_guard(self):
        await self.blind.async_set_cover_position(position=74)
        stop = await self.blocked_pulse(self.blind._stop_goal(self.blind._goal))
        self.blind._removed()
        self.hub.release.set()
        with self.assertRaises(HomeAssistantError):
            await stop
        self.assertEqual(self.hub.pulses, ["up"])
        self.assertIsNone(self.hub.watch)

    async def test_unconfirmed_stop_is_never_replayed(self):
        await self.blind.async_set_cover_position(position=55)
        goal = self.blind._goal
        self.hub.ignore = True
        with (
            patch.object(cover, "_CONFIRM_TIMEOUT", 0),
            self.assertLogs(cover._LOGGER, "ERROR"),
        ):
            await self.blind._finish_goal(goal)
        await self.blind._finish_goal(goal)
        self.assertEqual(self.hub.pulses, ["up", "up"])
        self.assertIsNone(self.blind._goal)
        self.assertIsNone(self.hub.watch)

    async def test_shorter_than_pulse_is_rejected(self):
        with self.assertRaises(HomeAssistantError) as raised:
            await self.blind.async_set_cover_position(position=21)
        self.assertEqual(raised.exception.translation_key, "target_too_close")
        self.assertFalse(self.hub.pulses)

    async def test_invalid_goal_makes_no_write(self):
        for bad in (-1, 101, 2.4, True, None, "20"):
            with self.assertRaises(ServiceValidationError):
                await self.blind.async_set_cover_position(position=bad)
        self.assertFalse(self.hub.pulses)

    def use_external_source(self):
        sensor = cover.ExternalPosition(
            {
                "position_entity": "sensor.opening",
                "position_closed": 0,
                "position_open": 100,
            }
        )
        sensor._hass = self.blind.hass
        sensor._active = True
        sensor._until = self.blind.hass.loop.time() + 10
        sensor._value = 20
        self.blind._sensor = sensor
        self.blind._estimate = None
        return sensor

    async def test_sensor_loss_before_write_stays_cancelled_after_recovery(self):
        sensor = self.use_external_source()
        start = await self.blocked_pulse(
            self.blind.async_set_cover_position(position=75)
        )
        for value in (None, 21):
            sensor._value = value
            self.blind._external_update()
        self.hub.release.set()
        with self.assertRaises(HomeAssistantError):
            await start
        self.assertFalse(self.hub.pulses)
        self.assertIsNone(self.hub.watch)

    async def test_wait_for_serial_connection_does_not_consume_sensor_runtime(self):
        sensor = self.use_external_source()
        sensor._timeout = 1
        sensor._runtime = 2
        loop = asyncio.get_running_loop()
        now = loop.time()
        self.blind.hass.loop = SimpleNamespace(time=lambda: now, call_at=loop.call_at)
        start = await self.blocked_pulse(
            self.blind.async_set_cover_position(position=75)
        )
        # Simulate another channel owning the connection for longer than both
        # time limits. Reports still arrive while our start pulse is waiting.
        now += 5
        sensor._value = 20.1
        self.blind._external_update()
        self.hub.release.set()
        await start
        trip = self.blind._goal.trip
        self.assertEqual(trip.deadline, now + 1)
        now += 0.8
        sensor._value = 27
        self.blind._external_update()
        self.assertEqual(trip.deadline, now + 1)
        now += 0.6
        sensor._value = 43
        self.blind._external_update()
        self.assertAlmostEqual(trip.deadline, now + 0.6)
        self.assertEqual(self.hub.pulses, ["up"])
        await self.blind.async_stop_cover()

    async def test_sensor_crossing_before_start_confirmation_stops_once(self):
        sensor = self.use_external_source()
        pulse = self.hub.async_direction_pulse

        async def cross_during_pulse(*args, **kwargs):
            await pulse(*args, **kwargs)
            if self.hub.actual == UP:
                sensor._value = 77
                self.blind._external_update()

        self.hub.async_direction_pulse = cross_during_pulse
        await self.blind.async_set_cover_position(position=75)
        async with asyncio.timeout(1):
            while self.hub.watch:
                await asyncio.sleep(0.01)
        self.assertEqual(self.hub.pulses, ["up", "up"])
        self.assertEqual(self.blind.current_cover_position, 77)
        self.assertIsNone(self.blind._goal)

    async def test_sensor_loss_after_write_but_before_confirmation_stops_once(self):
        sensor = self.use_external_source()
        pulse = self.hub.async_direction_pulse

        async def change_during_pulse(*args, **kwargs):
            await pulse(*args, **kwargs)
            if self.hub.actual == UP:
                for value in (None, 21):
                    sensor._value = value
                    self.blind._external_update()

        self.hub.async_direction_pulse = change_during_pulse
        with self.assertLogs(cover._LOGGER, "WARNING"):
            await self.blind.async_set_cover_position(position=75)
            async with asyncio.timeout(1):
                while self.hub.watch:
                    await asyncio.sleep(0.01)
        self.assertEqual(self.hub.pulses, ["up", "up"])
        self.assertEqual(self.hub.actual, IDLE)
        self.assertIsNone(self.blind._goal)


if __name__ == "__main__":
    unittest.main(verbosity=2)
