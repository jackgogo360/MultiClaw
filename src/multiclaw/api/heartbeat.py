"""Authenticated HTTP endpoints for Proactive Heartbeat config, watchlist, inbox alerts, and manual runs."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from multiclaw.api.dependencies import tenant_context, tenant_uow
from multiclaw.automations.cron import CronExpressionError, validate_cron_expression
from multiclaw.automations.runner import execute_automated_prompt
from multiclaw.heartbeat.triage import execute_heartbeat_cycle, validate_quiet_hours
from multiclaw.memory.distiller import resolve_matching_memories
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy.context import TenantContext
from multiclaw.tools.network_policy import NetworkPolicy, NetworkPolicyError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/heartbeat")


def _serialize_config(record, settings) -> dict[str, Any]:
    return {
        "runtime_enabled": bool(getattr(getattr(settings, "heartbeat", None), "enabled", False)),
        "min_watch_interval_minutes": int(
            getattr(getattr(settings, "heartbeat", None), "min_watch_interval_minutes", 30)
        ),
        "max_watches_per_tenant": int(
            getattr(getattr(settings, "heartbeat", None), "max_watches_per_tenant", 10)
        ),
        "enabled": record.enabled,
        "interval_minutes": record.interval_minutes,
        "morning_brief_enabled": record.morning_brief_enabled,
        "morning_brief_cron": record.morning_brief_cron,
        "timezone": record.timezone,
        "quiet_hours_start": record.quiet_hours_start,
        "quiet_hours_end": record.quiet_hours_end,
        "max_notifications_per_day": record.max_notifications_per_day,
        "daily_token_budget": record.daily_token_budget,
        "next_check_at_ms": record.next_check_at_ms,
        "last_checked_at_ms": record.last_checked_at_ms,
        "last_morning_brief_day": record.last_morning_brief_day,
        "updated_at": record.updated_at,
    }


def _serialize_watch(record) -> dict[str, Any]:
    return {
        "watch_id": record.watch_id,
        "name": record.name,
        "watch_type": record.watch_type,
        "target": record.target,
        "criteria": record.criteria,
        "interval_minutes": record.interval_minutes,
        "next_check_at_ms": record.next_check_at_ms,
        "last_checked_at_ms": record.last_checked_at_ms,
        "last_content_hash": record.last_content_hash,
        "enabled": record.enabled,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _serialize_alert(record) -> dict[str, Any]:
    return {
        "alert_id": record.alert_id,
        "category": record.category,
        "dedupe_key": record.dedupe_key,
        "title": record.title,
        "summary": record.summary,
        "evidence": dict(record.evidence),
        "suggested_prompt": record.suggested_prompt,
        "session_id": record.session_id,
        "status": record.status,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _network_policy(request: Request) -> NetworkPolicy:
    settings = getattr(request.app.state, "settings", None)
    allow_private = bool(
        getattr(getattr(settings, "tools", None), "web_fetch_allow_private_networks", False)
    )
    return NetworkPolicy(allow_private_networks=allow_private)


class HeartbeatConfigUpdateRequest(BaseModel):
    enabled: bool | None = None
    interval_minutes: int | None = Field(default=None, ge=5, le=1440)
    morning_brief_enabled: bool | None = None
    morning_brief_cron: str | None = Field(default=None, max_length=128)
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    quiet_hours_start: str | None = Field(default=None, max_length=5)
    quiet_hours_end: str | None = Field(default=None, max_length=5)
    clear_quiet_hours: bool = False
    max_notifications_per_day: int | None = Field(default=None, ge=1, le=50)
    daily_token_budget: int | None = Field(default=None, ge=1000, le=1_000_000)


class HeartbeatWatchCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    watch_type: Literal["url", "topic"]
    target: str = Field(min_length=1, max_length=1024)
    criteria: str = Field(default="", max_length=512)
    interval_minutes: int = Field(default=60, ge=5, le=1440)
    enabled: bool = True


class HeartbeatWatchUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    criteria: str | None = Field(default=None, max_length=512)
    interval_minutes: int | None = Field(default=None, ge=5, le=1440)
    enabled: bool | None = None


class HeartbeatAlertActRequest(BaseModel):
    session_id: str | None = None
    execute: bool = False


class HeartbeatAlertDismissRequest(BaseModel):
    mute_watch: bool = False


class HeartbeatManualRunRequest(BaseModel):
    dry_run: bool = False
    force_check: bool = True


@router.get("/config")
async def get_heartbeat_config(
    request: Request,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    settings = request.app.state.settings
    hb = settings.heartbeat
    cfg = await uow.heartbeat.get_or_create_config(
        default_interval_minutes=hb.default_interval_minutes,
        default_max_notifications_per_day=hb.default_max_notifications_per_day,
        default_daily_token_budget=hb.default_daily_token_budget,
    )
    usage = await uow.heartbeat.get_daily_usage()
    unread_count = await uow.heartbeat.count_unread_alerts()
    return {
        "config": _serialize_config(cfg, settings),
        "usage": {
            "day_utc": usage.day_utc,
            "tokens_used": usage.tokens_used,
            "notifications_sent": usage.notifications_sent,
        },
        "unread_count": unread_count,
    }


@router.put("/config")
async def update_heartbeat_config(
    body: HeartbeatConfigUpdateRequest,
    request: Request,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    settings = request.app.state.settings
    hb = settings.heartbeat
    current = await uow.heartbeat.get_or_create_config(
        default_interval_minutes=hb.default_interval_minutes,
        default_max_notifications_per_day=hb.default_max_notifications_per_day,
        default_daily_token_budget=hb.default_daily_token_budget,
    )

    next_cron = (
        body.morning_brief_cron.strip()
        if body.morning_brief_cron is not None
        else current.morning_brief_cron
    )
    next_tz = body.timezone.strip() if body.timezone is not None else current.timezone
    try:
        validate_cron_expression(next_cron, next_tz)
    except CronExpressionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    q_start = body.quiet_hours_start if body.quiet_hours_start is not None else current.quiet_hours_start
    q_end = body.quiet_hours_end if body.quiet_hours_end is not None else current.quiet_hours_end
    if not body.clear_quiet_hours and (body.quiet_hours_start is not None or body.quiet_hours_end is not None):
        try:
            q_start, q_end = validate_quiet_hours(q_start, q_end)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    updated = await uow.heartbeat.upsert_config(
        enabled=body.enabled,
        interval_minutes=body.interval_minutes,
        morning_brief_enabled=body.morning_brief_enabled,
        morning_brief_cron=next_cron if body.morning_brief_cron is not None else None,
        timezone=next_tz if body.timezone is not None else None,
        quiet_hours_start=q_start if not body.clear_quiet_hours else None,
        quiet_hours_end=q_end if not body.clear_quiet_hours else None,
        clear_quiet_hours=body.clear_quiet_hours,
        max_notifications_per_day=body.max_notifications_per_day,
        daily_token_budget=body.daily_token_budget,
        default_interval_minutes=hb.default_interval_minutes,
        default_max_notifications_per_day=hb.default_max_notifications_per_day,
        default_daily_token_budget=hb.default_daily_token_budget,
    )
    usage = await uow.heartbeat.get_daily_usage()
    unread_count = await uow.heartbeat.count_unread_alerts()
    return {
        "config": _serialize_config(updated, settings),
        "usage": {
            "day_utc": usage.day_utc,
            "tokens_used": usage.tokens_used,
            "notifications_sent": usage.notifications_sent,
        },
        "unread_count": unread_count,
    }


@router.get("/watches")
async def list_heartbeat_watches(uow: TenantUnitOfWork = Depends(tenant_uow)):
    watches = await uow.heartbeat.list_watches()
    return {"watches": [_serialize_watch(w) for w in watches]}


@router.post("/watches")
async def create_heartbeat_watch(
    body: HeartbeatWatchCreateRequest,
    request: Request,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    hb = request.app.state.settings.heartbeat
    if body.interval_minutes < hb.min_watch_interval_minutes:
        raise HTTPException(
            status_code=422,
            detail=f"interval_minutes must be at least {hb.min_watch_interval_minutes}",
        )
    count = await uow.heartbeat.count_watches()
    if count >= hb.max_watches_per_tenant:
        raise HTTPException(
            status_code=422,
            detail=f"Maximum {hb.max_watches_per_tenant} watches allowed per workspace",
        )

    target = body.target.strip()
    if body.watch_type == "url":
        try:
            target = _network_policy(request).validate_url(target)
        except NetworkPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    now_ms = int(time.time() * 1000)
    watch = await uow.heartbeat.create_watch(
        name=body.name,
        watch_type=body.watch_type,
        target=target,
        criteria=body.criteria,
        interval_minutes=body.interval_minutes,
        next_check_at_ms=now_ms if body.enabled else None,
        enabled=body.enabled,
    )
    return _serialize_watch(watch)


@router.patch("/watches/{watch_id}")
async def update_heartbeat_watch(
    watch_id: str,
    body: HeartbeatWatchUpdateRequest,
    request: Request,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    hb = request.app.state.settings.heartbeat
    if body.interval_minutes is not None and body.interval_minutes < hb.min_watch_interval_minutes:
        raise HTTPException(
            status_code=422,
            detail=f"interval_minutes must be at least {hb.min_watch_interval_minutes}",
        )
    next_check = None
    update_next = False
    if body.enabled is True:
        next_check = int(time.time() * 1000)
        update_next = True
    elif body.enabled is False:
        next_check = None
        update_next = True

    updated = await uow.heartbeat.update_watch(
        watch_id,
        name=body.name,
        criteria=body.criteria,
        interval_minutes=body.interval_minutes,
        enabled=body.enabled,
        next_check_at_ms=next_check,
        update_next_check=update_next,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="watch not found")
    return _serialize_watch(updated)


@router.delete("/watches/{watch_id}")
async def delete_heartbeat_watch(
    watch_id: str,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    deleted = await uow.heartbeat.delete_watch(watch_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="watch not found")
    return {"deleted": True, "watch_id": watch_id}


@router.get("/alerts")
async def list_heartbeat_alerts(
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    try:
        alerts = await uow.heartbeat.list_alerts(status=status, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    unread_count = await uow.heartbeat.count_unread_alerts()
    return {
        "alerts": [_serialize_alert(a) for a in alerts],
        "unread_count": unread_count,
    }


@router.get("/alerts/{alert_id}")
async def get_heartbeat_alert(
    alert_id: str,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    alert = await uow.heartbeat.get_alert(alert_id)
    if alert is None:
        raise HTTPException(status_code=404, detail="alert not found")
    return _serialize_alert(alert)


@router.post("/alerts/{alert_id}/act")
async def act_on_heartbeat_alert(
    alert_id: str,
    body: HeartbeatAlertActRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    alert = await uow.heartbeat.get_alert(alert_id)
    if alert is None:
        raise HTTPException(status_code=404, detail="alert not found")

    session_id = alert.session_id
    if body.session_id is not None:
        target_session = await uow.sessions.get(body.session_id)
        if target_session is None:
            raise HTTPException(status_code=404, detail="session not found")
        session_id = target_session.id
    elif session_id is None:
        created = await uow.sessions.create(title=(alert.title or "Proactive Follow-up")[:120])
        session_id = created.id

    updated = await uow.heartbeat.update_alert_status(
        alert_id,
        status="acted",
        session_id=session_id,
    )
    assert updated is not None
    prompt = alert.suggested_prompt or f"{alert.title}\n\n{alert.summary}"

    if body.execute:
        database = request.app.state.database
        settings = request.app.state.settings
        runtime_pool = request.app.state.runtime_pool
        notifier = getattr(request.app.state, "notification_dispatcher", None)
        asyncio.create_task(
            execute_automated_prompt(
                database=database,
                settings=settings,
                runtime_pool=runtime_pool,
                context=context,
                prompt=prompt,
                title=f"Heartbeat: {alert.title[:80]}",
                preferred_session_id=session_id,
                notifier=notifier,
            )
        )

    return {
        "alert": _serialize_alert(updated),
        "session_id": session_id,
        "suggested_prompt": prompt,
        "run_started": bool(body.execute),
    }


@router.post("/alerts/{alert_id}/dismiss")
async def dismiss_heartbeat_alert(
    alert_id: str,
    body: HeartbeatAlertDismissRequest,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    alert = await uow.heartbeat.get_alert(alert_id)
    if alert is None:
        raise HTTPException(status_code=404, detail="alert not found")

    updated = await uow.heartbeat.update_alert_status(alert_id, status="dismissed")
    assert updated is not None

    mem_ids = alert.evidence.get("memory_ids")
    resolved_ids: list[str] = []
    if isinstance(mem_ids, list):
        resolved_ids = [str(m) for m in mem_ids if isinstance(m, str) and m.strip()]
    elif isinstance(alert.evidence.get("memory_id"), str):
        resolved_ids = [str(alert.evidence["memory_id"])]
    if resolved_ids:
        await resolve_matching_memories(uow, entry_ids=resolved_ids)

    muted_watch_id: str | None = None
    if body.mute_watch:
        watch_id = alert.evidence.get("watch_id")
        if isinstance(watch_id, str) and watch_id.strip():
            disabled = await uow.heartbeat.update_watch(
                watch_id.strip(),
                enabled=False,
                next_check_at_ms=None,
                update_next_check=True,
            )
            if disabled is not None:
                muted_watch_id = disabled.watch_id

    unread_count = await uow.heartbeat.count_unread_alerts()
    return {
        "alert": _serialize_alert(updated),
        "resolved_memory_ids": resolved_ids,
        "muted_watch_id": muted_watch_id,
        "unread_count": unread_count,
    }


@router.post("/run")
async def trigger_heartbeat_check_now(
    body: HeartbeatManualRunRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),
):
    settings = request.app.state.settings
    database = request.app.state.database
    workspace_resolver = getattr(request.app.state, "workspace_resolver", None)
    workspace_root = None
    if workspace_resolver is not None:
        try:
            workspace_root = workspace_resolver.resolve(context, create=False)
        except Exception:
            workspace_root = None

    worker = getattr(request.app.state, "heartbeat_worker", None)
    dispatcher = getattr(request.app.state, "proactive_dispatcher", None)
    if dispatcher is None and worker is not None:
        dispatcher = getattr(worker, "_dispatcher", None)

    outcome = await execute_heartbeat_cycle(
        database=database,
        settings=settings,
        context=context,
        workspace_root=workspace_root,
        secret_resolver=getattr(request.app.state, "secret_resolver", None),
        network_policy=_network_policy(request),
        dispatcher=dispatcher,
        dry_run=body.dry_run,
        force_check=body.force_check,
    )
    return {
        "status": outcome.status,
        "deltas_count": outcome.deltas_count,
        "morning_brief_due": outcome.morning_brief_due,
        "tokens_used": outcome.tokens_used,
        "alerts": [_serialize_alert(a) for a in outcome.alerts],
        "error_detail": outcome.error_detail,
    }


__all__ = ["router"]
