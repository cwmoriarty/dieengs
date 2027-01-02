from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from config import Settings
from core.ble_manager import BLEError, BLEManager, inspect_ble_environment, validate_ble_adapter
from core.fingerprints import fingerprint_device, sort_scanned_devices
from core.homekit_ble import HomeKitBLEBridge, HomeKitPairingStore, set_homekit_bridge
from core.mdns import detect_local_ip
from core.qr import build_onboarding_url, render_terminal_qr
from core.registry import (
    DeviceEntry,
    DeviceRegistry,
    RawWriteRequest,
    UnknownDeviceError,
    execute_raw_write,
)
from core.sensors import decode_passive_readings_with_protocol
from drivers.base import BaseDriver, DriverError
from drivers.loader import load_driver_registry
from drivers.schema import export_json_schema


def _parse_kv_params(
    items: list[str],
    *,
    driver: BaseDriver | None = None,
    command: str | None = None,
) -> dict[str, Any]:
    param_types: dict[str, str] = {}
    if driver is not None and command is not None:
        cmd_meta = driver.metadata().commands.get(command)
        if cmd_meta is not None:
            param_types = {k: v.type for k, v in cmd_meta.params.items()}

    params: dict[str, Any] = {}
    for raw in items:
        if "=" not in raw:
            raise ValueError(f"Invalid --param '{raw}'. Expected key=value.")
        key, val = raw.split("=", 1)
        expected_type = param_types.get(key)
        if expected_type in {"hex", "enum"}:
            params[key] = val
            continue
        try:
            params[key] = json.loads(val)
        except json.JSONDecodeError:
            params[key] = val
    return params


async def _run_ble_action(settings: Settings, args: argparse.Namespace) -> dict[str, Any]:
    effective_adapter = validate_ble_adapter(getattr(args, "adapter", None) or settings.ble_adapter)
    ble = BLEManager(
        adapter=effective_adapter,
        backend=settings.ble_backend,
        connect_timeout=settings.ble_connect_timeout,
        write_timeout=settings.ble_write_timeout,
        scan_timeout=getattr(args, "timeout", settings.ble_scan_timeout),
        retries=settings.ble_retries,
        retry_backoff=settings.ble_retry_backoff,
    )
    await ble.start()
    try:
        if args.subcommand == "raw":
            req = RawWriteRequest(
                mac=args.mac,
                characteristic_uuid=args.uuid,
                payload_hex=args.hex,
                response=args.response,
                adapter=ble.adapter,
            )
            raw_res = await execute_raw_write(ble, req)
            return {
                "status": "ok",
                "mac": raw_res.mac,
                "payloads_hex": raw_res.payloads_hex,
                "attempts": raw_res.attempts,
                "duration_ms": raw_res.duration_ms,
            }

        drivers = load_driver_registry(
            yaml_dir=settings.yaml_drivers_dir,
            plugins_dir=settings.plugins_dir,
            extra_dir=settings.resolved_extra_drivers_dir,
        )
        hk_bridge = HomeKitBLEBridge(HomeKitPairingStore(settings.resolved_homekit_pairings_file))
        set_homekit_bridge(hk_bridge)

        if args.subcommand == "homekit-pair":
            pairing = await hk_bridge.pair_accessory(
                ble,
                args.mac,
                args.code,
                timeout=args.timeout,
            )
            saved_name: str | None = None
            if args.name:
                devices = DeviceRegistry.load(settings.devices_file, drivers)
                entry = DeviceEntry(
                    mac=pairing["mac"],
                    driver=args.driver,
                    description=args.description or pairing.get("name") or "",
                )
                resolved = devices.save_device(args.name, entry, overwrite=True)
                saved_name = resolved.name
            return {
                "status": "ok",
                "pairing": pairing,
                "saved_device": saved_name,
            }

        if args.subcommand == "scan":
            res = await ble.scan(timeout=args.timeout, adapter=ble.adapter)
            existing_map: dict[str, str] = {}
            if settings.devices_file.is_file():
                try:
                    existing_map = DeviceRegistry.load(settings.devices_file, drivers).mac_to_name_map()
                except DriverError:
                    existing_map = {}
            used_names = set(existing_map.values())
            enriched = []
            for d in res.devices:
                readings, sensor_protocol = decode_passive_readings_with_protocol(d)
                enriched.append(
                    {
                        "mac": d.mac,
                        "name": d.name,
                        "rssi": d.rssi,
                        "service_uuids": d.service_uuids,
                        "readings": readings,
                        "sensor_protocol": sensor_protocol,
                        "fingerprint": fingerprint_device(
                            d,
                            drivers,
                            existing_map,
                            used_names=used_names,
                            readings=readings,
                            sensor_protocol=sensor_protocol,
                        ),
                    }
                )
            return {
                "count": len(enriched),
                "duration_ms": res.duration_ms,
                "devices": sort_scanned_devices(enriched),
            }

        devices = DeviceRegistry.load(settings.devices_file, drivers)
        resolved_target = devices.get(args.device)
        params = _parse_kv_params(args.param, driver=resolved_target.driver, command=args.command)
        resolved, trig_res = await devices.trigger(ble, args.device, args.command, params or None)
        return {
            "status": "ok",
            "device": resolved.name,
            "driver": resolved.entry.driver,
            "command": args.command,
            "mac": trig_res.mac,
            "payloads_hex": trig_res.payloads_hex,
            "attempts": trig_res.attempts,
            "duration_ms": trig_res.duration_ms,
        }
    finally:
        await ble.stop()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dieengs", description="DieEngs BLE bridge CLI")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    scan_p = sub.add_parser("scan", help="Scan and fingerprint nearby BLE devices")
    scan_p.add_argument("--timeout", type=float, default=5.0)
    scan_p.add_argument("--adapter", type=str, default=None)

    val_p = sub.add_parser("validate-drivers", help="Check all YAML profiles and Python plugins")
    val_p.add_argument("--export-schema", type=Path, default=None)

    sub.add_parser("doctor", help="Check BLE/D-Bus environment, LXC mapping, and config")

    qr_p = sub.add_parser("qr", help="Print a terminal QR code to open the dashboard on your phone")
    qr_p.add_argument("--url", type=str, default=None, help="Explicit base URL (default: auto LAN IP)")
    qr_p.add_argument(
        "--include-token",
        action="store_true",
        help="Embed DIEENGS_API_KEY in the URL fragment so scanning unlocks the browser tab",
    )

    raw_p = sub.add_parser("raw", help="Send a Tier 1 raw GATT write")
    raw_p.add_argument("--mac", required=True)
    raw_p.add_argument("--uuid", required=True)
    raw_p.add_argument("--hex", required=True)
    raw_p.add_argument("--response", action="store_true")
    raw_p.add_argument("--adapter", type=str, default=None)

    trig_p = sub.add_parser("trigger", help="Run a command on a device from devices.yaml")
    trig_p.add_argument("device")
    trig_p.add_argument("command")
    trig_p.add_argument("--param", action="append", default=[], help="key=value parameter")
    trig_p.add_argument("--adapter", type=str, default=None)

    hk_p = sub.add_parser(
        "homekit-pair",
        help="Pair a HomeKit BLE accessory (lock, light, plug, blind, thermostat, sensor) using its 8-digit code",
    )
    hk_p.add_argument("--mac", required=True, help="Accessory BLE MAC address or UUID")
    hk_p.add_argument("--code", required=True, help="8-digit HomeKit setup code (XXX-XX-XXX)")
    hk_p.add_argument("--name", type=str, default=None, help="Optional device slug to save")
    hk_p.add_argument(
        "--driver",
        choices=("homekit_ble_lock", "homekit_ble_accessory"),
        default="homekit_ble_lock",
        help="Driver to save the paired accessory under (default: homekit_ble_lock)",
    )
    hk_p.add_argument("--description", type=str, default="", help="Optional room or accessory label")
    hk_p.add_argument("--timeout", type=float, default=15.0)
    hk_p.add_argument("--adapter", type=str, default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        settings = Settings.from_env()
        if args.subcommand == "validate-drivers":
            registry = load_driver_registry(
                yaml_dir=settings.yaml_drivers_dir,
                plugins_dir=settings.plugins_dir,
                extra_dir=settings.resolved_extra_drivers_dir,
            )
            if args.export_schema is not None:
                export_json_schema(args.export_schema)
            print(f"Validated {len(registry)} driver(s):")
            for meta in registry.list_metadata():
                cmds = ", ".join(meta.commands.keys())
                print(f"  - [{meta.tier}] {meta.id}: {meta.name} ({cmds})")
            return 0

        if args.subcommand == "qr":
            base_url = args.url or f"http://{detect_local_ip()}:{settings.port}"
            token = settings.api_key if args.include_token else None
            full_url = build_onboarding_url(base_url, api_key=token)
            print(render_terminal_qr(full_url))
            print(f"Dashboard URL: {base_url}")
            return 0

        if args.subcommand == "doctor":
            env_info = inspect_ble_environment()
            registry = load_driver_registry(
                yaml_dir=settings.yaml_drivers_dir,
                plugins_dir=settings.plugins_dir,
                extra_dir=settings.resolved_extra_drivers_dir,
            )
            devices = DeviceRegistry.load(settings.devices_file, registry)
            ready = bool(env_info["dbus_ready"] and env_info.get("adapter_present", True))
            report = {
                "status": "ok" if ready else "error",
                "environment": env_info,
                "drivers_loaded": len(registry),
                "devices_loaded": len(devices),
                "devices_file": str(settings.devices_file),
                "custom_drivers_dir": str(settings.resolved_extra_drivers_dir),
            }
            print(json.dumps(report, indent=2))
            return 0 if ready else 1

        result = asyncio.run(_run_ble_action(settings, args))
        print(json.dumps(result, indent=2))
        return 0
    except (BLEError, DriverError, UnknownDeviceError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
