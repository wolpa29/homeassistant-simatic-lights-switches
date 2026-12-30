# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""HA Core regression tests. Run via bash tests/run.sh test_ha.py only."""

import asyncio
import json
import shutil
import socket
from collections import Counter
from functools import partial
from pathlib import Path
from types import MappingProxyType
from unittest.mock import patch


class Controller:
    """One simulated PLC, persistent across client probes, reloads and reconnects."""

    def __init__(self):
        self.connections = Counter()
        self.online = set()
        self.db = bytearray(8)
        self.pa = bytearray(8)
        self.writes = []
        self.pa_reads = 0
        self.read_fault = False
        self.fail_release = False

    def write(self, control):
        previous = self.db[0]
        if self.fail_release and previous & 1 and not control & 1:
            raise OSError("TEST lost release")
        self.db[0] = control
        self.writes.append(control)
        falling = previous & ~control
        if falling & 1:
            self.db[1] ^= 1
        for direction in (1, 2):
            if falling & (direction << 1):
                self.pa[2] = 0 if self.pa[2] else direction


class Client:
    """One Snap7 session backed by the shared controller."""

    def __init__(self, plc, *args, **kwargs):
        self.plc = plc

    def connect(self, host, rack, slot, *args, **kwargs):
        assert rack == 0 and slot == 2
        assert host in ("127.0.0.1", "127.0.0.2", "127.0.0.3")
        self.plc.connections[host] += 1
        if host == "127.0.0.3":
            raise OSError("TEST unreachable")
        self.plc.online.add(self)
        return self

    def disconnect(self):
        self.plc.online.discard(self)

    def get_connected(self):
        return self in self.plc.online

    def _check(self):
        if not self.get_connected() or self.plc.read_fault:
            raise OSError("TEST disconnected")

    def db_read(self, db, start, size):
        self._check()
        assert db == 10
        return self.plc.db[start : start + size]

    def db_write(self, db, start, data):
        self._check()
        assert (db, start, len(data)) == (10, 0, 1)
        self.plc.write(data[0])
        return 0

    def read_area(self, area, db, start, size):
        from snap7 import Area

        self._check()
        assert (area, db) == (Area.PA, 0)
        self.plc.pa_reads += 1
        return self.plc.pa[start : start + size]


async def exercise(hass, plc):
    from homeassistant import const
    from homeassistant.components.cover import CoverEntityFeature
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.data_entry_flow import InvalidData
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.data_entry_flow import FlowManagerIndexView

    from custom_components.simatic.const import FORCE_READ_ONLY

    entries = hass.config_entries
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    checks = []

    def check(label, actual, expected):
        assert actual == expected, (label, actual, expected)
        checks.append(label)
        print("OK", label)

    def state(entity):
        value = hass.states.get(entity)
        assert value is not None, entity
        return value.state

    async def wait_state(entity, expected):
        async with asyncio.timeout(12):
            while state(entity) != expected:
                await asyncio.sleep(0.1)

    address_fields = {"db_number", "start_offset", "bit_offset"}
    feedback_fields = {"sensor_" + field for field in address_fields}
    drive_fields = address_fields | {
        "sensor_start_offset",
        "sensor_bit_offset",
        "pulse_ms",
    }
    timing = {
        "height_cm": 235.0,
        "travel_up_s": 9.5,
        "travel_down_s": 10.0,
        "delay_up_s": 0.5,
    }
    delay_defaults = {"delay_start_s": 0.0, "delay_down_s": 0.0}
    extra_delays = {"delay_start_s": 0.15, "delay_down_s": 0.25}
    position_fields = (set(timing) - {"delay_up_s"}) | {"additional_delays"}
    sensor_defaults = {
        "position_closed": 0.0,
        "position_open": 100.0,
        "height_cm": 0.0,
        "sensor_max_age_s": 10.0,
    }
    limit_defaults = {"max_runtime_s": 90.0, "sensor_timeout_s": 3.0}
    external_fields = set(sensor_defaults) | {"position_entity"}
    if not FORCE_READ_ONLY:
        position_fields.add("target_position_enabled")
        external_fields.update({"target_position_enabled", "target_limits"})

    def wizard_fields(kind, step, values):
        """These are the only fields the user should have to fill in."""
        if kind == "cover":
            return {
                "user": {"name", "cover_source", "position_mode"},
                "reconfigure": {"name", "position_mode"},
                "choose_up": {"up_id"},
                "direction": {"down_id"},
                "direct_up": drive_fields,
                "direct_down": drive_fields,
                "position": position_fields,
                "external": external_fields,
            }[step]
        if kind == "button":
            return address_fields | {"name", "pulse_ms"}
        if step == "control":
            return address_fields | (
                {"pulse_ms"} if values["mode"] != "level" else set()
            )
        if step == "off_control":
            assert kind == "light" and values["mode"] == "separate"
            return address_fields
        if step == "feedback":
            assert values["sensor_area"] in ("db", "pa")
            fields = feedback_fields.copy()
            if values["sensor_area"] == "pa":
                fields.remove("sensor_db_number")
                if kind == "switch" and values["mode"] == "pulse":
                    fields.add("group_command")
            if kind == "light":
                fields.add("feedback_options")
            return fields
        return {"name", "mode", "sensor_area"}

    async def form(manager, key, values, *, cancel_at=None, **context):
        """Submit only the current screen, using the HA frontend's field types."""
        values = values.copy()
        if manager is entries.subentries and key[1] in ("light", "switch"):
            values.setdefault("mode", "toggle" if key[1] == "light" else "pulse")
            values.setdefault("sensor_area", "none")
        if manager is entries.subentries and key[1] == "cover":
            values.setdefault("cover_source", "existing")
            # Existing test fixtures mirror flat stored entries. The UI presents
            # exactly one source selector for all three modes.
            values.setdefault(
                "position_mode",
                "estimated" if values.get("estimate_position") else "none",
            )
        result = await manager.async_init(key, context={"source": "user", **context})
        assert result["type"] == "form", result
        seen = set()
        while result["type"] == "form":
            flow_id, step = result["flow_id"], result["step_id"]
            serialized = FlowManagerIndexView(manager)._prepare_result_json(result)
            json.dumps(serialized)
            fields = {item["name"]: item for item in serialized["data_schema"]}
            if result.get("errors"):
                manager.async_abort(flow_id)
                break
            assert step not in seen, result
            seen.add(step)
            if manager is entries.subentries:
                assert fields.keys() == wizard_fields(key[1], step, values), fields
                if step in ("direct_up", "direct_down", "choose_up", "direction"):
                    assert result["description_placeholders"]["steps"] == (
                        "3" if values["position_mode"] == "none" else "4"
                    )
                if step == "control" or (step == "feedback" and key[1] == "light"):
                    steps = 2 if values["sensor_area"] == "none" else 3
                    if values["mode"] == "separate":
                        steps += 1
                    assert result["description_placeholders"]["steps"] == str(steps)
                if step in ("direction", "direct_down"):
                    assert result["last_step"] == (values["position_mode"] == "none")
                for field in fields.keys() & (address_fields | feedback_fields):
                    assert fields[field]["required"], fields[field]
            else:
                assert ("write_mode" not in fields) == FORCE_READ_ONLY, fields
            if step == cancel_at:
                manager.async_abort(flow_id)
                await hass.async_block_till_done()
                return fields
            page = (
                values[step.removeprefix("direct_")]
                if step in ("direct_up", "direct_down", "off_control")
                else values
            )
            data = {
                name: str(page[name])
                if name in address_fields or name in feedback_fields
                else page[name]
                for name in fields.keys() & page.keys()
            }
            if step == "position" and "delay_up_s" in page:
                data["additional_delays"] = {
                    "delay_up_s": page["delay_up_s"],
                    **page.get("additional_delays", {}),
                }
            try:
                result = await manager.async_configure(flow_id, user_input=data)
            except InvalidData:
                manager.async_abort(flow_id)
                raise
        assert cancel_at is None, (cancel_at, result)
        await hass.async_block_till_done()
        return result

    async def service(action, entity, **parameters):
        domain, name = action.split(".")
        await hass.services.async_call(
            domain, name, {"entity_id": entity, **parameters}, blocking=True
        )
        await hass.async_block_till_done()

    target = {"host": "127.0.0.1", "rack": 0, "slot": 2, "write_mode": "byte"}
    offline = dict(target, host="127.0.0.3")
    connection = await form(
        entries.flow, "simatic", {}, cancel_at="observe" if FORCE_READ_ONLY else "user"
    )
    if FORCE_READ_ONLY:
        check(
            "Observation build hides the write selector",
            "write_mode" in connection,
            False,
        )
    else:
        check(
            "New connections default to observation",
            connection["write_mode"]["default"],
            "read_only",
        )
    for field, invalid in (("slot", 32), ("rack", 8)):
        result = await form(entries.flow, "simatic", {**target, field: invalid})
        check(
            f"Invalid {field} rejected before probe",
            result["errors"]["base"],
            "invalid_rack_slot",
        )
    result = await form(entries.flow, "simatic", offline)
    check("Unreachable endpoint rejected before save", result["type"], "form")
    check("No failed entry persisted", len(entries.async_entries("simatic")), 0)
    entry = (await form(entries.flow, "simatic", target))["result"]
    key = entry.entry_id
    check("Configuration loaded", entry.state.name, "LOADED")
    check("Probe released, one connection left", len(plc.online), 1)
    result = await form(entries.flow, "simatic", target)
    check("Duplicate PLC rejected", result["reason"], "already_configured")
    check("Only one entry", len(entries.async_entries("simatic")), 1)
    if FORCE_READ_ONLY:
        check(
            "New observation entry saves read-only mode",
            entry.data["write_mode"],
            "read_only",
        )
    else:
        # A stored 0.0.3 endpoint without write_mode must retain byte mode.
        legacy = {key: value for key, value in target.items() if key != "write_mode"}
        entries.async_update_entry(entry, data=legacy)
        await hass.async_block_till_done()
        fields = await form(
            entries.flow,
            "simatic",
            {},
            source="reconfigure",
            entry_id=key,
            cancel_at="reconfigure",
        )
        check(
            "Legacy entry keeps byte mode on edit",
            fields["write_mode"]["default"],
            "byte",
        )
        check("Cancelling connection edit preserves stored values", entry.data, legacy)

    def entity_for(kind, sub_id):
        entity = registry.async_get_entity_id(kind, "simatic", sub_id)
        assert entity is not None, (kind, sub_id)
        row = registry.async_get(entity)
        assert (row.config_subentry_id, row.config_entry_id) == (sub_id, key)
        return entity

    async def add(kind, data):
        before = set(entry.subentries)
        result = await form(entries.subentries, (key, kind), data)
        assert result["type"] == "create_entry", result
        (sub_id,) = entry.subentries.keys() - before
        return sub_id, entity_for(kind, sub_id)

    control = {"db_number": 10, "start_offset": 0}
    light = dict(
        control,
        name="Lamp",
        bit_offset=0,
        mode="toggle",
        sensor_area="db",
        sensor_db_number=10,
        sensor_start_offset=1,
        sensor_bit_offset=0,
    )
    up = dict(
        control,
        name="Up",
        bit_offset=1,
        mode="pulse",
        pulse_ms=10,
        sensor_area="pa",
        sensor_start_offset=2,
        sensor_bit_offset=0,
    )
    down = dict(up, name="Down", bit_offset=2, sensor_bit_offset=1)

    direct = {
        "name": "Direct blind",
        "cover_source": "direct",
        "up": {k: up[k] for k in drive_fields},
        "down": {k: down[k] for k in drive_fields},
        "estimate_position": True,
        **timing,
    }
    sensor_id = "sensor.blind_height"
    bare_direct = {k: direct[k] for k in ("name", "cover_source", "up", "down")}
    external = dict(bare_direct, position_mode="external", position_entity=sensor_id)

    async def external_blind():
        """Check the frontend schema, defaults, errors and edit round trip."""
        covers = (key, "cover")
        hass.states.async_set(sensor_id, "40")
        fields = await form(entries.subentries, covers, external, cancel_at="external")
        selector = fields["position_entity"]["selector"]["entity"]
        check(
            "Picker restricts position sources to sensors and number helpers",
            selector["filter"],
            [{"domain": ["sensor", "input_number"]}],
        )
        check(
            "External position defaults to a percentage without height",
            {k: fields[k]["default"] for k in sensor_defaults},
            sensor_defaults,
        )
        if FORCE_READ_ONLY:
            check(
                "Observation hides external target options",
                "target_limits" in fields,
                False,
            )
        else:
            limits = fields["target_limits"]
            check(
                "Opening the limits shows populated inputs",
                limits["default"],
                limit_defaults,
            )
            check(
                "External travel limits collapsed by default", limits["expanded"], False
            )
            check(
                "External target limits",
                {item["name"]: item["default"] for item in limits["schema"]},
                limit_defaults,
            )
            check(
                "External control is opt-in",
                fields["target_position_enabled"]["default"],
                False,
            )
        invalid = [
            {"position_open": 0.0},
            {"position_entity": "switch.unrelated"},
            {"sensor_max_age_s": 0.0},
            {"sensor_max_age_s": 3601.0},
            {"height_cm": -1},
        ]
        if not FORCE_READ_ONLY:
            invalid.extend(
                [
                    {"target_limits": {"max_runtime_s": 901.0}},
                    {"target_limits": {"sensor_timeout_s": 0.0}},
                ]
            )
        for bad in invalid:
            try:
                result = await form(entries.subentries, covers, external | bad)
            except InvalidData as err:
                check(f"Invalid sensor field {bad}", bool(err.schema_errors), True)
            else:
                check(
                    f"Invalid sensor setting {bad}",
                    result["errors"]["base"],
                    "invalid_sensor",
                )
        check("Rejected sensors leave no partial cover", len(entry.subentries), 0)
        uid, blind = await add("cover", external)
        defaults = dict(
            bare_direct,
            position_entity=sensor_id,
            estimate_position=False,
            target_position_enabled=False,
            **sensor_defaults,
            **limit_defaults,
        )
        check("External defaults stored flat", entry.subentries[uid].data, defaults)
        attrs = hass.states.get(blind).attributes
        check(
            "The selected source populates the cover without centimetres",
            (
                attrs["position_source"],
                attrs["position_entity"],
                attrs["current_position"],
                attrs.get("opening_height_cm"),
            ),
            ("external", sensor_id, 40, None),
        )
        try:
            await service("simatic.set_estimated_position", blind, position=30)
        except HomeAssistantError as err:
            check(
                "External reference belongs to the source",
                err.translation_key,
                "sensor_reference",
            )
        else:
            raise AssertionError("An external source accepted an estimated position")
        edit = {"source": "reconfigure", "subentry_id": uid}
        fields = await form(
            entries.subentries, covers, external, cancel_at="reconfigure", **edit
        )
        check(
            "Editing the external source selects its mode",
            fields["position_mode"]["default"],
            "external",
        )
        calibration = {
            "position_closed": 82.5,
            "position_open": -2.5,
            "height_cm": 170.0,
            "sensor_max_age_s": 12.0,
        }
        custom_limits = {"max_runtime_s": 70.0, "sensor_timeout_s": 5.0}
        if FORCE_READ_ONLY:
            # An observation build may edit an existing control installation.
            entries.async_update_subentry(
                entry,
                entry.subentries[uid],
                data=dict(defaults, target_position_enabled=True, **custom_limits),
            )
            await hass.async_block_till_done()
        configured = dict(
            external,
            **calibration,
            target_position_enabled=True,
            target_limits=custom_limits,
        )
        await form(entries.subentries, covers, configured, **edit)
        check(
            "Descending calibration and target limits survive a save",
            entry.subentries[uid].data,
            dict(
                defaults, **calibration, target_position_enabled=True, **custom_limits
            ),
        )
        attrs = hass.states.get(blind).attributes
        check(
            "Edited calibration converts a descending value to percent and height",
            (attrs["current_position"], attrs["opening_height_cm"]),
            (50, 85.0),
        )
        fields = await form(
            entries.subentries, covers, external, cancel_at="external", **edit
        )
        check(
            "Reopening an external source keeps its entity and readings",
            {
                k: fields[k]
                .get("description", {})
                .get("suggested_value", fields[k].get("default"))
                for k in calibration.keys() | {"position_entity"}
            },
            dict(calibration, position_entity=sensor_id),
        )
        if not FORCE_READ_ONLY:
            check(
                "Saved external limits prefilled on edit",
                {
                    item["name"]: item["default"]
                    for item in fields["target_limits"]["schema"]
                },
                custom_limits,
            )
            fields = await form(
                entries.subentries, covers, direct, cancel_at="position", **edit
            )
            check(
                "Switch to estimation resets target opt-in",
                fields["target_position_enabled"]["default"],
                False,
            )
        await form(entries.subentries, covers, direct, **edit)
        check(
            "Estimate replaces sensor settings and requires a fresh opt-in",
            entry.subentries[uid].data,
            dict(direct, **delay_defaults, target_position_enabled=False),
        )
        entries.async_update_subentry(entry, entry.subentries[uid], data=direct)
        await hass.async_block_till_done()
        fields = await form(
            entries.subentries, covers, direct, cancel_at="reconfigure", **edit
        )
        check(
            "Beta 4 data selects estimation without migration",
            (fields["position_mode"]["default"], entry.subentries[uid].data),
            ("estimated", direct),
        )
        # An estimated cover with an existing opt-in must not enable an external drive.
        current = entry.subentries[uid]
        entries.async_update_subentry(
            entry, current, data=dict(current.data, target_position_enabled=True)
        )
        await hass.async_block_till_done()
        await form(entries.subentries, covers, external, **edit)
        check(
            "Switch to sensor clears estimation and target opt-in",
            entry.subentries[uid].data,
            defaults,
        )
        await form(entries.subentries, covers, bare_direct, **edit)
        check(
            "No position source drops all external options",
            entry.subentries[uid].data,
            dict(bare_direct, estimate_position=False),
        )
        check("All modes retain the cover identity", entity_for("cover", uid), blind)
        entries.async_remove_subentry(entry, uid)
        await hass.async_block_till_done()
        check("External position setup never sends a pulse", plc.writes, [])

    async def direct_blind():
        """Create a single native cover, with no switch subentries on the PLC."""
        covers = (key, "cover")
        fields = await form(entries.subentries, covers, direct, cancel_at="user")
        check(
            "First cover needs no switches", fields["cover_source"]["default"], "direct"
        )
        check("Position source is opt-in", fields["position_mode"]["default"], "none")
        check(
            "All position sources shown without a dropdown",
            fields["position_mode"]["selector"]["select"]["mode"],
            "list",
        )
        check(
            "All three position modes are offered",
            fields["position_mode"]["selector"]["select"]["options"],
            ["none", "estimated", "external"],
        )
        for step in ("direct_up", "direct_down"):
            fields = await form(entries.subentries, covers, direct, cancel_at=step)
            check(
                f"Blank addresses for {step}",
                all(
                    fields[name].get("default") in (None, "")
                    for name in drive_fields - {"pulse_ms"}
                ),
                True,
            )
            check(f"Default impulse for {step}", fields["pulse_ms"]["default"], 100)
        fields = await form(entries.subentries, covers, direct, cancel_at="position")
        section = fields["additional_delays"]
        check(
            "All delays visible at first expansion",
            section["default"],
            dict(delay_defaults, delay_up_s=0.0),
        )
        check("Optional start delays collapsed", section["expanded"], False)
        check(
            "All three delays default to zero",
            {item["name"]: item["default"] for item in section["schema"]},
            dict(delay_defaults, delay_up_s=0.0),
        )
        if FORCE_READ_ONLY:
            check(
                "Observation hides targets", "target_position_enabled" in fields, False
            )
        else:
            check(
                "Position targets require a separate opt-in",
                fields["target_position_enabled"]["default"],
                False,
            )
        for label, bad in (
            ("Repeated command", dict(direct, down=dict(direct["down"], bit_offset=1))),
            (
                "Shared direction feedback",
                dict(direct, down=dict(direct["down"], sensor_bit_offset=0)),
            ),
            (
                "Different PA bytes",
                dict(direct, down=dict(direct["down"], sensor_start_offset=3)),
            ),
            ("Invalid running time", dict(direct, travel_up_s=0.0)),
            (
                "Negative start delay",
                dict(direct, additional_delays={"delay_start_s": -0.1}),
            ),
            (
                "Excessive closing delay",
                dict(direct, additional_delays={"delay_down_s": 30.1}),
            ),
        ):
            try:
                result = await form(entries.subentries, covers, bad)
            except InvalidData as err:
                check(label + " refused by form schema", bool(err.schema_errors), True)
            else:
                check(label + " refused", result["type"], "form")
        check(
            "Cancelled and invalid direct blinds leave no entries",
            len(entry.subentries),
            0,
        )

        uid, blind = await add("cover", direct)
        data = entry.subentries[uid].data
        check(
            "Legacy position input defaults to estimation only",
            data,
            dict(direct, **delay_defaults, target_position_enabled=False),
        )
        check(
            "Only the native cover is registered",
            [
                item.entity_id
                for item in er.async_entries_for_config_entry(registry, key)
            ],
            [blind],
        )
        check("Direct setup never writes", plc.writes, [])
        for label, kind, candidate in (
            ("Direct on direct", "cover", direct),
            ("Button on up", "button", dict(control, name="Taken", bit_offset=1)),
            ("Switch on down", "switch", down),
        ):
            result = await form(entries.subentries, (key, kind), candidate)
            check(label + " refused", result["errors"]["base"], "duplicate_control")
        clash = dict(
            direct,
            up=dict(direct["up"], bit_offset=3),
            down=dict(direct["down"], bit_offset=4),
        )
        result = await form(entries.subentries, covers, clash)
        check(
            "Duplicate direct motion feedback refused",
            result["errors"]["base"] in ("ambiguous_feedback", "invalid_pair"),
            True,
        )

        def attr(name):
            return hass.states.get(blind).attributes.get(name)

        check("Unreferenced estimate stays unknown", attr("current_position"), None)
        check(
            "Estimation cannot request motor targets",
            attr("supported_features"),
            CoverEntityFeature.OPEN
            | CoverEntityFeature.CLOSE
            | CoverEntityFeature.STOP,
        )
        reference = "simatic.set_estimated_position"
        await service(reference, blind, position=50)
        check("Manual reference in percent open", attr("current_position"), 50)
        check("Estimated opening height", attr("opening_height_cm"), 117.5)
        check("The source identifies an estimate", attr("position_source"), "estimated")
        check("Reference never drives the blind", plc.writes, [])
        check(
            "No slider to drive to an estimated target",
            attr("supported_features") & CoverEntityFeature.SET_POSITION,
            0,
        )
        previous_hub = entry.runtime_data
        await entries.async_reload(key)
        await hass.async_block_till_done()
        check("Detached old motion listener", len(previous_hub._motion_listeners), 0)
        check("Resting estimate restored after reload", attr("current_position"), 50)
        # A wall switch changes the output between polls, independently of HA.
        plc.pa[2] = 2
        try:
            await service(reference, blind, position=100)
        except HomeAssistantError:
            check("Moving blind refuses calibration", plc.writes, [])
        else:
            raise AssertionError("A moving blind accepted a manual reference")
        await service("homeassistant.update_entity", blind)
        check("Direct PA change is visible", state(blind), "closing")
        await asyncio.sleep(0.2)
        await service("homeassistant.update_entity", blind)
        check(
            "Unchanged active PA advances estimate",
            0 < attr("current_position") < 50,
            True,
        )
        plc.pa[2] = 0
        await service("homeassistant.update_entity", blind)
        check(
            "Wall switch advances position estimate",
            0 < attr("current_position") < 50,
            True,
        )
        check("No simulated motor command from estimation", plc.writes, [])
        if FORCE_READ_ONLY:
            try:
                await service("cover.open_cover", blind)
            except HomeAssistantError as err:
                check(
                    "Direct cover obeys observation mode",
                    err.translation_key,
                    "read_only",
                )
            else:
                raise AssertionError("Direct cover bypassed observation mode")
            check("No direct pulse in observation mode", plc.writes, [])
        else:
            for action, expected in (
                ("open_cover", "opening"),
                ("stop_cover", "open"),
                ("close_cover", "closing"),
                ("stop_cover", "open"),
            ):
                await service("cover." + action, blind)
                check(f"Direct cover {action}", state(blind), expected)
            check(
                "Direct cover uses only the configured impulses",
                plc.writes,
                [2, 0, 2, 0, 4, 0, 4, 0],
            )
            plc.writes.clear()
        # Unknown feedback and a wiring/timing change invalidate the reference.
        plc.pa[2] = 3
        await service("homeassistant.update_entity", blind)
        check("Contradictory motion disables estimate", state(blind), "unavailable")
        plc.pa[2] = 0
        await service("homeassistant.update_entity", blind)
        check(
            "Recovered blind has no fabricated position", attr("current_position"), None
        )
        await service(reference, blind, position=25)
        plc.pa[2] = 1
        await service("homeassistant.update_entity", blind)
        await entries.async_unload(key)
        plc.pa[2] = 0
        await entries.async_setup(key)
        await hass.async_block_till_done()
        check(
            "No restoration across interrupted motion", attr("current_position"), None
        )
        await service(reference, blind, position=25)
        edit = {"source": "reconfigure", "subentry_id": uid}
        fields = await form(
            entries.subentries, covers, direct, cancel_at="reconfigure", **edit
        )
        check(
            "Editing an estimate selects its mode",
            fields["position_mode"]["default"],
            "estimated",
        )
        fields = await form(
            entries.subentries, covers, direct, cancel_at="position", **edit
        )
        check(
            "Timing values prefilled on edit",
            {
                name: field.get("description", {}).get(
                    "suggested_value", field.get("default")
                )
                for name, field in fields.items()
                if name in timing
            },
            {k: v for k, v in timing.items() if k != "delay_up_s"},
        )
        check(
            "Existing opening delay survives the move to the optional section",
            {
                item["name"]: item["default"]
                for item in fields["additional_delays"]["schema"]
            },
            dict(delay_defaults, delay_up_s=timing["delay_up_s"]),
        )
        await form(entries.subentries, covers, dict(direct, height_cm=170.0), **edit)
        check(
            "Changed dimensions discard the old estimate",
            attr("current_position"),
            None,
        )
        if FORCE_READ_ONLY:
            # Simulate a previous configuration from the control package.
            current = entry.subentries[uid]
            entries.async_update_subentry(
                entry, current, data=dict(current.data, target_position_enabled=True)
            )
            await hass.async_block_till_done()
        advanced = dict(
            direct, additional_delays=extra_delays, target_position_enabled=True
        )
        await form(entries.subentries, covers, advanced, **edit)
        check(
            "Editing preserves a flat estimate and target configuration",
            entry.subentries[uid].data,
            dict(direct, **extra_delays, target_position_enabled=True),
        )
        fields = await form(
            entries.subentries, covers, advanced, cancel_at="position", **edit
        )
        section = fields["additional_delays"]
        check(
            "Editing retains nested delay values in the frontend",
            section["default"],
            dict(extra_delays, delay_up_s=timing["delay_up_s"]),
        )
        check("Configured delays expanded on edit", section["expanded"], True)
        check(
            "Configured delays prefilled on edit",
            {item["name"]: item["default"] for item in section["schema"]},
            dict(extra_delays, delay_up_s=timing["delay_up_s"]),
        )
        if not FORCE_READ_ONLY:
            check(
                "Target opt-in prefilled on edit",
                fields["target_position_enabled"]["default"],
                True,
            )
            await form(
                entries.subentries,
                covers,
                dict(direct, target_position_enabled=False),
                **edit,
            )
            check(
                "Targets can be disabled while keeping hidden delay values",
                entry.subentries[uid].data,
                dict(direct, **extra_delays, target_position_enabled=False),
            )
        check("Reconfiguration does not pulse the drive", plc.writes, [])
        result = await form(
            entries.subentries, covers, dict(direct, estimate_position=False), **edit
        )
        check("Estimation can be disabled", result["reason"], "reconfigure_successful")
        check(
            "No old timing fields after disabling",
            entry.subentries[uid].data.keys()
            & (timing.keys() | extra_delays.keys() | {"target_position_enabled"}),
            set(),
        )
        check("Same cover identity after edit", entity_for("cover", uid), blind)
        check("No stale estimated position", attr("current_position"), None)
        try:
            await service(reference, blind, position=50)
        except HomeAssistantError:
            check("Cannot set a disabled estimate", attr("current_position"), None)
        else:
            raise AssertionError("A blind without estimation accepted a reference")
        entries.async_remove_subentry(entry, uid)
        await hass.async_block_till_done()
        check("No orphaned direct cover", registry.async_get(blind), None)
        check("No command on edit or removal", plc.writes, [])

    await direct_blind()
    await external_blind()

    async def separate_light():
        """One native light owns both addresses. Extras are tied to feedback."""
        lights = (key, "light")
        off = dict(control, bit_offset=1)
        pair = dict(light, mode="separate", off_control=off)
        defaults = {"invert_feedback": False, "confirm_timeout": 2.5}
        options = {"invert_feedback": True, "confirm_timeout": 1.3}
        fields = await form(entries.subentries, lights, pair, cancel_at="user")
        modes = fields["mode"]["selector"]["select"]
        check("Light defaults to a single toggle", fields["mode"]["default"], "toggle")
        check("Light modes visible", modes["mode"], "list")
        check(
            "Light modes",
            set(modes["options"]),
            {"separate", "toggle", "level", "pulse"},
        )
        fields = await form(entries.subentries, lights, pair, cancel_at="off_control")
        check(
            "OFF never copies the ON bit",
            [f.get("description", {}).get("suggested_value") for f in fields.values()],
            [None] * 3,
        )
        fields = await form(entries.subentries, lights, pair, cancel_at="feedback")
        section = fields["feedback_options"]
        check("Optional feedback details collapsed", section["expanded"], False)
        check("Feedback defaults visible on expansion", section["default"], defaults)
        check(
            "Each feedback field has a default",
            {item["name"]: item["default"] for item in section["schema"]},
            defaults,
        )
        for bad, reason in (
            ({"sensor_area": "none"}, "missing_status"),
            ({"off_control": dict(off, bit_offset=0)}, "duplicate_control"),
            ({"off_control": dict(off, bit_offset=8)}, "bit_range"),
            ({"sensor_start_offset": 0}, "status_is_command"),
            ({"sensor_start_offset": 0, "sensor_bit_offset": 1}, "status_is_command"),
        ):
            result = await form(entries.subentries, lights, pair | bad)
            check(f"Invalid pair {bad} refused", result["errors"]["base"], reason)
        for value in (0, 30.1):
            try:
                result = await form(
                    entries.subentries,
                    lights,
                    dict(pair, feedback_options={"confirm_timeout": value}),
                )
            except InvalidData as err:
                check(
                    f"Timeout {value} rejected by selector",
                    bool(err.schema_errors),
                    True,
                )
            else:
                check(
                    f"Timeout {value} refused",
                    result["errors"]["base"],
                    "invalid_timeout",
                )
        check("No invalid pair persisted", len(entry.subentries), 0)
        uid, name = await add("light", dict(pair, feedback_options=options))
        edit = {"source": "reconfigure", "subentry_id": uid}
        stored = entry.subentries[uid].data
        check(
            "Only OFF is nested in storage",
            stored,
            dict(pair, **options, pulse_ms=10),
        )
        fields = await form(
            entries.subentries, lights, pair, cancel_at="off_control", **edit
        )
        check(
            "Edit preselects the OFF address",
            {k: f["description"]["suggested_value"] for k, f in fields.items()},
            {k: str(v) for k, v in off.items()},
        )
        fields = await form(
            entries.subentries, lights, pair, cancel_at="feedback", **edit
        )
        section = fields["feedback_options"]
        check("Custom feedback settings visible on edit", section["default"], options)
        for kind, other in (
            ("cover", direct),
            ("button", dict(off, name="Conflict")),
            ("light", dict(pair, bit_offset=2)),
        ):
            result = await form(entries.subentries, (key, kind), other)
            check(
                f"OFF reserved against {kind}",
                result["errors"]["base"],
                "duplicate_control",
            )
        raw = dict(light, mode="pulse", feedback_options={"invert_feedback": True})
        fields = await form(
            entries.subentries, lights, raw, cancel_at="feedback", **edit
        )
        check(
            "Raw pulses offer inversion only",
            [field["name"] for field in fields["feedback_options"]["schema"]],
            ["invert_feedback"],
        )
        await form(entries.subentries, lights, raw, **edit)
        updated = entry.subentries[uid].data
        check(
            "No old address or timer on pulse",
            set(updated) & {"off_control", "confirm_timeout"},
            set(),
        )
        check("Pulse keeps inversion", updated["invert_feedback"], True)
        await form(
            entries.subentries,
            lights,
            dict(light, mode="level", sensor_area="none"),
            **edit,
        )
        check(
            "No feedback options without a sensor",
            set(entry.subentries[uid].data) & (feedback_fields | defaults.keys()),
            set(),
        )
        check("Changing light modes keeps the entity", entity_for("light", uid), name)
        button_uid, _ = await add("button", dict(off, name="Released"))
        result = await form(entries.subentries, lights, pair, **edit)
        check(
            "Edited OFF cannot claim a button",
            result["errors"]["base"],
            "duplicate_control",
        )
        for sub_id in (uid, button_uid):
            entries.async_remove_subentry(entry, sub_id)
            await hass.async_block_till_done()
        check("Light wizard and edits never write", plc.writes, [])

    await separate_light()

    fields = await form(entries.subentries, (key, "light"), light, cancel_at="control")
    check(
        "New control DB is blank",
        fields["db_number"].get("default") in (None, ""),
        True,
    )
    fields = await form(entries.subentries, (key, "light"), light, cancel_at="feedback")
    check(
        "New feedback DB is blank",
        fields["sensor_db_number"].get("default") in (None, ""),
        True,
    )
    check("Cancelling on the last page creates no device", len(entry.subentries), 0)
    for label, kind, data in (
        ("Zero DB", "light", dict(light, db_number=0)),
        ("Decimal DB", "light", dict(light, db_number="10.1")),
        ("Blank byte", "light", dict(light, start_offset="")),
        (
            "Missing command DB",
            "light",
            {k: v for k, v in light.items() if k != "db_number"},
        ),
        ("Invalid command bit", "switch", dict(up, bit_offset=8)),
        ("Invalid PA bit", "switch", dict(up, sensor_bit_offset=8)),
        ("Invalid DB byte", "light", dict(light, start_offset=2**21)),
        (
            "Missing PA bit",
            "switch",
            {k: v for k, v in up.items() if k != "sensor_bit_offset"},
        ),
        (
            "Missing DB number",
            "light",
            {k: v for k, v in light.items() if k != "sensor_db_number"},
        ),
        ("Toggle without feedback", "light", dict(control, name="Bad", bit_offset=0)),
        ("Feedback on control bit", "light", dict(light, sensor_start_offset=0)),
        ("Excessive pulse duration", "switch", dict(up, pulse_ms=2001)),
    ):
        try:
            result = await form(entries.subentries, (key, kind), data)
        except InvalidData as err:
            # Required fields can be rejected by the HA schema before the step.
            check(label + " refused by form schema", bool(err.schema_errors), True)
        else:
            check(label + " refused", result["type"], "form")
    check("No partial data saved", len(entry.subentries), 0)

    lamp_id, lamp = await add("light", light)
    stored = entry.subentries[lamp_id].data
    check(
        "Address fields are stored as integers",
        {field: stored[field] for field in address_fields | feedback_fields},
        {field: light[field] for field in address_fields | feedback_fields},
    )
    edit_lamp = {"source": "reconfigure", "subentry_id": lamp_id}
    await form(
        entries.subentries,
        (key, "light"),
        dict(light, name="Discard", bit_offset=7),
        cancel_at="feedback",
        **edit_lamp,
    )
    check(
        "Cancelling a partial edit preserves all settings",
        entry.subentries[lamp_id].data,
        stored,
    )
    await form(
        entries.subentries, (key, "light"), dict(light, sensor_area="pa"), **edit_lamp
    )
    check(
        "Switching to PA discards the DB number",
        "sensor_db_number" in entry.subentries[lamp_id].data,
        False,
    )
    await form(
        entries.subentries,
        (key, "light"),
        dict(light, mode="level", sensor_area="none"),
        **edit_lamp,
    )
    check(
        "Held bit without feedback drops obsolete fields",
        set(entry.subentries[lamp_id].data) & (feedback_fields | {"pulse_ms"}),
        set(),
    )
    await form(entries.subentries, (key, "light"), light, **edit_lamp)
    check(
        "Returning to DB feedback restores original mapping",
        entry.subentries[lamp_id].data,
        stored,
    )
    device_id = registry.async_get(lamp).device_id
    assert device_id is not None
    check(
        "Light registered as a device",
        ("simatic", lamp_id) in devices.async_get(device_id).identifiers,
        True,
    )
    result = await form(entries.subentries, (key, "switch"), dict(up, bit_offset=0))
    check(
        "Cross-platform duplicate address refused",
        result["errors"]["base"],
        "duplicate_control",
    )
    plc.pa[2] = 1
    up_id, up_switch = await add("switch", up)
    check("PA without a dummy DB", state(up_switch), "on")
    down_id, down_switch = await add("switch", down)
    check("Independent bits in the same PA byte", state(down_switch), "off")
    other_id, _ = await add(
        "switch", dict(down, name="Other blind", bit_offset=7, sensor_start_offset=3)
    )
    blind_data = {"name": "Blind", "up_id": up_id, "down_id": down_id}
    fields = await form(
        entries.subentries, (key, "cover"), blind_data, cancel_at="user"
    )
    check(
        "Wizard offers both sources when there is a pair",
        fields["cover_source"]["selector"]["select"]["options"],
        ["existing", "direct"],
    )
    result = await form(entries.subentries, (key, "cover"), direct)
    check(
        "Direct registration cannot reuse a switch command",
        result["errors"]["base"],
        "duplicate_control",
    )
    result = await form(
        entries.subentries,
        (key, "cover"),
        dict(direct, up=dict(direct["up"], bit_offset=3)),
    )
    check(
        "Direct registration cannot reuse switch feedback",
        result["errors"]["base"] in ("ambiguous_feedback", "invalid_pair"),
        True,
    )
    fields = await form(
        entries.subentries, (key, "cover"), blind_data, cancel_at="choose_up"
    )
    check(
        "New blind has no automatic up direction",
        not fields["up_id"].get("default"),
        True,
    )
    fields = await form(
        entries.subentries, (key, "cover"), blind_data, cancel_at="direction"
    )
    options = fields["down_id"]["selector"]["select"]["options"]
    check(
        "New blind has no automatic down direction",
        not fields["down_id"].get("default"),
        True,
    )
    check(
        "Only a compatible down switch is offered",
        [option["value"] for option in options],
        [down_id],
    )
    check("Cancelled blind leaves both switches available", len(entry.subentries), 4)
    for field, reason in (("up_id", "choose_up"), ("down_id", "choose_down")):
        # HA auto-selects the first option of a required dropdown. Leave it
        # blank in the UI and require a deliberate choice on the server.
        incomplete = {k: v for k, v in blind_data.items() if k != field}
        result = await form(entries.subentries, (key, "cover"), incomplete)
        check(
            f"Missing {field} prompts for direction", result["errors"]["base"], reason
        )
    check("Incomplete pair never creates a blind", len(entry.subentries), 4)
    estimated_id, estimated = await add(
        "cover",
        dict(
            blind_data,
            estimate_position=True,
            additional_delays=extra_delays,
            target_position_enabled=True,
            **timing,
        ),
    )
    check(
        "Existing switches support the same delays and optional target mode",
        entry.subentries[estimated_id].data,
        dict(
            blind_data,
            estimate_position=True,
            target_position_enabled=not FORCE_READ_ONLY,
            **timing,
            **extra_delays,
        ),
    )
    check(
        "An estimated linked blind keeps the original buttons",
        (entity_for("switch", up_id), entity_for("switch", down_id)),
        (up_switch, down_switch),
    )
    check(
        "Linked blind tracks current movement without inventing a position",
        (
            state(estimated),
            hass.states.get(estimated).attributes.get("current_position"),
        ),
        ("opening", None),
    )
    plc.pa[2] = 0
    await service("homeassistant.update_entity", estimated)
    await service("simatic.set_estimated_position", estimated, position=0)
    check(
        "A zero reference means fully closed",
        (
            state(estimated),
            hass.states.get(estimated).attributes.get("current_position"),
        ),
        ("closed", 0),
    )
    entries.async_remove_subentry(entry, estimated_id)
    await hass.async_block_till_done()
    helper = "input_number.opening"
    hass.states.async_set(helper, "20")
    linked_id, linked = await add(
        "cover",
        dict(
            blind_data,
            position_mode="external",
            position_entity=helper,
            position_closed=100,
            position_open=0,
            target_position_enabled=True,
        ),
    )
    check(
        "Linked switches also accept a descending number helper",
        entry.subentries[linked_id].data,
        dict(
            blind_data,
            estimate_position=False,
            position_entity=helper,
            position_closed=100,
            position_open=0,
            target_position_enabled=not FORCE_READ_ONLY,
            height_cm=0,
            sensor_max_age_s=10,
            **limit_defaults,
        ),
    )
    check(
        "Linked sensor source keeps both buttons",
        (entity_for("switch", up_id), entity_for("switch", down_id)),
        (up_switch, down_switch),
    )
    check(
        "Closed percentage from number helper becomes open percentage",
        hass.states.get(linked).attributes["current_position"],
        80,
    )
    entries.async_remove_subentry(entry, linked_id)
    await hass.async_block_till_done()
    plc.pa[2] = 1
    entries.async_remove_subentry(entry, other_id)
    await hass.async_block_till_done()

    # A legacy light can have a DB and byte but no actual feedback bit.
    incomplete_light = ConfigSubentry(
        data=MappingProxyType(
            dict(
                control,
                name="Partial",
                bit_offset=5,
                sensor_db_number=10,
                sensor_start_offset=1,
            )
        ),
        subentry_type="light",
        title="Partial",
        unique_id=None,
    )
    entries.async_add_subentry(entry, incomplete_light)
    await hass.async_block_till_done()
    broken = entity_for("light", incomplete_light.subentry_id)
    check("Partial DB feedback quarantined", state(broken), "unavailable")
    check("Healthy DB light still live", state(lamp), "off")
    check("Healthy PA switch still live", state(up_switch), "on")
    fields = await form(
        entries.subentries,
        (key, "light"),
        dict(light, mode="pulse", bit_offset=5),
        cancel_at="feedback",
        source="reconfigure",
        subentry_id=incomplete_light.subentry_id,
    )
    check(
        "Missing feedback bit stays blank",
        fields["sensor_bit_offset"].get("default"),
        None,
    )
    check(
        "No guessed bit suggested",
        fields["sensor_bit_offset"].get("description", {}).get("suggested_value"),
        None,
    )
    entries.async_remove_subentry(entry, incomplete_light.subentry_id)
    await hass.async_block_till_done()

    # The group has different commands but the same PA feedback as a room.
    # Keep both raw switches. A cover cannot tell which command to use for stop.
    alias_data = dict(down, name="Floor down", bit_offset=6)
    alias_id, alias_switch = await add("switch", alias_data)
    check("Shared PA feedback is readable", state(alias_switch), state(down_switch))
    fields = await form(
        entries.subentries, (key, "cover"), blind_data, cancel_at="user"
    )
    check(
        "Wizard excludes ambiguous directions",
        fields["cover_source"]["selector"]["select"]["options"],
        ["direct"],
    )
    mixed = ConfigSubentry(
        data=MappingProxyType(dict(blind_data, down_id=alias_id)),
        subentry_type="cover",
        title="Mixed",
        unique_id=None,
    )
    entries.async_add_subentry(entry, mixed)
    await hass.async_block_till_done()
    mixed_cover = entity_for("cover", mixed.subentry_id)
    check("Persisted mixed cover blocked", state(mixed_cover), "unavailable")
    check("Separate room switch still available", state(up_switch), "on")
    check("Ambiguous cover setup made no writes", plc.writes, [])
    entries.async_remove_subentry(entry, mixed.subentry_id)
    await hass.async_block_till_done()

    # Explicitly mark the floor command. Only the room button can now be linked.
    edit_alias = {"source": "reconfigure", "subentry_id": alias_id}
    fields = await form(
        entries.subentries,
        (key, "switch"),
        alias_data,
        cancel_at="feedback",
        **edit_alias,
    )
    check("Group marking is opt-in", fields["group_command"]["default"], False)
    check(
        "Ordinary PA switches have no group flag",
        "group_command" in entry.subentries[alias_id].data,
        False,
    )
    result = await form(
        entries.subentries,
        (key, "switch"),
        dict(alias_data, group_command=True),
        **edit_alias,
    )
    check(
        "Marking a floor command succeeds", result["reason"], "reconfigure_successful"
    )
    check(
        "Floor command is explicitly marked",
        entry.subentries[alias_id].data["group_command"],
        True,
    )
    check(
        "Floor switch identity is preserved",
        entity_for("switch", alias_id),
        alias_switch,
    )
    plc.pa[2] = 2
    await service("homeassistant.update_entity", [alias_switch, down_switch])
    check(
        "Marked floor command still reports PA feedback",
        (state(alias_switch), state(down_switch)),
        ("on", "on"),
    )
    fields = await form(
        entries.subentries, (key, "cover"), blind_data, cancel_at="direction"
    )
    check(
        "Only the individual direction is eligible after group marking",
        [
            option["value"]
            for option in fields["down_id"]["selector"]["select"]["options"]
        ],
        [down_id],
    )
    linked_id, linked = await add("cover", blind_data)
    check("Individual blind follows the shared PA bit", state(linked), "closing")
    result = await form(
        entries.subentries,
        (key, "switch"),
        dict(down, group_command=True),
        source="reconfigure",
        subentry_id=down_id,
    )
    check(
        "Cannot turn a linked direction into a group",
        result["errors"]["base"],
        "linked_switch",
    )
    check(
        "Rejected change preserves the room button",
        "group_command" in entry.subentries[down_id].data,
        False,
    )
    result = await form(
        entries.subentries,
        (key, "switch"),
        dict(alias_data, group_command=False),
        **edit_alias,
    )
    check(
        "Cannot make a linked signal ambiguous again",
        result["errors"]["base"],
        "linked_switch",
    )
    check("Group assignment changes never pulse a motor", plc.writes, [])
    plc.pa[2] = 1
    entries.async_remove_subentry(entry, linked_id)
    await hass.async_block_till_done()
    await form(
        entries.subentries,
        (key, "switch"),
        dict(alias_data, group_command=False),
        **edit_alias,
    )
    check(
        "Clearing the flag removes its stored key",
        "group_command" in entry.subentries[alias_id].data,
        False,
    )
    entries.async_remove_subentry(entry, alias_id)
    await hass.async_block_till_done()
    plc.pa_reads = 0
    await service("homeassistant.update_entity", [up_switch, down_switch])
    check("Two switches share a single PA read per refresh", plc.pa_reads, 1)
    result = await form(
        entries.subentries,
        (key, "light"),
        dict(light, name="Renamed"),
        source="reconfigure",
        subentry_id=lamp_id,
    )
    check("Edit existing light", result["reason"], "reconfigure_successful")
    check("Stable entity after edit", entity_for("light", lamp_id), lamp)
    check("Registry ID unchanged", registry.async_get(lamp).unique_id, lamp_id)
    check("Device ID unchanged", registry.async_get(lamp).device_id, device_id)

    reconfigure = {"source": "reconfigure", "entry_id": key}
    result = await form(entries.flow, "simatic", offline, **reconfigure)
    check("Unreachable change is rejected", result["type"], "form")
    check("Failed change preserves endpoint", entry.data["host"], target["host"])
    check("Failed change leaves hub loaded", entry.state.name, "LOADED")
    other = "127.0.0.2"
    await form(entries.flow, "simatic", dict(target, host=other), **reconfigure)
    check("One probe and one reload", plc.connections[other], 2)
    check("Previous clients disconnected", len(plc.online), 1)
    check("Updated connection title", entry.title, other)
    check("Stable entity after reload", entity_for("switch", up_id), up_switch)
    check("Setup, validation and edits never write", plc.writes, [])

    if FORCE_READ_ONLY:
        # Run this branch against the extracted observation package. The
        # persisted entry uses a normal write method throughout the test.
        _, push = await add("button", dict(control, name="Press", bit_offset=3))
        _, blind = await add(
            "cover", {"name": "Blind", "up_id": up_id, "down_id": down_id}
        )
        for method in ("byte", "bit"):
            entries.async_update_entry(entry, data=dict(entry.data, write_mode=method))
            await hass.async_block_till_done()
            await form(
                entries.flow,
                "simatic",
                dict(entry.data),
                **reconfigure,
            )
            check("Stored write method unchanged", entry.data["write_mode"], method)
            for action, entity in [
                ("light.turn_on", lamp),
                ("switch.turn_off", up_switch),
                ("button.press", push),
                ("cover.stop_cover", blind),
                ("homeassistant.toggle", down_switch),
            ]:
                try:
                    await service(action, entity)
                except HomeAssistantError as err:
                    check(
                        f"Observation build blocks {action} ({method})",
                        err.translation_key,
                        "read_only",
                    )
                else:
                    raise AssertionError(f"Unexpected read-only success for {action}")
        plc.pa[2], plc.db[1] = 2, 1
        await service("homeassistant.update_entity", [lamp, up_switch, down_switch])
        check(
            "Observation build follows PA and DB",
            (state(blind), state(lamp)),
            ("closing", "on"),
        )
        check("Observation build has not written", plc.writes, [])
        await entries.async_unload(key)
        check("Observation build closed", len(plc.online), 0)
        print(f"PASS {len(checks)} observation checks")
        return

    await service("light.turn_on", lamp)
    check("Falling edge toggled lamp", (state(lamp), plc.writes), ("on", [1, 0]))
    await service("light.turn_on", lamp)
    check("Repeated on leaves lamp on", (state(lamp), plc.writes), ("on", [1, 0]))
    await service("light.turn_off", lamp)
    await service("light.turn_off", lamp)
    await service("light.turn_off", "all")
    check("Repeated off and all off", (state(lamp), plc.writes), ("off", [1, 0, 1, 0]))
    plc.db[1] = 1
    await service("light.turn_on", lamp)
    check("Physical change read before deciding to pulse", plc.writes, [1, 0, 1, 0])
    await service("light.turn_off", lamp)
    plc.writes.clear()

    plc.db[1] = 1  # physical switch changed after the last off report
    await service("homeassistant.toggle", lamp)
    if const.__version__ == "2025.11.0":
        # This HA release resolves light.toggle into turn_on using cached
        # is_on before calling the entity. It never calls our async_toggle.
        check(
            "Legacy HA resolved stale toggle to on, no duplicate pulse",
            (state(lamp), plc.writes),
            ("on", []),
        )
        await service("light.turn_off", lamp)
        check(
            "Explicit off after legacy toggle",
            (state(lamp), plc.writes),
            ("off", [1, 0]),
        )
    else:
        check(
            "Dashboard toggle uses fresh light feedback",
            (state(lamp), plc.writes),
            ("off", [1, 0]),
        )
    plc.writes.clear()

    await service("switch.turn_on", up_switch)
    check("Pulse on active direction still stops", (plc.pa[2], plc.writes), (0, [2, 0]))
    await service("switch.turn_off", up_switch)
    check("Existing off-as-pulse behavior retained", plc.writes, [2, 0, 2, 0])
    await service("homeassistant.toggle", up_switch)
    check("Dashboard toggle stops motion", plc.pa[2], 0)
    plc.writes.clear()

    _, button = await add(
        "button", dict(control, name="Push", bit_offset=3, pulse_ms=10)
    )
    _, level = await add(
        "switch", dict(control, name="Latch", bit_offset=4, mode="level")
    )
    check("Additional setup creates no pulse", plc.writes, [])
    await service("button.press", button)
    check("Button sends exactly one pulse", plc.writes, [8, 0])
    await service("switch.turn_on", level)
    check("Level stays high", (state(level), plc.db[0]), ("on", 16))
    await service("switch.turn_on", level)
    await service("switch.turn_off", level)
    check(
        "Level commands are idempotent",
        (state(level), plc.writes),
        ("off", [8, 0, 16, 0]),
    )

    # Load old 0.0.3 records directly, without running the config flow.
    plc.writes.clear()
    legacy_light = {k: v for k, v in light.items() if k not in ("mode", "sensor_area")}
    entries.async_update_subentry(entry, entry.subentries[lamp_id], data=legacy_light)
    await hass.async_block_till_done()
    await service("light.turn_off", lamp)
    check("Old light with DB feedback skips unnecessary off", plc.writes, [])
    legacy_up = {
        k: v for k, v in up.items() if k not in ("mode", "sensor_area", "pulse_ms")
    }
    legacy_up["sensor_db_number"] = 0
    plc.pa[2] = 1
    entries.async_update_subentry(entry, entry.subentries[up_id], data=legacy_up)
    await hass.async_block_till_done()
    check("Old switch with dummy status DB still reads PA", state(up_switch), "on")
    await service("switch.turn_on", up_switch)
    check("Old switch keeps stop behavior", (plc.pa[2], plc.writes), (0, [2, 0]))
    plc.writes.clear()
    old = ConfigSubentry(
        data=MappingProxyType(dict(control, name="Legacy", bit_offset=5)),
        subentry_type="light",
        title="Legacy",
        unique_id=None,
    )
    entries.async_add_subentry(entry, old)
    await hass.async_block_till_done()
    legacy = entity_for("light", old.subentry_id)
    check("Missing feedback is unknown", state(legacy), "unknown")
    entries.async_remove_subentry(entry, old.subentry_id)
    await hass.async_block_till_done()
    check("Subentry removal clears registry", registry.async_get(legacy), None)

    try:
        result = await form(
            entries.subentries,
            (key, "cover"),
            {"name": "Invalid", "up_id": up_id, "down_id": up_id},
        )
    except InvalidData as err:
        check(
            "Same direction refused by selector", "down_id" in err.schema_errors, True
        )
    else:
        check(
            "Same direction cannot be assigned twice",
            result["errors"]["base"],
            "invalid_pair",
        )
    _, cover = await add("cover", {"name": "Blind", "up_id": up_id, "down_id": down_id})
    before_alias = set(entry.subentries)
    result = await form(entries.subentries, (key, "switch"), alias_data)
    check(
        "New alias cannot invalidate blind", result["errors"]["base"], "linked_switch"
    )
    check("No alias saved", set(entry.subentries), before_alias)
    result = await form(
        entries.subentries,
        (key, "switch"),
        dict(up, mode="level"),
        source="reconfigure",
        subentry_id=up_id,
    )
    check(
        "Edit cannot break an existing cover pair",
        result["errors"]["base"],
        "linked_switch",
    )
    check("Idle cover has no invented end position", state(cover), "unknown")
    check(
        "No simulated percentage",
        hass.states.get(cover).attributes.get("current_position"),
        None,
    )
    await form(
        entries.flow, "simatic", dict(entry.data, write_mode="read_only"), **reconfigure
    )
    for action, entity in [
        ("light.turn_on", lamp),
        ("homeassistant.toggle", up_switch),
        ("button.press", button),
        ("switch.turn_on", level),
        ("cover.open_cover", cover),
        ("cover.stop_cover", cover),
    ]:
        try:
            await service(action, entity)
        except HomeAssistantError as err:
            check(f"Read-only mode blocks {action}", err.translation_key, "read_only")
        else:
            raise AssertionError(f"Unexpected read-only success for {action}")
    plc.pa[2] = 2
    await service("homeassistant.update_entity", down_switch)
    check("Read-only still reports physical motion", state(cover), "closing")
    plc.pa[2] = 0
    await form(
        entries.flow, "simatic", dict(entry.data, write_mode="byte"), **reconfigure
    )
    check("Read-only and return to normal made no writes", plc.writes, [])
    await service("cover.stop_cover", cover)
    check("Stop at rest is a no-op", plc.writes, [])
    await service("cover.open_cover", cover)
    await service("cover.open_cover", cover)
    check("Cover opens once", (state(cover), plc.writes), ("opening", [2, 0]))
    await service("cover.stop_cover", cover)
    check("Cover stops on active direction", (plc.pa[2], plc.writes), (0, [2, 0, 2, 0]))
    await service("cover.close_cover", cover)
    check("Cover closes", (state(cover), plc.pa[2]), ("closing", 2))
    await service("cover.stop_cover", cover)
    check("Close and stop pulses", plc.writes, [2, 0, 2, 0, 4, 0, 4, 0])

    check("Stopped cover returns to unknown", state(cover), "unknown")

    # A stop service must run concurrently with the cover's reversal delay.
    plc.writes.clear()
    await service("cover.open_cover", cover)
    async with asyncio.TaskGroup() as group:
        group.create_task(service("cover.close_cover", cover))
        await wait_state(cover, "unknown")
        try:
            await service("switch.turn_on", up_switch)
        except HomeAssistantError:
            check("Raw switch blocked during reversal", plc.writes, [2, 0, 2, 0])
        else:
            raise AssertionError("Raw switch bypassed cover reversal protection")
        await service("cover.stop_cover", cover)
    check("Stop during reversal prevents restart", plc.writes, [2, 0, 2, 0])
    check("No motion after a cancelled reversal", plc.pa[2], 0)

    plc.writes.clear()
    entries.async_remove_subentry(entry, down_id)
    await hass.async_block_till_done()
    check("Missing direction makes cover unavailable", state(cover), "unavailable")
    check("Missing direction causes no writes", plc.writes, [])

    plc.read_fault = True
    await service("homeassistant.update_entity", lamp)
    await wait_state(lamp, "unavailable")
    check("Communication failure invalidates states", state(up_switch), "unavailable")
    plc.db[1] = 1
    plc.read_fault = False
    await wait_state(lamp, "on")
    check("Fresh measurement after reconnect", state(up_switch), "off")
    check("No commands replayed on reconnect", plc.writes, [])

    plc.fail_release = True
    try:
        await service("light.turn_off", lamp)
    except HomeAssistantError:
        check("Release failure reaches the HA caller", plc.writes, [1])
    else:
        raise AssertionError("HA reported a successful action after a failed release")
    await entries.async_unload(key)
    check("Unloading does not replay a failed pulse", plc.writes, [1])
    check("No client left after unload", len(plc.online), 0)
    check(
        "Compatibility hub removed on unload",
        key in hass.data.get("simatic", {}),
        False,
    )
    plc.read_fault = True
    await entries.async_setup(key)
    await hass.async_block_till_done()
    check("Start with failed read schedules a retry", entry.state.name, "SETUP_RETRY")
    check("Startup failure cleans up hub", key in hass.data.get("simatic", {}), False)
    check("Startup failure leaves no session", len(plc.online), 0)
    check("Startup never clears a high control bit", plc.writes, [1])
    print(f"PASS {len(checks)} HA checks")


async def main():
    if {n for _, n in socket.if_nameindex()} != {"lo"} or any(
        Path("/config").iterdir()
    ):
        raise SystemExit("Run in a network-isolated container with an empty /config.")
    import snap7
    from homeassistant import bootstrap, const, runner
    from homeassistant.components import zeroconf

    print("HA", const.__version__, "python-snap7", snap7.__version__)
    root = Path("/config/homeassistant")
    shutil.copytree(
        "/src/custom_components/simatic", root / "custom_components/simatic"
    )
    (root / ".HA_VERSION").write_text(const.__version__)
    (root / "configuration.yaml").write_text("homeassistant:\n  name: Simatic test\n")
    plc = Controller()
    with (
        patch.object(snap7.client, "Client", partial(Client, plc)),
        patch.object(
            zeroconf, "_async_get_zc_args", return_value={"interfaces": ["127.0.0.1"]}
        ),
    ):
        hass = await bootstrap.async_setup_hass(
            runner.RuntimeConfig(config_dir=str(root), skip_pip=True, log_no_color=True)
        )
        assert hass is not None
        try:
            await hass.async_start()
            await hass.async_block_till_done()
            await exercise(hass, plc)
        finally:
            await hass.async_stop(force=True)


if __name__ == "__main__":
    asyncio.run(main())
