from __future__ import annotations

import time
from typing import Any

from core.ble_manager import BLEManager, BleExecutionOptions, BleExecutionResult, GattWriteStep
from core.ble_types import normalize_mac
from drivers.base import (
    BaseDriverPlugin,
    CommandDescriptor,
    DriverError,
    DriverMatchSpec,
    DriverMetadata,
    UnknownCommandError,
)


class PassiveBleSensorPlugin(BaseDriverPlugin):
    """First-class monitorable driver for passive broadcast BLE sensors.

    Covers Govee hygrometers, Shelly BLU, BTHome v2, Inkbird, ThermoPro, RuuviTag,
    Qingping, Xiaomi MiBeacon, SwitchBot Meter/Contact/Motion, and ATC1441/PVVX.
    Reads live values from BLE advertisements with zero GATT connections.
    """

    driver_id = "passive_ble_sensor"
    supports_step_batching = False
    name = "Passive BLE Sensor Monitor"
    vendor = "Multi-Brand"
    model = "Govee / Shelly BLU / BTHome / Inkbird / Ruuvi / Qingping"
    description = (
        "Monitors passive broadcast BLE temperature, humidity, pressure, battery, "
        "contact, motion, and button sensors without opening a GATT connection."
    )

    def metadata(self) -> DriverMetadata:
        return DriverMetadata(
            id=self.driver_id,
            tier="plugin",
            name=self.name,
            vendor=self.vendor,
            model=self.model,
            description=self.description,
            custom=self.custom,
            match=DriverMatchSpec(),
            commands={
                "refresh": CommandDescriptor(
                    description="Run a short BLE scan to refresh live passive sensor readings"
                ),
            },
        )

    def validate_command(
        self,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        if command != "refresh":
            raise UnknownCommandError(f"Driver '{self.driver_id}' has no command '{command}'.")
        self.check_keys(dict(params or {}), set())

    def build_steps(
        self,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> list[GattWriteStep]:
        self.validate_command(command, params)
        raise DriverError(
            f"Driver '{self.driver_id}' reads passive advertisements; call execute() or GET /devices/{{name}}/status."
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
        normalized_mac = normalize_mac(mac)
        started = time.perf_counter()
        adapter = options.adapter if options else None
        await ble_manager.scan(timeout=2.5, adapter=adapter)
        duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return BleExecutionResult(
            mac=normalized_mac,
            steps_executed=1,
            attempts=1,
            duration_ms=duration_ms,
            payloads_hex=["00"],
        )
