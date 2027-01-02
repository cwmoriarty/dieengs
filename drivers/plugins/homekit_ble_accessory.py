from __future__ import annotations

import math
from typing import Any

from core.ble_manager import BLEManager, BleExecutionOptions, BleExecutionResult, GattWriteStep
from core.homekit_ble import get_homekit_bridge
from drivers.base import (
    BaseDriverPlugin,
    CommandDescriptor,
    DriverError,
    DriverMatchSpec,
    DriverMetadata,
    InvalidCommandParamsError,
    ParamDescriptor,
    UnknownCommandError,
)


class HomeKitBleAccessoryPlugin(BaseDriverPlugin):
    """Universal Tier 3 HAP-BLE plugin for any Apple HomeKit-over-BLE accessory.

    Supports lights, switches, smart plugs (Eve Energy, VOCOlinc), locks (Schlage Sense,
    Level), window coverings (Eve MotionBlinds), thermostats (Eve Thermo), and sensors
    (Eve Weather/Door/Motion, Onvis) after pairing once with the 8-digit HomeKit setup code.
    """

    driver_id = "homekit_ble_accessory"
    supports_step_batching = False
    name = "HomeKit BLE Accessory (Universal)"
    vendor = "HomeKit BLE"
    model = "Eve / Nanoleaf / VOCOlinc / Schlage / Level"
    description = (
        "Universal local HAP-BLE control for HomeKit lights, plugs, switches, "
        "blinds, locks, thermostats, and sensors."
    )

    _COMMANDS = {
        "on",
        "off",
        "brightness",
        "color",
        "color_temp",
        "lock",
        "unlock",
        "position",
        "temperature",
        "identify",
    }

    def metadata(self) -> DriverMetadata:
        return DriverMetadata(
            id=self.driver_id,
            tier="plugin",
            name=self.name,
            vendor=self.vendor,
            model=self.model,
            description=self.description,
            custom=self.custom,
            match=DriverMatchSpec(
                name_prefixes=["Eve ", "Nanoleaf", "VOCOlinc", "Onvis", "Vocolinc"],
            ),
            commands={
                "on": CommandDescriptor(description="Turn light, switch, or outlet on"),
                "off": CommandDescriptor(description="Turn light, switch, or outlet off"),
                "brightness": CommandDescriptor(
                    description="Set light brightness (0-100%)",
                    params={
                        "brightness": ParamDescriptor(
                            type="int", min=0, max=100, default=80, required=False
                        )
                    },
                ),
                "color": CommandDescriptor(
                    description="Set RGB color (converted to HAP hue/saturation)",
                    params={
                        "r": ParamDescriptor(type="int", min=0, max=255, default=255, required=False),
                        "g": ParamDescriptor(type="int", min=0, max=255, default=180, required=False),
                        "b": ParamDescriptor(type="int", min=0, max=255, default=120, required=False),
                    },
                ),
                "color_temp": CommandDescriptor(
                    description="Set white color temperature (2000-6500K)",
                    params={
                        "kelvin": ParamDescriptor(type="int", min=2000, max=6500, default=3000, required=False)
                    },
                ),
                "lock": CommandDescriptor(description="Lock a HomeKit BLE deadbolt"),
                "unlock": CommandDescriptor(description="Unlock a HomeKit BLE deadbolt"),
                "position": CommandDescriptor(
                    description="Set blind / shade target position (0-100%)",
                    params={
                        "position": ParamDescriptor(type="int", min=0, max=100, default=50, required=False)
                    },
                ),
                "temperature": CommandDescriptor(
                    description="Set thermostat target temperature (10-38 C)",
                    params={
                        "temperature_c": ParamDescriptor(
                            type="float", min=10.0, max=38.0, default=21.0, required=False
                        )
                    },
                ),
                "identify": CommandDescriptor(description="Trigger accessory identify blink/beep"),
            },
        )

    def validate_command(
        self,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        if command not in self._COMMANDS:
            raise UnknownCommandError(f"Driver '{self.driver_id}' has no command '{command}'.")
        args = dict(params or {})
        if command in {"on", "off", "lock", "unlock", "identify"}:
            self.check_keys(args, set())
        elif command == "brightness":
            self.check_keys(args, {"brightness"})
            self.require_int(args, "brightness", 0, 100, default=80)
        elif command == "color":
            self.check_keys(args, {"r", "g", "b"})
            self.require_int(args, "r", 0, 255, default=255)
            self.require_int(args, "g", 0, 255, default=180)
            self.require_int(args, "b", 0, 255, default=120)
        elif command == "color_temp":
            self.check_keys(args, {"kelvin"})
            self.require_int(args, "kelvin", 2000, 6500, default=3000)
        elif command == "position":
            self.check_keys(args, {"position"})
            self.require_int(args, "position", 0, 100, default=50)
        elif command == "temperature":
            self.check_keys(args, {"temperature_c"})
            raw = args.get("temperature_c", 21.0)
            if isinstance(raw, bool):
                raise InvalidCommandParamsError("Parameter 'temperature_c' must be a number.")
            try:
                val = float(raw)
            except (TypeError, ValueError) as exc:
                raise InvalidCommandParamsError("Parameter 'temperature_c' must be a number.") from exc
            if not math.isfinite(val) or not (10.0 <= val <= 38.0):
                raise InvalidCommandParamsError("Parameter 'temperature_c' must be between 10.0 and 38.0.")

    def build_steps(
        self,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> list[GattWriteStep]:
        self.validate_command(command, params)
        raise DriverError(
            f"Driver '{self.driver_id}' uses encrypted HAP-BLE sessions; call execute() instead of build_steps()."
        )

    async def execute(
        self,
        ble_manager: BLEManager,
        mac: str,
        command: str,
        params: dict[str, Any] | None = None,
        *,
        options: BleExecutionOptions | None = None,
    ) -> BleExecutionResult:
        self.validate_command(command, params)
        timeout = (options.connect_timeout if options and options.connect_timeout else None) or 12.0
        bridge = get_homekit_bridge()
        return await bridge.execute_command(
            ble_manager,
            mac,
            command,
            params,
            timeout=timeout,
        )
