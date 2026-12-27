from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import bleak
import pytest
from fastapi.testclient import TestClient

from app import create_app
from config import Settings
from core.ble_manager import (
    BLEManager,
    DiscoveredDevice,
    GattWriteStep,
    validate_ble_adapter,
)
from core.bumble_backend import (
    BumbleBLEBackend,
    is_bumble_transport,
    parse_bumble_advertisement,
)
from core.bumble_bleak_shim import install_bumble_bleak_shim, uninstall_bumble_bleak_shim
from core.fingerprints import fingerprint_device
from core.homekit_ble import HomeKitBLEBridge, HomeKitBLEError, HomeKitPairingStore
from core.sensors import decode_passive_readings
from drivers.loader import load_driver_registry
from drivers.schema import YamlDriverProfile
from tests.test_opnsense import FakeAdData, FakeAddress, FakeBumbleDevice, FakePeer, FakeTransport

REPO_ROOT = Path(__file__).resolve().parent.parent


def _build_test_client(tmp_path: Path) -> TestClient:
    devices_file = tmp_path / "devices.yaml"
    devices_file.write_text("devices: {}\n", encoding="utf-8")
    extra_dir = tmp_path / "custom_drivers"
    extra_dir.mkdir()
    settings = Settings(
        devices_file=devices_file,
        yaml_drivers_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
        extra_drivers_dir=extra_dir,
        mdns_enabled=False,
    )
    app = create_app(settings=settings)
    return TestClient(app)


# --- 1. BLEManager queue shutdown & adapter allowlist ---


@pytest.mark.asyncio
async def test_ble_manager_stop_with_non_empty_queue_does_not_crash() -> None:
    ble = BLEManager()
    # Pre-populate queue with a pending task so PriorityQueue compares shutdown sentinel against it
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    async def _noop() -> str:
        return "ok"

    from core.ble_manager import _QueuedTask

    await ble._queue.put(_QueuedTask(priority=0, sequence=1, future=fut, runner=_noop))
    await ble.start()
    # Stopping immediately must not raise TypeError: '<' not supported between instances of 'NoneType' and '_QueuedTask'
    await ble.stop()


def test_validate_ble_adapter_allowlist() -> None:
    assert validate_ble_adapter(None) is None
    assert validate_ble_adapter("") is None
    assert validate_ble_adapter("hci0") == "hci0"
    assert validate_ble_adapter("usb:0") == "usb:0"
    assert validate_ble_adapter("usb:0b05:190e") == "usb:0b05:190e"
    assert validate_ble_adapter("pyusb:0") == "pyusb:0"

    for bad in (
        "tcp-client:127.0.0.1:1234",
        "tcp-server:0.0.0.0:1234",
        "file:/etc/passwd",
        "serial:/dev/ttyUSB0,115200",
        "hci0;id",
        "ws-client:ws://169.254.169.254/",
    ):
        with pytest.raises(ValueError):
            validate_ble_adapter(bad)
        assert is_bumble_transport(bad) is False


def test_api_rejects_malicious_ble_adapter(tmp_path: Path) -> None:
    with _build_test_client(tmp_path) as client:
        assert client.get("/scan?adapter=tcp-client:127.0.0.1:1234").status_code == 422
        assert (
            client.post(
                "/raw",
                json={
                    "mac": "AA:BB:CC:DD:EE:FF",
                    "characteristic_uuid": "fff3",
                    "payload_hex": "0102",
                    "adapter": "file:/etc/passwd",
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/devices",
                json={
                    "name": "bad_dev",
                    "mac": "AA:BB:CC:DD:EE:FF",
                    "driver": "switchbot_bot",
                    "adapter": "serial:/dev/ttyUSB0",
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/test",
                json={
                    "mac": "AA:BB:CC:DD:EE:FF",
                    "driver": "switchbot_bot",
                    "adapter": "tcp-client:127.0.0.1:80",
                },
            ).status_code
            == 422
        )


# --- 2. Bumble advertisement resilience & Bleak shim service_uuids filter ---


def test_parse_bumble_advertisement_survives_malformed_utf8_name() -> None:
    class RawFakeAdData(FakeAdData):
        def get_all(self, ad_type: int, raw: bool = False) -> list[Any]:
            return list(self._entries.get(ad_type, []))

    adv = SimpleNamespace(
        address=FakeAddress("11:22:33:44:55:77", "R"),
        rssi=-70,
        data=RawFakeAdData({0x09: [b"\xff\xfeBadName"]}),
    )
    dev_obj, adv_obj = parse_bumble_advertisement(adv)
    assert dev_obj.address == "11:22:33:44:55:77"
    assert adv_obj.local_name is not None
    assert "BadName" in adv_obj.local_name


@pytest.mark.asyncio
async def test_bumble_bleak_scanner_filters_service_uuids_correctly() -> None:
    state: dict[str, Any] = {"scans": 0, "discovered": 0, "writes": [], "connect_addrs": []}
    transport = FakeTransport()
    device = FakeBumbleDevice(state)

    async def _factory(_spec: str) -> tuple[FakeTransport, FakeBumbleDevice]:
        return transport, device

    backend = BumbleBLEBackend(
        transport_spec="usb:0",
        device_factory=_factory,
        peer_factory=lambda conn: FakePeer(conn, state),
    )
    assert install_bumble_bleak_shim(backend) is True
    try:
        matched: list[str] = []
        matching_scanner = bleak.BleakScanner(
            detection_callback=lambda dev, _adv: matched.append(dev.address),
            service_uuids=["cba20d00-224d-11e6-9fb8-0002a5d5c51b"],
        )
        await matching_scanner.start()
        await matching_scanner.stop()
        assert matched == ["AA:BB:CC:DD:EE:10"]

        unmatched: list[str] = []
        other_scanner = bleak.BleakScanner(
            detection_callback=lambda dev, _adv: unmatched.append(dev.address),
            service_uuids=["0000180d-0000-1000-8000-00805f9b34fb"],
        )
        await other_scanner.start()
        await other_scanner.stop()
        assert unmatched == []
    finally:
        uninstall_bumble_bleak_shim()
        await backend.close()


# --- 3. HomeKit BLE: cache reuse, scanner stop before GATT, error dict check ---


@pytest.mark.asyncio
async def test_homekit_ble_cache_reuse_and_put_characteristics_error_dict(tmp_path: Path) -> None:
    from core.homekit_ble import LOCK_TARGET_STATE_UUID

    store_path = tmp_path / "homekit_pairings.json"
    pairing_store = HomeKitPairingStore(store_path)
    await pairing_store.save_pairing(
        mac="AA:BB:CC:DD:EE:55",
        device_id="AA:BB:CC:DD:EE:55",
        name="Front Lock",
        pairing_data={"AccessoryPairingID": "id-1", "Connection": "BLE"},
    )

    class FakePairing:
        async def list_accessories_and_characteristics(self) -> list[dict[str, Any]]:
            return [
                {
                    "aid": 1,
                    "services": [
                        {
                            "characteristics": [
                                {"type": LOCK_TARGET_STATE_UUID, "iid": 10},
                            ]
                        }
                    ],
                }
            ]

        async def put_characteristics(self, _chars: list[tuple[int, int, Any]]) -> dict[Any, Any]:
            return {(1, 10): {"status": -70402, "description": "Unable to communicate"}}

        async def close(self) -> None:
            return None

    class FakeScanner:
        def __init__(self) -> None:
            self.stopped = False

        async def stop(self) -> None:
            self.stopped = True

    controllers: list[Any] = []

    class FakeController:
        def __init__(self, char_cache: Any = None) -> None:
            self.char_cache = char_cache
            self.initial_scanner = FakeScanner()
            self._scanner: FakeScanner | None = self.initial_scanner
            self.scanner_stopped_before_load_pairing = False
            controllers.append(self)

        async def async_start(self) -> None:
            return None

        async def async_stop(self) -> None:
            return None

        def load_pairing(self, _alias: str, _data: dict[str, Any]) -> FakePairing:
            self.scanner_stopped_before_load_pairing = self._scanner is None and self.initial_scanner.stopped
            return FakePairing()

    # Verify real _create_controller() reuses one persistent CharacteristicCacheMemory
    real_bridge = HomeKitBLEBridge(pairing_store)
    ctrl_a = real_bridge._create_controller()
    ctrl_b = real_bridge._create_controller()
    assert real_bridge._char_cache is not None
    assert ctrl_a._char_cache is real_bridge._char_cache
    assert ctrl_b._char_cache is real_bridge._char_cache

    bridge = HomeKitBLEBridge(
        pairing_store,
        controller_factory=lambda: FakeController(char_cache=real_bridge._char_cache),
    )

    async def _fake_wait(_ctrl: Any, *, mac: str | None = None, device_id: str | None = None, timeout: float = 12.0) -> Any:
        return SimpleNamespace(device=SimpleNamespace(address=mac or "AA:BB:CC:DD:EE:55"))

    bridge._wait_for_discovery = _fake_wait  # type: ignore[method-assign]

    ble = BLEManager()
    await ble.start()
    try:
        with pytest.raises(HomeKitBLEError, match="rejected state write"):
            await bridge.set_lock_state(ble, "AA:BB:CC:DD:EE:55", locked=True, timeout=1.0)

        # Second call must reuse the exact same characteristic cache and stop scanner before GATT
        with pytest.raises(HomeKitBLEError, match="rejected state write"):
            await bridge.set_lock_state(ble, "AA:BB:CC:DD:EE:55", locked=False, timeout=1.0)
    finally:
        await ble.stop()

    assert len(controllers) == 2
    assert controllers[0].char_cache is controllers[1].char_cache
    assert controllers[0].scanner_stopped_before_load_pairing is True
    assert controllers[1].scanner_stopped_before_load_pairing is True


# --- 4. HomeKit BLE Lock webhooks/scenes/schedules & driver shadowing guard ---


def test_homekit_lock_works_in_webhooks_scenes_and_schedules(tmp_path: Path) -> None:
    with _build_test_client(tmp_path) as client:
        res = client.post(
            "/devices",
            json={
                "name": "front_lock",
                "mac": "AA:BB:CC:DD:EE:99",
                "driver": "homekit_ble_lock",
                "description": "Front Door",
            },
        )
        assert res.status_code == 200

        # Valid commands succeed without NotImplementedError 500
        wh = client.post("/webhooks", json={"device": "front_lock", "command": "lock", "label": "Lock front"})
        assert wh.status_code == 200

        sc = client.post(
            "/scenes",
            json={
                "name": "goodnight_lock",
                "label": "Goodnight",
                "steps": [{"device": "front_lock", "command": "lock"}],
            },
        )
        assert sc.status_code == 200

        sh = client.post(
            "/schedules",
            json={
                "id": "nightly_lock",
                "label": "Nightly lock",
                "time": "22:00",
                "days": ["mon", "tue"],
                "target_type": "device",
                "target": "front_lock",
                "command": "lock",
            },
        )
        assert sh.status_code == 200

        # Unknown command returns 404 cleanly (not 500 NotImplementedError)
        bad_wh = client.post("/webhooks", json={"device": "front_lock", "command": "nonexistent"})
        assert bad_wh.status_code == 404


def test_yaml_driver_endpoint_cannot_shadow_builtin_python_plugin(tmp_path: Path) -> None:
    with _build_test_client(tmp_path) as client:
        res = client.post(
            "/drivers/yaml",
            json={
                "id": "homekit_ble_lock",
                "name": "Shadowed Lock",
                "characteristic_uuid": "fff3",
                "commands": {"lock": {"payload_hex": "01"}},
            },
        )
        assert res.status_code == 422

        del_res = client.delete("/drivers/yaml/homekit_ble_lock")
        assert del_res.status_code in (400, 404, 409, 422)


# --- 5. Drivers, fingerprints, BTHome v2, and YAML schema hardening ---


def test_drivers_and_fingerprints_audit_fixes() -> None:
    registry = load_driver_registry(
        yaml_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
    )

    # SwitchBot Blind Tilt stop payload fixed
    tilt = registry.get("switchbot_blind_tilt")
    assert tilt.build_steps("stop")[0].payload_hex == "570f450100ff"

    # SwitchBot Curtain & Plug Mini match high-bit (| 0x80) fd3d prefixes
    curtain_hb = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:01",
        name="WoCurtain",
        rssi=-55,
        service_uuids=[],
        manufacturer_ids=[],
        service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": "e30064"},
    )
    assert fingerprint_device(curtain_hb, registry)["suggested_driver"] == "switchbot_curtain"

    plug_hb = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:02",
        name="WoPlug",
        rssi=-55,
        service_uuids=[],
        manufacturer_ids=[],
        service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": "ea0064"},
    )
    assert fingerprint_device(plug_hb, registry)["suggested_driver"] == "switchbot_plug_mini"

    # Desky-1234 must NOT be misclassified as IKEA IDASEN (trailing space in "Desk " preserved)
    desky = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:03",
        name="Desky-1234",
        rssi=-60,
        service_uuids=[],
        manufacturer_ids=[],
    )
    assert fingerprint_device(desky, registry)["suggested_driver"] != "linak_idasen_desk"

    # Govee H5075 hygrometer must NOT be misclassified as govee_led_stub
    h5075 = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:04",
        name="GVH5075_1A2B",
        rssi=-60,
        service_uuids=[],
        manufacturer_ids=[34818],
    )
    fp_h5075 = fingerprint_device(h5075, registry)
    assert fp_h5075["suggested_driver"] is None
    assert fp_h5075["support"] != "ready"

    # Non-driver catalog winner (Apple) must NOT fall back to a losing driver
    apple_hybrid = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:05",
        name="MacBook Pro",
        rssi=-45,
        service_uuids=[],
        manufacturer_ids=[76, 34818],
    )
    fp_apple = fingerprint_device(apple_hybrid, registry)
    assert fp_apple["support"] == "personal"
    assert fp_apple["suggested_driver"] is None

    # Duplicate suggested_name deduplication across a scan
    used: set[str] = set()
    bot1 = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:11",
        name="WoHand",
        rssi=-55,
        service_uuids=[],
        manufacturer_ids=[],
        service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": "480064"},
    )
    bot2 = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:12",
        name="WoHand",
        rssi=-58,
        service_uuids=[],
        manufacturer_ids=[],
        service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": "480064"},
    )
    fp1 = fingerprint_device(bot1, registry, used_names=used)
    fp2 = fingerprint_device(bot2, registry, used_names=used)
    assert fp1["suggested_name"] == "switchbot_bot"
    assert fp2["suggested_name"] == "switchbot_bot_2"


def test_bthome_v2_skips_unparsed_objects_before_temp_and_humidity() -> None:
    # Header 0x40 (v2 unencrypted)
    # 0x12 CO2 (2 bytes: 0x01, 0x02)
    # 0x1A Door binary (1 byte: 0x01)
    # 0x53 Text (length=2, b"ok")
    # 0x2E Humidity uint8 (1 byte: 55%)
    # 0x45 Temperature sint16 * 0.1 (2 bytes LE: 225 -> 22.5 C)
    payload = bytes([0x40, 0x12, 0x01, 0x02, 0x1A, 0x01, 0x53, 0x02, ord("o"), ord("k"), 0x2E, 55, 0x45, 0xE1, 0x00])
    dev = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:66",
        name="BTHomeSensor",
        rssi=-62,
        service_uuids=[],
        manufacturer_ids=[],
        service_data={"0000fcd2-0000-1000-8000-00805f9b34fb": payload.hex()},
    )
    readings = decode_passive_readings(dev)
    assert readings["humidity_pct"] == 55
    assert readings["temperature_c"] == 22.5


def test_yaml_schema_rejects_bad_hex_widths_and_non_finite_floats() -> None:
    with pytest.raises(ValueError):
        YamlDriverProfile.model_validate(
            {
                "id": "bad_odd_width",
                "name": "Bad Width",
                "characteristic_uuid": "fff3",
                "commands": {
                    "set": {
                        "template_hex": "aa{val:03x}",
                        "params": {"val": {"type": "int", "min": 0, "max": 100}},
                    }
                },
            }
        )

    with pytest.raises(ValueError):
        YamlDriverProfile.model_validate(
            {
                "id": "bad_huge_width",
                "name": "Huge Width",
                "characteristic_uuid": "fff3",
                "commands": {
                    "set": {
                        "template_hex": "aa{val:099999x}",
                        "params": {"val": {"type": "int", "min": 0, "max": 100}},
                    }
                },
            }
        )

    with pytest.raises(ValueError):
        YamlDriverProfile.model_validate(
            {
                "id": "bad_overflow",
                "name": "Overflow",
                "characteristic_uuid": "fff3",
                "commands": {
                    "set": {
                        "template_hex": "aa{val:02x}",
                        "params": {"val": {"type": "int", "min": 0, "max": 500}},
                    }
                },
            }
        )

    # Non-finite float rejected in param coercion
    prof = YamlDriverProfile.model_validate(
        {
            "id": "good_float",
            "name": "Good Float",
            "characteristic_uuid": "fff3",
            "commands": {
                "set": {
                    "template_hex": "aa{val:02x}",
                    "params": {"val": {"type": "float", "min": 0, "max": 100}},
                }
            },
        }
    )
    with pytest.raises(ValueError, match="finite"):
        prof.commands["set"].render_payload({"val": float("nan")})


# --- 6. Infra & UI security regressions ---


def test_infra_and_ui_hardening_invariants() -> None:
    rc_text = (REPO_ROOT / "opnsense/rc.d/dieengs").read_text(encoding="utf-8")
    assert 'procname="python"' not in rc_text
    assert '. "${dieengs_env_file}"' not in rc_text
    assert 'dieengs_group:="dieengs"' in rc_text
    assert "unset dieengs_user dieengs_group" in rc_text

    build_repo_text = (REPO_ROOT / "opnsense/pkg/build-repo.sh").read_text(encoding="utf-8")
    assert "post-deinstall: <<EOD" in build_repo_text
    assert "pre-deinstall: <<EOD" in build_repo_text

    devd_text = (REPO_ROOT / "opnsense/devd/dieengs-usb.conf").read_text(encoding="utf-8")
    assert '"devclass"' in devd_text and '"0xe0"' in devd_text
    assert '"devsubclass"' in devd_text and '"0x01"' in devd_text
    assert '"devprotocol"' in devd_text and '"0x01"' in devd_text
    assert "group dieengs" in devd_text
    assert "group operator" not in devd_text

    for script_rel in ("opnsense/install.sh", "opnsense/pkg/post-install.sh"):
        txt = (REPO_ROOT / script_rel).read_text(encoding="utf-8")
        assert 'signature_type: "none"' not in txt
        assert "b0170035af3acc5f3f3ae1859dc717101b4e6c1d0a794ad554928ca0cbb2f438" in txt

    service_text = (REPO_ROOT / "lxc/dieengs.service").read_text(encoding="utf-8")
    assert "User=dieengs" in service_text
    assert "Group=dieengs" in service_text

    ui_text = (REPO_ROOT / "ui/index.html").read_text(encoding="utf-8")
    assert "refreshAll(" not in ui_text
