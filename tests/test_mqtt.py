from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config import Settings
from core.ble_manager import BLEManager
from core.registry import DeviceRegistry
from drivers.loader import load_driver_registry
from mqtt.bridge import MQTTBridge

REPO_ROOT = Path(__file__).resolve().parent.parent


def _build_bridge(tmp_path: Path) -> tuple[MQTTBridge, BLEManager]:
    devices_file = tmp_path / "devices.yaml"
    devices_file.write_text(
        """
devices:
  front_door_buzzer:
    mac: "AA:BB:CC:DD:EE:FF"
    driver: switchbot_bot
  desk_led_strip:
    mac: "11:22:33:44:55:66"
    driver: elk_bledom_led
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
    drivers = load_driver_registry(
        yaml_dir=settings.yaml_drivers_dir,
        plugins_dir=settings.plugins_dir,
    )
    devices = DeviceRegistry.load(settings.devices_file, drivers)
    ble = BLEManager(retries=0)
    return MQTTBridge(settings, ble, devices), ble


@pytest.mark.asyncio
async def test_mqtt_routing_raw_and_registered_devices(tmp_path: Path) -> None:
    writes: list[tuple[str, bytes, bool]] = []

    def client_factory(mac: str, **kwargs: object) -> MagicMock:
        client = MagicMock()
        client.is_connected = True

        async def write(uuid: str, payload: bytes, response: bool = False) -> None:
            writes.append((mac, payload, response))

        client.connect = AsyncMock()
        client.write_gatt_char = AsyncMock(side_effect=write)
        client.disconnect = AsyncMock()
        return client

    bridge, ble = _build_bridge(tmp_path)

    with patch("bleak.BleakClient", MagicMock(side_effect=client_factory)):
        await ble.start()
        try:
            topic, body = await bridge.handle_message(
                "dieengs/front_door_buzzer/set",
                b"press",
            )
            assert topic == "dieengs/front_door_buzzer/result"
            assert body["status"] == "ok"
            assert body["payloads_hex"] == ["570100"]

            topic, body = await bridge.handle_message(
                "dieengs/desk_led_strip/set",
                json.dumps({"command": "brightness", "params": {"brightness": 50}}).encode(),
            )
            assert topic == "dieengs/desk_led_strip/result"
            assert body["status"] == "ok"
            assert body["payloads_hex"] == ["7e00013200000000ef"]

            # String "false" for response must parse as False, not Python bool("false") == True
            topic, body = await bridge.handle_message(
                "dieengs/raw/set",
                json.dumps(
                    {
                        "mac": "de:ad:be:ef:00:01",
                        "characteristic_uuid": "fff3",
                        "payload_hex": "cafe",
                        "response": "false",
                    }
                ).encode(),
            )
            assert topic == "dieengs/raw/result"
            assert body["status"] == "ok"
            assert body["payloads_hex"] == ["cafe"]

            # Negative connect_timeout is rejected cleanly
            topic, body = await bridge.handle_message(
                "dieengs/raw/set",
                json.dumps(
                    {
                        "mac": "de:ad:be:ef:00:01",
                        "characteristic_uuid": "fff3",
                        "payload_hex": "cafe",
                        "connect_timeout": -2,
                    }
                ).encode(),
            )
            assert topic == "dieengs/raw/result"
            assert body["status"] == "error"

            topic, body = await bridge.handle_message(
                "dieengs/front_door_buzzer/set",
                b"nonexistent",
            )
            assert topic == "dieengs/front_door_buzzer/result"
            assert body["status"] == "error"
        finally:
            await ble.stop()

    assert writes == [
        ("AA:BB:CC:DD:EE:FF", bytes.fromhex("570100"), False),
        ("11:22:33:44:55:66", bytes.fromhex("7e00013200000000ef"), False),
        ("DE:AD:BE:EF:00:01", bytes.fromhex("cafe"), False),
    ]
