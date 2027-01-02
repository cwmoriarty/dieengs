from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections import OrderedDict, deque
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from core.automation import SceneEntry, ScheduleEntry, WebhookEntry
from core.ble_manager import (
    BLEError,
    BLEQueueFullError,
    BLETimeoutError,
)
from core.homekit_ble import HomeKitNotPairedError
from core.registry import (
    DeviceEntry,
    DuplicateDeviceError,
    UnknownDeviceError,
)
from drivers.base import (
    DriverError,
    DriverLoadError,
    InvalidCommandParamsError,
    UnknownCommandError,
    UnknownDriverError,
)
from drivers.schema import YamlDriverProfile

logger = logging.getLogger(__name__)
bearer_scheme = HTTPBearer(auto_error=False)
HTTP_422 = getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422)
SAFE_TEST_COMMANDS = ("press", "stop", "pause", "on", "alert_mild")

SESSION_COOKIE_NAME = "dieengs_session"
SESSION_SHORT_TTL_S = 12 * 3600
SESSION_REMEMBER_TTL_S = 30 * 86400
AUTH_FAIL_LIMIT = 20
AUTH_FAIL_WINDOW_S = 60.0
AUTH_LIMITER_MAX_IPS = 2048
MAX_SSE_SUBSCRIBERS = 32


class FailedAuthLimiter:
    """Memory-bounded per-IP sliding-window limiter for failed auth and webhook guesses."""

    def __init__(
        self,
        *,
        limit: int = AUTH_FAIL_LIMIT,
        window_s: float = AUTH_FAIL_WINDOW_S,
        max_ips: int = AUTH_LIMITER_MAX_IPS,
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

    def __init__(self, *, max_subscribers: int = MAX_SSE_SUBSCRIBERS) -> None:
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


def client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return str(request.client.host)
    return "unknown"


def is_https_request(request: Request) -> bool:
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    if forwarded == "https":
        return True
    return request.url.scheme == "https"


def mint_session_cookie(api_key: str, *, ttl_s: int) -> str:
    exp = int(time.time()) + ttl_s
    payload = f"v1.{exp}"
    sig = hmac.new(api_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session_cookie(cookie_val: str | None, api_key: str) -> bool:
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


def get_limiter(request: Request) -> FailedAuthLimiter:
    limiter: FailedAuthLimiter | None = getattr(request.app.state, "auth_limiter", None)
    if limiter is None:
        limiter = FailedAuthLimiter()
        request.app.state.auth_limiter = limiter
    return limiter


def publish_event(request: Request, event: str, data: dict[str, Any]) -> None:
    bus: EventBroadcaster | None = getattr(request.app.state, "event_bus", None)
    if bus is not None:
        bus.publish(event, data)


async def require_api_key(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> None:
    """Check Bearer token or HttpOnly session cookie when DIEENGS_API_KEY is set."""
    expected_key: str | None = getattr(request.app.state.settings, "api_key", None)
    if not expected_key:
        return
    limiter = get_limiter(request)
    ip = client_ip(request)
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
    cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_val:
        if verify_session_cookie(cookie_val, expected_key):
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
    params: dict[str, Any] | None = Field(default=None)
    adapter: str | None = Field(default=None)


class ListenNotifyRequest(BaseModel):
    """Subscribe to notifications from a GATT characteristic, optionally after a probe write."""

    characteristic_uuid: str
    duration: float = Field(default=5.0, ge=0.2, le=15.0)
    write_uuid: str | None = None
    write_payload_hex: str | None = None
    response: bool = False


class ReadCharRequest(BaseModel):
    """Read a single GATT characteristic value during guided discovery."""

    characteristic_uuid: str


class SaveSceneRequest(SceneEntry):
    name: str


class SaveScheduleRequest(ScheduleEntry):
    id: str


class ToggleScheduleRequest(BaseModel):
    enabled: bool


class BackupImportRequest(BaseModel):
    """Restore devices, automations, and custom YAML drivers from an exported backup."""

    replace: bool = False
    devices: dict[str, DeviceEntry] = Field(default_factory=dict)
    webhooks: dict[str, WebhookEntry] = Field(default_factory=dict)
    scenes: dict[str, SceneEntry] = Field(default_factory=dict)
    schedules: dict[str, ScheduleEntry] = Field(default_factory=dict)
    custom_drivers: list[YamlDriverProfile] = Field(default_factory=list)


class HomeKitPairRequest(BaseModel):
    """Pair a HomeKit BLE accessory using its 8-digit HomeKit setup code."""

    mac: str = Field(..., description="BLE MAC address or CoreBluetooth UUID")
    setup_code: str = Field(..., description="8-digit HomeKit code (XXX-XX-XXX or 8 digits)")
    name: str | None = Field(default=None, description="Optional friendly name to save in devices.yaml")
    description: str = Field(default="")
    driver: str = Field(default="homekit_ble_lock", description="homekit_ble_lock or homekit_ble_accessory")
    timeout: float = Field(default=15.0, ge=2.0, le=45.0)


class LoginRequest(BaseModel):
    """Exchange an API key for an HttpOnly browser session cookie."""

    token: str = Field(..., min_length=1, max_length=256)
    remember: bool = Field(default=False)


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


async def parse_optional_params(request: Request) -> dict[str, Any] | None:
    """Accept empty body, flat JSON param dict, or {'params': {...}}."""
    raw = await request.body()
    if not raw or not raw.strip():
        return None
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type and content_type != "application/json":
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="JSON request body must use Content-Type: application/json.",
        )
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid JSON request body: {exc}",
        ) from exc

    if not isinstance(parsed, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Command body must be a JSON object.",
        )
    if "params" in parsed and len(parsed) == 1:
        nested = parsed["params"]
        if nested is None:
            return None
        if not isinstance(nested, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="'params' must be a JSON object.",
            )
        return nested
    return parsed


def map_execution_error(exc: Exception) -> HTTPException:
    if isinstance(exc, DuplicateDeviceError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, (UnknownDeviceError, UnknownDriverError, UnknownCommandError)):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, HomeKitNotPairedError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, (InvalidCommandParamsError, DriverLoadError, DriverError, ValueError)):
        return HTTPException(status_code=HTTP_422, detail=str(exc))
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


def pick_default_test_command(commands: dict[str, Any]) -> str:
    for preferred in SAFE_TEST_COMMANDS:
        if preferred in commands and not commands[preferred].params:
            return preferred
    for cmd_name, cmd_desc in commands.items():
        if not cmd_desc.params:
            return cmd_name
    return next(iter(commands.keys()))
