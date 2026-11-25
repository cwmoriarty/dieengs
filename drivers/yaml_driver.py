from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from core.ble_manager import BleExecutionOptions, BleExecutionResult, GattWriteStep
from drivers.base import (
    BaseDriver,
    CommandDescriptor,
    DriverError,
    DriverMetadata,
    InvalidCommandParamsError,
    ParamDescriptor,
    UnknownCommandError,
)
from drivers.schema import YamlDriverProfile

if TYPE_CHECKING:
    from core.ble_manager import BLEManager


class YamlDriver(BaseDriver):
    """Runtime Tier 2 driver backed by a validated YamlDriverProfile."""

    tier: Literal["yaml"] = "yaml"

    def __init__(self, profile: YamlDriverProfile) -> None:
        self.profile = profile
        self.driver_id = profile.id

    def metadata(self) -> DriverMetadata:
        commands_meta: dict[str, CommandDescriptor] = {}
        for cmd_name, cmd_spec in self.profile.commands.items():
            params_meta = {
                param_name: ParamDescriptor(
                    type=param_spec.type,
                    description=param_spec.description,
                    required=param_spec.required,
                    default=param_spec.default,
                    min=param_spec.min,
                    max=param_spec.max,
                    choices=list(param_spec.values.keys()) if param_spec.values else None,
                )
                for param_name, param_spec in cmd_spec.params.items()
            }
            commands_meta[cmd_name] = CommandDescriptor(
                description=cmd_spec.description,
                params=params_meta,
            )

        return DriverMetadata(
            id=self.profile.id,
            tier="yaml",
            name=self.profile.name,
            vendor=self.profile.vendor,
            model=self.profile.model,
            description=self.profile.description,
            commands=commands_meta,
        )

    def build_steps(
        self,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> list[GattWriteStep]:
        cmd_spec = self.profile.commands.get(command)
        if cmd_spec is None:
            available = ", ".join(sorted(self.profile.commands.keys()))
            raise UnknownCommandError(
                f"Driver '{self.driver_id}' has no command '{command}'. Available: {available}"
            )

        try:
            payload = cmd_spec.render_payload(params)
        except ValueError as exc:
            raise InvalidCommandParamsError(str(exc)) from exc

        characteristic_uuid = cmd_spec.characteristic_uuid or self.profile.characteristic_uuid
        if characteristic_uuid is None:
            raise DriverError(
                f"Driver '{self.driver_id}' command '{command}' has no characteristic_uuid."
            )
        response = cmd_spec.response if cmd_spec.response is not None else self.profile.response

        return [
            GattWriteStep(
                characteristic_uuid=characteristic_uuid,
                payload=payload,
                response=response,
                delay_after=cmd_spec.delay_after,
            )
        ]

    async def execute(
        self,
        ble_manager: BLEManager,
        mac: str,
        command: str,
        params: dict[str, Any] | None = None,
        *,
        options: BleExecutionOptions | None = None,
    ) -> BleExecutionResult:
        opts = options or BleExecutionOptions()
        merged_options = BleExecutionOptions(
            adapter=opts.adapter,
            connect_timeout=opts.connect_timeout or self.profile.connect_timeout,
            retries=self.profile.retries if opts.retries is None else opts.retries,
        )
        return await super().execute(
            ble_manager,
            mac,
            command,
            params,
            options=merged_options,
        )
