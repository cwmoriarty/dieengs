from __future__ import annotations

import asyncio
import json
import logging
import ssl
from typing import Any

from pydantic import ValidationError

from config import Settings
from core.ble_manager import BLEManager
from core.registry import DeviceRegistry, RawWriteRequest, execute_raw_write

try:
    import aiomqtt
except ImportError:  # pragma: no cover
    aiomqtt = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


class MQTTBridge:
    """Async MQTT subscriber and publisher for BLE device control."""

    def __init__(
        self,
        settings: Settings,
        ble_manager: BLEManager,
        device_registry: DeviceRegistry,
    ) -> None:
        self.settings = settings
        self.ble_manager = ble_manager
        self.device_registry = device_registry
        self.prefix = settings.mqtt_prefix.strip("/") or "dieengs"
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected

    async def start(self) -> None:
        if not self.settings.mqtt_enabled or not self.settings.mqtt_host:
            return
        if aiomqtt is None:
            raise RuntimeError(
                "MQTT is enabled (DIEENGS_MQTT_HOST set) but 'aiomqtt' is not installed."
            )
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="dieengs-mqtt-bridge")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._connected = False

    async def _run_loop(self) -> None:
        if aiomqtt is None or not self.settings.mqtt_host:
            return
        backoff = 1.0

        while not self._stop_event.is_set():
            tls_ctx = ssl.create_default_context() if self.settings.mqtt_tls else None
            will = aiomqtt.Will(
                topic=f"{self.prefix}/status",
                payload="offline",
                qos=1,
                retain=True,
            )
            try:
                async with aiomqtt.Client(
                    hostname=self.settings.mqtt_host,
                    port=self.settings.mqtt_port,
                    username=self.settings.mqtt_username,
                    password=self.settings.mqtt_password,
                    tls_context=tls_ctx,
                    will=will,
                ) as client:
                    self._connected = True
                    backoff = 1.0
                    await client.publish(
                        f"{self.prefix}/status",
                        payload="online",
                        qos=1,
                        retain=True,
                    )
                    await client.subscribe(f"{self.prefix}/+/set")
                    logger.info(
                        "Connected to MQTT broker %s:%d (prefix=%s)",
                        self.settings.mqtt_host,
                        self.settings.mqtt_port,
                        self.prefix,
                    )

                    try:
                        async for message in client.messages:
                            if self._stop_event.is_set():
                                break
                            if getattr(message, "retain", False):
                                logger.warning(
                                    "Ignoring retained MQTT command on %s to prevent unintended replay.",
                                    message.topic,
                                )
                                continue
                            raw_payload = (
                                message.payload
                                if isinstance(message.payload, (bytes, bytearray))
                                else str(message.payload).encode("utf-8")
                            )
                            result_topic, response_payload = await self.handle_message(
                                str(message.topic),
                                bytes(raw_payload),
                            )
                            if result_topic is not None:
                                await client.publish(
                                    result_topic,
                                    payload=json.dumps(response_payload),
                                    qos=0,
                                    retain=False,
                                )
                    finally:
                        if self._stop_event.is_set():
                            try:
                                await client.publish(
                                    f"{self.prefix}/status",
                                    payload="offline",
                                    qos=1,
                                    retain=True,
                                )
                            except Exception:
                                logger.debug("Could not publish MQTT offline status during shutdown.")
            except asyncio.CancelledError:
                self._connected = False
                break
            except Exception as exc:
                self._connected = False
                logger.warning("MQTT connection error (%s); reconnecting in %.1fs", exc, backoff)
                await self._wait_backoff(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _wait_backoff(self, seconds: float) -> None:
        stop_task = asyncio.create_task(self._stop_event.wait())
        sleep_task = asyncio.create_task(asyncio.sleep(seconds))
        done, pending = await asyncio.wait(
            {stop_task, sleep_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            task.result()

    async def handle_message(
        self,
        topic: str,
        payload: bytes,
    ) -> tuple[str | None, dict[str, Any]]:
        if topic == f"{self.prefix}/raw/set":
            return await self._handle_raw_message(payload)

        prefix_with_slash = f"{self.prefix}/"
        if not topic.startswith(prefix_with_slash) or not topic.endswith("/set"):
            return None, {}

        device_name = topic[len(prefix_with_slash) : -len("/set")]
        if not device_name or "/" in device_name or device_name == "raw":
            return None, {}

        return await self._handle_device_message(device_name, payload)

    async def _handle_raw_message(self, payload: bytes) -> tuple[str, dict[str, Any]]:
        result_topic = f"{self.prefix}/raw/result"
        try:
            data = json.loads(payload.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("MQTT raw payload must be a JSON object.")
            req = RawWriteRequest.model_validate(data)
            result = await execute_raw_write(self.ble_manager, req)
            return result_topic, {
                "status": "ok",
                "mac": result.mac,
                "payloads_hex": result.payloads_hex,
                "steps_executed": result.steps_executed,
                "attempts": result.attempts,
                "duration_ms": result.duration_ms,
            }
        except ValidationError as exc:
            return result_topic, {"status": "error", "error": str(exc)}
        except Exception as exc:
            logger.warning("MQTT raw command failed: %s", exc)
            return result_topic, {"status": "error", "error": str(exc)}

    async def _handle_device_message(
        self,
        device_name: str,
        payload: bytes,
    ) -> tuple[str, dict[str, Any]]:
        result_topic = f"{self.prefix}/{device_name}/result"
        command = ""
        try:
            text = payload.decode("utf-8").strip()
            if not text:
                raise ValueError("Empty MQTT payload.")
            params: dict[str, Any] | None = None
            if text.startswith("{"):
                parsed = json.loads(text)
                if not isinstance(parsed, dict) or "command" not in parsed:
                    raise ValueError("JSON payload must include a 'command' field.")
                command = str(parsed["command"]).strip()
                if "params" in parsed and isinstance(parsed["params"], dict):
                    params = parsed["params"]
                else:
                    extra = {k: v for k, v in parsed.items() if k != "command"}
                    params = extra or None
            else:
                command = text

            resolved, result = await self.device_registry.trigger(
                self.ble_manager,
                device_name,
                command,
                params,
            )
            return result_topic, {
                "status": "ok",
                "device": resolved.name,
                "driver": resolved.entry.driver,
                "command": command,
                "mac": result.mac,
                "payloads_hex": result.payloads_hex,
                "steps_executed": result.steps_executed,
                "attempts": result.attempts,
                "duration_ms": result.duration_ms,
            }
        except Exception as exc:
            logger.warning("MQTT device command '%s/%s' failed: %s", device_name, command, exc)
            return result_topic, {
                "status": "error",
                "device": device_name,
                "command": command or None,
                "error": str(exc),
            }
