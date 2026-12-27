from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import platform
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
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


_SESSION_COOKIE_NAME = "dieengs_session"
_SESSION_SHORT_TTL_S = 12 * 3600
_SESSION_REMEMBER_TTL_S = 30 * 86400
_AUTH_FAIL_LIMIT = 20
_AUTH_FAIL_WINDOW_S = 60.0
_AUTH_LIMITER_MAX_IPS = 2048
_MAX_SSE_SUBSCRIBERS = 32


class FailedAuthLimiter:
    """Memory-bounded per-IP sliding-window limiter for failed auth and webhook guesses."""

    def __init__(
        self,
        *,
        limit: int = _AUTH_FAIL_LIMIT,
        window_s: float = _AUTH_FAIL_WINDOW_S,
        max_ips: int = _AUTH_LIMITER_MAX_IPS,
    ) -> None:
        self.limit = max(1, int(limit))
        self.window_s = max(1.0, float(window_s))
        self.max_ips = max(16, int(max_ips))
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def _prune(self, ip: str, now: float) -> deque[float] | None:
        bucket = self._hits.get(ip)
        if bucket is None:
            return None
        cutoff = now - self.window_s
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if not bucket:
            self._hits.pop(ip, None)
            return None
        return bucket

    def is_blocked(self, ip: str) -> bool:
        bucket = self._prune(ip, time.monotonic())
        return bucket is not None and len(bucket) >= self.limit

    def record_failure(self, ip: str) -> None:
        now = time.monotonic()
        bucket = self._prune(ip, now)
        if bucket is None:
            bucket = deque()
            self._hits[ip] = bucket
            while len(self._hits) > self.max_ips:
                self._hits.popitem(last=False)
        else:
            self._hits.move_to_end(ip)
        bucket.append(now)


class EventBroadcaster:
    """Lightweight in-memory SSE event fan-out for live UI telemetry."""

    def __init__(self, *, max_subscribers: int = _MAX_SSE_SUBSCRIBERS) -> None:
        self.max_subscribers = max(1, int(max_subscribers))
        self._subscribers: set[asyncio.Queue[tuple[str, dict[str, Any]] | None]] = set()

    def subscribe(self) -> asyncio.Queue[tuple[str, dict[str, Any]] | None]:
        if len(self._subscribers) >= self.max_subscribers:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Too many live event streams open.",
            )
        q: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue(maxsize=64)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[tuple[str, dict[str, Any]] | None]) -> None:
        self._subscribers.discard(q)

    def publish(self, event: str, data: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait((event, data))
            except asyncio.QueueFull:
                pass

    def close_all(self) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        self._subscribers.clear()


def _client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return str(request.client.host)
    return "unknown"


def _is_https_request(request: Request) -> bool:
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    if forwarded == "https":
        return True
    return request.url.scheme == "https"


def _mint_session_cookie(api_key: str, *, ttl_s: int) -> str:
    exp = int(time.time()) + ttl_s
    payload = f"v1.{exp}"
    sig = hmac.new(api_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_session_cookie(cookie_val: str | None, api_key: str) -> bool:
    if not cookie_val:
        return False
    parts = cookie_val.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return False
    try:
        exp = int(parts[1])
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    payload = f"v1.{exp}"
    expected_sig = hmac.new(
        api_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return secrets.compare_digest(parts[2], expected_sig)


def _get_limiter(request: Request) -> FailedAuthLimiter:
    limiter: FailedAuthLimiter | None = getattr(request.app.state, "auth_limiter", None)
    if limiter is None:
        limiter = FailedAuthLimiter()
        request.app.state.auth_limiter = limiter
    return limiter


def _publish_event(request: Request, event: str, data: dict[str, Any]) -> None:
    bus: EventBroadcaster | None = getattr(request.app.state, "event_bus", None)
    if bus is not None:
        bus.publish(event, data)


async def require_api_key(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> None:
    """Check Bearer token or HttpOnly session cookie when DIEENGS_API_KEY is set."""
    expected_key: str | None = getattr(request.app.state.settings, "api_key", None)
    if not expected_key:
        return
    limiter = _get_limiter(request)
    ip = _client_ip(request)
    if limiter.is_blocked(ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed authentication attempts. Wait 60 seconds and try again.",
            headers={"Retry-After": str(int(limiter.window_s))},
        )
    if credentials is not None:
        if credentials.scheme.lower() == "bearer" and secrets.compare_digest(
            credentials.credentials, expected_key
        ):
            return
        limiter.record_failure(ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    cookie_val = request.cookies.get(_SESSION_COOKIE_NAME)
    if cookie_val:
        if _verify_session_cookie(cookie_val, expected_key):
            return
        limiter.record_failure(ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expired or invalid. Sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing Bearer token.",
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


class LoginRequest(BaseModel):
    """Exchange DIEENGS_API_KEY for an HttpOnly SameSite=Strict session cookie."""

    token: str = Field(..., min_length=1, max_length=256)
    remember: bool = False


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
    warm_hit: bool = False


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


_UI_CACHE: tuple[int, str, str] | None = None


def _load_ui_html() -> tuple[str, str]:
    global _UI_CACHE
    if not _UI_HTML_PATH.is_file():
        raise HTTPException(status_code=404, detail="Onboarding UI file not found.")
    mtime_ns = _UI_HTML_PATH.stat().st_mtime_ns
    if _UI_CACHE is not None and _UI_CACHE[0] == mtime_ns:
        return _UI_CACHE[1], _UI_CACHE[2]
    text = _UI_HTML_PATH.read_text(encoding="utf-8")
    etag = f'W/"{hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]}"'
    _UI_CACHE = (mtime_ns, text, etag)
    return text, etag


@router.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False)
async def onboarding_ui(request: Request) -> Response:
    html_text, etag = _load_ui_html()
    headers = {**_UI_SECURITY_HEADERS, "ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    if request.method == "HEAD":
        return Response(status_code=status.HTTP_200_OK, headers=headers, media_type="text/html; charset=utf-8")
    return HTMLResponse(html_text, headers=headers)


@router.get("/auth/status")
async def auth_status(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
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
    elif _verify_session_cookie(request.cookies.get(_SESSION_COOKIE_NAME), expected_key):
        authenticated = True
    return {"auth_required": True, "authenticated": authenticated}


@router.post("/auth/login", dependencies=[Depends(verify_same_origin)])
async def auth_login(body: LoginRequest, request: Request) -> JSONResponse:
    expected_key: str | None = getattr(request.app.state.settings, "api_key", None)
    if not expected_key:
        return JSONResponse({"status": "ok", "auth_required": False, "authenticated": True})
    limiter = _get_limiter(request)
    ip = _client_ip(request)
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
    ttl_s = _SESSION_REMEMBER_TTL_S if body.remember else _SESSION_SHORT_TTL_S
    cookie_val = _mint_session_cookie(expected_key, ttl_s=ttl_s)
    resp = JSONResponse(
        {"status": "ok", "auth_required": True, "authenticated": True, "remember": body.remember}
    )
    resp.set_cookie(
        key=_SESSION_COOKIE_NAME,
        value=cookie_val,
        max_age=_SESSION_REMEMBER_TTL_S if body.remember else None,
        httponly=True,
        samesite="strict",
        secure=_is_https_request(request),
        path="/",
    )
    return resp


@router.post("/auth/logout", dependencies=[Depends(verify_same_origin)])
async def auth_logout() -> JSONResponse:
    resp = JSONResponse({"status": "ok"})
    resp.delete_cookie(key=_SESSION_COOKIE_NAME, path="/", samesite="strict")
    return resp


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


async def _build_health_payload(request: Request) -> dict[str, Any]:
    ble_manager = request.app.state.ble_manager
    mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
    mdns = getattr(request.app.state, "mdns", None)
    settings = request.app.state.settings
    env_info = await _get_cached_ble_env()
    demo_mode = bool(getattr(settings, "demo_mode", False))
    ready = True if demo_mode else bool(env_info["dbus_ready"] and env_info.get("adapter_present", True))
    ble_stats = ble_manager.stats() if hasattr(ble_manager, "stats") else {}
    return {
        "status": "ok" if ready else "degraded",
        "version": getattr(request.app, "version", "0.1.7"),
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


@router.api_route("/health", methods=["GET", "HEAD"])
async def health(request: Request) -> Response:
    payload = await _build_health_payload(request)
    if request.method == "HEAD":
        return Response(status_code=status.HTTP_200_OK, media_type="application/json")
    return JSONResponse(payload)


def _enrich_scan_devices(request: Request, raw_devices: list[Any]) -> list[dict[str, Any]]:
    driver_registry = request.app.state.driver_registry
    existing_map = request.app.state.device_registry.mac_to_name_map()
    used_names = set(existing_map.values())
    enriched: list[dict[str, Any]] = []
    for dev in raw_devices:
        readings = decode_passive_readings(dev)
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
    return sort_scanned_devices(enriched)


@router.get("/bootstrap", dependencies=[Depends(require_api_key)])
async def bootstrap_state(request: Request) -> dict[str, Any]:
    """Return complete UI initial state in one round trip."""
    health_data = await _build_health_payload(request)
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
            sorted_devices = _enrich_scan_devices(request, scan_res.devices)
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
    env_info = await _get_cached_ble_env()
    health_data = await _build_health_payload(request)
    settings = request.app.state.settings
    report = {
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
    return report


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
    cached: bool = Query(default=False),
) -> dict[str, Any]:
    ble_manager = request.app.state.ble_manager
    if cached and adapter is None and hasattr(ble_manager, "get_cached_scan"):
        hit = ble_manager.get_cached_scan()
        if hit is not None:
            scan_res, age_s = hit
            sorted_devices = _enrich_scan_devices(request, scan_res.devices)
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
        raise _map_execution_error(exc) from exc

    sorted_devices = _enrich_scan_devices(request, result.devices)
    mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
    if mqtt_bridge is not None:
        for item in sorted_devices:
            if item["readings"]:
                await mqtt_bridge.publish_sensor_readings(item["mac"], item["readings"])
    _publish_event(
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
    limiter = _get_limiter(request)
    ip = _client_ip(request)
    if limiter.is_blocked(ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed webhook attempts. Wait 60 seconds and try again.",
            headers={"Retry-After": str(int(limiter.window_s))},
        )
    try:
        hook = request.app.state.device_registry.get_webhook(token)
    except UnknownDeviceError as exc:
        limiter.record_failure(ip)
        raise _map_execution_error(exc) from exc
    try:
        resolved, result = await request.app.state.device_registry.trigger(
            request.app.state.ble_manager,
            hook.device,
            hook.command,
            hook.params or None,
        )
    except Exception as exc:
        raise _map_execution_error(exc) from exc
    _publish_event(
        request,
        "command",
        {
            "device": resolved.name,
            "command": hook.command,
            "duration_ms": result.duration_ms,
            "warm_hit": bool(getattr(result, "warm_hit", False)),
        },
    )
    return CommandResponse(
        mac=result.mac,
        device=resolved.name,
        driver=resolved.entry.driver,
        command=hook.command,
        payloads_hex=result.payloads_hex,
        steps_executed=result.steps_executed,
        attempts=result.attempts,
        duration_ms=result.duration_ms,
        warm_hit=bool(getattr(result, "warm_hit", False)),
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
        raise _map_execution_error(exc) from exc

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

    warm_hit = bool(getattr(result, "warm_hit", False))
    _publish_event(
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
