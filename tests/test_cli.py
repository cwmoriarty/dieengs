from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import cli

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_parse_kv_params_parses_json_and_strings() -> None:
    parsed = cli._parse_kv_params(["brightness=75", "mode=warm", "flag=true"])
    assert parsed == {"brightness": 75, "mode": "warm", "flag": True}

    with pytest.raises(ValueError):
        cli._parse_kv_params(["missing_equals"])


def test_cli_validate_drivers_and_schema_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    schema_out = tmp_path / "schema.json"
    monkeypatch.setenv("DIEENGS_YAML_DRIVERS_DIR", str(REPO_ROOT / "drivers" / "yaml"))
    monkeypatch.setenv("DIEENGS_PLUGINS_DIR", str(REPO_ROOT / "drivers" / "plugins"))

    rc = cli.main(["validate-drivers", "--export-schema", str(schema_out)])
    assert rc == 0
    exported = json.loads(schema_out.read_text(encoding="utf-8"))
    assert exported["title"] == "DieEngs Tier 2 YAML BLE Driver Profile"


def test_cli_raw_trigger_and_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    devices_file = tmp_path / "devices.yaml"
    devices_file.write_text(
        """
devices:
  front_door_buzzer:
    mac: "AA:BB:CC:DD:EE:FF"
    driver: switchbot_bot
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("DIEENGS_DEVICES_FILE", str(devices_file))
    monkeypatch.setenv("DIEENGS_YAML_DRIVERS_DIR", str(REPO_ROOT / "drivers" / "yaml"))
    monkeypatch.setenv("DIEENGS_PLUGINS_DIR", str(REPO_ROOT / "drivers" / "plugins"))

    writes: list[bytes] = []

    def client_factory(mac: str, **kwargs: object) -> MagicMock:
        client = MagicMock()
        client.is_connected = True

        async def write(uuid: str, payload: bytes, response: bool = False) -> None:
            writes.append(payload)

        client.connect = AsyncMock()
        client.write_gatt_char = AsyncMock(side_effect=write)
        client.disconnect = AsyncMock()
        return client

    def scanner_factory(*, detection_callback: object, adapter: str | None = None) -> MagicMock:
        scanner = MagicMock()

        async def start() -> None:
            if callable(detection_callback):
                detection_callback(
                    SimpleNamespace(address="AA:BB:CC:DD:EE:FF", name="WoHand", rssi=-50),
                    SimpleNamespace(local_name="WoHand", rssi=-50, service_uuids=[], manufacturer_data={}),
                )

        scanner.start = AsyncMock(side_effect=start)
        scanner.stop = AsyncMock()
        return scanner

    with (
        patch("bleak.BleakClient", MagicMock(side_effect=client_factory)),
        patch("bleak.BleakScanner", MagicMock(side_effect=scanner_factory)),
    ):
        assert cli.main(["scan", "--timeout", "0.2"]) == 0
        scan_out = json.loads(capsys.readouterr().out)
        assert scan_out["count"] == 1

        assert (
            cli.main(
                [
                    "raw",
                    "--mac",
                    "AA:BB:CC:DD:EE:FF",
                    "--uuid",
                    "fff3",
                    "--hex",
                    "570100",
                ]
            )
            == 0
        )
        raw_out = json.loads(capsys.readouterr().out)
        assert raw_out["payloads_hex"] == ["570100"]

        assert cli.main(["trigger", "front_door_buzzer", "press"]) == 0
        trig_out = json.loads(capsys.readouterr().out)
        assert trig_out["device"] == "front_door_buzzer"

        # Unknown device returns clean exit code 1 and message on stderr
        assert cli.main(["trigger", "missing_device", "press"]) == 1
        err_out = capsys.readouterr().err
        assert "missing_device" in err_out

    assert writes == [b"\x57\x01\x00", b"\x57\x01\x00"]
