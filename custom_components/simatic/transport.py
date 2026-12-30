# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Blocking S7 operations. Only called in the executor under the hub lock."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from time import sleep
from typing import Any, NamedTuple

import snap7
from snap7 import Area, WordLen
from snap7.error import S7ProtocolError

_LOGGER = logging.getLogger(__name__)

# A DB number of zero denotes PA here. A command always uses a nonzero DB.
type ByteKey = tuple[int, int]
type Snapshot = dict[ByteKey, int | None]
type ReadGroup = tuple[int, int, int]  # DB, first byte, size


class Address(NamedTuple):
    """Bit address. Status can be in PA or DB, control can only be in DB."""

    db: int
    byte: int
    bit: int

    @property
    def key(self) -> ByteKey:
        return (self.db, self.byte)

    def decode(self, value: int) -> bool:
        return bool(value & (1 << self.bit))


@dataclass(frozen=True, slots=True)
class Channel:
    control: Address
    feedback: Address | None
    mode: str
    pulse_ms: int
    off_control: Address | None = None
    invert_feedback: bool = False
    confirm_timeout: float | None = None

    @property
    def checked_pulse(self) -> bool:
        return self.mode in ("toggle", "separate")

    def decode_feedback(self, value: int) -> bool:
        """Only invert the observed bit, never the control bits or shared byte."""
        if self.feedback is None:
            raise StatusChanged
        return self.feedback.decode(value) != self.invert_feedback


class ControlBusy(Exception):
    """An existing pulse must not be cleared or extended."""


class StatusChanged(Exception):
    """A guarded command lost its precondition."""


class ItemReadError(Exception):
    """The connected PLC rejected this byte or range, not the session."""

    def __init__(self, db: int, start: int) -> None:
        self.key = (db, start)
        super().__init__(db, start)


class WriteUncertain(Exception):
    """A write has been attempted, but the result is not known."""


def read_groups(addresses: Iterable[Address]) -> list[ReadGroup]:
    """Merge up to 64 consecutive bytes, without reading holes or crossing DBs."""
    groups: list[ReadGroup] = []
    for db, byte in sorted({a.key for a in addresses}):
        if groups:
            previous_db, start, size = groups[-1]
            if db == previous_db and byte == start + size and size < 64:
                groups[-1] = db, start, size + 1
                continue
        groups.append((db, byte, 1))
    return groups


def connect(data: Mapping[str, Any]) -> snap7.client.Client:
    """One connection, no library-level replay. Snap7 bounds socket timeouts."""
    client = snap7.client.Client()
    try:
        client.connect(data["host"], data["rack"], data["slot"])
        if not client.get_connected():
            raise ConnectionError("S7 connection was not established")
        return client
    except Exception:
        disconnect(client)
        raise


def disconnect(client: snap7.client.Client) -> None:
    try:
        client.disconnect()
    except Exception:
        _LOGGER.warning("Error closing S7 connection", exc_info=True)


class Transport:
    """A single connected client. Transport never reconnects or retries writes."""

    def __init__(self, client: snap7.client.Client, write_mode: str) -> None:
        self.client = client
        self.write_mode = write_mode

    def read(self, db: int, start: int, size: int = 1) -> bytearray:
        try:
            if db:
                data = self.client.db_read(db, start, size)
            else:
                data = self.client.read_area(Area.PA, 0, start, size)
        except S7ProtocolError as err:
            # Snap7 3.9.1 reports item errors as text. Never interpret a
            # broken frame, lost packet or stale response as a bad address.
            if (
                str(err).startswith("Read operation failed:")
                and str(err).endswith(("(0x03)", "(0x05)", "(0x0a)", "(0x11)"))
                and self.client.get_connected()
            ):
                raise ItemReadError(db, start) from err
            raise
        if len(data) != size:
            raise ConnectionError("Incomplete S7 read")
        return data

    def scan(self, groups: list[ReadGroup]) -> Snapshot:
        """Isolate an invalid address. A lost connection aborts the entire scan."""
        result: Snapshot = {}
        for db, start, length in groups:
            try:
                block = self.read(db, start, length)
            except ItemReadError:
                if length > 1:
                    # An item in the requested group may be out of range.
                    result.update(
                        self.scan([(db, i, 1) for i in range(start, start + length)])
                    )
                else:
                    result[db, start] = None
            else:
                result.update(((db, start + i), value) for i, value in enumerate(block))
        return result

    def _write(self, addr: Address, previous: int, value: bool) -> None:
        if addr.db <= 0:
            raise ValueError("Only DB control addresses can be written")
        if self.write_mode == "bit":
            # Never silently fall back to a byte write after an unconfirmed bit write.
            result = self.client.write_area(
                Area.DB,
                addr.db,
                addr.byte * 8 + addr.bit,
                bytearray([value]),
                WordLen.Bit,
            )
        elif self.write_mode == "byte":
            mask = 1 << addr.bit
            updated = previous | mask if value else previous & ~mask
            result = self.client.db_write(addr.db, addr.byte, bytearray([updated]))
        else:
            raise ValueError("Invalid write mode")
        if result not in (0, None):
            raise OSError(f"Unexpected S7 write result: {result}")

    def command(
        self,
        channel: Channel,
        target: bool,
        guard: tuple[Address, Address, tuple[bool, bool]] | None = None,
        cancel_start=None,
    ) -> bool:
        """Check feedback and execute at most one command, with the lock held."""
        addr = channel.control
        if channel.checked_pulse:
            feedback = channel.feedback
            if feedback is None:
                raise StatusChanged
            if channel.decode_feedback(self.read(*feedback.key)[0]) == target:
                return False
        opposite = None
        if channel.mode == "separate":
            off = channel.off_control
            if off is None or off == addr:
                raise StatusChanged
            addr, opposite = (addr, off) if target else (off, addr)
            # A previous pulse on either command may still be held. Do not
            # release it or issue a competing command, even across DBs.
            if opposite.key != addr.key and opposite.decode(
                self.read(*opposite.key)[0]
            ):
                raise ControlBusy
        if guard is not None:
            up, down, expected = guard
            if up.key != down.key or all(expected):
                raise StatusChanged
            actual = self.read(*up.key)[0]
            if (up.decode(actual), down.decode(actual)) != expected:
                raise StatusChanged

        current = self.read(*addr.key)[0]
        if (
            opposite is not None
            and opposite.key == addr.key
            and opposite.decode(current)
        ):
            raise ControlBusy
        if cancel_start is not None and cancel_start.is_set():
            raise StatusChanged
        if channel.mode == "level":
            if addr.decode(current) == target:
                return False
            try:
                self._write(addr, current, target)
            except Exception as err:
                raise WriteUncertain from err
            return True
        if addr.decode(current):
            # Also protects across restarts following an interrupted pulse.
            raise ControlBusy
        try:
            self._write(addr, current, True)
            sleep(channel.pulse_ms / 1000)
            # Re-read even on classic PLCs: other bits may have changed during sleep.
            # On lost acknowledgement never reconnect to emit a delayed falling edge.
            latest = self.read(*addr.key)[0]
            if addr.decode(latest):
                self._write(addr, latest, False)
        except Exception as err:
            raise WriteUncertain from err
        return True
