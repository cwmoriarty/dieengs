from __future__ import annotations

from typing import Any

from core.ble_manager import BLEManager, BleExecutionOptions, BleExecutionResult, GattWriteStep
from core.homekit_ble import get_homekit_bridge
from drivers.base import (
    BaseDriverPlugin,
    CommandDescriptor,
    DriverError,
    DriverMatchSpec,
    DriverMetadata,
    UnknownCommandError,
)


class HomeKitBleLockPlugin(BaseDriverPlugin):
    """Tier 3 HAP-BLE plugin for Schlage Sense (BE479), Level Lock, and HomeKit BLE locks.

    Replaces the Schlage Sense Wi-Fi Adapter (BR400) locally using Apple's
    HomeKit Accessory Protocol over BLE (SRP + Curve25519 + ChaCha20-Poly1305).
    Pair the lock once with its 8-digit HomeKit setup code via POST /homekit/pair,
    the web UI, or `dieengs homekit-pair`.
    """

    driver_id = "homekit_ble_lock"
    supports_step_batching = False
    name = "HomeKit BLE Smart Lock (Schlage Sense / Level)"
    vendor = "HomeKit BLE"
    model = "Schlage Sense BE479 / HAP-BLE Lock"
    description = (
        "Local HAP-BLE lock control using your 8-digit HomeKit setup code "
        "(replaces the Schlage Sense BR400 bridge)."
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
            match=DriverMatchSpec(
                name_prefixes=["SENSE", "Schlage", "BE479", "Level"],
                name_contains=["Schlage", "BE479"],
                manufacturer_ids=[843, 2269],
            ),
            commands={
                "lock": CommandDescriptor(description="Lock the deadbolt via encrypted HAP-BLE"),
                "unlock": CommandDescriptor(description="Unlock the deadbolt via encrypted HAP-BLE"),
            },
        )

    def validate_command(
        self,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        if command not in {"lock", "unlock"}:
            raise UnknownCommandError(f"Driver '{self.driver_id}' has no command '{command}'.")
        self.check_keys(dict(params or {}), set())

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
        if command not in {"lock", "unlock"}:
            raise UnknownCommandError(f"Driver '{self.driver_id}' has no command '{command}'.")
        self.check_keys(dict(params or {}), set())
        timeout = (options.connect_timeout if options and options.connect_timeout else None) or 12.0
        bridge = get_homekit_bridge()
        return await bridge.set_lock_state(
            ble_manager,
            mac,
            locked=(command == "lock"),
            timeout=timeout,
        )
