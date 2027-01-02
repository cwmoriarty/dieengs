from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field

_MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}$")
_SHORT_UUID_RE = re.compile(r"^[0-9A-Fa-f]{4}([0-9A-Fa-f]{4})?$")
_ADAPTER_BLUEZ_RE = re.compile(r"^hci[0-9]{1,3}$")
_ADAPTER_BUMBLE_RE = re.compile(r"^(usb|pyusb):([0-9]{1,3}|[0-9A-Fa-f]{4}:[0-9A-Fa-f]{4})$")
_BT_BASE_UUID_SUFFIX = "-0000-1000-8000-00805f9b34fb"

MAX_PAYLOAD_BYTES = 512
MAX_QUEUE_DEPTH = 64
MAX_NOTIFY_PACKETS = 200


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
            raise ValueError("GATT write payload must not be empty.")
        if len(self.payload) > MAX_PAYLOAD_BYTES:
            raise ValueError(f"GATT write payload exceeds {MAX_PAYLOAD_BYTES} bytes.")

    @property
    def payload_hex(self) -> str:
        return self.payload.hex()


@dataclass(frozen=True)
class BleExecutionResult:
    """Outcome metadata returned by BLEManager.execute_steps."""

    mac: str
    steps_executed: int
    attempts: int
    duration_ms: float
    payloads_hex: list[str]
    warm_hit: bool = False


@dataclass(frozen=True)
class DiscoveredDevice:
    """BLE peripheral observed during a scan."""

    mac: str
    name: str | None
    rssi: int | None
    service_uuids: list[str] = field(default_factory=list)
    manufacturer_ids: list[int] = field(default_factory=list)
    service_data: dict[str, str] = field(default_factory=dict)
    manufacturer_data: dict[int, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BleScanResult:
    """Collection of BLE devices found during a scan."""

    devices: list[DiscoveredDevice]
    duration_ms: float
