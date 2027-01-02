from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Request

from api.deps import (
    HomeKitPairRequest,
    map_execution_error,
    require_api_key,
    verify_same_origin,
)
from core.registry import DeviceEntry

router = APIRouter()


@router.get("/homekit/pairings", dependencies=[Depends(require_api_key)])
async def list_homekit_pairings(request: Request) -> dict[str, Any]:
    pairings = await asyncio.to_thread(request.app.state.homekit_ble.store.list_pairings)
    return {"pairings": pairings}


@router.get("/homekit/pairings/{mac}/capabilities", dependencies=[Depends(require_api_key)])
async def get_homekit_capabilities(mac: str, request: Request) -> dict[str, Any]:
    try:
        res = await request.app.state.homekit_ble.get_accessory_status(
            request.app.state.ble_manager,
            mac,
        )
    except Exception as exc:
        raise map_execution_error(exc) from exc
    return {"status": "ok", **res}


@router.post(
    "/homekit/pair",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def pair_homekit_ble_device(body: HomeKitPairRequest, request: Request) -> dict[str, Any]:
    try:
        pairing_summary = await request.app.state.homekit_ble.pair_accessory(
            request.app.state.ble_manager,
            body.mac,
            body.setup_code,
            timeout=body.timeout,
        )
        saved_device: dict[str, Any] | None = None
        if body.name and body.name.strip():
            drv_id = (
                body.driver
                if body.driver in {"homekit_ble_lock", "homekit_ble_accessory"}
                else "homekit_ble_lock"
            )
            entry = DeviceEntry(
                mac=pairing_summary["mac"],
                driver=drv_id,
                description=body.description.strip() or pairing_summary.get("name") or "",
            )
            resolved = request.app.state.device_registry.save_device(
                body.name, entry, overwrite=True
            )
            mqtt_bridge = getattr(request.app.state, "mqtt_bridge", None)
            if mqtt_bridge is not None:
                await mqtt_bridge.sync_device_discovery(
                    resolved.name, resolved.entry, resolved.driver.metadata()
                )
            saved_device = {
                "name": resolved.name,
                "device": resolved.entry.model_dump(),
                "driver": resolved.driver.metadata().model_dump(),
            }
    except Exception as exc:
        raise map_execution_error(exc) from exc
    return {
        "status": "ok",
        "pairing": pairing_summary,
        "saved": saved_device,
    }


@router.delete(
    "/homekit/pairings/{mac}",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def unpair_homekit_ble_device(mac: str, request: Request) -> dict[str, Any]:
    try:
        res = await request.app.state.homekit_ble.unpair_accessory(
            request.app.state.ble_manager, mac
        )
    except Exception as exc:
        raise map_execution_error(exc) from exc
    return {"status": "ok", **res}
