# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Use the integration's actual Snap7 client against a loopback-only server."""

import asyncio
import socket
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if {iface for _, iface in socket.if_nameindex()} != {"lo"} or any(
    Path("/config").iterdir()
):
    raise SystemExit("Run via tests/run.sh inside the network-isolated container.")

import snap7
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.simatic.hub import SimaticHub
from custom_components.simatic.transport import (
    Address,
    Channel,
    ControlBusy,
    Transport,
    connect,
)

HOST = "127.0.0.1"
PORT = 1102
CONFIG = {"host": HOST, "rack": 0, "slot": 2}
assert snap7.__version__ == "3.9.1"


class LoopbackClient(snap7.client.Client):
    """Keep the real protocol and socket, using an unprivileged test port."""

    def connect(self, address, rack, slot, tcp_port=102):
        assert address == HOST and tcp_port == 102
        return super().connect(address, rack, slot, PORT)


class Server(snap7.Server):
    def _handle_client(self, client_socket, address):
        self.peer = client_socket
        super()._handle_client(client_socket, address)


class PLCData(bytearray):
    """Disturb a byte after the command reaches the simulated PLC."""

    def __init__(self, server):
        super().__init__(8)
        self.server = server
        self.mode = None
        self.writes = []

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        if isinstance(key, slice) and key.start == 0:
            self.writes.append(self[0])
            if self.mode == "other" and self[0] & 1:
                self[0] |= 128
                self.mode = None
            if self.mode == "drop" and self[0] & 1:
                self.mode = None
                self.server.peer.shutdown(socket.SHUT_RDWR)


class S7Test(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.object(snap7.client, "Client", LoopbackClient))
        cls.server = Server(log=False)
        cls.db = PLCData(cls.server)
        cls.pa = bytearray(8)
        cls.server.register_area(snap7.SrvArea.DB, 1, cls.db)
        cls.server.register_area(snap7.SrvArea.PA, 0, cls.pa)
        cls.server.start_to(HOST, PORT)
        cls.addClassCleanup(cls.server.stop)

    def setUp(self):
        self.db[0] = 0
        self.db.writes.clear()

    def test_db_and_pa_are_distinct(self):
        client = connect(CONFIG)
        self.addCleanup(client.disconnect)
        self.db[1], self.pa[1] = 4, 16
        io = Transport(client, "byte")
        self.assertEqual(io.scan([(0, 1, 1), (1, 1, 1)]), {(0, 1): 16, (1, 1): 4})

    def test_neighbor_written_during_pulse(self):
        client = connect(CONFIG)
        self.addCleanup(client.disconnect)
        self.db.mode = "other"
        io = Transport(client, "byte")
        io.command(Channel(Address(1, 0, 0), None, "pulse", 10), True)
        self.assertEqual(self.db.writes, [1, 128])
        self.assertEqual(self.db[0], 128)

    def test_paired_commands_in_one_byte_with_inverted_feedback(self):
        client = connect(CONFIG)
        self.addCleanup(client.disconnect)
        io = Transport(client, "byte")
        # Example used in the documentation, with a pre-existing neighbor.
        pair = Channel(
            Address(1, 0, 5),
            Address(1, 4, 5),
            "separate",
            10,
            off_control=Address(1, 0, 6),
            invert_feedback=True,
        )
        self.db[0], self.db[4] = 4, 32
        self.assertTrue(io.command(pair, True))
        self.db[4] = 0
        self.assertFalse(io.command(pair, True))
        self.assertTrue(io.command(pair, False))
        self.assertEqual(self.db.writes, [36, 4, 68, 4])
        for held, requested in [(32, False), (64, True), (64, False), (32, True)]:
            with self.subTest(held=held, requested=requested):
                self.db[0], self.db[4] = 4 | held, 32 if requested else 0
                with self.assertRaises(ControlBusy):
                    io.command(pair, requested)
                self.assertEqual(self.db[0], 4 | held)
        self.assertEqual(len(self.db.writes), 4)

    def test_bit_mode_all_offsets_and_nonzero_byte(self):
        client = connect(CONFIG)
        self.addCleanup(client.disconnect)
        io = Transport(client, "bit")
        for bit in range(8):
            with self.subTest(bit=bit):
                self.db[3] = 0
                point = Channel(Address(1, 3, bit), None, "level", 10)
                io.command(point, True)
                self.assertEqual(self.db[3], 1 << bit)
                neighbor = 1 << ((bit + 1) % 8)
                self.db[3] |= neighbor
                io.command(point, False)
                self.assertEqual(self.db[3], neighbor)

    async def test_lost_ack_recovery_does_not_clear_or_repeat(self):
        # A first write is accepted but the acknowledgement never arrives.
        sub = SimpleNamespace(
            subentry_type="switch",
            title="Test",
            data={
                "name": "Test",
                "db_number": 1,
                "start_offset": 0,
                "bit_offset": 0,
                "sensor_start_offset": 1,
                "sensor_bit_offset": 0,
            },
        )
        entry = SimpleNamespace(
            data=CONFIG,
            title=HOST,
            async_on_unload=lambda cb: None,
            subentries={"cmd": sub},
        )
        hass = HomeAssistant("/config")
        hub = SimaticHub(hass, entry)
        self.addAsyncCleanup(hub.async_close)
        self.pa[1] = 0
        await hub.async_refresh()
        self.assertIs(hub.status("cmd"), False)
        original = hub.client
        self.db.mode = "drop"
        with self.assertRaises(HomeAssistantError) as error:
            await hub.async_command("cmd", True)
        self.assertEqual(error.exception.translation_key, "write_failed")
        self.assertFalse(hub.coordinator.last_update_success)
        self.assertIsNone(hub.status("cmd"))
        self.pa[1] = 1
        await asyncio.sleep(1.1)
        await hub.async_refresh()
        self.assertIsNot(hub.client, original)
        self.assertIs(hub.status("cmd"), True)
        self.assertEqual(self.db.writes, [1])
        with self.assertRaises(HomeAssistantError) as error:
            await hub.async_command("cmd", True)
        self.assertEqual(error.exception.translation_key, "control_busy")
        self.assertEqual(self.db.writes, [1])
        self.assertEqual(self.db[0], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
