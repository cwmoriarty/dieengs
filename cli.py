from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from config import Settings
from core.ble_manager import BLEManager
from core.dispatcher import CommandDispatcher
from core.registry import DeviceRegistry
from drivers.loader import load_driver_registry
from drivers.schema import export_json_schema


def _parse_kv_params(items: list[str]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for raw in items:
        if "=" not in raw:
            raise ValueError(f"Invalid --param '{raw}'. Expected key=value.")
        key, val = raw.split("=", 1)
        try:
            params[key] = json.loads(val)
        except json.JSONDecodeError:
            params[key] = val
    return params


async def _run_scan(timeout: float, adapter: str | None) -> int:
    ble = BLEManager(adapter=adapter, scan_timeout=timeout)
    await ble.start()
    try:
        res = await ble.scan(timeout=timeout, adapter=adapter)
    finally:
        await ble.stop()

    output = {
        "count": len(res.devices),
        "duration_ms": res.duration_ms,
        "devices": [
            {
                "mac": d.mac,
                "name": d.name,
                "rssi": d.rssi,
                "service_uuids": d.service_uuids,
            }
            for d in res.devices
        ],
    }
    print(json.dumps(output, indent=2))
    return 0


async def _run_raw(
    settings: Settings,
    mac: str,
    uuid: str,
    hex_payload: str,
    response: bool,
) -> int:
    ble = BLEManager(
        adapter=settings.ble_adapter,
        connect_timeout=settings.ble_connect_timeout,
        write_timeout=settings.ble_write_timeout,
        retries=settings.ble_retries,
        retry_backoff=settings.ble_retry_backoff,
    )
    drivers = load_driver_registry(
        yaml_dir=settings.yaml_drivers_dir,
        plugins_dir=settings.plugins_dir,
        extra_dir=settings.extra_drivers_dir,
    )
    devices = DeviceRegistry.load(settings.devices_file, drivers)
    dispatcher = CommandDispatcher(
        ble_manager=ble,
        driver_registry=drivers,
        device_registry=devices,
    )
    await ble.start()
    try:
        res = await dispatcher.execute_raw(
            mac=mac,
            characteristic_uuid=uuid,
            payload_hex=hex_payload,
            response=response,
        )
    finally:
        await ble.stop()

    print(
        json.dumps(
            {
                "status": "ok",
                "mac": res.mac,
                "payloads_hex": res.payloads_hex,
                "attempts": res.attempts,
                "duration_ms": res.duration_ms,
            },
            indent=2,
        )
    )
    return 0


async def _run_trigger(
    settings: Settings,
    device: str,
    command: str,
    params: dict[str, Any],
) -> int:
    ble = BLEManager(
        adapter=settings.ble_adapter,
        connect_timeout=settings.ble_connect_timeout,
        write_timeout=settings.ble_write_timeout,
        retries=settings.ble_retries,
        retry_backoff=settings.ble_retry_backoff,
    )
    drivers = load_driver_registry(
        yaml_dir=settings.yaml_drivers_dir,
        plugins_dir=settings.plugins_dir,
        extra_dir=settings.extra_drivers_dir,
    )
    devices = DeviceRegistry.load(settings.devices_file, drivers)
    dispatcher = CommandDispatcher(
        ble_manager=ble,
        driver_registry=drivers,
        device_registry=devices,
    )
    await ble.start()
    try:
        resolved, res = await dispatcher.execute_device_command(device, command, params or None)
    finally:
        await ble.stop()

    print(
        json.dumps(
            {
                "status": "ok",
                "device": resolved.name,
                "driver": resolved.entry.driver,
                "command": command,
                "mac": res.mac,
                "payloads_hex": res.payloads_hex,
                "attempts": res.attempts,
                "duration_ms": res.duration_ms,
            },
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dieengs", description="DieEngs BLE bridge CLI")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    scan_p = sub.add_parser("scan", help="Scan for nearby BLE devices")
    scan_p.add_argument("--timeout", type=float, default=5.0)
    scan_p.add_argument("--adapter", type=str, default=None)

    val_p = sub.add_parser("validate-drivers", help="Validate all YAML profiles and plugins")
    val_p.add_argument("--export-schema", type=Path, default=None)

    raw_p = sub.add_parser("raw", help="Send a Tier 1 raw GATT command")
    raw_p.add_argument("--mac", required=True)
    raw_p.add_argument("--uuid", required=True)
    raw_p.add_argument("--hex", required=True)
    raw_p.add_argument("--response", action="store_true")

    trig_p = sub.add_parser("trigger", help="Trigger a registered device command")
    trig_p.add_argument("device")
    trig_p.add_argument("command")
    trig_p.add_argument("--param", action="append", default=[], help="key=value parameter")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = Settings.from_env()

    if args.subcommand == "validate-drivers":
        registry = load_driver_registry(
            yaml_dir=settings.yaml_drivers_dir,
            plugins_dir=settings.plugins_dir,
            extra_dir=settings.extra_drivers_dir,
        )
        if args.export_schema is not None:
            export_json_schema(args.export_schema)
        print(f"Validated {len(registry)} driver(s) successfully:")
        for meta in registry.list_metadata():
            cmds = ", ".join(meta.commands.keys())
            print(f"  - [{meta.tier}] {meta.id}: {meta.name} (commands: {cmds})")
        return 0

    if args.subcommand == "scan":
        return asyncio.run(_run_scan(args.timeout, args.adapter or settings.ble_adapter))

    if args.subcommand == "raw":
        return asyncio.run(_run_raw(settings, args.mac, args.uuid, args.hex, args.response))

    if args.subcommand == "trigger":
        params = _parse_kv_params(args.param)
        return asyncio.run(_run_trigger(settings, args.device, args.command, params))

    return 1


if __name__ == "__main__":
    sys.exit(main())
