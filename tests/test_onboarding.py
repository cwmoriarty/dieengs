from __future__ import annotations

import errno
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import cli
from app import create_app
from config import Settings, load_dotenv_file
from core.ble_manager import DiscoveredDevice
from core.fingerprints import TOP_BLE_SIGNATURES, fingerprint_device, sort_scanned_devices
from core.registry import DeviceEntry, DeviceRegistry, DuplicateDeviceError
from drivers.loader import load_driver_registry

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_builtin_registry():
    return load_driver_registry(
        yaml_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
    )


def _make_gatt_and_scanner(writes: list[tuple[str, str, bytes, bool]]):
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

    return MagicMock(side_effect=client_factory), MagicMock(side_effect=scanner_factory)


def test_top_50_catalog_and_switchbot_service_data_disambiguation() -> None:
    assert len(TOP_BLE_SIGNATURES) >= 50
    registry = _load_builtin_registry()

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
    assert fp_bot["signal"] == "strong"
    assert fp_bot["is_background"] is False

    unnamed_curtain = DiscoveredDevice(
        mac="DE:AD:BE:EF:00:02",
        name=None,
        rssi=-75,
        service_uuids=[],
        manufacturer_ids=[2409],
        service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": "630050"},
    )
    fp_curtain = fingerprint_device(unnamed_curtain, registry, {})
    assert fp_curtain["support"] == "ready"
    assert fp_curtain["suggested_driver"] == "switchbot_curtain"
    assert fp_curtain["signal"] == "fair"

    govee = DiscoveredDevice(
        mac="DE:AD:BE:EF:00:09",
        name="Govee_H6008_1A2B",
        rssi=-86,
        service_uuids=[],
        manufacturer_ids=[34818],
    )
    fp_govee = fingerprint_device(govee, registry, {})
    assert fp_govee["suggested_name"] == "govee_light"
    assert "Stub" not in fp_govee["product"]
    assert fp_govee["signal"] == "weak"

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
        rssi=-35,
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
        "AA:BB:CC:00:00:10",
        "AA:BB:CC:00:00:55",
        "AA:BB:CC:00:00:99",
    ]


def test_onboarding_ui_test_endpoint_and_custom_driver_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    mock_client, mock_scanner = _make_gatt_and_scanner(writes)

    with patch("bleak.BleakClient", mock_client), patch("bleak.BleakScanner", mock_scanner):
        with TestClient(app) as client:
            ui_resp = client.get("/")
            assert ui_resp.status_code == 200
            assert ui_resp.headers["x-frame-options"] == "DENY"
            assert "frame-ancestors 'none'" in ui_resp.headers["content-security-policy"]
            assert '<meta name="color-scheme" content="light dark">' in ui_resp.text

            # Pre-save hardware pulse via POST /test
            pulse = client.post(
                "/test",
                json={"mac": "12:34:56:78:9a:bc", "driver": "switchbot_bot"},
            )
            assert pulse.status_code == 200
            assert pulse.json()["command"] == "press"

            # Inspect GATT
            explore = client.get("/explore/12:34:56:78:9a:bc")
            assert explore.status_code == 200
            assert explore.json()["writable_count"] == 1

            # Create custom driver (replaces stale .yml cleanly if present)
            custom_dir.mkdir(parents=True, exist_ok=True)
            (custom_dir / "acme_relay.yml").write_text("stale", encoding="utf-8")
            drv_resp = client.post(
                "/drivers/yaml",
                json={
                    "id": "acme_relay",
                    "name": "Acme BLE Relay",
                    "vendor": "Acme",
                    "characteristic_uuid": "fff3",
                    "match": {"name_prefixes": ["AcmeRelay"]},
                    "commands": {"on": {"payload_hex": "aa01"}},
                },
            )
            assert drv_resp.status_code == 200
            assert drv_resp.json()["driver"]["custom"] is True
            assert not (custom_dir / "acme_relay.yml").exists()

            # Save device with overwrite=False, then verify duplicate name returns 409
            save_resp = client.post(
                "/devices",
                json={
                    "name": "garage_relay",
                    "mac": "12:34:56:78:9a:bc",
                    "driver": "acme_relay",
                    "overwrite": False,
                },
            )
            assert save_resp.status_code == 200
            dup_resp = client.post(
                "/devices",
                json={
                    "name": "garage_relay",
                    "mac": "12:34:56:78:9a:bc",
                    "driver": "acme_relay",
                    "overwrite": False,
                },
            )
            assert dup_resp.status_code == 409

            # CLI validate-drivers and doctor see custom_drivers automatically via devices_file parent
            monkeypatch.setenv("DIEENGS_DEVICES_FILE", str(devices_file))
            monkeypatch.delenv("DIEENGS_EXTRA_DRIVERS_DIR", raising=False)
            assert cli.main(["validate-drivers"]) == 0
            assert cli.main(["doctor"]) == 0

            # Deleting an in-use custom driver returns 409 until device is removed
            assert client.delete("/drivers/yaml/acme_relay").status_code == 409
            assert client.delete("/devices/garage_relay").status_code == 200
            assert client.delete("/drivers/yaml/acme_relay").status_code == 200
            assert client.delete("/drivers/yaml/switchbot_bot").status_code == 422


def test_csrf_same_origin_and_content_type_guards(tmp_path: Path) -> None:
    devices_file = tmp_path / "devices.yaml"
    devices_file.write_text(
        "devices:\n  door:\n    mac: 'AA:BB:CC:DD:EE:FF'\n    driver: switchbot_bot\n",
        encoding="utf-8",
    )
    app = create_app(
        Settings(
            devices_file=devices_file,
            yaml_drivers_dir=REPO_ROOT / "drivers" / "yaml",
            plugins_dir=REPO_ROOT / "drivers" / "plugins",
        )
    )
    writes: list[tuple[str, str, bytes, bool]] = []
    mock_client, _ = _make_gatt_and_scanner(writes)

    with patch("bleak.BleakClient", mock_client):
        with TestClient(app) as client:
            # Cross-site Sec-Fetch-Site or mismatched Origin is blocked with 403
            assert (
                client.post(
                    "/devices/door/press",
                    headers={"Sec-Fetch-Site": "cross-site"},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/devices/door/press",
                    headers={"Origin": "https://evil.example", "Host": "192.168.1.50:8000"},
                ).status_code
                == 403
            )
            # text/plain body is rejected with 415 Unsupported Media Type
            assert (
                client.post(
                    "/devices/door/press",
                    content=b'{"a": 1}',
                    headers={"Content-Type": "text/plain"},
                ).status_code
                == 415
            )
            # Same-origin browser request and headerless Shortcut/curl request both succeed
            assert (
                client.post(
                    "/devices/door/press",
                    headers={"Origin": "http://testserver", "Host": "testserver"},
                ).status_code
                == 200
            )
    assert len(writes) == 1


def test_registry_atomic_rollback_and_dotenv_no_shell_exec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = _load_builtin_registry()
    devices_file = tmp_path / "devices.yaml"
    devices_file.write_text("devices: {}\n", encoding="utf-8")
    dev_reg = DeviceRegistry.load(devices_file, registry)

    # Single-file Docker bind mount EBUSY fallback succeeds
    with patch("os.replace", side_effect=OSError(errno.EBUSY, "Device or resource busy")):
        dev_reg.save_device(
            "coffee_bot",
            DeviceEntry(mac="AA:BB:CC:DD:EE:FF", driver="switchbot_bot"),
        )
    assert "coffee_bot" in dev_reg.list_devices()

    # Hard disk error leaves in-memory DeviceRegistry untouched (no partial mutation)
    with patch.object(dev_reg, "_persist_snapshot", side_effect=OSError(errno.EROFS, "Read-only")):
        with pytest.raises(OSError):
            dev_reg.save_device(
                "ghost_bot",
                DeviceEntry(mac="11:22:33:44:55:66", driver="switchbot_bot"),
            )
    assert "ghost_bot" not in dev_reg.list_devices()

    with pytest.raises(DuplicateDeviceError):
        dev_reg.save_device(
            "coffee_bot",
            DeviceEntry(mac="AA:BB:CC:DD:EE:FF", driver="switchbot_bot"),
            overwrite=False,
        )

    # Dotenv loader treats $, backticks, and semicolons as literal characters
    env_file = tmp_path / "dieengs.env"
    env_file.write_text('DIEENGS_API_KEY="tok$HOME`id`;ok"\n', encoding="utf-8")
    monkeypatch.delenv("DIEENGS_API_KEY", raising=False)
    load_dotenv_file(env_file)
    assert Settings.from_env().api_key == "tok$HOME`id`;ok"
