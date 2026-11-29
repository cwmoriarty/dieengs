from __future__ import annotations

import json
import logging
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from core.ble_manager import (
    BLEError,
    BLEQueueFullError,
    BLETimeoutError,
    BleExecutionOptions,
    inspect_ble_environment,
    normalize_mac,
)
from core.fingerprints import TOP_BLE_SIGNATURES, fingerprint_device, sort_scanned_devices
from core.registry import (
    DeviceEntry,
    DuplicateDeviceError,
    RawWriteRequest,
    UnknownDeviceError,
    execute_raw_write,
)
from drivers.base import (
    DriverLoadError,
    InvalidCommandParamsError,
    UnknownCommandError,
    UnknownDriverError,
)
from drivers.loader import delete_custom_yaml_driver, save_custom_yaml_driver
from drivers.schema import YamlDriverProfile

logger = logging.getLogger(__name__)
router = APIRouter()
_bearer_scheme = HTTPBearer(auto_error=False)
_HTTP_422 = getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422)
_UI_HTML_PATH = Path(__file__).resolve().parent.parent / "ui" / "index.html"
_SAFE_TEST_COMMANDS = ("press", "stop", "pause", "on")
_UI_SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "style-src 'unsafe-inline'; "
        "script-src 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    ),
}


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


async def verify_same_origin(request: Request) -> None:
    """Block cross-origin browser CSRF/drive-by requests on mutating endpoints.

    Non-browser HTTP clients (curl, Apple Shortcuts, Home Assistant) omit
    Origin and Sec-Fetch-Site and continue unaffected.
    """
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site == "cross-site":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-site browser requests are blocked.",
        )

    origin = (request.headers.get("origin") or "").strip()
    if origin:
        parsed_host = (urlparse(origin).netloc or "").strip().lower()
        req_host = (request.headers.get("host") or "").strip().lower()
        if not parsed_host or parsed_host != req_host:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-origin browser requests are blocked.",
            )


class SaveDeviceRequest(DeviceEntry):
    """Create or update a named device entry in devices.yaml."""

    name: str = Field(..., description="Friendly slug (for example 'front_door_buzzer')")
    overwrite: bool = Field(
        default=True,
        description="Set false when creating a new device to reject duplicate names with 409.",
    )


class TestDeviceRequest(BaseModel):
    """Pulse or test a discovered device before saving it to devices.yaml."""

    mac: str = Field(..., description="BLE MAC address or CoreBluetooth UUID")
    driver: str = Field(..., description="Driver ID (for example 'switchbot_bot')")
    command: str | None = Field(default=None, description="Optional command name to test")
    params: dict[str, Any] | None = None
    adapter: str | None = None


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
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Content-Type must be application/json when sending command parameters.",
        )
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
    if isinstance(exc, DuplicateDeviceError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, (InvalidCommandParamsError, DriverLoadError, ValueError)):
        return HTTPException(status_code=_HTTP_422, detail=str(exc))
    if isinstance(exc, BLEQueueFullError):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    if isinstance(exc, BLETimeoutError):
        return HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc))
    if isinstance(exc, BLEError):
        return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))
    logger.exception("Unhandled error during API request")
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Internal server error.",
    )


def _pick_default_test_command(commands: dict[str, Any]) -> str:
    for preferred in _SAFE_TEST_COMMANDS:
        if preferred in commands and not commands[preferred].params:
            return preferred
    for cmd_name, cmd_desc in commands.items():
        if not cmd_desc.params:
            return cmd_name
    return next(iter(commands.keys()))


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def onboarding_ui() -> HTMLResponse:
    if not _UI_HTML_PATH.is_file():
        raise HTTPException(status_code=404, detail="Onboarding UI file not found.")
    return HTMLResponse(_UI_HTML_PATH.read_text(encoding="utf-8"), headers=_UI_SECURITY_HEADERS)


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    ble_manager = request.app.state.ble_manager
    mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
    settings = request.app.state.settings
    env_info = inspect_ble_environment()
    ready = bool(env_info["dbus_ready"] and env_info.get("adapter_present", True))
    return {
        "status": "ok" if ready else "degraded",
        "dbus_ready": env_info["dbus_ready"],
        "adapter_present": env_info.get("adapter_present", True),
        "auth_required": bool(getattr(settings, "api_key", None)),
        "queue_depth": ble_manager.queue_depth,
        "scanning": ble_manager.is_scanning,
        "mqtt_enabled": mqtt_bridge is not None,
        "mqtt_connected": bool(mqtt_bridge.connected) if mqtt_bridge is not None else False,
        "mqtt_prefix": getattr(settings, "mqtt_prefix", "dieengs"),
        "drivers_loaded": len(request.app.state.driver_registry),
        "devices_loaded": len(request.app.state.device_registry),
        "catalog_signatures": len(TOP_BLE_SIGNATURES),
    }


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
    if driver_registry.has(profile.id) and not driver_registry.get(profile.id).custom:
        raise HTTPException(
            status_code=_HTTP_422,
            detail=(
                f"Driver id '{profile.id}' is already used by a built-in driver; "
                f"choose a custom id such as '{profile.id}_custom'."
            ),
        )
    try:
        driver, yaml_text = save_custom_yaml_driver(custom_dir, profile)
        driver_registry.register(driver, allow_replace=True)
    except Exception as exc:
        raise _map_execution_error(exc) from exc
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
        raise _map_execution_error(exc) from exc

    if not drv.custom:
        raise HTTPException(
            status_code=_HTTP_422,
            detail=f"Built-in driver '{driver_id}' cannot be deleted.",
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
        raise _map_execution_error(exc) from exc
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
        raise _map_execution_error(exc) from exc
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
        request.app.state.device_registry.remove_device(device_name)
    except Exception as exc:
        raise _map_execution_error(exc) from exc
    return {"status": "ok", "deleted": device_name}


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

    driver_registry = request.app.state.driver_registry
    existing_map = request.app.state.device_registry.mac_to_name_map()
    enriched = [
        {
            "mac": dev.mac,
            "name": dev.name,
            "rssi": dev.rssi,
            "service_uuids": dev.service_uuids,
            "manufacturer_ids": dev.manufacturer_ids,
            "service_data": dev.service_data,
            "fingerprint": fingerprint_device(dev, driver_registry, existing_map),
        }
        for dev in result.devices
    ]
    sorted_devices = sort_scanned_devices(enriched)
    return {
        "count": len(sorted_devices),
        "duration_ms": result.duration_ms,
        "devices": sorted_devices,
    }


@router.get("/explore/{mac}", dependencies=[Depends(require_api_key)])
async def explore_device_gatt(mac: str, request: Request) -> dict[str, Any]:
    try:
        return await request.app.state.ble_manager.inspect_gatt(mac)
    except Exception as exc:
        raise _map_execution_error(exc) from exc


@router.post(
    "/test",
    response_model=CommandResponse,
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def test_unsaved_device(body: TestDeviceRequest, request: Request) -> CommandResponse:
    try:
        normalized_mac = normalize_mac(body.mac)
        driver = request.app.state.driver_registry.get(body.driver)
        meta = driver.metadata()
        cmd = body.command or _pick_default_test_command(meta.commands)
        result = await driver.execute(
            request.app.state.ble_manager,
            normalized_mac,
            cmd,
            body.params,
            options=BleExecutionOptions(adapter=body.adapter),
        )
    except Exception as exc:
        raise _map_execution_error(exc) from exc

    return CommandResponse(
        mac=result.mac,
        driver=body.driver,
        command=cmd,
        payloads_hex=result.payloads_hex,
        steps_executed=result.steps_executed,
        attempts=result.attempts,
        duration_ms=result.duration_ms,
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
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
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
