# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Exercise Simatic translations in HA Core via tests/run.sh test_language_ha.py."""

import asyncio
import json
import re
from pathlib import Path
from string import Formatter
from unittest.mock import patch

import test_ha

CATEGORIES = ("config", "config_subentries", "selector", "services", "exceptions")


def source_strings(language):
    """Compare directly with each bundled locale to detect HA's English fallback."""
    root = Path("/config/homeassistant/custom_components/simatic/translations")
    data = json.loads((root / f"{language}.json").read_text(encoding="utf-8"))

    def fields(prefix, node):
        if isinstance(node, dict):
            for name, value in node.items():
                yield from fields(f"{prefix}.{name}", value)
        else:
            yield prefix, node

    return {k: v for section in CATEGORIES for k, v in fields(section, data[section])}


def placeholders(text):
    return sorted(name for _, name, _, _ in Formatter().parse(text) if name is not None)


def check_fields(catalog, prefix, schema):
    """Resolve labels using the actual serialized form, including section fields."""
    assert schema, prefix
    for field in schema:
        name = field["name"]
        if "schema" in field:
            section = f"{prefix}.sections.{name}"
            assert catalog[f"{section}.name"]
            check_fields(catalog, section, field["schema"])
            continue
        assert catalog[f"{prefix}.data.{name}"]
        select = field.get("selector", {}).get("select")
        if select:
            key = select["translation_key"]
            for option in select["options"]:
                assert catalog[f"selector.{key}.options.{option}"] != option


async def subentry_pages(entries, entry_id):
    """Follow all four add dialogs. Abort each draft before saving any device."""
    from homeassistant.helpers.data_entry_flow import FlowManagerIndexView

    manager = entries.subentries
    view = FlowManagerIndexView(manager)
    control = {
        "db_number": "18",
        "start_offset": "32",
        "bit_offset": "0",
        "pulse_ms": 100,
    }
    up = dict(control, sensor_start_offset="29", sensor_bit_offset="3")
    down = dict(up, bit_offset="1", sensor_bit_offset="4")
    pages = []
    for kind, last_step, inputs in (
        (
            "light",
            "feedback",
            [{"name": "A", "mode": "toggle", "sensor_area": "db"}, control],
        ),
        (
            "light",
            "feedback",
            [
                {"name": "Hall", "mode": "separate", "sensor_area": "pa"},
                control,
                {"db_number": "19", "start_offset": "10", "bit_offset": "7"},
            ],
        ),
        (
            "switch",
            "feedback",
            [{"name": "B", "mode": "pulse", "sensor_area": "pa"}, control],
        ),
        ("button", "user", []),
        (
            "cover",
            "position",
            [
                {"name": "C", "cover_source": "direct", "position_mode": "estimated"},
                up,
                down,
            ],
        ),
        (
            "cover",
            "external",
            [
                {"name": "D", "cover_source": "direct", "position_mode": "external"},
                up,
                down,
            ],
        ),
    ):
        page = await manager.async_init((entry_id, kind), context={"source": "user"})
        for values in [*inputs, None]:
            assert page["type"] == "form" and not page["errors"], page
            pages.append((f"config_subentries.{kind}", view._prepare_result_json(page)))
            if values is not None:
                page = await manager.async_configure(page["flow_id"], user_input=values)
        assert page["step_id"] == last_step, page
        manager.async_abort(page["flow_id"])
    return pages


async def exercise(hass, plc):
    from homeassistant.helpers import service, translation
    from homeassistant.helpers.data_entry_flow import FlowManagerIndexView

    from custom_components.simatic.const import FORCE_READ_ONLY

    checks = []

    def check(label, condition):
        assert condition, label
        checks.append(label)
        print("OK", label)

    entries = hass.config_entries
    flow = await entries.flow.async_init("simatic", context={"source": "user"})
    pages = [("config", FlowManagerIndexView(entries.flow)._prepare_result_json(flow))]
    endpoint = {"host": "127.0.0.1", "rack": 0, "slot": 2}
    if not FORCE_READ_ONLY:
        endpoint["write_mode"] = "read_only"
    result = await entries.flow.async_configure(flow["flow_id"], user_input=endpoint)
    await hass.async_block_till_done()
    entry = result["result"]
    check("Connection stays read-only", entry.data["write_mode"] == "read_only")
    pages.extend(await subentry_pages(entries, entry.entry_id))
    actions = (await service.async_get_all_descriptions(hass))["simatic"]
    check(
        "Reference action is registered",
        "position" in actions["set_estimated_position"]["fields"],
    )

    # Check word stems as well as equality with the source files. Otherwise
    # a locale accidentally replaced by its English counterpart could pass.
    examples = {
        "config.step.user.title": ("sps|verbind", "plc|connect"),
        "config_subentries.light.step.user.title": ("licht", "light"),
        "config_subentries.switch.step.user.title": ("schalter", "switch"),
        "config_subentries.button.step.user.title": ("taster|knopf", "button"),
        "config_subentries.cover.step.user.title": ("rollo|jalous", "blind|shutter"),
        "config_subentries.cover.step.position.data.height_cm": ("höhe", "height"),
        "selector.write_mode.options.read_only": ("lese", "read"),
        "services.set_estimated_position.name": ("schätz|korrig", "estimat|correct"),
        "exceptions.read_only.message": ("lese|schreib", "read|writ"),
    }
    catalogs = {}
    for language in ("de", "en", "de"):
        await hass.config.async_update(language=language)
        await hass.async_block_till_done()
        check(f"HA switched to {language}", hass.config.language == language)
        expected = await hass.async_add_executor_job(source_strings, language)
        catalog = {}
        for category in CATEGORIES:
            translated = await translation.async_get_translations(
                hass, hass.config.language, category, integrations={"simatic"}
            )
            assert translated, (language, category)
            for full_key, text in translated.items():
                key = full_key.removeprefix("component.simatic.")
                assert key.startswith(f"{category}."), full_key
                assert text == expected[key] and text.strip(), (language, key, text)
                assert text not in (key, full_key, key.rsplit(".", 1)[-1]), key
                assert not text.startswith(("component.", "[%key:")), key
                catalog[key] = text
        check(
            f"{language} resolves all {len(expected)} packaged texts",
            catalog == expected,
        )
        index = 0 if language == "de" else 1
        check(
            f"{language} localized titles, fields, selectors, action and errors",
            all(
                re.search(patterns[index], catalog[key], re.IGNORECASE)
                for key, patterns in examples.items()
            ),
        )

        rendered_steps = set()
        for domain, page in pages:
            step = f"{domain}.step.{page['step_id']}"
            check_fields(catalog, step, page["data_schema"])
            parameters = page.get("description_placeholders") or {}
            for text in (
                catalog[f"{step}.title"],
                catalog.get(f"{step}.description", ""),
            ):
                rendered = text.format_map(parameters)
                assert "{" not in rendered and "}" not in rendered, (step, rendered)
            rendered_steps.add(domain)
        for action, data in actions.items():
            for suffix in ("name", "description"):
                assert catalog[f"services.{action}.{suffix}"]
                for field in data["fields"]:
                    assert catalog[f"services.{action}.fields.{field}.{suffix}"]
        check(
            f"{language} all {len(pages)} HA form pages and action fields resolve",
            rendered_steps
            == {
                "config",
                "config_subentries.cover",
                "config_subentries.switch",
                "config_subentries.light",
                "config_subentries.button",
            },
        )
        if language in catalogs:
            check(
                "German restored without stale English labels",
                catalog == catalogs[language],
            )
        catalogs[language] = catalog

    de, en = catalogs["de"], catalogs["en"]
    check("Same keys in both languages", de.keys() == en.keys())
    check(
        "Matching placeholders across both catalogs",
        all(placeholders(de[key]) == placeholders(en[key]) for key in de),
    )
    overlap = {key for key in de if de[key] == en[key]}
    check(
        "Only shared names and technical terms are identical",
        all(key.endswith((".data.rack", ".data.name")) for key in overlap),
    )
    check("No channel created", not entry.subentries)
    await entries.async_unload(entry.entry_id)
    check("No writes or leftover connection", not plc.writes and not plc.online)
    print(f"PASS {len(checks)} HA language checks")


if __name__ == "__main__":
    with patch.object(test_ha, "exercise", exercise):
        asyncio.run(test_ha.main())
