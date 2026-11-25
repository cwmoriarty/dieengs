from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import bleak
from bleak.exc import BleakDeviceNotFoundError, BleakError

logger = logging.getLogger(__name__)

_MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}$")
_SHORT_UUID_RE = re.compile(r"^[0-9A-Fa-f]{4}([0-9A-Fa-f]{4})?$")
_BT_BASE_UUID_SUFFIX = "-0000-1000-8000-00805f9b34fb"


class BLEError(Exception):
    """Base error for BLE transport failures."""


class BLETimeoutError(BLEError):
    """Raised when a BLE connection, write, or device lookup times out."""


class BLEConnectionError(BLEError):
    """Raised when establishing or maintaining a BLE connection fails."""


class BLEWriteError(BLEError):
    """Raised when writing a GATT characteristic fails."""


def normalize_mac(address: str) -> str:
    """Validate and normalize a BLE MAC address (or CoreBluetooth UUID)."""
    cleaned = address.strip()
    if _MAC_RE.match(cleaned):
        return cleaned.replace("-", ":").upper()
    try:
        parsed = uuid.UUID(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"Invalid BLE address '{address}'. Expected AA:BB:CC:DD:EE:FF or UUID."
        ) from exc
    return str(parsed).upper()


def normalize_uuid(raw_uuid: str) -> str:
    """Validate and normalize a 16-bit, 32-bit, or 128-bit BLE GATT UUID."""
    cleaned = raw_uuid.strip()
    if _SHORT_UUID_RE.match(cleaned):
        padded = cleaned.lower().zfill(8)
        return f"{padded}{_BT_BASE_UUID_SUFFIX}"
    try:
        return str(uuid.UUID(cleaned))
    except ValueError as exc:
        raise ValueError(f"Invalid GATT characteristic UUID '{raw_uuid}'.") from exc


def parse_hex_payload(payload_hex: str) -> bytes:
    """Parse a hex string (with optional spaces or 0x prefix) into bytes."""
    cleaned = payload_hex.strip().replace(" ", "").replace(":", "").replace("-", "")
    if cleaned.lower().startswith("0x"):
        cleaned = cleaned[2:]
    if not cleaned:
        raise ValueError("payload_hex must not be empty.")
    try:
        return bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid hex payload '{payload_hex}': {exc}") from exc


@dataclass(frozen=True)
class GattWriteStep:
    """Single GATT write step executed within a serialized BLE connection."""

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
    """Outcome metadata from a BLE command execution."""

    mac: str
    steps_executed: int
    attempts: int
    duration_ms: float
    payloads_hex: list[str]


@dataclass(frozen=True)
class DiscoveredDevice:
    """Discovered nearby BLE peripheral returned by scanning."""

    mac: str
    name: str | None
    rssi: int | None
    service_uuids: list[str]
    manufacturer_ids: list[int]


@dataclass(frozen=True)
class BleScanResult:
    """Result returned by a BLE scan operation."""

    devices: list[DiscoveredDevice]
    duration_ms: float


@dataclass(order=True)
class _QueuedTask:
    priority: int
    sequence: int
    future: asyncio.Future[Any] = field(compare=False)
    runner: Callable[[], Awaitable[Any]] = field(compare=False)
    kind: str = field(default="write", compare=False)


class BLEManager:
    """Serializes all BLE connections, writes, and scans through one asyncio.Queue.

    Linux BlueZ rejects concurrent GATT/scan operations with
    ``org.bluez.Error.InProgress``. Every active BLE operation runs through a
    single worker consuming from an ``asyncio.PriorityQueue`` where writes have
    priority 0 and scans have priority 1. If a write arrives while a scan is
    active, the scan is immediately paused before the GATT write begins.
    """

    def __init__(
        self,
        *,
        adapter: str | None = None,
        connect_timeout: float = 10.0,
        write_timeout: float = 5.0,
        scan_timeout: float = 5.0,
        retries: int = 2,
        retry_backoff: float = 0.5,
        client_factory: Callable[..., Any] | None = None,
        scanner_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.adapter = adapter
        self.connect_timeout = connect_timeout
        self.write_timeout = write_timeout
        self.scan_timeout = scan_timeout
        self.retries = max(0, retries)
        self.retry_backoff = max(0.0, retry_backoff)
        self._client_factory = client_factory
        self._scanner_factory = scanner_factory

        self._queue: asyncio.PriorityQueue[_QueuedTask | None] = asyncio.PriorityQueue()
        self._sequence = 0
        self._worker_task: asyncio.Task[None] | None = None
        self._pending_writes = 0
        self._pause_scan_event = asyncio.Event()
        self._is_scanning = False
        self._scan_pause_count = 0
        self._external_scan_active = False

    @property
    def queue_depth(self) -> int:
        return self._queue.qsize()

    @property
    def is_scanning(self) -> bool:
        return self._is_scanning or self._external_scan_active

    @property
    def scan_pause_count(self) -> int:
        return self._scan_pause_count

    async def start(self) -> None:
        """Start the single BLE command worker if not already running."""
        if self._worker_task is not None and not self._worker_task.done():
            return
        self._pause_scan_event.clear()
        self._worker_task = asyncio.create_task(self._worker_loop(), name="dieengs-ble-worker")

    async def stop(self) -> None:
        """Drain/cancel the BLE worker cleanly on shutdown."""
        if self._worker_task is None:
            return
        self._pause_scan_event.set()
        if not self._worker_task.done():
            await self._queue.put(None)
            try:
                await asyncio.wait_for(self._worker_task, timeout=5.0)
            except TimeoutError:
                self._worker_task.cancel()
                await asyncio.gather(self._worker_task, return_exceptions=True)
        self._worker_task = None
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if item is not None and not item.future.done():
                item.future.cancel()
            self._queue.task_done()

    async def write_raw(
        self,
        mac: str,
        characteristic_uuid: str,
        payload: bytes,
        *,
        response: bool = False,
        adapter: str | None = None,
        connect_timeout: float | None = None,
        retries: int | None = None,
    ) -> BleExecutionResult:
        """Queue and execute a single raw GATT write."""
        step = GattWriteStep(
            characteristic_uuid=characteristic_uuid,
            payload=payload,
            response=response,
        )
        return await self.execute_steps(
            mac,
            [step],
            adapter=adapter,
            connect_timeout=connect_timeout,
            retries=retries,
        )

    async def execute_steps(
        self,
        mac: str,
        steps: list[GattWriteStep],
        *,
        adapter: str | None = None,
        connect_timeout: float | None = None,
        retries: int | None = None,
    ) -> BleExecutionResult:
        """Queue and execute one or more GATT steps over a single BLE connection."""
        if not steps:
            raise ValueError("At least one GATT write step is required.")
        normalized_mac = normalize_mac(mac)

        async def _run() -> BleExecutionResult:
            return await self._run_with_retries(
                normalized_mac,
                steps,
                adapter=adapter or self.adapter,
                connect_timeout=connect_timeout or self.connect_timeout,
                retries=self.retries if retries is None else max(0, retries),
            )

        return await self._enqueue(priority=0, kind="write", runner=_run)

    async def run_custom_session(
        self,
        mac: str,
        session_fn: Callable[[Any], Awaitable[BleExecutionResult]],
        *,
        adapter: str | None = None,
        connect_timeout: float | None = None,
        retries: int | None = None,
    ) -> BleExecutionResult:
        """Queue a custom BleakClient session for Tier 3 handshake plugins."""
        normalized_mac = normalize_mac(mac)
        effective_timeout = connect_timeout or self.connect_timeout
        effective_adapter = adapter or self.adapter
        max_retries = self.retries if retries is None else max(0, retries)

        async def _run() -> BleExecutionResult:
            last_error: BLEError | None = None
            for attempt in range(1, max_retries + 2):
                client = self._build_client(
                    normalized_mac,
                    timeout=effective_timeout,
                    adapter=effective_adapter,
                )
                try:
                    await asyncio.wait_for(client.connect(), timeout=effective_timeout)
                    return await session_fn(client)
                except BLEError as exc:
                    last_error = exc
                except (TimeoutError, asyncio.TimeoutError) as exc:
                    last_error = BLETimeoutError(
                        f"BLE operation timed out for {normalized_mac} after {effective_timeout:.1f}s"
                    )
                    logger.warning(
                        "BLE timeout for %s (attempt %d/%d): %s",
                        normalized_mac,
                        attempt,
                        max_retries + 1,
                        exc,
                    )
                except BleakDeviceNotFoundError as exc:
                    last_error = BLETimeoutError(
                        f"BLE device {normalized_mac} not found or out of range: {exc}"
                    )
                    logger.warning(
                        "BLE device %s not found (attempt %d/%d): %s",
                        normalized_mac,
                        attempt,
                        max_retries + 1,
                        exc,
                    )
                except BleakError as exc:
                    last_error = BLEConnectionError(
                        f"BLE error talking to {normalized_mac}: {exc}"
                    )
                    logger.warning(
                        "BLE error for %s (attempt %d/%d): %s",
                        normalized_mac,
                        attempt,
                        max_retries + 1,
                        exc,
                    )
                finally:
                    await self._safe_disconnect(client, normalized_mac)

                if attempt <= max_retries and self.retry_backoff > 0:
                    await asyncio.sleep(self.retry_backoff * (2 ** (attempt - 1)))

            assert last_error is not None
            raise last_error

        return await self._enqueue(priority=0, kind="write", runner=_run)

    async def scan(
        self,
        *,
        timeout: float | None = None,
        adapter: str | None = None,
    ) -> BleScanResult:
        """Scan for nearby BLE devices, yielding immediately if a GATT write arrives."""
        scan_seconds = self.scan_timeout if timeout is None else max(0.2, min(timeout, 30.0))
        effective_adapter = adapter or self.adapter
        started = time.perf_counter()
        discovered: dict[str, DiscoveredDevice] = {}
        remaining = scan_seconds

        while remaining > 0.05:
            slice_timeout = remaining
            slice_devices, elapsed, interrupted = await self._enqueue(
                priority=1,
                kind="scan",
                runner=lambda r=slice_timeout: self._scan_slice(r, adapter=effective_adapter),
            )
            for dev in slice_devices:
                discovered[dev.mac] = dev
            remaining -= elapsed
            if not interrupted:
                break

        devices = sorted(
            discovered.values(),
            key=lambda d: d.rssi if d.rssi is not None else -999,
            reverse=True,
        )
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        return BleScanResult(devices=devices, duration_ms=duration_ms)

    async def _enqueue(
        self,
        *,
        priority: int,
        kind: str,
        runner: Callable[[], Awaitable[Any]],
    ) -> Any:
        await self.start()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._sequence += 1
        if kind == "write":
            self._pending_writes += 1
            self._pause_scan_event.set()
        item = _QueuedTask(
            priority=priority,
            sequence=self._sequence,
            future=future,
            runner=runner,
            kind=kind,
        )
        await self._queue.put(item)
        return await future

    async def _worker_loop(self) -> None:
        while True:
            item = await self._queue.get()
            if item is None:
                self._queue.task_done()
                break
            try:
                if item.future.cancelled():
                    continue
                if item.kind == "write" and self._external_scan_active:
                    self._scan_pause_count += 1
                    self._external_scan_active = False
                result = await item.runner()
                if not item.future.done():
                    item.future.set_result(result)
            except BaseException as exc:
                if not item.future.done():
                    item.future.set_exception(exc)
            finally:
                if item.kind == "write":
                    self._pending_writes = max(0, self._pending_writes - 1)
                    if self._pending_writes == 0:
                        self._pause_scan_event.clear()
                self._queue.task_done()

    async def _run_with_retries(
        self,
        mac: str,
        steps: list[GattWriteStep],
        *,
        adapter: str | None,
        connect_timeout: float,
        retries: int,
    ) -> BleExecutionResult:
        started = time.perf_counter()
        last_error: BLEError | None = None

        for attempt in range(1, retries + 2):
            client = self._build_client(mac, timeout=connect_timeout, adapter=adapter)
            connected = False
            try:
                await asyncio.wait_for(client.connect(), timeout=connect_timeout)
                connected = True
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
                    except BleakError as exc:
                        raise BLEWriteError(
                            f"GATT write to {mac} ({step.characteristic_uuid}) failed: {exc}"
                        ) from exc
                    if step.delay_after > 0:
                        await asyncio.sleep(step.delay_after)

                duration_ms = round((time.perf_counter() - started) * 1000, 2)
                return BleExecutionResult(
                    mac=mac,
                    steps_executed=len(steps),
                    attempts=attempt,
                    duration_ms=duration_ms,
                    payloads_hex=[s.payload_hex for s in steps],
                )
            except BLETimeoutError as exc:
                last_error = exc
            except BLEWriteError as exc:
                last_error = exc
            except (TimeoutError, asyncio.TimeoutError) as exc:
                last_error = BLETimeoutError(
                    f"BLE connection to {mac} timed out after {connect_timeout:.1f}s"
                )
                logger.warning("BLE connect timeout for %s (attempt %d/%d): %s", mac, attempt, retries + 1, exc)
            except BleakDeviceNotFoundError as exc:
                last_error = BLETimeoutError(
                    f"BLE device {mac} not found or out of range: {exc}"
                )
                logger.warning("BLE device %s not found (attempt %d/%d)", mac, attempt, retries + 1)
            except BleakError as exc:
                if connected:
                    last_error = BLEWriteError(f"BLE GATT failure for {mac}: {exc}")
                else:
                    last_error = BLEConnectionError(f"BLE connection failed for {mac}: {exc}")
                logger.warning("BLE failure for %s (attempt %d/%d): %s", mac, attempt, retries + 1, exc)
            finally:
                await self._safe_disconnect(client, mac)

            if attempt <= retries and self.retry_backoff > 0:
                delay = self.retry_backoff * (2 ** (attempt - 1))
                logger.debug("Retrying BLE operation for %s in %.2fs", mac, delay)
                await asyncio.sleep(delay)

        assert last_error is not None
        raise last_error

    async def _scan_slice(
        self,
        timeout: float,
        *,
        adapter: str | None,
    ) -> tuple[list[DiscoveredDevice], float, bool]:
        discovered: dict[str, DiscoveredDevice] = {}

        def _on_detect(device: Any, adv_data: Any) -> None:
            address = getattr(device, "address", None)
            if not address:
                return
            normalized = address.upper()
            rssi = getattr(adv_data, "rssi", None)
            if rssi is None:
                rssi = getattr(device, "rssi", None)
            local_name = getattr(adv_data, "local_name", None) or getattr(device, "name", None)
            service_uuids = list(getattr(adv_data, "service_uuids", []) or [])
            mfg_raw = getattr(adv_data, "manufacturer_data", None) or {}
            manufacturer_ids = sorted(int(k) for k in mfg_raw.keys())
            discovered[normalized] = DiscoveredDevice(
                mac=normalized,
                name=local_name,
                rssi=rssi,
                service_uuids=service_uuids,
                manufacturer_ids=manufacturer_ids,
            )

        if self._pending_writes > 0:
            self._scan_pause_count += 1
            return [], 0.0, True

        scanner = self._build_scanner(detection_callback=_on_detect, adapter=adapter)
        self._is_scanning = True
        slice_start = time.perf_counter()
        interrupted = False
        try:
            await scanner.start()
            try:
                await asyncio.wait_for(self._pause_scan_event.wait(), timeout=timeout)
                # A write arrived mid-scan; stop scanning immediately before the write runs.
                self._scan_pause_count += 1
                interrupted = True
            except TimeoutError:
                interrupted = False
        except BleakError as exc:
            raise BLEConnectionError(f"BLE scan failed: {exc}") from exc
        finally:
            try:
                await asyncio.wait_for(scanner.stop(), timeout=3.0)
            except Exception:
                logger.warning("Failed to stop BLE scanner cleanly", exc_info=True)
            self._is_scanning = False

        fallback_map = getattr(scanner, "discovered_devices_and_advertisement_data", None)
        if isinstance(fallback_map, dict):
            for entry in fallback_map.values():
                if isinstance(entry, tuple) and len(entry) == 2:
                    _on_detect(entry[0], entry[1])

        elapsed = time.perf_counter() - slice_start
        return list(discovered.values()), elapsed, interrupted

    def _build_client(self, mac: str, *, timeout: float, adapter: str | None) -> Any:
        if self._client_factory is not None:
            sig = inspect.signature(self._client_factory)
            kwargs: dict[str, Any] = {}
            if "timeout" in sig.parameters:
                kwargs["timeout"] = timeout
            if "adapter" in sig.parameters and adapter:
                kwargs["adapter"] = adapter
            return self._client_factory(mac, **kwargs)
        kwargs = {"timeout": timeout}
        if adapter:
            kwargs["adapter"] = adapter
        return bleak.BleakClient(mac, **kwargs)

    def _build_scanner(self, *, detection_callback: Any, adapter: str | None) -> Any:
        if self._scanner_factory is not None:
            sig = inspect.signature(self._scanner_factory)
            kwargs: dict[str, Any] = {}
            if "detection_callback" in sig.parameters:
                kwargs["detection_callback"] = detection_callback
            if "adapter" in sig.parameters and adapter:
                kwargs["adapter"] = adapter
            return self._scanner_factory(**kwargs)
        kwargs: dict[str, Any] = {"detection_callback": detection_callback}
        if adapter:
            kwargs["adapter"] = adapter
        return bleak.BleakScanner(**kwargs)

    async def _safe_disconnect(self, client: Any, mac: str) -> None:
        try:
            is_conn = getattr(client, "is_connected", True)
            if is_conn or hasattr(client, "disconnect"):
                disconnect_res = client.disconnect()
                if inspect.isawaitable(disconnect_res):
                    await asyncio.wait_for(disconnect_res, timeout=3.0)
        except Exception:
            logger.debug("Disconnect cleanup error for %s", mac, exc_info=True)
