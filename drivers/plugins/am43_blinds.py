from __future__ import annotations

from typing import Any

from core.ble_manager import GattWriteStep
from drivers.base import (
    BaseDriverPlugin,
    CommandDescriptor,
    DriverMatchSpec,
    DriverMetadata,
    InvalidCommandParamsError,
    ParamDescriptor,
    UnknownCommandError,
)


class Am43BlindsPlugin(BaseDriverPlugin):
    """Tier 3 plugin for AM43 / Zemismart / Moes 'Blind Engine' BLE shade motors.

    AM43 packets start with 00ff0000 followed by [0x9a, opcode, length, *data]
    and end with a 1-byte bitwise XOR checksum over [0x9a, opcode, length, *data].
    """

    driver_id = "am43_blinds"
    name = "AM43 / Blind Engine Roller Shade"
    vendor = "Zemismart / A-OK"
    model = "AM43 Blind Drive"
    description = "Controls AM43 beaded-chain roller shade motors (open, close, stop, position)."
    characteristic_uuid = "0000fe51-0000-1000-8000-00805f9b34fb"

    @staticmethod
    def pack_command(opcode: int, data: bytes) -> bytes:
        body = bytes([0x9A, opcode & 0xFF, len(data) & 0xFF]) + data
        checksum = 0
        for byte in body:
            checksum ^= byte
        return b"\x00\xff\x00\x00" + body + bytes([checksum])

    def metadata(self) -> DriverMetadata:
        return DriverMetadata(
            id=self.driver_id,
            tier="plugin",
            name=self.name,
            vendor=self.vendor,
            model=self.model,
            description=self.description,
            match=DriverMatchSpec(
                name_prefixes=["AM43", "Blind Engine", "BF-30"],
                service_uuids=["0000fe50-0000-1000-8000-00805f9b34fb", self.characteristic_uuid],
            ),
            commands={
                "open": CommandDescriptor(description="Open blinds (0%)"),
                "close": CommandDescriptor(description="Close blinds (100%)"),
                "stop": CommandDescriptor(description="Stop blind movement"),
                "position": CommandDescriptor(
                    description="Move blinds to target percentage (0-100)",
                    params={
                        "position": ParamDescriptor(
                            type="int",
                            description="Target closed percentage (0-100)",
                            min=0,
                            max=100,
                            default=50,
                            required=False,
                        )
                    },
                ),
            },
        )

    def build_steps(
        self,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> list[GattWriteStep]:
        args = dict(params or {})
        if command == "open":
            if args:
                raise InvalidCommandParamsError("Command 'open' takes no parameters.")
            packet = self.pack_command(0x0D, b"\x00")
        elif command == "close":
            if args:
                raise InvalidCommandParamsError("Command 'close' takes no parameters.")
            packet = self.pack_command(0x0D, b"\x64")
        elif command == "stop":
            if args:
                raise InvalidCommandParamsError("Command 'stop' takes no parameters.")
            packet = self.pack_command(0x0A, b"\xcc")
        elif command == "position":
            extra = set(args.keys()) - {"position"}
            if extra:
                raise InvalidCommandParamsError(f"Unknown parameters: {', '.join(sorted(extra))}")
            raw = args.get("position", 50)
            if isinstance(raw, bool):
                raise InvalidCommandParamsError("Parameter 'position' must be an integer.")
            try:
                pos = int(raw)
            except (TypeError, ValueError) as exc:
                raise InvalidCommandParamsError("Parameter 'position' must be an integer.") from exc
            if pos < 0 or pos > 100:
                raise InvalidCommandParamsError("Parameter 'position' must be between 0 and 100.")
            packet = self.pack_command(0x0D, bytes([pos]))
        else:
            raise UnknownCommandError(f"Driver '{self.driver_id}' has no command '{command}'.")

        return [
            GattWriteStep(
                characteristic_uuid=self.characteristic_uuid,
                payload=packet,
                response=False,
            )
        ]
