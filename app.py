from __future__ import annotations

import logging
import os
import tempfile
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware

from api.routes import EventBroadcaster, FailedAuthLimiter, router
from config import Settings
from core.automation import ScheduleRunner
from core.ble_manager import BLEManager
from core.demo import DemoBLEBackend, seed_demo_registry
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

logger = logging.getLogger(__name__)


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
    if cfg.auto_generated_api_key_path is not None:
        logger.info(
            "DIEENGS_AUTO_AUTH enabled: persisted API key at %s (0600).",
            cfg.auto_generated_api_key_path,
        )

    custom_drivers_dir = cfg.resolved_extra_drivers_dir
    driver_registry = load_driver_registry(
        yaml_dir=cfg.yaml_drivers_dir,
        plugins_dir=cfg.plugins_dir,
        extra_dir=custom_drivers_dir,
    )
    devices_file = cfg.devices_file
    if cfg.demo_mode and not os.getenv("DIEENGS_DEVICES_FILE"):
        demo_dir = Path(tempfile.gettempdir()) / "dieengs-demo"
        demo_dir.mkdir(parents=True, exist_ok=True)
        devices_file = demo_dir / "devices.yaml"
        custom_drivers_dir = demo_dir / "custom_drivers"
    device_registry = DeviceRegistry.load(devices_file, driver_registry)
    if cfg.demo_mode:
        seed_demo_registry(device_registry)
    event_bus = EventBroadcaster()
    auth_limiter = FailedAuthLimiter()

    def _emit_stats(ble_stats: dict[str, Any]) -> None:
        event_bus.publish("stats", {"ble_stats": ble_stats})

    if ble_manager is not None:
        ble = ble_manager
    elif cfg.demo_mode:
        demo_backend = DemoBLEBackend()
        ble = BLEManager(
            adapter=None,
            backend="bleak",
            connect_timeout=cfg.ble_connect_timeout,
            write_timeout=cfg.ble_write_timeout,
            scan_timeout=min(cfg.ble_scan_timeout, 0.45),
            retries=0,
            retry_backoff=0.0,
            keepalive_seconds=cfg.ble_keepalive_seconds,
            max_warm_connections=cfg.ble_max_warm_connections,
            client_factory=demo_backend.client_factory,
            scanner_factory=demo_backend.scanner_factory,
            on_stats_change=_emit_stats,
        )
    else:
        ble = BLEManager(
            adapter=cfg.ble_adapter,
            backend=cfg.ble_backend,
            connect_timeout=cfg.ble_connect_timeout,
            write_timeout=cfg.ble_write_timeout,
            scan_timeout=cfg.ble_scan_timeout,
            retries=cfg.ble_retries,
            retry_backoff=cfg.ble_retry_backoff,
            keepalive_seconds=cfg.ble_keepalive_seconds,
            max_warm_connections=cfg.ble_max_warm_connections,
            on_stats_change=_emit_stats,
        )
    homekit_ble = HomeKitBLEBridge(HomeKitPairingStore(cfg.resolved_homekit_pairings_file))
    set_homekit_bridge(homekit_ble)
    mqtt_bridge = (
        MQTTBridge(cfg, ble, device_registry, homekit_store=homekit_ble.store)
        if (cfg.mqtt_enabled and cfg.mqtt_host)
        else None
    )
    scheduler = ScheduleRunner(ble, device_registry)
    mdns = (
        MDNSAdvertiser(port=cfg.port, hostname=cfg.mdns_hostname, bind_host=cfg.host)
        if cfg.mdns_enabled
        else None
    )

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
            event_bus.close_all()
            if mqtt_bridge is not None:
                await mqtt_bridge.stop()
            if mdns is not None:
                await mdns.stop()
            await scheduler.stop()
            await ble.stop()
            clear_homekit_bridge(homekit_ble)

    fastapi_app = FastAPI(
        title="DieEngs BLE Bridge",
        version="0.2.1",
        description="Two-way BLE to HTTP and MQTT bridge",
        lifespan=lifespan,
    )
    fastapi_app.add_middleware(GZipMiddleware, minimum_size=500)
    fastapi_app.state.settings = cfg
    fastapi_app.state.custom_drivers_dir = custom_drivers_dir
    fastapi_app.state.ble_manager = ble
    fastapi_app.state.driver_registry = driver_registry
    fastapi_app.state.device_registry = device_registry
    fastapi_app.state.mqtt_bridge = mqtt_bridge
    fastapi_app.state.scheduler = scheduler
    fastapi_app.state.mdns = mdns
    fastapi_app.state.homekit_ble = homekit_ble
    fastapi_app.state.event_bus = event_bus
    fastapi_app.state.auth_limiter = auth_limiter
    fastapi_app.include_router(router)
    return fastapi_app


@lru_cache(maxsize=1)
def _get_default_app() -> FastAPI:
    return create_app()


def __getattr__(name: str) -> Any:
    if name == "app":
        return _get_default_app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
