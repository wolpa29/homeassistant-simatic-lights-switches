# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""One serial S7 connection and one shared polling cycle per config entry."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
from time import monotonic
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_CONFIRM_TIMEOUT,
    CONF_INVERT_FEEDBACK,
    CONF_OFF_CONTROL,
    DEFAULT_CONFIRM_TIMEOUT,
    DOMAIN,
    FORCE_READ_ONLY,
)
from .transport import (
    Address,
    ByteKey,
    Channel,
    ControlBusy,
    ItemReadError,
    Snapshot,
    StatusChanged,
    Transport,
    WriteUncertain,
    connect,
    disconnect,
    read_groups,
)
from .validation import (
    control_address,
    control_addresses,
    device_mode,
    direction_ids,
    endpoint,
    sensor_area,
    validate_cover,
    validate_device,
)

_LOGGER = logging.getLogger(__name__)
CONFIRM_TIMEOUT = DEFAULT_CONFIRM_TIMEOUT
_TARGET_SCAN_S = 0.2


def probe_connection(data: Mapping[str, Any]) -> None:
    """Test the endpoint without reading or writing process data."""
    disconnect(connect(data))


def _error(key: str) -> HomeAssistantError:
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key)


def _channel(sub: ConfigSubentry) -> Channel:
    kind, data = sub.subentry_type, sub.data
    validate_device(kind, data)
    control = Address(*control_address(data))
    mode = "pulse" if kind == "button" else device_mode(kind, data)
    feedback = None
    if kind != "button" and "sensor_bit_offset" in data:
        db = 0 if sensor_area(kind, data) == "pa" else data["sensor_db_number"]
        feedback = Address(db, data["sensor_start_offset"], data["sensor_bit_offset"])
    elif mode == "level":
        feedback = control
    return Channel(
        control,
        feedback,
        mode,
        data.get("pulse_ms", 10 if kind == "light" else 100),
        off_control=Address(*control_address(data[CONF_OFF_CONTROL]))
        if mode == "separate"
        else None,
        invert_feedback=data.get(CONF_INVERT_FEEDBACK, False),
        confirm_timeout=data.get(CONF_CONFIRM_TIMEOUT),
    )


class SimaticHub:
    """Only periodic or explicit reads may reconnect. Commands are never replayed."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self._settings = entry.data
        self._write_mode = (
            "read_only" if FORCE_READ_ONLY else entry.data.get("write_mode", "byte")
        )
        self.endpoint = endpoint(entry.data)
        self._transport: Transport | None = None
        self._next_connect = 0.0
        self._backoff = 1
        self.closing = False
        # The async gate keeps waiting HA calls out of the executor. The thread
        # lock also protects existing consumers using hub.lock and hub.client.
        self._gate = asyncio.Lock()
        self.lock = threading.Lock()
        self._manual_refresh: asyncio.Task | None = None
        self._active: dict[str, tuple[bool | None, asyncio.Task]] = {}
        self._reserved: set[str] = set()
        self._unconfirmed: dict[str, bool] = {}
        self.invalid: set[str] = set()
        self.channels: dict[str, Channel] = {}
        self._motion_listeners: set[Callable[[], None]] = set()
        self._manual_listeners: dict[str, Callable[[], None]] = {}
        self._watchers: dict[Callable[[], None], Address] = {}
        self._watch_timer: asyncio.TimerHandle | None = None
        self._watch_running = False
        self._timed_operations = 0
        self._settled = asyncio.Event()
        self._settled.set()
        self.reload_pending = False
        self._parse(entry.subentries)
        self._groups = read_groups(
            ch.feedback for ch in self.channels.values() if ch.feedback is not None
        )
        self.coordinator = DataUpdateCoordinator[Snapshot](
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"PLC Control for S7 {entry.title}",
            update_interval=timedelta(seconds=1),
            update_method=self._poll,
            always_update=False,
        )

    @property
    def writable(self) -> bool:
        return self._write_mode != "read_only"

    def _parse(self, subs: Mapping[str, ConfigSubentry]) -> None:
        """Quarantine bad persisted addresses rather than writing to a guessed bit."""
        owners: dict[tuple[int, int, int], str] = {}
        for uid, sub in subs.items():
            for control in control_addresses(sub):
                if control in owners:
                    self.invalid.update((uid, owners[control]))
                owners[control] = uid
        for uid, sub in subs.items():
            try:
                if uid in self.invalid:
                    continue
                if sub.subentry_type != "cover":
                    self.channels[uid] = _channel(sub)
                    continue
                validate_cover(sub.data, subs, uid)
                if sub.data.get("cover_source") == "direct":
                    ids = direction_ids(uid, sub.data)
                    if any(sid in subs for sid in ids):
                        raise ValueError("invalid_pair")
                    for sid, key in zip(ids, ("up", "down"), strict=True):
                        d = sub.data[key]
                        self.channels[sid] = Channel(
                            Address(*control_address(d)),
                            Address(
                                0, d["sensor_start_offset"], d["sensor_bit_offset"]
                            ),
                            "pulse",
                            d["pulse_ms"],
                        )
            except ValueError as err:
                _LOGGER.error(
                    "Invalid S7 PLC configuration for %s: %s", sub.title, err
                )
                self.invalid.add(uid)
        for uid in self.invalid:
            self.channels.pop(uid, None)
            _LOGGER.error(
                "S7 PLC entry %s disabled. Check addresses and references",
                subs[uid].title,
            )

    @property
    def client(self):
        """Compatibility access for local readers, only under self.lock."""
        if self._transport is None or self.closing:
            raise ConnectionError("S7 PLC offline")
        return self._transport.client

    def _disconnect(self) -> None:
        if self._transport is not None:
            disconnect(self._transport.client)
            self._transport = None

    def _execute[T](self, operation: Callable[[Transport], T], poll: bool) -> T:
        """One uninterrupted transaction, including both edges of a pulse."""
        with self.lock:
            if self.closing:
                raise _error("connection_lost")
            if self._transport is None and (
                not poll or monotonic() < self._next_connect
            ):
                raise _error("connection_lost")
            try:
                if self._transport is None:
                    self._transport = Transport(
                        connect(self._settings),
                        self._write_mode,
                    )
                if not self._transport.client.get_connected():
                    raise ConnectionError("S7 socket closed")
                result = operation(self._transport)
            except (ControlBusy, StatusChanged, ItemReadError):
                raise
            except Exception:
                self._disconnect()
                self._next_connect = monotonic() + self._backoff
                self._backoff = min(self._backoff * 2, 30)
                raise
            if poll:
                self._backoff = 1
            return result

    async def _io[T](
        self, operation: Callable[[Transport], T], *, poll: bool = False
    ) -> T:
        async with self._gate:
            if self.closing:
                raise _error("connection_lost")
            if not poll and not self.coordinator.last_update_success:
                raise _error("connection_lost")
            try:
                return await self.hass.async_add_executor_job(
                    self._execute, operation, poll
                )
            except ControlBusy as err:
                raise _error("control_busy") from err
            except StatusChanged as err:
                raise _error("status_changed") from err
            except ItemReadError as err:
                # Scans split bad ranges themselves. A direct read identifies
                # exactly one byte, so other timed covers keep their stop timers.
                self._publish_byte(err.key, None)
                _LOGGER.warning(
                    "S7 PLC rejected DB/PA byte %s: %s", err.key, err.__cause__
                )
                raise _error("invalid_device") from err
            except Exception as err:
                if poll:
                    raise UpdateFailed(f"S7 PLC offline: {err}") from err
                self.coordinator.async_set_update_error(err.__cause__ or err)
                key = (
                    "write_failed" if isinstance(err, WriteUncertain) else "read_failed"
                )
                raise _error(key) from err

    def listen_motion(self, update: Callable[[], None]) -> Callable[[], None]:
        """Notify estimators even when the PA byte stays constant during travel."""
        self._motion_listeners.add(update)
        return lambda: self._motion_listeners.discard(update)

    def listen_manual(
        self, pair: tuple[str, str], cancel: Callable[[], None]
    ) -> Callable[[], None]:
        """A linked HA switch takes priority even before the next PA change."""
        for uid in pair:
            self._manual_listeners[uid] = cancel

        def remove() -> None:
            for uid in pair:
                self._manual_listeners.pop(uid, None)

        return remove

    @asynccontextmanager
    async def target_operation(self):
        """Keep config edits from reloading the hub in a start/stop sequence."""
        self._timed_operations += 1
        self._settled.clear()
        try:
            yield
        finally:
            self._timed_operations -= 1
            self._update_settled()

    def _update_settled(self) -> None:
        if self._timed_operations or self._watchers or self._active or self._reserved:
            self._settled.clear()
        else:
            self._settled.set()

    async def async_wait_for_targets(self) -> None:
        while not self.closing and not self._settled.is_set():
            await self._settled.wait()

    def watch_target(
        self, up: str, down: str, update: Callable[[], None]
    ) -> Callable[[], None]:
        """One short-lived scan for all moving targets, independent of DB polling."""
        self._watchers[update] = self._pair(up, down)[0]
        self._settled.clear()
        self._schedule_watch()

        def remove() -> None:
            self._watchers.pop(update, None)
            self._update_settled()
            if not self._watchers and self._watch_timer is not None:
                self._watch_timer.cancel()
                self._watch_timer = None

        return remove

    def _schedule_watch(self) -> None:
        if self._watchers and not (
            self.closing or self._watch_running or self._watch_timer
        ):
            self._watch_timer = self.hass.loop.call_later(
                _TARGET_SCAN_S, self._watch_due
            )

    def _watch_due(self) -> None:
        self._watch_timer = None
        if self.closing or not self._watchers:
            return
        self._watch_running = True
        self.hass.async_create_background_task(
            self._watch_targets(), "S7 PLC blind feedback"
        )

    async def _watch_targets(self) -> None:
        """Only scan the PA bytes for active goals. Never reconnect for this read."""
        try:
            if self.closing or not self._watchers:
                return
            watched = dict(self._watchers)
            groups = read_groups(watched.values())
            sample = await self._io(lambda io: io.scan(groups))
            if self.closing:
                return
            old = self.coordinator.data
            if any(old.get(key) != value for key, value in sample.items()):
                self.coordinator.data = {**old, **sample}
                self.coordinator.async_update_listeners()
            else:
                for update in watched:
                    if update in self._watchers:
                        update()
        except HomeAssistantError:
            # _io marks the coordinator unavailable. Its listeners drop the goals.
            if not self.closing:
                _LOGGER.warning("Lost motion feedback during a timed blind movement")
        finally:
            self._watch_running = False
            self._schedule_watch()

    async def _poll(self) -> Snapshot:
        result = await self._io(lambda io: io.scan(self._groups), poll=True)
        old = self.coordinator.data or {}
        # A late acknowledgement counts even if a wall switch subsequently
        # changes the light again before HA receives its next command.
        for uid, expected in tuple(self._unconfirmed.items()):
            channel = self.channels[uid]
            feedback = channel.feedback
            if (
                feedback
                and (byte := result.get(feedback.key)) is not None
                and channel.decode_feedback(byte) == expected
            ):
                del self._unconfirmed[uid]
        # The coordinator already notifies all entities when a value changes or
        # communication recovers. Unchanged scans only need to tick moving blinds.
        if self.coordinator.last_update_success and result == old:
            for update in tuple(self._motion_listeners):
                update()
        for key, value in result.items():
            if value is None and (key not in old or old[key] is not None):
                _LOGGER.warning("No S7 PLC feedback for DB/PA byte %s", key)
            elif value is not None and key in old and old[key] is None:
                _LOGGER.info("S7 PLC feedback recovered for DB/PA byte %s", key)
        return result

    async def async_refresh(self) -> None:
        """Coalesce simultaneous update_entity calls without a stale cooldown."""
        if self._manual_refresh is None or self._manual_refresh.done():
            self._manual_refresh = self.hass.async_create_task(
                self.coordinator.async_refresh()
            )
        await asyncio.shield(self._manual_refresh)

    def status(self, uid: str) -> bool | None:
        """Never expose measurements retained by HA after a failed poll."""
        channel = self.channels.get(uid)
        if (
            not channel
            or not channel.feedback
            or not self.coordinator.last_update_success
        ):
            return None
        value = (self.coordinator.data or {}).get(channel.feedback.key)
        return channel.decode_feedback(value) if value is not None else None

    def _get(self, uid: str) -> Channel:
        if uid not in self.channels:
            raise _error("invalid_device")
        return self.channels[uid]

    def _publish_byte(self, key: ByteKey, value: int | None) -> None:
        # Do not postpone the regular poll of *other* addresses on each cover read.
        data = self.coordinator.data
        if not self.closing and (key not in data or data[key] != value):
            self.coordinator.data = {**data, key: value}
            self.coordinator.async_update_listeners()

    async def _read_byte(self, address: Address) -> int:
        value = await self._io(lambda io: io.read(*address.key)[0])
        self._publish_byte(address.key, value)
        return value

    async def async_command(self, uid: str, target: bool | None) -> None:
        """Serialize per output until feedback arrives, without blocking other outputs."""
        if self._write_mode == "read_only":
            raise _error("read_only")
        channel = self._get(uid)
        if uid in self._reserved:
            raise _error("control_busy")
        if uid in self._active:
            previous, task = self._active[uid]
            if previous != target or target is None or channel.mode == "pulse":
                raise _error("control_busy")
            await asyncio.shield(task)
            return
        if self.closing:
            raise _error("connection_lost")
        if cancel_goal := self._manual_listeners.get(uid):
            cancel_goal()
        cancel_start = threading.Event()
        task = self.hass.async_create_task(
            self._command(uid, channel, target, cancel_start),
            f"S7 PLC command {uid}",
            eager_start=False,
        )
        self._active[uid] = (target, task)
        self._update_settled()
        # A cancelled service must not interrupt a pulse or forget its confirmation.
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancel_start.set()
            raise

    async def _command(
        self,
        uid: str,
        channel: Channel,
        target: bool | None,
        cancel_start: threading.Event,
    ) -> None:
        try:
            feedback = channel.feedback
            if uid in self._unconfirmed and feedback:
                actual = channel.decode_feedback(await self._read_byte(feedback))
                # The shared scan may have confirmed it while this read waited.
                if uid in self._unconfirmed and actual != self._unconfirmed[uid]:
                    raise _error("no_feedback")
                self._unconfirmed.pop(uid, None)
            if target is None:
                if channel.mode == "pulse":
                    target = True
                elif feedback is not None:
                    target = not channel.decode_feedback(
                        await self._read_byte(feedback)
                    )
                else:
                    raise _error("invalid_device")
            try:
                sent = await self._io(
                    lambda io: io.command(channel, target, cancel_start=cancel_start)
                )
            except HomeAssistantError as err:
                if channel.checked_pulse and err.translation_key == "write_failed":
                    self._unconfirmed[uid] = target
                raise
            if sent and channel.checked_pulse:
                self._unconfirmed[uid] = target
            if feedback is None:
                return
            deadline = monotonic() + (channel.confirm_timeout or CONFIRM_TIMEOUT)
            while True:
                actual = channel.decode_feedback(await self._read_byte(feedback))
                if channel.mode == "pulse" or actual == target:
                    self._unconfirmed.pop(uid, None)
                    return
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise _error("no_feedback")
                await asyncio.sleep(min(0.1, remaining))
        finally:
            self._active.pop(uid, None)
            self._update_settled()

    @contextmanager
    def reserve_directions(self, up_id: str, down_id: str):
        """Do not interleave raw HA commands with a cover reversal or stop."""
        if self._write_mode == "read_only":
            raise _error("read_only")
        self._pair(up_id, down_id)
        pair = {up_id, down_id}
        if self._reserved.intersection(pair) or pair.intersection(self._active):
            raise _error("control_busy")
        self._reserved.update(pair)
        self._update_settled()
        try:
            yield
        finally:
            self._reserved.difference_update(pair)
            self._update_settled()

    def _pair(self, up_id: str, down_id: str) -> tuple[Address, Address]:
        up, down = self._get(up_id), self._get(down_id)
        a, b = up.feedback, down.feedback
        if (
            not a
            or not b
            or a.db
            or a.key != b.key
            or a == b
            or up.mode != "pulse"
            or down.mode != "pulse"
        ):
            raise _error("invalid_device")
        return a, b

    async def async_directions(self, up_id: str, down_id: str) -> tuple[bool, bool]:
        up, down = self._pair(up_id, down_id)
        byte = await self._read_byte(up)
        return up.decode(byte), down.decode(byte)

    async def async_direction_pulse(
        self,
        up_id: str,
        down_id: str,
        target_id: str,
        expected: tuple[bool, bool],
        *,
        cancel_start: asyncio.Event | threading.Event | None = None,
    ) -> None:
        if self._write_mode == "read_only":
            raise _error("read_only")
        up, down = self._pair(up_id, down_id)
        if target_id not in (up_id, down_id) or (
            any(expected) and expected != (target_id == up_id, target_id == down_id)
        ):
            raise _error("invalid_device")
        channel = self._get(target_id)
        await self._io(
            lambda io: io.command(channel, True, (up, down, expected), cancel_start)
        )
        await self._read_byte(up)

    async def async_close(self) -> None:
        """Reject queued operations, allow an already-started pulse to finish."""
        self.closing = True
        for cancel in set(self._manual_listeners.values()):
            cancel()
        if self._watch_timer is not None:
            self._watch_timer.cancel()
            self._watch_timer = None
        self._watchers.clear()
        self._settled.set()
        async with self._gate:
            await self.hass.async_add_executor_job(self._close)

    def _close(self) -> None:
        with self.lock:
            self._disconnect()
