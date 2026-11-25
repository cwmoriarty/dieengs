from __future__ import annotations

from typing import Any

from core.ble_manager import (
    BLEManager,
    BleExecutionOptions,
    BleExecutionResult,
    normalize_mac,
    normalize_uuid,
    parse_hex_payload,
)
from core.registry import DeviceRegistry, ResolvedDevice
from drivers.loader import DriverRegistry


class CommandDispatcher:
    """Shared execution path for HTTP, MQTT, and CLI commands."""

    def __init__(
        self,
        *,
        ble_manager: BLEManager,
        driver_registry: DriverRegistry,
        device_registry: DeviceRegistry,
    ) -> None:
        self.ble_manager = ble_manager
        self.driver_registry = driver_registry
        self.device_registry = device_registry

    async def execute_raw(
        self,
        *,
        mac: str,
        characteristic_uuid: str,
        payload_hex: str,
        response: bool = False,
        options: BleExecutionOptions | None = None,
    ) -> BleExecutionResult:
        """Validate and send a Tier 1 raw GATT write."""
        normalized_mac = normalize_mac(mac)
        normalized_uuid = normalize_uuid(characteristic_uuid)
        payload = parse_hex_payload(payload_hex)
        return await self.ble_manager.write_raw(
            normalized_mac,
            normalized_uuid,
            payload,
            response=response,
            options=options,
        )

    async def execute_device_command(
        self,
        device_name: str,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[ResolvedDevice, BleExecutionResult]:
        """Resolve a registered device and run a Tier 2 YAML or Tier 3 plugin command."""
        resolved = self.device_registry.get(device_name)
        merged_params: dict[str, Any] = dict(resolved.entry.default_params)
        if params:
            merged_params.update(params)

        options = BleExecutionOptions(
            adapter=resolved.entry.adapter,
            connect_timeout=resolved.entry.connect_timeout,
            retries=resolved.entry.retries,
        )
        result = await resolved.driver.execute(
            self.ble_manager,
            resolved.entry.mac,
            command,
            merged_params or None,
            options=options,
        )
        return resolved, result
