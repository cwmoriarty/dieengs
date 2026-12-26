from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import Any, AsyncIterator

from fastapi import FastAPI

from api.routes import router
from config import Settings
from core.automation import ScheduleRunner
from core.ble_manager import BLEManager
from core.homekit_ble import (
    HomeKitBLEBridge,
    HomeKitPairingStore,
    clear_homekit_bridge,
    set_homekit_bridge,
)
from core.mdns import MDNSAdvertiser
from core.registry import DeviceRegistry
from drivers.loader import load_driver_registry
from mqtt.bridge import MQTTBridge


def create_app(
    settings: Settings | None = None,
    *,
    ble_manager: BLEManager | None = None,
) -> FastAPI:
    """Build the FastAPI application, BLE queue, driver registry, scheduler, mDNS, and MQTT bridge."""
    cfg = settings or Settings.from_env()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    custom_drivers_dir = cfg.resolved_extra_drivers_dir
    driver_registry = load_driver_registry(
        yaml_dir=cfg.yaml_drivers_dir,
        plugins_dir=cfg.plugins_dir,
        extra_dir=custom_drivers_dir,
    )
    device_registry = DeviceRegistry.load(cfg.devices_file, driver_registry)
    ble = ble_manager or BLEManager(
        adapter=cfg.ble_adapter,
        backend=cfg.ble_backend,
        connect_timeout=cfg.ble_connect_timeout,
        write_timeout=cfg.ble_write_timeout,
        scan_timeout=cfg.ble_scan_timeout,
        retries=cfg.ble_retries,
        retry_backoff=cfg.ble_retry_backoff,
    )
    mqtt_bridge = (
        MQTTBridge(cfg, ble, device_registry)
        if (cfg.mqtt_enabled and cfg.mqtt_host)
        else None
    )
    scheduler = ScheduleRunner(ble, device_registry)
    mdns = (
        MDNSAdvertiser(port=cfg.port, hostname=cfg.mdns_hostname, bind_host=cfg.host)
        if cfg.mdns_enabled
        else None
    )
    homekit_ble = HomeKitBLEBridge(HomeKitPairingStore(cfg.resolved_homekit_pairings_file))
    set_homekit_bridge(homekit_ble)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await ble.start()
        await scheduler.start()
        if mdns is not None:
            await mdns.start()
        if mqtt_bridge is not None:
            await mqtt_bridge.start()
        try:
            yield
        finally:
            if mqtt_bridge is not None:
                await mqtt_bridge.stop()
            if mdns is not None:
                await mdns.stop()
            await scheduler.stop()
            await ble.stop()
            clear_homekit_bridge(homekit_ble)

    fastapi_app = FastAPI(
        title="DieEngs BLE Bridge",
        version="0.1.4",
        description="Two-way BLE to HTTP and MQTT bridge",
        lifespan=lifespan,
    )
    fastapi_app.state.settings = cfg
    fastapi_app.state.custom_drivers_dir = custom_drivers_dir
    fastapi_app.state.ble_manager = ble
    fastapi_app.state.driver_registry = driver_registry
    fastapi_app.state.device_registry = device_registry
    fastapi_app.state.mqtt_bridge = mqtt_bridge
    fastapi_app.state.scheduler = scheduler
    fastapi_app.state.mdns = mdns
    fastapi_app.state.homekit_ble = homekit_ble
    fastapi_app.include_router(router)
    return fastapi_app


@lru_cache(maxsize=1)
def _get_default_app() -> FastAPI:
    return create_app()


def __getattr__(name: str) -> Any:
    if name == "app":
        return _get_default_app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
