# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Regression cases for interrupted transactions and the hub lifecycle."""

import asyncio
import socket
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if {iface for _, iface in socket.if_nameindex()} != {"lo"} or any(
    Path("/config").iterdir()
):
    raise SystemExit("Run via tests/run.sh inside the network-isolated container.")

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from snap7 import Area
from snap7.error import S7ProtocolError

from custom_components.simatic import hub as integration
from custom_components.simatic.transport import (
    Address,
    Channel,
    ControlBusy,
    ItemReadError,
    StatusChanged,
    Transport,
    WriteUncertain,
    read_groups,
)
from custom_components.simatic.validation import validate_connection, validate_device


class Client:
    def __init__(self):
        self.online = True
        self.db = bytearray(256)
        self.pa = bytearray(16)
        self.events = []
        self.failure = None
        self.ack = True
        self.started = threading.Event()
        self.block = False
        self.ready = threading.Event()

    def get_connected(self):
        return self.online

    def disconnect(self):
        self.online = False
        self.events.append("disconnect")

    def read_area(self, area, db, start, size):
        assert self.online and area == Area.PA and db == 0
        return self.pa[start : start + size]

    def db_read(self, db, start, size):
        assert self.online and db > 0
        if self.failure == "read":
            raise OSError("TEST offline")
        if self.failure == "address" and start <= 2 < start + size:
            raise S7ProtocolError("Read operation failed: Invalid address (0x05)")
        if self.failure == "frame":
            raise S7ProtocolError("Read response size mismatch")
        if self.failure == "short":
            return bytearray()
        return self.db[start : start + size]

    def db_write(self, db, start, data):
        assert self.online
        self.events.append(data[0])
        if self.failure == "release" and not data[0]:
            raise OSError("TEST lost release")
        self.db[start] = data[0]
        if data[0]:
            self.started.set()
            if self.block:
                assert self.ready.wait(timeout=4)
        elif self.ack:
            self.db[1] ^= 1

    def write_area(self, *args):
        self.events.append("bit")
        raise S7ProtocolError("TEST bit unsupported")


class TransportTest(unittest.TestCase):
    def setUp(self):
        self.client = Client()
        self.io = Transport(self.client, "byte")
        self.channel = Channel(Address(1, 0, 0), None, "pulse", 10)

    def test_group_only_adjacent_bytes(self):
        fields = [Address(1, i, 0) for i in range(66)] + [
            Address(1, 0, 7),
            Address(0, 0, 0),
            Address(1, 70, 0),
            Address(2, 0, 0),
        ]
        self.assertEqual(
            read_groups(fields),
            [(0, 0, 1), (1, 0, 64), (1, 64, 2), (1, 70, 1), (2, 0, 1)],
        )
        self.assertEqual(read_groups([]), [])

    def test_64_statuses_need_two_reads(self):
        points = [
            Address(bank, byte, bit)
            for bank in (0, 1)
            for byte in range(4)
            for bit in range(8)
        ]
        with patch.object(self.io, "read", wraps=self.io.read) as read:
            self.io.scan(read_groups(points))
        self.assertEqual(len(points), 64)
        self.assertEqual(read.call_count, 2)

    def test_invalid_byte_does_not_hide_other_entities(self):
        self.client.failure = "address"
        result = self.io.scan([(1, 1, 3), (0, 2, 1)])
        self.assertEqual(result, {(1, 1): 0, (1, 2): None, (1, 3): 0, (0, 2): 0})

    def test_command_isolates_only_confirmed_item_errors(self):
        for code in ("0x03", "0x05", "0x0a", "0x11"):
            error = S7ProtocolError(f"Read operation failed: Item rejected ({code})")
            with (
                self.subTest(code=code),
                patch.object(self.client, "db_read", side_effect=error),
            ):
                with self.assertRaises(ItemReadError) as err:
                    self.io.command(self.channel, True)
                self.assertEqual(err.exception.key, (1, 0))
                self.assertIs(err.exception.__cause__, error)
                self.client.online = False
                with self.assertRaises(S7ProtocolError):
                    self.io.command(self.channel, True)
                self.client.online = True
        error = S7ProtocolError("Read operation failed: Unknown error (0x06)")
        with (
            patch.object(self.client, "db_read", side_effect=error),
            self.assertRaises(S7ProtocolError),
        ):
            self.io.command(self.channel, True)
        self.assertFalse(self.client.events)

    def test_guard_error_identifies_pa_instead_of_command_db(self):
        guard = (Address(0, 7, 5), Address(0, 7, 4), (False, False))
        error = S7ProtocolError("Read operation failed: Invalid address (0x05)")
        with (
            patch.object(self.client, "read_area", side_effect=error),
            self.assertRaises(ItemReadError) as err,
        ):
            self.io.command(self.channel, True, guard)
        self.assertEqual(err.exception.key, (0, 7))
        self.assertFalse(self.client.events)

    def test_malformed_packet_is_not_treated_as_address_failure(self):
        self.client.failure = "frame"
        with self.assertRaises(S7ProtocolError):
            self.io.scan([(1, 1, 3)])

    def test_short_read_never_synthesizes_zero(self):
        self.client.failure = "short"
        with self.assertRaises(ConnectionError):
            self.io.command(self.channel, False)
        self.assertFalse(self.client.events)

    def test_existing_high_preserved(self):
        self.client.db[0] = 1
        with self.assertRaises(ControlBusy):
            self.io.command(self.channel, True)
        self.assertFalse(self.client.events)

    def test_bit_mode_never_falls_back_to_byte(self):
        with self.assertRaises(WriteUncertain):
            Transport(self.client, "bit").command(self.channel, False)
        self.assertEqual(self.client.events, ["bit"])

    def test_no_write_to_pa(self):
        with self.assertRaises(WriteUncertain):
            self.io.command(Channel(Address(0, 0, 0), None, "pulse", 10), True)
        self.assertFalse(self.client.events)

    def test_cancelled_and_contradictory_direction(self):
        guard = (Address(0, 2, 0), Address(0, 2, 1), (False, False))
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(StatusChanged):
            self.io.command(self.channel, True, guard, cancel)
        self.client.pa[2] = 3
        with self.assertRaises(StatusChanged):
            self.io.command(self.channel, True, guard)
        self.assertFalse(self.client.events)

    def test_address_limits_and_legacy_data(self):
        validate_connection(
            {"host": "localhost", "rack": 0, "slot": 2, "lib": "/obsolete"}
        )
        for rack, slot in ((8, 2), (0, 32), (0, -1), (False, 0)):
            with self.assertRaises(ValueError):
                validate_connection({"host": "localhost", "rack": rack, "slot": slot})
        base = {"name": "Test", "db_number": 1, "start_offset": 0, "bit_offset": 0}
        for changes in (
            {"db_number": 0},
            {"bit_offset": 8},
            {"bit_offset": -1},
            {"start_offset": 2**21},
            {"pulse_ms": 0},
            {"mode": "toggle"},
            {"sensor_area": "pa", "sensor_bit_offset": 0},
        ):
            with self.assertRaises(ValueError):
                validate_device("switch", base | changes)
        validate_device("switch", base | {"sensor_db_number": 0})
        validate_device(
            "light",
            base
            | {
                "mode": "toggle",
                "sensor_area": "pa",
                "sensor_start_offset": 2,
                "sensor_bit_offset": 1,
            },
        )


def sub(bit=0, **extra):
    return SimpleNamespace(
        title="Lamp",
        subentry_type="light",
        data={
            "name": "Lamp",
            "db_number": 1,
            "start_offset": 0,
            "bit_offset": bit,
            "sensor_db_number": 1,
            "sensor_start_offset": 1,
            "sensor_bit_offset": 0,
        }
        | extra,
    )


class HubTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = Client()
        self.hass = HomeAssistant("/config")
        self.entry = SimpleNamespace(
            title="Simatic",
            async_on_unload=lambda cb: None,
            data={"host": "127.0.0.1", "rack": 0, "slot": 2},
            subentries={"lamp": sub(), "other": sub(1, mode="pulse")},
        )

        def connect(_):
            self.client.online = True
            return self.client

        self.connect = self.enterContext(
            patch.object(integration, "connect", side_effect=connect)
        )
        self.hub = integration.SimaticHub(self.hass, self.entry)
        self.addAsyncCleanup(self.hub.async_close)
        await self.hub.async_refresh()

    async def test_invalid_or_duplicate_persisted_channels_do_not_write(self):
        self.entry.subentries = {"x": sub(), "y": sub(), "bad": sub(8)}
        hub = integration.SimaticHub(self.hass, self.entry)
        self.assertEqual(hub.invalid, {"x", "y", "bad"})
        for uid in hub.invalid:
            with self.assertRaises(HomeAssistantError):
                await hub.async_command(uid, True)
        self.assertFalse(self.client.events)

    async def test_same_target_coalesced_until_delayed_ack(self):
        self.client.ack = False
        first = asyncio.create_task(self.hub.async_command("lamp", True))
        await asyncio.sleep(0.06)
        second = asyncio.create_task(self.hub.async_command("lamp", True))
        await asyncio.sleep(0.06)
        self.client.db[1] = 1
        await asyncio.gather(first, second)
        self.assertEqual(self.client.events, [1, 0])
        self.assertIs(self.hub.status("lamp"), True)

    async def test_unconfirmed_toggle_requires_new_feedback(self):
        self.client.ack = False
        with patch.object(integration, "CONFIRM_TIMEOUT", 0.02):
            for _ in range(2):
                with self.assertRaises(HomeAssistantError) as err:
                    await self.hub.async_command("lamp", True)
                self.assertEqual(err.exception.translation_key, "no_feedback")
        self.client.db[1] = 1
        await self.hub.async_command("lamp", True)
        self.assertEqual(self.client.events, [1, 0])

    async def test_late_poll_ack_followed_by_wall_change_releases_only_that_guard(self):
        self.client.ack = False
        with (
            patch.object(integration, "CONFIRM_TIMEOUT", 0),
            self.assertRaises(HomeAssistantError),
        ):
            await self.hub.async_command("lamp", True)
        await self.hub.async_refresh()
        with self.assertRaises(HomeAssistantError):
            await self.hub.async_command("lamp", True)
        self.client.db[1] = 1
        await self.hub.async_refresh()
        self.client.db[1] = 0
        await self.hub.async_refresh()
        self.assertEqual(self.client.events, [1, 0])
        self.client.ack = True
        await self.hub.async_command("lamp", True)
        self.assertEqual(self.client.events, [1, 0, 1, 0])

    async def test_read_failure_before_command_does_not_lock_target(self):
        self.client.failure = "read"
        with self.assertRaises(HomeAssistantError) as err:
            await self.hub.async_command("lamp", True)
        self.assertEqual(err.exception.translation_key, "read_failed")
        self.client.failure = None
        self.hub._next_connect = 0
        await self.hub.async_refresh()
        await self.hub.async_command("lamp", True)
        self.assertEqual(self.client.events, ["disconnect", 1, 0])

    async def test_bad_control_byte_keeps_other_status_and_session(self):
        error = S7ProtocolError("Read operation failed: Invalid address (0x05)")
        with (
            patch.object(self.client, "db_read", side_effect=error),
            self.assertRaises(HomeAssistantError) as err,
        ):
            await self.hub.async_command("other", True)
        self.assertEqual(err.exception.translation_key, "invalid_device")
        self.assertIsNone(self.hub.coordinator.data[1, 0])
        self.assertIs(self.hub.status("lamp"), False)
        self.assertFalse(self.client.events)
        self.assertIs(self.hub.client, self.client)
        await self.hub.async_command("lamp", True)
        self.assertEqual(self.client.events, [1, 0])
        self.assertEqual(self.connect.call_count, 1)

    async def test_item_error_during_release_is_uncertain_and_disconnects(self):
        error = S7ProtocolError("Read operation failed: Invalid address (0x05)")
        with (
            patch.object(self.client, "db_read", side_effect=[bytearray(1), error]),
            self.assertRaises(HomeAssistantError) as err,
        ):
            await self.hub.async_command("other", True)
        self.assertEqual(err.exception.translation_key, "write_failed")
        self.assertFalse(self.hub.coordinator.last_update_success)
        self.assertEqual(self.client.events, [2, "disconnect"])
        self.assertEqual(self.connect.call_count, 1)

    async def test_offline_backoff_and_no_queued_writes(self):
        self.client.failure = "read"
        with patch.object(integration, "monotonic", return_value=100) as clock:
            await self.hub.async_refresh()
            self.assertIsNone(self.hub.status("lamp"))
            await self.hub.async_refresh()
            self.assertEqual(self.connect.call_count, 1)
            clock.return_value = 101
            await self.hub.async_refresh()
            clock.return_value = 102
            await self.hub.async_refresh()
            self.assertEqual(self.connect.call_count, 2)
            with self.assertRaises(HomeAssistantError):
                await self.hub.async_command("other", True)
            self.client.failure = None
            clock.return_value = 103
            await self.hub.async_refresh()
            self.assertEqual(self.connect.call_count, 3)
            self.assertIs(self.hub.status("lamp"), False)
            self.assertEqual(self.client.events, ["disconnect", "disconnect"])

    async def test_unload_drains_pulse_and_rejects_next(self):
        self.client.block = True
        call = asyncio.create_task(self.hub.async_command("lamp", True))
        self.assertTrue(await asyncio.to_thread(self.client.started.wait, 1))
        closing = asyncio.create_task(self.hub.async_close())
        await asyncio.sleep(0)
        with self.assertRaises(HomeAssistantError):
            await self.hub.async_command("other", True)
        self.client.ready.set()
        await closing
        await asyncio.gather(call, return_exceptions=True)
        self.assertEqual(self.client.events, [1, 0, "disconnect"])

    async def test_cancelling_caller_does_not_cancel_falling_edge(self):
        self.client.block = True
        call = asyncio.create_task(self.hub.async_command("lamp", True))
        self.assertTrue(await asyncio.to_thread(self.client.started.wait, 1))
        call.cancel()
        self.client.ready.set()
        with self.assertRaises(asyncio.CancelledError):
            await call
        await self.hass.async_block_till_done()
        self.assertEqual(self.client.events, [1, 0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
