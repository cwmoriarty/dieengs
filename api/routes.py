from __future__ import annotations

from fastapi import APIRouter

from api.automation_routes import router as automation_router
from api.ble_routes import router as ble_router
from api.deps import (
    CommandResponse,
    EventBroadcaster,
    FailedAuthLimiter,
    require_api_key,
    verify_same_origin,
)
from api.homekit_routes import router as homekit_router
from api.system_routes import (
    build_health_payload,
    enrich_scan_devices,
    router as system_router,
)

router = APIRouter()
router.include_router(system_router)
router.include_router(ble_router)
router.include_router(homekit_router)
router.include_router(automation_router)

__all__ = [
    "CommandResponse",
    "EventBroadcaster",
    "FailedAuthLimiter",
    "build_health_payload",
    "enrich_scan_devices",
    "require_api_key",
    "router",
    "verify_same_origin",
]
