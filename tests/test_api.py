from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bleak.exc import BleakDeviceNotFoundError
from fastapi.testclient import TestClient

from app import create_app
from config import Settings

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_settings(tmp_path: Path, *, api_key: str | None = None) -> Settings:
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
    return Settings(
        api_key=api_key,
        devices_file=devices_file,
        yaml_drivers_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
        ble_retries=0,
        ble_retry_backoff=0.0,
    )


def _mock_ble_success() -> tuple[MagicMock, list[tuple[str, str, bytes, bool]]]:
    writes: list[tuple[str, str, bytes, bool]] = []

    def factory(mac: str, **kwargs: object) -> MagicMock:
        client = MagicMock()
        client.is_connected = True

        async def write(uuid: str, payload: bytes, response: bool = False) -> None:
            writes.append((mac, uuid, payload, response))

        client.connect = AsyncMock()
        client.write_gatt_char = AsyncMock(side_effect=write)
        client.disconnect = AsyncMock()
        return client

    return MagicMock(side_effect=factory), writes


def test_api_health_drivers_and_bearer_auth(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, api_key="super-secret-token")
    app = create_app(settings)

    with TestClient(app) as client:
        # /health stays open for container healthchecks
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["drivers_loaded"] >= 4
        assert health.json()["devices_loaded"] == 2

        # Protected endpoints reject missing/bad bearer tokens
        assert client.get("/drivers").status_code == 401
        assert (
            client.get("/drivers", headers={"Authorization": "Bearer wrong"}).status_code == 401
        )

        ok = client.get(
            "/drivers",
            headers={"Authorization": "Bearer super-secret-token"},
        )
        assert ok.status_code == 200
        driver_ids = {d["id"] for d in ok.json()["drivers"]}
        assert {"switchbot_bot", "switchbot_curtain", "elk_bledom_led", "govee_led_stub"} <= driver_ids


def test_api_raw_and_device_triggers(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)
    mock_client_cls, writes = _mock_ble_success()

    with patch("bleak.BleakClient", mock_client_cls):
        with TestClient(app) as client:
            # Tier 1 raw write
            raw_resp = client.post(
                "/raw",
                json={
                    "mac": "aa-bb-cc-dd-ee-01",
                    "characteristic_uuid": "cba20002-224d-11e6-9fb8-0002a5d5c51b",
                    "payload_hex": "570100",
                    "response": True,
                },
            )
            assert raw_resp.status_code == 200
            assert raw_resp.json()["mac"] == "AA:BB:CC:DD:EE:01"
            assert raw_resp.json()["payloads_hex"] == ["570100"]

            # Tier 2 registered SwitchBot press (no body)
            press_resp = client.post("/devices/front_door_buzzer/press")
            assert press_resp.status_code == 200
            assert press_resp.json()["device"] == "front_door_buzzer"
            assert press_resp.json()["driver"] == "switchbot_bot"
            assert press_resp.json()["payloads_hex"] == ["570100"]

            # Tier 2 templated parameter (flat JSON and nested params)
            led_resp = client.post(
                "/devices/desk_led_strip/brightness",
                json={"brightness": 80},
            )
            assert led_resp.status_code == 200
            assert led_resp.json()["payloads_hex"] == ["7e00015000000000ef"]

            led_nested = client.post(
                "/devices/desk_led_strip/brightness",
                json={"params": {"brightness": 10}},
            )
            assert led_nested.status_code == 200
            assert led_nested.json()["payloads_hex"] == ["7e00010a00000000ef"]

            # Error mappings
            assert client.post("/devices/missing/press").status_code == 404
            assert client.post("/devices/front_door_buzzer/fly").status_code == 404
            assert (
                client.post("/devices/desk_led_strip/brightness", json={"brightness": 999}).status_code
                == 422
            )

    assert writes[0] == (
        "AA:BB:CC:DD:EE:01",
        "cba20002-224d-11e6-9fb8-0002a5d5c51b",
        bytes.fromhex("570100"),
        True,
    )
    assert writes[1] == (
        "AA:BB:CC:DD:EE:FF",
        "cba20002-224d-11e6-9fb8-0002a5d5c51b",
        bytes.fromhex("570100"),
        False,
    )


def test_api_timeout_returns_504_and_scan_returns_devices(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    def failing_factory(mac: str, **kwargs: object) -> MagicMock:
        client = MagicMock()
        client.is_connected = False
        client.connect = AsyncMock(side_effect=BleakDeviceNotFoundError(mac, "out of range"))
        client.disconnect = AsyncMock()
        return client

    def scanner_factory(*, detection_callback: object, adapter: str | None = None) -> MagicMock:
        scanner = MagicMock()

        async def start() -> None:
            if callable(detection_callback):
                detection_callback(
                    SimpleNamespace(address="AA:BB:CC:DD:EE:FF", name="WoHand", rssi=-48),
                    SimpleNamespace(local_name="WoHand", rssi=-48, service_uuids=[], manufacturer_data={}),
                )

        scanner.start = AsyncMock(side_effect=start)
        scanner.stop = AsyncMock()
        return scanner

    with (
        patch("bleak.BleakClient", MagicMock(side_effect=failing_factory)),
        patch("bleak.BleakScanner", MagicMock(side_effect=scanner_factory)),
    ):
        with TestClient(app) as client:
            timeout_resp = client.post("/devices/front_door_buzzer/press")
            assert timeout_resp.status_code == 504

            scan_resp = client.get("/scan?timeout=0.2")
            assert scan_resp.status_code == 200
            body = scan_resp.json()
            assert body["count"] == 1
            assert body["devices"][0]["mac"] == "AA:BB:CC:DD:EE:FF"
