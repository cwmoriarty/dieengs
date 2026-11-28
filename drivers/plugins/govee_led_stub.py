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


class GoveeLedStubPlugin(BaseDriverPlugin):
    """Example Tier 3 Python plugin demonstrating dynamic byte packing and XOR checksums.

    Govee H6xxx BLE LED controllers use 20-byte GATT packets where byte 0 is 0x33,
    byte 1 is the command opcode, bytes 2..18 are zero-padded payload bytes, and
    byte 19 is the bitwise XOR of bytes 0..18.

    For devices requiring multi-step read/notify challenge-response handshakes
    (such as password-protected SwitchBot devices), override ``execute()`` and
    call ``await ble_manager.run_custom_session(mac, ...)``.
    """

    driver_id = "govee_led_stub"
    name = "Govee BLE LED (Tier 3 Stub)"
    vendor = "Govee"
    model = "H6xxx (Example Stub)"
    description = (
        "Starter Tier 3 plugin illustrating 20-byte frame packing with XOR checksum."
    )
    characteristic_uuid = "00010203-0405-0607-0809-0a0b0c0d2b11"

    @staticmethod
    def pack_frame(head: int, command_byte: int, payload: bytes = b"") -> bytes:
        """Build a 20-byte Govee BLE command packet with trailing XOR checksum."""
        if len(payload) > 17:
            raise ValueError("Govee payload cannot exceed 17 bytes.")
        frame = bytearray(19)
        frame[0] = head & 0xFF
        frame[1] = command_byte & 0xFF
        frame[2 : 2 + len(payload)] = payload
        checksum = 0
        for b in frame:
            checksum ^= b
        return bytes(frame) + bytes([checksum])

    @staticmethod
    def _require_int(params: dict[str, Any], key: str, min_val: int, max_val: int) -> int:
        if key not in params:
            raise InvalidCommandParamsError(f"Missing required parameter '{key}'.")
        raw = params[key]
        if isinstance(raw, bool):
            raise InvalidCommandParamsError(f"Parameter '{key}' must be an integer.")
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise InvalidCommandParamsError(f"Parameter '{key}' must be an integer.") from exc
        if isinstance(raw, float) and not raw.is_integer():
            raise InvalidCommandParamsError(f"Parameter '{key}' must be an integer.")
        if value < min_val or value > max_val:
            raise InvalidCommandParamsError(
                f"Parameter '{key}'={value} must be between {min_val} and {max_val}."
            )
        return value

    def metadata(self) -> DriverMetadata:
        return DriverMetadata(
            id=self.driver_id,
            tier="plugin",
            name=self.name,
            vendor=self.vendor,
            model=self.model,
            description=self.description,
            match=DriverMatchSpec(
                name_prefixes=["Govee_", "ihoment_", "GBK_", "Minger_"],
                manufacturer_ids=[34818],
            ),
            commands={
                "on": CommandDescriptor(description="Turn LED ON"),
                "off": CommandDescriptor(description="Turn LED OFF"),
                "brightness": CommandDescriptor(
                    description="Set brightness (0-255)",
                    params={
                        "brightness": ParamDescriptor(
                            type="int",
                            description="Brightness byte value (0-255)",
                            min=0,
                            max=255,
                        )
                    },
                ),
                "color": CommandDescriptor(
                    description="Set solid RGB color",
                    params={
                        "r": ParamDescriptor(type="int", min=0, max=255),
                        "g": ParamDescriptor(type="int", min=0, max=255),
                        "b": ParamDescriptor(type="int", min=0, max=255),
                    },
                ),
            },
        )

    @staticmethod
    def _check_keys(params: dict[str, Any], allowed: set[str]) -> None:
        extra = set(params.keys()) - allowed
        if extra:
            raise InvalidCommandParamsError(f"Unknown parameters: {', '.join(sorted(extra))}")

    def build_steps(
        self,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> list[GattWriteStep]:
        args = dict(params or {})

        if command == "on":
            self._check_keys(args, set())
            packet = self.pack_frame(0x33, 0x01, b"\x01")
        elif command == "off":
            self._check_keys(args, set())
            packet = self.pack_frame(0x33, 0x01, b"\x00")
        elif command == "brightness":
            self._check_keys(args, {"brightness"})
            level = self._require_int(args, "brightness", 0, 255)
            packet = self.pack_frame(0x33, 0x04, bytes([level]))
        elif command == "color":
            self._check_keys(args, {"r", "g", "b"})
            r = self._require_int(args, "r", 0, 255)
            g = self._require_int(args, "g", 0, 255)
            b = self._require_int(args, "b", 0, 255)
            packet = self.pack_frame(0x33, 0x05, bytes([0x02, r, g, b]))
        else:
            raise UnknownCommandError(
                f"Driver '{self.driver_id}' has no command '{command}'."
            )

        return [
            GattWriteStep(
                characteristic_uuid=self.characteristic_uuid,
                payload=packet,
                response=False,
            )
        ]
