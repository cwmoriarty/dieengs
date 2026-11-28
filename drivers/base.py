from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, model_validator

from core.ble_manager import BleExecutionOptions, BleExecutionResult, GattWriteStep, normalize_uuid

if TYPE_CHECKING:
    from core.ble_manager import BLEManager


class DriverError(Exception):
    """Base error for driver loading, lookup, and payload generation."""


class DriverLoadError(DriverError):
    """Raised when a YAML profile or Python plugin fails validation."""


class UnknownDriverError(DriverError):
    """Raised when a requested driver ID does not exist."""


class UnknownCommandError(DriverError):
    """Raised when a driver does not define the requested command."""


class InvalidCommandParamsError(DriverError):
    """Raised when command parameters fail validation."""


class ParamDescriptor(BaseModel):
    """Metadata describing one command parameter."""

    type: str
    description: str = ""
    required: bool = True
    default: Any | None = None
    min: float | None = None
    max: float | None = None
    choices: list[str] | None = None


class CommandDescriptor(BaseModel):
    """Metadata describing one driver command."""

    description: str = ""
    params: dict[str, ParamDescriptor] = Field(default_factory=dict)


class DriverMatchSpec(BaseModel):
    """BLE advertisement rules used to auto-identify compatible devices during scan."""

    name_prefixes: list[str] = Field(default_factory=list)
    name_contains: list[str] = Field(default_factory=list)
    service_uuids: list[str] = Field(default_factory=list)
    manufacturer_ids: list[int] = Field(default_factory=list)
    service_data_prefixes: dict[str, list[str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize_match(self) -> DriverMatchSpec:
        self.name_prefixes = [p.strip() for p in self.name_prefixes if p.strip()]
        self.name_contains = [p.strip() for p in self.name_contains if p.strip()]
        self.service_uuids = [normalize_uuid(u) for u in self.service_uuids]
        normalized_sd: dict[str, list[str]] = {}
        for raw_uuid, prefixes in self.service_data_prefixes.items():
            clean_prefixes = [p.strip().lower().replace(" ", "") for p in prefixes if p.strip()]
            if clean_prefixes:
                normalized_sd[normalize_uuid(raw_uuid)] = clean_prefixes
        self.service_data_prefixes = normalized_sd
        return self


class DriverMetadata(BaseModel):
    """Summary metadata exposed by GET /drivers and CLI tools."""

    id: str
    tier: Literal["yaml", "plugin"]
    name: str
    vendor: str = "Generic"
    model: str = "Unknown"
    description: str = ""
    match: DriverMatchSpec = Field(default_factory=DriverMatchSpec)
    commands: dict[str, CommandDescriptor] = Field(default_factory=dict)


class BaseDriver(ABC):
    """Interface shared by Tier 2 YAML profiles and Tier 3 Python plugins."""

    driver_id: str
    tier: Literal["yaml", "plugin"]

    @abstractmethod
    def metadata(self) -> DriverMetadata:
        """Return driver metadata and command schemas."""

    @abstractmethod
    def build_steps(
        self,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> list[GattWriteStep]:
        """Build GATT write steps for the given command and parameters."""

    async def execute(
        self,
        ble_manager: BLEManager,
        mac: str,
        command: str,
        params: dict[str, Any] | None = None,
        *,
        options: BleExecutionOptions | None = None,
    ) -> BleExecutionResult:
        """Execute a driver command through the serialized BLE queue."""
        steps = self.build_steps(command, params)
        return await ble_manager.execute_steps(mac, steps, options=options)


class BaseDriverPlugin(BaseDriver, ABC):
    """Base class for Tier 3 Python plugins with custom framing or handshakes."""

    tier: Literal["plugin"] = "plugin"
    name: str = ""
    vendor: str = "Community"
    model: str = "Custom"
    description: str = ""
