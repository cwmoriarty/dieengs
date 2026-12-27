from __future__ import annotations

import asyncio
import logging
import re
import shutil
import struct
import subprocess  # nosec B404
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

logger = logging.getLogger(__name__)

_BT_BASE_UUID_SUFFIX = "-0000-1000-8000-00805f9b34fb"
_BUMBLE_SAFE_TRANSPORT_RE = re.compile(r"^(usb|pyusb):([0-9]{1,3}|[0-9A-Fa-f]{4}:[0-9A-Fa-f]{4})$")
_BUMBLE_TRANSPORT_PREFIXES = ("usb:", "pyusb:")
_MAX_KNOWN_ADDRESSES = 512
_STANDARD_LOW_PRIORITY_SERVICES = frozenset(
    {
        "00001800-0000-1000-8000-00805f9b34fb",  # Generic Access
        "00001801-0000-1000-8000-00805f9b34fb",  # Generic Attribute
        "0000180a-0000-1000-8000-00805f9b34fb",  # Device Information
        "0000180f-0000-1000-8000-00805f9b34fb",  # Battery Service
    }
)
_BATTERY_SERVICE_UUID = "0000180f-0000-1000-8000-00805f9b34fb"
_BATTERY_CHAR_UUID = "00002a19-0000-1000-8000-00805f9b34fb"

# Standard Bluetooth Core Characteristic property bitmask
_PROP_FLAGS: tuple[tuple[int, str], ...] = (
    (0x01, "broadcast"),
    (0x02, "read"),
    (0x04, "write-without-response"),
    (0x08, "write"),
    (0x10, "notify"),
    (0x20, "indicate"),
    (0x40, "authenticated-signed-writes"),
    (0x80, "extended-properties"),
)


def is_bumble_transport(adapter: str | None) -> bool:
    """Return True when an adapter string specifies a Bumble HCI transport moniker."""
    if not adapter:
        return False
    lowered = adapter.strip().lower()
    return any(lowered.startswith(prefix) for prefix in _BUMBLE_TRANSPORT_PREFIXES)


def _norm_uuid(raw: Any) -> str:
    if hasattr(raw, "to_hex_str"):
        text = str(raw.to_hex_str("-")).strip().lower()
    else:
        text = str(raw).strip().lower()
    if len(text) in {4, 8} and all(ch in "0123456789abcdef" for ch in text):
        return f"{text.zfill(8)}{_BT_BASE_UUID_SUFFIX}"
    return text


def _properties_to_bleak_list(raw_props: Any) -> list[str]:
    if isinstance(raw_props, (list, tuple, set)):
        return sorted(str(p).lower().replace("_", "-") for p in raw_props)
    try:
        mask = int(raw_props)
    except (TypeError, ValueError):
        return []
    return [label for bit, label in _PROP_FLAGS if mask & bit]


def _address_to_mac(address: Any) -> str:
    if hasattr(address, "to_string"):
        return str(address.to_string(with_type_qualifier=False)).upper()
    text = str(address).upper()
    if "/" in text:
        text = text.split("/", 1)[0]
    return text


@dataclass(frozen=True)
class _GattCharacteristicView:
    uuid: str
    description: str
    properties: list[str]
    proxy: Any


@dataclass(frozen=True)
class _GattServiceView:
    uuid: str
    description: str
    characteristics: list[_GattCharacteristicView] = field(default_factory=list)


def parse_bumble_advertisement(advertisement: Any) -> tuple[Any, Any]:
    """Convert a Bumble Advertisement into a Bleak-compatible (device, adv_data) tuple."""
    mac = _address_to_mac(advertisement.address)
    rssi = getattr(advertisement, "rssi", None)
    data = getattr(advertisement, "data", None)

    local_name: str | None = None
    service_uuids: list[str] = []
    manufacturer_data: dict[int, bytes] = {}
    service_data: dict[str, bytes] = {}

    if data is not None and hasattr(data, "get_all"):
        # 0x09 COMPLETE_LOCAL_NAME, 0x08 SHORTENED_LOCAL_NAME (decode raw safely so non-UTF-8 beacons don't crash)
        for ad_type in (0x09, 0x08):
            try:
                try:
                    names = data.get_all(ad_type, raw=True)
                except TypeError:
                    names = data.get_all(ad_type)
                if names:
                    val = names[0]
                    local_name = (
                        val.decode("utf-8", errors="replace")
                        if isinstance(val, (bytes, bytearray))
                        else str(val)
                    )
                    break
            except (UnicodeDecodeError, struct.error, ValueError):
                continue

        # 16/32/128-bit service UUID lists (complete and incomplete)
        for ad_type in (0x02, 0x03, 0x04, 0x05, 0x06, 0x07):
            try:
                for entry in data.get_all(ad_type):
                    uuids = entry if isinstance(entry, (list, tuple)) else [entry]
                    for u in uuids:
                        service_uuids.append(_norm_uuid(u))
            except (UnicodeDecodeError, struct.error, ValueError):
                continue

        # 0xFF MANUFACTURER_SPECIFIC_DATA -> (company_id, payload)
        try:
            for entry in data.get_all(0xFF):
                if isinstance(entry, tuple) and len(entry) == 2:
                    company_id, payload = entry
                    manufacturer_data[int(company_id)] = bytes(payload)
        except (UnicodeDecodeError, struct.error, ValueError):
            pass

        # 0x16 / 0x20 / 0x21 SERVICE_DATA_* -> (UUID, payload)
        for ad_type in (0x16, 0x20, 0x21):
            try:
                for entry in data.get_all(ad_type):
                    if isinstance(entry, tuple) and len(entry) == 2:
                        svc_uuid, payload = entry
                        service_data[_norm_uuid(svc_uuid)] = bytes(payload)
            except (UnicodeDecodeError, struct.error, ValueError):
                continue

    device_obj = SimpleNamespace(address=mac, name=local_name, rssi=rssi)
    adv_obj = SimpleNamespace(
        local_name=local_name,
        rssi=rssi,
        service_uuids=sorted(set(service_uuids)),
        manufacturer_data=manufacturer_data,
        service_data=service_data,
    )
    return device_obj, adv_obj


def _is_usb_bt_hci_device(dev: Any) -> bool:
    """Return True if a libusb device advertises USB Bluetooth HCI class (0xE0/0x01/0x01)."""
    try:
        if (
            dev.getDeviceClass() == 0xE0
            and dev.getDeviceSubClass() == 0x01
            and dev.getDeviceProtocol() == 0x01
        ):
            return True
        for setting in dev.iterSettings():
            if (
                setting.getClass() == 0xE0
                and setting.getSubClass() == 0x01
                and setting.getProtocol() == 0x01
            ):
                return True
    except Exception:
        return False
    return False


def _discover_usb_bt_adapters() -> tuple[list[str], bool]:
    """Return (['usb:VID:PID', ...], enumerated_ok) via libusb1."""
    try:
        import usb1
    except ImportError:
        return [], False

    found: list[str] = []
    try:
        with usb1.USBContext() as ctx:
            for dev in ctx.getDeviceIterator():
                if _is_usb_bt_hci_device(dev):
                    found.append(f"usb:{dev.getVendorID():04x}:{dev.getProductID():04x}")
        return found, True
    except Exception:
        return [], False


def inspect_freebsd_usb_environment(
    *,
    adapter: str | None = None,
    dev_usb_dir: Path = Path("/dev/usb"),
    libusb_paths: tuple[Path, ...] = (Path("/usr/lib/libusb.so"), Path("/usr/local/lib/libusb-1.0.so")),
) -> dict[str, Any]:
    """Inspect FreeBSD / OPNsense USB HCI readiness for the Bumble BLE backend."""
    bumble_installed = False
    usb1_installed = False
    try:
        import bumble  # noqa: F401

        bumble_installed = True
    except ImportError:
        pass
    try:
        import usb1  # noqa: F401

        usb1_installed = True
    except ImportError:
        pass

    libusb_present = any(p.exists() for p in libusb_paths)
    usb_nodes = sorted(p.name for p in dev_usb_dir.iterdir()) if dev_usb_dir.is_dir() else []

    bt_usb_adapters: list[str] = []
    usb_enumerated = False
    if usb1_installed and libusb_present:
        bt_usb_adapters, usb_enumerated = _discover_usb_bt_adapters()

    bt_usb_hints: list[str] = []
    usbconfig_bin = shutil.which("usbconfig")
    if usbconfig_bin:
        try:
            proc = subprocess.run(  # nosec B603
                [usbconfig_bin, "list"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            for line in proc.stdout.splitlines():
                if any(k in line.lower() for k in ("bluetooth", "csr", "bcm", "realtek", "rtl", "bt")):
                    bt_usb_hints.append(line.strip())
        except (OSError, subprocess.SubprocessError):
            pass

    ng_ubt_loaded = False
    warnings: list[str] = []
    kldstat_bin = shutil.which("kldstat")
    if kldstat_bin:
        try:
            kld_proc = subprocess.run(  # nosec B603
                [kldstat_bin, "-q", "-m", "ng_ubt"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if kld_proc.returncode == 0:
                ng_ubt_loaded = True
                warnings.append(
                    "FreeBSD kernel module ng_ubt is loaded and may claim the USB Bluetooth dongle. "
                    "Run 'kldunload ng_ubt' so Bumble can access the adapter via libusb."
                )
        except (OSError, subprocess.SubprocessError):
            pass

    transport_spec = adapter or "usb:0"
    detected_controllers = bt_usb_adapters or bt_usb_hints
    if not bumble_installed:
        warnings.append("Python package 'bumble' is not installed in the DieEngs venv.")
    if not usb1_installed:
        warnings.append("Python package 'libusb1' is not installed in the DieEngs venv.")
    if not libusb_present:
        warnings.append("FreeBSD libusb shared library was not found under /usr/lib.")

    if usb_enumerated:
        adapter_present = bumble_installed and usb1_installed and libusb_present and bool(detected_controllers)
        if not detected_controllers:
            warnings.append(
                "No USB Bluetooth adapter detected. Plug in a USB BLE dongle "
                "(and restart dieengs or devd if permissions were just updated)."
            )
    else:
        adapter_present = bumble_installed and usb1_installed and (libusb_present or bool(usb_nodes))

    return {
        "platform": "freebsd",
        "backend": "bumble",
        "dbus_ready": True,
        "adapter_present": adapter_present,
        "dbus_socket": None,
        "unprivileged_lxc": False,
        "host_uid": None,
        "bleak_dbus_auth_uid": None,
        "controllers": detected_controllers or ([transport_spec] if adapter_present else []),
        "bumble_installed": bumble_installed,
        "usb1_installed": usb1_installed,
        "libusb_present": libusb_present,
        "ng_ubt_loaded": ng_ubt_loaded,
        "warnings": warnings,
        "transport": transport_spec,
    }


async def _default_device_factory(transport_spec: str) -> tuple[Any, Any]:
    try:
        from bumble.device import Device
        from bumble.hci import Address
        from bumble.transport import open_transport
    except ImportError as exc:
        raise RuntimeError(
            "FreeBSD/OPNsense BLE backend requires 'bumble' and 'libusb1'. "
            "Run the OPNsense installer or install them in the DieEngs venv."
        ) from exc

    transport = await open_transport(transport_spec)
    device = Device.with_hci(
        "DieEngs",
        Address.generate_static_address(),
        transport.source,
        transport.sink,
    )
    try:
        await device.power_on()
    except Exception:
        await transport.close()
        raise
    return transport, device


class BumbleScanner:
    """BleakScanner-compatible BLE scanner backed by a shared Bumble Device."""

    def __init__(
        self,
        backend: BumbleBLEBackend,
        *,
        detection_callback: Callable[[Any, Any], None] | None = None,
        adapter: str | None = None,
    ) -> None:
        self._backend = backend
        self._callback = detection_callback
        self._adapter = adapter
        self._device: Any | None = None
        self._listener: Callable[[Any], None] | None = None
        self.discovered_devices_and_advertisement_data: dict[str, tuple[Any, Any]] = {}

    async def start(self) -> None:
        device = await self._backend.ensure_started(self._adapter)
        self._device = device

        def _on_adv(advertisement: Any) -> None:
            mac = _address_to_mac(advertisement.address)
            self._backend.remember_address(mac, advertisement.address)
            dev_obj, adv_obj = parse_bumble_advertisement(advertisement)
            self.discovered_devices_and_advertisement_data[mac] = (dev_obj, adv_obj)
            if self._callback is not None:
                self._callback(dev_obj, adv_obj)

        self._listener = _on_adv
        device.on("advertisement", _on_adv)
        await device.start_scanning(active=True, filter_duplicates=False)

    async def stop(self) -> None:
        device = self._device
        if device is None:
            return
        try:
            await device.stop_scanning()
        except Exception:
            logger.debug("Ignoring Bumble stop_scanning cleanup error")
        finally:
            if self._listener is not None and hasattr(device, "remove_listener"):
                try:
                    device.remove_listener("advertisement", self._listener)
                except Exception:
                    logger.debug("Ignoring Bumble remove_listener cleanup error")
            self._listener = None
            self._device = None


class BumbleClient:
    """BleakClient-compatible GATT client backed by a shared Bumble Device."""

    def __init__(
        self,
        backend: BumbleBLEBackend,
        mac: str,
        *,
        timeout: float = 10.0,
        adapter: str | None = None,
        target_uuids: set[str] | None = None,
    ) -> None:
        self._backend = backend
        self._mac = mac.upper()
        self._timeout = timeout
        self._adapter = adapter
        self._target_uuids: set[str] | None = (
            {_norm_uuid(u) for u in target_uuids} if target_uuids else None
        )
        self._connection: Any | None = None
        self._peer: Any | None = None
        self._services: list[_GattServiceView] = []
        self._chars_by_uuid: dict[str, _GattCharacteristicView] = {}
        self._notify_handlers: dict[str, Callable[[bytes], None]] = {}

    @property
    def services(self) -> list[_GattServiceView]:
        return self._services

    async def __aenter__(self) -> BumbleClient:
        await self.connect()
        return self

    async def __aexit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        await self.disconnect()

    async def _resolve_address(self, device: Any) -> Any:
        cached = self._backend.get_known_address(self._mac)
        if cached is not None:
            return cached

        # Run a brief targeted scan to discover whether the target advertises
        # a Public or Random BLE address (avoiding blind address-type misses).
        found_event = asyncio.Event()
        found_addr: list[Any] = []

        def _on_adv(advertisement: Any) -> None:
            mac = _address_to_mac(advertisement.address)
            self._backend.remember_address(mac, advertisement.address)
            if mac == self._mac and not found_addr:
                found_addr.append(advertisement.address)
                found_event.set()

        device.on("advertisement", _on_adv)
        try:
            await device.start_scanning(active=True, filter_duplicates=False)
            try:
                await asyncio.wait_for(found_event.wait(), timeout=min(self._timeout * 0.4, 3.0))
            except TimeoutError:
                pass
            finally:
                try:
                    await device.stop_scanning()
                except Exception:
                    logger.debug("Ignoring Bumble targeted stop_scanning cleanup error")
        finally:
            if hasattr(device, "remove_listener"):
                try:
                    device.remove_listener("advertisement", _on_adv)
                except Exception:
                    logger.debug("Ignoring Bumble targeted remove_listener cleanup error")

        if found_addr:
            return found_addr[0]
        return self._mac

    async def connect(self) -> None:
        deadline = time.monotonic() + max(1.0, self._timeout)
        device = await self._backend.ensure_started(self._adapter)
        target_addr = await self._resolve_address(device)

        remaining = max(0.5, deadline - time.monotonic())
        unknown_type = isinstance(target_addr, str) and not target_addr.endswith("/P")
        first_timeout = min(remaining * 0.55, 4.0) if unknown_type else remaining

        try:
            connection = await device.connect(target_addr, timeout=first_timeout)
        except Exception:
            if unknown_type:
                fallback_timeout = max(0.5, deadline - time.monotonic())
                connection = await device.connect(f"{self._mac}/P", timeout=fallback_timeout)
            else:
                raise

        self._connection = connection
        try:
            peer = self._backend.create_peer(connection)
            self._peer = peer
            # Discover services and characteristics only (skipping slow ATT descriptor
            # discovery until start_notify() actually needs a CCCD). When target UUIDs
            # are known, prioritize likely services and short-circuit once all are found.
            if hasattr(peer, "discover_services") and hasattr(peer, "discover_characteristics"):
                await peer.discover_services()
                services = list(getattr(peer, "services", []) or [])
                if self._target_uuids:
                    want_battery = _BATTERY_CHAR_UUID in self._target_uuids
                    services.sort(
                        key=lambda s: (
                            0
                            if (want_battery and _norm_uuid(getattr(s, "uuid", "")) == _BATTERY_SERVICE_UUID)
                            else (
                                2
                                if _norm_uuid(getattr(s, "uuid", "")) in _STANDARD_LOW_PRIORITY_SERVICES
                                else 1
                            )
                        )
                    )
                    remaining_targets = set(self._target_uuids)
                    for svc in services:
                        await peer.discover_characteristics(service=svc)
                        for ch in getattr(svc, "characteristics", []) or []:
                            remaining_targets.discard(_norm_uuid(getattr(ch, "uuid", "")))
                        if not remaining_targets:
                            break
                else:
                    for svc in services:
                        await peer.discover_characteristics(service=svc)
            else:
                await peer.discover_all()
            self._build_service_index(peer)
        except BaseException:
            await self.disconnect()
            raise

    def _build_service_index(self, peer: Any) -> None:
        services_out: list[_GattServiceView] = []
        char_map: dict[str, _GattCharacteristicView] = {}
        for svc in getattr(peer, "services", []) or []:
            svc_uuid = _norm_uuid(getattr(svc, "uuid", ""))
            chars_out: list[_GattCharacteristicView] = []
            for ch in getattr(svc, "characteristics", []) or []:
                ch_uuid = _norm_uuid(getattr(ch, "uuid", ""))
                props = _properties_to_bleak_list(getattr(ch, "properties", 0))
                view = _GattCharacteristicView(
                    uuid=ch_uuid,
                    description=str(getattr(ch, "description", "") or ""),
                    properties=props,
                    proxy=ch,
                )
                chars_out.append(view)
                char_map.setdefault(ch_uuid, view)
            services_out.append(
                _GattServiceView(
                    uuid=svc_uuid,
                    description=str(getattr(svc, "description", "") or ""),
                    characteristics=chars_out,
                )
            )
        self._services = services_out
        self._chars_by_uuid = char_map

    def _get_char(self, characteristic_uuid: str) -> _GattCharacteristicView:
        key = _norm_uuid(characteristic_uuid)
        view = self._chars_by_uuid.get(key)
        if view is None:
            raise KeyError(f"GATT characteristic {key} not found on {self._mac}.")
        return view

    async def write_gatt_char(
        self,
        characteristic_uuid: str,
        payload: bytes,
        *,
        response: bool = False,
    ) -> None:
        if self._peer is None:
            raise RuntimeError("BumbleClient is not connected.")
        view = self._get_char(characteristic_uuid)
        await self._peer.write_value(view.proxy, bytes(payload), with_response=response)

    async def read_gatt_char(self, characteristic_uuid: str) -> bytearray:
        if self._peer is None:
            raise RuntimeError("BumbleClient is not connected.")
        view = self._get_char(characteristic_uuid)
        raw = await self._peer.read_value(view.proxy)
        return bytearray(raw)

    async def start_notify(
        self,
        characteristic_uuid: str,
        callback: Callable[[Any, bytearray], None],
    ) -> None:
        if self._peer is None:
            raise RuntimeError("BumbleClient is not connected.")
        view = self._get_char(characteristic_uuid)
        if not getattr(view.proxy, "descriptors", None) and hasattr(self._peer, "discover_descriptors"):
            try:
                await self._peer.discover_descriptors(characteristic=view.proxy)
            except TypeError:
                await self._peer.discover_descriptors(view.proxy)
            except Exception:
                logger.debug("Lazy descriptor discovery skipped for %s", view.uuid)

        def _wrapped(data: bytes) -> None:
            callback(view, bytearray(data))

        self._notify_handlers[view.uuid] = _wrapped
        await self._peer.subscribe(view.proxy, _wrapped)

    async def stop_notify(self, characteristic_uuid: str) -> None:
        if self._peer is None:
            return
        view = self._get_char(characteristic_uuid)
        handler = self._notify_handlers.pop(view.uuid, None)
        await self._peer.unsubscribe(view.proxy, handler)

    async def disconnect(self) -> None:
        conn = self._connection
        self._connection = None
        self._peer = None
        self._notify_handlers.clear()
        if conn is not None:
            try:
                await conn.disconnect()
            except Exception:
                logger.debug("Ignoring Bumble disconnect cleanup error for %s", self._mac)


class BumbleBLEBackend:
    """Shared Bumble USB-HCI transport manager for FreeBSD / OPNsense hosts."""

    def __init__(
        self,
        transport_spec: str = "usb:0",
        *,
        device_factory: Callable[[str], Awaitable[tuple[Any, Any]]] | None = None,
        peer_factory: Callable[[Any], Any] | None = None,
    ) -> None:
        self.transport_spec = transport_spec or "usb:0"
        self._device_factory = device_factory or _default_device_factory
        self._peer_factory = peer_factory
        self._transport: Any | None = None
        self._device: Any | None = None
        self._active_spec: str | None = None
        self._known_addresses: OrderedDict[str, Any] = OrderedDict()

    def remember_address(self, mac: str, address: Any) -> None:
        key = mac.upper()
        self._known_addresses[key] = address
        self._known_addresses.move_to_end(key)
        while len(self._known_addresses) > _MAX_KNOWN_ADDRESSES:
            self._known_addresses.popitem(last=False)

    def get_known_address(self, mac: str) -> Any | None:
        key = mac.upper()
        addr = self._known_addresses.get(key)
        if addr is not None:
            self._known_addresses.move_to_end(key)
        return addr

    def create_peer(self, connection: Any) -> Any:
        if self._peer_factory is not None:
            return self._peer_factory(connection)
        from bumble.device import Peer

        return Peer(connection)

    async def ensure_started(self, adapter: str | None = None) -> Any:
        spec = (adapter or self.transport_spec or "usb:0").strip()
        if not _BUMBLE_SAFE_TRANSPORT_RE.match(spec):
            raise ValueError(
                f"Invalid Bumble USB transport '{spec}'. Only 'usb:N', 'usb:VID:PID', or 'pyusb:...' are allowed."
            )
        if self._device is not None and self._active_spec == spec:
            return self._device
        if self._device is not None:
            await self.close()
        transport, device = await self._device_factory(spec)
        self._transport = transport
        self._device = device
        self._active_spec = spec
        return device

    async def close(self) -> None:
        device = self._device
        transport = self._transport
        self._device = None
        self._transport = None
        self._active_spec = None
        if device is not None and hasattr(device, "power_off"):
            try:
                await device.power_off()
            except Exception:
                logger.debug("Ignoring Bumble power_off cleanup error")
        if transport is not None and hasattr(transport, "close"):
            try:
                await transport.close()
            except Exception:
                logger.debug("Ignoring Bumble transport.close cleanup error")

    def scanner_factory(
        self,
        *,
        detection_callback: Callable[[Any, Any], None] | None = None,
        adapter: str | None = None,
    ) -> BumbleScanner:
        return BumbleScanner(
            self,
            detection_callback=detection_callback,
            adapter=adapter,
        )

    def client_factory(
        self,
        mac: str,
        *,
        timeout: float = 10.0,
        adapter: str | None = None,
        target_uuids: set[str] | None = None,
    ) -> BumbleClient:
        return BumbleClient(
            self,
            mac,
            timeout=timeout,
            adapter=adapter,
            target_uuids=target_uuids,
        )
