# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Native blinds with either private pulse channels or linked switches."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.components.cover import (
    ATTR_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from .const import DOMAIN, SUBENTRY_TYPE_COVER
from .entity import SimaticEntity
from .external import ExternalPosition, SensorTrip
from .position import PositionEstimator
from .validation import direction_ids, validate_cover

if TYPE_CHECKING:
    from .hub import SimaticHub

# Stop must reach the entity even while a reversal is waiting for feedback.
PARALLEL_UPDATES = 0

_IDLE = (False, False)
_UP = (True, False)
_DOWN = (False, True)
_CONFIRM_TIMEOUT = 2.5
_REVERSE_PAUSE = 1.0
_POLL_INTERVAL = 0.1
_LOGGER = logging.getLogger(__name__)
type Direction = tuple[bool, bool]


@dataclass(slots=True)
class _Goal:
    """Ownership of one observed motion. No target is saved across reloads."""

    position: int
    direction: Direction
    unwatch: Callable[[], None]
    timer: asyncio.TimerHandle | None = None
    trip: SensorTrip | None = None
    finishing: bool = False


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[SimaticHub],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Keep the original switches, including their entity IDs, intact."""
    for subentry in entry.subentries.values():
        if subentry.subentry_type == SUBENTRY_TYPE_COVER:
            async_add_entities(
                [SimaticCover(entry.runtime_data, subentry, entry.subentries)],
                config_subentry_id=subentry.subentry_id,
            )


def _error(key: str) -> HomeAssistantError:
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key)


class SimaticCover(SimaticEntity, CoverEntity, RestoreEntity):
    """Stop by pulsing the active direction again, as on the wall controller."""

    _attr_device_class = CoverDeviceClass.BLIND
    _attr_supported_features = (
        CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE | CoverEntityFeature.STOP
    )

    def __init__(
        self,
        hub: SimaticHub,
        subentry: ConfigSubentry,
        subentries: Mapping[str, ConfigSubentry],
    ) -> None:
        super().__init__(hub, subentry)
        self._stop = asyncio.Event()
        self._done: asyncio.Event | None = None
        self._target = _IDLE
        self._last_direction = _IDLE
        self._stopped_at: float | None = None
        self._goal: _Goal | None = None
        self._goal_lock = asyncio.Lock()
        self._manual_epoch = 0
        self._request = 0
        self._target_enabled = False
        self._expected: Direction | None = None
        self._changed = threading.Event()
        self._cancel_start = threading.Event()
        self._estimate: PositionEstimator | None = None
        self._sensor: ExternalPosition | None = None
        self._pending_position: int | None = None
        self._starting_trip: SensorTrip | None = None
        self._signature: list[Any] = []
        self._up = self._down = ""
        try:
            validate_cover(subentry.data, subentries, subentry.subentry_id)
        except ValueError:
            # One of the linked switches may have been deleted. Never guess a
            # replacement from a name, entity ID or PLC address.
            self._configured = False
        else:
            self._configured = True
            data = subentry.data
            self._up, self._down = direction_ids(subentry.subentry_id, data)
            if subentry.subentry_id in hub.invalid:
                return
            self._target_enabled = (
                data.get("target_position_enabled", False) and hub.writable
            )
            if self._target_enabled:
                self._attr_supported_features |= CoverEntityFeature.SET_POSITION
            if "position_entity" in data:
                self._sensor = ExternalPosition(data)
            elif data.get("estimate_position"):
                self._estimate = PositionEstimator(data)
                # Reuse a resting estimate only for the same endpoint, wiring and
                # timing. Changing the room or flipping directions needs a new origin.
                self._signature = [
                    subentry.subentry_id,
                    *hub.endpoint,
                    data["height_cm"],
                    data["travel_up_s"],
                    data["travel_down_s"],
                    data["delay_up_s"],
                ]
                for uid in (self._up, self._down):
                    if uid in hub.channels:
                        channel = hub.channels[uid]
                        self._signature.extend(
                            [uid, *channel.control, *channel.feedback]
                        )
                # Preserve Beta 4 references when both new delays are zero.
                delays = [data.get("delay_start_s", 0), data.get("delay_down_s", 0)]
                if any(delays):
                    self._signature.extend(delays)

    @property
    def extra_restore_state_data(self) -> RestoredExtraData | None:
        estimate = self._estimate
        if (
            not estimate
            or estimate.moving
            or estimate.percent is None
            or self._done is not None
            or self._goal is not None
        ):
            return None
        return RestoredExtraData(
            {"wiring": self._signature, "percent": estimate.percent}
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self.available:
            self._remember_motion((bool(self.is_opening), bool(self.is_closing)))
        if self._target_enabled:
            self.async_on_remove(
                self.hub.listen_manual((self._up, self._down), self._override)
            )
            self.async_on_remove(self._removed)
        if self._sensor is not None:
            self.async_on_remove(self._sensor.listen(self.hass, self._external_update))
            return
        if self._estimate is None:
            return
        self.async_on_remove(self.hub.listen_motion(self._tick_motion))
        stored = await self.async_get_last_extra_data()
        self._sample()
        if stored and self.available and not self._estimate.moving:
            previous = stored.as_dict()
            if previous.get("wiring") == self._signature:
                try:
                    self._estimate.calibrate(previous.get("percent"))
                except ValueError:
                    # Invalid restore data must not prevent manual control.
                    pass

    @callback
    def _remember_motion(self, pair: Direction) -> None:
        """A separate stop, including an observed wall stop, starts the same pause."""
        if pair != _IDLE:
            self._last_direction = pair
            self._stopped_at = None
        elif self._last_direction != _IDLE and self._stopped_at is None:
            self._stopped_at = asyncio.get_running_loop().time()

    @callback
    def _sample(self) -> None:
        direction = None
        if self.available:
            direction = (
                "up" if self.is_opening else "down" if self.is_closing else "idle"
            )
            self._remember_motion((direction == "up", direction == "down"))
        if self._estimate is None and self._sensor is None:
            return
        if self._estimate is not None:
            self._estimate.sample(direction, self.hass.loop.time())
        lost_estimate = self._estimate is not None and self._estimate.percent is None
        if self._expected is not None and (
            lost_estimate
            or direction is None
            or (direction == "up", direction == "down") != self._expected
        ):
            # Latch even a short observed interruption until the executor has
            # checked its write guard. A later restart cannot rearm this pulse.
            self._changed.set()
            if self._expected == _IDLE or lost_estimate or direction is None:
                self._cancel_start.set()
        goal = self._goal
        if (
            goal is not None
            and direction == "idle"
            and self._expected == goal.direction
            and self._target == _IDLE
        ):
            # The first idle sample can arrive inside the pulse transaction.
            # The write guard above is already invalid. Keep the goal visible
            # until _stop_goal finishes the final read and releases the pair.
            return
        if goal is not None and (
            lost_estimate or direction != ("up" if goal.direction == _UP else "down")
        ):
            # A wall switch, missing feedback or an unexpected reversal wins.
            self._manual_epoch += 1
            self._clear_goal()

    @callback
    def _tick_motion(self) -> None:
        """Advance only on fresh successful scans, including wall-switch travel."""
        if self._estimate and self._estimate.moving and not self.hub.closing:
            before = self._estimate.height_cm, self._goal
            self._sample()
            if before != (self._estimate.height_cm, self._goal):
                self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._sample()
        super()._handle_coordinator_update()

    @property
    def current_cover_position(self) -> int | None:
        source = self._sensor or self._estimate
        if source is None or (value := source.percent) is None:
            return None
        # Do not advertise a numerical end position by rounding a partial stop.
        return max(1, min(99, round(value))) if 0 < value < 100 else int(value)

    @property
    def is_closed(self) -> bool | None:
        position = self.current_cover_position
        return None if position is None else position == 0

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        source = self._sensor or self._estimate
        if source is None:
            return None
        height = source.height_cm
        attributes: dict[str, Any] = {
            "position_source": "external" if self._sensor else "estimated",
            "opening_height_cm": round(height, 1) if height is not None else None,
        }
        if self._sensor:
            attributes["position_entity"] = self._sensor.entity_id
        if self._target_enabled:
            attributes["target_position"] = self._goal.position if self._goal else None
        return attributes

    async def async_set_estimated_position(self, position: float) -> None:
        """Reference this estimate from a known position. No actuator command."""
        if self._sensor is not None:
            raise _error("sensor_reference")
        if self._estimate is None:
            raise _error("position_disabled")
        if self._done is not None or self._goal is not None:
            raise _error("position_moving")
        motion = await self._read()
        if motion != _IDLE or self._done is not None or self._goal is not None:
            raise _error("position_moving")
        self._sample()
        if not self.available or self._estimate.moving:
            raise _error("position_moving")
        try:
            self._estimate.calibrate(position)
        except ValueError as exc:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_reference_value"
            ) from exc
        self.async_write_ha_state()

    def _ready(self) -> bool:
        return (
            self._configured
            and super().available
            and self._up not in self.hub.invalid
            and self._down not in self.hub.invalid
        )

    @property
    def available(self) -> bool:
        """Only publish motion from a consistent pair of output signals."""
        if not self._ready():
            return False
        up, down = self.hub.status(self._up), self.hub.status(self._down)
        return up is not None and down is not None and not (up and down)

    @property
    def is_opening(self) -> bool | None:
        return self.hub.status(self._up) if self.available else None

    @property
    def is_closing(self) -> bool | None:
        return self.hub.status(self._down) if self.available else None

    async def async_open_cover(self, **kwargs: Any) -> None:
        self._override()
        await self._drive(_UP)

    async def async_close_cover(self, **kwargs: Any) -> None:
        self._override()
        await self._drive(_DOWN)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        self._override()
        await self._drive(_IDLE)

    async def async_toggle(self, **kwargs: Any) -> None:
        """A toggle can stop a moving blind but cannot infer where to start."""
        self._override()
        await self._drive(_IDLE, toggle=True)

    @callback
    def _clear_goal(self) -> None:
        if (goal := self._goal) is not None:
            self._goal = None
            if goal.timer is not None:
                goal.timer.cancel()
            goal.unwatch()

    @callback
    def _removed(self) -> None:
        self._manual_epoch += 1
        self._stop.set()
        self._changed.set()
        self._cancel_start.set()
        self._clear_goal()

    @callback
    def _override(self) -> None:
        """A manual action invalidates pending requests as well as an armed timer."""
        self._manual_epoch += 1
        if self._expected is not None and self._target != _IDLE:
            # A conflicting UI command may itself be rejected as busy. Even
            # then a pending automatic start must never run without its timer.
            self._stop.set()
            self._cancel_start.set()
        if self._goal is not None:
            self._clear_goal()
            if not self.hub.closing:
                self.async_write_ha_state()

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Start or retarget one supervised trip. Never assign the estimate here."""
        if not self._target_enabled:
            raise _error("target_disabled")
        position = kwargs.get(ATTR_POSITION)
        if type(position) is not int or not 0 <= position <= 100:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_target_value"
            )
        self._request += 1
        request = self._request
        if self._expected is not None:
            # Do not let a superseded request start after the reversal pause.
            # If it already started, keep its timer until the next plan takes over.
            self._cancel_start.set()
        # A caller timeout cannot leave a just-started motor without its timer.
        task = self.hass.async_create_task(
            self._plan(position, request, self._manual_epoch),
            f"S7 PLC plan {self.entity_id}",
        )
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Do not start a still-queued request on behalf of a departed caller.
            # A confirmed leg keeps its stop timer even if the caller goes away.
            if self._request == request and not task.done():
                self._request += 1
                if self._expected is not None:
                    self._cancel_start.set()
            raise

    async def _plan(self, position: int, request: int, epoch: int) -> None:
        async with self._goal_lock, self.hub.target_operation():
            if epoch != self._manual_epoch or request != self._request:
                raise _error("target_cancelled")
            if self._done is not None or self.hub.reload_pending:
                raise _error("cover_busy")
            previous = self._goal
            current = await self._read()
            self._sample()
            if epoch != self._manual_epoch or request != self._request:
                raise _error("target_cancelled")
            if current != (previous.direction if previous else _IDLE):
                # Do not take over a manual movement from HA or the wall.
                raise _error("manual_motion" if previous is None else "cover_changed")
            estimate, sensor = self._estimate, self._sensor
            now = self.hass.loop.time()
            if previous and previous.finishing:
                raise _error("cover_busy")
            if sensor:
                start = sensor.percent
            else:
                assert estimate is not None
                start = estimate.projected_percent(now)
            if start is None:
                raise _error("sensor_invalid" if sensor else "target_unknown")
            if abs(position - start) <= 0.5 or position == self.current_cover_position:
                if previous:
                    await self._stop_goal(previous)
                return
            direction = _UP if position > start else _DOWN
            trip = previous.trip if previous else None
            if current != direction:
                # The pulse itself occupies the serial connection. Reject a
                # new leg shorter than a pulse or one confirmation interval.
                uid = self._up if direction == _UP else self._down
                minimum = max(_POLL_INTERVAL, self.hub.channels[uid].pulse_ms / 1000)
                if estimate and estimate.travel_seconds(start, position) < minimum:
                    if previous:
                        await self._stop_goal(previous)
                    raise _error("target_too_close")
                self._clear_goal()
                self._pending_position = position
                try:
                    await self._drive(direction, expected=current)
                    trip = self._starting_trip
                except (HomeAssistantError, asyncio.CancelledError):
                    if not self.hub.closing:
                        self.async_write_ha_state()
                    raise
                finally:
                    self._pending_position = None
                    self._starting_trip = None
                if self._manual_epoch != epoch or self.hub.closing:
                    raise _error("target_cancelled")
                self._sample()
            # In the same direction the original start, including any elapsed
            # delay, remains authoritative. Never pulse a running motor again.
            if not self.available or not (
                self.is_opening if direction == _UP else self.is_closing
            ):
                raise _error("target_failed")
            deadline = estimate.deadline(position) if estimate else None
            if estimate and deadline is None:
                raise _error("target_failed")
            self._clear_goal()
            goal = self._goal = _Goal(
                position,
                direction,
                self.hub.watch_target(self._up, self._down, self._tick_motion),
            )
            if sensor:
                # Retargeting must not reset either watchdog for an existing leg.
                assert trip is not None
                goal.trip = trip
                self._check_sensor(goal)
            else:
                assert deadline is not None
                goal.timer = self.hass.loop.call_at(deadline, self._goal_due, goal)
            self.async_write_ha_state()

    def _sensor_allows_start(self, direction: Direction) -> bool:
        """Check again after waiting for another movement to stop."""
        if self._sensor is None or self._pending_position is None:
            return True
        value = self._sensor.percent
        if value is None:
            return False
        return (self._pending_position - value) * (1 if direction == _UP else -1) > 0.5

    @callback
    def _external_update(self) -> None:
        if self.hub.closing:
            return
        if self._expected is not None and not self._sensor_allows_start(self._target):
            self._cancel_start.set()
        if self._starting_trip is not None:
            assert self._sensor and self._pending_position is not None
            if self._starting_trip.check(
                self.hass.loop.time(),
                self._sensor.percent,
                self._pending_position,
                self._target == _UP,
            ):
                self._cancel_start.set()
        if self._goal is not None:
            self._check_sensor(self._goal)
        self.async_write_ha_state()

    @callback
    def _check_sensor(self, goal: _Goal) -> None:
        """Stop on crossing the requested opening, a fault, or either watchdog."""
        if self._goal is not goal or goal.finishing or self.hub.closing:
            return
        assert self._sensor and goal.trip
        if goal.timer is not None:
            goal.timer.cancel()
        result = goal.trip.check(
            self.hass.loop.time(),
            self._sensor.percent,
            goal.position,
            goal.direction == _UP,
        )
        if result is None:
            goal.timer = self.hass.loop.call_at(
                goal.trip.deadline, self._check_sensor, goal
            )
            return
        if result != "reached":
            _LOGGER.warning(
                "%s: %s, verifying drive before stop", self.entity_id, result
            )
        self._goal_due(goal)

    @callback
    def _goal_due(self, goal: _Goal) -> None:
        if self._goal is goal and not self.hub.closing and not goal.finishing:
            goal.finishing = True
            self.hass.async_create_task(
                self._finish_goal(goal), f"S7 PLC stop {self.entity_id}"
            )

    async def _finish_goal(self, goal: _Goal) -> None:
        async with self._goal_lock:
            if self._goal is not goal or self.hub.closing:
                return
            try:
                async with self.hub.target_operation():
                    await self._stop_goal(goal)
            except HomeAssistantError as err:
                _LOGGER.error(
                    "%s: timed stop not confirmed (%s). Check the blind, no retry",
                    self.entity_id,
                    err.translation_key or type(err).__name__,
                )

    async def _stop_goal(self, goal: _Goal) -> None:
        """One guarded stop, never stop a new or opposite trip on a stale timer."""
        try:
            await self._drive(_IDLE, expected=goal.direction)
        finally:
            if self._goal is goal:
                self._clear_goal()
            if not self.hub.closing:
                self.async_write_ha_state()

    async def _read(self) -> tuple[bool, bool]:
        if not self._ready():
            raise _error("cover_unavailable")
        pair = await self.hub.async_directions(self._up, self._down)
        if self.hub.closing or pair not in (_IDLE, _UP, _DOWN):
            raise _error("cover_unavailable")
        self._remember_motion(pair)
        return pair

    async def _pulse(self, before: tuple[bool, bool], after: tuple[bool, bool]) -> None:
        """Send exactly one pulse, then only *read* until it is confirmed."""
        direction = before if after == _IDLE else after
        # The hub checks the pair again under the same lock as the write.
        guard = None
        if after != _IDLE:
            guard = self._cancel_start if self._expected is not None else self._stop
        elif self._expected == before:
            guard = self._changed
        await self.hub.async_direction_pulse(
            self._up,
            self._down,
            self._up if direction == _UP else self._down,
            before,
            cancel_start=guard,
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _CONFIRM_TIMEOUT
        while True:
            actual = await self._read()
            if actual == after:
                return
            if actual != before:
                raise _error("cover_changed")
            if loop.time() >= deadline:
                raise _error("cover_timeout")
            await asyncio.sleep(_POLL_INTERVAL)

    async def _wait_idle(self, stopped_at: float) -> None:
        """Monitor both outputs during the pause before a reversal."""
        loop = asyncio.get_running_loop()
        until = stopped_at + _REVERSE_PAUSE
        while (remaining := until - loop.time()) > 0 and not self._stop.is_set():
            await asyncio.sleep(min(_POLL_INTERVAL, remaining))
            if await self._read() != _IDLE or self._stopped_at != stopped_at:
                raise _error("cover_changed")

    async def _drive(
        self,
        target: Direction,
        *,
        toggle: bool = False,
        expected: Direction | None = None,
    ) -> None:
        if (done := self._done) is not None:
            if target == _IDLE:
                self._stop.set()
            elif self._target != target or self._stop.is_set():
                raise _error("cover_busy")
            # A second request observes the result of the running command.
            # Never enqueue a second pulse, even if the first one failed.
            await done.wait()
            if await self._read() != target:
                raise _error("cover_changed")
            return

        if not self._ready():
            raise _error("cover_unavailable")
        # No await between checking and publishing the in-flight command.
        # The raw switches stay usable outside the brief command sequence.
        with self.hub.reserve_directions(self._up, self._down):
            self._done = asyncio.Event()
            self._stop = asyncio.Event()
            self._target = target
            self._expected = expected
            self._cancel_start = threading.Event()
            self._changed = threading.Event()
            try:
                await self._move(target, toggle, expected)
            finally:
                # A cancelled executor job may still be waiting for the
                # transport lock. Invalidate this command's start permission.
                self._stop.set()
                self._changed.set()
                self._cancel_start.set()
                self._expected = None
                self._done.set()
                self._done = None

    async def _move(
        self, target: Direction, toggle: bool, expected: Direction | None
    ) -> None:
        current = await self._read()
        if expected is not None:
            self._sample()
            if (
                current != expected
                or self._changed.is_set()
                or (self._estimate is not None and self._estimate.percent is None)
            ):
                raise _error("target_cancelled")
        if current == target and not self._stop.is_set():
            if toggle:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="cover_direction"
                )
            return
        if current != _IDLE:
            await self._pulse(current, _IDLE)
            if target == _IDLE or self._stop.is_set():
                return
            if expected is not None:
                self._expected = _IDLE
        if (
            target != _IDLE
            and self._stopped_at is not None
            and self._last_direction != target
        ):
            await self._wait_idle(self._stopped_at)
        if target == _IDLE or self._stop.is_set():
            return
        if expected is not None and (
            self._cancel_start.is_set()
            or (self._estimate is not None and self._estimate.percent is None)
        ):
            raise _error("target_cancelled")
        if expected is not None and self._sensor is not None:
            # A last report of the previous leg can arrive in the reversal
            # pause. Guard this reading even while waiting to send the pulse.
            origin = self._sensor.percent
            if origin is None or not self._sensor_allows_start(target):
                raise _error("sensor_invalid")
            self._starting_trip = self._sensor.new_trip(origin)
        await self._pulse(_IDLE, target)
        if self._starting_trip is not None:
            self._starting_trip.confirm(self.hass.loop.time())
        if self._stop.is_set():
            # Stop arrived after the start pulse but before confirmation.
            await self._pulse(target, _IDLE)
