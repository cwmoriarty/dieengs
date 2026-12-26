from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import cli
from app import create_app
from config import Settings
from core.automation import ScheduleRunner
from core.ble_manager import BLEManager, DiscoveredDevice, GattWriteStep
from core.bumble_backend import BumbleBLEBackend, _MAX_KNOWN_ADDRESSES
from core.homekit_ble import HomeKitBLEBridge, HomeKitPairingStore, clear_homekit_bridge, set_homekit_bridge
from core.registry import DeviceEntry
from core.sensors import decode_passive_readings
from drivers.loader import load_driver_registry
from mqtt.bridge import build_ha_discovery_messages
from tests.test_opnsense import FakeAddress, FakeBumbleDevice, FakeConnection, FakeTransport, FakeUUID

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_client(tmp_path: Path) -> TestClient:
    devices_file = tmp_path / "devices.yaml"
    devices_file.write_text("devices: {}\n", encoding="utf-8")
    extra_dir = tmp_path / "custom_drivers"
    extra_dir.mkdir(exist_ok=True)
    settings = Settings(
        devices_file=devices_file,
        yaml_drivers_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
        extra_drivers_dir=extra_dir,
        mdns_enabled=False,
    )
    return TestClient(create_app(settings=settings))


@pytest.mark.asyncio
async def test_bumble_targeted_discovery_short_circuits_and_disconnects_on_failure() -> None:
    discovered_svcs: list[str] = []
    state: dict[str, Any] = {"scans": 0, "discovered": 0, "writes": [], "connect_addrs": []}
    transport = FakeTransport()
    device = FakeBumbleDevice(state)

    class MultiServicePeer:
        def __init__(self, conn: FakeConnection) -> None:
            self.connection = conn
            self.services = [
                SimpleNamespace(uuid=FakeUUID("1800"), description="GAP", characteristics=[]),
                SimpleNamespace(uuid=FakeUUID("1801"), description="GATT", characteristics=[]),
                SimpleNamespace(uuid=FakeUUID("180a"), description="DIS", characteristics=[]),
                SimpleNamespace(uuid=FakeUUID("180f"), description="Battery", characteristics=[]),
                SimpleNamespace(uuid=FakeUUID("cba20d00-224d-11e6-9fb8-0002a5d5c51b"), description="SwitchBot", characteristics=[]),
            ]

        async def discover_services(self) -> None:
            return None

        async def discover_characteristics(self, service: Any = None) -> None:
            uid = service.uuid.to_hex_str("-")
            discovered_svcs.append(uid)
            if uid == "cba20d00-224d-11e6-9fb8-0002a5d5c51b":
                service.characteristics = [
                    SimpleNamespace(
                        uuid=FakeUUID("cba20002-224d-11e6-9fb8-0002a5d5c51b"),
                        description="Write",
                        properties=0x04,
                    )
                ]

        async def write_value(self, char: Any, value: bytes, with_response: bool = False) -> None:
            state["writes"].append((char.uuid.to_hex_str("-"), value, with_response))

    async def _factory(_spec: str) -> tuple[FakeTransport, FakeBumbleDevice]:
        return transport, device

    backend = BumbleBLEBackend(
        transport_spec="usb:0",
        device_factory=_factory,
        peer_factory=MultiServicePeer,
    )
    backend.remember_address("AA:BB:CC:DD:EE:10", FakeAddress("AA:BB:CC:DD:EE:10", "R"))

    ble = BLEManager(adapter="usb:0", backend="bumble", bumble_backend=backend, retries=0)
    await ble.start()
    try:
        res = await ble.execute_steps(
            "AA:BB:CC:DD:EE:10",
            [GattWriteStep("cba20002-224d-11e6-9fb8-0002a5d5c51b", b"\x57\x01\x00")],
        )
        assert res.steps_executed == 1
        # Must prioritize vendor service and short-circuit without probing 1800/1801/180a/180f!
        assert discovered_svcs == ["cba20d00-224d-11e6-9fb8-0002a5d5c51b"]
    finally:
        await ble.stop()

    # Verify direct BumbleClient.connect() disconnects if discovery fails
    class FailingPeer:
        def __init__(self, conn: FakeConnection) -> None:
            self.connection = conn

        async def discover_services(self) -> None:
            raise RuntimeError("GATT discovery boom")

        async def discover_characteristics(self, service: Any = None) -> None:
            return None

    fail_device = FakeBumbleDevice(state)

    async def _fail_factory(_spec: str) -> tuple[FakeTransport, FakeBumbleDevice]:
        return FakeTransport(), fail_device

    fail_backend = BumbleBLEBackend(
        transport_spec="usb:0",
        device_factory=_fail_factory,
        peer_factory=FailingPeer,
    )
    fail_backend.remember_address("AA:BB:CC:DD:EE:10", FakeAddress("AA:BB:CC:DD:EE:10", "R"))
    client = fail_backend.client_factory("AA:BB:CC:DD:EE:10")
    with pytest.raises(RuntimeError, match="GATT discovery boom"):
        await client.connect()
    assert len(fail_device.connections) == 1
    assert fail_device.connections[0].disconnected is True
    await fail_backend.close()


def test_bumble_known_addresses_is_bounded_lru() -> None:
    backend = BumbleBLEBackend(transport_spec="usb:0")
    for idx in range(_MAX_KNOWN_ADDRESSES + 50):
        mac = f"AA:BB:CC:00:{(idx >> 8) & 0xFF:02X}:{idx & 0xFF:02X}"
        backend.remember_address(mac, mac)
    assert len(backend._known_addresses) == _MAX_KNOWN_ADDRESSES
    # Oldest entry evicted, newest preserved
    assert backend.get_known_address("AA:BB:CC:00:00:00") is None
    last_idx = _MAX_KNOWN_ADDRESSES + 49
    last_mac = f"AA:BB:CC:00:{(last_idx >> 8) & 0xFF:02X}:{last_idx & 0xFF:02X}"
    assert backend.get_known_address(last_mac) == last_mac


def test_backup_import_rollback_and_driver_switch_compatibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path) as client:
        assert (
            client.post(
                "/devices",
                json={"name": "door_bot", "mac": "AA:BB:CC:DD:EE:11", "driver": "switchbot_bot"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/webhooks",
                json={"device": "door_bot", "command": "press", "label": "Press door"},
            ).status_code
            == 200
        )

        # Switching driver from switchbot_bot (has 'press') to switchbot_plug_mini (no 'press') must return 422
        bad_switch = client.post(
            "/devices",
            json={
                "name": "door_bot",
                "mac": "AA:BB:CC:DD:EE:11",
                "driver": "switchbot_plug_mini",
                "overwrite": True,
            },
        )
        assert bad_switch.status_code == 422
        assert "incompatible command 'press'" in bad_switch.json()["detail"]

        # Simulate disk failure during commit_import -> newly written custom YAML driver must roll back!
        reg = client.app.state.device_registry

        def _boom(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(reg, "commit_import", _boom)
        res = client.post(
            "/backup/import",
            json={
                "schema_version": 1,
                "replace": False,
                "custom_drivers": [
                    {
                        "id": "ephemeral_rollback_drv",
                        "name": "Rollback Test",
                        "characteristic_uuid": "fff3",
                        "commands": {"go": {"payload_hex": "01"}},
                    }
                ],
                "devices": {
                    "ephemeral_dev": {
                        "mac": "AA:BB:CC:DD:EE:88",
                        "driver": "ephemeral_rollback_drv",
                    }
                },
            },
        )
        assert res.status_code == 500
        assert not client.app.state.driver_registry.has("ephemeral_rollback_drv")
        assert not (tmp_path / "custom_drivers" / "ephemeral_rollback_drv.yaml").exists()


def test_bthome_v2_extended_objects_and_atc_bounds() -> None:
    # Header 0x40 + 0xF0 device id (2B) + 0xF2 fw (3B) + 0x57 sint8 temp (21 C)
    payload_57 = bytes([0x40, 0xF0, 0x01, 0x00, 0xF2, 0x01, 0x02, 0x03, 0x57, 21])
    dev_57 = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:61",
        name="BTHome57",
        rssi=-60,
        service_uuids=[],
        manufacturer_ids=[],
        service_data={"0000fcd2-0000-1000-8000-00805f9b34fb": payload_57.hex()},
    )
    assert decode_passive_readings(dev_57) == {"temperature_c": 21.0}

    # 0x58 sint8 * 0.35 C: -10 * 0.35 = -3.5 C
    payload_58 = bytes([0x40, 0x58, 246])  # 246 unsigned == -10 signed int8
    dev_58 = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:62",
        name="BTHome58",
        rssi=-60,
        service_uuids=[],
        manufacturer_ids=[],
        service_data={"0000fcd2-0000-1000-8000-00805f9b34fb": payload_58.hex()},
    )
    assert decode_passive_readings(dev_58) == {"temperature_c": -3.5}

    # Unrelated 13-byte 0x181a payload producing implausible -250.0 C (-2500 raw) must be rejected
    bogus_atc = bytes([0, 1, 2, 3, 4, 5]) + (-2500).to_bytes(2, "big", signed=True) + bytes([50, 90, 0, 0, 1])
    dev_bogus = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:63",
        name="NotATC",
        rssi=-60,
        service_uuids=[],
        manufacturer_ids=[],
        service_data={"0000181a-0000-1000-8000-00805f9b34fb": bogus_atc.hex()},
    )
    assert decode_passive_readings(dev_bogus) == {}


def test_ha_discovery_color_temp_and_no_dangling_via_device() -> None:
    drivers = load_driver_registry(
        yaml_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
    )
    msgs = build_ha_discovery_messages(
        "dieengs",
        "homeassistant",
        "kitchen_ceiling",
        DeviceEntry(mac="AA:BB:CC:DD:EE:45", driver="switchbot_ceiling_light", description="Kitchen"),
        drivers.get("switchbot_ceiling_light").metadata(),
    )
    assert len(msgs) == 1
    topic, cfg = msgs[0]
    assert topic == "homeassistant/light/dieengs_kitchen_ceiling/config"
    assert cfg["color_temp_kelvin"] is True
    assert cfg["min_kelvin"] == 2700
    assert cfg["max_kelvin"] == 6500
    assert "via_device" not in cfg["device"]


def test_schedule_runner_aligns_sleep_to_minute_boundary() -> None:
    runner = ScheduleRunner(BLEManager(), None)  # type: ignore[arg-type]
    wait_s = runner._next_sleep_seconds(datetime(2026, 12, 20, 7, 0, 15, 0))
    assert 44.9 <= wait_s <= 45.2


def test_opnsense_v014_boot_usb_composite_and_blank_host_reset(tmp_path: Path) -> None:
    devd_conf = (REPO_ROOT / "opnsense/devd/dieengs-usb.conf").read_text(encoding="utf-8")
    assert '"subsystem"   "INTERFACE"' in devd_conf
    assert '"intclass"    "0xe0"' in devd_conf

    rc_script = (REPO_ROOT / "opnsense/rc.d/dieengs").read_text(encoding="utf-8")
    assert "dump_curr_config_desc" in rc_script
    assert "bInterfaceClass" in rc_script

    build_repo = (REPO_ROOT / "opnsense/pkg/build-repo.sh").read_text(encoding="utf-8")
    assert "/usr/local/etc/rc.d/dieengs start" in build_repo
    assert "/usr/local/etc/rc.d/dieengs onestart" not in build_repo

    install_sh = (REPO_ROOT / "opnsense/install.sh").read_text(encoding="utf-8")
    assert "/usr/local/etc/rc.d/dieengs start" in install_sh

    # Verify sync-config.py reverts to LAN IP when <host> is cleared in config.xml
    sync_path = REPO_ROOT / "opnsense/sync-config.py"
    spec = importlib.util.spec_from_file_location("opnsense_sync_v014", sync_path)
    assert spec is not None and spec.loader is not None
    sync_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sync_mod)

    config_xml = tmp_path / "config.xml"
    config_xml.write_text(
        """<opnsense>
  <interfaces><lan><ipaddr>10.0.0.1</ipaddr></lan></interfaces>
  <OPNsense><dieengs><general>
    <enabled>1</enabled>
    <host></host>
    <port>8000</port>
    <ble_adapter>usb:0</ble_adapter>
  </general></dieengs></OPNsense>
</opnsense>
""",
        encoding="utf-8",
    )
    env_file = tmp_path / "dieengs.env"
    env_file.write_text("DIEENGS_HOST=192.168.99.99\nDIEENGS_API_KEY=keep-me\n", encoding="utf-8")
    rc_conf = tmp_path / "rc.conf"
    res = sync_mod.sync_config(
        config_xml=config_xml,
        env_file=env_file,
        rc_conf=rc_conf,
        data_dir=tmp_path / "data",
        app_dir=Path("/usr/local/dieengs"),
        apply_service=False,
    )
    assert res["host"] == "10.0.0.1"
    assert "DIEENGS_HOST=10.0.0.1" in env_file.read_text(encoding="utf-8")
    assert "DIEENGS_API_KEY=keep-me" in env_file.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_homekit_store_mtime_cache(tmp_path: Path) -> None:
    store = HomeKitPairingStore(tmp_path / "hk.json")
    assert store.list_pairings() == []
    await store.save_pairing(
        mac="AA:BB:CC:DD:EE:55",
        device_id="id-1",
        name="Front",
        pairing_data={"AccessoryPairingID": "id-1"},
    )
    assert len(store.list_pairings()) == 1
    assert store.get_pairing("AA:BB:CC:DD:EE:55") is not None

    bridge = HomeKitBLEBridge(store)
    set_homekit_bridge(bridge)
    clear_homekit_bridge(bridge)


def test_cli_rejects_invalid_adapter_upfront() -> None:
    rc = cli.main(["scan", "--adapter", "tcp-client:127.0.0.1:80"])
    assert rc == 1
