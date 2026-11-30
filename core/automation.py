from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

if TYPE_CHECKING:
    from core.ble_manager import BLEManager
    from core.registry import DeviceRegistry

logger = logging.getLogger(__name__)

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_VALID_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_WEEKDAY_TO_NAME = {idx: name for idx, name in enumerate(_VALID_DAYS)}


class WebhookEntry(BaseModel):
    """Scoped capability token bound to one device command."""

    device: str
    command: str
    params: dict[str, Any] = Field(default_factory=dict)
    label: str = Field(default="", max_length=120)


class SceneStep(BaseModel):
    """Single step in a multi-device scene."""

    device: str
    command: str
    params: dict[str, Any] = Field(default_factory=dict)
    delay_after: float = Field(default=0.0, ge=0.0, le=10.0)


class SceneEntry(BaseModel):
    """Named sequence of BLE commands executed in order."""

    label: str = Field(default="", max_length=120)
    steps: list[SceneStep] = Field(min_length=1, max_length=20)


class ScheduleEntry(BaseModel):
    """Time-of-day schedule triggering a device command or scene."""

    label: str = Field(default="", max_length=120)
    time: str = Field(..., description="24-hour local time HH:MM (for example '07:00')")
    days: list[str] = Field(default_factory=lambda: list(_VALID_DAYS))
    target_type: Literal["device", "scene"] = "device"
    target: str
    command: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True

    @field_validator("time")
    @classmethod
    def _validate_time(cls, value: str) -> str:
        clean = value.strip()
        if not _TIME_RE.match(clean):
            raise ValueError("Schedule time must be in 24-hour HH:MM format (for example '07:00').")
        return clean

    @field_validator("days")
    @classmethod
    def _validate_days(cls, value: list[str]) -> list[str]:
        cleaned = [d.strip().lower()[:3] for d in value if d.strip()]
        if not cleaned:
            return list(_VALID_DAYS)
        invalid = [d for d in cleaned if d not in _VALID_DAYS]
        if invalid:
            raise ValueError(f"Invalid schedule day(s): {', '.join(invalid)}. Use mon..sun.")
        return list(dict.fromkeys(cleaned))

    @model_validator(mode="after")
    def _validate_target(self) -> ScheduleEntry:
        if self.target_type == "device" and not (self.command and self.command.strip()):
            raise ValueError("Device schedules must specify a 'command'.")
        return self


class ScheduleRunner:
    """Lightweight asyncio loop that fires enabled time schedules through the BLE queue."""

    def __init__(
        self,
        ble_manager: BLEManager,
        device_registry: DeviceRegistry,
        *,
        poll_interval: float = 20.0,
    ) -> None:
        self._ble_manager = ble_manager
        self._device_registry = device_registry
        self._poll_interval = max(1.0, poll_interval)
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._last_fired: dict[str, str] = {}

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="dieengs-scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def tick(self, now: datetime | None = None) -> list[str]:
        """Evaluate all schedules for the current minute and execute matches."""
        current = now or datetime.now()
        hhmm = current.strftime("%H:%M")
        day_name = _WEEKDAY_TO_NAME[current.weekday()]
        minute_key = current.strftime("%Y-%m-%d %H:%M")
        fired: list[str] = []

        for sched_id, sched in self._device_registry.list_schedules().items():
            if not sched.enabled or sched.time != hhmm or day_name not in sched.days:
                continue
            if self._last_fired.get(sched_id) == minute_key:
                continue
            self._last_fired[sched_id] = minute_key
            try:
                if sched.target_type == "scene":
                    await self._device_registry.run_scene(self._ble_manager, sched.target)
                else:
                    await self._device_registry.trigger(
                        self._ble_manager,
                        sched.target,
                        sched.command or "",
                        sched.params or None,
                    )
                fired.append(sched_id)
                logger.info("Schedule '%s' executed (%s -> %s)", sched_id, sched.target_type, sched.target)
            except Exception as exc:
                logger.warning("Schedule '%s' failed: %s", sched_id, exc)
        return fired

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.tick()
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._poll_interval)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                break
