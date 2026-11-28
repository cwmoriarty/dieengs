from __future__ import annotations

import errno
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from app import create_app
from config import Settings
from core.ble_manager import DiscoveredDevice
from core.fingerprints import TOP_BLE_SIGNATURES, fingerprint_device, sort_scanned_devices
from core.registry import DeviceEntry, DeviceRegistry
from drivers.loader import load_driver_registry

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_builtin_registry():
    return load_driver_registry(
        yaml_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
    )


def test_top_50_catalog_and_switchbot_service_data_disambiguation() -> None:
    assert len(TOP_BLE_SIGNATURES) >= 50
    registry = _load_builtin_registry()

    # Unnamed SwitchBot Bot identified purely by 0xfd3d service data byte 0x48
    unnamed_bot = DiscoveredDevice(
        mac="DE:AD:BE:EF:00:01",
        name=None,
        rssi=-52,
        service_uuids=["cba20d00-224d-11e6-9fb8-0002a5d5c51b"],
        manufacturer_ids=[2409],
        service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": "480064"},
    )
    fp_bot = fingerprint_device(unnamed_bot, registry, {})
    assert fp_bot["support"] == "ready"
    assert fp_bot["suggested_driver"] == "switchbot_bot"
    assert fp_bot["is_background"] is False

    # Unnamed SwitchBot Curtain identified by 0xfd3d byte 0x63
    unnamed_curtain = DiscoveredDevice(
        mac="DE:AD:BE:EF:00:02",
        name=None,
        rssi=-60,
        service_uuids=[],
        manufacturer_ids=[2409],
        service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": "630050"},
    )
    fp_curtain = fingerprint_device(unnamed_curtain, registry, {})
    assert fp_curtain["support"] == "ready"
    assert fp_curtain["suggested_driver"] == "switchbot_curtain"

    # SwitchBot Meter sensor (passive) and Lock (encrypted)
    meter = DiscoveredDevice(
        mac="DE:AD:BE:EF:00:03",
        name="WoSensorTH",
        rssi=-65,
        service_uuids=[],
        manufacturer_ids=[2409],
        service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": "540099"},
    )
    assert fingerprint_device(meter, registry, {})["support"] == "passive"

    lock = DiscoveredDevice(
        mac="DE:AD:BE:EF:00:04",
        name="WoLock",
        rssi=-55,
        service_uuids=[],
        manufacturer_ids=[2409],
        service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": "6f0000"},
    )
    assert fingerprint_device(lock, registry, {})["support"] == "encrypted"

    # SOMA, AM43, and Apple personal phone beacon sorting
    soma = DiscoveredDevice(
        mac="AA:BB:CC:00:00:10",
        name="SOMA_SHADE_1",
        rssi=-70,
        service_uuids=[],
        manufacturer_ids=[],
    )
    iphone = DiscoveredDevice(
        mac="AA:BB:CC:00:00:99",
        name=None,
        rssi=-35,  # Much stronger RSSI, yet must sort below smart devices as background
        service_uuids=[],
        manufacturer_ids=[76],
    )
    arbitrary_future = DiscoveredDevice(
        mac="AA:BB:CC:00:00:55",
        name="FutureValve-X1",
        rssi=-58,
        service_uuids=["0000fff0-0000-1000-8000-00805f9b34fb"],
        manufacturer_ids=[],
    )

    items = [
        {"mac": d.mac, "rssi": d.rssi, "fingerprint": fingerprint_device(d, registry, {})}
        for d in [iphone, arbitrary_future, soma]
    ]
    ordered = sort_scanned_devices(items)
    assert [x["mac"] for x in ordered] == [
        "AA:BB:CC:00:00:10",  # ready (SOMA)
        "AA:BB:CC:00:00:55",  # customizable (FutureValve-X1)
        "AA:BB:CC:00:00:99",  # background (Apple beacon)
    ]
    assert ordered[2]["fingerprint"]["is_background"] is True


def test_onboarding_ui_gatt_explore_and_live_custom_driver_flow(tmp_path: Path) -> None:
    devices_file = tmp_path / "devices.yaml"
    custom_dir = tmp_path / "custom_drivers"
    settings = Settings(
        devices_file=devices_file,
        extra_drivers_dir=custom_dir,
        yaml_drivers_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
        ble_retries=0,
        ble_retry_backoff=0.0,
    )
    app = create_app(settings)

    writes: list[tuple[str, str, bytes, bool]] = []

    def client_factory(mac: str, **kwargs: object) -> MagicMock:
        client = MagicMock()
        client.is_connected = True
        client.connect = AsyncMock()
        client.disconnect = AsyncMock()
        client.services = [
            SimpleNamespace(
                uuid="0000fff0-0000-1000-8000-00805f9b34fb",
                description="Vendor Service",
                characteristics=[
                    SimpleNamespace(
                        uuid="0000fff1-0000-1000-8000-00805f9b34fb",
                        description="Status Notify",
                        properties=["notify", "read"],
                    ),
                    SimpleNamespace(
                        uuid="0000fff3-0000-1000-8000-00805f9b34fb",
                        description="Command Input",
                        properties=["write-without-response"],
                    ),
                ],
            )
        ]

        async def write(uuid: str, payload: bytes, response: bool = False) -> None:
            writes.append((mac, uuid, payload, response))

        client.write_gatt_char = AsyncMock(side_effect=write)
        return client

    def scanner_factory(*, detection_callback: object, adapter: str | None = None) -> MagicMock:
        scanner = MagicMock()

        async def start() -> None:
            if callable(detection_callback):
                detection_callback(
                    SimpleNamespace(address="12:34:56:78:9A:BC", name="AcmeRelay-9", rssi=-50),
                    SimpleNamespace(
                        local_name="AcmeRelay-9",
                        rssi=-50,
                        service_uuids=["fff0"],
                        manufacturer_data={},
                        service_data={},
                    ),
                )

        scanner.start = AsyncMock(side_effect=start)
        scanner.stop = AsyncMock()
        return scanner

    with (
        patch("bleak.BleakClient", MagicMock(side_effect=client_factory)),
        patch("bleak.BleakScanner", MagicMock(side_effect=scanner_factory)),
    ):
        with TestClient(app) as client:
            # 1. Browser UI serves HTML with modern-web-guidance dark-mode and dialog primitives
            ui_resp = client.get("/")
            assert ui_resp.status_code == 200
            assert '<meta name="color-scheme" content="light dark">' in ui_resp.text
            assert "<dialog" in ui_resp.text

            # 2. Before custom driver exists, AcmeRelay-9 scans as customizable
            scan_before = client.get("/scan?timeout=0.2").json()
            assert scan_before["devices"][0]["fingerprint"]["support"] == "customizable"

            # 3. Inspect GATT services for arbitrary hardware
            explore = client.get("/explore/12:34:56:78:9a:bc")
            assert explore.status_code == 200
            exp_json = explore.json()
            assert exp_json["writable_count"] == 1
            assert (
                exp_json["writable_characteristics"][0]["uuid"]
                == "0000fff3-0000-1000-8000-00805f9b34fb"
            )

            # 4. Reject colliding with built-in driver ID
            collide = client.post(
                "/drivers/yaml",
                json={
                    "id": "switchbot_bot",
                    "name": "Collision Attempt",
                    "characteristic_uuid": "fff3",
                    "commands": {"on": {"payload_hex": "aa01"}},
                },
            )
            assert collide.status_code == 422

            # 5. Create custom YAML driver live with auto-match prefix
            drv_resp = client.post(
                "/drivers/yaml",
                json={
                    "id": "acme_relay",
                    "name": "Acme BLE Relay",
                    "vendor": "Acme",
                    "characteristic_uuid": "fff3",
                    "response": False,
                    "match": {"name_prefixes": ["AcmeRelay"]},
                    "commands": {
                        "on": {"payload_hex": "aa01"},
                        "off": {"payload_hex": "aa00"},
                    },
                },
            )
            assert drv_resp.status_code == 200
            assert (custom_dir / "acme_relay.yaml").is_file()
            assert "aa01" in drv_resp.json()["yaml"]

            # 6. Next scan immediately auto-fingerprints AcmeRelay-9 as Plug & Play Ready!
            scan_after = client.get("/scan?timeout=0.2").json()
            fp_after = scan_after["devices"][0]["fingerprint"]
            assert fp_after["support"] == "ready"
            assert fp_after["suggested_driver"] == "acme_relay"

            # 7. Save device live to devices.yaml without server restart and trigger it
            save_resp = client.post(
                "/devices",
                json={
                    "name": "garage_relay",
                    "mac": "12:34:56:78:9a:bc",
                    "driver": "acme_relay",
                    "description": "Garage Door Relay",
                },
            )
            assert save_resp.status_code == 200
            assert devices_file.is_file()

            trig_resp = client.post("/devices/garage_relay/on")
            assert trig_resp.status_code == 200
            assert trig_resp.json()["payloads_hex"] == ["aa01"]

            # 8. Delete device live
            del_resp = client.delete("/devices/garage_relay")
            assert del_resp.status_code == 200
            assert client.get("/devices").json()["devices"] == {}

    assert writes == [
        (
            "12:34:56:78:9A:BC",
            "0000fff3-0000-1000-8000-00805f9b34fb",
            bytes.fromhex("aa01"),
            False,
        )
    ]


def test_single_file_docker_bind_mount_ebusy_fallback(tmp_path: Path) -> None:
    registry = _load_builtin_registry()
    devices_file = tmp_path / "devices.yaml"
    devices_file.write_text("devices: {}\n", encoding="utf-8")
    dev_reg = DeviceRegistry.load(devices_file, registry)

    with patch("os.replace", side_effect=OSError(errno.EBUSY, "Device or resource busy")):
        dev_reg.save_device(
            "coffee_bot",
            DeviceEntry(mac="AA:BB:CC:DD:EE:FF", driver="switchbot_bot"),
        )

    reloaded = DeviceRegistry.load(devices_file, registry)
    assert "coffee_bot" in reloaded.list_devices()
