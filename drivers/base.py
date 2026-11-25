from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field

from core.ble_manager import BleExecutionResult, GattWriteStep

if TYPE_CHECKING:
    from core.ble_manager import BLEManager


class DriverError(Exception):
    """Base error for driver loading, lookup, and payload generation."""


class DriverLoadError(DriverError):
    """Raised when a YAML profile or Python plugin fails validation/loading."""


class UnknownDriverError(DriverError):
    """Raised when a referenced driver ID is not registered."""


class UnknownCommandError(DriverError):
    """Raised when a driver does not define the requested command."""


class InvalidCommandParamsError(DriverError):
    """Raised when caller parameters fail validation for a driver command."""


class ParamDescriptor(BaseModel):
    """Public metadata for a single command parameter."""

    type: str
    description: str = ""
    required: bool = True
    default: Any | None = None
    min: float | None = None
    max: float | None = None
    choices: list[str] | None = None


class CommandDescriptor(BaseModel):
    """Public metadata for a single driver command."""

    description: str = ""
    params: dict[str, ParamDescriptor] = Field(default_factory=dict)


class DriverMetadata(BaseModel):
    """Summary metadata exposed by GET /drivers and CLI tools."""

    id: str
    tier: Literal["yaml", "plugin"]
    name: str
    vendor: str = "Generic"
    model: str = "Unknown"
    description: str = ""
    commands: dict[str, CommandDescriptor] = Field(default_factory=dict)


class BaseDriver(ABC):
    """Abstract interface implemented by Tier 2 YAML profiles and Tier 3 plugins."""

    driver_id: str
    tier: Literal["yaml", "plugin"]

    @abstractmethod
    def metadata(self) -> DriverMetadata:
        """Return driver metadata and supported command schemas."""

    @abstractmethod
    def build_steps(
        self,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> list[GattWriteStep]:
        """Build one or more GATT write steps for the given command and params."""

    async def execute(
        self,
        ble_manager: BLEManager,
        mac: str,
        command: str,
        params: dict[str, Any] | None = None,
        *,
        adapter: str | None = None,
        connect_timeout: float | None = None,
        retries: int | None = None,
    ) -> BleExecutionResult:
        """Execute a driver command via the serialized BLEManager queue."""
        steps = self.build_steps(command, params)
        return await ble_manager.execute_steps(
            mac,
            steps,
            adapter=adapter,
            connect_timeout=connect_timeout,
            retries=retries,
        )


class BaseDriverPlugin(BaseDriver, ABC):
    """Base class for Tier 3 Python plugins requiring custom logic or handshakes."""

    tier: Literal["plugin"] = "plugin"
    name: str = ""
    vendor: str = "Community"
    model: str = "Custom"
    description: str = ""
