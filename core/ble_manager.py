from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import sys
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

try:
    import bleak
    from bleak.exc import BleakDeviceNotFoundError, BleakError
except ImportError:  # pragma: no cover - FreeBSD / OPNsense uses Bumble backend
    bleak = None  # type: ignore[assignment]

    class BleakError(Exception):  # type: ignore[no-redef]
        """Fallback BLE transport error when Bleak is not installed."""

    class BleakDeviceNotFoundError(BleakError):  # type: ignore[no-redef]
        """Fallback device-not-found error when Bleak is not installed."""

from core.bumble_backend import (
    BumbleBLEBackend,
    inspect_freebsd_usb_environment,
    is_bumble_transport,
)

logger = logging.getLogger(__name__)

_MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}$")
_SHORT_UUID_RE = re.compile(r"^[0-9A-Fa-f]{4}([0-9A-Fa-f]{4})?$")
_ADAPTER_BLUEZ_RE = re.compile(r"^hci[0-9]{1,3}$")
_ADAPTER_BUMBLE_RE = re.compile(r"^(usb|pyusb):([0-9]{1,3}|[0-9A-Fa-f]{4}:[0-9A-Fa-f]{4})$")
_BT_BASE_UUID_SUFFIX = "-0000-1000-8000-00805f9b34fb"
_MS_PER_SECOND = 1000
_HOST_DBUS_SOCKET = Path("/run/host-dbus/system_bus_socket")
_DEFAULT_DBUS_SOCKET = Path("/run/dbus/system_bus_socket")
_PROC_UID_MAP = Path("/proc/self/uid_map")
_SYS_BLUETOOTH = Path("/sys/class/bluetooth")


class BLEError(Exception):
    """Base error for BLE transport failures."""


class BLETimeoutError(BLEError):
    """BLE connection, GATT write, or device lookup timed out."""


class BLEConnectionError(BLEError):
    """BLE connection could not be established."""


class BLEWriteError(BLEError):
    """GATT characteristic write failed."""


class BLEQueueFullError(BLEError):
    """Raised when too many BLE operations are already queued."""


MAX_PAYLOAD_BYTES = 512
MAX_QUEUE_DEPTH = 64
MAX_NOTIFY_PACKETS = 200


def validate_ble_adapter(adapter: str | None) -> str | None:
    """Allowlist BLE adapter names (BlueZ hciN or Bumble usb:N / usb:VID:PID)."""
    if adapter is None:
        return None
    cleaned = adapter.strip()
    if not cleaned:
        return None
    if _ADAPTER_BLUEZ_RE.match(cleaned) or _ADAPTER_BUMBLE_RE.match(cleaned):
        return cleaned
    raise ValueError(
        f"Invalid BLE adapter '{adapter}'. Use 'hci0' (Linux BlueZ) or 'usb:0' / 'usb:VID:PID' (OPNsense/Bumble)."
    )


def normalize_mac(address: str) -> str:
    """Validate and normalize a BLE MAC address or CoreBluetooth UUID."""
    cleaned = address.strip()
    if _MAC_RE.match(cleaned):
        return cleaned.replace("-", ":").upper()
    try:
        return str(uuid.UUID(cleaned)).upper()
    except ValueError as exc:
        raise ValueError(
            f"Invalid BLE address '{address}'. Use AA:BB:CC:DD:EE:FF or a UUID."
        ) from exc


def normalize_uuid(raw_uuid: str) -> str:
    """Validate and normalize a 16-bit, 32-bit, or 128-bit GATT UUID."""
    cleaned = raw_uuid.strip()
    if _SHORT_UUID_RE.match(cleaned):
        return f"{cleaned.lower().zfill(8)}{_BT_BASE_UUID_SUFFIX}"
    try:
        return str(uuid.UUID(cleaned))
    except ValueError as exc:
        raise ValueError(f"Invalid GATT characteristic UUID '{raw_uuid}'.") from exc


def parse_hex_payload(payload_hex: str) -> bytes:
    """Parse a hex string (with optional spaces, colons, dashes, or 0x prefix)."""
    cleaned = payload_hex.strip().replace(" ", "").replace(":", "").replace("-", "")
    if cleaned.lower().startswith("0x"):
        cleaned = cleaned[2:]
    if not cleaned:
        raise ValueError("payload_hex must not be empty.")
    try:
        data = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid hex payload '{payload_hex}': {exc}") from exc
    if len(data) > MAX_PAYLOAD_BYTES:
        raise ValueError(f"Hex payload exceeds {MAX_PAYLOAD_BYTES}-byte GATT safety limit.")
    return data


def resolve_host_uid(euid: int, uid_map_text: str) -> int:
    """Map an in-container UID to its outside host UID using /proc/self/uid_map."""
    for raw_line in uid_map_text.splitlines():
        parts = raw_line.split()
        if len(parts) != 3 or not all(part.isdigit() for part in parts):
            continue
        ns_start, host_start, length = int(parts[0]), int(parts[1]), int(parts[2])
        if ns_start <= euid < ns_start + length:
            return host_start + (euid - ns_start)
    return euid


def _extract_dbus_socket_path(bus_address: str | None, *, host_socket: Path, default_socket: Path) -> Path:
    if bus_address:
        for part in bus_address.split(";"):
            if part.startswith("unix:"):
                for kv in part[5:].split(","):
                    if kv.startswith("path="):
                        return Path(kv[5:])
    if host_socket.exists():
        return host_socket
    return default_socket


def configure_lxc_dbus_env(
    *,
    platform_name: str | None = None,
    euid: int | None = None,
    uid_map_path: Path = _PROC_UID_MAP,
    host_socket: Path = _HOST_DBUS_SOCKET,
) -> dict[str, str]:
    """Auto-configure DBUS_SYSTEM_BUS_ADDRESS and BLEAK_DBUS_AUTH_UID inside Linux LXCs."""
    applied: dict[str, str] = {}
    if (platform_name or sys.platform) != "linux":
        return applied

    if "DBUS_SYSTEM_BUS_ADDRESS" not in os.environ and host_socket.exists():
        addr = f"unix:path={host_socket}"
        os.environ["DBUS_SYSTEM_BUS_ADDRESS"] = addr
        applied["DBUS_SYSTEM_BUS_ADDRESS"] = addr

    if "BLEAK_DBUS_AUTH_UID" not in os.environ and uid_map_path.is_file():
        current_euid = os.geteuid() if euid is None else euid
        try:
            host_uid = resolve_host_uid(current_euid, uid_map_path.read_text(encoding="utf-8"))
        except OSError:
            host_uid = current_euid
        if host_uid != current_euid:
            os.environ["BLEAK_DBUS_AUTH_UID"] = str(host_uid)
            applied["BLEAK_DBUS_AUTH_UID"] = str(host_uid)

    return applied


def inspect_ble_environment(
    *,
    platform_name: str | None = None,
    euid: int | None = None,
    uid_map_path: Path = _PROC_UID_MAP,
    host_socket: Path = _HOST_DBUS_SOCKET,
    default_socket: Path = _DEFAULT_DBUS_SOCKET,
    sys_bluetooth: Path = _SYS_BLUETOOTH,
    configure_env: bool = True,
) -> dict[str, Any]:
    """Inspect D-Bus socket, user-namespace UID mapping, and visible BLE controllers."""
    plat = platform_name or sys.platform
    if plat.startswith("freebsd"):
        return inspect_freebsd_usb_environment(adapter=os.getenv("DIEENGS_BLE_ADAPTER"))
    if plat != "linux":
        return {
            "platform": plat,
            "backend": "bleak",
            "dbus_ready": True,
            "adapter_present": True,
            "dbus_socket": None,
            "unprivileged_lxc": False,
            "host_uid": None,
            "bleak_dbus_auth_uid": os.getenv("BLEAK_DBUS_AUTH_UID"),
            "controllers": [],
        }

    if configure_env:
        configure_lxc_dbus_env(
            platform_name=plat,
            euid=euid,
            uid_map_path=uid_map_path,
            host_socket=host_socket,
        )
    socket_path = _extract_dbus_socket_path(
        os.getenv("DBUS_SYSTEM_BUS_ADDRESS"),
        host_socket=host_socket,
        default_socket=default_socket,
    )
    current_euid = os.geteuid() if euid is None else euid
    host_uid = current_euid
    if uid_map_path.is_file():
        try:
            host_uid = resolve_host_uid(current_euid, uid_map_path.read_text(encoding="utf-8"))
        except OSError:
            host_uid = current_euid

    controllers: list[str] = []
    if sys_bluetooth.is_dir():
        controllers = sorted(p.name for p in sys_bluetooth.iterdir() if p.name.startswith("hci"))
    uses_host_dbus = socket_path == host_socket
    adapter_present = socket_path.exists() and (uses_host_dbus or not sys_bluetooth.is_dir() or bool(controllers))

    return {
        "platform": plat,
        "dbus_ready": socket_path.exists(),
        "adapter_present": adapter_present,
        "dbus_socket": str(socket_path),
        "unprivileged_lxc": host_uid != current_euid,
        "host_uid": host_uid,
        "bleak_dbus_auth_uid": os.getenv("BLEAK_DBUS_AUTH_UID"),
        "controllers": controllers,
    }


@dataclass(frozen=True)
class BleExecutionOptions:
    """Per-command BLE transport overrides."""

    adapter: str | None = None
    connect_timeout: float | None = None
    retries: int | None = None


@dataclass(frozen=True)
class GattWriteStep:
    """Single GATT write executed inside a serialized BLE connection."""

    characteristic_uuid: str
    payload: bytes
    response: bool = False
    delay_before: float = 0.0
    delay_after: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "characteristic_uuid", normalize_uuid(self.characteristic_uuid))
        if not self.payload:
            raise ValueError("GattWriteStep payload must not be empty.")

    @property
    def payload_hex(self) -> str:
        return self.payload.hex()


@dataclass(frozen=True)
class BleExecutionResult:
    mac: str
    steps_executed: int
    attempts: int
    duration_ms: float
    payloads_hex: list[str]
    warm_hit: bool = False


@dataclass
class _WarmLink:
    mac: str
    adapter: str | None
    client: Any
    target_uuids: set[str] | None
    last_used: float
    idle_handle: asyncio.TimerHandle | None = None


_BLEAK_DEVICE_CACHE_TTL_S = 60.0
_BLEAK_DEVICE_CACHE_MAX = 256


@dataclass(frozen=True)
class DiscoveredDevice:
    mac: str
    name: str | None
    rssi: int | None
    service_uuids: list[str]
    manufacturer_ids: list[int]
    service_data: dict[str, str] = field(default_factory=dict)
    manufacturer_data: dict[int, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BleScanResult:
    devices: list[DiscoveredDevice]
    duration_ms: float


@dataclass(order=True)
class _QueuedTask:
    priority: int
    sequence: int
    future: asyncio.Future[Any] | None = field(compare=False)
    runner: Callable[[], Awaitable[Any]] | None = field(compare=False)
    counted_write: bool = field(default=False, compare=False)
    running: bool = field(default=False, compare=False)
    shutdown: bool = field(default=False, compare=False)


def _normalize_service_data(raw_sd: Any) -> dict[str, str]:
    if not isinstance(raw_sd, dict):
        return {}
    out: dict[str, str] = {}
    for raw_uuid, raw_bytes in raw_sd.items():
        try:
            key = normalize_uuid(str(raw_uuid))
        except ValueError:
            key = str(raw_uuid).lower()
        if isinstance(raw_bytes, (bytes, bytearray)):
            out[key] = bytes(raw_bytes).hex()
        elif isinstance(raw_bytes, str):
            out[key] = raw_bytes.lower()
    return out


def _merge_discovered_devices(
    prev: DiscoveredDevice | None,
    new: DiscoveredDevice,
) -> DiscoveredDevice:
    if prev is None:
        return new
    merged_sd = dict(prev.service_data)
    merged_sd.update(new.service_data)
    merged_mfg = dict(prev.manufacturer_data)
    merged_mfg.update(new.manufacturer_data)
    return DiscoveredDevice(
        mac=new.mac,
        name=new.name or prev.name,
        rssi=new.rssi if new.rssi is not None else prev.rssi,
        service_uuids=sorted(set(prev.service_uuids) | set(new.service_uuids)),
        manufacturer_ids=sorted(set(prev.manufacturer_ids) | set(new.manufacturer_ids)),
        service_data=merged_sd,
        manufacturer_data=merged_mfg,
    )


def _record_device(
    discovered: dict[str, DiscoveredDevice],
    device: Any,
    adv_data: Any,
) -> None:
    address = getattr(device, "address", None)
    if not address:
        return
    normalized = address.upper()
    rssi = getattr(adv_data, "rssi", None)
    if rssi is None:
        rssi = getattr(device, "rssi", None)
    local_name = getattr(adv_data, "local_name", None) or getattr(device, "name", None)
    raw_uuids = list(getattr(adv_data, "service_uuids", []) or [])
    service_uuids: list[str] = []
    for u in raw_uuids:
        try:
            service_uuids.append(normalize_uuid(str(u)))
        except ValueError:
            service_uuids.append(str(u).lower())
    mfg_raw = getattr(adv_data, "manufacturer_data", None) or {}
    mfg_data: dict[int, str] = {}
    for raw_k, raw_v in mfg_raw.items():
        if isinstance(raw_v, (bytes, bytearray)):
            mfg_data[int(raw_k)] = bytes(raw_v).hex()
        elif isinstance(raw_v, str):
            mfg_data[int(raw_k)] = raw_v.lower()
    service_data = _normalize_service_data(getattr(adv_data, "service_data", None))
    fresh = DiscoveredDevice(
        mac=normalized,
        name=local_name,
        rssi=rssi,
        service_uuids=sorted(set(service_uuids)),
        manufacturer_ids=sorted(int(k) for k in mfg_raw.keys()),
        service_data=service_data,
        manufacturer_data=mfg_data,
    )
    discovered[normalized] = _merge_discovered_devices(discovered.get(normalized), fresh)


def _collect_fallback_devices(scanner: Any, discovered: dict[str, DiscoveredDevice]) -> None:
    fallback_map = getattr(scanner, "discovered_devices_and_advertisement_data", None)
    if not isinstance(fallback_map, dict):
        return
    for entry in fallback_map.values():
        if isinstance(entry, tuple) and len(entry) == 2:
            _record_device(discovered, entry[0], entry[1])


def _map_ble_error(exc: Exception, mac: str, timeout_s: float, *, connected: bool) -> BLEError:
    if isinstance(exc, BLEError):
        return exc
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return BLETimeoutError(f"BLE operation timed out for {mac} after {timeout_s:.1f}s")
    if isinstance(exc, BleakDeviceNotFoundError):
        return BLETimeoutError(f"BLE device {mac} not found or out of range: {exc}")
    if connected:
        return BLEWriteError(f"BLE GATT operation failed for {mac}: {exc}")
    return BLEConnectionError(f"BLE connection failed for {mac}: {exc}")


class BLEManager:
    """Single-worker queue for BlueZ BLE connections, writes, and scans.

    BlueZ rejects overlapping GATT and scan calls with ``org.bluez.Error.InProgress``.
    Writes run at priority 0 and scans at priority 1. If a write arrives while a scan
    is running, the scan stops before the GATT connection starts.
    """

    def __init__(
        self,
        *,
        adapter: str | None = None,
        backend: str = "auto",
        connect_timeout: float = 10.0,
        write_timeout: float = 5.0,
        scan_timeout: float = 5.0,
        retries: int = 2,
        retry_backoff: float = 0.5,
        keepalive_seconds: float = 0.0,
        max_warm_connections: int = 4,
        max_queue_size: int = MAX_QUEUE_DEPTH,
        client_factory: Callable[..., Any] | None = None,
        scanner_factory: Callable[..., Any] | None = None,
        bumble_backend: BumbleBLEBackend | None = None,
        on_stats_change: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.adapter = adapter
        self.backend = (backend or "auto").strip().lower()
        self.connect_timeout = connect_timeout
        self.write_timeout = write_timeout
        self.scan_timeout = scan_timeout
        self.retries = max(0, retries)
        self.retry_backoff = max(0.0, retry_backoff)
        self.keepalive_seconds = max(0.0, float(keepalive_seconds))
        self.max_warm_connections = max(1, int(max_warm_connections))
        self.max_queue_size = max(1, max_queue_size)
        self._on_stats_change = on_stats_change
        self._bumble_backend = bumble_backend
        use_bumble = (
            bumble_backend is not None
            or self.backend == "bumble"
            or (
                self.backend == "auto"
                and (
                    sys.platform.startswith("freebsd")
                    or is_bumble_transport(adapter)
                    or bleak is None
                )
            )
        )
        if use_bumble and client_factory is None and scanner_factory is None:
            if self._bumble_backend is None:
                self._bumble_backend = BumbleBLEBackend(transport_spec=adapter or "usb:0")
            self._client_factory = self._bumble_backend.client_factory
            self._scanner_factory = self._bumble_backend.scanner_factory
        else:
            self._client_factory = client_factory
            self._scanner_factory = scanner_factory

        self._queue: asyncio.PriorityQueue[_QueuedTask] = asyncio.PriorityQueue()
        self._sequence = 0
        self._worker_task: asyncio.Task[None] | None = None
        self._pending_writes = 0
        self._pause_scan_event = asyncio.Event()
        self._writes_clear = asyncio.Event()
        self._writes_clear.set()
        self._is_scanning = False
        self._scan_pause_count = 0
        self._inflight_scans: dict[str | None, asyncio.Task[BleScanResult]] = {}
        self._warm_pool: OrderedDict[tuple[str, str | None], _WarmLink] = OrderedDict()
        self._bleak_devices: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._last_scan: tuple[float, BleScanResult] | None = None
        self._warm_hits = 0
        self._cold_connects = 0
        self._warm_ms_total = 0.0
        self._cold_ms_total = 0.0
        self._started_at = time.monotonic()

    @property
    def queue_depth(self) -> int:
        return self._queue.qsize()

    @property
    def is_scanning(self) -> bool:
        return self._is_scanning

    @property
    def scan_pause_count(self) -> int:
        return self._scan_pause_count

    @property
    def bumble_backend(self) -> BumbleBLEBackend | None:
        return self._bumble_backend

    def get_cached_scan(self) -> tuple[BleScanResult, float] | None:
        """Return (last_scan_result, age_seconds) if a recent scan exists."""
        if self._last_scan is None:
            return None
        ts, result = self._last_scan
        return result, max(0.0, round(time.monotonic() - ts, 2))

    def stats(self) -> dict[str, Any]:
        """Return live BLE connection-pool and latency telemetry."""
        # Prune any links whose peripheral dropped asynchronously while idle
        dead_keys = [
            key
            for key, link in self._warm_pool.items()
            if not getattr(link.client, "is_connected", False)
        ]
        for key in dead_keys:
            dead = self._warm_pool.pop(key, None)
            if dead is not None:
                self._cancel_idle_handle(dead)

        warm_avg = round(self._warm_ms_total / self._warm_hits, 2) if self._warm_hits else None
        cold_avg = (
            round(self._cold_ms_total / self._cold_connects, 2) if self._cold_connects else None
        )
        speedup = (
            round(cold_avg / warm_avg, 1)
            if (warm_avg is not None and cold_avg is not None and warm_avg > 0)
            else None
        )
        return {
            "keepalive_seconds": self.keepalive_seconds,
            "max_warm_connections": self.max_warm_connections,
            "active_warm_links": len(self._warm_pool),
            "warm_macs": [k[0] for k in self._warm_pool.keys()],
            "warm_hits": self._warm_hits,
            "cold_connects": self._cold_connects,
            "warm_avg_ms": warm_avg,
            "cold_avg_ms": cold_avg,
            "speedup_ratio": speedup,
            "cached_ble_devices": len(self._bleak_devices),
            "last_scan_age_s": (
                round(time.monotonic() - self._last_scan[0], 1) if self._last_scan else None
            ),
            "uptime_s": round(time.monotonic() - self._started_at, 1),
        }

    async def start(self) -> None:
        configure_lxc_dbus_env()
        if self._worker_task is not None and not self._worker_task.done():
            return
        if self._pending_writes == 0:
            self._pause_scan_event.clear()
            self._writes_clear.set()
        self._worker_task = asyncio.create_task(self._worker_loop(), name="dieengs-ble-worker")

    async def stop(self) -> None:
        if self._worker_task is None:
            return
        self._pause_scan_event.set()
        if not self._worker_task.done():
            sentinel = _QueuedTask(
                priority=-1,
                sequence=-1,
                future=None,
                runner=None,
                shutdown=True,
            )
            await self._queue.put(sentinel)
            try:
                await asyncio.wait_for(self._worker_task, timeout=5.0)
            except TimeoutError:
                self._worker_task.cancel()
                await asyncio.gather(self._worker_task, return_exceptions=True)
        self._worker_task = None
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if not item.shutdown:
                self._release_write_slot(item)
                if item.future is not None and not item.future.done():
                    item.future.cancel()
            self._queue.task_done()
        await self._evict_all_warm()
        if self._bumble_backend is not None:
            await self._bumble_backend.close()

    async def write_raw(
        self,
        mac: str,
        characteristic_uuid: str,
        payload: bytes,
        *,
        response: bool = False,
        options: BleExecutionOptions | None = None,
    ) -> BleExecutionResult:
        step = GattWriteStep(
            characteristic_uuid=characteristic_uuid,
            payload=payload,
            response=response,
        )
        return await self.execute_steps(mac, [step], options=options)

    async def execute_steps(
        self,
        mac: str,
        steps: list[GattWriteStep],
        *,
        options: BleExecutionOptions | None = None,
    ) -> BleExecutionResult:
        if not steps:
            raise ValueError("At least one GATT write step is required.")
        normalized_mac = normalize_mac(mac)

        async def _session(client: Any, attempt: int, started: float) -> BleExecutionResult:
            await self._write_steps(client, normalized_mac, steps)
            duration_ms = round((time.perf_counter() - started) * _MS_PER_SECOND, 2)
            return BleExecutionResult(
                mac=normalized_mac,
                steps_executed=len(steps),
                attempts=attempt,
                duration_ms=duration_ms,
                payloads_hex=[s.payload_hex for s in steps],
            )

        target_uuids = {s.characteristic_uuid for s in steps}
        return await self._enqueue(
            priority=0,
            is_write=True,
            runner=lambda: self._execute_with_retries(
                normalized_mac, _session, options, target_uuids=target_uuids
            ),
        )

    async def run_custom_session(
        self,
        mac: str,
        session_fn: Callable[[Any], Awaitable[Any]],
        *,
        options: BleExecutionOptions | None = None,
    ) -> Any:
        normalized_mac = normalize_mac(mac)

        async def _session(client: Any, _attempt: int, _started: float) -> Any:
            return await session_fn(client)

        return await self._enqueue(
            priority=0,
            is_write=True,
            runner=lambda: self._execute_with_retries(
                normalized_mac, _session, options, allow_pool=False
            ),
        )

    async def run_exclusive(
        self,
        runner: Callable[[], Awaitable[Any]],
    ) -> Any:
        """Run an arbitrary BLE coroutine exclusively on the serialized worker queue.

        Pauses any active BLE scan and drains warm connections so protocols with
        their own Bleak connection lifecycle (such as HAP-BLE) never collide.
        """
        async def _exclusive() -> Any:
            await self._evict_all_warm()
            return await runner()

        return await self._enqueue(
            priority=0,
            is_write=True,
            runner=_exclusive,
        )

    async def inspect_gatt(
        self,
        mac: str,
        *,
        options: BleExecutionOptions | None = None,
    ) -> dict[str, Any]:
        """Connect and enumerate GATT services and writable characteristics."""
        normalized_mac = normalize_mac(mac)

        async def _inspect(client: Any, attempt: int, started: float) -> dict[str, Any]:
            services_out: list[dict[str, Any]] = []
            writable_chars: list[dict[str, Any]] = []
            notify_chars: list[dict[str, Any]] = []
            for svc in getattr(client, "services", []) or []:
                chars_out: list[dict[str, Any]] = []
                for ch in getattr(svc, "characteristics", []) or []:
                    props = sorted(str(p) for p in (getattr(ch, "properties", []) or []))
                    writable = "write" in props or "write-without-response" in props
                    notifiable = "notify" in props or "indicate" in props
                    char_info = {
                        "uuid": str(ch.uuid),
                        "service_uuid": str(svc.uuid),
                        "description": getattr(ch, "description", "") or "",
                        "properties": props,
                        "writable": writable,
                        "notifiable": notifiable,
                        "write_with_response": "write" in props and "write-without-response" not in props,
                    }
                    if writable:
                        writable_chars.append(char_info)
                    if notifiable:
                        notify_chars.append(char_info)
                    chars_out.append(char_info)
                services_out.append(
                    {
                        "uuid": str(svc.uuid),
                        "description": getattr(svc, "description", "") or "",
                        "characteristics": chars_out,
                    }
                )
            duration_ms = round((time.perf_counter() - started) * _MS_PER_SECOND, 2)
            return {
                "mac": normalized_mac,
                "services": services_out,
                "writable_characteristics": writable_chars,
                "notify_characteristics": notify_chars,
                "writable_count": len(writable_chars),
                "notify_count": len(notify_chars),
                "attempts": attempt,
                "duration_ms": duration_ms,
            }

        return await self._enqueue(
            priority=0,
            is_write=True,
            runner=lambda: self._execute_with_retries(
                normalized_mac, _inspect, options, allow_pool=False
            ),
        )

    async def read_battery(
        self,
        mac: str,
        *,
        options: BleExecutionOptions | None = None,
    ) -> dict[str, Any]:
        """Read standard GATT Battery Level (0x2A19) through the serialized queue."""
        normalized_mac = normalize_mac(mac)
        battery_uuid = normalize_uuid("2a19")

        async def _read(client: Any, attempt: int, started: float) -> dict[str, Any]:
            level: int | None = None
            try:
                raw = await asyncio.wait_for(
                    client.read_gatt_char(battery_uuid),
                    timeout=self.write_timeout,
                )
                if raw:
                    parsed = int(raw[0])
                    if 0 <= parsed <= 100:
                        level = parsed
            except (BleakError, KeyError, RuntimeError, OSError):
                level = None
            duration_ms = round((time.perf_counter() - started) * _MS_PER_SECOND, 2)
            return {
                "mac": normalized_mac,
                "battery_pct": level,
                "attempts": attempt,
                "duration_ms": duration_ms,
            }

        return await self._enqueue(
            priority=0,
            is_write=True,
            runner=lambda: self._execute_with_retries(
                normalized_mac, _read, options, target_uuids={battery_uuid}
            ),
        )

    async def listen_notifications(
        self,
        mac: str,
        characteristic_uuid: str,
        *,
        duration: float = 5.0,
        write_uuid: str | None = None,
        write_payload: bytes | None = None,
        response: bool = False,
        options: BleExecutionOptions | None = None,
    ) -> dict[str, Any]:
        """Subscribe to a GATT notify/indicate characteristic and capture live packets."""
        if bool(write_uuid) != bool(write_payload):
            raise ValueError("Provide both write_uuid and write_payload_hex, or omit both.")
        normalized_mac = normalize_mac(mac)
        notify_uuid = normalize_uuid(characteristic_uuid)
        probe_uuid = normalize_uuid(write_uuid) if write_uuid else None
        listen_s = max(0.2, min(float(duration), 15.0))

        async def _listen(client: Any, attempt: int, started: float) -> dict[str, Any]:
            packets: list[dict[str, Any]] = []
            truncated = False

            def _on_notify(_sender: Any, data: bytearray) -> None:
                nonlocal truncated
                if len(packets) >= MAX_NOTIFY_PACKETS:
                    truncated = True
                    return
                packets.append(
                    {
                        "offset_ms": round((time.perf_counter() - started) * _MS_PER_SECOND, 1),
                        "payload_hex": bytes(data).hex(),
                    }
                )

            await asyncio.wait_for(
                client.start_notify(notify_uuid, _on_notify),
                timeout=self.write_timeout,
            )
            try:
                if probe_uuid and write_payload:
                    await asyncio.wait_for(
                        client.write_gatt_char(probe_uuid, write_payload, response=response),
                        timeout=self.write_timeout,
                    )
                await asyncio.sleep(listen_s)
            finally:
                try:
                    await asyncio.wait_for(client.stop_notify(notify_uuid), timeout=2.0)
                except (BleakError, TimeoutError, OSError):
                    logger.debug("stop_notify cleanup skipped for %s", normalized_mac)

            duration_ms = round((time.perf_counter() - started) * _MS_PER_SECOND, 2)
            return {
                "mac": normalized_mac,
                "characteristic_uuid": notify_uuid,
                "packets": packets,
                "count": len(packets),
                "truncated": truncated,
                "attempts": attempt,
                "duration_ms": duration_ms,
            }

        listen_targets = {notify_uuid}
        if probe_uuid:
            listen_targets.add(probe_uuid)
        return await self._enqueue(
            priority=0,
            is_write=True,
            runner=lambda: self._execute_with_retries(
                normalized_mac, _listen, options, target_uuids=listen_targets, allow_pool=False
            ),
        )

    async def scan(
        self,
        *,
        timeout: float | None = None,
        adapter: str | None = None,
    ) -> BleScanResult:
        effective_adapter = validate_ble_adapter(adapter) or self.adapter
        existing = self._inflight_scans.get(effective_adapter)
        if existing is not None and not existing.done():
            return await asyncio.shield(existing)

        task = asyncio.create_task(
            self._run_bounded_scan(timeout=timeout, effective_adapter=effective_adapter)
        )
        self._inflight_scans[effective_adapter] = task

        def _cleanup_scan(done_task: asyncio.Task[BleScanResult]) -> None:
            if self._inflight_scans.get(effective_adapter) is done_task:
                self._inflight_scans.pop(effective_adapter, None)
            if not done_task.cancelled():
                try:
                    done_task.exception()
                except asyncio.CancelledError:
                    pass

        task.add_done_callback(_cleanup_scan)
        return await asyncio.shield(task)

    async def _run_bounded_scan(
        self,
        *,
        timeout: float | None,
        effective_adapter: str | None,
    ) -> BleScanResult:
        scan_seconds = self.scan_timeout if timeout is None else max(0.2, min(timeout, 30.0))
        started = time.perf_counter()
        deadline = started + scan_seconds
        discovered: dict[str, DiscoveredDevice] = {}

        slice_idx = 0
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0.05:
                break
            try:
                await asyncio.wait_for(self._writes_clear.wait(), timeout=remaining)
            except TimeoutError:
                break
            slice_timeout = deadline - time.perf_counter()
            if slice_timeout <= 0.05:
                break
            evict_first = slice_idx == 0
            slice_idx += 1
            slice_devices, _, interrupted = await self._enqueue(
                priority=1,
                is_write=False,
                runner=lambda r=slice_timeout, ev=evict_first: self._scan_slice(
                    r, adapter=effective_adapter, evict_warm=ev
                ),
            )
            for dev in slice_devices:
                discovered[dev.mac] = _merge_discovered_devices(discovered.get(dev.mac), dev)
            if not interrupted:
                break

        devices = sorted(
            discovered.values(),
            key=lambda d: d.rssi if d.rssi is not None else -999,
            reverse=True,
        )
        duration_ms = round((time.perf_counter() - started) * _MS_PER_SECOND, 2)
        result = BleScanResult(devices=devices, duration_ms=duration_ms)
        self._last_scan = (time.monotonic(), result)
        return result

    def _acquire_write_slot(self) -> None:
        self._pending_writes += 1
        self._writes_clear.clear()
        self._pause_scan_event.set()

    def _release_write_slot(self, item: _QueuedTask) -> None:
        if not item.counted_write:
            return
        item.counted_write = False
        self._pending_writes = max(0, self._pending_writes - 1)
        if self._pending_writes == 0:
            self._pause_scan_event.clear()
            self._writes_clear.set()

    async def _enqueue(
        self,
        *,
        priority: int,
        is_write: bool,
        runner: Callable[[], Awaitable[Any]],
    ) -> Any:
        if self._queue.qsize() >= self.max_queue_size:
            raise BLEQueueFullError(
                f"BLE queue is full ({self.max_queue_size} pending operations); try again shortly."
            )
        await self.start()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._sequence += 1
        if is_write:
            self._acquire_write_slot()
        item = _QueuedTask(
            priority=priority,
            sequence=self._sequence,
            future=future,
            runner=runner,
            counted_write=is_write,
        )
        await self._queue.put(item)
        try:
            return await future
        except asyncio.CancelledError:
            if not item.running:
                self._release_write_slot(item)
            raise

    async def _worker_loop(self) -> None:
        while True:
            item = await self._queue.get()
            if item.shutdown:
                self._queue.task_done()
                break
            try:
                if item.future is None or item.runner is None or item.future.cancelled():
                    continue
                item.running = True
                result = await item.runner()
                if not item.future.done():
                    item.future.set_result(result)
            except asyncio.CancelledError:
                if item.future is not None and not item.future.done():
                    item.future.cancel()
                raise
            except Exception as exc:
                if item.future is not None and not item.future.done():
                    item.future.set_exception(exc)
            finally:
                self._release_write_slot(item)
                self._queue.task_done()

    def _cancel_idle_handle(self, link: _WarmLink) -> None:
        if link.idle_handle is not None:
            link.idle_handle.cancel()
            link.idle_handle = None

    def _schedule_idle_evict(self, key: tuple[str, str | None], link: _WarmLink) -> None:
        self._cancel_idle_handle(link)
        if self.keepalive_seconds <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        link.idle_handle = loop.call_later(
            self.keepalive_seconds,
            self._enqueue_idle_evict,
            key,
            link,
        )

    def _enqueue_idle_evict(self, key: tuple[str, str | None], link: _WarmLink) -> None:
        if self._warm_pool.get(key) is not link:
            return
        if self._worker_task is None or self._worker_task.done():
            return

        async def _evict() -> None:
            current = self._warm_pool.get(key)
            if current is link:
                self._warm_pool.pop(key, None)
                self._cancel_idle_handle(link)
                try:
                    await self._safe_disconnect(link.client, link.mac)
                except Exception as exc:
                    logger.debug("Idle BLE eviction cleanup skipped for %s: %s", link.mac, exc)
                if self._on_stats_change is not None:
                    try:
                        self._on_stats_change(self.stats())
                    except Exception as exc:
                        logger.debug("BLE stats callback failed after idle eviction: %s", exc)

        loop = asyncio.get_running_loop()
        self._sequence += 1
        fut: asyncio.Future[Any] = loop.create_future()
        fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        item = _QueuedTask(
            priority=2,
            sequence=self._sequence,
            future=fut,
            runner=_evict,
            counted_write=False,
        )
        self._queue.put_nowait(item)

    async def _evict_warm_key(self, key: tuple[str, str | None]) -> None:
        link = self._warm_pool.pop(key, None)
        if link is not None:
            self._cancel_idle_handle(link)
            await self._safe_disconnect(link.client, link.mac)

    async def _evict_all_warm(self) -> None:
        while self._warm_pool:
            _, link = self._warm_pool.popitem(last=False)
            self._cancel_idle_handle(link)
            await self._safe_disconnect(link.client, link.mac)

    async def _park_warm_link(
        self,
        key: tuple[str, str | None],
        client: Any,
        target_uuids: set[str] | None,
    ) -> None:
        while len(self._warm_pool) >= self.max_warm_connections:
            _, oldest = self._warm_pool.popitem(last=False)
            self._cancel_idle_handle(oldest)
            await self._safe_disconnect(oldest.client, oldest.mac)
        link = _WarmLink(
            mac=key[0],
            adapter=key[1],
            client=client,
            target_uuids=set(target_uuids) if target_uuids is not None else None,
            last_used=time.monotonic(),
        )
        self._warm_pool[key] = link
        self._schedule_idle_evict(key, link)

    async def _execute_with_retries(
        self,
        mac: str,
        session_fn: Callable[[Any, int, float], Awaitable[Any]],
        options: BleExecutionOptions | None,
        *,
        target_uuids: set[str] | None = None,
        allow_pool: bool = True,
    ) -> Any:
        opts = options or BleExecutionOptions()
        effective_adapter = validate_ble_adapter(opts.adapter) or self.adapter
        effective_timeout = float(opts.connect_timeout or self.connect_timeout)
        max_retries = self.retries if opts.retries is None else max(0, int(opts.retries))
        use_pool = allow_pool and self.keepalive_seconds > 0
        pool_key = (mac, effective_adapter)

        started = time.perf_counter()

        # Fast path: reuse warm keep-alive BLE link (~10-100x faster than cold connect + GATT discovery)
        existing_link = self._warm_pool.pop(pool_key, None)
        if existing_link is not None:
            self._cancel_idle_handle(existing_link)
            uuids_covered = existing_link.target_uuids is None or (
                target_uuids is not None and target_uuids.issubset(existing_link.target_uuids)
            )
            if use_pool and getattr(existing_link.client, "is_connected", False) and uuids_covered:
                try:
                    res = await session_fn(existing_link.client, 1, started)
                    elapsed_ms = (time.perf_counter() - started) * _MS_PER_SECOND
                    self._warm_hits += 1
                    self._warm_ms_total += elapsed_ms
                    if getattr(existing_link.client, "is_connected", True):
                        await self._park_warm_link(
                            pool_key, existing_link.client, existing_link.target_uuids
                        )
                    else:
                        await self._safe_disconnect(existing_link.client, mac)
                    if isinstance(res, BleExecutionResult):
                        return replace(res, warm_hit=True)
                    return res
                except (
                    BLEError,
                    TimeoutError,
                    asyncio.TimeoutError,
                    BleakError,
                    KeyError,
                    RuntimeError,
                    OSError,
                ) as exc:
                    logger.debug(
                        "Warm BLE link for %s dropped (%s); reconnecting cold.", mac, exc
                    )
                    await self._safe_disconnect(existing_link.client, mac)
            else:
                await self._safe_disconnect(existing_link.client, mac)

        last_error: BLEError = BLEConnectionError(f"BLE operation failed for {mac}")

        for attempt in range(1, max_retries + 2):
            client = self._build_client(
                mac,
                timeout=effective_timeout,
                adapter=effective_adapter,
                target_uuids=target_uuids,
            )
            connected = False
            parked = False
            try:
                await asyncio.wait_for(client.connect(), timeout=effective_timeout)
                connected = True
                res = await session_fn(client, attempt, started)
                elapsed_ms = (time.perf_counter() - started) * _MS_PER_SECOND
                self._cold_connects += 1
                self._cold_ms_total += elapsed_ms
                if use_pool and getattr(client, "is_connected", True):
                    # Bleak always discovers all GATT services on connect; only Bumble short-circuits to target_uuids.
                    park_uuids = target_uuids if self._bumble_backend is not None else None
                    await self._park_warm_link(pool_key, client, park_uuids)
                    parked = True
                return res
            except (BLEError, TimeoutError, asyncio.TimeoutError, BleakError, KeyError, RuntimeError, OSError) as exc:
                last_error = _map_ble_error(exc, mac, effective_timeout, connected=connected)
                logger.warning(
                    "BLE error for %s (attempt %d/%d): %s",
                    mac,
                    attempt,
                    max_retries + 1,
                    last_error,
                )
                if connected:
                    # Do not replay GATT writes after connecting to avoid double-triggering toggles.
                    break
            finally:
                if not parked:
                    await self._safe_disconnect(client, mac)

            if attempt <= max_retries and self.retry_backoff > 0:
                await asyncio.sleep(self.retry_backoff * (2 ** (attempt - 1)))

        raise last_error

    async def _write_steps(self, client: Any, mac: str, steps: list[GattWriteStep]) -> None:
        for step in steps:
            if step.delay_before > 0:
                await asyncio.sleep(step.delay_before)
            try:
                await asyncio.wait_for(
                    client.write_gatt_char(
                        step.characteristic_uuid,
                        step.payload,
                        response=step.response,
                    ),
                    timeout=self.write_timeout,
                )
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise BLETimeoutError(
                    f"GATT write to {mac} ({step.characteristic_uuid}) timed out "
                    f"after {self.write_timeout:.1f}s"
                ) from exc
            except (BleakError, KeyError, RuntimeError, OSError) as exc:
                raise BLEWriteError(
                    f"GATT write to {mac} ({step.characteristic_uuid}) failed: {exc}"
                ) from exc
            if step.delay_after > 0:
                await asyncio.sleep(step.delay_after)

    async def _scan_slice(
        self,
        timeout: float,
        *,
        adapter: str | None,
        evict_warm: bool = False,
    ) -> tuple[list[DiscoveredDevice], float, bool]:
        if self._pending_writes > 0:
            return [], 0.0, True

        # Drain idle warm connections at scan start so peripherals resume advertising
        # and single-slot BLE 4.x dongles do not reject concurrent scan + connection states.
        if evict_warm and self._warm_pool:
            await self._evict_all_warm()
            if self._on_stats_change is not None:
                try:
                    self._on_stats_change(self.stats())
                except Exception as exc:
                    logger.debug("BLE stats callback failed before scan: %s", exc)

        discovered: dict[str, DiscoveredDevice] = {}

        def _on_detect(dev: Any, adv: Any) -> None:
            _record_device(discovered, dev, adv)
            if bleak is not None:
                ble_dev_cls = getattr(bleak, "BLEDevice", None)
                if ble_dev_cls is not None and isinstance(dev, ble_dev_cls):
                    addr = getattr(dev, "address", None)
                    if addr:
                        mac_key = str(addr).upper()
                        self._bleak_devices[mac_key] = (time.monotonic(), dev)
                        self._bleak_devices.move_to_end(mac_key)
                        while len(self._bleak_devices) > _BLEAK_DEVICE_CACHE_MAX:
                            self._bleak_devices.popitem(last=False)

        scanner = self._build_scanner(
            detection_callback=_on_detect,
            adapter=adapter,
        )
        self._is_scanning = True
        slice_start = time.perf_counter()
        interrupted = False
        try:
            await scanner.start()
            interrupted = await self._wait_for_scan_or_pause(timeout)
        except (BleakError, RuntimeError, OSError) as exc:
            raise BLEConnectionError(f"BLE scan failed: {exc}") from exc
        finally:
            await self._stop_scanner(scanner)
            self._is_scanning = False

        _collect_fallback_devices(scanner, discovered)
        return list(discovered.values()), time.perf_counter() - slice_start, interrupted

    async def _wait_for_scan_or_pause(self, timeout: float) -> bool:
        try:
            await asyncio.wait_for(self._pause_scan_event.wait(), timeout=timeout)
        except TimeoutError:
            return False
        self._scan_pause_count += 1
        return True

    async def _stop_scanner(self, scanner: Any) -> None:
        try:
            await asyncio.wait_for(scanner.stop(), timeout=3.0)
        except (BleakError, TimeoutError, OSError) as exc:
            logger.warning("Failed to stop BLE scanner cleanly: %s", exc)

    def _build_client(
        self,
        mac: str,
        *,
        timeout: float,
        adapter: str | None,
        target_uuids: set[str] | None = None,
    ) -> Any:
        if self._client_factory is not None:
            kwargs: dict[str, Any] = {"timeout": timeout}
            if adapter:
                kwargs["adapter"] = adapter
            if (
                target_uuids
                and self._bumble_backend is not None
                and self._client_factory == self._bumble_backend.client_factory
            ):
                kwargs["target_uuids"] = target_uuids
            return self._client_factory(mac, **kwargs)
        if bleak is None:
            raise BLEConnectionError(
                "No BLE backend available. Install 'bleak' (Linux/macOS/Windows) or 'bumble' (FreeBSD/OPNsense)."
            )
        bleak_kwargs: dict[str, Any] = {"timeout": timeout}
        if adapter and sys.platform == "linux":
            bleak_kwargs["bluez"] = {"adapter": adapter}
        target_dev: Any = mac
        cached_entry = self._bleak_devices.get(mac)
        if cached_entry is not None:
            ts, ble_dev = cached_entry
            if (time.monotonic() - ts) <= _BLEAK_DEVICE_CACHE_TTL_S:
                target_dev = ble_dev
            else:
                self._bleak_devices.pop(mac, None)
        return bleak.BleakClient(target_dev, **bleak_kwargs)

    def _build_scanner(self, *, detection_callback: Any, adapter: str | None) -> Any:
        if self._scanner_factory is not None:
            kwargs: dict[str, Any] = {"detection_callback": detection_callback}
            if adapter:
                kwargs["adapter"] = adapter
            return self._scanner_factory(**kwargs)
        if bleak is None:
            raise BLEConnectionError(
                "No BLE backend available. Install 'bleak' (Linux/macOS/Windows) or 'bumble' (FreeBSD/OPNsense)."
            )
        bleak_kwargs: dict[str, Any] = {"detection_callback": detection_callback}
        if adapter and sys.platform == "linux":
            bleak_kwargs["bluez"] = {"adapter": adapter}
        return bleak.BleakScanner(**bleak_kwargs)

    async def _safe_disconnect(self, client: Any, mac: str) -> None:
        if not hasattr(client, "disconnect"):
            return
        try:
            disconnect_res = client.disconnect()
            if inspect.isawaitable(disconnect_res):
                await asyncio.wait_for(disconnect_res, timeout=3.0)
        except (BleakError, TimeoutError, OSError) as exc:
            logger.debug("Disconnect cleanup error for %s: %s", mac, exc)
