from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app import create_app
from config import Settings
from core.ble_manager import BLEManager, DiscoveredDevice
from core.fingerprints import fingerprint_device
from core.homekit_ble import (
    BATTERY_LEVEL_UUID,
    LOCK_CURRENT_STATE_UUID,
    LOCK_TARGET_STATE_UUID,
    HomeKitBLEBridge,
    HomeKitNotPairedError,
    HomeKitPairingStore,
    normalize_setup_code,
    set_homekit_bridge,
)
from core.registry import DeviceEntry
from drivers.loader import load_driver_registry
from mqtt.bridge import build_ha_discovery_messages


class FakeBlePairing:
    def __init__(self, pairing_data: dict[str, Any], *, state: dict[str, Any]) -> None:
        self.pairing_data = pairing_data
        self._state = state
        self.closed = False

    async def list_accessories_and_characteristics(self) -> list[dict[str, Any]]:
        return [
            {
                "aid": 1,
                "services": [
                    {
                        "type": "00000045-0000-1000-8000-0026bb765291",
                        "characteristics": [
                            {"iid": 10, "type": LOCK_CURRENT_STATE_UUID},
                            {"iid": 11, "type": LOCK_TARGET_STATE_UUID},
                        ],
                    },
                    {
                        "type": "00000096-0000-1000-8000-0026bb765291",
                        "characteristics": [
                            {"iid": 20, "type": BATTERY_LEVEL_UUID},
                        ],
                    },
                ],
            }
        ]

    async def put_characteristics(self, items: list[tuple[int, int, Any]]) -> None:
        self._state["writes"].extend(items)
        for _aid, iid, val in items:
            if iid == 11:
                self._state["target"] = val
                self._state["current"] = val

    async def get_characteristics(self, keys: list[tuple[int, int]]) -> dict[tuple[int, int], dict[str, Any]]:
        values = {
            (1, 10): {"value": self._state["current"]},
            (1, 11): {"value": self._state["target"]},
            (1, 20): {"value": self._state["battery"]},
        }
        return {k: values[k] for k in keys if k in values}

    async def remove_pairing(self, pairing_id: str) -> None:
        self._state["removed_ids"].append(pairing_id)

    async def close(self) -> None:
        self.closed = True


class FakeBleDiscovery:
    def __init__(self, mac: str, device_id: str, name: str, state: dict[str, Any]) -> None:
        self.device = SimpleNamespace(address=mac, name=name)
        self.description = SimpleNamespace(id=device_id, name=name, address=mac)
        self._state = state

    async def async_start_pairing(self, alias: str):
        async def _finish(pin: str) -> FakeBlePairing:
            self._state["paired_pins"].append((alias, pin))
            return FakeBlePairing(
                {
                    "Connection": "BLE",
                    "AccessoryPairingID": self.description.id,
                    "AccessoryLTPK": "secret-accessory-ltpk",
                    "iOSDevicePairingID": "controller-uuid-1234",
                    "iOSDeviceLTSK": "secret-private-key-never-expose",
                    "iOSDeviceLTPK": "controller-public-key",
                },
                state=self._state,
            )

        return _finish


class FakeBleController:
    def __init__(self, mac: str, device_id: str, name: str, state: dict[str, Any]) -> None:
        self._mac = mac
        self._device_id = device_id
        self._name = name
        self._state = state
        self.discoveries: dict[str, Any] = {}
        self.started = False
        self.stopped = False

    async def async_start(self) -> None:
        self.started = True
        self._state["controller_starts"] += 1
        self.discoveries[self._device_id.lower()] = FakeBleDiscovery(
            self._mac, self._device_id, self._name, self._state
        )

    async def async_stop(self) -> None:
        self.stopped = True
        self._state["controller_stops"] += 1

    def load_pairing(self, alias: str, pairing_data: dict[str, Any]) -> FakeBlePairing:
        return FakeBlePairing(pairing_data, state=self._state)


def test_normalize_setup_code() -> None:
    assert normalize_setup_code("123-45-678") == "123-45-678"
    assert normalize_setup_code("12345678") == "123-45-678"
    assert normalize_setup_code(" 123 45 678 ") == "123-45-678"
    with pytest.raises(ValueError):
        normalize_setup_code("1234-567")
    with pytest.raises(ValueError):
        normalize_setup_code("123-45-67a")


@pytest.mark.asyncio
async def test_pairing_store_0600_and_redacts_secrets(tmp_path: Path) -> None:
    store = HomeKitPairingStore(tmp_path / "homekit_pairings.json")
    summary = await store.save_pairing(
        mac="aa:bb:cc:dd:ee:ff",
        device_id="11:22:33:44:55:66",
        name="SENSE",
        pairing_data={
            "Connection": "BLE",
            "AccessoryPairingID": "11:22:33:44:55:66",
            "iOSDeviceLTSK": "super-secret-private-key",
        },
    )
    assert summary["mac"] == "AA:BB:CC:DD:EE:FF"
    assert "iOSDeviceLTSK" not in str(summary)

    mode = stat.S_IMODE(os.stat(store.path).st_mode)
    assert mode == 0o600

    listed = store.list_pairings()
    assert len(listed) == 1
    assert "pairing_data" not in listed[0]
    assert "super-secret-private-key" not in str(listed)


@pytest.mark.asyncio
async def test_homekit_ble_lock_full_api_lifecycle(tmp_path: Path) -> None:
    mac = "AA:BB:CC:DD:EE:01"
    hk_state: dict[str, Any] = {
        "current": 1,
        "target": 1,
        "battery": 88,
        "writes": [],
        "paired_pins": [],
        "removed_ids": [],
        "controller_starts": 0,
        "controller_stops": 0,
    }

    settings = Settings(
        devices_file=tmp_path / "devices.yaml",
        extra_drivers_dir=tmp_path / "custom_drivers",
        api_key="test-token",
        mdns_enabled=False,
    )
    ble = BLEManager()
    app = create_app(settings, ble_manager=ble)
    bridge = HomeKitBLEBridge(
        HomeKitPairingStore(settings.resolved_homekit_pairings_file),
        controller_factory=lambda: FakeBleController(mac, "11:22:33:44:55:66", "SENSE", hk_state),
    )
    app.state.homekit_ble = bridge
    set_homekit_bridge(bridge)

    headers = {"Authorization": "Bearer test-token"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Pair and save Schlage Sense lock in one call
        r_pair = await client.post(
            "/homekit/pair",
            headers=headers,
            json={
                "mac": mac,
                "setup_code": "12345678",
                "name": "front_door",
                "description": "Front door deadbolt",
            },
        )
        assert r_pair.status_code == 200, r_pair.text
        pair_body = r_pair.json()
        assert pair_body["pairing"]["mac"] == mac
        assert pair_body["saved"]["name"] == "front_door"
        assert hk_state["paired_pins"][0][1] == "123-45-678"

        # 2. List pairings does not leak private keys
        r_list = await client.get("/homekit/pairings", headers=headers)
        assert r_list.status_code == 200
        assert "secret-private-key-never-expose" not in r_list.text
        assert len(r_list.json()["pairings"]) == 1

        # 3. Unlock and lock via standard /devices/{name}/{command}
        r_unlock = await client.post("/devices/front_door/unlock", headers=headers)
        assert r_unlock.status_code == 200, r_unlock.text
        assert hk_state["writes"][-1] == (1, 11, 0)

        r_lock = await client.post("/devices/front_door/lock", headers=headers)
        assert r_lock.status_code == 200, r_lock.text
        assert hk_state["writes"][-1] == (1, 11, 1)

        # 4. Read live lock status and battery
        r_status = await client.get("/devices/front_door/status", headers=headers)
        assert r_status.status_code == 200
        assert r_status.json()["state"] == "locked"
        assert r_status.json()["battery_pct"] == 88

        r_batt = await client.get("/devices/front_door/battery", headers=headers)
        assert r_batt.status_code == 200
        assert r_batt.json()["battery_pct"] == 88

        # 5. Unpair removes remote + local keys, and subsequent lock returns 409
        r_unpair = await client.delete(f"/homekit/pairings/{mac}", headers=headers)
        assert r_unpair.status_code == 200
        assert r_unpair.json()["removed"] is True
        assert r_unpair.json()["remote_unpaired"] is True
        assert hk_state["removed_ids"] == ["controller-uuid-1234"]

        r_after = await client.post("/devices/front_door/lock", headers=headers)
        assert r_after.status_code == 409

    await ble.stop()
    assert hk_state["controller_starts"] == hk_state["controller_stops"]
    assert hk_state["controller_starts"] >= 5


def test_fingerprint_schlage_and_generic_hap_ble_lock() -> None:
    registry = load_driver_registry(
        yaml_dir=Path("drivers/yaml"),
        plugins_dir=Path("drivers/plugins"),
    )

    schlage = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:11",
        name="SENSE",
        rssi=-58,
        service_uuids=[],
        manufacturer_ids=[76, 843],
        manufacturer_data={76: "063100112233445566060001000200"},
    )
    fp_schlage = fingerprint_device(schlage, registry)
    assert fp_schlage["support"] == "ready"
    assert fp_schlage["suggested_driver"] == "homekit_ble_lock"
    assert fp_schlage["is_background"] is False

    # Generic unnamed HomeKit BLE lock (Apple 0x004C, subtype 0x06, category 0x0006 LE)
    generic_hap = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:22",
        name=None,
        rssi=-62,
        service_uuids=[],
        manufacturer_ids=[76],
        manufacturer_data={76: "063100112233445566060001000200"},
    )
    fp_hap = fingerprint_device(generic_hap, registry)
    assert fp_hap["support"] == "ready"
    assert fp_hap["suggested_driver"] == "homekit_ble_lock"
    assert fp_hap["is_background"] is False


def test_ha_mqtt_discovery_lock_entity() -> None:
    registry = load_driver_registry(
        yaml_dir=Path("drivers/yaml"),
        plugins_dir=Path("drivers/plugins"),
    )
    meta = registry.get("homekit_ble_lock").metadata()
    entry = DeviceEntry(
        mac="AA:BB:CC:DD:EE:11",
        driver="homekit_ble_lock",
        description="Front Door Deadbolt",
    )
    msgs = build_ha_discovery_messages("dieengs", "homeassistant", "front_door", entry, meta)
    assert len(msgs) == 1
    topic, payload = msgs[0]
    assert topic == "homeassistant/lock/dieengs_front_door/config"
    assert payload["payload_lock"] == "lock"
    assert payload["payload_unlock"] == "unlock"
    assert payload["command_topic"] == "dieengs/front_door/set"
