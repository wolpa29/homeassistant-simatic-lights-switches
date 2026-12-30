# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Use a numeric HA entity as the only source of opening, never as a switch."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from math import isfinite
from time import time
from typing import Any

from homeassistant.const import ATTR_RESTORED
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
)


@dataclass(slots=True)
class SensorTrip:
    """Track real progress, independent of how often the source publishes."""

    best: float
    timeout: float
    runtime: float
    started_at: float | None = None
    progress_at: float = 0.0
    result: str | None = None

    def confirm(self, now: float) -> None:
        """Start the watchdogs once the paired PA signals confirm travel."""
        self.started_at = self.progress_at = now

    def check(
        self, now: float, percent: float | None, goal: int, opening: bool
    ) -> str | None:
        # A lost reading or crossing during the start pulse must still cause a
        # stop once the PLC confirms the direction, even if the source recovers.
        if self.result is None:
            self.result = self._observe(now, percent, goal, opening)
        return self.result

    def _observe(
        self, now: float, percent: float | None, goal: int, opening: bool
    ) -> str | None:
        if percent is None:
            return "sensor_invalid"
        signed = 1 if opening else -1
        # Mapping a raw value back to percent can put 29% at 28.999999999999996.
        if (percent - goal) * signed >= -1e-9:
            return "reached"
        delta = (percent - self.best) * signed
        if (
            self.started_at is not None and now >= self.deadline
        ) or delta < -0.5 - 1e-9:
            return "sensor_moving"
        if delta > 1e-9:
            self.best = percent
            self.progress_at = now
        return None

    @property
    def deadline(self) -> float:
        assert self.started_at is not None
        return min(self.started_at + self.runtime, self.progress_at + self.timeout)


class ExternalPosition:
    """Subscribe only to the chosen entity. Expire even a completely silent source."""

    def __init__(self, data: Mapping[str, Any]) -> None:
        self.entity_id = data["position_entity"]
        self._closed = data["position_closed"]
        self._opened = data["position_open"]
        self._height = data.get("height_cm", 0)
        self._max_age = data.get("sensor_max_age_s", 10)
        self._timeout = data.get("sensor_timeout_s", 3)
        self._runtime = data.get("max_runtime_s", 90)
        self._expires: asyncio.TimerHandle | None = None
        self._value: float | None = None
        self._until = 0.0
        self._active = False

    def new_trip(self, start: float) -> SensorTrip:
        return SensorTrip(start, self._timeout, self._runtime)

    @property
    def percent(self) -> float | None:
        return (
            self._value
            if self._active and self._hass.loop.time() < self._until
            else None
        )

    @property
    def height_cm(self) -> float | None:
        value = self.percent
        return (
            self._height * value / 100 if self._height and value is not None else None
        )

    def _normalize(self, state: State | None) -> float | None:
        if state is None or state.attributes.get(ATTR_RESTORED):
            return None
        try:
            raw = float(state.state)
        except (TypeError, ValueError, OverflowError):
            return None
        low, high = sorted((self._closed, self._opened))
        if not isfinite(raw) or not low <= raw <= high:
            return None
        return (raw - self._closed) / (self._opened - self._closed) * 100

    def listen(
        self, hass: HomeAssistant, changed: Callable[[], None]
    ) -> Callable[[], None]:
        self._hass = hass
        self._changed = changed
        self._active = True
        remove_change = async_track_state_change_event(
            hass, self.entity_id, self._event
        )
        remove_report = async_track_state_report_event(
            hass, self.entity_id, self._event
        )
        self._update(hass.states.get(self.entity_id))

        def remove() -> None:
            self._active = False
            remove_change()
            remove_report()
            if self._expires is not None:
                self._expires.cancel()

        return remove

    @callback
    def _event(self, event: Event) -> None:
        if self._active:
            state = event.data.get("new_state")
            # Unchanged state reports update last_reported in place.
            if "new_state" not in event.data:
                state = self._hass.states.get(self.entity_id)
            if self._update(state):
                self._changed()

    def _update(self, state: State | None) -> bool:
        previous = self._value
        if self._expires is not None:
            self._expires.cancel()
            self._expires = None
        self._value = self._normalize(state)
        if self._value is not None and state is not None:
            age = time() - state.last_reported.timestamp()
            if not 0 <= age < self._max_age:
                self._value = None
            else:
                self._until = self._hass.loop.time() + self._max_age - age
                self._expires = self._hass.loop.call_at(self._until, self._expire)
        return previous != self._value

    @callback
    def _expire(self) -> None:
        if self._active:
            self._expires = None
            self._value = None
            self._changed()
