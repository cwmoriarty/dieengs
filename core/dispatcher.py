from __future__ import annotations

from typing import Any

from core.ble_manager import (
    BLEManager,
    BleExecutionResult,
    normalize_mac,
    normalize_uuid,
    parse_hex_payload,
)
from core.registry import DeviceRegistry, ResolvedDevice
from drivers.loader import DriverRegistry


class CommandDispatcher:
    """Unified execution layer shared across HTTP API, MQTT bridge, and CLI."""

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
        adapter: str | None = None,
        connect_timeout: float | None = None,
        retries: int | None = None,
    ) -> BleExecutionResult:
        """Validate and execute a Tier 1 raw GATT write."""
        normalized_mac = normalize_mac(mac)
        normalized_uuid = normalize_uuid(characteristic_uuid)
        payload = parse_hex_payload(payload_hex)
        return await self.ble_manager.write_raw(
            normalized_mac,
            normalized_uuid,
            payload,
            response=response,
            adapter=adapter,
            connect_timeout=connect_timeout,
            retries=retries,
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

        result = await resolved.driver.execute(
            self.ble_manager,
            resolved.entry.mac,
            command,
            merged_params or None,
            adapter=resolved.entry.adapter,
            connect_timeout=resolved.entry.connect_timeout,
            retries=resolved.entry.retries,
        )
        return resolved, result
