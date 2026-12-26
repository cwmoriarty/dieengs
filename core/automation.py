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
            raise ValueError("Select at least one day of the week (mon..sun).")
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
    """Non-blocking asyncio loop that fires enabled time schedules through the BLE queue."""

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
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._stop_event = asyncio.Event()
        self._last_fired: dict[str, str] = {}

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="dieengs-scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        tasks_to_cancel = list(self._active_tasks)
        if self._task is not None:
            tasks_to_cancel.append(self._task)
        for task in tasks_to_cancel:
            task.cancel()
        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
        self._active_tasks.clear()
        self._task = None

    async def _run_entry(self, sched_id: str, sched: ScheduleEntry) -> None:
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
            logger.info("Schedule '%s' executed (%s -> %s)", sched_id, sched.target_type, sched.target)
        except Exception as exc:
            logger.warning("Schedule '%s' failed: %s", sched_id, exc)

    async def tick(self, now: datetime | None = None, *, wait: bool = True) -> list[str]:
        """Evaluate all schedules for the current minute and dispatch matches."""
        current = now or datetime.now()
        hhmm = current.strftime("%H:%M")
        day_name = _WEEKDAY_TO_NAME[current.weekday()]
        minute_key = current.strftime("%Y-%m-%d %H:%M")

        # Prune stale keys from prior minutes or deleted schedules
        self._last_fired = {k: v for k, v in self._last_fired.items() if v == minute_key}
        fired: list[str] = []
        dispatched: list[asyncio.Task[None]] = []

        for sched_id, sched in self._device_registry.list_schedules().items():
            if not sched.enabled or sched.time != hhmm or day_name not in sched.days:
                continue
            if self._last_fired.get(sched_id) == minute_key:
                continue
            self._last_fired[sched_id] = minute_key
            fired.append(sched_id)
            task = asyncio.create_task(self._run_entry(sched_id, sched))
            self._active_tasks.add(task)
            task.add_done_callback(self._active_tasks.discard)
            dispatched.append(task)

        if wait and dispatched:
            await asyncio.gather(*dispatched, return_exceptions=True)
        return fired

    def _next_sleep_seconds(self, now: datetime | None = None) -> float:
        if self._poll_interval < 20.0:
            return self._poll_interval
        cur = now or datetime.now()
        to_next_minute = 60.0 - (cur.second + cur.microsecond / 1_000_000.0) + 0.05
        return max(0.5, min(to_next_minute, 60.5))

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.tick(wait=False)
            except Exception:
                logger.exception("ScheduleRunner tick failed; continuing loop")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._next_sleep_seconds(),
                )
            except TimeoutError:
                pass
