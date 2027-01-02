from __future__ import annotations

import asyncio
import colorsys
import errno
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.ble_manager import (
    BLEError,
    BLEManager,
    BLETimeoutError,
    BleExecutionResult,
    normalize_mac,
)

logger = logging.getLogger(__name__)

# Standard Apple HomeKit Accessory Protocol (HAP) Characteristic UUIDs
LOCK_CURRENT_STATE_UUID = "0000001d-0000-1000-8000-0026bb765291"
LOCK_TARGET_STATE_UUID = "0000001e-0000-1000-8000-0026bb765291"
BATTERY_LEVEL_UUID = "00000068-0000-1000-8000-0026bb765291"
ON_UUID = "00000025-0000-1000-8000-0026bb765291"
BRIGHTNESS_UUID = "00000008-0000-1000-8000-0026bb765291"
HUE_UUID = "00000013-0000-1000-8000-0026bb765291"
SATURATION_UUID = "0000002f-0000-1000-8000-0026bb765291"
COLOR_TEMP_UUID = "000000ce-0000-1000-8000-0026bb765291"
OUTLET_IN_USE_UUID = "00000026-0000-1000-8000-0026bb765291"
CURRENT_POSITION_UUID = "0000006d-0000-1000-8000-0026bb765291"
TARGET_POSITION_UUID = "0000007c-0000-1000-8000-0026bb765291"
CURRENT_TEMP_UUID = "00000011-0000-1000-8000-0026bb765291"
TARGET_TEMP_UUID = "00000035-0000-1000-8000-0026bb765291"
CURRENT_HUMIDITY_UUID = "00000010-0000-1000-8000-0026bb765291"
TARGET_HEATING_COOLING_UUID = "00000033-0000-1000-8000-0026bb765291"
CONTACT_SENSOR_UUID = "0000006a-0000-1000-8000-0026bb765291"
MOTION_DETECTED_UUID = "00000022-0000-1000-8000-0026bb765291"
IDENTIFY_UUID = "00000014-0000-1000-8000-0026bb765291"

_LOCK_STATE_LABELS = {
    0: "unlocked",
    1: "locked",
    2: "jammed",
    3: "unknown",
}
_SETUP_CODE_DIGITS_RE = re.compile(r"^\d{8}$")
_MS_PER_SECOND = 1000


class HomeKitBLEError(BLEError):
    """Base error for HAP-BLE pairing or control failures."""


class HomeKitNotPairedError(HomeKitBLEError):
    """Raised when attempting to control a HomeKit BLE lock that is not paired yet."""


def normalize_setup_code(raw_code: str) -> str:
    """Validate and normalize an 8-digit HomeKit setup code to XXX-XX-XXX."""
    digits = re.sub(r"[\s-]+", "", (raw_code or "").strip())
    if not _SETUP_CODE_DIGITS_RE.match(digits):
        raise ValueError("HomeKit setup code must be 8 digits (for example 123-45-678).")
    return f"{digits[:3]}-{digits[3:5]}-{digits[5:]}"


def _canonical_uuid(raw: str) -> str:
    cleaned = str(raw).strip().lower()
    if len(cleaned) <= 8:
        return f"{cleaned.zfill(8)}-0000-1000-8000-0026bb765291"
    return cleaned


def _extract_characteristic_map(accessories: Any) -> dict[str, tuple[int, int]]:
    """Map canonical characteristic UUIDs to (aid, iid) from aiohomekit accessories."""
    found: dict[str, tuple[int, int]] = {}
    if not isinstance(accessories, list):
        return found
    for acc in accessories:
        if not isinstance(acc, dict):
            continue
        aid = acc.get("aid")
        if aid is None:
            continue
        for svc in acc.get("services") or []:
            if not isinstance(svc, dict):
                continue
            for char in svc.get("characteristics") or []:
                if not isinstance(char, dict):
                    continue
                iid = char.get("iid")
                ctype = char.get("type")
                if iid is None or not ctype:
                    continue
                key = _canonical_uuid(str(ctype))
                if key not in found:
                    found[key] = (int(aid), int(iid))
    return found


def _read_char_value(results: Any, key: tuple[int, int]) -> Any:
    if not isinstance(results, dict):
        return None
    entry = results.get(key)
    if isinstance(entry, dict):
        return entry.get("value")
    return entry


class HomeKitPairingStore:
    """Persists HAP-BLE pairing keys atomically with 0600 file permissions."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = asyncio.Lock()
        self._cache_mtime_ns: int | None = None
        self._cache_records: dict[str, dict[str, Any]] | None = None

    def _read_all_sync(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            self._cache_mtime_ns = None
            self._cache_records = {}
            return {}
        try:
            mtime_ns = self.path.stat().st_mtime_ns
            if self._cache_records is not None and self._cache_mtime_ns == mtime_ns:
                return {k: dict(v) for k, v in self._cache_records.items()}
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to read HomeKit pairings from %s: %s", self.path, exc)
            return {}
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for mac, rec in raw.items():
            if isinstance(rec, dict) and isinstance(rec.get("pairing_data"), dict):
                out[mac.upper()] = rec
        self._cache_mtime_ns = mtime_ns
        self._cache_records = {k: dict(v) for k, v in out.items()}
        return out

    def _write_all_sync(self, records: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(records, indent=2, sort_keys=True) + "\n"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=".homekit_pairings.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                os.chmod(tmp_path, 0o600)
                fh.write(payload)
            os.replace(tmp_path, self.path)
            os.chmod(self.path, 0o600)
        except OSError as exc:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            # Single-file Docker bind mounts can raise EBUSY/EXDEV on os.replace.
            if exc.errno not in {errno.EBUSY, errno.EXDEV}:
                raise
            logger.debug("Atomic replace fell back to direct 0600 write for %s: %s", self.path, exc)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        try:
            self._cache_mtime_ns = self.path.stat().st_mtime_ns
        except OSError:
            self._cache_mtime_ns = None
        self._cache_records = {k: dict(v) for k, v in records.items()}

    @staticmethod
    def _public_summary(record: dict[str, Any]) -> dict[str, Any]:
        return {
            "mac": record.get("mac", ""),
            "device_id": record.get("device_id", ""),
            "name": record.get("name") or "",
            "paired_at": record.get("paired_at") or "",
            "capabilities": list(record.get("capabilities") or []),
        }

    def list_pairings(self) -> list[dict[str, Any]]:
        records = self._read_all_sync()
        return [self._public_summary(records[k]) for k in sorted(records.keys())]

    def get_pairing(self, mac: str) -> dict[str, Any] | None:
        normalized = normalize_mac(mac)
        return self._read_all_sync().get(normalized)

    async def save_pairing(
        self,
        *,
        mac: str,
        device_id: str,
        name: str,
        pairing_data: dict[str, Any],
    ) -> dict[str, Any]:
        normalized = normalize_mac(mac)
        record = {
            "mac": normalized,
            "device_id": device_id,
            "name": name,
            "paired_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "pairing_data": dict(pairing_data),
        }
        async with self._lock:
            records = await asyncio.to_thread(self._read_all_sync)
            records[normalized] = record
            await asyncio.to_thread(self._write_all_sync, records)
        return self._public_summary(record)

    async def save_capabilities(self, mac: str, capabilities: list[str]) -> None:
        normalized = normalize_mac(mac)
        clean_caps = [str(c) for c in capabilities if c]
        async with self._lock:
            records = await asyncio.to_thread(self._read_all_sync)
            if normalized not in records:
                return
            if records[normalized].get("capabilities") == clean_caps:
                return
            records[normalized]["capabilities"] = clean_caps
            await asyncio.to_thread(self._write_all_sync, records)

    async def delete_pairing(self, mac: str) -> bool:
        normalized = normalize_mac(mac)
        async with self._lock:
            records = await asyncio.to_thread(self._read_all_sync)
            if normalized not in records:
                return False
            del records[normalized]
            await asyncio.to_thread(self._write_all_sync, records)
            return True


def _default_controller_factory(char_cache: Any | None = None) -> Any:
    try:
        from aiohomekit.characteristic_cache import CharacteristicCacheMemory
        from aiohomekit.controller.ble.controller import BleController
    except ImportError as exc:
        raise HomeKitBLEError(
            "HomeKit BLE support requires 'aiohomekit'. Install it with: pip install aiohomekit"
        ) from exc
    return BleController(char_cache if char_cache is not None else CharacteristicCacheMemory())


class HomeKitBLEBridge:
    """Serialized HAP-BLE controller wrapper for Schlage Sense and HomeKit BLE locks."""

    def __init__(
        self,
        store: HomeKitPairingStore,
        *,
        controller_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.store = store
        self._custom_factory = controller_factory
        self._char_cache: Any | None = None

    def _create_controller(self) -> Any:
        if self._custom_factory is not None:
            return self._custom_factory()
        if self._char_cache is None:
            try:
                from aiohomekit.characteristic_cache import CharacteristicCacheMemory

                self._char_cache = CharacteristicCacheMemory()
            except ImportError:
                self._char_cache = None
        return _default_controller_factory(self._char_cache)

    @staticmethod
    async def _stop_scanner_only(controller: Any) -> None:
        """Stop BleController's active BLE scanner before opening a HAP GATT connection."""
        scanner = getattr(controller, "_scanner", None)
        if scanner is not None:
            try:
                await scanner.stop()
            except Exception:
                logger.debug("Ignoring BleController scanner stop cleanup error")
            finally:
                try:
                    controller._scanner = None
                except AttributeError:
                    pass

    def _find_matching_discovery(
        self,
        controller: Any,
        *,
        mac: str | None = None,
        device_id: str | None = None,
    ) -> Any | None:
        target_mac = mac.upper() if mac else None
        target_id = device_id.lower() if device_id else None
        discoveries = getattr(controller, "discoveries", None) or {}
        for hkid, disc in discoveries.items():
            if target_id and str(hkid).lower() == target_id:
                return disc
            dev = getattr(disc, "device", None)
            addr = str(getattr(dev, "address", "") or "").upper()
            if target_mac and addr == target_mac:
                return disc
            desc = getattr(disc, "description", None)
            desc_id = str(getattr(desc, "id", "") or "").lower()
            if target_id and desc_id == target_id:
                return disc
            if target_mac and desc_id.upper() == target_mac:
                return disc
        return None

    async def _wait_for_discovery(
        self,
        controller: Any,
        *,
        mac: str | None = None,
        device_id: str | None = None,
        timeout: float = 12.0,
    ) -> Any:
        deadline = time.monotonic() + max(0.5, timeout)
        while True:
            match = self._find_matching_discovery(controller, mac=mac, device_id=device_id)
            if match is not None:
                return match
            if time.monotonic() >= deadline:
                target = mac or device_id or "lock"
                raise BLETimeoutError(
                    f"HomeKit BLE accessory {target} was not found within {timeout:.1f}s. "
                    "Wake the lock and verify it is within Bluetooth range."
                )
            await asyncio.sleep(0.05)

    async def pair_accessory(
        self,
        ble_manager: BLEManager,
        mac: str,
        setup_code: str,
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """Pair a HomeKit BLE lock using its 8-digit setup code (XXX-XX-XXX)."""
        normalized_mac = normalize_mac(mac)
        formatted_code = normalize_setup_code(setup_code)

        async def _pair() -> dict[str, Any]:
            bumble_backend = getattr(ble_manager, "bumble_backend", None)
            if bumble_backend is not None:
                from core.bumble_bleak_shim import install_bumble_bleak_shim

                install_bumble_bleak_shim(bumble_backend)
            controller = self._create_controller()
            pairing: Any = None
            await controller.async_start()
            try:
                if self._custom_factory is None and getattr(controller, "_scanner", None) is None:
                    raise HomeKitBLEError(
                        "Failed to start BLE scanner for HomeKit pairing. Check your Bluetooth adapter."
                    )
                discovery = await self._wait_for_discovery(
                    controller,
                    mac=normalized_mac,
                    timeout=timeout,
                )
                await self._stop_scanner_only(controller)
                alias = f"dieengs-{normalized_mac.lower().replace(':', '')}"
                finish_pairing = await discovery.async_start_pairing(alias)
                pairing = await finish_pairing(formatted_code)
                pairing_data = dict(getattr(pairing, "pairing_data", {}) or {})
                if not pairing_data:
                    raise HomeKitBLEError("HomeKit pairing completed without returning credentials.")
                desc = getattr(discovery, "description", None)
                device_id = str(
                    pairing_data.get("AccessoryPairingID")
                    or getattr(desc, "id", "")
                    or normalized_mac
                )
                acc_name = str(
                    getattr(desc, "name", "")
                    or getattr(getattr(discovery, "device", None), "name", "")
                    or "HomeKit BLE Lock"
                )
                return await self.store.save_pairing(
                    mac=normalized_mac,
                    device_id=device_id,
                    name=acc_name,
                    pairing_data=pairing_data,
                )
            except HomeKitBLEError:
                raise
            except BLETimeoutError:
                raise
            except Exception as exc:
                raise HomeKitBLEError(
                    f"HomeKit pairing failed for {normalized_mac}: {exc}. "
                    "Verify the 8-digit setup code and make sure the lock is not paired to another hub."
                ) from exc
            finally:
                if pairing is not None:
                    try:
                        await pairing.close()
                    except Exception:
                        logger.debug("Ignoring pairing.close() error after pair for %s", normalized_mac)
                try:
                    await controller.async_stop()
                except Exception:
                    logger.debug("Ignoring controller.async_stop() error after pair for %s", normalized_mac)

        return await ble_manager.run_exclusive(_pair)

    async def _with_pairing(
        self,
        ble_manager: BLEManager,
        mac: str,
        action: Callable[[Any, dict[str, tuple[int, int]]], Awaitable[Any]],
        *,
        timeout: float = 12.0,
    ) -> Any:
        normalized_mac = normalize_mac(mac)
        record = await asyncio.to_thread(self.store.get_pairing, normalized_mac)
        if record is None:
            raise HomeKitNotPairedError(
                f"HomeKit BLE lock {normalized_mac} is not paired yet. "
                "Pair it first with its 8-digit HomeKit code via POST /homekit/pair or the web UI."
            )
        pairing_data = dict(record["pairing_data"])
        device_id = str(record.get("device_id") or pairing_data.get("AccessoryPairingID") or "")

        async def _run() -> Any:
            bumble_backend = getattr(ble_manager, "bumble_backend", None)
            if bumble_backend is not None:
                from core.bumble_bleak_shim import install_bumble_bleak_shim

                install_bumble_bleak_shim(bumble_backend)
            controller = self._create_controller()
            pairing: Any = None
            await controller.async_start()
            try:
                if self._custom_factory is None and getattr(controller, "_scanner", None) is None:
                    raise HomeKitBLEError(
                        "Failed to start BLE scanner for HomeKit BLE control. Check your Bluetooth adapter."
                    )
                await self._wait_for_discovery(
                    controller,
                    mac=normalized_mac,
                    device_id=device_id or None,
                    timeout=timeout,
                )
                await self._stop_scanner_only(controller)
                alias = f"dieengs-{normalized_mac.lower().replace(':', '')}"
                pairing = controller.load_pairing(alias, pairing_data)
                if pairing is None:
                    raise HomeKitBLEError(f"Stored HomeKit pairing data for {normalized_mac} is invalid.")
                accessories = await pairing.list_accessories_and_characteristics()
                char_map = _extract_characteristic_map(accessories)
                return await action(pairing, char_map)
            except (HomeKitBLEError, BLETimeoutError):
                raise
            except Exception as exc:
                raise HomeKitBLEError(f"HomeKit BLE operation failed for {normalized_mac}: {exc}") from exc
            finally:
                if pairing is not None:
                    try:
                        await pairing.close()
                    except Exception:
                        logger.debug("Ignoring pairing.close() error for %s", normalized_mac)
                try:
                    await controller.async_stop()
                except Exception:
                    logger.debug("Ignoring controller.async_stop() error for %s", normalized_mac)

        return await ble_manager.run_exclusive(_run)

    async def set_lock_state(
        self,
        ble_manager: BLEManager,
        mac: str,
        *,
        locked: bool,
        timeout: float = 12.0,
    ) -> BleExecutionResult:
        """Lock (True) or unlock (False) a paired HomeKit BLE lock."""
        normalized_mac = normalize_mac(mac)
        target_val = 1 if locked else 0
        started = time.perf_counter()

        async def _action(pairing: Any, char_map: dict[str, tuple[int, int]]) -> None:
            target_key = char_map.get(LOCK_TARGET_STATE_UUID)
            if target_key is None:
                raise HomeKitBLEError(
                    f"Accessory {normalized_mac} does not expose a HomeKit Lock Target State characteristic."
                )
            aid, iid = target_key
            errors = await pairing.put_characteristics([(aid, iid, target_val)])
            if isinstance(errors, dict) and errors:
                raise HomeKitBLEError(
                    f"HomeKit lock {normalized_mac} rejected state write: {errors}"
                )

        await self._with_pairing(ble_manager, normalized_mac, _action, timeout=timeout)
        duration_ms = round((time.perf_counter() - started) * _MS_PER_SECOND, 2)
        return BleExecutionResult(
            mac=normalized_mac,
            steps_executed=1,
            attempts=1,
            duration_ms=duration_ms,
            payloads_hex=[f"{target_val:02x}"],
        )

    async def get_lock_status(
        self,
        ble_manager: BLEManager,
        mac: str,
        *,
        timeout: float = 12.0,
    ) -> dict[str, Any]:
        """Read current lock state, target state, and battery level from a paired HAP-BLE lock."""
        normalized_mac = normalize_mac(mac)
        started = time.perf_counter()

        async def _action(pairing: Any, char_map: dict[str, tuple[int, int]]) -> dict[str, Any]:
            keys_to_read: list[tuple[int, int]] = []
            current_key = char_map.get(LOCK_CURRENT_STATE_UUID)
            target_key = char_map.get(LOCK_TARGET_STATE_UUID)
            battery_key = char_map.get(BATTERY_LEVEL_UUID)
            for k in (current_key, target_key, battery_key):
                if k is not None:
                    keys_to_read.append(k)
            if not keys_to_read:
                raise HomeKitBLEError(
                    f"Accessory {normalized_mac} does not expose HomeKit lock or battery characteristics."
                )
            raw_vals = await pairing.get_characteristics(keys_to_read)
            raw_current = _read_char_value(raw_vals, current_key) if current_key else None
            raw_target = _read_char_value(raw_vals, target_key) if target_key else None
            raw_battery = _read_char_value(raw_vals, battery_key) if battery_key else None

            state = _LOCK_STATE_LABELS.get(int(raw_current), "unknown") if raw_current is not None else "unknown"
            target_state = (
                _LOCK_STATE_LABELS.get(int(raw_target), "unknown") if raw_target is not None else None
            )
            battery_pct = int(raw_battery) if raw_battery is not None else None
            return {
                "mac": normalized_mac,
                "state": state,
                "target_state": target_state,
                "battery_pct": battery_pct,
            }

        result = await self._with_pairing(ble_manager, normalized_mac, _action, timeout=timeout)
        if result.get("capabilities"):
            try:
                await self.store.save_capabilities(normalized_mac, list(result["capabilities"]))
            except Exception:
                logger.debug("Skipping HomeKit capability cache update for %s", normalized_mac)
        result["duration_ms"] = round((time.perf_counter() - started) * _MS_PER_SECOND, 2)
        return result

    async def get_accessory_status(
        self,
        ble_manager: BLEManager,
        mac: str,
        *,
        timeout: float = 12.0,
    ) -> dict[str, Any]:
        """Read live state and supported commands for any paired HAP-BLE accessory."""
        normalized_mac = normalize_mac(mac)
        started = time.perf_counter()

        async def _action(pairing: Any, char_map: dict[str, tuple[int, int]]) -> dict[str, Any]:
            readable_defs = [
                ("lock_current", LOCK_CURRENT_STATE_UUID),
                ("lock_target", LOCK_TARGET_STATE_UUID),
                ("on", ON_UUID),
                ("brightness", BRIGHTNESS_UUID),
                ("hue", HUE_UUID),
                ("saturation", SATURATION_UUID),
                ("color_temp_mired", COLOR_TEMP_UUID),
                ("outlet_in_use", OUTLET_IN_USE_UUID),
                ("position", CURRENT_POSITION_UUID),
                ("target_position", TARGET_POSITION_UUID),
                ("temperature_c", CURRENT_TEMP_UUID),
                ("target_temperature_c", TARGET_TEMP_UUID),
                ("humidity_pct", CURRENT_HUMIDITY_UUID),
                ("contact_state", CONTACT_SENSOR_UUID),
                ("motion", MOTION_DETECTED_UUID),
                ("battery_pct", BATTERY_LEVEL_UUID),
            ]
            keys_to_read: list[tuple[int, int]] = []
            present: dict[str, tuple[int, int]] = {}
            for label, cuuid in readable_defs:
                k = char_map.get(cuuid)
                if k is not None:
                    present[label] = k
                    if k not in keys_to_read:
                        keys_to_read.append(k)

            capabilities: list[str] = []
            if LOCK_TARGET_STATE_UUID in char_map:
                capabilities.extend(["lock", "unlock"])
            if ON_UUID in char_map:
                capabilities.extend(["on", "off"])
            if BRIGHTNESS_UUID in char_map:
                capabilities.append("brightness")
            if HUE_UUID in char_map and SATURATION_UUID in char_map:
                capabilities.append("color")
            if COLOR_TEMP_UUID in char_map:
                capabilities.append("color_temp")
            if TARGET_POSITION_UUID in char_map:
                capabilities.append("position")
            if TARGET_TEMP_UUID in char_map:
                capabilities.append("temperature")
            if IDENTIFY_UUID in char_map:
                capabilities.append("identify")

            raw_vals = await pairing.get_characteristics(keys_to_read) if keys_to_read else {}
            readings: dict[str, Any] = {}
            for label, key in present.items():
                val = _read_char_value(raw_vals, key)
                if val is None:
                    continue
                if label == "lock_current":
                    readings["lock_state"] = _LOCK_STATE_LABELS.get(int(val), "unknown")
                elif label == "lock_target":
                    readings["target_lock_state"] = _LOCK_STATE_LABELS.get(int(val), "unknown")
                elif label == "contact_state":
                    readings["door_open"] = bool(int(val))
                elif label in {"on", "outlet_in_use", "motion"}:
                    readings[label] = bool(val)
                elif label in {"temperature_c", "target_temperature_c", "humidity_pct"}:
                    readings[label] = round(float(val), 1)
                else:
                    readings[label] = int(val)

            return {
                "mac": normalized_mac,
                "capabilities": capabilities,
                "readings": readings,
                "state": readings.get("lock_state") or ("on" if readings.get("on") else ("off" if "on" in readings else "ready")),
                "battery_pct": readings.get("battery_pct"),
            }

        result = await self._with_pairing(ble_manager, normalized_mac, _action, timeout=timeout)
        if result.get("capabilities"):
            try:
                await self.store.save_capabilities(normalized_mac, list(result["capabilities"]))
            except Exception:
                logger.debug("Skipping HomeKit capability cache update for %s", normalized_mac)
        result["duration_ms"] = round((time.perf_counter() - started) * _MS_PER_SECOND, 2)
        return result

    async def execute_command(
        self,
        ble_manager: BLEManager,
        mac: str,
        command: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 12.0,
    ) -> BleExecutionResult:
        """Execute a universal HAP-BLE command (lights, switches, plugs, locks, blinds, climate)."""
        normalized_mac = normalize_mac(mac)
        args = dict(params or {})
        started = time.perf_counter()
        written_hex: list[str] = []

        async def _action(pairing: Any, char_map: dict[str, tuple[int, int]]) -> None:
            writes: list[tuple[int, int, Any]] = []

            def _require_char(cuuid: str, label: str) -> tuple[int, int]:
                key = char_map.get(cuuid)
                if key is None:
                    raise HomeKitBLEError(
                        f"HomeKit accessory {normalized_mac} does not support '{label}'."
                    )
                return key

            if command in {"lock", "unlock"}:
                aid, iid = _require_char(LOCK_TARGET_STATE_UUID, command)
                val = 1 if command == "lock" else 0
                writes.append((aid, iid, val))
                written_hex.append(f"{val:02x}")
            elif command in {"on", "off"}:
                aid, iid = _require_char(ON_UUID, command)
                val = 1 if command == "on" else 0
                writes.append((aid, iid, val))
                written_hex.append(f"{val:02x}")
            elif command == "brightness":
                aid, iid = _require_char(BRIGHTNESS_UUID, "brightness")
                level = max(0, min(100, int(args.get("brightness", 80))))
                if ON_UUID in char_map and level > 0:
                    on_aid, on_iid = char_map[ON_UUID]
                    writes.append((on_aid, on_iid, 1))
                writes.append((aid, iid, level))
                written_hex.append(f"{level:02x}")
            elif command == "color":
                h_aid, h_iid = _require_char(HUE_UUID, "color (hue)")
                s_aid, s_iid = _require_char(SATURATION_UUID, "color (saturation)")
                r = max(0, min(255, int(args.get("r", 255))))
                g = max(0, min(255, int(args.get("g", 180))))
                b = max(0, min(255, int(args.get("b", 120))))
                h, s, _ = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
                if ON_UUID in char_map:
                    on_aid, on_iid = char_map[ON_UUID]
                    writes.append((on_aid, on_iid, 1))
                writes.append((h_aid, h_iid, round(h * 360.0, 1)))
                writes.append((s_aid, s_iid, round(s * 100.0, 1)))
                written_hex.append(f"{r:02x}{g:02x}{b:02x}")
            elif command == "color_temp":
                aid, iid = _require_char(COLOR_TEMP_UUID, "color_temp")
                kelvin = max(2000, min(6500, int(args.get("kelvin", 3000))))
                mired = max(50, min(400, round(1_000_000 / kelvin)))
                writes.append((aid, iid, mired))
                written_hex.append(f"{mired:04x}")
            elif command == "position":
                aid, iid = _require_char(TARGET_POSITION_UUID, "position")
                pos = max(0, min(100, int(args.get("position", 50))))
                writes.append((aid, iid, pos))
                written_hex.append(f"{pos:02x}")
            elif command == "temperature":
                aid, iid = _require_char(TARGET_TEMP_UUID, "temperature")
                temp = max(10.0, min(38.0, round(float(args.get("temperature_c", 21.0)), 1)))
                writes.append((aid, iid, temp))
                written_hex.append(f"{int(round(temp * 10)):04x}")
            elif command == "identify":
                aid, iid = _require_char(IDENTIFY_UUID, "identify")
                writes.append((aid, iid, 1))
                written_hex.append("01")
            else:
                raise HomeKitBLEError(f"Unsupported HomeKit BLE command '{command}'.")

            errors = await pairing.put_characteristics(writes)
            if isinstance(errors, dict) and errors:
                raise HomeKitBLEError(
                    f"HomeKit accessory {normalized_mac} rejected '{command}': {errors}"
                )

        await self._with_pairing(ble_manager, normalized_mac, _action, timeout=timeout)
        duration_ms = round((time.perf_counter() - started) * _MS_PER_SECOND, 2)
        return BleExecutionResult(
            mac=normalized_mac,
            steps_executed=max(1, len(written_hex)),
            attempts=1,
            duration_ms=duration_ms,
            payloads_hex=written_hex or ["00"],
        )

    async def unpair_accessory(
        self,
        ble_manager: BLEManager,
        mac: str,
        *,
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        """Remove local HomeKit pairing and attempt remote unpair on the lock."""
        normalized_mac = normalize_mac(mac)
        record = await asyncio.to_thread(self.store.get_pairing, normalized_mac)
        if record is None:
            return {"mac": normalized_mac, "removed": False, "remote_unpaired": False}

        remote_unpaired = False
        pairing_data = dict(record["pairing_data"])
        controller_pairing_id = pairing_data.get("iOSDevicePairingID")
        if controller_pairing_id:
            async def _remove(pairing: Any, _char_map: dict[str, tuple[int, int]]) -> None:
                await pairing.remove_pairing(controller_pairing_id)

            try:
                await self._with_pairing(ble_manager, normalized_mac, _remove, timeout=timeout)
                remote_unpaired = True
            except Exception as exc:
                logger.info(
                    "Remote HomeKit unpair skipped for %s (removing local key anyway): %s",
                    normalized_mac,
                    exc,
                )

        removed = await self.store.delete_pairing(normalized_mac)
        return {
            "mac": normalized_mac,
            "removed": removed,
            "remote_unpaired": remote_unpaired,
        }


_ACTIVE_BRIDGE: HomeKitBLEBridge | None = None


def set_homekit_bridge(bridge: HomeKitBLEBridge | None) -> None:
    """Register the active HomeKitBLEBridge used by the Tier 3 lock plugin."""
    global _ACTIVE_BRIDGE
    _ACTIVE_BRIDGE = bridge


def clear_homekit_bridge(bridge: HomeKitBLEBridge) -> None:
    """Clear the active bridge only if it still refers to the given instance."""
    global _ACTIVE_BRIDGE
    if _ACTIVE_BRIDGE is bridge:
        _ACTIVE_BRIDGE = None


def get_homekit_bridge(pairings_file: Path | None = None) -> HomeKitBLEBridge:
    """Return the active HomeKitBLEBridge, creating a default store if needed."""
    global _ACTIVE_BRIDGE
    if _ACTIVE_BRIDGE is not None:
        return _ACTIVE_BRIDGE
    if pairings_file is None:
        from config import Settings

        pairings_file = Settings.from_env().resolved_homekit_pairings_file
    _ACTIVE_BRIDGE = HomeKitBLEBridge(HomeKitPairingStore(pairings_file))
    return _ACTIVE_BRIDGE
