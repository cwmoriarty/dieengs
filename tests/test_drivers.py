from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.registry import DeviceRegistry
from drivers.base import DriverLoadError, InvalidCommandParamsError, UnknownCommandError, UnknownDriverError
from drivers.loader import load_driver_registry, load_yaml_driver
from drivers.plugins.govee_led_stub import GoveeLedStubPlugin
from drivers.schema import YamlDriverProfile, export_json_schema

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_starter_drivers_load_and_encode_correctly() -> None:
    registry = load_driver_registry(
        yaml_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
    )

    assert registry.has("switchbot_bot")
    assert registry.has("switchbot_curtain")
    assert registry.has("soma_shades")
    assert registry.has("linak_idasen_desk")
    assert registry.has("elk_bledom_led")
    assert registry.has("triones_led")
    assert registry.has("govee_led_stub")
    assert registry.has("am43_blinds")

    # SOMA Smart Shades and LINAK IDASEN standing desk
    soma = registry.get("soma_shades")
    assert soma.build_steps("open")[0].payload == bytes.fromhex("69")
    assert soma.build_steps("close")[0].payload == bytes.fromhex("96")
    soma_pos = soma.build_steps("position", {"position": 25})[0]
    assert soma_pos.characteristic_uuid == "00001526-b87f-490c-92cb-11ba5ea5167c"
    assert soma_pos.payload == bytes.fromhex("19")

    desk = registry.get("linak_idasen_desk")
    assert desk.build_steps("up")[0].payload == bytes.fromhex("4700")
    assert desk.build_steps("down")[0].payload == bytes.fromhex("4600")
    assert desk.build_steps("stop")[0].payload == bytes.fromhex("ff00")

    # AM43 Blind Engine XOR checksum framing
    am43 = registry.get("am43_blinds")
    am43_open = am43.build_steps("open")[0]
    assert am43_open.characteristic_uuid == "0000fe51-0000-1000-8000-00805f9b34fb"
    assert am43_open.payload == bytes.fromhex("00ff00009a0d010096")
    am43_pos = am43.build_steps("position", {"position": 50})[0]
    assert am43_pos.payload == bytes.fromhex("00ff00009a0d0132a4")
    with pytest.raises(InvalidCommandParamsError):
        am43.build_steps("position", {"position": 120})

    # Triones default parameter and RGB encoding
    triones = registry.get("triones_led")
    assert triones.build_steps("white")[0].payload == bytes.fromhex("56000000ff0faa")
    assert triones.build_steps("color", {"r": 0, "g": 255, "b": 16})[0].payload == bytes.fromhex(
        "5600ff1000f0aa"
    )

    # SwitchBot Bot verification
    bot = registry.get("switchbot_bot")
    press = bot.build_steps("press")[0]
    on = bot.build_steps("on")[0]
    off = bot.build_steps("off")[0]

    assert press.characteristic_uuid == "cba20002-224d-11e6-9fb8-0002a5d5c51b"
    assert press.payload == bytes.fromhex("570100")
    assert on.payload == bytes.fromhex("570101")
    assert off.payload == bytes.fromhex("570102")

    # SwitchBot Curtain templated position and stop alias
    curtain = registry.get("switchbot_curtain")
    assert curtain.build_steps("stop")[0].payload == bytes.fromhex("570f450100ff")
    pos_step = curtain.build_steps("position", {"position": 50})[0]
    assert pos_step.payload == bytes.fromhex("570f450105ff32")

    with pytest.raises(InvalidCommandParamsError):
        curtain.build_steps("position", {"position": 101})

    # ELK-BLEDOM LED brightness and RGB templating
    led = registry.get("elk_bledom_led")
    bright = led.build_steps("brightness", {"brightness": 75})[0]
    assert bright.characteristic_uuid == "0000fff3-0000-1000-8000-00805f9b34fb"
    assert bright.payload == bytes.fromhex("7e00014b00000000ef")

    rgb = led.build_steps("color", {"r": 255, "g": 128, "b": 0})[0]
    assert rgb.payload == bytes.fromhex("7e000503ff800000ef")


def test_govee_tier3_plugin_xor_checksum() -> None:
    registry = load_driver_registry(
        yaml_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
    )
    govee = registry.get("govee_led_stub")
    assert isinstance(govee, GoveeLedStubPlugin)
    meta = govee.metadata()
    assert meta.tier == "plugin"
    assert {"on", "off", "brightness", "color"} <= set(meta.commands.keys())

    for cmd, params in [
        ("on", None),
        ("off", None),
        ("brightness", {"brightness": 128}),
        ("color", {"r": 10, "g": 20, "b": 30}),
    ]:
        step = govee.build_steps(cmd, params)[0]
        assert len(step.payload) == 20
        xor = 0
        for byte in step.payload[:19]:
            xor ^= byte
        assert step.payload[19] == xor

    with pytest.raises(InvalidCommandParamsError):
        govee.build_steps("brightness", {"brightness": 999})
    with pytest.raises(InvalidCommandParamsError):
        govee.build_steps("brightness", {"brightness": 100, "typo": 1})
    with pytest.raises(UnknownCommandError):
        govee.build_steps("blink")


def test_yaml_param_scaling_and_enums() -> None:
    profile = YamlDriverProfile.model_validate(
        {
            "id": "dimmer_test",
            "name": "Dimmer Test",
            "characteristic_uuid": "fff3",
            "commands": {
                "dim": {
                    "template_hex": "aa{level:02x}",
                    "params": {
                        "level": {
                            "type": "int",
                            "min": 0,
                            "max": 100,
                            "scale_to": [0, 255],
                        }
                    },
                },
                "mode": {
                    "template_hex": "bb{mode}",
                    "params": {
                        "mode": {
                            "type": "enum",
                            "values": {"warm": "01", "cool": "02"},
                        }
                    },
                },
                "power": {
                    "template_hex": "cc{enabled}",
                    "params": {
                        "enabled": {"type": "bool"}
                    },
                },
            },
        }
    )

    assert profile.commands["dim"].render_payload({"level": 100}) == b"\xaa\xff"
    assert profile.commands["dim"].render_payload({"level": 0}) == b"\xaa\x00"
    assert profile.commands["mode"].render_payload({"mode": "cool"}) == b"\xbb\x02"
    assert profile.commands["power"].render_payload({"enabled": True}) == b"\xcc\x01"


def test_invalid_yaml_drivers_fail_loudly(tmp_path: Path) -> None:
    bad_hex = tmp_path / "bad_hex.yaml"
    bad_hex.write_text(
        """
id: bad_hex
name: Broken Hex
characteristic_uuid: "cba20002-224d-11e6-9fb8-0002a5d5c51b"
commands:
  press: "57010"
""",
        encoding="utf-8",
    )
    with pytest.raises(DriverLoadError):
        load_yaml_driver(bad_hex)

    undeclared = tmp_path / "undeclared.yaml"
    undeclared.write_text(
        """
id: undeclared
name: Missing Param
characteristic_uuid: "cba20002-224d-11e6-9fb8-0002a5d5c51b"
commands:
  dim:
    template_hex: "57{level:02x}"
    params: {}
""",
        encoding="utf-8",
    )
    with pytest.raises(DriverLoadError):
        load_yaml_driver(undeclared)

    mismatch = tmp_path / "wrong_name.yaml"
    mismatch.write_text(
        """
id: other_id
name: Mismatched Filename
characteristic_uuid: "cba20002-224d-11e6-9fb8-0002a5d5c51b"
commands:
  press: "570100"
""",
        encoding="utf-8",
    )
    with pytest.raises(DriverLoadError):
        load_yaml_driver(mismatch)

    optional_no_default = tmp_path / "opt_no_default.yaml"
    optional_no_default.write_text(
        """
id: opt_no_default
name: Optional Without Default
characteristic_uuid: "fff3"
commands:
  dim:
    template_hex: "aa{level:02x}"
    params:
      level:
        type: int
        required: false
""",
        encoding="utf-8",
    )
    with pytest.raises(DriverLoadError):
        load_yaml_driver(optional_no_default)


def test_json_schema_export_is_valid() -> None:
    schema = export_json_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert "commands" in schema["properties"]
    disk_schema = json.loads((REPO_ROOT / "drivers" / "schema.json").read_text(encoding="utf-8"))
    assert disk_schema == schema


def test_plugin_autodiscovery_and_duplicate_id_rejection(tmp_path: Path) -> None:
    yaml_dir = tmp_path / "yaml"
    plugins_dir = tmp_path / "plugins"
    yaml_dir.mkdir()
    plugins_dir.mkdir()

    (plugins_dir / "custom_ping.py").write_text(
        """
from core.ble_manager import GattWriteStep
from drivers.base import BaseDriverPlugin, CommandDescriptor, DriverMetadata

class CustomPingPlugin(BaseDriverPlugin):
    driver_id = "custom_ping"
    name = "Custom Ping"

    def metadata(self):
        return DriverMetadata(
            id=self.driver_id,
            tier="plugin",
            name=self.name,
            commands={"ping": CommandDescriptor(description="Send ping")},
        )

    def build_steps(self, command, params=None):
        return [GattWriteStep(characteristic_uuid="fff3", payload=b"\\xaa\\xbb")]
""",
        encoding="utf-8",
    )

    registry = load_driver_registry(yaml_dir=yaml_dir, plugins_dir=plugins_dir)
    assert registry.has("custom_ping")
    assert registry.get("custom_ping").build_steps("ping")[0].payload == b"\xaa\xbb"

    # Duplicate driver ID across YAML and plugin must fail loudly
    (yaml_dir / "custom_ping.yaml").write_text(
        """
id: custom_ping
name: Colliding YAML
characteristic_uuid: "fff3"
commands:
  ping: "aabb"
""",
        encoding="utf-8",
    )
    with pytest.raises(DriverLoadError):
        load_driver_registry(yaml_dir=yaml_dir, plugins_dir=plugins_dir)


def test_devices_yaml_rejects_unknown_driver(tmp_path: Path) -> None:
    registry = load_driver_registry(
        yaml_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
    )
    bad_devices = tmp_path / "devices.yaml"
    bad_devices.write_text(
        """
devices:
  mystery_box:
    mac: "AA:BB:CC:DD:EE:FF"
    driver: nonexistent_driver
""",
        encoding="utf-8",
    )
    with pytest.raises(UnknownDriverError):
        DeviceRegistry.load(bad_devices, registry)
