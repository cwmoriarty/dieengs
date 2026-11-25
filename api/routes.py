from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from api.auth import require_api_key
from core.ble_manager import BLEError, BLETimeoutError, BleExecutionOptions
from core.registry import UnknownDeviceError
from drivers.base import InvalidCommandParamsError, UnknownCommandError, UnknownDriverError

router = APIRouter()


class RawWriteRequest(BaseModel):
    """Payload for Tier 1 raw GATT passthrough (POST /raw)."""

    mac: str = Field(..., description="Target BLE device MAC address (or CoreBluetooth UUID)")
    characteristic_uuid: str = Field(..., description="GATT characteristic UUID")
    payload_hex: str = Field(..., description="Hex-encoded bytes to write (e.g. '570100')")
    response: bool = Field(default=False, description="Request GATT write-with-response")
    adapter: str | None = Field(default=None, description="Optional BlueZ adapter e.g. hci0")
    connect_timeout: float | None = Field(default=None, gt=0, description="Optional timeout override")
    retries: int | None = Field(default=None, ge=0, description="Optional retry count override")


class CommandResponse(BaseModel):
    status: str = "ok"
    mac: str
    device: str | None = None
    driver: str | None = None
    command: str | None = None
    characteristic_uuid: str | None = None
    payloads_hex: list[str]
    steps_executed: int
    attempts: int
    duration_ms: float


_HTTP_422 = getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422)


async def _parse_optional_params(request: Request) -> dict[str, Any] | None:
    raw_body = await request.body()
    if not raw_body or not raw_body.strip():
        return None
    try:
        parsed = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=_HTTP_422,
            detail=f"Invalid JSON request body: {exc.msg}",
        ) from exc
    if parsed is None:
        return None
    if not isinstance(parsed, dict):
        raise HTTPException(
            status_code=_HTTP_422,
            detail="Request body must be a JSON object of command parameters.",
        )
    if "params" in parsed and isinstance(parsed["params"], dict) and len(parsed) == 1:
        return parsed["params"]
    return parsed


def _map_execution_error(exc: Exception) -> HTTPException:
    if isinstance(exc, (UnknownDeviceError, UnknownDriverError, UnknownCommandError)):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, (InvalidCommandParamsError, ValueError)):
        return HTTPException(status_code=_HTTP_422, detail=str(exc))
    if isinstance(exc, BLETimeoutError):
        return HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc))
    if isinstance(exc, BLEError):
        return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    ble_manager = request.app.state.ble_manager
    driver_registry = request.app.state.driver_registry
    device_registry = request.app.state.device_registry
    mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
    return {
        "status": "ok",
        "queue_depth": ble_manager.queue_depth,
        "scanning": ble_manager.is_scanning,
        "mqtt_enabled": bool(mqtt_bridge is not None),
        "mqtt_connected": bool(mqtt_bridge.connected) if mqtt_bridge is not None else False,
        "drivers_loaded": len(driver_registry),
        "devices_loaded": len(device_registry),
    }


@router.get("/drivers", dependencies=[Depends(require_api_key)])
async def list_drivers(request: Request) -> dict[str, Any]:
    drivers = request.app.state.driver_registry.list_metadata()
    return {"drivers": [d.model_dump() for d in drivers]}


@router.get("/devices", dependencies=[Depends(require_api_key)])
async def list_devices(request: Request) -> dict[str, Any]:
    devices = request.app.state.device_registry.list_devices()
    return {
        "devices": {name: entry.model_dump() for name, entry in devices.items()},
    }


@router.get("/scan", dependencies=[Depends(require_api_key)])
async def scan_ble(
    request: Request,
    timeout: float = Query(default=5.0, ge=0.2, le=30.0),
    adapter: str | None = Query(default=None),
) -> dict[str, Any]:
    ble_manager = request.app.state.ble_manager
    try:
        result = await ble_manager.scan(timeout=timeout, adapter=adapter)
    except BLEError as exc:
        raise _map_execution_error(exc) from exc
    return {
        "count": len(result.devices),
        "duration_ms": result.duration_ms,
        "devices": [
            {
                "mac": dev.mac,
                "name": dev.name,
                "rssi": dev.rssi,
                "service_uuids": dev.service_uuids,
                "manufacturer_ids": dev.manufacturer_ids,
            }
            for dev in result.devices
        ],
    }


@router.post("/raw", response_model=CommandResponse, dependencies=[Depends(require_api_key)])
async def raw_write(body: RawWriteRequest, request: Request) -> CommandResponse:
    dispatcher = request.app.state.dispatcher
    options = BleExecutionOptions(
        adapter=body.adapter,
        connect_timeout=body.connect_timeout,
        retries=body.retries,
    )
    try:
        result = await dispatcher.execute_raw(
            mac=body.mac,
            characteristic_uuid=body.characteristic_uuid,
            payload_hex=body.payload_hex,
            response=body.response,
            options=options,
        )
    except Exception as exc:
        raise _map_execution_error(exc) from exc

    return CommandResponse(
        mac=result.mac,
        characteristic_uuid=body.characteristic_uuid,
        payloads_hex=result.payloads_hex,
        steps_executed=result.steps_executed,
        attempts=result.attempts,
        duration_ms=result.duration_ms,
    )


@router.post(
    "/devices/{device_name}/{command}",
    response_model=CommandResponse,
    dependencies=[Depends(require_api_key)],
)
async def trigger_device(
    device_name: str,
    command: str,
    request: Request,
) -> CommandResponse:
    params = await _parse_optional_params(request)
    dispatcher = request.app.state.dispatcher
    try:
        resolved, result = await dispatcher.execute_device_command(
            device_name,
            command,
            params,
        )
    except Exception as exc:
        raise _map_execution_error(exc) from exc

    return CommandResponse(
        mac=result.mac,
        device=resolved.name,
        driver=resolved.entry.driver,
        command=command,
        payloads_hex=result.payloads_hex,
        steps_executed=result.steps_executed,
        attempts=result.attempts,
        duration_ms=result.duration_ms,
    )
