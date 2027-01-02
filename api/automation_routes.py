from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from api.deps import (
    CommandResponse,
    SaveSceneRequest,
    SaveScheduleRequest,
    ToggleScheduleRequest,
    client_ip,
    get_limiter,
    map_execution_error,
    publish_event,
    require_api_key,
    verify_same_origin,
)
from core.automation import SceneEntry, ScheduleEntry, WebhookEntry
from core.registry import UnknownDeviceError

router = APIRouter()


@router.get("/webhooks", dependencies=[Depends(require_api_key)])
async def list_webhooks(request: Request) -> dict[str, Any]:
    hooks = request.app.state.device_registry.list_webhooks()
    return {
        "webhooks": {
            tok: {"path": f"/hooks/{tok}", **entry.model_dump()}
            for tok, entry in hooks.items()
        }
    }


@router.post(
    "/webhooks",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def create_webhook(body: WebhookEntry, request: Request) -> dict[str, Any]:
    try:
        token, entry = request.app.state.device_registry.create_webhook(body)
    except Exception as exc:
        raise map_execution_error(exc) from exc
    return {
        "status": "ok",
        "token": token,
        "path": f"/hooks/{token}",
        "webhook": entry.model_dump(),
    }


@router.delete(
    "/webhooks/{token}",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def delete_webhook(token: str, request: Request) -> dict[str, Any]:
    try:
        request.app.state.device_registry.remove_webhook(token)
    except Exception as exc:
        raise map_execution_error(exc) from exc
    return {"status": "ok", "deleted": token}


@router.post(
    "/hooks/{token}",
    response_model=CommandResponse,
    dependencies=[Depends(verify_same_origin)],
)
async def trigger_scoped_webhook(token: str, request: Request) -> CommandResponse:
    limiter = get_limiter(request)
    ip = client_ip(request)
    if limiter.is_blocked(ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed webhook attempts. Wait 60 seconds and try again.",
            headers={"Retry-After": str(int(limiter.window_s))},
        )
    try:
        hook = request.app.state.device_registry.get_webhook(token)
    except UnknownDeviceError as exc:
        limiter.record_failure(ip)
        raise map_execution_error(exc) from exc
    try:
        resolved, result = await request.app.state.device_registry.trigger(
            request.app.state.ble_manager,
            hook.device,
            hook.command,
            hook.params or None,
        )
    except Exception as exc:
        raise map_execution_error(exc) from exc
    publish_event(
        request,
        "command",
        {
            "device": resolved.name,
            "command": hook.command,
            "duration_ms": result.duration_ms,
            "warm_hit": bool(getattr(result, "warm_hit", False)),
        },
    )
    return CommandResponse(
        mac=result.mac,
        device=resolved.name,
        driver=resolved.entry.driver,
        command=hook.command,
        payloads_hex=result.payloads_hex,
        steps_executed=result.steps_executed,
        attempts=result.attempts,
        duration_ms=result.duration_ms,
        warm_hit=bool(getattr(result, "warm_hit", False)),
    )


@router.get("/scenes", dependencies=[Depends(require_api_key)])
async def list_scenes(request: Request) -> dict[str, Any]:
    scenes = request.app.state.device_registry.list_scenes()
    return {"scenes": {k: v.model_dump() for k, v in scenes.items()}}


@router.post(
    "/scenes",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def save_scene(body: SaveSceneRequest, request: Request) -> dict[str, Any]:
    try:
        name, scene = request.app.state.device_registry.save_scene(
            body.name, SceneEntry(label=body.label, steps=body.steps)
        )
    except Exception as exc:
        raise map_execution_error(exc) from exc
    return {"status": "ok", "name": name, "scene": scene.model_dump()}


@router.delete(
    "/scenes/{scene_name}",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def delete_scene(scene_name: str, request: Request) -> dict[str, Any]:
    try:
        request.app.state.device_registry.remove_scene(scene_name)
    except Exception as exc:
        raise map_execution_error(exc) from exc
    return {"status": "ok", "deleted": scene_name}


@router.post(
    "/scenes/{scene_name}/run",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def run_scene(scene_name: str, request: Request) -> dict[str, Any]:
    try:
        return await request.app.state.device_registry.run_scene(
            request.app.state.ble_manager, scene_name
        )
    except Exception as exc:
        raise map_execution_error(exc) from exc


@router.get("/schedules", dependencies=[Depends(require_api_key)])
async def list_schedules(request: Request) -> dict[str, Any]:
    schedules = request.app.state.device_registry.list_schedules()
    return {"schedules": {k: v.model_dump() for k, v in schedules.items()}}


@router.post(
    "/schedules",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def save_schedule(body: SaveScheduleRequest, request: Request) -> dict[str, Any]:
    try:
        sid, sched = request.app.state.device_registry.save_schedule(
            body.id,
            ScheduleEntry(
                label=body.label,
                time=body.time,
                days=body.days,
                target_type=body.target_type,
                target=body.target,
                command=body.command,
                params=body.params,
                enabled=body.enabled,
            ),
        )
    except Exception as exc:
        raise map_execution_error(exc) from exc
    return {"status": "ok", "id": sid, "schedule": sched.model_dump()}


@router.patch(
    "/schedules/{schedule_id}",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def toggle_schedule(
    schedule_id: str,
    body: ToggleScheduleRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        sid, sched = request.app.state.device_registry.set_schedule_enabled(
            schedule_id, body.enabled
        )
    except Exception as exc:
        raise map_execution_error(exc) from exc
    return {"status": "ok", "id": sid, "schedule": sched.model_dump()}


@router.delete(
    "/schedules/{schedule_id}",
    dependencies=[Depends(verify_same_origin), Depends(require_api_key)],
)
async def delete_schedule(schedule_id: str, request: Request) -> dict[str, Any]:
    try:
        request.app.state.device_registry.remove_schedule(schedule_id)
    except Exception as exc:
        raise map_execution_error(exc) from exc
    return {"status": "ok", "deleted": schedule_id}
