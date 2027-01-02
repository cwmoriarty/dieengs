from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import cli
from config import Settings
from core.ble_manager import BLEManager, DiscoveredDevice
from core.homekit_ble import HomeKitPairingStore
from core.registry import DeviceEntry, DeviceRegistry
from drivers.loader import load_driver_registry
from mqtt.bridge import (
    MQTTBridge,
    build_ha_discovery_messages,
    build_ha_sensor_discovery_messages,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_registry():
    return load_driver_registry(
        yaml_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
    )


def test_ha_discovery_for_homekit_ble_accessory_categories() -> None:
    reg = _load_registry()
    meta = reg.get("homekit_ble_accessory").metadata()

    cases: list[tuple[str, str, list[str] | None, str]] = [
        ("desk_bulb", "Nanoleaf Lamp", ["on", "off", "brightness", "color", "color_temp"], "homeassistant/light/dieengs_desk_bulb/config"),
        ("coffee_plug", "Eve Energy", ["on", "off"], "homeassistant/switch/dieengs_coffee_plug/config"),
        ("front_lock", "Schlage Sense", ["lock", "unlock"], "homeassistant/lock/dieengs_front_lock/config"),
        ("living_blind", "Eve MotionBlinds", ["position"], "homeassistant/cover/dieengs_living_blind/config"),
        ("hall_thermo", "Eve Thermo", ["temperature"], "homeassistant/climate/dieengs_hall_thermo/config"),
        # Heuristic fallback when capabilities are not yet cached
        ("office_plug", "Eve Energy Outlet", None, "homeassistant/switch/dieengs_office_plug/config"),
        ("bedroom_lamp", "Nanoleaf Essentials Bulb", None, "homeassistant/light/dieengs_bedroom_lamp/config"),
        ("back_deadbolt", "Level Lock", None, "homeassistant/lock/dieengs_back_deadbolt/config"),
        ("patio_shade", "MotionBlinds Roller Shade", None, "homeassistant/cover/dieengs_patio_shade/config"),
        ("study_heater", "Eve Thermo Radiator", None, "homeassistant/climate/dieengs_study_heater/config"),
    ]
    for name, desc, caps, expected_topic in cases:
        entry = DeviceEntry(mac="AA:BB:CC:DD:EE:01", driver="homekit_ble_accessory", description=desc)
        msgs = build_ha_discovery_messages("dieengs", "homeassistant", name, entry, meta, capabilities=caps)
        assert len(msgs) == 1
        topic, cfg = msgs[0]
        assert topic == expected_topic
        if "/light/" in expected_topic:
            assert cfg["color_temp_kelvin"] is True
            assert "brightness_command_topic" in cfg
        if "/climate/" in expected_topic:
            assert cfg["temperature_unit"] == "C"
            assert cfg["min_temp"] == 10.0
            assert cfg["max_temp"] == 38.0


def test_ha_discovery_for_bluetooth_sig_gatt_and_passive_sensor() -> None:
    reg = _load_registry()

    sig_meta = reg.get("bluetooth_sig_gatt").metadata()
    sig_entry = DeviceEntry(mac="AA:BB:CC:DD:EE:02", driver="bluetooth_sig_gatt", description="Key Finder")
    sig_msgs = build_ha_discovery_messages("dieengs", "homeassistant", "keys_tag", sig_entry, sig_meta)
    sig_topics = {topic for topic, _ in sig_msgs}
    assert sig_topics == {
        "homeassistant/switch/dieengs_keys_tag/config",
        "homeassistant/button/dieengs_keys_tag_alert_high/config",
        "homeassistant/button/dieengs_keys_tag_alert_off/config",
    }

    sensor_meta = reg.get("passive_ble_sensor").metadata()
    sensor_entry = DeviceEntry(mac="AA:BB:CC:DD:EE:03", driver="passive_ble_sensor", description="Patio Sensor")
    sensor_msgs = build_ha_discovery_messages(
        "dieengs",
        "homeassistant",
        "patio_sensor",
        sensor_entry,
        sensor_meta,
        sensor_readings={
            "temperature_c": 22.6,
            "humidity_pct": 49.5,
            "co2_ppm": 650,
            "door_open": True,
            "motion": False,
            "button_event": "double_press",
            "battery_pct": 95,
        },
    )
    by_topic = dict(sensor_msgs)
    assert "homeassistant/sensor/dieengs_patio_sensor_temperature_c/config" in by_topic
    assert "homeassistant/sensor/dieengs_patio_sensor_co2_ppm/config" in by_topic
    assert "homeassistant/sensor/dieengs_patio_sensor_button_event/config" in by_topic
    assert "homeassistant/binary_sensor/dieengs_patio_sensor_door_open/config" in by_topic
    assert "homeassistant/binary_sensor/dieengs_patio_sensor_motion/config" in by_topic
    assert "homeassistant/button/dieengs_patio_sensor_refresh/config" in by_topic
    assert by_topic["homeassistant/binary_sensor/dieengs_patio_sensor_door_open/config"]["device_class"] == "door"
    assert by_topic["homeassistant/sensor/dieengs_patio_sensor_temperature_c/config"]["state_topic"] == "dieengs/sensors/aabbccddee03"


@pytest.mark.asyncio
async def test_mqtt_bridge_publishes_and_deduplicates_passive_sensor_discovery(tmp_path: Path) -> None:
    devices_file = tmp_path / "devices.yaml"
    devices_file.write_text(
        """
devices:
  patio_sensor:
    mac: "AA:BB:CC:DD:EE:03"
    driver: passive_ble_sensor
    description: "Patio Sensor"
""",
        encoding="utf-8",
    )
    settings = Settings(
        devices_file=devices_file,
        yaml_drivers_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
        mqtt_enabled=True,
        mqtt_host="localhost",
        mqtt_prefix="dieengs",
    )
    drivers = _load_registry()
    devices = DeviceRegistry.load(devices_file, drivers)
    ble = BLEManager(retries=0)
    bridge = MQTTBridge(settings, ble, devices)

    published: list[tuple[str, str, bool]] = []
    fake_client = MagicMock()

    async def _publish(topic: str, payload: str = "", qos: int = 0, retain: bool = False) -> None:
        published.append((topic, payload, retain))

    fake_client.publish = AsyncMock(side_effect=_publish)
    bridge._client = fake_client
    bridge._connected = True

    readings = {"temperature_c": 21.4, "door_open": True, "battery_pct": 91}
    await bridge.publish_sensor_readings("AA:BB:CC:DD:EE:03", readings)
    first_count = len(published)
    # 3 HA discovery configs + 1 state payload
    assert first_count == 4
    state_topic, state_payload, state_retain = published[-1]
    assert state_topic == "dieengs/sensors/aabbccddee03"
    assert state_retain is True
    assert json.loads(state_payload)["temperature_c"] == 21.4

    # Second reading with same keys publishes ONLY the state update (no duplicate discovery)
    await bridge.publish_sensor_readings("AA:BB:CC:DD:EE:03", {"temperature_c": 21.6, "door_open": False, "battery_pct": 91})
    assert len(published) == first_count + 1

    # Clearing device discovery clears sensor topics and resets dedupe cache
    resolved = devices.get("patio_sensor")
    await bridge.clear_device_discovery("patio_sensor", resolved.entry, resolved.driver.metadata())
    cleared_topics = {t for t, p, _ in published if p == ""}
    assert "homeassistant/sensor/dieengs_patio_sensor_temperature_c/config" in cleared_topics
    assert "homeassistant/binary_sensor/dieengs_patio_sensor_door_open/config" in cleared_topics
    assert "homeassistant/button/dieengs_patio_sensor_refresh/config" in cleared_topics


@pytest.mark.asyncio
async def test_homekit_pairing_store_persists_capabilities(tmp_path: Path) -> None:
    store = HomeKitPairingStore(tmp_path / "hk.json")
    await store.save_pairing(
        mac="AA:BB:CC:DD:EE:55",
        device_id="hk-55",
        name="Eve Lamp",
        pairing_data={"AccessoryPairingID": "hk-55"},
    )
    await store.save_capabilities("AA:BB:CC:DD:EE:55", ["on", "off", "brightness", "color"])
    pairings = store.list_pairings()
    assert pairings[0]["capabilities"] == ["on", "off", "brightness", "color"]


def test_ui_es_modules_have_no_missing_imports_or_html_ids() -> None:
    js_dir = REPO_ROOT / "ui" / "js"
    html_text = (REPO_ROOT / "ui" / "index.html").read_text(encoding="utf-8")
    html_ids = set(re.findall(r'\bid="([^"]+)"', html_text))

    exports_by_file: dict[str, set[str]] = {}
    sources: dict[str, str] = {}
    for js_file in sorted(js_dir.glob("*.js")):
        src = js_file.read_text(encoding="utf-8")
        sources[js_file.name] = src
        ex: set[str] = set()
        ex.update(re.findall(r"export\s+(?:const|let|var|function|class)\s+([A-Za-z_$][\w$]*)", src))
        for block in re.findall(r"export\s*\{([^}]+)\}", src):
            for part in block.split(","):
                name = part.strip().split(" as ")[-1].strip()
                if name:
                    ex.add(name)
        exports_by_file[js_file.name] = ex

    js_globals = {
        "Array", "Boolean", "Date", "Error", "EventSource", "FormData", "Headers", "HTMLDialogElement",
        "JSON", "Map", "Math", "Number", "Object", "Promise", "RegExp", "Set", "String", "URL", "Blob",
        "WeakMap", "WeakSet", "CSS", "document", "window", "navigator", "localStorage", "sessionStorage",
        "history", "fetch", "setTimeout", "clearTimeout", "parseInt", "parseFloat", "encodeURIComponent",
        "decodeURIComponent", "isNaN", "isFinite", "console", "structuredClone",
        "if", "for", "while", "switch", "catch", "function", "return", "typeof", "await", "new", "void",
        "throw", "async",
    }

    for fname, src in sources.items():
        # Every referenced DOM ID must exist in ui/index.html
        for dom_id in re.findall(r'getElementById\(\s*["\']([^"\']+)["\']\s*\)', src):
            assert dom_id in html_ids, f"{fname} references missing HTML id #{dom_id}"

        declared = set(js_globals)
        for imp_block, target in re.findall(r'import\s*\{([^}]+)\}\s*from\s*["\']\./([^"\']+)["\']', src):
            assert target in exports_by_file, f"{fname} imports unknown module {target}"
            for part in imp_block.split(","):
                cleaned = part.strip()
                if not cleaned:
                    continue
                if " as " in cleaned:
                    orig, alias = [p.strip() for p in cleaned.split(" as ", 1)]
                else:
                    orig = alias = cleaned
                assert orig in exports_by_file[target], f"{fname} imports {orig} not exported by {target}"
                declared.add(alias)

        declared.update(re.findall(r"(?:const|let|var|function|class)\s+([A-Za-z_$][\w$]*)", src))
        for block in re.findall(r"(?:const|let|var)\s*[\[{]([^}\]]+)[\]}]", src):
            declared.update(re.findall(r"[A-Za-z_$][\w$]*", block))
        for params in re.findall(r"\(([^)]*)\)\s*=>", src):
            declared.update(re.findall(r"[A-Za-z_$][\w$]*", params))

        stripped = re.sub(r"/\*[\s\S]*?\*/", "", src)
        stripped = re.sub(r"//.*", "", stripped)
        stripped = re.sub(r"`(?:\\.|[^`\\])*`", "''", stripped)
        stripped = re.sub(r"'(?:\\.|[^'\\])*'", "''", stripped)
        stripped = re.sub(r'"(?:\\.|[^"\\])*"', "''", stripped)
        unresolved = {
            ident
            for ident in re.findall(r"(?<![.\w$])([A-Za-z_$][\w$]*)\s*\(", stripped)
            if ident not in declared
        }
        assert not unresolved, f"{fname} has unresolved calls: {sorted(unresolved)}"


def test_packaging_ui_assets_and_opnsense_lockfiles() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    ui_pkg_data = pyproject["tool"]["setuptools"]["package-data"]["ui"]
    assert "index.html" in ui_pkg_data
    assert "styles.css" in ui_pkg_data
    assert "js/*.js" in ui_pkg_data

    lock_text = (REPO_ROOT / "opnsense" / "requirements-lock.txt").read_text(encoding="utf-8")
    assert "opentelemetry-api==" in lock_text
    assert "pyee==13." in lock_text
    assert "pyee==14." not in lock_text


def test_cli_homekit_pair_driver_flag() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(
        ["homekit-pair", "--mac", "AA:BB:CC:DD:EE:FF", "--code", "123-45-678", "--name", "eve_plug", "--driver", "homekit_ble_accessory"]
    )
    assert args.driver == "homekit_ble_accessory"
    assert args.name == "eve_plug"


def test_ha_sensor_discovery_for_unregistered_sensor_mac() -> None:
    msgs = build_ha_sensor_discovery_messages(
        "dieengs",
        "homeassistant",
        mac="AA:BB:CC:11:22:33",
        readings_keys=["temperature_c", "humidity_pct", "illuminance_lux"],
    )
    topics = {t for t, _ in msgs}
    assert topics == {
        "homeassistant/sensor/dieengs_sensor_aabbcc112233_temperature_c/config",
        "homeassistant/sensor/dieengs_sensor_aabbcc112233_humidity_pct/config",
        "homeassistant/sensor/dieengs_sensor_aabbcc112233_illuminance_lux/config",
    }
