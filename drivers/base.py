from __future__ import annotations

from abc import ABC, abstractmethod
import math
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
        # Preserve intentional trailing spaces (for example 'Desk ' vs 'Desky')
        self.name_prefixes = [p.lstrip() for p in self.name_prefixes if p.strip()]
        self.name_contains = [p.lstrip() for p in self.name_contains if p.strip()]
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
    custom: bool = False
    match: DriverMatchSpec = Field(default_factory=DriverMatchSpec)
    commands: dict[str, CommandDescriptor] = Field(default_factory=dict)


class BaseDriver(ABC):
    """Interface shared by Tier 2 YAML profiles and Tier 3 Python plugins."""

    driver_id: str
    tier: Literal["yaml", "plugin"]
    custom: bool = False
    supports_step_batching: bool = True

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

    def validate_command(
        self,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        """Validate a command and its parameters without opening a BLE connection."""
        self.build_steps(command, params)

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

    @staticmethod
    def check_keys(params: dict[str, Any], allowed: set[str]) -> None:
        extra = set(params.keys()) - allowed
        if extra:
            raise InvalidCommandParamsError(f"Unknown parameters: {', '.join(sorted(extra))}")

    @staticmethod
    def require_int(
        params: dict[str, Any],
        key: str,
        min_val: int,
        max_val: int,
        *,
        default: int | None = None,
    ) -> int:
        raw = params.get(key, default)
        if raw is None:
            raise InvalidCommandParamsError(f"Missing required parameter '{key}'.")
        if isinstance(raw, bool):
            raise InvalidCommandParamsError(f"Parameter '{key}' must be an integer.")
        if isinstance(raw, float) and (not math.isfinite(raw) or not raw.is_integer()):
            raise InvalidCommandParamsError(f"Parameter '{key}' must be a finite integer.")
        try:
            value = int(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise InvalidCommandParamsError(f"Parameter '{key}' must be an integer.") from exc
        if value < min_val or value > max_val:
            raise InvalidCommandParamsError(
                f"Parameter '{key}'={value} must be between {min_val} and {max_val}."
            )
        return value
