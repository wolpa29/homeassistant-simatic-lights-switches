# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Validate both persisted 0.0.3 entries and edits, without touching the PLC."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from homeassistant.const import CONF_HOST, CONF_NAME

from .const import (
    CONF_BIT_OFFSET,
    CONF_CONFIRM_TIMEOUT,
    CONF_DB_NUMBER,
    CONF_DOWN_ID,
    CONF_INVERT_FEEDBACK,
    CONF_MODE,
    CONF_OFF_CONTROL,
    CONF_PULSE_MS,
    CONF_RACK,
    CONF_SENSOR_AREA,
    CONF_SENSOR_BIT_OFFSET,
    CONF_SENSOR_DB_NUMBER,
    CONF_SENSOR_START_OFFSET,
    CONF_SLOT,
    CONF_START_OFFSET,
    CONF_UP_ID,
    CONF_WRITE_MODE,
    SUBENTRY_TYPE_BUTTON,
    SUBENTRY_TYPE_COVER,
    SUBENTRY_TYPE_LIGHT,
    SUBENTRY_TYPE_SWITCH,
)
from .position import validate_position

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigSubentry

type Data = Mapping[str, Any]
MAX_BYTE = (1 << 21) - 1  # 24-bit bit address on the wire


def _integer(value: Any, low: int, high: int) -> bool:
    """Reject bool too, even though it is an int subclass."""
    return type(value) is int and low <= value <= high


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_connection(data: Data) -> None:
    """Bound rack and slot before combining them into the remote TSAP."""
    host = data.get(CONF_HOST)
    if (
        not _text(host)
        or not host.strip().strip(".")
        or any(c.isspace() or c in "/:@\x00" for c in host.strip())
    ):
        raise ValueError("invalid_host")
    if not _integer(data.get(CONF_RACK), 0, 7) or not _integer(
        data.get(CONF_SLOT), 0, 31
    ):
        raise ValueError("invalid_rack_slot")
    if data.get(CONF_WRITE_MODE, "byte") not in ("byte", "bit", "read_only"):
        raise ValueError("invalid_write_mode")


def endpoint(data: Data) -> tuple[str, int, int]:
    """Group spelling variants of a host without using DNS or a mutable ID."""
    return data[CONF_HOST].strip().rstrip(".").lower(), data[CONF_RACK], data[CONF_SLOT]


def control_address(data: Data) -> tuple[int, int, int]:
    """Extract the validated command bit of a light, switch or button."""
    return data[CONF_DB_NUMBER], data[CONF_START_OFFSET], data[CONF_BIT_OFFSET]


def _valid_control(data: Data) -> bool:
    return (
        _integer(data.get(CONF_DB_NUMBER), 1, 65535)
        and _integer(data.get(CONF_START_OFFSET), 0, MAX_BYTE)
        and _integer(data.get(CONF_BIT_OFFSET), 0, 7)
    )


def sensor_area(kind: str, data: Data) -> str:
    """Keep 0.0.3 defaults, including PA switches with a dummy status DB."""
    return data.get(CONF_SENSOR_AREA, "db" if kind == SUBENTRY_TYPE_LIGHT else "pa")


def device_mode(kind: str, data: Data) -> str:
    """Keep legacy switches as push buttons even when their motor is running."""
    if CONF_MODE in data:
        return data[CONF_MODE]
    if kind == SUBENTRY_TYPE_LIGHT and CONF_SENSOR_BIT_OFFSET in data:
        return "toggle"
    return "pulse"


def validate_device(kind: str, data: Data) -> None:
    """Validate a single subentry. Cover references are checked separately."""
    if not _text(data.get(CONF_NAME)):
        raise ValueError("invalid_name")
    if kind != SUBENTRY_TYPE_LIGHT and any(
        key in data
        for key in (CONF_OFF_CONTROL, CONF_CONFIRM_TIMEOUT, CONF_INVERT_FEEDBACK)
    ):
        raise ValueError("invalid_mode")
    if kind == SUBENTRY_TYPE_COVER:
        validate_position(data)
        source = data.get("cover_source", "existing")
        if source == "direct":
            if CONF_UP_ID in data or CONF_DOWN_ID in data:
                raise ValueError("invalid_pair")
            return
        if source != "existing" or "up" in data or "down" in data:
            raise ValueError("invalid_pair")
        up, down = data.get(CONF_UP_ID), data.get(CONF_DOWN_ID)
        if not _text(up) or not _text(down) or up == down:
            raise ValueError("invalid_pair")
        return
    if kind not in (SUBENTRY_TYPE_LIGHT, SUBENTRY_TYPE_SWITCH, SUBENTRY_TYPE_BUTTON):
        raise ValueError("invalid_type")
    if not _valid_control(data):
        raise ValueError("invalid_control")
    if CONF_PULSE_MS in data and not _integer(data[CONF_PULSE_MS], 10, 2000):
        raise ValueError("invalid_duration")
    if kind == SUBENTRY_TYPE_BUTTON:
        return

    mode = device_mode(kind, data)
    area = sensor_area(kind, data)
    if mode not in ("toggle", "separate", "pulse", "level") or area not in ("db", "pa"):
        raise ValueError("invalid_mode")

    controls = {control_address(data)}
    if mode == "separate":
        off = data.get(CONF_OFF_CONTROL)
        if (
            kind != SUBENTRY_TYPE_LIGHT
            or not isinstance(off, Mapping)
            or set(off) != {CONF_DB_NUMBER, CONF_START_OFFSET, CONF_BIT_OFFSET}
            or not _valid_control(off)
        ):
            raise ValueError("invalid_off_control")
        if control_address(off) in controls:
            raise ValueError("duplicate_control")
        controls.add(control_address(off))
    elif CONF_OFF_CONTROL in data:
        raise ValueError("invalid_off_control")

    if type(data.get(CONF_INVERT_FEEDBACK, False)) is not bool:
        raise ValueError("invalid_inversion")
    if CONF_CONFIRM_TIMEOUT in data:
        timeout = data[CONF_CONFIRM_TIMEOUT]
        if (
            mode == "pulse"
            or type(timeout) not in (int, float)
            or not 0.1 <= timeout <= 30
        ):
            raise ValueError("invalid_timeout")

    if "group_command" in data and (
        type(data["group_command"]) is not bool
        or kind != SUBENTRY_TYPE_SWITCH
        or mode != "pulse"
        or area != "pa"
        or CONF_SENSOR_BIT_OFFSET not in data
    ):
        raise ValueError("invalid_mode")

    # A dummy DB field alone never counts as a PA address.
    has_status = (
        CONF_SENSOR_START_OFFSET in data
        or CONF_SENSOR_BIT_OFFSET in data
        or (area == "db" and CONF_SENSOR_DB_NUMBER in data)
    )
    if not has_status:
        if (
            mode in ("toggle", "separate")
            or CONF_CONFIRM_TIMEOUT in data
            or CONF_INVERT_FEEDBACK in data
        ):
            raise ValueError("missing_status")
        return
    if not (
        _integer(data.get(CONF_SENSOR_START_OFFSET), 0, MAX_BYTE)
        and _integer(data.get(CONF_SENSOR_BIT_OFFSET), 0, 7)
        and (area == "pa" or _integer(data.get(CONF_SENSOR_DB_NUMBER), 1, 65535))
    ):
        raise ValueError("invalid_status")
    if (
        (mode in ("toggle", "separate") or data.get(CONF_INVERT_FEEDBACK))
        and area == "db"
        and (
            data[CONF_SENSOR_DB_NUMBER],
            data[CONF_SENSOR_START_OFFSET],
            data[CONF_SENSOR_BIT_OFFSET],
        )
        in controls
    ):
        raise ValueError("status_is_command")


def is_drive_switch(subentry: ConfigSubentry) -> bool:
    """Only allow direction buttons with a complete output signal."""
    if subentry.subentry_type != SUBENTRY_TYPE_SWITCH:
        return False
    data = subentry.data
    try:
        validate_device(SUBENTRY_TYPE_SWITCH, data)
    except ValueError:
        return False
    return (
        device_mode(SUBENTRY_TYPE_SWITCH, data) == "pulse"
        and not data.get("group_command")
        and sensor_area(SUBENTRY_TYPE_SWITCH, data) == "pa"
        and CONF_SENSOR_BIT_OFFSET in data
    )


def _directions(sub: ConfigSubentry) -> list[Data]:
    """Address owners, including internal directions of a standalone blind."""
    if sub.subentry_type != SUBENTRY_TYPE_COVER:
        return [sub.data]
    return [
        item for key in ("up", "down") if isinstance(item := sub.data.get(key), Mapping)
    ]


def control_addresses(sub: ConfigSubentry) -> set[tuple[int, int, int]]:
    """Also reserve valid commands of entries with incomplete feedback."""
    addresses = _directions(sub)
    if sub.subentry_type == SUBENTRY_TYPE_LIGHT and isinstance(
        off := sub.data.get(CONF_OFF_CONTROL), Mapping
    ):
        addresses.append(off)
    return {
        control_address(data)
        for data in addresses
        if all(
            type(data.get(k)) is int
            for k in (CONF_DB_NUMBER, CONF_START_OFFSET, CONF_BIT_OFFSET)
        )
    }


def _signal(data: Data) -> tuple[int, int]:
    return data[CONF_SENSOR_START_OFFSET], data[CONF_SENSOR_BIT_OFFSET]


def _owned_signals(sub: ConfigSubentry) -> set[tuple[int, int]]:
    if sub.subentry_type != SUBENTRY_TYPE_COVER:
        return {_signal(sub.data)} if is_drive_switch(sub) else set()
    return {
        _signal(d)
        for d in _directions(sub)
        if type(d.get(CONF_SENSOR_START_OFFSET)) is int
        and type(d.get(CONF_SENSOR_BIT_OFFSET)) is int
    }


def unique_drive_switches(
    subentries: Mapping[str, ConfigSubentry],
) -> dict[str, ConfigSubentry]:
    """Count every drive using a signal unless explicitly marked as a group."""
    counts = Counter(sig for sub in subentries.values() for sig in _owned_signals(sub))
    return {
        uid: sub
        for uid, sub in subentries.items()
        if is_drive_switch(sub) and counts[_signal(sub.data)] == 1
    }


def validate_direct_direction(
    data: Data, subentries: Mapping[str, ConfigSubentry], current_id: str | None = None
) -> None:
    """Each internal channel must be a fully specified momentary PA direction."""
    if not isinstance(data, Mapping) or not data:
        raise ValueError("invalid_pair")
    if set(data) - {
        CONF_DB_NUMBER,
        CONF_START_OFFSET,
        CONF_BIT_OFFSET,
        CONF_SENSOR_START_OFFSET,
        CONF_SENSOR_BIT_OFFSET,
        CONF_PULSE_MS,
    }:
        raise ValueError("invalid_pair")
    validate_device(SUBENTRY_TYPE_SWITCH, {**data, CONF_NAME: "direction"})
    if CONF_SENSOR_BIT_OFFSET not in data:
        raise ValueError("invalid_status")
    if CONF_PULSE_MS not in data:
        raise ValueError("invalid_duration")
    others = [sub for uid, sub in subentries.items() if uid != current_id]
    if any(control_address(data) in control_addresses(sub) for sub in others):
        raise ValueError("duplicate_control")
    if any(_signal(data) in _owned_signals(sub) for sub in others):
        raise ValueError("ambiguous_feedback")


def direction_ids(uid: str, data: Data) -> tuple[str, str]:
    """HA generates ULIDs without slashes. Private directions have no HA entity."""
    if data.get("cover_source") == "direct":
        return f"{uid}/up", f"{uid}/down"
    return data[CONF_UP_ID], data[CONF_DOWN_ID]


def validate_cover(
    data: Data, subentries: Mapping[str, ConfigSubentry], current_id: str | None = None
) -> None:
    """Check all references and command ownership again when the wizard saves."""
    validate_device(SUBENTRY_TYPE_COVER, data)
    if data.get("cover_source") == "direct":
        up, down = data.get("up"), data.get("down")
        for direction in (up, down):
            validate_direct_direction(direction, subentries, current_id)
    else:
        candidates = unique_drive_switches(subentries)
        pair = data[CONF_UP_ID], data[CONF_DOWN_ID]
        if not all(uid in candidates for uid in pair):
            raise ValueError("invalid_pair")
        for uid, sub in subentries.items():
            if uid == current_id:
                continue
            if sub.subentry_type == SUBENTRY_TYPE_COVER and any(
                sub.data.get(key) in pair for key in (CONF_UP_ID, CONF_DOWN_ID)
            ):
                raise ValueError("invalid_pair")
            if uid not in pair and any(
                control_address(candidates[sid].data) in control_addresses(sub)
                for sid in pair
            ):
                raise ValueError("invalid_pair")
        up, down = (candidates[uid].data for uid in pair)
    if (
        control_address(up) == control_address(down)
        or up[CONF_SENSOR_START_OFFSET] != down[CONF_SENSOR_START_OFFSET]
        or up[CONF_SENSOR_BIT_OFFSET] == down[CONF_SENSOR_BIT_OFFSET]
    ):
        raise ValueError("invalid_pair")
