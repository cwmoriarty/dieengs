from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import cli
from app import create_app
from config import Settings
from core.automation import ScheduleEntry, ScheduleRunner
from core.ble_manager import BLEManager, DiscoveredDevice
from core.qr import build_onboarding_url, render_terminal_qr
from core.registry import DeviceEntry, DeviceRegistry
from core.sensors import decode_passive_readings
from drivers.loader import load_driver_registry
from mqtt.bridge import build_ha_discovery_messages

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_passive_sensor_decoders_switchbot_bthome_ruuvi_and_atc() -> None:
    # SwitchBot Meter: 0x54 ('T'), 0x00, 0x5b (91% batt), 0x04 (.4C), 0x96 (+22C), 0x30 (48% RH)
    sb_meter = DiscoveredDevice(
        mac="AA:BB:CC:00:00:01",
        name="WoSensorTH",
        rssi=-55,
        service_uuids=[],
        manufacturer_ids=[2409],
        service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": "54005b049630"},
    )
    sb_res = decode_passive_readings(sb_meter)
    assert sb_res == {"battery_pct": 91, "temperature_c": 22.4, "humidity_pct": 48}

    # BTHome v2 with battery (0x01), illuminance (0x05), voltage (0x0c), temperature (0x02), humidity (0x03)
    bthome = DiscoveredDevice(
        mac="AA:BB:CC:00:00:02",
        name="ShellyBLU",
        rssi=-62,
        service_uuids=[],
        manufacturer_ids=[],
        service_data={"0000fcd2-0000-1000-8000-00805f9b34fb": "400155051122330cb80b022e09039c13"},
    )
    assert decode_passive_readings(bthome) == {
        "battery_pct": 85,
        "illuminance_lux": 33510.6,
        "voltage_v": 3.0,
        "temperature_c": 23.5,
        "humidity_pct": 50.2,
    }

    # RuuviTag RAWv2 format 5: 24.30 C, 53.49%, 1000.44 hPa, ~2977 mV
    ruuvi = DiscoveredDevice(
        mac="AA:BB:CC:00:00:03",
        name="Ruuvi",
        rssi=-68,
        service_uuids=[],
        manufacturer_ids=[1177],
        manufacturer_data={1177: "0512fc5394c37c0004fffc040cac364200cdcbb8334c884f"},
    )
    ruuvi_res = decode_passive_readings(ruuvi)
    assert ruuvi_res["temperature_c"] == 24.3
    assert ruuvi_res["humidity_pct"] == 53.5
    assert ruuvi_res["pressure_hpa"] == 1000.4
    assert ruuvi_res["battery_mv"] == 2977


def test_qr_code_and_ha_mqtt_discovery_payloads() -> None:
    url = build_onboarding_url("http://192.168.1.50:8000", api_key="secret-token")
    assert url == "http://192.168.1.50:8000/#token=secret-token"
    qr_text = render_terminal_qr(url)
    assert len(qr_text.splitlines()) >= 10

    drivers = load_driver_registry(
        yaml_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
    )
    soma_msgs = build_ha_discovery_messages(
        "dieengs",
        "homeassistant",
        "bedroom_shades",
        DeviceEntry(mac="AA:BB:CC:DD:EE:01", driver="soma_shades", description="Bedroom Shades"),
        drivers.get("soma_shades").metadata(),
    )
    assert len(soma_msgs) == 1
    assert soma_msgs[0][0] == "homeassistant/cover/dieengs_bedroom_shades/config"
    assert soma_msgs[0][1]["payload_stop"] == "stop"

    led_msgs = build_ha_discovery_messages(
        "dieengs",
        "homeassistant",
        "desk_led",
        DeviceEntry(mac="AA:BB:CC:DD:EE:02", driver="elk_bledom_led"),
        drivers.get("elk_bledom_led").metadata(),
    )
    assert led_msgs[0][0] == "homeassistant/light/dieengs_desk_led/config"
    assert led_msgs[0][1]["rgb_command_topic"] == "dieengs/desk_led/set"


def test_pwa_webhooks_battery_notify_scenes_and_schedules(tmp_path: Path) -> None:
    devices_file = tmp_path / "devices.yaml"
    devices_file.write_text(
        """
devices:
  front_door:
    mac: "AA:BB:CC:DD:EE:FF"
    driver: switchbot_bot
""",
        encoding="utf-8",
    )
    app = create_app(
        Settings(
            api_key="master-secret",
            devices_file=devices_file,
            yaml_drivers_dir=REPO_ROOT / "drivers" / "yaml",
            plugins_dir=REPO_ROOT / "drivers" / "plugins",
            ble_retries=0,
            ble_retry_backoff=0.0,
        )
    )
    writes: list[bytes] = []

    def client_factory(mac: str, **kwargs: object) -> MagicMock:
        client = MagicMock()
        client.is_connected = True
        client.connect = AsyncMock()
        client.disconnect = AsyncMock()
        client.read_gatt_char = AsyncMock(return_value=bytearray([87]))

        async def write(uuid: str, payload: bytes, response: bool = False) -> None:
            writes.append(payload)

        async def start_notify(uuid: str, cb: object) -> None:
            if callable(cb):
                cb(uuid, bytearray.fromhex("cafe01"))

        client.write_gatt_char = AsyncMock(side_effect=write)
        client.start_notify = AsyncMock(side_effect=start_notify)
        client.stop_notify = AsyncMock()
        return client

    auth = {"Authorization": "Bearer master-secret"}
    with patch("bleak.BleakClient", MagicMock(side_effect=client_factory)):
        with TestClient(app) as client:
            # PWA manifest and SVG icon stay open without Bearer auth
            assert client.get("/manifest.webmanifest").status_code == 200
            assert client.get("/icon.svg").status_code == 200

            # GATT battery read
            batt = client.get("/devices/front_door/battery", headers=auth)
            assert batt.status_code == 200
            assert batt.json()["battery_pct"] == 87

            # Live GATT notification capture
            listen = client.post(
                "/explore/AA:BB:CC:DD:EE:FF/listen",
                headers=auth,
                json={"characteristic_uuid": "fff1", "duration": 0.2},
            )
            assert listen.status_code == 200
            assert listen.json()["packets"][0]["payload_hex"] == "cafe01"

            # Create a scoped 1-URL webhook and trigger it WITHOUT master Bearer token
            wh = client.post(
                "/webhooks",
                headers=auth,
                json={"device": "front_door", "command": "press"},
            )
            assert wh.status_code == 200
            hook_path = wh.json()["path"]
            hook_trig = client.post(hook_path)
            assert hook_trig.status_code == 200
            assert hook_trig.json()["payloads_hex"] == ["570100"]

            # Create and run a scene
            sc = client.post(
                "/scenes",
                headers=auth,
                json={
                    "name": "arrive_home",
                    "label": "Arrive Home",
                    "steps": [{"device": "front_door", "command": "press"}],
                },
            )
            assert sc.status_code == 200
            run_res = client.post("/scenes/arrive_home/run", headers=auth)
            assert run_res.status_code == 200
            assert len(run_res.json()["steps"]) == 1

            # Create schedule and toggle pause/resume via PATCH
            sh = client.post(
                "/schedules",
                headers=auth,
                json={
                    "id": "weekday_morning",
                    "label": "Weekday Morning",
                    "time": "07:30",
                    "days": ["mon", "tue"],
                    "target_type": "scene",
                    "target": "arrive_home",
                },
            )
            assert sh.status_code == 200
            paused = client.patch(
                "/schedules/weekday_morning",
                headers=auth,
                json={"enabled": False},
            )
            assert paused.status_code == 200
            assert paused.json()["schedule"]["enabled"] is False

            # Deleting device cascades cleanly to dependent webhooks, scenes, and schedules
            assert client.delete("/devices/front_door", headers=auth).status_code == 200
            assert client.get("/webhooks", headers=auth).json()["webhooks"] == {}
            assert client.get("/scenes", headers=auth).json()["scenes"] == {}
            assert client.get("/schedules", headers=auth).json()["schedules"] == {}

    assert writes == [bytes.fromhex("570100"), bytes.fromhex("570100")]


@pytest.mark.asyncio
async def test_schedule_runner_fires_once_per_matching_minute(tmp_path: Path) -> None:
    drivers = load_driver_registry(
        yaml_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
    )
    reg = DeviceRegistry(driver_registry=drivers, devices_file=tmp_path / "devices.yaml")
    reg.save_device("bot", DeviceEntry(mac="AA:BB:CC:DD:EE:FF", driver="switchbot_bot"))
    reg.save_schedule(
        "morning",
        ScheduleEntry(time="07:00", days=["mon"], target_type="device", target="bot", command="press"),
    )

    writes: list[bytes] = []

    def client_factory(mac: str, **kwargs: object) -> MagicMock:
        c = MagicMock()
        c.connect = AsyncMock()
        c.disconnect = AsyncMock()
        c.write_gatt_char = AsyncMock(side_effect=lambda u, p, response=False: writes.append(p))
        return c

    with patch("bleak.BleakClient", MagicMock(side_effect=client_factory)):
        ble = BLEManager(retries=0)
        await ble.start()
        try:
            runner = ScheduleRunner(ble, reg)
            monday_7am = datetime(2026, 11, 30, 7, 0)  # Monday
            assert await runner.tick(monday_7am) == ["morning"]
            # Second tick in the same minute must not double-fire
            assert await runner.tick(monday_7am) == []
        finally:
            await ble.stop()

    assert writes == [bytes.fromhex("570100")]


def test_cli_qr_and_lxc_dbus_user_policy_order(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DIEENGS_API_KEY", "test-qr-token")
    assert cli.main(["qr", "--url", "http://192.168.1.25:8000", "--include-token"]) == 0
    out = capsys.readouterr().out
    assert "http://192.168.1.25:8000" in out

    script = (REPO_ROOT / "lxc" / "pve-create-lxc.sh").read_text(encoding="utf-8")
    install_pos = script.index("lxc/install.sh")
    policy_pos = script.index("/etc/dbus-1/system.d/dieengs-lxc-${CTID}.conf")
    assert policy_pos > install_pos
    assert 'useradd --system --uid "$HOST_LXC_UID"' in script
    assert '<policy user="${HOST_DBUS_USER}">' in script
    assert 'Authorization: Bearer ${EFFECTIVE_API_KEY}' in script
