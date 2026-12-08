from __future__ import annotations

import importlib.util
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import create_app
from config import Settings
from core.ble_manager import DiscoveredDevice
from core.fingerprints import fingerprint_device
from drivers.loader import load_driver_registry

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_client(tmp_path: Path, *, api_key: str | None = None) -> TestClient:
    devices_file = tmp_path / "devices.yaml"
    devices_file.write_text("devices: {}\n", encoding="utf-8")
    extra_dir = tmp_path / "custom_drivers"
    extra_dir.mkdir(exist_ok=True)
    settings = Settings(
        api_key=api_key,
        devices_file=devices_file,
        yaml_drivers_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
        extra_drivers_dir=extra_dir,
        mdns_enabled=False,
    )
    return TestClient(create_app(settings=settings))


def test_new_switchbot_strip_humidifier_and_ceiling_drivers() -> None:
    registry = load_driver_registry(
        yaml_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
    )

    strip = registry.get("switchbot_strip_light")
    assert strip.build_steps("on")[0].payload_hex == "570f490101"
    assert strip.build_steps("off")[0].payload_hex == "570f490102"
    assert strip.build_steps("brightness", {"brightness": 50})[0].payload_hex == "570f49011432"
    assert strip.build_steps("color", {"r": 255, "g": 0, "b": 128})[0].payload_hex == "570f49011264ff0080"

    humi = registry.get("switchbot_humidifier")
    assert humi.build_steps("on")[0].payload_hex == "570f4381010180ffffffff"
    assert humi.build_steps("off")[0].payload_hex == "570f4381010080ffffffff"
    assert humi.build_steps("level", {"level": 50})[0].payload_hex == "570f4381010132ffffffff"

    ceil = registry.get("switchbot_ceiling_light")
    assert ceil.build_steps("on")[0].payload_hex == "570f540101ff01ffff"
    assert ceil.build_steps("off")[0].payload_hex == "570f540102ff01ffff"
    assert ceil.build_steps("brightness", {"brightness": 80})[0].payload_hex == "570f540101ff01500fa0"
    assert ceil.build_steps("color_temp", {"kelvin": 4000})[0].payload_hex == "570f540101ff01640fa0"

    for name, fd3d_hex, expected_drv in (
        ("WoStrip", "f20064", "switchbot_strip_light"),
        ("WoHumi", "e50064", "switchbot_humidifier"),
        ("WoCeiling", "f10064", "switchbot_ceiling_light"),
    ):
        dev = DiscoveredDevice(
            mac="AA:BB:CC:DD:EE:77",
            name=name,
            rssi=-55,
            service_uuids=[],
            manufacturer_ids=[2409],
            service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": fd3d_hex},
        )
        fp = fingerprint_device(dev, registry)
        assert fp["support"] == "ready"
        assert fp["suggested_driver"] == expected_drv


def test_backup_export_import_roundtrip_and_rollback(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    dst_dir.mkdir()
    headers = {"Authorization": "Bearer super-secret-api-key"}

    with _make_client(src_dir, api_key="super-secret-api-key") as src:
        # 1. Create a custom YAML driver, device, webhook, scene, and schedule
        assert (
            src.post(
                "/drivers/yaml",
                headers=headers,
                json={
                    "id": "custom_relay_v1",
                    "name": "Custom Relay",
                    "characteristic_uuid": "fff3",
                    "commands": {"pulse": {"payload_hex": "aa01"}},
                },
            ).status_code
            == 200
        )
        assert (
            src.post(
                "/devices",
                headers=headers,
                json={
                    "name": "garage_relay",
                    "mac": "AA:BB:CC:DD:EE:21",
                    "driver": "custom_relay_v1",
                    "description": "Garage Relay",
                },
            ).status_code
            == 200
        )
        wh = src.post(
            "/webhooks",
            headers=headers,
            json={"device": "garage_relay", "command": "pulse", "label": "Pulse garage"},
        )
        assert wh.status_code == 200
        assert (
            src.post(
                "/scenes",
                headers=headers,
                json={
                    "name": "open_garage",
                    "label": "Open Garage",
                    "steps": [{"device": "garage_relay", "command": "pulse"}],
                },
            ).status_code
            == 200
        )
        assert (
            src.post(
                "/schedules",
                headers=headers,
                json={
                    "id": "morning_garage",
                    "label": "Morning Garage",
                    "time": "08:00",
                    "days": ["mon", "wed"],
                    "target_type": "scene",
                    "target": "open_garage",
                },
            ).status_code
            == 200
        )

        exported = src.get("/backup/export", headers=headers)
        assert exported.status_code == 200
        bundle = exported.json()
        assert bundle["format"] == "dieengs-backup"
        assert "super-secret-api-key" not in str(bundle)
        assert len(bundle["custom_drivers"]) == 1
        assert "garage_relay" in bundle["devices"]

    with _make_client(dst_dir) as dst:
        # Seed an existing device to verify merge vs replace
        assert (
            dst.post(
                "/devices",
                json={
                    "name": "existing_bot",
                    "mac": "11:22:33:44:55:66",
                    "driver": "switchbot_bot",
                },
            ).status_code
            == 200
        )

        # Invalid import shadowing built-in plugin must fail 422 without modifying state
        bad_bundle = {
            "schema_version": 1,
            "replace": True,
            "custom_drivers": [
                {
                    "id": "homekit_ble_lock",
                    "name": "Bad Shadow",
                    "characteristic_uuid": "fff3",
                    "commands": {"lock": {"payload_hex": "01"}},
                }
            ],
            "devices": {},
        }
        assert dst.post("/backup/import", json=bad_bundle).status_code == 422
        assert "existing_bot" in dst.get("/devices").json()["devices"]

        # Merge import preserves existing_bot and adds garage_relay + custom driver + automations
        merge_res = dst.post("/backup/import", json={**bundle, "replace": False})
        assert merge_res.status_code == 200
        devs = dst.get("/devices").json()["devices"]
        assert "existing_bot" in devs and "garage_relay" in devs
        assert "open_garage" in dst.get("/scenes").json()["scenes"]
        assert "morning_garage" in dst.get("/schedules").json()["schedules"]

        # Replace import drops existing_bot cleanly
        replace_res = dst.post("/backup/import", json={**bundle, "replace": True})
        assert replace_res.status_code == 200
        devs_after = dst.get("/devices").json()["devices"]
        assert list(devs_after.keys()) == ["garage_relay"]


def test_opnsense_mvc_model_form_and_sync_config(tmp_path: Path) -> None:
    model_xml = REPO_ROOT / "opnsense/mvc/app/models/OPNsense/DieEngs/DieEngs.xml"
    form_xml = REPO_ROOT / "opnsense/mvc/app/controllers/OPNsense/DieEngs/forms/general.xml"
    model_root = ET.fromstring(model_xml.read_text(encoding="utf-8"))
    form_root = ET.fromstring(form_xml.read_text(encoding="utf-8"))

    model_fields = {child.tag for child in model_root.findall("./items/general/*")}
    form_fields = {
        field_id.split(".")[-1]
        for field_id in (el.text or "" for el in form_root.findall("./field/id"))
        if field_id
    }
    assert form_fields <= model_fields
    assert {"enabled", "host", "port", "ble_adapter", "mqtt_enabled", "mqtt_host"} <= form_fields

    assert "[reconfigure]" in (REPO_ROOT / "opnsense/actions_dieengs.conf").read_text(encoding="utf-8")
    assert (REPO_ROOT / "opnsense/mvc/app/models/OPNsense/DieEngs/DieEngs.php").is_file()
    assert (REPO_ROOT / "opnsense/mvc/app/controllers/OPNsense/DieEngs/Api/SettingsController.php").is_file()

    # Load opnsense/sync-config.py and test config.xml -> dieengs.env + rc.conf.d sync
    sync_path = REPO_ROOT / "opnsense/sync-config.py"
    spec = importlib.util.spec_from_file_location("opnsense_sync_config", sync_path)
    assert spec is not None and spec.loader is not None
    sync_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sync_mod)

    config_xml = tmp_path / "config.xml"
    config_xml.write_text(
        """<opnsense>
  <interfaces>
    <lan><ipaddr>192.168.10.1</ipaddr></lan>
  </interfaces>
  <OPNsense>
    <dieengs>
      <general>
        <enabled>1</enabled>
        <host></host>
        <port>8123</port>
        <ble_adapter>usb:0b05:190e</ble_adapter>
        <mqtt_enabled>1</mqtt_enabled>
        <mqtt_host>192.168.10.50</mqtt_host>
        <mqtt_port>8883</mqtt_port>
        <mqtt_username>ha</mqtt_username>
        <mqtt_password>secretpw</mqtt_password>
        <mqtt_tls>1</mqtt_tls>
        <mqtt_prefix>home/dieengs</mqtt_prefix>
        <log_level>DEBUG</log_level>
      </general>
    </dieengs>
  </OPNsense>
</opnsense>
""",
        encoding="utf-8",
    )
    env_file = tmp_path / "dieengs.env"
    env_file.write_text("DIEENGS_API_KEY=preserve-this-token\n", encoding="utf-8")
    rc_conf = tmp_path / "rc.conf.d" / "dieengs"
    data_dir = tmp_path / "data"

    result = sync_mod.sync_config(
        config_xml=config_xml,
        env_file=env_file,
        rc_conf=rc_conf,
        data_dir=data_dir,
        app_dir=Path("/usr/local/dieengs"),
        apply_service=False,
    )
    assert result["host"] == "192.168.10.1"
    assert result["port"] == "8123"
    assert result["ble_adapter"] == "usb:0b05:190e"
    assert result["mqtt_enabled"] is True

    env_text = env_file.read_text(encoding="utf-8")
    assert "DIEENGS_API_KEY=preserve-this-token" in env_text
    assert "DIEENGS_HOST=192.168.10.1" in env_text
    assert "DIEENGS_PORT=8123" in env_text
    assert "DIEENGS_BLE_ADAPTER=usb:0b05:190e" in env_text
    assert "DIEENGS_MQTT_ENABLED=true" in env_text
    assert "DIEENGS_MQTT_HOST=192.168.10.50" in env_text
    assert "DIEENGS_MQTT_TLS=true" in env_text
    assert 'dieengs_enable="YES"' in rc_conf.read_text(encoding="utf-8")

    # Reject malicious adapter string
    config_xml.write_text(
        config_xml.read_text(encoding="utf-8").replace("usb:0b05:190e", "tcp-client:127.0.0.1:80"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="ble_adapter"):
        sync_mod.sync_config(
            config_xml=config_xml,
            env_file=env_file,
            rc_conf=rc_conf,
            data_dir=data_dir,
            app_dir=Path("/usr/local/dieengs"),
            apply_service=False,
        )
