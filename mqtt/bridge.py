from __future__ import annotations

import asyncio
import json
import logging
import ssl
from typing import Any

from pydantic import ValidationError

from config import Settings
from core.ble_manager import BLEManager
from core.registry import DeviceEntry, DeviceRegistry, RawWriteRequest, execute_raw_write
from drivers.base import DriverMetadata

try:
    import aiomqtt
except ImportError:  # pragma: no cover
    aiomqtt = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


def build_ha_discovery_messages(
    prefix: str,
    ha_prefix: str,
    device_name: str,
    entry: DeviceEntry,
    driver_meta: DriverMetadata,
) -> list[tuple[str, dict[str, Any]]]:
    """Generate Home Assistant MQTT Discovery payloads for a registered BLE device."""
    cmds = set(driver_meta.commands.keys())
    cmd_topic = f"{prefix}/{device_name}/set"
    avail_topic = f"{prefix}/status"
    friendly = entry.description.strip() or device_name.replace("_", " ").title()
    device_block = {
        "identifiers": [f"dieengs_{device_name}", entry.mac.replace(":", "").lower()],
        "name": friendly,
        "manufacturer": driver_meta.vendor,
        "model": driver_meta.model,
    }

    messages: list[tuple[str, dict[str, Any]]] = []
    if {"open", "close"} <= cmds:
        stop_cmd = "stop" if "stop" in cmds else ("pause" if "pause" in cmds else None)
        cfg: dict[str, Any] = {
            "name": friendly,
            "unique_id": f"dieengs_{device_name}_cover",
            "command_topic": cmd_topic,
            "payload_open": "open",
            "payload_close": "close",
            "availability_topic": avail_topic,
            "device": device_block,
        }
        if stop_cmd:
            cfg["payload_stop"] = stop_cmd
        if "position" in cmds:
            cfg["set_position_topic"] = cmd_topic
            cfg["set_position_template"] = '{"command":"position","params":{"position":{{ position }}}}'
        messages.append((f"{ha_prefix}/cover/dieengs_{device_name}/config", cfg))
    elif {"lock", "unlock"} <= cmds:
        cfg = {
            "name": friendly,
            "unique_id": f"dieengs_{device_name}_lock",
            "command_topic": cmd_topic,
            "payload_lock": "lock",
            "payload_unlock": "unlock",
            "availability_topic": avail_topic,
            "device": device_block,
        }
        messages.append((f"{ha_prefix}/lock/dieengs_{device_name}/config", cfg))
    elif {"on", "off"} <= cmds and ("brightness" in cmds or "color" in cmds or "color_temp" in cmds):
        cfg = {
            "name": friendly,
            "unique_id": f"dieengs_{device_name}_light",
            "command_topic": cmd_topic,
            "payload_on": "on",
            "payload_off": "off",
            "availability_topic": avail_topic,
            "device": device_block,
        }
        if "brightness" in cmds:
            b_param = driver_meta.commands["brightness"].params.get("brightness")
            cfg["brightness_command_topic"] = cmd_topic
            cfg["brightness_scale"] = int(b_param.max) if (b_param and b_param.max) else 100
            cfg["brightness_command_template"] = (
                '{"command":"brightness","params":{"brightness":{{ value }}}}'
            )
        if "color" in cmds:
            cfg["rgb_command_topic"] = cmd_topic
            cfg["rgb_command_template"] = (
                '{"command":"color","params":{"r":{{ red }},"g":{{ green }},"b":{{ blue }}}}'
            )
        if "color_temp" in cmds:
            ct_params = driver_meta.commands["color_temp"].params
            ct_key = "kelvin" if "kelvin" in ct_params else next(iter(ct_params), "kelvin")
            ct_spec = ct_params.get(ct_key)
            cfg["color_temp_kelvin"] = True
            cfg["color_temp_command_topic"] = cmd_topic
            cfg["color_temp_command_template"] = (
                f'{{"command":"color_temp","params":{{"{ct_key}":{{{{ value }}}}}}}}'
            )
            if ct_spec and ct_spec.min is not None:
                cfg["min_kelvin"] = int(ct_spec.min)
            if ct_spec and ct_spec.max is not None:
                cfg["max_kelvin"] = int(ct_spec.max)
        messages.append((f"{ha_prefix}/light/dieengs_{device_name}/config", cfg))
    elif {"on", "off"} <= cmds:
        cfg = {
            "name": friendly,
            "unique_id": f"dieengs_{device_name}_switch",
            "command_topic": cmd_topic,
            "payload_on": "on",
            "payload_off": "off",
            "availability_topic": avail_topic,
            "device": device_block,
        }
        messages.append((f"{ha_prefix}/switch/dieengs_{device_name}/config", cfg))
    else:
        for cmd_name in sorted(driver_meta.commands.keys()):
            if driver_meta.commands[cmd_name].params:
                continue
            cfg = {
                "name": f"{friendly} {cmd_name.replace('_', ' ').title()}",
                "unique_id": f"dieengs_{device_name}_{cmd_name}",
                "command_topic": cmd_topic,
                "payload_press": cmd_name,
                "availability_topic": avail_topic,
                "device": device_block,
            }
            messages.append((f"{ha_prefix}/button/dieengs_{device_name}_{cmd_name}/config", cfg))

    return messages


class MQTTBridge:
    """Async MQTT subscriber, publisher, and Home Assistant auto-discovery bridge."""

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
        self.ha_prefix = settings.ha_discovery_prefix.strip("/") or "homeassistant"
        self._task: asyncio.Task[None] | None = None
        self._inflight_tasks: set[asyncio.Task[None]] = set()
        self._msg_sem = asyncio.Semaphore(16)
        self._stop_event = asyncio.Event()
        self._connected = False
        self._client: Any | None = None
        self._tls_ctx: ssl.SSLContext | None = None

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
        tasks = list(self._inflight_tasks)
        if self._task is not None:
            tasks.append(self._task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._inflight_tasks.clear()
        self._task = None
        self._connected = False
        self._client = None

    async def sync_device_discovery(
        self,
        device_name: str,
        entry: DeviceEntry,
        driver_meta: DriverMetadata,
    ) -> None:
        """Publish retained Home Assistant MQTT Discovery configs if connected."""
        client = self._client
        if client is None or not self._connected:
            return
        for topic, cfg in build_ha_discovery_messages(
            self.prefix, self.ha_prefix, device_name, entry, driver_meta
        ):
            try:
                await client.publish(topic, payload=json.dumps(cfg), qos=1, retain=True)
            except Exception as exc:
                logger.debug("HA discovery publish skipped for %s: %s", topic, exc)

    async def clear_device_discovery(
        self,
        device_name: str,
        entry: DeviceEntry,
        driver_meta: DriverMetadata,
    ) -> None:
        """Clear retained Home Assistant discovery entries when a device is removed."""
        client = self._client
        if client is None or not self._connected:
            return
        for topic, _ in build_ha_discovery_messages(
            self.prefix, self.ha_prefix, device_name, entry, driver_meta
        ):
            try:
                await client.publish(topic, payload="", qos=1, retain=True)
            except Exception as exc:
                logger.debug("HA discovery clear skipped for %s: %s", topic, exc)

    async def publish_sensor_readings(self, mac: str, readings: dict[str, Any]) -> None:
        """Publish decoded passive BLE sensor telemetry to MQTT if connected."""
        client = self._client
        if client is None or not self._connected or not readings:
            return
        slug = mac.replace(":", "").lower()
        try:
            await client.publish(
                f"{self.prefix}/sensors/{slug}",
                payload=json.dumps({"mac": mac, **readings}),
                qos=0,
                retain=True,
            )
        except Exception as exc:
            logger.debug("MQTT sensor publish skipped for %s: %s", mac, exc)

    async def _publish_all_discovery(self) -> None:
        for name in self.device_registry.list_devices():
            try:
                resolved = self.device_registry.get(name)
                await self.sync_device_discovery(name, resolved.entry, resolved.driver.metadata())
            except Exception as exc:
                logger.debug("Skipping HA discovery for %s: %s", name, exc)

    async def _dispatch_message(self, client: Any, topic: str, payload: bytes) -> None:
        async with self._msg_sem:
            result_topic, response_payload = await self.handle_message(topic, payload)
            if result_topic is not None and self._client is client and self._connected:
                try:
                    await client.publish(
                        result_topic,
                        payload=json.dumps(response_payload),
                        qos=0,
                        retain=False,
                    )
                except Exception as exc:
                    logger.debug("MQTT result publish skipped for %s: %s", result_topic, exc)

    async def _run_loop(self) -> None:
        if aiomqtt is None or not self.settings.mqtt_host:
            return
        backoff = 1.0
        if self.settings.mqtt_tls and self._tls_ctx is None:
            self._tls_ctx = await asyncio.to_thread(ssl.create_default_context)

        while not self._stop_event.is_set():
            tls_ctx = self._tls_ctx if self.settings.mqtt_tls else None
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
                    self._client = client
                    self._connected = True
                    backoff = 1.0
                    await client.publish(
                        f"{self.prefix}/status",
                        payload="online",
                        qos=1,
                        retain=True,
                    )
                    await client.subscribe(f"{self.prefix}/+/set")
                    await self._publish_all_discovery()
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
                            if len(self._inflight_tasks) >= 64:
                                logger.warning(
                                    "MQTT inflight task limit reached (64); dropping message on %s.",
                                    message.topic,
                                )
                                continue
                            task = asyncio.create_task(
                                self._dispatch_message(client, str(message.topic), bytes(raw_payload))
                            )
                            self._inflight_tasks.add(task)
                            task.add_done_callback(self._inflight_tasks.discard)
                    finally:
                        if self._stop_event.is_set():
                            try:
                                await client.publish(
                                    f"{self.prefix}/status",
                                    payload="offline",
                                    qos=1,
                                    retain=True,
                                    timeout=2.0,
                                )
                            except Exception:
                                logger.debug("Could not publish MQTT offline status during shutdown.")
                        self._connected = False
                        self._client = None
            except asyncio.CancelledError:
                self._connected = False
                self._client = None
                break
            except Exception as exc:
                self._connected = False
                self._client = None
                logger.warning("MQTT connection error (%s); reconnecting in %.1fs", exc, backoff)
                await self._wait_backoff(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _wait_backoff(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except TimeoutError:
            pass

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
                "warm_hit": bool(getattr(result, "warm_hit", False)),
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
                "warm_hit": bool(getattr(result, "warm_hit", False)),
            }
        except Exception as exc:
            logger.warning("MQTT device command '%s/%s' failed: %s", device_name, command, exc)
            return result_topic, {
                "status": "error",
                "device": device_name,
                "command": command or None,
                "error": str(exc),
            }
