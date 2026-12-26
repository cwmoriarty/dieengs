from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from core.bumble_backend import (
    BumbleBLEBackend,
    _address_to_mac,
    _norm_uuid,
    _properties_to_bleak_list,
    parse_bumble_advertisement,
)

logger = logging.getLogger(__name__)

_ACTIVE_SHIM_BACKEND: BumbleBLEBackend | None = None
_ORIG_HOOKS: dict[str, Any] = {}


def _load_bleak_types() -> tuple[Any, ...]:
    import bleak
    from bleak.backends import BleakBackend
    from bleak.backends import client as bleak_client_mod
    from bleak.backends import scanner as bleak_scanner_mod
    from bleak.backends.characteristic import BleakGATTCharacteristic
    from bleak.backends.client import BaseBleakClient
    from bleak.backends.descriptor import BleakGATTDescriptor
    from bleak.backends.device import BLEDevice
    from bleak.backends.scanner import AdvertisementData, BaseBleakScanner
    from bleak.backends.service import BleakGATTService, BleakGATTServiceCollection
    from bleak.exc import BleakError

    return (
        bleak,
        BleakBackend,
        bleak_client_mod,
        bleak_scanner_mod,
        BaseBleakClient,
        BaseBleakScanner,
        BLEDevice,
        AdvertisementData,
        BleakGATTService,
        BleakGATTServiceCollection,
        BleakGATTCharacteristic,
        BleakGATTDescriptor,
        BleakError,
    )


def _require_backend() -> BumbleBLEBackend:
    if _ACTIVE_SHIM_BACKEND is None:
        raise RuntimeError("Bumble Bleak shim is not active; call install_bumble_bleak_shim() first.")
    return _ACTIVE_SHIM_BACKEND


def _build_shim_classes() -> tuple[type[Any], type[Any]]:
    (
        _bleak,
        _BleakBackend,
        _client_mod,
        _scanner_mod,
        BaseBleakClient,
        BaseBleakScanner,
        BLEDevice,
        AdvertisementData,
        BleakGATTService,
        BleakGATTServiceCollection,
        BleakGATTCharacteristic,
        BleakGATTDescriptor,
        BleakError,
    ) = _load_bleak_types()

    class BumbleBleakScanner(BaseBleakScanner):
        """Bleak BaseBleakScanner implementation powered by BumbleBLEBackend."""

        def __init__(
            self,
            detection_callback: Callable[[Any, Any], Any] | None = None,
            service_uuids: list[str] | None = None,
            scanning_mode: str = "active",
            **_kwargs: Any,
        ) -> None:
            super().__init__(detection_callback, service_uuids)
            self._scanning_mode = scanning_mode
            self._device: Any | None = None
            self._listener: Callable[[Any], None] | None = None

        async def start(self) -> None:
            backend = _require_backend()
            device = await backend.ensure_started()
            self._device = device

            def _on_adv(advertisement: Any) -> None:
                mac = _address_to_mac(advertisement.address)
                backend.remember_address(mac, advertisement.address)
                dev_ns, adv_ns = parse_bumble_advertisement(advertisement)
                adv_data = AdvertisementData(
                    local_name=adv_ns.local_name,
                    manufacturer_data=dict(adv_ns.manufacturer_data),
                    service_data=dict(adv_ns.service_data),
                    service_uuids=list(adv_ns.service_uuids),
                    tx_power=None,
                    rssi=adv_ns.rssi if adv_ns.rssi is not None else -127,
                    platform_data=(),
                )
                if not self.is_allowed_uuid(adv_data.service_uuids):
                    return
                ble_dev = self.create_or_update_device(
                    mac,
                    mac,
                    dev_ns.name,
                    {"bumble_address": advertisement.address},
                    adv_data,
                )
                self.call_detection_callbacks(ble_dev, adv_data)

            self._listener = _on_adv
            device.on("advertisement", _on_adv)
            try:
                await device.start_scanning(
                    active=(self._scanning_mode != "passive"),
                    filter_duplicates=False,
                )
            except Exception as exc:
                if hasattr(device, "remove_listener"):
                    try:
                        device.remove_listener("advertisement", _on_adv)
                    except Exception:
                        logger.debug("Ignoring remove_listener error after start_scanning failure")
                self._listener = None
                self._device = None
                raise BleakError(f"Bumble scan failed: {exc}") from exc

        async def stop(self) -> None:
            device = self._device
            if device is None:
                return
            try:
                await device.stop_scanning()
            except Exception:
                logger.debug("Ignoring BumbleBleakScanner stop_scanning error")
            finally:
                if self._listener is not None and hasattr(device, "remove_listener"):
                    try:
                        device.remove_listener("advertisement", self._listener)
                    except Exception:
                        logger.debug("Ignoring BumbleBleakScanner remove_listener error")
                self._listener = None
                self._device = None

    class BumbleBleakClient(BaseBleakClient):
        """Bleak BaseBleakClient implementation powered by BumbleBLEBackend (for aiohomekit HAP-BLE)."""

        def __init__(
            self,
            address_or_ble_device: Any,
            *,
            disconnected_callback: Callable[[], None] | None = None,
            timeout: float = 10.0,
            **_kwargs: Any,
        ) -> None:
            super().__init__(
                address_or_ble_device,
                disconnected_callback=disconnected_callback,
                timeout=timeout,
            )
            if isinstance(address_or_ble_device, BLEDevice):
                self._mac = address_or_ble_device.address.upper()
                details = getattr(address_or_ble_device, "details", None) or {}
                self._bumble_addr = details.get("bumble_address") if isinstance(details, dict) else None
            else:
                self._mac = str(address_or_ble_device).upper()
                self._bumble_addr = None

            self._connection: Any | None = None
            self._peer: Any | None = None
            self._connected = False
            self._mtu = 23
            self._notify_handlers: dict[int, Callable[[bytes], None]] = {}
            self._disconnect_listener: Callable[..., None] | None = None

        @property
        def is_connected(self) -> bool:
            return self._connected and self._connection is not None

        @property
        def mtu_size(self) -> int:
            return self._mtu

        async def connect(self, pair: bool = False, **_kwargs: Any) -> None:
            deadline = time.monotonic() + max(1.0, self._timeout)
            backend = _require_backend()
            device = await backend.ensure_started()
            target = self._bumble_addr or backend.get_known_address(self._mac) or self._mac
            unknown_type = isinstance(target, str) and not target.endswith("/P")
            remaining = max(0.5, deadline - time.monotonic())
            first_timeout = min(remaining * 0.55, 4.0) if unknown_type else remaining

            try:
                connection = await device.connect(target, timeout=first_timeout)
            except Exception as exc:
                if unknown_type:
                    fallback_timeout = max(0.5, deadline - time.monotonic())
                    try:
                        connection = await device.connect(f"{self._mac}/P", timeout=fallback_timeout)
                    except Exception as inner:
                        raise BleakError(f"Bumble connect failed for {self._mac}: {inner}") from inner
                else:
                    raise BleakError(f"Bumble connect failed for {self._mac}: {exc}") from exc

            self._connection = connection
            self._connected = True

            if hasattr(connection, "on"):
                def _on_disconnection(_reason: Any = None) -> None:
                    self._connected = False
                    if self._disconnected_callback is not None:
                        self._disconnected_callback()

                self._disconnect_listener = _on_disconnection
                connection.on("disconnection", _on_disconnection)

            try:
                peer = backend.create_peer(connection)
                self._peer = peer

                # Request larger ATT MTU for HAP-BLE (Schlage Sense expects >= 104 bytes when supported)
                if hasattr(peer, "request_mtu"):
                    try:
                        negotiated = await peer.request_mtu(247)
                        if isinstance(negotiated, int) and negotiated >= 23:
                            self._mtu = negotiated
                    except Exception:
                        logger.debug("Bumble MTU negotiation skipped for %s", self._mac)
                att_mtu = getattr(connection, "att_mtu", None)
                if isinstance(att_mtu, int) and att_mtu > self._mtu:
                    self._mtu = att_mtu

                await peer.discover_all()
                self.services = self._populate_services(peer)
            except Exception:
                await self.disconnect()
                raise

        def _populate_services(self, peer: Any) -> Any:
            collection = BleakGATTServiceCollection()
            fallback_handle = 1
            for svc in getattr(peer, "services", []) or []:
                svc_handle = int(getattr(svc, "handle", 0) or fallback_handle)
                fallback_handle += 1
                svc_uuid = _norm_uuid(getattr(svc, "uuid", ""))
                bleak_svc = BleakGATTService(svc, svc_handle, svc_uuid)
                collection.add_service(bleak_svc)

                for ch in getattr(svc, "characteristics", []) or []:
                    ch_handle = int(getattr(ch, "handle", 0) or fallback_handle)
                    fallback_handle += 1
                    ch_uuid = _norm_uuid(getattr(ch, "uuid", ""))
                    props = _properties_to_bleak_list(getattr(ch, "properties", 0))
                    bleak_ch = BleakGATTCharacteristic(
                        ch,
                        ch_handle,
                        ch_uuid,
                        props,
                        lambda: max(20, self._mtu - 3),
                        bleak_svc,
                    )
                    collection.add_characteristic(bleak_ch)

                    # peer.discover_all() already discovered descriptors (including HAP IID DC46F0FE-...)
                    for desc in list(getattr(ch, "descriptors", []) or []):
                        d_handle = int(getattr(desc, "handle", 0) or fallback_handle)
                        fallback_handle += 1
                        d_uuid = _norm_uuid(getattr(desc, "type", getattr(desc, "uuid", "")))
                        bleak_desc = BleakGATTDescriptor(desc, d_handle, d_uuid, bleak_ch)
                        collection.add_descriptor(bleak_desc)
            return collection

        async def disconnect(self) -> None:
            conn = self._connection
            listener = self._disconnect_listener
            self._connection = None
            self._disconnect_listener = None
            self._peer = None
            self._connected = False
            self._notify_handlers.clear()
            if conn is not None:
                if listener is not None and hasattr(conn, "remove_listener"):
                    try:
                        conn.remove_listener("disconnection", listener)
                    except Exception:
                        logger.debug("Ignoring BumbleBleakClient remove_listener error for %s", self._mac)
                try:
                    await conn.disconnect()
                except Exception:
                    logger.debug("Ignoring BumbleBleakClient disconnect error for %s", self._mac)

        async def pair(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def unpair(self) -> None:
            return None

        async def read_gatt_char(self, characteristic: Any, **_kwargs: Any) -> bytearray:
            if self._peer is None:
                raise BleakError("Not connected")
            raw = await self._peer.read_value(characteristic.obj)
            return bytearray(raw)

        async def write_gatt_char(
            self,
            characteristic: Any,
            data: Any,
            response: bool,
        ) -> None:
            if self._peer is None:
                raise BleakError("Not connected")
            await self._peer.write_value(characteristic.obj, bytes(data), with_response=response)

        async def read_gatt_descriptor(self, descriptor: Any, **_kwargs: Any) -> bytearray:
            if self._peer is None:
                raise BleakError("Not connected")
            raw = await self._peer.read_value(descriptor.obj)
            return bytearray(raw)

        async def write_gatt_descriptor(self, descriptor: Any, data: Any) -> None:
            if self._peer is None:
                raise BleakError("Not connected")
            await self._peer.write_value(descriptor.obj, bytes(data), with_response=True)

        async def start_notify(
            self,
            characteristic: Any,
            callback: Callable[[bytearray], None],
            **_kwargs: Any,
        ) -> None:
            if self._peer is None:
                raise BleakError("Not connected")

            def _wrapped(data: bytes) -> None:
                callback(bytearray(data))

            self._notify_handlers[characteristic.handle] = _wrapped
            await self._peer.subscribe(characteristic.obj, _wrapped)

        async def stop_notify(self, characteristic: Any) -> None:
            if self._peer is None:
                return
            handler = self._notify_handlers.pop(characteristic.handle, None)
            await self._peer.unsubscribe(characteristic.obj, handler)

    return BumbleBleakClient, BumbleBleakScanner


def install_bumble_bleak_shim(backend: BumbleBLEBackend) -> bool:
    """Register BumbleBleakClient and BumbleBleakScanner as Bleak's active platform backend.

    Enables `aiohomekit` HAP-BLE (Schlage Sense / Level Lock) to run natively on
    FreeBSD / OPNsense using Google Bumble over USB libusb.
    """
    global _ACTIVE_SHIM_BACKEND
    try:
        (
            bleak,
            BleakBackend,
            client_mod,
            scanner_mod,
            *_rest,
        ) = _load_bleak_types()
    except ImportError:
        return False

    client_cls, scanner_cls = _build_shim_classes()
    _ACTIVE_SHIM_BACKEND = backend

    if not _ORIG_HOOKS:
        _ORIG_HOOKS["bleak_client"] = getattr(bleak, "get_platform_client_backend_type", None)
        _ORIG_HOOKS["bleak_scanner"] = getattr(bleak, "get_platform_scanner_backend_type", None)
        _ORIG_HOOKS["mod_client"] = getattr(client_mod, "get_platform_client_backend_type", None)
        _ORIG_HOOKS["mod_scanner"] = getattr(scanner_mod, "get_platform_scanner_backend_type", None)

    backend_enum = getattr(BleakBackend, "BLUEZ_DBUS", next(iter(BleakBackend)))

    def _get_client_backend() -> tuple[type[Any], Any]:
        return (client_cls, backend_enum)

    def _get_scanner_backend() -> tuple[type[Any], Any]:
        return (scanner_cls, backend_enum)

    bleak.get_platform_client_backend_type = _get_client_backend  # type: ignore[assignment]
    bleak.get_platform_scanner_backend_type = _get_scanner_backend  # type: ignore[assignment]
    client_mod.get_platform_client_backend_type = _get_client_backend  # type: ignore[assignment]
    scanner_mod.get_platform_scanner_backend_type = _get_scanner_backend  # type: ignore[assignment]
    return True


def uninstall_bumble_bleak_shim() -> None:
    """Restore original Bleak platform backend hooks (primarily for test isolation)."""
    global _ACTIVE_SHIM_BACKEND
    _ACTIVE_SHIM_BACKEND = None
    if not _ORIG_HOOKS:
        return
    try:
        import bleak
        from bleak.backends import client as client_mod
        from bleak.backends import scanner as scanner_mod

        if _ORIG_HOOKS.get("bleak_client") is not None:
            bleak.get_platform_client_backend_type = _ORIG_HOOKS["bleak_client"]
        if _ORIG_HOOKS.get("bleak_scanner") is not None:
            bleak.get_platform_scanner_backend_type = _ORIG_HOOKS["bleak_scanner"]
        if _ORIG_HOOKS.get("mod_client") is not None:
            client_mod.get_platform_client_backend_type = _ORIG_HOOKS["mod_client"]
        if _ORIG_HOOKS.get("mod_scanner") is not None:
            scanner_mod.get_platform_scanner_backend_type = _ORIG_HOOKS["mod_scanner"]
    except ImportError:
        pass
    finally:
        _ORIG_HOOKS.clear()
