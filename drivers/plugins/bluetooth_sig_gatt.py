from __future__ import annotations

from typing import Any

from core.ble_types import GattWriteStep, normalize_uuid
from drivers.base import (
    BaseDriverPlugin,
    CommandDescriptor,
    DriverMatchSpec,
    DriverMetadata,
    UnknownCommandError,
)


class BluetoothSigGattPlugin(BaseDriverPlugin):
    """Standard Bluetooth SIG GATT driver for spec-compliant BLE devices.

    Works automatically with devices advertising:
      - Immediate Alert Service (0x1802 / char 0x2A06): key finders, buzzers, tags
      - Automation IO Service (0x1815 / char 0x2A56): generic BLE switches & relays
      - Environmental Sensing (0x181A) & Battery (0x180F) via /devices/{name}/status
    """

    driver_id = "bluetooth_sig_gatt"
    name = "Bluetooth SIG Standard GATT"
    vendor = "Bluetooth SIG"
    model = "Immediate Alert / Automation IO / Sensors"
    description = (
        "Auto-supports standard Bluetooth SIG Find-Me alert tags (0x1802), "
        "Automation IO switches (0x1815), and GATT environmental/battery sensors."
    )

    _ALERT_LEVEL_UUID = normalize_uuid("2a06")
    _DIGITAL_IO_UUID = normalize_uuid("2a56")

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
                service_uuids=["1802", "1815"],
            ),
            commands={
                "alert_high": CommandDescriptor(description="Trigger high alert beep/flash (0x2A06 = 02)"),
                "alert_mild": CommandDescriptor(description="Trigger mild alert beep/flash (0x2A06 = 01)"),
                "alert_off": CommandDescriptor(description="Stop alert (0x2A06 = 00)"),
                "on": CommandDescriptor(description="Set Automation IO digital output ON (0x2A56 = 01)"),
                "off": CommandDescriptor(description="Set Automation IO digital output OFF (0x2A56 = 00)"),
            },
        )

    def build_steps(
        self,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> list[GattWriteStep]:
        self.check_keys(dict(params or {}), set())
        if command == "alert_high":
            return [GattWriteStep(characteristic_uuid=self._ALERT_LEVEL_UUID, payload=b"\x02", response=False)]
        if command == "alert_mild":
            return [GattWriteStep(characteristic_uuid=self._ALERT_LEVEL_UUID, payload=b"\x01", response=False)]
        if command == "alert_off":
            return [GattWriteStep(characteristic_uuid=self._ALERT_LEVEL_UUID, payload=b"\x00", response=False)]
        if command == "on":
            return [GattWriteStep(characteristic_uuid=self._DIGITAL_IO_UUID, payload=b"\x01", response=True)]
        if command == "off":
            return [GattWriteStep(characteristic_uuid=self._DIGITAL_IO_UUID, payload=b"\x00", response=True)]
        raise UnknownCommandError(f"Driver '{self.driver_id}' has no command '{command}'.")
