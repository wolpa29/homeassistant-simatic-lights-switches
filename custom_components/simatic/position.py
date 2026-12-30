# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Passive blind position estimate from consecutive motion feedback samples."""

from __future__ import annotations

import re
from collections.abc import Mapping
from math import isfinite
from typing import Any

_MAX_GAP_S = 4.0


def _number(value: Any) -> bool:
    """Reject bool, strings, NaN and infinity in persisted data as well as edits."""
    return type(value) is int or (type(value) is float and isfinite(value))


def validate_position(data: Mapping[str, Any]) -> None:
    """Only one position source may authorize travel to a target."""
    enabled = data.get("estimate_position", False)
    target_enabled = data.get("target_position_enabled", False)
    if "position_entity" in data:
        entity = data["position_entity"]
        closed = data.get("position_closed")
        opened = data.get("position_open")
        limits = (
            (data.get("height_cm", 0), 0, 2000),
            (data.get("sensor_max_age_s", 10), 1, 3600),
            (data.get("max_runtime_s", 90), 1, 900),
            (data.get("sensor_timeout_s", 3), 1, 30),
        )
        if not (
            enabled is False
            and isinstance(target_enabled, bool)
            and isinstance(entity, str)
            and re.fullmatch(
                r"(?:sensor|input_number)\.[a-z0-9]+(?:_[a-z0-9]+)*", entity
            )
            and _number(closed)
            and _number(opened)
            and -1e100 <= closed <= 1e100
            and -1e100 <= opened <= 1e100
            and closed != opened
            and all(_number(v) and lo <= v <= hi for v, lo, hi in limits)
        ):
            raise ValueError("invalid_sensor")
        return
    if not isinstance(target_enabled, bool) or (target_enabled and enabled is not True):
        raise ValueError("invalid_position")
    if enabled is False:
        return
    height = data.get("height_cm")
    up = data.get("travel_up_s")
    down = data.get("travel_down_s")
    delays = (
        data.get("delay_start_s", 0),
        data.get("delay_up_s"),
        data.get("delay_down_s", 0),
    )
    if not (
        enabled is True
        and _number(height)
        and 0 < height <= 2000
        and _number(up)
        and 1 <= up <= 900
        and _number(down)
        and 1 <= down <= 900
        and all(_number(delay) and 0 <= delay <= 30 for delay in delays)
    ):
        raise ValueError("invalid_position")


class PositionEstimator:
    """Track the open portion of a blind without commanding the drive."""

    def __init__(self, data: Mapping[str, Any]) -> None:
        validate_position(data)
        if not data.get("estimate_position"):
            raise ValueError("invalid_position")
        self._height = data["height_cm"]
        self._travel = {"up": data["travel_up_s"], "down": data["travel_down_s"]}
        self._delay_start = data.get("delay_start_s", 0)
        self._delay_up = data["delay_up_s"]
        self._delay_down = data.get("delay_down_s", 0)
        self._percent: float | None = None
        self._direction = "idle"
        self._last: float | None = None
        self._start = 0.0
        self._origin: float | None = None

    @property
    def percent(self) -> float | None:
        """Return the unrounded HA position, 100 fully open."""
        return self._percent

    @property
    def height_cm(self) -> float | None:
        """Return the estimated clear opening in centimetres."""
        return None if self._percent is None else self._height * self._percent / 100

    @property
    def moving(self) -> bool:
        """Use the motion signal even at a calculated endpoint."""
        return self._direction in ("up", "down")

    def calibrate(self, percent: float) -> None:
        """Accept a known position while the caller has confirmed standstill."""
        if self.moving or not _number(percent) or not 0 <= percent <= 100:
            raise ValueError("invalid_position")
        self._percent = float(percent)

    def _motion_start(self) -> float:
        """Time of first displacement, measured from the confirmed direction."""
        start = self._start + self._delay_start
        # A full trip from an unknown origin must cover the longest possible wait.
        if self._direction == "up" and self._origin in (None, 0):
            return start + self._delay_up
        if self._direction == "down" and self._origin in (None, 100):
            return start + self._delay_down
        return start

    def deadline(self, target: float) -> float | None:
        """Absolute monotonic target time on the current leg, even if overdue."""
        if (
            not self.moving
            or self._origin is None
            or not _number(target)
            or not 0 <= target <= 100
        ):
            return None
        distance = target - self._origin
        if self._direction == "down":
            distance = -distance
        if distance <= 0:
            return None
        return self._motion_start() + self.travel_seconds(self._origin, target)

    def travel_seconds(self, start: float, target: float) -> float:
        """Travel only, independent of start delays and of the rounded HA state."""
        direction = "up" if target > start else "down"
        return self._travel[direction] * abs(target - start) / 100

    def projected_percent(self, now: float) -> float | None:
        """Project for command planning without advancing the observed position."""
        if not _number(now) or (self._last is not None and now < self._last):
            return None
        if not self.moving:
            return self._percent
        if self._last is None or now - self._last > _MAX_GAP_S or self._percent is None:
            return None
        return self._percent_at(now)

    def sample(self, direction: str | None, now: float) -> None:
        """Apply the previous direction until this fresh, monotonic sample."""
        if direction not in ("idle", "up", "down") or not _number(now):
            self._percent = self._last = self._origin = None
            self._direction = "idle"
            return

        # A long gap can hide a stop or reversal. Start observing again here.
        if self._last is not None and (
            now < self._last or (self.moving and now - self._last > _MAX_GAP_S)
        ):
            self._percent = None
            self._direction = "idle"
        if self.moving:
            self._percent = self._percent_at(now)
        if direction != self._direction:
            self._origin = self._percent
            self._start = now
            self._direction = direction
        self._last = now

    def _percent_at(self, now: float) -> float | None:
        """Integrate from the last direction change, avoiding rounding drift."""
        up = self._direction == "up"
        start = self._motion_start()
        travel = self._travel[self._direction]
        endpoint = 100.0 if up else 0.0
        if self._origin is None:
            # Only a complete, observed trip establishes an unknown reference.
            return endpoint if now >= start + travel else None
        if now >= start + travel * abs(endpoint - self._origin) / 100:
            return endpoint
        change = 100.0 * max(0.0, now - start) / travel
        if up:
            return min(100.0, self._origin + change)
        return max(0.0, self._origin - change)
