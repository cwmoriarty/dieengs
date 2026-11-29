from __future__ import annotations

import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from core.ble_manager import (
    BLEManager,
    BleExecutionOptions,
    BleExecutionResult,
    normalize_mac,
    normalize_uuid,
    parse_hex_payload,
)
from drivers.base import BaseDriver, DriverLoadError
from drivers.loader import DriverRegistry

logger = logging.getLogger(__name__)
_DEVICE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class UnknownDeviceError(Exception):
    """Requested device name is not present in devices.yaml."""


class DuplicateDeviceError(Exception):
    """Device name already exists when overwrite is disabled."""


class RawWriteRequest(BaseModel):
    """Validated Tier 1 raw GATT write request shared by HTTP, MQTT, and CLI."""

    mac: str = Field(..., description="Target BLE MAC address or CoreBluetooth UUID")
    characteristic_uuid: str = Field(..., description="GATT characteristic UUID")
    payload_hex: str = Field(
        ...,
        max_length=2048,
        description="Hex bytes to write (for example '570100')",
    )
    response: bool = Field(default=False, description="Use GATT write-with-response")
    adapter: str | None = Field(default=None, description="Optional BlueZ adapter (for example hci0)")
    connect_timeout: float | None = Field(default=None, gt=0, le=30.0)
    retries: int | None = Field(default=None, ge=0, le=5)


async def execute_raw_write(ble_manager: BLEManager, req: RawWriteRequest) -> BleExecutionResult:
    """Validate and execute a Tier 1 raw GATT write."""
    mac = normalize_mac(req.mac)
    uuid = normalize_uuid(req.characteristic_uuid)
    payload = parse_hex_payload(req.payload_hex)
    options = BleExecutionOptions(
        adapter=req.adapter,
        connect_timeout=req.connect_timeout,
        retries=req.retries,
    )
    return await ble_manager.write_raw(mac, uuid, payload, response=req.response, options=options)


class DeviceEntry(BaseModel):
    """One named BLE device in devices.yaml."""

    mac: str
    driver: str
    description: str = Field(default="", max_length=200)
    adapter: str | None = None
    connect_timeout: float | None = Field(default=None, gt=0, le=30.0)
    retries: int | None = Field(default=None, ge=0, le=5)
    default_params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("mac")
    @classmethod
    def _validate_mac(cls, value: str) -> str:
        return normalize_mac(value)


def validate_device_slug(raw_name: str) -> str:
    clean_name = raw_name.strip().lower()
    if not _DEVICE_NAME_RE.match(clean_name) or clean_name == "raw":
        raise ValueError(
            "Device name must use lowercase letters, numbers, '_' or '-', and cannot be 'raw'."
        )
    return clean_name


class DevicesConfig(BaseModel):
    devices: dict[str, DeviceEntry] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize_device_keys(self) -> DevicesConfig:
        normalized: dict[str, DeviceEntry] = {}
        for raw_key, entry in self.devices.items():
            clean_key = validate_device_slug(raw_key)
            if clean_key in normalized:
                raise ValueError(f"Duplicate device name '{clean_key}' in devices.yaml.")
            normalized[clean_key] = entry
        self.devices = normalized
        return self


@dataclass(frozen=True)
class ResolvedDevice:
    name: str
    entry: DeviceEntry
    driver: BaseDriver


class DeviceRegistry:
    """Maps friendly names (like front_door_buzzer) to MAC addresses and drivers."""

    def __init__(
        self,
        devices: dict[str, DeviceEntry] | None = None,
        driver_registry: DriverRegistry | None = None,
        devices_file: Path | None = None,
    ) -> None:
        self._devices: dict[str, DeviceEntry] = dict(devices or {})
        self._driver_registry = driver_registry
        self._devices_file = devices_file

    @classmethod
    def load(cls, devices_file: Path, driver_registry: DriverRegistry) -> DeviceRegistry:
        if not devices_file.exists():
            logger.warning(
                "Devices file '%s' not found; starting with 0 registered devices.",
                devices_file,
            )
            return cls(devices={}, driver_registry=driver_registry, devices_file=devices_file)

        try:
            parsed = yaml.safe_load(devices_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise DriverLoadError(f"Failed to read devices config '{devices_file}': {exc}") from exc

        if parsed is None:
            parsed = {}
        if not isinstance(parsed, dict):
            raise DriverLoadError(
                f"Devices config '{devices_file}' must define a mapping at top level."
            )

        try:
            config = DevicesConfig.model_validate(parsed)
        except ValidationError as exc:
            raise DriverLoadError(f"Invalid devices config '{devices_file}':\n{exc}") from exc

        for entry in config.devices.values():
            driver_registry.get(entry.driver)

        logger.info("Loaded %d configured BLE devices from %s", len(config.devices), devices_file)
        return cls(
            devices=config.devices,
            driver_registry=driver_registry,
            devices_file=devices_file,
        )

    def _persist_snapshot(self, snapshot: dict[str, DeviceEntry]) -> None:
        if self._devices_file is None:
            return
        self._devices_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "devices": {
                name: snapshot[name].model_dump(exclude_defaults=True, exclude_none=True)
                for name in sorted(snapshot.keys())
            }
        }
        yaml_text = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=self._devices_file.parent,
            prefix=".devices-",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(yaml_text)
            try:
                os.replace(tmp_name, self._devices_file)
            except OSError:
                # Single-file Docker bind mounts raise EBUSY/EXDEV on rename; write in place.
                Path(tmp_name).unlink(missing_ok=True)
                self._devices_file.write_text(yaml_text, encoding="utf-8")
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    def save_device(
        self,
        name: str,
        entry: DeviceEntry,
        *,
        overwrite: bool = True,
    ) -> ResolvedDevice:
        """Persist device to devices.yaml first, then swap into memory."""
        clean_name = validate_device_slug(name)
        if not overwrite and clean_name in self._devices:
            raise DuplicateDeviceError(
                f"A device named '{clean_name}' already exists. Choose another name or edit '{clean_name}'."
            )
        if self._driver_registry is None:
            raise RuntimeError("DeviceRegistry has no DriverRegistry attached.")
        driver = self._driver_registry.get(entry.driver)

        staged = dict(self._devices)
        staged[clean_name] = entry
        self._persist_snapshot(staged)
        self._devices = staged
        return ResolvedDevice(name=clean_name, entry=entry, driver=driver)

    def remove_device(self, name: str) -> None:
        """Remove a device on disk first, then swap into memory."""
        clean_name = name.strip().lower()
        if clean_name not in self._devices:
            raise UnknownDeviceError(f"Device '{clean_name}' is not registered in devices.yaml.")
        staged = dict(self._devices)
        del staged[clean_name]
        self._persist_snapshot(staged)
        self._devices = staged

    def devices_using_driver(self, driver_id: str) -> list[str]:
        return sorted(name for name, entry in self._devices.items() if entry.driver == driver_id)

    def mac_to_name_map(self) -> dict[str, str]:
        return {entry.mac.upper(): name for name, entry in self._devices.items()}

    def get(self, name: str) -> ResolvedDevice:
        clean_name = name.strip().lower()
        entry = self._devices.get(clean_name)
        if entry is None:
            raise UnknownDeviceError(f"Device '{clean_name}' is not registered in devices.yaml.")
        if self._driver_registry is None:
            raise RuntimeError("DeviceRegistry has no DriverRegistry attached.")
        return ResolvedDevice(
            name=clean_name,
            entry=entry,
            driver=self._driver_registry.get(entry.driver),
        )

    async def trigger(
        self,
        ble_manager: BLEManager,
        device_name: str,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[ResolvedDevice, BleExecutionResult]:
        """Resolve a named device and run a Tier 2 YAML or Tier 3 plugin command."""
        resolved = self.get(device_name)
        merged_params = dict(resolved.entry.default_params)
        if params:
            merged_params.update(params)

        options = BleExecutionOptions(
            adapter=resolved.entry.adapter,
            connect_timeout=resolved.entry.connect_timeout,
            retries=resolved.entry.retries,
        )
        result = await resolved.driver.execute(
            ble_manager,
            resolved.entry.mac,
            command,
            merged_params or None,
            options=options,
        )
        return resolved, result

    def list_devices(self) -> dict[str, DeviceEntry]:
        return {k: self._devices[k] for k in sorted(self._devices.keys())}

    def __len__(self) -> int:
        return len(self._devices)
