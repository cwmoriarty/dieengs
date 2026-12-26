from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from core.automation import SceneEntry, ScheduleEntry, WebhookEntry
from core.ble_manager import (
    BLEError,
    BLEQueueFullError,
    BLETimeoutError,
    BleExecutionOptions,
    inspect_ble_environment,
    normalize_mac,
    parse_hex_payload,
    validate_ble_adapter,
)
from core.fingerprints import TOP_BLE_SIGNATURES, fingerprint_device, sort_scanned_devices
from core.homekit_ble import HomeKitNotPairedError
from core.registry import (
    DeviceEntry,
    DuplicateDeviceError,
    RawWriteRequest,
    UnknownDeviceError,
    execute_raw_write,
)
from core.sensors import decode_passive_readings
from drivers.base import (
    DriverError,
    DriverLoadError,
    InvalidCommandParamsError,
    UnknownCommandError,
    UnknownDriverError,
)
from drivers.loader import YamlDriver, delete_custom_yaml_driver, save_custom_yaml_driver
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
_PWA_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="16" fill="#2d6a4f"/>'
    '<polyline points="20 20 44 44 32 56 32 8 44 20 20 44" '
    'fill="none" stroke="#ffffff" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>'
    "</svg>"
)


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
    """Block cross-origin browser CSRF/drive-by requests on mutating endpoints."""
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


class ListenNotifyRequest(BaseModel):
    """Subscribe to a GATT notify/indicate characteristic and capture live hex packets."""

    characteristic_uuid: str
    duration: float = Field(default=5.0, ge=0.2, le=15.0)
    write_uuid: str | None = None
    write_payload_hex: str | None = None
    response: bool = False


class SaveSceneRequest(SceneEntry):
    name: str = Field(..., description="Scene slug (for example 'goodnight')")


class SaveScheduleRequest(ScheduleEntry):
    id: str = Field(..., description="Schedule slug (for example 'morning_shades')")


class ToggleScheduleRequest(BaseModel):
    enabled: bool


class BackupImportRequest(BaseModel):
    schema_version: int = Field(default=1, ge=1, le=1)
    replace: bool = False
    devices: dict[str, DeviceEntry] = Field(default_factory=dict, max_length=256)
    webhooks: dict[str, WebhookEntry] = Field(default_factory=dict, max_length=256)
    scenes: dict[str, SceneEntry] = Field(default_factory=dict, max_length=256)
    schedules: dict[str, ScheduleEntry] = Field(default_factory=dict, max_length=256)
    custom_drivers: list[YamlDriverProfile] = Field(default_factory=list, max_length=128)


class HomeKitPairRequest(BaseModel):
    """Pair a HomeKit-over-BLE lock (such as Schlage Sense BE479) via its 8-digit code."""

    mac: str = Field(..., description="Lock BLE MAC address or UUID")
    setup_code: str = Field(..., description="8-digit HomeKit setup code (XXX-XX-XXX)")
    name: str | None = Field(
        default=None,
        description="Optional device slug to save immediately in devices.yaml",
    )
    description: str = Field(default="", max_length=200)
    timeout: float = Field(default=15.0, ge=2.0, le=30.0)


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
    if isinstance(exc, (DuplicateDeviceError, HomeKitNotPairedError)):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, (InvalidCommandParamsError, DriverLoadError, DriverError, ValueError)):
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


_UI_CACHE: tuple[int, str] | None = None


def _load_ui_html() -> str:
    global _UI_CACHE
    if not _UI_HTML_PATH.is_file():
        raise HTTPException(status_code=404, detail="Onboarding UI file not found.")
    mtime_ns = _UI_HTML_PATH.stat().st_mtime_ns
    if _UI_CACHE is not None and _UI_CACHE[0] == mtime_ns:
        return _UI_CACHE[1]
    text = _UI_HTML_PATH.read_text(encoding="utf-8")
    _UI_CACHE = (mtime_ns, text)
    return text


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def onboarding_ui() -> HTMLResponse:
    return HTMLResponse(_load_ui_html(), headers=_UI_SECURITY_HEADERS)


@router.get("/manifest.webmanifest", include_in_schema=False)
async def pwa_manifest() -> JSONResponse:
    return JSONResponse(
        content={
            "name": "DieEngs Bluetooth Bridge",
            "short_name": "DieEngs",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#131416",
            "theme_color": "#2d6a4f",
            "icons": [
                {
                    "src": "/icon.svg",
                    "sizes": "any",
                    "type": "image/svg+xml",
                    "purpose": "any maskable",
                }
            ],
        },
        media_type="application/manifest+json",
    )


@router.get("/icon.svg", include_in_schema=False)
async def pwa_icon() -> Response:
    return Response(content=_PWA_ICON_SVG, media_type="image/svg+xml")


_ENV_CACHE: tuple[Any, float, dict[str, Any]] | None = None
_ENV_CACHE_TTL_S = 5.0


async def _get_cached_ble_env() -> dict[str, Any]:
    global _ENV_CACHE
    now = time.monotonic()
    fn = inspect_ble_environment
    if _ENV_CACHE is not None and _ENV_CACHE[0] is fn and (now - _ENV_CACHE[1]) < _ENV_CACHE_TTL_S:
        return _ENV_CACHE[2]
    env_info = await asyncio.to_thread(fn, configure_env=False)
    _ENV_CACHE = (fn, time.monotonic(), env_info)
    return env_info


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    ble_manager = request.app.state.ble_manager
    mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
    mdns = getattr(request.app.state, "mdns", None)
    settings = request.app.state.settings
    env_info = await _get_cached_ble_env()
    ready = bool(env_info["dbus_ready"] and env_info.get("adapter_present", True))
    return {
        "status": "ok" if ready else "degraded",
        "dbus_ready": env_info["dbus_ready"],
        "adapter_present": env_info.get("adapter_present", True),
        "auth_required": bool(getattr(settings, "api_key", None)),
        "queue_depth": ble_manager.queue_depth,
        "scanning": ble_manager.is_scanning,
        "mdns_url": mdns.local_url if (mdns is not None and mdns.active) else None,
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
    if driver_registry.has(profile.id):
        existing = driver_registry.get(profile.id)
        if not existing.custom or existing.tier != "yaml":
            raise HTTPException(
                status_code=_HTTP_422,
                detail=(
                    f"Driver id '{profile.id}' is already used by a built-in or Python plugin driver; "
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

    if not drv.custom or drv.tier != "yaml":
        raise HTTPException(
            status_code=_HTTP_422,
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
        raise _map_execution_error(exc) from exc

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
        options = BleExecutionOptions(
            adapter=resolved.entry.adapter,
            connect_timeout=resolved.entry.connect_timeout,
            retries=resolved.entry.retries,
        )
        res = await request.app.state.ble_manager.read_battery(
            resolved.entry.mac, options=options
        )
    except Exception as exc:
        raise _map_execution_error(exc) from exc
    return {"status": "ok", "device": resolved.name, **res}


@router.get("/devices/{device_name}/status", dependencies=[Depends(require_api_key)])
async def read_device_status(device_name: str, request: Request) -> dict[str, Any]:
    try:
        resolved = request.app.state.device_registry.get(device_name)
        if resolved.entry.driver != "homekit_ble_lock":
            raise ValueError(
                f"Live status polling is supported for HomeKit BLE locks, not '{resolved.entry.driver}'."
            )
        res = await request.app.state.homekit_ble.get_lock_status(
            request.app.state.ble_manager,
            resolved.entry.mac,
            timeout=resolved.entry.connect_timeout or 12.0,
        )
    except Exception as exc:
        raise _map_execution_error(exc) from exc
    return {"status": "ok", "device": resolved.name, **res}


# --- HomeKit BLE Pairing (Schlage Sense BR400 replacement / Level / Yale) ---
@router.get("/homekit/pairings", dependencies=[Depends(require_api_key)])
async def list_homekit_pairings(request: Request) -> dict[str, Any]:
    pairings = await asyncio.to_thread(request.app.state.homekit_ble.store.list_pairings)
    return {"pairings": pairings}


@router.post(
    "/homekit/pair",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def pair_homekit_ble_device(body: HomeKitPairRequest, request: Request) -> dict[str, Any]:
    try:
        pairing_summary = await request.app.state.homekit_ble.pair_accessory(
            request.app.state.ble_manager,
            body.mac,
            body.setup_code,
            timeout=body.timeout,
        )
        saved_device: dict[str, Any] | None = None
        if body.name and body.name.strip():
            entry = DeviceEntry(
                mac=pairing_summary["mac"],
                driver="homekit_ble_lock",
                description=body.description.strip() or pairing_summary.get("name") or "",
            )
            resolved = request.app.state.device_registry.save_device(
                body.name, entry, overwrite=True
            )
            mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
            if mqtt_bridge is not None:
                await mqtt_bridge.sync_device_discovery(
                    resolved.name, resolved.entry, resolved.driver.metadata()
                )
            saved_device = {
                "name": resolved.name,
                "device": resolved.entry.model_dump(),
                "driver": resolved.driver.metadata().model_dump(),
            }
    except Exception as exc:
        raise _map_execution_error(exc) from exc
    return {
        "status": "ok",
        "pairing": pairing_summary,
        "saved": saved_device,
    }


@router.delete(
    "/homekit/pairings/{mac}",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def unpair_homekit_ble_device(mac: str, request: Request) -> dict[str, Any]:
    try:
        res = await request.app.state.homekit_ble.unpair_accessory(
            request.app.state.ble_manager, mac
        )
    except Exception as exc:
        raise _map_execution_error(exc) from exc
    return {"status": "ok", **res}


@router.get("/scan", dependencies=[Depends(require_api_key)])
async def scan_ble(
    request: Request,
    timeout: float = Query(default=5.0, ge=0.2, le=30.0),
    adapter: str | None = Query(default=None),
) -> dict[str, Any]:
    try:
        clean_adapter = validate_ble_adapter(adapter)
        result = await request.app.state.ble_manager.scan(timeout=timeout, adapter=clean_adapter)
    except (BLEError, ValueError) as exc:
        raise _map_execution_error(exc) from exc

    driver_registry = request.app.state.driver_registry
    existing_map = request.app.state.device_registry.mac_to_name_map()
    used_names = set(existing_map.values())
    mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)

    enriched: list[dict[str, Any]] = []
    for dev in result.devices:
        readings = decode_passive_readings(dev)
        if readings and mqtt_bridge is not None:
            await mqtt_bridge.publish_sensor_readings(dev.mac, readings)
        enriched.append(
            {
                "mac": dev.mac,
                "name": dev.name,
                "rssi": dev.rssi,
                "service_uuids": dev.service_uuids,
                "manufacturer_ids": dev.manufacturer_ids,
                "service_data": dev.service_data,
                "readings": readings,
                "fingerprint": fingerprint_device(
                    dev, driver_registry, existing_map, used_names=used_names
                ),
            }
        )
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
        raise _map_execution_error(exc) from exc


# --- Scoped Action Webhooks (1-URL Apple Shortcuts / NFC / Watch) ---
@router.get("/webhooks", dependencies=[Depends(require_api_key)])
async def list_webhooks(request: Request) -> dict[str, Any]:
    hooks = request.app.state.device_registry.list_webhooks()
    return {
        "webhooks": {
            tok: {"path": f"/hooks/{tok}", **entry.model_dump()}
            for tok, entry in hooks.items()
        }
    }


@router.post(
    "/webhooks",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def create_webhook(body: WebhookEntry, request: Request) -> dict[str, Any]:
    try:
        token, entry = request.app.state.device_registry.create_webhook(body)
    except Exception as exc:
        raise _map_execution_error(exc) from exc
    return {
        "status": "ok",
        "token": token,
        "path": f"/hooks/{token}",
        "webhook": entry.model_dump(),
    }


@router.delete(
    "/webhooks/{token}",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def delete_webhook(token: str, request: Request) -> dict[str, Any]:
    try:
        request.app.state.device_registry.remove_webhook(token)
    except Exception as exc:
        raise _map_execution_error(exc) from exc
    return {"status": "ok", "deleted": token}


@router.post(
    "/hooks/{token}",
    response_model=CommandResponse,
    dependencies=[Depends(verify_same_origin)],
)
async def trigger_scoped_webhook(token: str, request: Request) -> CommandResponse:
    try:
        hook = request.app.state.device_registry.get_webhook(token)
        resolved, result = await request.app.state.device_registry.trigger(
            request.app.state.ble_manager,
            hook.device,
            hook.command,
            hook.params or None,
        )
    except Exception as exc:
        raise _map_execution_error(exc) from exc
    return CommandResponse(
        mac=result.mac,
        device=resolved.name,
        driver=resolved.entry.driver,
        command=hook.command,
        payloads_hex=result.payloads_hex,
        steps_executed=result.steps_executed,
        attempts=result.attempts,
        duration_ms=result.duration_ms,
    )


# --- Scenes & Schedules ---
@router.get("/scenes", dependencies=[Depends(require_api_key)])
async def list_scenes(request: Request) -> dict[str, Any]:
    scenes = request.app.state.device_registry.list_scenes()
    return {"scenes": {k: v.model_dump() for k, v in scenes.items()}}


@router.post(
    "/scenes",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def save_scene(body: SaveSceneRequest, request: Request) -> dict[str, Any]:
    try:
        name, scene = request.app.state.device_registry.save_scene(
            body.name, SceneEntry(label=body.label, steps=body.steps)
        )
    except Exception as exc:
        raise _map_execution_error(exc) from exc
    return {"status": "ok", "name": name, "scene": scene.model_dump()}


@router.delete(
    "/scenes/{scene_name}",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def delete_scene(scene_name: str, request: Request) -> dict[str, Any]:
    try:
        request.app.state.device_registry.remove_scene(scene_name)
    except Exception as exc:
        raise _map_execution_error(exc) from exc
    return {"status": "ok", "deleted": scene_name}


@router.post(
    "/scenes/{scene_name}/run",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def run_scene(scene_name: str, request: Request) -> dict[str, Any]:
    try:
        return await request.app.state.device_registry.run_scene(
            request.app.state.ble_manager, scene_name
        )
    except Exception as exc:
        raise _map_execution_error(exc) from exc


@router.get("/schedules", dependencies=[Depends(require_api_key)])
async def list_schedules(request: Request) -> dict[str, Any]:
    schedules = request.app.state.device_registry.list_schedules()
    return {"schedules": {k: v.model_dump() for k, v in schedules.items()}}


@router.post(
    "/schedules",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def save_schedule(body: SaveScheduleRequest, request: Request) -> dict[str, Any]:
    try:
        sid, sched = request.app.state.device_registry.save_schedule(
            body.id,
            ScheduleEntry(
                label=body.label,
                time=body.time,
                days=body.days,
                target_type=body.target_type,
                target=body.target,
                command=body.command,
                params=body.params,
                enabled=body.enabled,
            ),
        )
    except Exception as exc:
        raise _map_execution_error(exc) from exc
    return {"status": "ok", "id": sid, "schedule": sched.model_dump()}


@router.patch(
    "/schedules/{schedule_id}",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def toggle_schedule(
    schedule_id: str,
    body: ToggleScheduleRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        sid, sched = request.app.state.device_registry.set_schedule_enabled(
            schedule_id, body.enabled
        )
    except Exception as exc:
        raise _map_execution_error(exc) from exc
    return {"status": "ok", "id": sid, "schedule": sched.model_dump()}


@router.delete(
    "/schedules/{schedule_id}",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def delete_schedule(schedule_id: str, request: Request) -> dict[str, Any]:
    try:
        request.app.state.device_registry.remove_schedule(schedule_id)
    except Exception as exc:
        raise _map_execution_error(exc) from exc
    return {"status": "ok", "deleted": schedule_id}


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
        cmd = body.command or _pick_default_test_command(meta.commands)
        result = await driver.execute(
            request.app.state.ble_manager,
            normalized_mac,
            cmd,
            body.params,
            options=BleExecutionOptions(adapter=clean_adapter),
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


@router.get("/backup/export", dependencies=[Depends(require_api_key)])
async def export_backup(request: Request) -> dict[str, Any]:
    """Export devices, automations, and custom YAML drivers (never API keys or HomeKit keys)."""
    driver_registry = request.app.state.driver_registry
    device_registry = request.app.state.device_registry
    snapshot = device_registry.export_snapshot()
    custom_drivers = [
        profile.model_dump(exclude_none=True)
        for profile in driver_registry.list_custom_yaml_profiles()
    ]
    return {
        "format": "dieengs-backup",
        "schema_version": 1,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        **snapshot,
        "custom_drivers": custom_drivers,
    }


@router.post(
    "/backup/import",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def import_backup(body: BackupImportRequest, request: Request) -> dict[str, Any]:
    """Validate and restore devices, automations, and custom YAML drivers from a backup JSON."""
    driver_registry = request.app.state.driver_registry
    device_registry = request.app.state.device_registry
    custom_dir: Path = request.app.state.custom_drivers_dir

    # 1. Validate custom YAML profiles and build candidate driver table before mutating anything
    seen_custom: set[str] = set()
    candidate_drivers: dict[str, Any] = {}
    for meta in driver_registry.list_metadata():
        drv = driver_registry.get(meta.id)
        if body.replace and drv.custom and drv.tier == "yaml":
            continue
        candidate_drivers[meta.id] = drv

    for profile in body.custom_drivers:
        if profile.id in seen_custom:
            raise HTTPException(
                status_code=_HTTP_422,
                detail=f"Duplicate custom driver id '{profile.id}' in backup.",
            )
        seen_custom.add(profile.id)
        if driver_registry.has(profile.id):
            existing = driver_registry.get(profile.id)
            if not existing.custom or existing.tier != "yaml":
                raise HTTPException(
                    status_code=_HTTP_422,
                    detail=(
                        f"Backup custom driver '{profile.id}' conflicts with a built-in or Python plugin driver."
                    ),
                )
        candidate = YamlDriver(profile)
        candidate.custom = True
        candidate_drivers[profile.id] = candidate

    try:
        staged_devices, staged_webhooks, staged_scenes, staged_schedules = (
            device_registry.validate_and_stage_import(
                devices=body.devices,
                webhooks=body.webhooks,
                scenes=body.scenes,
                schedules=body.schedules,
                replace=body.replace,
                driver_lookup=candidate_drivers,
            )
        )
    except Exception as exc:
        raise _map_execution_error(exc) from exc

    # 2. Persist custom YAML drivers, then commit devices.yaml atomically (rollback on failure)
    prior_custom_profiles = {p.id: p for p in driver_registry.list_custom_yaml_profiles()}
    prior_custom_ids = set(prior_custom_profiles.keys())
    prior_devices = device_registry.list_devices()
    written_ids: list[str] = []
    try:
        for profile in body.custom_drivers:
            saved_drv, _ = save_custom_yaml_driver(custom_dir, profile)
            written_ids.append(profile.id)
            driver_registry.register(saved_drv, allow_replace=True)

        device_registry.commit_import(
            staged_devices,
            staged_webhooks,
            staged_scenes,
            staged_schedules,
        )

        if body.replace:
            for stale_id in sorted(prior_custom_ids - seen_custom):
                try:
                    delete_custom_yaml_driver(custom_dir, stale_id)
                except Exception:
                    logger.debug("Ignoring cleanup error for stale custom driver '%s'", stale_id)
                if driver_registry.has(stale_id):
                    driver_registry.unregister(stale_id)
    except Exception as exc:
        # Roll back any custom YAML drivers written before the failure
        for drv_id in written_ids:
            if drv_id in prior_custom_profiles:
                try:
                    restored_drv, _ = save_custom_yaml_driver(custom_dir, prior_custom_profiles[drv_id])
                    driver_registry.register(restored_drv, allow_replace=True)
                except Exception:
                    logger.debug("Rollback restore skipped for custom driver '%s'", drv_id)
            else:
                try:
                    delete_custom_yaml_driver(custom_dir, drv_id)
                except Exception:
                    logger.debug("Rollback delete skipped for custom driver '%s'", drv_id)
                if driver_registry.has(drv_id):
                    driver_registry.unregister(drv_id)
        raise _map_execution_error(exc) from exc

    mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
    if mqtt_bridge is not None:
        if body.replace:
            for old_name, old_entry in prior_devices.items():
                if old_name not in staged_devices and driver_registry.has(old_entry.driver):
                    await mqtt_bridge.clear_device_discovery(
                        old_name, old_entry, driver_registry.get(old_entry.driver).metadata()
                    )
        for name, entry in staged_devices.items():
            await mqtt_bridge.sync_device_discovery(
                name, entry, driver_registry.get(entry.driver).metadata()
            )

    return {
        "status": "ok",
        "replace": body.replace,
        "imported": {
            "custom_drivers": len(body.custom_drivers),
            "devices": len(body.devices),
            "webhooks": len(body.webhooks),
            "scenes": len(body.scenes),
            "schedules": len(body.schedules),
        },
        "totals": {
            "devices": len(staged_devices),
            "webhooks": len(staged_webhooks),
            "scenes": len(staged_scenes),
            "schedules": len(staged_schedules),
        },
    }
