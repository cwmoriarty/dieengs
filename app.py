from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI

from api.routes import router
from config import Settings
from core.ble_manager import BLEManager
from core.dispatcher import CommandDispatcher
from core.registry import DeviceRegistry
from drivers.loader import load_driver_registry
from mqtt.bridge import MQTTBridge


def create_app(
    settings: Settings | None = None,
    *,
    ble_manager: BLEManager | None = None,
) -> FastAPI:
    """Application factory initializing drivers, device registry, BLE queue, and MQTT."""
    cfg = settings or Settings.from_env()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    driver_registry = load_driver_registry(
        yaml_dir=cfg.yaml_drivers_dir,
        plugins_dir=cfg.plugins_dir,
        extra_dir=cfg.extra_drivers_dir,
    )
    device_registry = DeviceRegistry.load(cfg.devices_file, driver_registry)
    ble = ble_manager or BLEManager(
        adapter=cfg.ble_adapter,
        connect_timeout=cfg.ble_connect_timeout,
        write_timeout=cfg.ble_write_timeout,
        scan_timeout=cfg.ble_scan_timeout,
        retries=cfg.ble_retries,
        retry_backoff=cfg.ble_retry_backoff,
    )
    dispatcher = CommandDispatcher(
        ble_manager=ble,
        driver_registry=driver_registry,
        device_registry=device_registry,
    )
    mqtt_bridge = (
        MQTTBridge(cfg, dispatcher)
        if (cfg.mqtt_enabled and cfg.mqtt_host)
        else None
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await ble.start()
        if mqtt_bridge is not None:
            await mqtt_bridge.start()
        try:
            yield
        finally:
            if mqtt_bridge is not None:
                await mqtt_bridge.stop()
            await ble.stop()

    fastapi_app = FastAPI(
        title="DieEngs BLE Bridge",
        version="0.1.0",
        description="Lightweight two-way BLE to HTTP/MQTT bridge",
        lifespan=lifespan,
    )
    fastapi_app.state.settings = cfg
    fastapi_app.state.ble_manager = ble
    fastapi_app.state.driver_registry = driver_registry
    fastapi_app.state.device_registry = device_registry
    fastapi_app.state.dispatcher = dispatcher
    fastapi_app.state.mqtt_bridge = mqtt_bridge
    fastapi_app.include_router(router)
    return fastapi_app


app = create_app()
