from __future__ import annotations

import asyncio
import errno
import logging
import os
import re
import secrets
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from core.automation import SceneEntry, ScheduleEntry, WebhookEntry
from core.ble_manager import (
    BLEManager,
    BleExecutionOptions,
    BleExecutionResult,
    normalize_mac,
    normalize_uuid,
    parse_hex_payload,
    validate_ble_adapter,
)
from drivers.base import BaseDriver, DriverLoadError
from drivers.loader import DriverRegistry

logger = logging.getLogger(__name__)
_DEVICE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class UnknownDeviceError(Exception):
    """Requested device, scene, schedule, or webhook is not registered."""


class DuplicateDeviceError(Exception):
    """Device name already exists when overwrite is disabled."""


class RawWriteRequest(BaseModel):
    """Validated Tier 1 raw GATT write request shared by HTTP, MQTT, and CLI."""

    mac: str = Field(..., description="Target BLE MAC address or CoreBluetooth UUID")
    characteristic_uuid: str = Field(..., description="GATT characteristic UUID")
    payload_hex: str = Field(
        ...,
        max_length=2048,
        description="Hex bytes to write (for example '570100')",
    )
    response: bool = Field(default=False, description="Use GATT write-with-response")
    adapter: str | None = Field(default=None, description="Optional BlueZ adapter (for example hci0)")
    connect_timeout: float | None = Field(default=None, gt=0, le=30.0)
    retries: int | None = Field(default=None, ge=0, le=5)

    @field_validator("adapter")
    @classmethod
    def _validate_adapter(cls, value: str | None) -> str | None:
        return validate_ble_adapter(value)


async def execute_raw_write(ble_manager: BLEManager, req: RawWriteRequest) -> BleExecutionResult:
    """Validate and execute a Tier 1 raw GATT write."""
    mac = normalize_mac(req.mac)
    uuid = normalize_uuid(req.characteristic_uuid)
    payload = parse_hex_payload(req.payload_hex)
    options = BleExecutionOptions(
        adapter=req.adapter,
        connect_timeout=req.connect_timeout,
        retries=req.retries,
    )
    return await ble_manager.write_raw(mac, uuid, payload, response=req.response, options=options)


class DeviceEntry(BaseModel):
    """One named BLE device in devices.yaml."""

    mac: str
    driver: str
    description: str = Field(default="", max_length=200)
    adapter: str | None = None
    connect_timeout: float | None = Field(default=None, gt=0, le=30.0)
    retries: int | None = Field(default=None, ge=0, le=5)
    default_params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("mac")
    @classmethod
    def _validate_mac(cls, value: str) -> str:
        return normalize_mac(value)

    @field_validator("adapter")
    @classmethod
    def _validate_adapter(cls, value: str | None) -> str | None:
        return validate_ble_adapter(value)


def validate_device_slug(raw_name: str) -> str:
    clean_name = raw_name.strip().lower()
    if not _DEVICE_NAME_RE.match(clean_name) or clean_name == "raw":
        raise ValueError(
            "Name must use lowercase letters, numbers, '_' or '-', and cannot be 'raw'."
        )
    return clean_name


class DevicesConfig(BaseModel):
    devices: dict[str, DeviceEntry] = Field(default_factory=dict)
    webhooks: dict[str, WebhookEntry] = Field(default_factory=dict)
    scenes: dict[str, SceneEntry] = Field(default_factory=dict)
    schedules: dict[str, ScheduleEntry] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize_keys(self) -> DevicesConfig:
        def _clean_map(raw_map: dict[str, Any], label: str) -> dict[str, Any]:
            out: dict[str, Any] = {}
            for raw_key, val in raw_map.items():
                clean_key = validate_device_slug(raw_key)
                if clean_key in out:
                    raise ValueError(f"Duplicate {label} name '{clean_key}' in devices.yaml.")
                out[clean_key] = val
            return out

        self.devices = _clean_map(self.devices, "device")
        self.scenes = _clean_map(self.scenes, "scene")
        self.schedules = _clean_map(self.schedules, "schedule")
        return self


@dataclass(frozen=True)
class ResolvedDevice:
    name: str
    entry: DeviceEntry
    driver: BaseDriver


class DeviceRegistry:
    """Maps friendly names to BLE MACs/drivers plus scoped webhooks, scenes, and schedules."""

    def __init__(
        self,
        devices: dict[str, DeviceEntry] | None = None,
        driver_registry: DriverRegistry | None = None,
        devices_file: Path | None = None,
        *,
        webhooks: dict[str, WebhookEntry] | None = None,
        scenes: dict[str, SceneEntry] | None = None,
        schedules: dict[str, ScheduleEntry] | None = None,
    ) -> None:
        self._devices: dict[str, DeviceEntry] = dict(devices or {})
        self._webhooks: dict[str, WebhookEntry] = dict(webhooks or {})
        self._scenes: dict[str, SceneEntry] = dict(scenes or {})
        self._schedules: dict[str, ScheduleEntry] = dict(schedules or {})
        self._driver_registry = driver_registry
        self._devices_file = devices_file
        self._lock = threading.RLock()

    @classmethod
    def load(cls, devices_file: Path, driver_registry: DriverRegistry) -> DeviceRegistry:
        if not devices_file.exists():
            logger.warning(
                "Devices file '%s' not found; starting with 0 registered devices.",
                devices_file,
            )
            return cls(devices={}, driver_registry=driver_registry, devices_file=devices_file)

        try:
            parsed = yaml.safe_load(devices_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise DriverLoadError(f"Failed to read devices config '{devices_file}': {exc}") from exc

        if parsed is None:
            parsed = {}
        if not isinstance(parsed, dict):
            raise DriverLoadError(
                f"Devices config '{devices_file}' must define a mapping at top level."
            )

        try:
            config = DevicesConfig.model_validate(parsed)
        except ValidationError as exc:
            raise DriverLoadError(f"Invalid devices config '{devices_file}':\n{exc}") from exc

        for entry in config.devices.values():
            driver_registry.get(entry.driver)

        logger.info("Loaded %d configured BLE devices from %s", len(config.devices), devices_file)
        return cls(
            devices=config.devices,
            driver_registry=driver_registry,
            devices_file=devices_file,
            webhooks=config.webhooks,
            scenes=config.scenes,
            schedules=config.schedules,
        )

    def _persist_snapshot(
        self,
        devices: dict[str, DeviceEntry],
        webhooks: dict[str, WebhookEntry] | None = None,
        scenes: dict[str, SceneEntry] | None = None,
        schedules: dict[str, ScheduleEntry] | None = None,
    ) -> None:
        if self._devices_file is None:
            return
        self._devices_file.parent.mkdir(parents=True, exist_ok=True)
        wh = self._webhooks if webhooks is None else webhooks
        sc = self._scenes if scenes is None else scenes
        sh = self._schedules if schedules is None else schedules

        payload: dict[str, Any] = {
            "devices": {
                name: devices[name].model_dump(exclude_defaults=True, exclude_none=True)
                for name in sorted(devices.keys())
            }
        }
        if wh:
            payload["webhooks"] = {
                tok: wh[tok].model_dump(exclude_defaults=True, exclude_none=True)
                for tok in sorted(wh.keys())
            }
        if sc:
            payload["scenes"] = {
                name: sc[name].model_dump(exclude_defaults=True, exclude_none=True)
                for name in sorted(sc.keys())
            }
        if sh:
            payload["schedules"] = {
                sid: sh[sid].model_dump(exclude_defaults=True, exclude_none=True)
                for sid in sorted(sh.keys())
            }

        yaml_text = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=self._devices_file.parent,
            prefix=".devices-",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(yaml_text)
            try:
                os.chmod(tmp_name, 0o600)
            except OSError:
                logger.debug("Could not chmod temp devices file '%s'", tmp_name)
            try:
                os.replace(tmp_name, self._devices_file)
            except OSError as exc:
                Path(tmp_name).unlink(missing_ok=True)
                if exc.errno not in {errno.EBUSY, errno.EXDEV}:
                    raise
                # Single-file Docker bind mounts can raise EBUSY/EXDEV on os.replace.
                direct_fd = os.open(
                    self._devices_file,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                    0o600,
                )
                with os.fdopen(direct_fd, "w", encoding="utf-8") as handle:
                    handle.write(yaml_text)
                try:
                    os.chmod(self._devices_file, 0o600)
                except OSError:
                    logger.debug("Could not chmod devices file '%s'", self._devices_file)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    def save_device(
        self,
        name: str,
        entry: DeviceEntry,
        *,
        overwrite: bool = True,
    ) -> ResolvedDevice:
        """Persist device to devices.yaml first, then swap into memory."""
        with self._lock:
            clean_name = validate_device_slug(name)
            if not overwrite and clean_name in self._devices:
                raise DuplicateDeviceError(
                    f"A device named '{clean_name}' already exists. Choose another name or edit '{clean_name}'."
                )
            if self._driver_registry is None:
                raise RuntimeError("DeviceRegistry has no DriverRegistry attached.")
            driver = self._driver_registry.get(entry.driver)

            prev = self._devices.get(clean_name)
            if prev is not None and prev.driver != entry.driver:
                self._ensure_automations_compatible(clean_name, entry, driver)

            staged = dict(self._devices)
            staged[clean_name] = entry
            self._persist_snapshot(staged)
            self._devices = staged
            return ResolvedDevice(name=clean_name, entry=entry, driver=driver)

    def _ensure_automations_compatible(
        self,
        device_name: str,
        entry: DeviceEntry,
        new_driver: BaseDriver,
    ) -> None:
        """Ensure existing webhooks, scenes, and schedules remain valid after a driver change."""
        for tok, wh in self._webhooks.items():
            if wh.device.strip().lower() == device_name:
                merged = dict(entry.default_params)
                merged.update(wh.params)
                try:
                    new_driver.validate_command(wh.command, merged or None)
                except Exception as exc:
                    raise ValueError(
                        f"Cannot switch '{device_name}' to driver '{entry.driver}': "
                        f"webhook '{wh.label or tok[:8]}' uses incompatible command '{wh.command}' ({exc})."
                    ) from exc
        for sc_name, sc in self._scenes.items():
            for step in sc.steps:
                if step.device.strip().lower() == device_name:
                    merged = dict(entry.default_params)
                    merged.update(step.params)
                    try:
                        new_driver.validate_command(step.command, merged or None)
                    except Exception as exc:
                        raise ValueError(
                            f"Cannot switch '{device_name}' to driver '{entry.driver}': "
                            f"scene '{sc_name}' uses incompatible command '{step.command}' ({exc})."
                        ) from exc
        for sid, sh in self._schedules.items():
            if sh.target_type == "device" and sh.target.strip().lower() == device_name:
                merged = dict(entry.default_params)
                merged.update(sh.params)
                try:
                    new_driver.validate_command(sh.command or "", merged or None)
                except Exception as exc:
                    raise ValueError(
                        f"Cannot switch '{device_name}' to driver '{entry.driver}': "
                        f"schedule '{sid}' uses incompatible command '{sh.command}' ({exc})."
                    ) from exc

    def _validate_device_command(
        self,
        device_name: str,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> ResolvedDevice:
        resolved = self.get(device_name)
        merged = dict(resolved.entry.default_params)
        if params:
            merged.update(params)
        resolved.driver.validate_command(command, merged or None)
        return resolved

    def remove_device(self, name: str) -> DeviceEntry:
        """Remove a device and prune dependent webhooks, scenes, and schedules atomically."""
        with self._lock:
            clean_name = name.strip().lower()
            if clean_name not in self._devices:
                raise UnknownDeviceError(f"Device '{clean_name}' is not registered in devices.yaml.")
            staged_devices = dict(self._devices)
            removed = staged_devices.pop(clean_name)

            staged_webhooks = {
                tok: wh for tok, wh in self._webhooks.items() if wh.device.strip().lower() != clean_name
            }
            staged_scenes: dict[str, SceneEntry] = {}
            removed_scenes: set[str] = set()
            for sc_name, sc in self._scenes.items():
                kept_steps = [st for st in sc.steps if st.device.strip().lower() != clean_name]
                if kept_steps:
                    staged_scenes[sc_name] = SceneEntry(label=sc.label, steps=kept_steps)
                else:
                    removed_scenes.add(sc_name)

            staged_schedules = {
                sid: sh
                for sid, sh in self._schedules.items()
                if not (
                    (sh.target_type == "device" and sh.target.strip().lower() == clean_name)
                    or (sh.target_type == "scene" and sh.target.strip().lower() in removed_scenes)
                )
            }

            self._persist_snapshot(
                staged_devices,
                webhooks=staged_webhooks,
                scenes=staged_scenes,
                schedules=staged_schedules,
            )
            self._devices = staged_devices
            self._webhooks = staged_webhooks
            self._scenes = staged_scenes
            self._schedules = staged_schedules
            return removed

    # --- Scoped Webhooks ---
    def create_webhook(self, entry: WebhookEntry) -> tuple[str, WebhookEntry]:
        with self._lock:
            resolved = self._validate_device_command(entry.device, entry.command, entry.params)
            normalized_entry = WebhookEntry(
                device=resolved.name,
                command=entry.command,
                params=entry.params,
                label=entry.label,
            )
            token = secrets.token_urlsafe(18)
            staged = dict(self._webhooks)
            staged[token] = normalized_entry
            self._persist_snapshot(self._devices, webhooks=staged)
            self._webhooks = staged
            return token, normalized_entry

    def get_webhook(self, token: str) -> WebhookEntry:
        entry = self._webhooks.get(token)
        if entry is None:
            raise UnknownDeviceError("Webhook token not found.")
        return entry

    def remove_webhook(self, token: str) -> None:
        with self._lock:
            if token not in self._webhooks:
                raise UnknownDeviceError("Webhook token not found.")
            staged = dict(self._webhooks)
            del staged[token]
            self._persist_snapshot(self._devices, webhooks=staged)
            self._webhooks = staged

    def list_webhooks(self) -> dict[str, WebhookEntry]:
        return {k: self._webhooks[k] for k in sorted(self._webhooks.keys())}

    # --- Scenes ---
    def save_scene(self, name: str, scene: SceneEntry) -> tuple[str, SceneEntry]:
        with self._lock:
            clean = validate_device_slug(name)
            for step in scene.steps:
                self._validate_device_command(step.device, step.command, step.params)
            staged = dict(self._scenes)
            staged[clean] = scene
            self._persist_snapshot(self._devices, scenes=staged)
            self._scenes = staged
            return clean, scene

    def remove_scene(self, name: str) -> None:
        with self._lock:
            clean = name.strip().lower()
            if clean not in self._scenes:
                raise UnknownDeviceError(f"Scene '{clean}' not found.")
            staged_scenes = dict(self._scenes)
            del staged_scenes[clean]
            staged_schedules = {
                sid: sh
                for sid, sh in self._schedules.items()
                if not (sh.target_type == "scene" and sh.target.strip().lower() == clean)
            }
            self._persist_snapshot(
                self._devices,
                scenes=staged_scenes,
                schedules=staged_schedules,
            )
            self._scenes = staged_scenes
            self._schedules = staged_schedules

    def list_scenes(self) -> dict[str, SceneEntry]:
        return {k: self._scenes[k] for k in sorted(self._scenes.keys())}

    async def run_scene(self, ble_manager: BLEManager, name: str) -> dict[str, Any]:
        clean = name.strip().lower()
        scene = self._scenes.get(clean)
        if scene is None:
            raise UnknownDeviceError(f"Scene '{clean}' not found.")
        results: list[dict[str, Any]] = []
        idx = 0
        total = len(scene.steps)
        while idx < total:
            step = scene.steps[idx]
            resolved = self.get(step.device)
            # Coalesce consecutive step-based commands targeting the same device into one BLE session.
            if getattr(resolved.driver, "supports_step_batching", False):
                group_steps = [step]
                j = idx + 1
                while j < total and scene.steps[j].device.strip().lower() == resolved.name:
                    group_steps.append(scene.steps[j])
                    j += 1
                if len(group_steps) > 1:
                    combined_gatt: list[Any] = []
                    step_payloads: list[list[str]] = []
                    for g_idx, g_step in enumerate(group_steps):
                        merged = dict(resolved.entry.default_params)
                        if g_step.params:
                            merged.update(g_step.params)
                        built = resolved.driver.build_steps(g_step.command, merged or None)
                        step_payloads.append([s.payload_hex for s in built])
                        if g_idx < len(group_steps) - 1 and g_step.delay_after > 0 and built:
                            last = built[-1]
                            built[-1] = type(last)(
                                characteristic_uuid=last.characteristic_uuid,
                                payload=last.payload,
                                response=last.response,
                                delay_before=last.delay_before,
                                delay_after=last.delay_after + g_step.delay_after,
                            )
                        combined_gatt.extend(built)
                    profile = getattr(resolved.driver, "profile", None)
                    options = BleExecutionOptions(
                        adapter=resolved.entry.adapter,
                        connect_timeout=resolved.entry.connect_timeout
                        or getattr(profile, "connect_timeout", None),
                        retries=(
                            resolved.entry.retries
                            if resolved.entry.retries is not None
                            else getattr(profile, "retries", None)
                        ),
                    )
                    res = await ble_manager.execute_steps(
                        resolved.entry.mac, combined_gatt, options=options
                    )
                    per_step_ms = round(res.duration_ms / len(group_steps), 2)
                    for g_step, hexes in zip(group_steps, step_payloads):
                        results.append(
                            {
                                "device": resolved.name,
                                "command": g_step.command,
                                "payloads_hex": hexes,
                                "duration_ms": per_step_ms,
                                "batched": True,
                            }
                        )
                    if group_steps[-1].delay_after > 0:
                        await asyncio.sleep(group_steps[-1].delay_after)
                    idx = j
                    continue

            resolved, res = await self.trigger(
                ble_manager,
                step.device,
                step.command,
                step.params or None,
            )
            results.append(
                {
                    "device": resolved.name,
                    "command": step.command,
                    "payloads_hex": res.payloads_hex,
                    "duration_ms": res.duration_ms,
                }
            )
            if step.delay_after > 0:
                await asyncio.sleep(step.delay_after)
            idx += 1
        return {"status": "ok", "scene": clean, "steps": results}

    # --- Schedules ---
    def save_schedule(self, sched_id: str, schedule: ScheduleEntry) -> tuple[str, ScheduleEntry]:
        with self._lock:
            clean = validate_device_slug(sched_id)
            if schedule.target_type == "scene":
                if schedule.target.strip().lower() not in self._scenes:
                    raise UnknownDeviceError(f"Scene '{schedule.target}' not found.")
            else:
                self._validate_device_command(schedule.target, schedule.command or "", schedule.params)
            staged = dict(self._schedules)
            staged[clean] = schedule
            self._persist_snapshot(self._devices, schedules=staged)
            self._schedules = staged
            return clean, schedule

    def set_schedule_enabled(self, sched_id: str, enabled: bool) -> tuple[str, ScheduleEntry]:
        with self._lock:
            clean = sched_id.strip().lower()
            existing = self._schedules.get(clean)
            if existing is None:
                raise UnknownDeviceError(f"Schedule '{clean}' not found.")
            updated = existing.model_copy(update={"enabled": enabled})
            staged = dict(self._schedules)
            staged[clean] = updated
            self._persist_snapshot(self._devices, schedules=staged)
            self._schedules = staged
            return clean, updated

    def remove_schedule(self, sched_id: str) -> None:
        with self._lock:
            clean = sched_id.strip().lower()
            if clean not in self._schedules:
                raise UnknownDeviceError(f"Schedule '{clean}' not found.")
            staged = dict(self._schedules)
            del staged[clean]
            self._persist_snapshot(self._devices, schedules=staged)
            self._schedules = staged

    def list_schedules(self) -> dict[str, ScheduleEntry]:
        return {k: self._schedules[k] for k in sorted(self._schedules.keys())}

    def devices_using_driver(self, driver_id: str) -> list[str]:
        return sorted(name for name, entry in self._devices.items() if entry.driver == driver_id)

    def mac_to_name_map(self) -> dict[str, str]:
        return {entry.mac.upper(): name for name, entry in self._devices.items()}

    def get(self, name: str) -> ResolvedDevice:
        clean_name = name.strip().lower()
        entry = self._devices.get(clean_name)
        if entry is None:
            raise UnknownDeviceError(f"Device '{clean_name}' is not registered in devices.yaml.")
        if self._driver_registry is None:
            raise RuntimeError("DeviceRegistry has no DriverRegistry attached.")
        return ResolvedDevice(
            name=clean_name,
            entry=entry,
            driver=self._driver_registry.get(entry.driver),
        )

    async def trigger(
        self,
        ble_manager: BLEManager,
        device_name: str,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[ResolvedDevice, BleExecutionResult]:
        """Resolve a named device and run a Tier 2 YAML or Tier 3 plugin command."""
        resolved = self.get(device_name)
        merged_params = dict(resolved.entry.default_params)
        if params:
            merged_params.update(params)

        options = BleExecutionOptions(
            adapter=resolved.entry.adapter,
            connect_timeout=resolved.entry.connect_timeout,
            retries=resolved.entry.retries,
        )
        result = await resolved.driver.execute(
            ble_manager,
            resolved.entry.mac,
            command,
            merged_params or None,
            options=options,
        )
        return resolved, result

    def list_devices(self) -> dict[str, DeviceEntry]:
        return {k: self._devices[k] for k in sorted(self._devices.keys())}

    def export_snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of devices, webhooks, scenes, and schedules."""
        return {
            "devices": {k: self._devices[k].model_dump() for k in sorted(self._devices.keys())},
            "webhooks": {k: self._webhooks[k].model_dump() for k in sorted(self._webhooks.keys())},
            "scenes": {k: self._scenes[k].model_dump() for k in sorted(self._scenes.keys())},
            "schedules": {k: self._schedules[k].model_dump() for k in sorted(self._schedules.keys())},
        }

    def validate_and_stage_import(
        self,
        *,
        devices: dict[str, DeviceEntry],
        webhooks: dict[str, WebhookEntry],
        scenes: dict[str, SceneEntry],
        schedules: dict[str, ScheduleEntry],
        replace: bool = False,
        driver_lookup: dict[str, Any] | None = None,
    ) -> tuple[
        dict[str, DeviceEntry],
        dict[str, WebhookEntry],
        dict[str, SceneEntry],
        dict[str, ScheduleEntry],
    ]:
        """Validate a full backup import before any disk or memory mutation."""
        if driver_lookup is None and self._driver_registry is None:
            raise RuntimeError("DeviceRegistry has no DriverRegistry attached.")

        def _get_driver(driver_id: str) -> Any:
            if driver_lookup is not None:
                drv = driver_lookup.get(driver_id)
                if drv is None:
                    raise UnknownDeviceError(f"Unknown driver '{driver_id}' referenced in backup.")
                return drv
            if self._driver_registry is None:
                raise RuntimeError("DeviceRegistry has no DriverRegistry attached.")
            return self._driver_registry.get(driver_id)

        staged_devices = {} if replace else dict(self._devices)
        for raw_name, entry in devices.items():
            clean_name = validate_device_slug(raw_name)
            _get_driver(entry.driver)
            staged_devices[clean_name] = entry

        def _validate_cmd(dev_name: str, command: str, params: dict[str, Any] | None) -> str:
            clean_dev = dev_name.strip().lower()
            dev_entry = staged_devices.get(clean_dev)
            if dev_entry is None:
                raise UnknownDeviceError(
                    f"Backup references unknown device '{clean_dev}'."
                )
            drv = _get_driver(dev_entry.driver)
            merged = dict(dev_entry.default_params)
            if params:
                merged.update(params)
            drv.validate_command(command, merged or None)
            return clean_dev

        staged_webhooks = {} if replace else dict(self._webhooks)
        for tok, wh in webhooks.items():
            clean_tok = tok.strip()
            if not re.match(r"^[A-Za-z0-9_-]{8,128}$", clean_tok):
                raise ValueError(f"Invalid webhook token '{tok}' in backup.")
            clean_dev = _validate_cmd(wh.device, wh.command, wh.params)
            staged_webhooks[clean_tok] = WebhookEntry(
                device=clean_dev,
                command=wh.command,
                params=wh.params,
                label=wh.label,
            )

        staged_scenes = {} if replace else dict(self._scenes)
        for raw_sc, sc in scenes.items():
            clean_sc = validate_device_slug(raw_sc)
            for step in sc.steps:
                _validate_cmd(step.device, step.command, step.params)
            staged_scenes[clean_sc] = sc

        staged_schedules = {} if replace else dict(self._schedules)
        for raw_sid, sh in schedules.items():
            clean_sid = validate_device_slug(raw_sid)
            if sh.target_type == "scene":
                target_sc = sh.target.strip().lower()
                if target_sc not in staged_scenes:
                    raise UnknownDeviceError(
                        f"Backup schedule '{clean_sid}' references unknown scene '{target_sc}'."
                    )
            else:
                if not sh.command:
                    raise ValueError(f"Backup schedule '{clean_sid}' is missing a device command.")
                _validate_cmd(sh.target, sh.command, sh.params)
            staged_schedules[clean_sid] = sh

        return staged_devices, staged_webhooks, staged_scenes, staged_schedules

    def commit_import(
        self,
        staged_devices: dict[str, DeviceEntry],
        staged_webhooks: dict[str, WebhookEntry],
        staged_scenes: dict[str, SceneEntry],
        staged_schedules: dict[str, ScheduleEntry],
    ) -> None:
        """Persist validated backup state atomically to devices.yaml and swap into memory."""
        with self._lock:
            self._persist_snapshot(
                staged_devices,
                webhooks=staged_webhooks,
                scenes=staged_scenes,
                schedules=staged_schedules,
            )
            self._devices = staged_devices
            self._webhooks = staged_webhooks
            self._scenes = staged_scenes
            self._schedules = staged_schedules

    def __len__(self) -> int:
        return len(self._devices)
