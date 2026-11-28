from __future__ import annotations

import json
import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from core.ble_manager import BLEError, BLETimeoutError, inspect_ble_environment
from core.registry import RawWriteRequest, UnknownDeviceError, execute_raw_write
from drivers.base import InvalidCommandParamsError, UnknownCommandError, UnknownDriverError

router = APIRouter()
_bearer_scheme = HTTPBearer(auto_error=False)
_HTTP_422 = getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422)


async def require_api_key(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> None:
    """Check Bearer token when DIEENGS_API_KEY is set."""
    expected_key: str | None = getattr(request.app.state.settings, "api_key", None)
    if not expected_key:
        return
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not secrets.compare_digest(credentials.credentials, expected_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )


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
    mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
    env_info = inspect_ble_environment()
    return {
        "status": "ok" if env_info["dbus_ready"] else "degraded",
        "dbus_ready": env_info["dbus_ready"],
        "queue_depth": ble_manager.queue_depth,
        "scanning": ble_manager.is_scanning,
        "mqtt_enabled": mqtt_bridge is not None,
        "mqtt_connected": bool(mqtt_bridge.connected) if mqtt_bridge is not None else False,
        "drivers_loaded": len(request.app.state.driver_registry),
        "devices_loaded": len(request.app.state.device_registry),
    }


@router.get("/drivers", dependencies=[Depends(require_api_key)])
async def list_drivers(request: Request) -> dict[str, Any]:
    drivers = request.app.state.driver_registry.list_metadata()
    return {"drivers": [d.model_dump() for d in drivers]}


@router.get("/devices", dependencies=[Depends(require_api_key)])
async def list_devices(request: Request) -> dict[str, Any]:
    devices = request.app.state.device_registry.list_devices()
    return {"devices": {name: entry.model_dump() for name, entry in devices.items()}}


@router.get("/scan", dependencies=[Depends(require_api_key)])
async def scan_ble(
    request: Request,
    timeout: float = Query(default=5.0, ge=0.2, le=30.0),
    adapter: str | None = Query(default=None),
) -> dict[str, Any]:
    try:
        result = await request.app.state.ble_manager.scan(timeout=timeout, adapter=adapter)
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
    try:
        result = await execute_raw_write(request.app.state.ble_manager, body)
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
    try:
        resolved, result = await request.app.state.device_registry.trigger(
            request.app.state.ble_manager,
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
