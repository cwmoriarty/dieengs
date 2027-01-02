from __future__ import annotations

from typing import Any

from core.ble_manager import GattWriteStep
from drivers.base import (
    BaseDriverPlugin,
    CommandDescriptor,
    DriverMatchSpec,
    DriverMetadata,
    ParamDescriptor,
    UnknownCommandError,
)


class GoveeLedStubPlugin(BaseDriverPlugin):
    """Tier 3 Python plugin for Govee BLE RGB lights with 20-byte XOR framing.

    Govee H6xxx BLE LED controllers use 20-byte GATT packets where byte 0 is 0x33,
    byte 1 is the command opcode, bytes 2..18 are zero-padded payload bytes, and
    byte 19 is the bitwise XOR of bytes 0..18.
    """

    driver_id = "govee_led_stub"
    name = "Govee BLE RGB Light"
    vendor = "Govee"
    model = "H6xxx Series"
    description = "Controls Govee BLE RGB lights with 20-byte XOR-checked frames."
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
        for byte in frame:
            checksum ^= byte
        return bytes(frame) + bytes([checksum])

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
                name_prefixes=["Govee_H6", "ihoment_H6", "GBK_H6", "Minger_", "Govee_H7", "ihoment_H7"],
                service_uuids=["00010203-0405-0607-0809-0a0b0c0d1910"],
            ),
            commands={
                "on": CommandDescriptor(description="Turn light on"),
                "off": CommandDescriptor(description="Turn light off"),
                "brightness": CommandDescriptor(
                    description="Set brightness (0-255)",
                    params={
                        "brightness": ParamDescriptor(
                            type="int",
                            description="Brightness level (0-255)",
                            min=0,
                            max=255,
                            default=200,
                            required=False,
                        )
                    },
                ),
                "color": CommandDescriptor(
                    description="Set solid RGB color",
                    params={
                        "r": ParamDescriptor(type="int", min=0, max=255, default=255, required=False),
                        "g": ParamDescriptor(type="int", min=0, max=255, default=180, required=False),
                        "b": ParamDescriptor(type="int", min=0, max=255, default=120, required=False),
                    },
                ),
                "color_temp": CommandDescriptor(
                    description="Set white color temperature (2000-6500K)",
                    params={
                        "kelvin": ParamDescriptor(type="int", min=2000, max=6500, default=3000, required=False),
                    },
                ),
                "keepalive": CommandDescriptor(description="Send Govee BLE keep-alive frame"),
            },
        )

    def build_steps(
        self,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> list[GattWriteStep]:
        args = dict(params or {})

        if command == "on":
            self.check_keys(args, set())
            packet = self.pack_frame(0x33, 0x01, b"\x01")
        elif command == "off":
            self.check_keys(args, set())
            packet = self.pack_frame(0x33, 0x01, b"\x00")
        elif command == "brightness":
            self.check_keys(args, {"brightness"})
            level = self.require_int(args, "brightness", 0, 255, default=200)
            packet = self.pack_frame(0x33, 0x04, bytes([level]))
        elif command == "color":
            self.check_keys(args, {"r", "g", "b"})
            r = self.require_int(args, "r", 0, 255, default=255)
            g = self.require_int(args, "g", 0, 255, default=180)
            b = self.require_int(args, "b", 0, 255, default=120)
            packet = self.pack_frame(0x33, 0x05, bytes([0x02, r, g, b]))
        elif command == "color_temp":
            self.check_keys(args, {"kelvin"})
            kelvin = self.require_int(args, "kelvin", 2000, 6500, default=3000)
            # Map 2000K..6500K onto warm->cool RGB balance in Govee white mode (0x01 flag)
            ratio = (kelvin - 2000) / 4500.0
            warm_r = 255
            warm_g = max(140, min(255, round(155 + ratio * 100)))
            warm_b = max(60, min(255, round(60 + ratio * 195)))
            packet = self.pack_frame(
                0x33, 0x05, bytes([0x02, 0xFF, 0xFF, 0xFF, 0x01, warm_r, warm_g, warm_b])
            )
        elif command == "keepalive":
            self.check_keys(args, set())
            packet = self.pack_frame(0xAA, 0x01, b"")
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
