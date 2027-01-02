from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import platform
import secrets
import time
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials

from api.deps import (
    HTTP_422,
    SESSION_COOKIE_NAME,
    SESSION_REMEMBER_TTL_S,
    SESSION_SHORT_TTL_S,
    BackupImportRequest,
    EventBroadcaster,
    LoginRequest,
    bearer_scheme,
    client_ip,
    get_limiter,
    is_https_request,
    map_execution_error,
    mint_session_cookie,
    require_api_key,
    verify_same_origin,
    verify_session_cookie,
)
from core.ble_manager import inspect_ble_environment
from core.fingerprints import TOP_BLE_SIGNATURES, fingerprint_device, sort_scanned_devices
from core.sensors import decode_passive_readings_with_protocol
from drivers.loader import YamlDriver, delete_custom_yaml_driver, save_custom_yaml_driver

logger = logging.getLogger(__name__)
router = APIRouter()

_UI_DIR = (Path(__file__).resolve().parent.parent / "ui").resolve()
_UI_HTML_PATH = _UI_DIR / "index.html"
_ASSET_MIME_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".webmanifest": "application/manifest+json",
}

_UI_SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; "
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

_STATIC_CACHE: dict[Path, tuple[int, bytes, str]] = {}
_ENV_CACHE: tuple[Any, float, dict[str, Any]] | None = None
_ENV_CACHE_TTL_S = 5.0


def _load_static_bytes(path: Path) -> tuple[bytes, str]:
    if not path.is_file():
        raise HTTPException(status_code=404, detail="UI asset not found.")
    mtime_ns = path.stat().st_mtime_ns
    cached = _STATIC_CACHE.get(path)
    if cached is not None and cached[0] == mtime_ns:
        return cached[1], cached[2]
    data = path.read_bytes()
    etag = f'W/"{hashlib.sha256(data).hexdigest()[:16]}"'
    _STATIC_CACHE[path] = (mtime_ns, data, etag)
    return data, etag


@router.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False)
async def onboarding_ui(request: Request) -> Response:
    raw, etag = _load_static_bytes(_UI_HTML_PATH)
    headers = {**_UI_SECURITY_HEADERS, "ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    if request.method == "HEAD":
        return Response(status_code=status.HTTP_200_OK, headers=headers, media_type="text/html; charset=utf-8")
    return HTMLResponse(raw.decode("utf-8"), headers=headers)


@router.api_route(
    "/assets/{asset_path:path}",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def ui_asset(asset_path: str, request: Request) -> Response:
    """Serve modular UI stylesheets and ES modules from ui/ with strict path validation."""
    clean = asset_path.lstrip("/")
    if not clean or ".." in clean.split("/"):
        raise HTTPException(status_code=404, detail="UI asset not found.")
    candidate = (_UI_DIR / clean).resolve()
    try:
        candidate.relative_to(_UI_DIR)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="UI asset not found.") from exc
    media_type = _ASSET_MIME_TYPES.get(candidate.suffix.lower())
    if media_type is None or not candidate.is_file():
        raise HTTPException(status_code=404, detail="UI asset not found.")
    raw, etag = _load_static_bytes(candidate)
    headers = {
        "X-Content-Type-Options": "nosniff",
        "ETag": etag,
        "Cache-Control": "no-cache",
    }
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    if request.method == "HEAD":
        return Response(status_code=status.HTTP_200_OK, headers=headers, media_type=media_type)
    return Response(content=raw, headers=headers, media_type=media_type)


@router.get("/auth/status")
async def auth_status(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> dict[str, Any]:
    expected_key: str | None = getattr(request.app.state.settings, "api_key", None)
    if not expected_key:
        return {"auth_required": False, "authenticated": True}
    authenticated = False
    if (
        credentials is not None
        and credentials.scheme.lower() == "bearer"
        and secrets.compare_digest(credentials.credentials, expected_key)
    ):
        authenticated = True
    elif verify_session_cookie(request.cookies.get(SESSION_COOKIE_NAME), expected_key):
        authenticated = True
    return {"auth_required": True, "authenticated": authenticated}


@router.post("/auth/login", dependencies=[Depends(verify_same_origin)])
async def auth_login(body: LoginRequest, request: Request) -> JSONResponse:
    expected_key: str | None = getattr(request.app.state.settings, "api_key", None)
    if not expected_key:
        return JSONResponse({"status": "ok", "auth_required": False, "authenticated": True})
    limiter = get_limiter(request)
    ip = client_ip(request)
    if limiter.is_blocked(ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Wait 60 seconds and try again.",
            headers={"Retry-After": str(int(limiter.window_s))},
        )
    if not secrets.compare_digest(body.token.strip(), expected_key):
        limiter.record_failure(ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key.",
        )
    ttl_s = SESSION_REMEMBER_TTL_S if body.remember else SESSION_SHORT_TTL_S
    cookie_val = mint_session_cookie(expected_key, ttl_s=ttl_s)
    resp = JSONResponse(
        {"status": "ok", "auth_required": True, "authenticated": True, "remember": body.remember}
    )
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=cookie_val,
        max_age=SESSION_REMEMBER_TTL_S if body.remember else None,
        httponly=True,
        samesite="strict",
        secure=is_https_request(request),
        path="/",
    )
    return resp


@router.post("/auth/logout", dependencies=[Depends(verify_same_origin)])
async def auth_logout() -> JSONResponse:
    resp = JSONResponse({"status": "ok"})
    resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/", samesite="strict")
    return resp


@router.get("/manifest.webmanifest", include_in_schema=False)
async def pwa_manifest() -> JSONResponse:
    return JSONResponse(
        content={
            "name": "DieEngs Bluetooth Hub",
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


async def get_cached_ble_env() -> dict[str, Any]:
    global _ENV_CACHE
    now = time.monotonic()
    fn = inspect_ble_environment
    if _ENV_CACHE is not None and _ENV_CACHE[0] is fn and (now - _ENV_CACHE[1]) < _ENV_CACHE_TTL_S:
        return _ENV_CACHE[2]
    env_info = await asyncio.to_thread(fn, configure_env=False)
    _ENV_CACHE = (fn, time.monotonic(), env_info)
    return env_info


async def build_health_payload(request: Request) -> dict[str, Any]:
    ble_manager = request.app.state.ble_manager
    mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
    mdns = getattr(request.app.state, "mdns", None)
    settings = request.app.state.settings
    env_info = await get_cached_ble_env()
    demo_mode = bool(getattr(settings, "demo_mode", False))
    ready = True if demo_mode else bool(env_info["dbus_ready"] and env_info.get("adapter_present", True))
    ble_stats = ble_manager.stats() if hasattr(ble_manager, "stats") else {}
    return {
        "status": "ok" if ready else "degraded",
        "version": getattr(request.app, "version", "0.2.0"),
        "demo_mode": demo_mode,
        "platform": env_info.get("platform"),
        "backend": "demo" if demo_mode else env_info.get("backend"),
        "dbus_ready": True if demo_mode else env_info["dbus_ready"],
        "adapter_present": True if demo_mode else env_info.get("adapter_present", True),
        "ng_ubt_loaded": False if demo_mode else bool(env_info.get("ng_ubt_loaded", False)),
        "warnings": [] if demo_mode else list(env_info.get("warnings") or []),
        "auth_required": bool(getattr(settings, "api_key", None)),
        "queue_depth": ble_manager.queue_depth,
        "scanning": ble_manager.is_scanning,
        "ble_stats": ble_stats,
        "mdns_url": mdns.local_url if (mdns is not None and mdns.active) else None,
        "mqtt_enabled": mqtt_bridge is not None,
        "mqtt_connected": bool(mqtt_bridge.connected) if mqtt_bridge is not None else False,
        "mqtt_prefix": getattr(settings, "mqtt_prefix", "dieengs"),
        "drivers_loaded": len(request.app.state.driver_registry),
        "devices_loaded": len(request.app.state.device_registry),
        "catalog_signatures": len(TOP_BLE_SIGNATURES),
    }


def enrich_scan_devices(request: Request, raw_devices: list[Any]) -> list[dict[str, Any]]:
    driver_registry = request.app.state.driver_registry
    existing_map = request.app.state.device_registry.mac_to_name_map()
    used_names = set(existing_map.values())
    enriched: list[dict[str, Any]] = []
    for dev in raw_devices:
        readings, sensor_protocol = decode_passive_readings_with_protocol(dev)
        enriched.append(
            {
                "mac": dev.mac,
                "name": dev.name,
                "rssi": dev.rssi,
                "service_uuids": dev.service_uuids,
                "manufacturer_ids": dev.manufacturer_ids,
                "service_data": dev.service_data,
                "readings": readings,
                "sensor_protocol": sensor_protocol,
                "fingerprint": fingerprint_device(
                    dev,
                    driver_registry,
                    existing_map,
                    used_names=used_names,
                    readings=readings,
                    sensor_protocol=sensor_protocol,
                ),
            }
        )
    return sort_scanned_devices(enriched)


@router.api_route("/health", methods=["GET", "HEAD"])
async def health(request: Request) -> Response:
    payload = await build_health_payload(request)
    if request.method == "HEAD":
        return Response(status_code=status.HTTP_200_OK, media_type="application/json")
    return JSONResponse(payload)


@router.get("/bootstrap", dependencies=[Depends(require_api_key)])
async def bootstrap_state(request: Request) -> dict[str, Any]:
    """Return complete UI initial state in one round trip."""
    health_data = await build_health_payload(request)
    drivers = request.app.state.driver_registry.list_metadata()
    devices = request.app.state.device_registry.list_devices()
    hooks = request.app.state.device_registry.list_webhooks()
    scenes = request.app.state.device_registry.list_scenes()
    schedules = request.app.state.device_registry.list_schedules()
    pairings = await asyncio.to_thread(request.app.state.homekit_ble.store.list_pairings)

    cached_scan: dict[str, Any] | None = None
    ble_manager = request.app.state.ble_manager
    if hasattr(ble_manager, "get_cached_scan"):
        cached = ble_manager.get_cached_scan()
        if cached is not None:
            scan_res, age_s = cached
            sorted_devices = enrich_scan_devices(request, scan_res.devices)
            cached_scan = {
                "count": len(sorted_devices),
                "duration_ms": scan_res.duration_ms,
                "age_s": age_s,
                "cached": True,
                "devices": sorted_devices,
            }

    return {
        "health": health_data,
        "drivers": [d.model_dump() for d in drivers],
        "devices": {name: entry.model_dump() for name, entry in devices.items()},
        "webhooks": {
            tok: {"path": f"/hooks/{tok}", **entry.model_dump()} for tok, entry in hooks.items()
        },
        "scenes": {k: v.model_dump() for k, v in scenes.items()},
        "schedules": {k: v.model_dump() for k, v in schedules.items()},
        "homekit_pairings": pairings,
        "cached_scan": cached_scan,
    }


@router.get("/diagnostics", dependencies=[Depends(require_api_key)])
async def diagnostics(request: Request) -> dict[str, Any]:
    """Return live adapter, pool, and redacted troubleshooting diagnostics."""
    env_info = await get_cached_ble_env()
    health_data = await build_health_payload(request)
    settings = request.app.state.settings
    return {
        "version": health_data["version"],
        "demo_mode": health_data["demo_mode"],
        "python": platform.python_version(),
        "os": platform.platform(),
        "status": health_data["status"],
        "ble_environment": env_info,
        "ble_stats": health_data["ble_stats"],
        "auth_required": health_data["auth_required"],
        "mqtt_enabled": health_data["mqtt_enabled"],
        "mqtt_connected": health_data["mqtt_connected"],
        "mdns_url": health_data["mdns_url"],
        "drivers_loaded": health_data["drivers_loaded"],
        "devices_loaded": health_data["devices_loaded"],
        "keepalive_seconds": getattr(settings, "ble_keepalive_seconds", 0.0),
        "warnings": health_data["warnings"],
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


@router.get("/events", dependencies=[Depends(require_api_key)], include_in_schema=False)
async def event_stream(request: Request) -> StreamingResponse:
    """Server-Sent Events feed for real-time latency, command, and device updates."""
    bus: EventBroadcaster | None = getattr(request.app.state, "event_bus", None)
    if bus is None:
        bus = EventBroadcaster()
        request.app.state.event_bus = bus
    queue = bus.subscribe()

    async def _gen() -> AsyncIterator[str]:
        try:
            yield f"event: ready\ndata: {json.dumps({'status': 'connected'})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=25.0)
                except TimeoutError:
                    yield ": ping\n\n"
                    continue
                if item is None:
                    break
                ev_name, payload = item
                yield f"event: {ev_name}\ndata: {json.dumps(payload)}\n\n"
        finally:
            bus.unsubscribe(queue)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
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
                status_code=HTTP_422,
                detail=f"Duplicate custom driver id '{profile.id}' in backup.",
            )
        seen_custom.add(profile.id)
        if driver_registry.has(profile.id):
            existing = driver_registry.get(profile.id)
            if not existing.custom or existing.tier != "yaml":
                raise HTTPException(
                    status_code=HTTP_422,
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
        raise map_execution_error(exc) from exc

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
        raise map_execution_error(exc) from exc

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
