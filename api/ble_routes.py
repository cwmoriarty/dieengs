from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from api.deps import (
    HTTP_422,
    CommandResponse,
    ListenNotifyRequest,
    ReadCharRequest,
    SaveDeviceRequest,
    TestDeviceRequest,
    map_execution_error,
    parse_optional_params,
    pick_default_test_command,
    publish_event,
    require_api_key,
    verify_same_origin,
)
from api.system_routes import enrich_scan_devices
from core.ble_manager import (
    BLEError,
    BleExecutionOptions,
    normalize_mac,
    parse_hex_payload,
    validate_ble_adapter,
)
from core.registry import DeviceEntry, RawWriteRequest, execute_raw_write
from core.sensors import decode_passive_readings
from drivers.base import UnknownDriverError
from drivers.loader import delete_custom_yaml_driver, save_custom_yaml_driver
from drivers.schema import YamlDriverProfile

router = APIRouter()


@router.get("/drivers", dependencies=[Depends(require_api_key)])
async def list_drivers(request: Request) -> dict[str, Any]:
    drivers = request.app.state.driver_registry.list_metadata()
    return {"drivers": [d.model_dump() for d in drivers]}


@router.post(
    "/drivers/yaml",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def create_custom_driver(
    profile: YamlDriverProfile,
    request: Request,
) -> dict[str, Any]:
    custom_dir: Path = request.app.state.custom_drivers_dir
    driver_registry = request.app.state.driver_registry
    if driver_registry.has(profile.id):
        existing = driver_registry.get(profile.id)
        if not existing.custom or existing.tier != "yaml":
            raise HTTPException(
                status_code=HTTP_422,
                detail=(
                    f"Driver id '{profile.id}' is already used by a built-in or Python plugin driver; "
                    f"choose a custom id such as '{profile.id}_custom'."
                ),
            )
    try:
        driver, yaml_text = save_custom_yaml_driver(custom_dir, profile)
        driver_registry.register(driver, allow_replace=True)
    except Exception as exc:
        raise map_execution_error(exc) from exc
    return {
        "status": "ok",
        "driver": driver.metadata().model_dump(),
        "yaml": yaml_text,
    }


@router.delete(
    "/drivers/yaml/{driver_id}",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def remove_custom_driver(driver_id: str, request: Request) -> dict[str, Any]:
    driver_registry = request.app.state.driver_registry
    device_registry = request.app.state.device_registry
    custom_dir: Path = request.app.state.custom_drivers_dir

    try:
        drv = driver_registry.get(driver_id)
    except UnknownDriverError as exc:
        raise map_execution_error(exc) from exc

    if not drv.custom or drv.tier != "yaml":
        raise HTTPException(
            status_code=HTTP_422,
            detail=f"Built-in or Python plugin driver '{driver_id}' cannot be deleted.",
        )
    in_use = device_registry.devices_using_driver(driver_id)
    if in_use:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Driver '{driver_id}' is still used by device(s): {', '.join(in_use)}.",
        )
    try:
        delete_custom_yaml_driver(custom_dir, driver_id)
        driver_registry.unregister(driver_id)
    except Exception as exc:
        raise map_execution_error(exc) from exc
    return {"status": "ok", "deleted": driver_id}


@router.get("/devices", dependencies=[Depends(require_api_key)])
async def list_devices(request: Request) -> dict[str, Any]:
    devices = request.app.state.device_registry.list_devices()
    return {"devices": {name: entry.model_dump() for name, entry in devices.items()}}


@router.post(
    "/devices",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def save_device(body: SaveDeviceRequest, request: Request) -> dict[str, Any]:
    entry = DeviceEntry(
        mac=body.mac,
        driver=body.driver,
        description=body.description,
        adapter=body.adapter,
        connect_timeout=body.connect_timeout,
        retries=body.retries,
        default_params=body.default_params,
    )
    try:
        resolved = request.app.state.device_registry.save_device(
            body.name,
            entry,
            overwrite=body.overwrite,
        )
    except Exception as exc:
        raise map_execution_error(exc) from exc

    mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
    if mqtt_bridge is not None:
        await mqtt_bridge.sync_device_discovery(
            resolved.name, resolved.entry, resolved.driver.metadata()
        )
    return {
        "status": "ok",
        "name": resolved.name,
        "device": resolved.entry.model_dump(),
        "driver": resolved.driver.metadata().model_dump(),
    }


@router.delete(
    "/devices/{device_name}",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def delete_device(device_name: str, request: Request) -> dict[str, Any]:
    try:
        resolved = request.app.state.device_registry.get(device_name)
        removed = request.app.state.device_registry.remove_device(device_name)
    except Exception as exc:
        raise map_execution_error(exc) from exc

    mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
    if mqtt_bridge is not None:
        await mqtt_bridge.clear_device_discovery(
            resolved.name, removed, resolved.driver.metadata()
        )
    return {"status": "ok", "deleted": device_name}


@router.get("/devices/{device_name}/battery", dependencies=[Depends(require_api_key)])
async def read_device_battery(device_name: str, request: Request) -> dict[str, Any]:
    try:
        resolved = request.app.state.device_registry.get(device_name)
        if resolved.entry.driver == "homekit_ble_lock":
            res = await request.app.state.homekit_ble.get_lock_status(
                request.app.state.ble_manager,
                resolved.entry.mac,
                timeout=resolved.entry.connect_timeout or 12.0,
            )
            return {"status": "ok", "device": resolved.name, **res}
        if resolved.entry.driver == "homekit_ble_accessory":
            res = await request.app.state.homekit_ble.get_accessory_status(
                request.app.state.ble_manager,
                resolved.entry.mac,
                timeout=resolved.entry.connect_timeout or 12.0,
            )
            return {"status": "ok", "device": resolved.name, **res}
        if resolved.entry.driver == "passive_ble_sensor":
            ble = request.app.state.ble_manager
            hit = ble.get_last_discovered(resolved.entry.mac) if hasattr(ble, "get_last_discovered") else None
            readings = decode_passive_readings(hit[0]) if hit is not None else {}
            return {
                "status": "ok",
                "device": resolved.name,
                "mac": resolved.entry.mac,
                "battery_pct": readings.get("battery_pct"),
                "readings": readings,
                "age_s": hit[1] if hit is not None else None,
            }
        options = BleExecutionOptions(
            adapter=resolved.entry.adapter,
            connect_timeout=resolved.entry.connect_timeout,
            retries=resolved.entry.retries,
        )
        res = await request.app.state.ble_manager.read_battery(
            resolved.entry.mac, options=options
        )
    except Exception as exc:
        raise map_execution_error(exc) from exc
    return {"status": "ok", "device": resolved.name, **res}


@router.get("/devices/{device_name}/status", dependencies=[Depends(require_api_key)])
async def read_device_status(device_name: str, request: Request) -> dict[str, Any]:
    try:
        resolved = request.app.state.device_registry.get(device_name)
        drv_id = resolved.entry.driver
        if drv_id == "homekit_ble_lock":
            res = await request.app.state.homekit_ble.get_lock_status(
                request.app.state.ble_manager,
                resolved.entry.mac,
                timeout=resolved.entry.connect_timeout or 12.0,
            )
            return {"status": "ok", "device": resolved.name, **res}
        if drv_id == "homekit_ble_accessory":
            res = await request.app.state.homekit_ble.get_accessory_status(
                request.app.state.ble_manager,
                resolved.entry.mac,
                timeout=resolved.entry.connect_timeout or 12.0,
            )
            mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
            if mqtt_bridge is not None and res.get("capabilities"):
                await mqtt_bridge.sync_device_discovery(
                    resolved.name, resolved.entry, resolved.driver.metadata()
                )
            return {"status": "ok", "device": resolved.name, **res}
        if drv_id == "passive_ble_sensor":
            ble = request.app.state.ble_manager
            hit = ble.get_last_discovered(resolved.entry.mac) if hasattr(ble, "get_last_discovered") else None
            if hit is None:
                await ble.scan(timeout=2.0, adapter=resolved.entry.adapter)
                hit = ble.get_last_discovered(resolved.entry.mac) if hasattr(ble, "get_last_discovered") else None
            readings = decode_passive_readings(hit[0]) if hit is not None else {}
            mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
            if mqtt_bridge is not None and readings:
                await mqtt_bridge.publish_sensor_readings(resolved.entry.mac, readings)
            return {
                "status": "ok",
                "device": resolved.name,
                "mac": resolved.entry.mac,
                "rssi": hit[0].rssi if hit is not None else None,
                "age_s": hit[1] if hit is not None else None,
                "readings": readings,
                "battery_pct": readings.get("battery_pct"),
            }
        if drv_id == "bluetooth_sig_gatt":
            options = BleExecutionOptions(
                adapter=resolved.entry.adapter,
                connect_timeout=resolved.entry.connect_timeout,
                retries=resolved.entry.retries,
            )
            res = await request.app.state.ble_manager.read_sig_status(
                resolved.entry.mac, options=options
            )
            return {"status": "ok", "device": resolved.name, **res}
        raise ValueError(
            f"Live status polling is supported for HomeKit BLE, passive sensors, and SIG GATT devices, not '{drv_id}'."
        )
    except Exception as exc:
        raise map_execution_error(exc) from exc


@router.get("/scan", dependencies=[Depends(require_api_key)])
async def scan_ble(
    request: Request,
    timeout: float = Query(default=5.0, ge=0.2, le=30.0),
    adapter: str | None = Query(default=None),
    cached: bool = Query(default=False),
) -> dict[str, Any]:
    ble_manager = request.app.state.ble_manager
    if cached and adapter is None and hasattr(ble_manager, "get_cached_scan"):
        hit = ble_manager.get_cached_scan()
        if hit is not None:
            scan_res, age_s = hit
            sorted_devices = enrich_scan_devices(request, scan_res.devices)
            return {
                "count": len(sorted_devices),
                "duration_ms": 0.0,
                "cached": True,
                "age_s": age_s,
                "devices": sorted_devices,
            }

    try:
        clean_adapter = validate_ble_adapter(adapter)
        eff_timeout = min(timeout, 0.45) if getattr(request.app.state.settings, "demo_mode", False) else timeout
        result = await ble_manager.scan(timeout=eff_timeout, adapter=clean_adapter)
    except (BLEError, ValueError) as exc:
        raise map_execution_error(exc) from exc

    sorted_devices = enrich_scan_devices(request, result.devices)
    mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
    if mqtt_bridge is not None:
        for item in sorted_devices:
            if item["readings"]:
                await mqtt_bridge.publish_sensor_readings(item["mac"], item["readings"])
    publish_event(
        request,
        "scan",
        {"count": len(sorted_devices), "duration_ms": result.duration_ms},
    )
    return {
        "count": len(sorted_devices),
        "duration_ms": result.duration_ms,
        "cached": False,
        "devices": sorted_devices,
    }


@router.get("/explore/{mac}", dependencies=[Depends(require_api_key)])
async def explore_device_gatt(mac: str, request: Request) -> dict[str, Any]:
    try:
        return await request.app.state.ble_manager.inspect_gatt(mac)
    except Exception as exc:
        raise map_execution_error(exc) from exc


@router.post(
    "/explore/{mac}/read",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def read_device_characteristic(
    mac: str,
    body: ReadCharRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return await request.app.state.ble_manager.read_characteristic(
            mac, body.characteristic_uuid
        )
    except Exception as exc:
        raise map_execution_error(exc) from exc


@router.post(
    "/explore/{mac}/listen",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def listen_device_notifications(
    mac: str,
    body: ListenNotifyRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        probe_bytes = parse_hex_payload(body.write_payload_hex) if body.write_payload_hex else None
        return await request.app.state.ble_manager.listen_notifications(
            mac,
            body.characteristic_uuid,
            duration=body.duration,
            write_uuid=body.write_uuid,
            write_payload=probe_bytes,
            response=body.response,
        )
    except Exception as exc:
        raise map_execution_error(exc) from exc


@router.post(
    "/test",
    response_model=CommandResponse,
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def test_unsaved_device(body: TestDeviceRequest, request: Request) -> CommandResponse:
    try:
        normalized_mac = normalize_mac(body.mac)
        clean_adapter = validate_ble_adapter(body.adapter)
        driver = request.app.state.driver_registry.get(body.driver)
        meta = driver.metadata()
        cmd = body.command or pick_default_test_command(meta.commands)
        result = await driver.execute(
            request.app.state.ble_manager,
            normalized_mac,
            cmd,
            body.params,
            options=BleExecutionOptions(adapter=clean_adapter),
        )
    except Exception as exc:
        raise map_execution_error(exc) from exc

    return CommandResponse(
        mac=result.mac,
        driver=body.driver,
        command=cmd,
        payloads_hex=result.payloads_hex,
        steps_executed=result.steps_executed,
        attempts=result.attempts,
        duration_ms=result.duration_ms,
        warm_hit=bool(getattr(result, "warm_hit", False)),
    )


@router.post(
    "/raw",
    response_model=CommandResponse,
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def raw_write(body: RawWriteRequest, request: Request) -> CommandResponse:
    try:
        result = await execute_raw_write(request.app.state.ble_manager, body)
    except Exception as exc:
        raise map_execution_error(exc) from exc

    return CommandResponse(
        mac=result.mac,
        characteristic_uuid=body.characteristic_uuid,
        payloads_hex=result.payloads_hex,
        steps_executed=result.steps_executed,
        attempts=result.attempts,
        duration_ms=result.duration_ms,
        warm_hit=bool(getattr(result, "warm_hit", False)),
    )


@router.post(
    "/devices/{device_name}/{command}",
    response_model=CommandResponse,
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def trigger_device(
    device_name: str,
    command: str,
    request: Request,
) -> CommandResponse:
    params = await parse_optional_params(request)
    try:
        resolved, result = await request.app.state.device_registry.trigger(
            request.app.state.ble_manager,
            device_name,
            command,
            params,
        )
    except Exception as exc:
        raise map_execution_error(exc) from exc

    warm_hit = bool(getattr(result, "warm_hit", False))
    publish_event(
        request,
        "command",
        {
            "device": resolved.name,
            "command": command,
            "duration_ms": result.duration_ms,
            "warm_hit": warm_hit,
            "ble_stats": (
                request.app.state.ble_manager.stats()
                if hasattr(request.app.state.ble_manager, "stats")
                else {}
            ),
        },
    )
    return CommandResponse(
        mac=result.mac,
        device=resolved.name,
        driver=resolved.entry.driver,
        command=command,
        payloads_hex=result.payloads_hex,
        steps_executed=result.steps_executed,
        attempts=result.attempts,
        duration_ms=result.duration_ms,
        warm_hit=warm_hit,
    )
