from __future__ import annotations

import struct
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import create_app
from config import Settings
from core.ble_manager import BLEManager, DiscoveredDevice
from core.fingerprints import fingerprint_device
from core.homekit_ble import (
    BATTERY_LEVEL_UUID,
    BRIGHTNESS_UUID,
    COLOR_TEMP_UUID,
    CURRENT_TEMP_UUID,
    HUE_UUID,
    HomeKitBLEBridge,
    HomeKitPairingStore,
    ON_UUID,
    SATURATION_UUID,
    TARGET_POSITION_UUID,
    TARGET_TEMP_UUID,
)
from core.sensors import decode_passive_readings, decode_passive_readings_with_protocol
from drivers.loader import load_driver_registry

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_registry():
    return load_driver_registry(
        yaml_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
    )


def test_expanded_passive_sensor_pack_all_protocols() -> None:
    # 1. Govee H5075 positive (22.6C, 49.5% RH -> 226495 = 0x0374BF, 96% batt)
    govee_pos = DiscoveredDevice(
        mac="AA:00:00:00:00:01",
        name="GVH5075_4F2A",
        rssi=-58,
        manufacturer_ids=[0xEC88],
        manufacturer_data={0xEC88: "000374bf6000"},
    )
    res, proto = decode_passive_readings_with_protocol(govee_pos)
    assert proto == "govee_h5075"
    assert res == {"temperature_c": 22.6, "humidity_pct": 49.5, "battery_pct": 96}

    # Govee H5075 negative (-4.2C, 65.0% RH -> (42650 | 0x800000) = 0x80A69A)
    govee_neg = DiscoveredDevice(
        mac="AA:00:00:00:00:02",
        name="GVH5075_FREEZE",
        rssi=-62,
        manufacturer_ids=[0xEC88],
        manufacturer_data={0xEC88: "0080a69a5000"},
    )
    assert decode_passive_readings(govee_neg) == {"temperature_c": -4.2, "humidity_pct": 65.0, "battery_pct": 80}

    # Govee H5074 (7 bytes: 21.35C, 54.2% RH, 88% batt)
    h5074_raw = b"\x00" + struct.pack("<hH", 2135, 5420) + bytes([88, 0])
    govee_5074 = DiscoveredDevice(
        mac="AA:00:00:00:00:03",
        name="Govee_H5074_1234",
        rssi=-60,
        manufacturer_ids=[0xEC88],
        manufacturer_data={0xEC88: h5074_raw.hex()},
    )
    assert decode_passive_readings_with_protocol(govee_5074) == (
        {"temperature_c": 21.35, "humidity_pct": 54.2, "battery_pct": 88},
        "govee_h5074",
    )

    # Govee H5179 (9 bytes: 19.50C, 45.0% RH, 72% batt)
    h5179_raw = b"\x00\x00\x00\x00" + struct.pack("<hH", 1950, 4500) + bytes([72])
    govee_5179 = DiscoveredDevice(
        mac="AA:00:00:00:00:04",
        name="Govee_H5179_9999",
        rssi=-63,
        manufacturer_ids=[0x8801],
        manufacturer_data={0x8801: h5179_raw.hex()},
    )
    assert decode_passive_readings_with_protocol(govee_5179) == (
        {"temperature_c": 19.5, "humidity_pct": 45.0, "battery_pct": 72},
        "govee_h5179",
    )

    # 2. Inkbird IBS-TH2 ("sps": 23.45C -> company_id = 2345, hum = 51.2%, batt = 93%)
    ink_tail = struct.pack("<H", 5120) + b"\x00\x00\x00" + bytes([93, 0])
    inkbird = DiscoveredDevice(
        mac="AA:00:00:00:00:05",
        name="sps",
        rssi=-65,
        manufacturer_ids=[2345],
        manufacturer_data={2345: ink_tail.hex()},
    )
    assert decode_passive_readings_with_protocol(inkbird) == (
        {"temperature_c": 23.45, "humidity_pct": 51.2, "battery_pct": 93},
        "inkbird",
    )

    # 3. ThermoPro TP357 (6 bytes: byte0=0xc2, int16 LE temp=215 -> 21.5C, hum=48%)
    tp_full = b"\xc2" + struct.pack("<h", 215) + bytes([48, 0, 0])
    tp_mfg_id = struct.unpack_from("<H", tp_full, 0)[0]
    thermopro = DiscoveredDevice(
        mac="AA:00:00:00:00:06",
        name="TP357 (ABCD)",
        rssi=-64,
        manufacturer_ids=[tp_mfg_id],
        manufacturer_data={tp_mfg_id: tp_full[2:].hex()},
    )
    assert decode_passive_readings_with_protocol(thermopro) == (
        {"temperature_c": 21.5, "humidity_pct": 48},
        "thermopro",
    )

    # 4. Qingping / ClearGrass (0xFDCD: header 8B + TLV 0x01 temp/hum + 0x02 batt + 0x04 door)
    qp_payload = (
        bytes(8)
        + bytes([0x01, 0x04]) + struct.pack("<hH", 242, 530)
        + bytes([0x02, 0x01, 87])
        + bytes([0x04, 0x01, 1])
    )
    qingping = DiscoveredDevice(
        mac="AA:00:00:00:00:07",
        name="Qingping Temp",
        rssi=-61,
        service_data={"0000fdcd-0000-1000-8000-00805f9b34fb": qp_payload.hex()},
    )
    assert decode_passive_readings_with_protocol(qingping) == (
        {"temperature_c": 24.2, "humidity_pct": 53.0, "battery_pct": 87, "door_open": True},
        "qingping",
    )

    # 5. Xiaomi MiBeacon unencrypted (0xFE95: fc=0x0050 has_mac+has_obj, obj 0x100D temp+hum)
    mi_payload = (
        struct.pack("<H", 0x0050)
        + b"\xaa\x01\x01"
        + b"\x11\x22\x33\x44\x55\x66"
        + struct.pack("<HB", 0x100D, 4)
        + struct.pack("<hH", 218, 465)
    )
    mibeacon = DiscoveredDevice(
        mac="AA:00:00:00:00:08",
        name="MJ_HT_V1",
        rssi=-66,
        service_data={"0000fe95-0000-1000-8000-00805f9b34fb": mi_payload.hex()},
    )
    assert decode_passive_readings_with_protocol(mibeacon) == (
        {"temperature_c": 21.8, "humidity_pct": 46.5},
        "mibeacon",
    )

    # 6. Shelly BLU BTHome v2 (door open + motion + double_press + CO2)
    shelly_payload = bytes([0x40, 0x01, 95, 0x12, 0x20, 0x03, 0x1A, 0x01, 0x21, 0x01, 0x3A, 0x02])
    shelly = DiscoveredDevice(
        mac="AA:00:00:00:00:09",
        name="SBDW-002C",
        rssi=-55,
        service_data={"0000fcd2-0000-1000-8000-00805f9b34fb": shelly_payload.hex()},
    )
    assert decode_passive_readings_with_protocol(shelly) == (
        {"battery_pct": 95, "co2_ppm": 800, "door_open": True, "motion": True, "button_event": "double_press"},
        "shelly_blu",
    )

    # 7. SwitchBot Contact Sensor (0x64) + RuuviTag v3 (0x03)
    sb_contact = DiscoveredDevice(
        mac="AA:00:00:00:00:0A",
        name="WoContact",
        rssi=-59,
        service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": "64405a03"},
    )
    assert decode_passive_readings(sb_contact) == {
        "battery_pct": 90,
        "motion": True,
        "door_open": True,
        "light_detected": True,
    }

    ruuvi3_raw = bytes([0x03, 100, 22, 50]) + struct.pack(">H", 51325) + bytes(6) + struct.pack(">H", 2950)
    ruuvi3 = DiscoveredDevice(
        mac="AA:00:00:00:00:0B",
        name="Ruuvi3",
        rssi=-67,
        manufacturer_ids=[0x0499],
        manufacturer_data={0x0499: ruuvi3_raw.hex()},
    )
    r3, r3_proto = decode_passive_readings_with_protocol(ruuvi3)
    assert r3_proto == "ruuvi_v3"
    assert r3["temperature_c"] == 22.5
    assert r3["humidity_pct"] == 50.0
    assert r3["pressure_hpa"] == 1013.2


@pytest.mark.asyncio
async def test_universal_homekit_ble_accessory_control_and_capabilities(tmp_path: Path) -> None:
    registry = _load_registry()

    # Fingerprint detects Eve Energy HAP-BLE outlet (acid=7) as homekit_ble_accessory
    eve_outlet = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:77",
        name="Eve Energy 88B1",
        rssi=-56,
        manufacturer_ids=[76],
        manufacturer_data={76: "062d00a1b2c3d4e5f6070001000202a1b2c3d4"},
    )
    fp = fingerprint_device(eve_outlet, registry)
    assert fp["support"] == "ready"
    assert fp["suggested_driver"] == "homekit_ble_accessory"

    store = HomeKitPairingStore(tmp_path / "hk.json")
    await store.save_pairing(
        mac="AA:BB:CC:DD:EE:77",
        device_id="AA:BB:CC:DD:EE:77",
        name="Eve Lamp",
        pairing_data={"AccessoryPairingID": "eve-1", "Connection": "BLE"},
    )

    writes_seen: list[list[tuple[int, int, Any]]] = []

    class FakeHapPairing:
        async def list_accessories_and_characteristics(self) -> list[dict[str, Any]]:
            return [
                {
                    "aid": 1,
                    "services": [
                        {
                            "characteristics": [
                                {"type": ON_UUID, "iid": 10},
                                {"type": BRIGHTNESS_UUID, "iid": 11},
                                {"type": HUE_UUID, "iid": 12},
                                {"type": SATURATION_UUID, "iid": 13},
                                {"type": COLOR_TEMP_UUID, "iid": 14},
                                {"type": TARGET_POSITION_UUID, "iid": 15},
                                {"type": CURRENT_TEMP_UUID, "iid": 16},
                                {"type": TARGET_TEMP_UUID, "iid": 17},
                                {"type": BATTERY_LEVEL_UUID, "iid": 18},
                            ]
                        }
                    ],
                }
            ]

        async def get_characteristics(self, keys: list[tuple[int, int]]) -> dict[tuple[int, int], dict[str, Any]]:
            vals = {
                (1, 10): {"value": 1},
                (1, 11): {"value": 75},
                (1, 16): {"value": 21.5},
                (1, 18): {"value": 94},
            }
            return {k: vals[k] for k in keys if k in vals}

        async def put_characteristics(self, writes: list[tuple[int, int, Any]]) -> dict[Any, Any]:
            writes_seen.append(writes)
            return {}

        async def close(self) -> None:
            return None

    class FakeCtrl:
        _scanner = None

        async def async_start(self) -> None:
            return None

        async def async_stop(self) -> None:
            return None

        def load_pairing(self, _alias: str, _data: dict[str, Any]) -> FakeHapPairing:
            return FakeHapPairing()

    bridge = HomeKitBLEBridge(store, controller_factory=FakeCtrl)

    async def _fake_wait(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(device=SimpleNamespace(address="AA:BB:CC:DD:EE:77"))

    bridge._wait_for_discovery = _fake_wait  # type: ignore[method-assign]
    ble = BLEManager()
    await ble.start()
    try:
        status_res = await bridge.get_accessory_status(ble, "AA:BB:CC:DD:EE:77")
        assert set(["on", "off", "brightness", "color", "color_temp", "position", "temperature"]).issubset(
            set(status_res["capabilities"])
        )
        assert status_res["readings"]["on"] is True
        assert status_res["readings"]["brightness"] == 75
        assert status_res["battery_pct"] == 94

        await bridge.execute_command(ble, "AA:BB:CC:DD:EE:77", "brightness", {"brightness": 60})
        await bridge.execute_command(ble, "AA:BB:CC:DD:EE:77", "color", {"r": 0, "g": 255, "b": 0})
        await bridge.execute_command(ble, "AA:BB:CC:DD:EE:77", "color_temp", {"kelvin": 4000})
        await bridge.execute_command(ble, "AA:BB:CC:DD:EE:77", "position", {"position": 40})
        await bridge.execute_command(ble, "AA:BB:CC:DD:EE:77", "temperature", {"temperature_c": 22.5})
    finally:
        await ble.stop()

    assert writes_seen[0] == [(1, 10, 1), (1, 11, 60)]
    assert writes_seen[1] == [(1, 10, 1), (1, 12, 120.0), (1, 13, 100.0)]
    assert writes_seen[2] == [(1, 14, 250)]
    assert writes_seen[3] == [(1, 15, 40)]
    assert writes_seen[4] == [(1, 17, 22.5)]


def test_new_drivers_and_sig_gatt_and_modular_ui_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = _load_registry()

    # Verify new drivers load and encode exact payloads
    sig = registry.get("bluetooth_sig_gatt")
    assert sig.build_steps("alert_high")[0].payload_hex == "02"
    assert sig.build_steps("on")[0].payload_hex == "01"

    mh = registry.get("magichome_led")
    assert mh.build_steps("on")[0].payload_hex == "cc2333"
    assert mh.build_steps("color", {"r": 255, "g": 0, "b": 128})[0].payload_hex == "56ff008000f0aa"

    lotus = registry.get("lotus_lantern_led")
    assert lotus.build_steps("on")[0].payload_hex == "7e0004f00001ff00ef"
    assert lotus.build_steps("brightness", {"brightness": 50})[0].payload_hex == "7e00013200000000ef"

    desk = registry.get("jiecang_desk")
    assert desk.build_steps("preset_1")[0].payload_hex == "f1f10500057e"

    govee = registry.get("govee_led_stub")
    ct_pkt = bytes.fromhex(govee.build_steps("color_temp", {"kelvin": 4000})[0].payload_hex)
    assert len(ct_pkt) == 20
    ka_pkt = bytes.fromhex(govee.build_steps("keepalive")[0].payload_hex)
    assert len(ka_pkt) == 20 and ka_pkt[0] == 0xAA and ka_pkt[1] == 0x01

    # Demo mode tests modular UI asset serving, tightened CSP, /explore/{mac}/read, and passive sensor status
    devices_file = tmp_path / "devices.yaml"
    devices_file.write_text("devices: {}\n", encoding="utf-8")
    monkeypatch.setenv("DIEENGS_DEVICES_FILE", str(devices_file))
    settings = Settings(
        devices_file=devices_file,
        yaml_drivers_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
        extra_drivers_dir=tmp_path / "custom",
        demo_mode=True,
        mdns_enabled=False,
    )
    with TestClient(create_app(settings=settings)) as client:
        # Root HTML uses strict script-src 'self' (no unsafe-inline) and modular assets
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        csp = root_resp.headers["content-security-policy"]
        assert "script-src 'self';" in csp
        assert 'src="/assets/js/main.js"' in root_resp.text
        assert 'href="/assets/styles.css"' in root_resp.text

        # Static modular assets serve with ETag + 304 and block path traversal / HTML
        css_resp = client.get("/assets/styles.css")
        assert css_resp.status_code == 200
        assert "overscroll-behavior: contain" in css_resp.text
        assert client.get("/assets/styles.css", headers={"If-None-Match": css_resp.headers["etag"]}).status_code == 304
        assert client.get("/assets/js/studio.js").status_code == 200
        assert client.get("/assets/index.html").status_code == 404
        assert client.get("/assets/../app.py").status_code == 404

        # Guided Learn-from-GATT live characteristic read
        read_resp = client.post(
            "/explore/AA:BB:CC:01:02:01/read",
            json={"characteristic_uuid": "2a19"},
        )
        assert read_resp.status_code == 200
        assert read_resp.json()["uint8"] == 92

        # Passive sensor monitor saves & returns live telemetry via /status
        scan_resp = client.get("/scan?timeout=0.3")
        assert scan_resp.status_code == 200
        govee_item = next(d for d in scan_resp.json()["devices"] if d["mac"] == "AA:BB:CC:01:02:09")
        assert govee_item["readings"]["temperature_c"] == 22.6
        assert govee_item["fingerprint"]["monitorable"] is True

        save_sensor = client.post(
            "/devices",
            json={"name": "bench_hygrometer", "mac": "AA:BB:CC:01:02:09", "driver": "passive_ble_sensor"},
        )
        assert save_sensor.status_code == 200
        st_resp = client.get("/devices/bench_hygrometer/status")
        assert st_resp.status_code == 200
        assert st_resp.json()["readings"]["temperature_c"] == 22.6
        assert st_resp.json()["battery_pct"] == 96

    # Verify pinned OPNsense lockfiles
    for lock_rel in ("opnsense/requirements-lock.txt", "opnsense/requirements-homekit-lock.txt"):
        lines = [
            ln.strip()
            for ln in (REPO_ROOT / lock_rel).read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        assert len(lines) >= 8
        assert all("==" in ln for ln in lines)
