# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Configure an S7 PLC connection and its channels in Home Assistant."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Any, Literal

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentry,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (
    EntitySelector,
    NumberSelector,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorMode,
    TextSelector,
    TextSelectorType,
)
from snap7.error import S7Error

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
    DEFAULT_CONFIRM_TIMEOUT,
    DOMAIN,
    FORCE_READ_ONLY,
    SUBENTRY_TYPE_BUTTON,
    SUBENTRY_TYPE_COVER,
    SUBENTRY_TYPE_LIGHT,
    SUBENTRY_TYPE_SWITCH,
)
from .hub import probe_connection
from .validation import (
    MAX_BYTE,
    control_address,
    control_addresses,
    device_mode,
    endpoint,
    sensor_area,
    unique_drive_switches,
    validate_connection,
    validate_cover,
    validate_device,
    validate_direct_direction,
)


def _choice(
    key: str, *items: str, mode: SelectSelectorMode = SelectSelectorMode.DROPDOWN
) -> SelectSelector:
    return SelectSelector(
        {
            "options": list(items),
            "translation_key": key,
            "mode": mode,
        }
    )


def _number(
    low: float, high: float, unit: str, *, step: float | Literal["any"] = "any"
) -> NumberSelector:
    return NumberSelector(
        {
            "mode": NumberSelectorMode.BOX,
            "min": low,
            "max": high,
            "step": step,
            "unit_of_measurement": unit,
        }
    )


def _position_mode(data: Mapping[str, Any]) -> str:
    """Derive the UI choice from the flat stored settings, including older covers."""
    if "position_entity" in data:
        return "external"
    return "estimated" if data.get("estimate_position") is True else "none"


def _stored_endpoint(data: Mapping[str, Any]) -> tuple[str, int, int] | None:
    """Broken entries must still be repairable through reconfiguration."""
    try:
        validate_connection(data)
    except ValueError:
        return None
    return endpoint(data)


class SimaticConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a single client for each PLC endpoint."""

    async def async_step_user(self, user_input=None) -> ConfigFlowResult:
        return await self._connection(user_input, None)

    async def async_step_reconfigure(self, user_input=None) -> ConfigFlowResult:
        return await self._connection(user_input, self._get_reconfigure_entry())

    async def async_step_observe(self, user_input=None) -> ConfigFlowResult:
        """The observation package must never offer a working write selector."""
        entry = self._get_reconfigure_entry() if self.source == "reconfigure" else None
        return await self._connection(user_input, entry)

    def _duplicate(self, data: dict[str, Any], current: ConfigEntry | None) -> bool:
        target = endpoint(data)
        return any(
            other is not current and _stored_endpoint(other.data) == target
            for other in self._async_current_entries(include_ignore=False)
        )

    async def _connection(
        self, user_input: dict[str, Any] | None, entry: ConfigEntry | None
    ) -> ConfigFlowResult:
        old = entry.data if entry else {}
        method = old.get(CONF_WRITE_MODE, "byte") if entry else "read_only"
        errors = {}
        if user_input is not None:
            data = {**user_input, CONF_HOST: user_input[CONF_HOST].strip()}
            if FORCE_READ_ONLY:
                # Do not silently change a legacy connection when editing its host.
                data.pop(CONF_WRITE_MODE, None)
                if not entry or CONF_WRITE_MODE in old:
                    data[CONF_WRITE_MODE] = method
            else:
                data.setdefault(CONF_WRITE_MODE, method)
            try:
                validate_connection(data)
            except ValueError as err:
                errors["base"] = str(err)
            else:
                if self._duplicate(data, entry):
                    return self.async_abort(reason="already_configured")
                # Some PLCs permit just one connection. Do not probe a running
                # client a second time for an edit of the write strategy.
                if not entry or _stored_endpoint(old) != endpoint(data):
                    try:
                        await self.hass.async_add_executor_job(probe_connection, data)
                    except (S7Error, OSError, ValueError):
                        errors["base"] = "cannot_connect"
                if not errors:
                    # Another flow may have saved this endpoint during the probe.
                    if self._duplicate(data, entry):
                        return self.async_abort(reason="already_configured")
                    if not entry:
                        return self.async_create_entry(title=data[CONF_HOST], data=data)
                    # Loaded entries have an update listener. A failed
                    # initial setup needs the explicit reload instead.
                    finish = (
                        self.async_update_and_abort
                        if entry.update_listeners
                        else self.async_update_reload_and_abort
                    )
                    return finish(entry, title=data[CONF_HOST], data=data)
        fields = {
            vol.Required(CONF_HOST): str,
            vol.Required(CONF_RACK, default=old.get(CONF_RACK, 0)): int,
            vol.Required(CONF_SLOT, default=old.get(CONF_SLOT, 2)): int,
        }
        if not FORCE_READ_ONLY:
            fields[vol.Required(CONF_WRITE_MODE, default=method)] = _choice(
                CONF_WRITE_MODE, "read_only", "byte", "bit"
            )
        return self.async_show_form(
            step_id="observe"
            if FORCE_READ_ONLY
            else ("reconfigure" if entry else "user"),
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(fields), user_input or old
            ),
            errors=errors,
            last_step=True,
        )

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry):
        return {
            SUBENTRY_TYPE_LIGHT: SimaticDeviceSubentryFlow,
            SUBENTRY_TYPE_SWITCH: SimaticDeviceSubentryFlow,
            SUBENTRY_TYPE_BUTTON: SimaticDeviceSubentryFlow,
            SUBENTRY_TYPE_COVER: SimaticDeviceSubentryFlow,
        }


_CONTROL = (CONF_DB_NUMBER, CONF_START_OFFSET, CONF_BIT_OFFSET)
_DB_STATUS = (CONF_SENSOR_DB_NUMBER, CONF_SENSOR_START_OFFSET, CONF_SENSOR_BIT_OFFSET)
_PA_STATUS = _DB_STATUS[1:]
_DIRECT = _CONTROL + _PA_STATUS


def _address_fields(keys: tuple[str, ...]) -> dict[Any, Any]:
    """Leave every new address blank. An implicit zero could select a real output."""
    return {
        vol.Required(key): TextSelector(
            {"type": TextSelectorType.NUMBER, "autocomplete": "off"}
        )
        for key in keys
    }


def _address(values: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, int]:
    """Accept only whole decimal digits, never round or truncate an address."""
    result = {}
    for key in keys:
        if key in (CONF_DB_NUMBER, CONF_SENSOR_DB_NUMBER):
            low, high, error = 1, 65535, "db_range"
        elif key in (CONF_BIT_OFFSET, CONF_SENSOR_BIT_OFFSET):
            low, high, error = 0, 7, "bit_range"
        else:
            low, high, error = 0, MAX_BYTE, "byte_range"
        value = values.get(key)
        if (
            not isinstance(value, str)
            or not (value.isascii() and value.isdecimal())
            or len(value) > 10
            or not low <= int(value) <= high
        ):
            raise ValueError(error)
        result[key] = int(value)
    return result


def _prefill(data: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, str]:
    return {key: str(data[key]) for key in keys if type(data.get(key)) is int}


def _compatible(first: ConfigSubentry, second: ConfigSubentry) -> bool:
    return (
        first.data[CONF_SENSOR_START_OFFSET] == second.data[CONF_SENSOR_START_OFFSET]
        and first.data[CONF_SENSOR_BIT_OFFSET] != second.data[CONF_SENSOR_BIT_OFFSET]
        and control_address(first.data) != control_address(second.data)
    )


def _cover_options(
    entry: ConfigEntry, current: ConfigSubentry | None, up_id: str | None = None
) -> list[SelectOptionDict]:
    """Exclude reserved switches, incompatible pairs and ambiguous controls."""
    reserved = {
        sid
        for cover in entry.subentries.values()
        if cover.subentry_type == SUBENTRY_TYPE_COVER and cover is not current
        for key in (CONF_UP_ID, CONF_DOWN_ID)
        if isinstance(sid := cover.data.get(key), str)
    }
    candidates = {
        uid: sub
        for uid, sub in unique_drive_switches(entry.subentries).items()
        if uid not in reserved
        and not any(
            key != uid and control_address(sub.data) in control_addresses(other)
            for key, other in entry.subentries.items()
        )
    }
    if up_id is not None and up_id not in candidates:
        return []
    partners = candidates.values() if up_id is None else (candidates[up_id],)
    return [
        SelectOptionDict(
            value=uid,
            label=(
                f"{item.title} · DB{item.data[CONF_DB_NUMBER]}.DBX"
                f"{item.data[CONF_START_OFFSET]}.{item.data[CONF_BIT_OFFSET]}"
                f" · PA {item.data[CONF_SENSOR_START_OFFSET]}."
                f"{item.data[CONF_SENSOR_BIT_OFFSET]}"
            ),
        )
        for uid, item in candidates.items()
        if any(_compatible(item, other) for other in partners)
    ]


def _control_taken(
    entry: ConfigEntry, current: ConfigSubentry | None, data: Mapping[str, Any]
) -> bool:
    """Reserve each command independently, including a separate Off button."""
    address = control_address(data)
    return any(
        other is not current and address in control_addresses(other)
        for other in entry.subentries.values()
    )


def _command_label(data: Mapping[str, Any]) -> str:
    db, byte, bit = control_address(data)
    return f"DB{db}.DBX{byte}.{bit}"


def _check_channel(
    entry: ConfigEntry, current: ConfigSubentry | None, kind: str, data: dict[str, Any]
) -> None:
    """Prevent aliases and keep a referenced motor pair usable after edits."""
    validate_device(kind, data)
    if _control_taken(entry, current, data) or (
        CONF_OFF_CONTROL in data
        and _control_taken(entry, current, data[CONF_OFF_CONTROL])
    ):
        raise ValueError("duplicate_control")
    if kind != SUBENTRY_TYPE_SWITCH:
        return
    # A new group switch can make a previously unique room signal ambiguous.
    updated = (
        replace(current, data=MappingProxyType(data))
        if current
        else ConfigSubentry(
            subentry_type=kind,
            data=MappingProxyType(data),
            title=data[CONF_NAME],
            unique_id=None,
        )
    )
    proposed = entry.subentries | {updated.subentry_id: updated}
    for other in entry.subentries.values():
        if other.subentry_type != SUBENTRY_TYPE_COVER:
            continue
        try:
            validate_cover(other.data, entry.subentries, other.subentry_id)
        except ValueError:
            # Already orphaned or misconfigured, allow incremental repair.
            continue
        try:
            validate_cover(other.data, proposed, other.subentry_id)
        except ValueError as err:
            raise ValueError("linked_switch") from err


class SimaticDeviceSubentryFlow(ConfigSubentryFlow):
    """Keep edits in this flow until the last page validates successfully."""

    _old: ConfigSubentry | None = None
    _kind: str
    _draft: dict[str, Any]
    _area: str
    _position_source: str

    async def async_step_user(self, user_input=None) -> SubentryFlowResult:
        return await self._start(user_input, None)

    async def async_step_reconfigure(self, user_input=None) -> SubentryFlowResult:
        return await self._start(user_input, self._get_reconfigure_subentry())

    @property
    def _previous(self) -> Mapping[str, Any]:
        return self._old.data if self._old else {}

    async def _start(
        self, user_input, old: ConfigSubentry | None
    ) -> SubentryFlowResult:
        self._old = old
        self._kind = old.subentry_type if old else self._subentry_type
        self._draft = {}
        kind = self._kind
        if kind == SUBENTRY_TYPE_BUTTON:
            return await self.async_step_control(user_input)
        if kind == SUBENTRY_TYPE_COVER:
            return await self._start_cover(user_input)

        previous = self._previous
        area = sensor_area(kind, previous)
        if old and not any(k in previous for k in _PA_STATUS):
            area = "none"
        mode = (
            device_mode(kind, previous)
            if old
            else ("toggle" if kind == SUBENTRY_TYPE_LIGHT else "pulse")
        )
        fields = {
            vol.Required(CONF_NAME): str,
            vol.Required(CONF_MODE, default=mode): _choice(
                "light_mode",
                "toggle",
                "separate",
                "level",
                "pulse",
                mode=SelectSelectorMode.LIST,
            )
            if kind == SUBENTRY_TYPE_LIGHT
            else _choice(CONF_MODE, "toggle", "pulse", "level"),
            vol.Required(CONF_SENSOR_AREA, default=area): _choice(
                CONF_SENSOR_AREA, "db", "pa", "none"
            ),
        }
        error = None
        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            self._area = user_input[CONF_SENSOR_AREA]
            mode = user_input[CONF_MODE]
            if not name:
                error = "invalid_name"
            elif mode in ("toggle", "separate") and self._area == "none":
                error = "missing_status"
            elif self._linked() and (mode != "pulse" or self._area != "pa"):
                error = "linked_switch"
            else:
                self._draft = {CONF_NAME: name, CONF_MODE: mode}
                if self._area != "none":
                    self._draft[CONF_SENSOR_AREA] = self._area
                return await self.async_step_control()
        return self._form(
            self._initial_step,
            fields,
            user_input or {CONF_NAME: previous.get(CONF_NAME, "")},
            error,
            False,
        )

    @property
    def _initial_step(self) -> str:
        return "reconfigure" if self._old else "user"

    def _linked(self) -> bool:
        if self._kind != SUBENTRY_TYPE_SWITCH or not self._old:
            return False
        entry = self._get_entry()
        for sub in entry.subentries.values():
            if sub.subentry_type == SUBENTRY_TYPE_COVER and self._old.subentry_id in (
                sub.data.get(CONF_UP_ID),
                sub.data.get(CONF_DOWN_ID),
            ):
                try:
                    validate_cover(sub.data, entry.subentries, sub.subentry_id)
                except ValueError:
                    continue
                return True
        return False

    @callback
    def _form(
        self, step, fields, values, error, last, **placeholders
    ) -> SubentryFlowResult:
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(vol.Schema(fields), values),
            errors={"base": error} if error else {},
            last_step=last,
            description_placeholders=placeholders or None,
        )

    async def async_step_control(self, user_input=None) -> SubentryFlowResult:
        button = self._kind == SUBENTRY_TYPE_BUTTON
        separate = self._draft.get(CONF_MODE) == "separate"
        last = button or self._area == "none"
        previous = self._previous
        fields = {vol.Required(CONF_NAME): str} if button else {}
        values = _prefill(previous, _CONTROL)
        if button and self._old:
            values[CONF_NAME] = previous.get(CONF_NAME, "")
        fields.update(_address_fields(_CONTROL))
        pulse = self._draft.get(CONF_MODE) != "level"
        if pulse:
            default_ms = 10 if self._kind == SUBENTRY_TYPE_LIGHT else 100
            fields[
                vol.Required(
                    CONF_PULSE_MS, default=previous.get(CONF_PULSE_MS, default_ms)
                )
            ] = int
        error = None
        if user_input is not None:
            try:
                command = _address(user_input, _CONTROL)
                if pulse:
                    command[CONF_PULSE_MS] = user_input[CONF_PULSE_MS]
                data = self._draft | command
                if button:
                    data[CONF_NAME] = user_input[CONF_NAME].strip()
                if last:
                    return self._finish(data)
                # Check the first command in isolation before asking for Off or feedback.
                validate_device(
                    SUBENTRY_TYPE_BUTTON,
                    {**command, CONF_NAME: data[CONF_NAME]},
                )
                if _control_taken(self._get_entry(), self._old, data):
                    raise ValueError("duplicate_control")
            except ValueError as err:
                error = str(err)
            else:
                self._draft = data
                if separate:
                    return await self.async_step_off_control()
                return await self.async_step_feedback()
        return self._form(
            self._initial_step if button else "control",
            fields,
            user_input or values,
            error,
            last,
            name=self._draft.get(CONF_NAME, ""),
            steps="2" if last else "4" if separate else "3",
        )

    async def async_step_off_control(self, user_input=None) -> SubentryFlowResult:
        """Only the address differs. Both buttons use the same pulse duration."""
        previous = self._previous.get(CONF_OFF_CONTROL)
        error = None
        if user_input is not None:
            try:
                off = _address(user_input, _CONTROL)
                same_bit = control_address(off) == control_address(self._draft)
                if same_bit or _control_taken(self._get_entry(), self._old, off):
                    raise ValueError("duplicate_control")
            except ValueError as err:
                error = str(err)
            else:
                self._draft[CONF_OFF_CONTROL] = off
                return await self.async_step_feedback()
        return self._form(
            CONF_OFF_CONTROL,
            _address_fields(_CONTROL),
            user_input
            or (_prefill(previous, _CONTROL) if isinstance(previous, Mapping) else {}),
            error,
            False,
            name=self._draft[CONF_NAME],
            command=_command_label(self._draft),
            duration=str(self._draft[CONF_PULSE_MS]),
        )

    async def async_step_feedback(self, user_input=None) -> SubentryFlowResult:
        keys = _DB_STATUS if self._area == "db" else _PA_STATUS
        previous = self._previous
        values = {}
        if sensor_area(self._kind, previous) == self._area:
            values = _prefill(previous, keys)
        fields = _address_fields(keys)
        can_group = (
            self._kind == SUBENTRY_TYPE_SWITCH
            and self._draft[CONF_MODE] == "pulse"
            and self._area == "pa"
        )
        if can_group:
            fields[
                vol.Optional(
                    "group_command", default=previous.get("group_command") is True
                )
            ] = bool
        options: dict[str, Any] = {}
        if self._kind == SUBENTRY_TYPE_LIGHT:
            inverted = previous.get(CONF_INVERT_FEEDBACK) is True
            options[CONF_INVERT_FEEDBACK] = inverted
            advanced: dict[Any, Any] = {
                vol.Required(CONF_INVERT_FEEDBACK, default=inverted): bool
            }
            timeout = DEFAULT_CONFIRM_TIMEOUT
            if self._draft[CONF_MODE] != "pulse":
                timeout = previous.get(CONF_CONFIRM_TIMEOUT, DEFAULT_CONFIRM_TIMEOUT)
                options[CONF_CONFIRM_TIMEOUT] = timeout
                advanced[vol.Required(CONF_CONFIRM_TIMEOUT, default=timeout)] = _number(
                    0.1, 30, "s", step=0.1
                )
            fields[vol.Required("feedback_options", default=options.copy)] = section(
                vol.Schema(advanced),
                {
                    "collapsed": not inverted
                    and timeout == DEFAULT_CONFIRM_TIMEOUT
                    and not user_input
                },
            )
            values["feedback_options"] = options
        error = None
        if user_input is not None:
            try:
                data = self._draft | _address(user_input, keys)
                if options:
                    data.update(user_input.get("feedback_options", options))
                if can_group and user_input.get("group_command") is True:
                    data["group_command"] = True
                return self._finish(data)
            except ValueError as err:
                error = str(err)
                if error == "duplicate_control":
                    # Another flow may have claimed this address in the meantime.
                    off = self._draft.get(CONF_OFF_CONTROL)
                    if off and _control_taken(self._get_entry(), self._old, off):
                        return await self.async_step_off_control(
                            _prefill(off, _CONTROL)
                        )
                    values = _prefill(self._draft, _CONTROL)
                    if CONF_PULSE_MS in self._draft:
                        values[CONF_PULSE_MS] = self._draft[CONF_PULSE_MS]
                    return await self.async_step_control(values)
        command = _command_label(self._draft)
        off = self._draft.get(CONF_OFF_CONTROL)
        if off:
            command += " / " + _command_label(off)
        return self._form(
            "feedback",
            fields,
            user_input or values,
            error,
            True,
            name=self._draft[CONF_NAME],
            command=command,
            area=self._area.upper(),
            steps="4" if off else "3",
        )

    @property
    def _current_id(self) -> str | None:
        return self._old.subentry_id if self._old else None

    async def _start_cover(self, user_input) -> SubentryFlowResult:
        """A new blind can own its two commands or use existing switches."""
        previous = self._previous
        fields = {vol.Required(CONF_NAME): str}
        if not self._old:
            sources = ["direct"]
            if _cover_options(self._get_entry(), None):
                sources.insert(0, "existing")
            fields[vol.Required("cover_source", default=sources[0])] = _choice(
                "cover_source", *sources
            )
        fields[vol.Required("position_mode", default=_position_mode(previous))] = (
            _choice(
                "position_mode",
                "none",
                "estimated",
                "external",
                mode=SelectSelectorMode.LIST,
            )
        )
        error = None
        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            if not name:
                error = "invalid_name"
            else:
                self._position_source = user_input["position_mode"]
                self._draft = {
                    CONF_NAME: name,
                    "estimate_position": self._position_source == "estimated",
                }
                source = (
                    previous.get("cover_source", "existing")
                    if self._old
                    else user_input["cover_source"]
                )
                if source == "direct":
                    self._draft["cover_source"] = source
                    return await self.async_step_direct_up()
                return await self.async_step_choose_up()
        return self._form(
            self._initial_step,
            fields,
            user_input or {CONF_NAME: previous.get(CONF_NAME, "")},
            error,
            False,
        )

    async def async_step_choose_up(self, user_input=None) -> SubentryFlowResult:
        options = _cover_options(self._get_entry(), self._old)
        if not options:
            return self.async_abort(reason="no_pair")
        ids = {item["value"] for item in options}
        values = {}
        if self._previous.get(CONF_UP_ID) in ids:
            values[CONF_UP_ID] = self._previous[CONF_UP_ID]
        error = None
        if user_input is not None:
            if not user_input.get(CONF_UP_ID):
                error = "choose_up"
            elif user_input.get(CONF_UP_ID) not in ids:
                error = "invalid_pair"
            else:
                self._draft[CONF_UP_ID] = user_input[CONF_UP_ID]
                return await self.async_step_direction()
        return self._form(
            "choose_up",
            {
                # A required select is auto-filled with the first option by HA.
                # Require an explicit selection on submit instead, for both directions.
                vol.Optional(CONF_UP_ID): SelectSelector(
                    {"options": options, "mode": SelectSelectorMode.DROPDOWN}
                ),
            },
            user_input or values,
            error,
            False,
            name=self._draft[CONF_NAME],
            steps=self._cover_steps,
        )

    async def async_step_direction(self, user_input=None) -> SubentryFlowResult:
        entry = self._get_entry()
        up = self._draft[CONF_UP_ID]
        options = _cover_options(entry, self._old, up)
        if not options:
            return self.async_abort(reason="no_pair")
        ids = {item["value"] for item in options}
        error = None
        if user_input is not None:
            if user_input.get(CONF_DOWN_ID) in ids:
                try:
                    return await self._directions_done(
                        {CONF_DOWN_ID: user_input[CONF_DOWN_ID]}
                    )
                except ValueError as err:
                    error = str(err)
            else:
                error = (
                    "invalid_pair" if user_input.get(CONF_DOWN_ID) else "choose_down"
                )
        values = {}
        down = self._previous.get(CONF_DOWN_ID)
        if down in ids and up == self._previous.get(CONF_UP_ID):
            values[CONF_DOWN_ID] = down
        return self._form(
            "direction",
            {
                vol.Optional(CONF_DOWN_ID): SelectSelector(
                    {"options": options, "mode": SelectSelectorMode.DROPDOWN}
                )
            },
            user_input or values,
            error,
            self._position_source == "none",
            name=self._draft[CONF_NAME],
            up=entry.subentries[up].title,
            steps=self._cover_steps,
        )

    @property
    def _cover_steps(self) -> str:
        return "3" if self._position_source == "none" else "4"

    async def async_step_direct_up(self, user_input=None) -> SubentryFlowResult:
        return await self._direct_direction("up", user_input)

    async def async_step_direct_down(self, user_input=None) -> SubentryFlowResult:
        return await self._direct_direction("down", user_input)

    async def _direct_direction(self, direction, user_input) -> SubentryFlowResult:
        """Keep both directions in the cover without creating switch entities."""
        previous = self._previous.get(direction)
        if not isinstance(previous, Mapping):
            previous = {}
        fields = _address_fields(_DIRECT)
        fields[
            vol.Required(CONF_PULSE_MS, default=previous.get(CONF_PULSE_MS, 100))
        ] = int
        error = None
        if user_input is not None:
            try:
                address = _address(user_input, _DIRECT)
                address[CONF_PULSE_MS] = user_input[CONF_PULSE_MS]
                validate_direct_direction(
                    address, self._get_entry().subentries, self._current_id
                )
                if direction == "down":
                    return await self._directions_done({"down": address})
            except ValueError as err:
                error = str(err)
            else:
                self._draft["up"] = address
                return await self.async_step_direct_down()
        placeholders = {"name": self._draft[CONF_NAME], "steps": self._cover_steps}
        if direction == "down":
            up = self._draft["up"]
            db, byte, bit = control_address(up)
            placeholders["up"] = (
                f"DB{db}.DBX{byte}.{bit} · PA {up[CONF_SENSOR_START_OFFSET]}."
                f"{up[CONF_SENSOR_BIT_OFFSET]}"
            )
        return self._form(
            f"direct_{direction}",
            fields,
            user_input or _prefill(previous, _DIRECT),
            error,
            direction == "down" and self._position_source == "none",
            **placeholders,
        )

    async def _directions_done(self, down) -> SubentryFlowResult:
        """Keep address errors on the direction page, then recheck on save."""
        data = self._draft | down
        if self._position_source == "none":
            return self._finish(data)
        validate_cover(
            data | {"estimate_position": False},
            self._get_entry().subentries,
            self._current_id,
        )
        self._draft = data
        if self._position_source == "external":
            return await self.async_step_external()
        return await self.async_step_position()

    @property
    def _previous_position(self) -> Mapping[str, Any]:
        """A new position source needs its own calibration and target opt-in."""
        if self._position_source == _position_mode(self._previous):
            return self._previous
        return {}

    async def async_step_position(self, user_input=None) -> SubentryFlowResult:
        """Group optional start delays in the form, preserving flat stored settings."""
        previous = self._previous_position
        delays = {
            key: previous.get(key, 0.0)
            for key in ("delay_start_s", "delay_up_s", "delay_down_s")
        }
        targets = previous.get("target_position_enabled") is True
        error = None
        if user_input is not None:
            # Sections are a UI detail. All timings belong to the same estimator.
            timing = dict(user_input)
            timing.update(timing.pop("additional_delays", delays))
            if FORCE_READ_ONLY:
                # Preserve an existing choice without enabling a new automatic drive.
                timing["target_position_enabled"] = targets
            try:
                return self._finish(self._draft | timing)
            except ValueError as err:
                error = str(err)
                if error != "invalid_position":
                    # The selected addresses changed while this page was open.
                    return self.async_abort(reason="changed")

        fields = {
            vol.Required("height_cm"): _number(0, 2000, "cm"),
            vol.Required("travel_up_s"): _number(1, 900, "s"),
            vol.Required("travel_down_s"): _number(1, 900, "s"),
            vol.Required("additional_delays", default=delays.copy): section(
                vol.Schema(
                    {
                        vol.Required(key, default=value): _number(0, 30, "s")
                        for key, value in delays.items()
                    }
                ),
                {"collapsed": not any(delays.values()) and not error},
            ),
        }
        if not FORCE_READ_ONLY:
            fields[vol.Required("target_position_enabled", default=targets)] = bool
        return self._form(
            "position",
            fields,
            user_input or {**previous, "additional_delays": delays},
            error,
            True,
            name=self._draft[CONF_NAME],
        )

    async def async_step_external(self, user_input=None) -> SubentryFlowResult:
        """Use the native entity picker for a numeric, independently reported value."""
        previous = self._previous_position
        limits = {
            "max_runtime_s": previous.get("max_runtime_s", 90.0),
            "sensor_timeout_s": previous.get("sensor_timeout_s", 3.0),
        }
        targets = previous.get("target_position_enabled") is True
        error = None
        if user_input is not None:
            options = dict(user_input)
            options.update(options.pop("target_limits", limits))
            if FORCE_READ_ONLY:
                options["target_position_enabled"] = targets
            try:
                return self._finish(self._draft | options)
            except ValueError as err:
                error = str(err)
                if error != "invalid_sensor":
                    return self.async_abort(reason="changed")

        reading = NumberSelector({"mode": NumberSelectorMode.BOX, "step": "any"})
        fields = {
            vol.Required("position_entity"): EntitySelector(
                {"filter": [{"domain": ["sensor", "input_number"]}]}
            ),
            vol.Required(
                "position_closed", default=previous.get("position_closed", 0.0)
            ): reading,
            vol.Required(
                "position_open", default=previous.get("position_open", 100.0)
            ): reading,
            vol.Optional("height_cm", default=previous.get("height_cm", 0.0)): _number(
                0, 2000, "cm"
            ),
            vol.Required(
                "sensor_max_age_s", default=previous.get("sensor_max_age_s", 10.0)
            ): _number(1, 3600, "s"),
        }
        if not FORCE_READ_ONLY:
            fields[vol.Required("target_position_enabled", default=targets)] = bool
            fields[vol.Required("target_limits", default=limits.copy)] = section(
                vol.Schema(
                    {
                        vol.Required(
                            "max_runtime_s", default=limits["max_runtime_s"]
                        ): _number(1, 900, "s"),
                        vol.Required(
                            "sensor_timeout_s", default=limits["sensor_timeout_s"]
                        ): _number(1, 30, "s"),
                    }
                ),
                {"collapsed": not targets and not error},
            )
        return self._form(
            "external",
            fields,
            user_input or {**previous, "target_limits": limits},
            error,
            True,
            name=self._draft[CONF_NAME],
        )

    @callback
    def _finish(self, data: dict[str, Any]) -> SubentryFlowResult:
        entry = self._get_entry()
        if self._old and entry.subentries.get(self._old.subentry_id) is not self._old:
            return self.async_abort(reason="changed")
        if self._kind == SUBENTRY_TYPE_COVER:
            validate_cover(data, entry.subentries, self._current_id)
        else:
            _check_channel(entry, self._old, self._kind, data)
        if not self._old:
            return self.async_create_entry(title=data[CONF_NAME], data=data)
        finish = (
            self.async_update_and_abort
            if entry.update_listeners
            else self.async_update_reload_and_abort
        )
        return finish(entry, self._old, title=data[CONF_NAME], data=data)
