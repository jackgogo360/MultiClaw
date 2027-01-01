"""Authenticated HTTP endpoints for Computer Use inspection, screenshots, stop, and capabilities."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from multiclaw.api.dependencies import tenant_context, tenant_uow
from multiclaw.api.preferences import get_runtime_capabilities
from multiclaw.computer.models import ComputerPolicyError
from multiclaw.computer.session_manager import ComputerSessionManager
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy import TenantContext

router = APIRouter(prefix="/api")


def _get_computer_manager(request: Request) -> ComputerSessionManager | None:
    manager = getattr(request.app.state, "computer_sessions", None)
    if manager is not None:
        return manager
    pool = getattr(request.app.state, "runtime_pool", None)
    if pool is not None:
        manager = getattr(pool, "computer_sessions", None)
        if manager is not None:
            return manager
        factory = getattr(pool, "_factory", None)
        if factory is not None:
            return getattr(factory, "computer_session_manager", None)
    return None


async def _ensure_session_owned(
    session_id: str,
    uow: TenantUnitOfWork,
) -> None:
    session = await uow.sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found")


@router.get("/capabilities")
async def get_capabilities(
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    return await get_runtime_capabilities(request, context=context, uow=uow)


@router.get("/computer/sessions/{session_id}/status")
async def get_computer_session_status(
    session_id: str,
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    await _ensure_session_owned(session_id, uow)
    manager = _get_computer_manager(request)
    if manager is None:
        raise HTTPException(status_code=404, detail="computer session not found")
    info = await manager.get_status(context.tenant_id, context.workspace_id, session_id)
    if info is None:
        raise HTTPException(status_code=404, detail="computer session not found")
    return info.to_dict()


@router.get("/computer/sessions/{session_id}/screenshot")
async def get_computer_session_screenshot(
    session_id: str,
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    await _ensure_session_owned(session_id, uow)
    manager = _get_computer_manager(request)
    if manager is None:
        raise HTTPException(status_code=404, detail="computer screenshot not found")
    try:
        loaded = await manager.get_screenshot_bytes(
            context.tenant_id,
            context.workspace_id,
            session_id,
        )
    except ComputerPolicyError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if loaded is None:
        raise HTTPException(status_code=404, detail="computer screenshot not found")
    png_bytes, sha256 = loaded
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={
            "Cache-Control": "no-store",
            "ETag": f'"{sha256}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/computer/sessions/{session_id}/stop")
async def stop_computer_session(
    session_id: str,
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    await _ensure_session_owned(session_id, uow)
    manager = _get_computer_manager(request)
    if manager is None:
        raise HTTPException(status_code=404, detail="computer session not found")
    event_router = None
    pool = getattr(request.app.state, "runtime_pool", None)
    if pool is not None and hasattr(pool, "peek"):
        runtime = await pool.peek(context.tenant_id)
        if runtime is not None:
            event_router = getattr(runtime, "event_router", None)
    info = await manager.stop_session(
        context.tenant_id,
        context.workspace_id,
        session_id,
        event_router=event_router,
    )
    if info is None:
        raise HTTPException(status_code=404, detail="computer session not found")
    return {"ok": True, "session": info.to_dict()}


__all__ = ["router"]
