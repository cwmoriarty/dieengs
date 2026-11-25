from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

from core.ble_manager import normalize_mac
from drivers.base import BaseDriver, DriverLoadError
from drivers.loader import DriverRegistry

logger = logging.getLogger(__name__)


class UnknownDeviceError(Exception):
    """Raised when a requested friendly device name is not in devices.yaml."""


class DeviceEntry(BaseModel):
    """Configuration entry for one named BLE device in devices.yaml."""

    mac: str
    driver: str
    description: str = ""
    adapter: str | None = None
    connect_timeout: float | None = None
    retries: int | None = None
    default_params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("mac")
    @classmethod
    def _validate_mac(cls, value: str) -> str:
        return normalize_mac(value)

    @field_validator("connect_timeout")
    @classmethod
    def _validate_timeout(cls, value: float | None) -> float | None:
        if value is not None and value <= 0:
            raise ValueError("connect_timeout must be > 0.")
        return value

    @field_validator("retries")
    @classmethod
    def _validate_retries(cls, value: int | None) -> int | None:
        if value is not None and value < 0:
            raise ValueError("retries must be >= 0.")
        return value


class DevicesConfig(BaseModel):
    """Root structure of devices.yaml."""

    devices: dict[str, DeviceEntry] = Field(default_factory=dict)


@dataclass(frozen=True)
class ResolvedDevice:
    """Resolved friendly device name paired with its validated driver instance."""

    name: str
    entry: DeviceEntry
    driver: BaseDriver


class DeviceRegistry:
    """Registry mapping friendly names (e.g. front_door_buzzer) to MAC + driver."""

    def __init__(
        self,
        devices: dict[str, DeviceEntry] | None = None,
        driver_registry: DriverRegistry | None = None,
    ) -> None:
        self._devices: dict[str, DeviceEntry] = dict(devices or {})
        self._driver_registry = driver_registry

    @classmethod
    def load(
        cls,
        devices_file: Path,
        driver_registry: DriverRegistry,
    ) -> DeviceRegistry:
        if not devices_file.exists():
            logger.warning(
                "Devices config '%s' not found; starting with 0 registered devices (Tier 1 /raw and /scan still active).",
                devices_file,
            )
            return cls(devices={}, driver_registry=driver_registry)

        try:
            raw_text = devices_file.read_text(encoding="utf-8")
            parsed = yaml.safe_load(raw_text)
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

        for dev_name, entry in config.devices.items():
            # Verify referenced driver exists at startup so misconfigs fail loudly.
            driver_registry.get(entry.driver)
            logger.debug("Registered device '%s' -> %s (%s)", dev_name, entry.mac, entry.driver)

        logger.info("Loaded %d configured BLE devices from %s", len(config.devices), devices_file)
        return cls(devices=config.devices, driver_registry=driver_registry)

    def get(self, name: str) -> ResolvedDevice:
        entry = self._devices.get(name)
        if entry is None:
            raise UnknownDeviceError(f"Device '{name}' is not registered in devices.yaml.")
        if self._driver_registry is None:
            raise RuntimeError("DeviceRegistry has no DriverRegistry attached.")
        driver = self._driver_registry.get(entry.driver)
        return ResolvedDevice(name=name, entry=entry, driver=driver)

    def list_devices(self) -> dict[str, DeviceEntry]:
        return {k: self._devices[k] for k in sorted(self._devices.keys())}

    def __len__(self) -> int:
        return len(self._devices)
