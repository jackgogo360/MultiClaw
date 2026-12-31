"""REST API endpoints for scheduled triggers, inbound webhooks, and notification channels."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from multiclaw.automations.channels import (
    CHANNEL_EVENTS,
    CHANNEL_TYPES,
    ChannelDestination,
    NotificationDispatcher,
    encrypt_channel_destination,
    sanitize_channel_url_preview,
)
from multiclaw.automations.cron import (
    CronExpressionError,
    next_cron_fire_ms,
    validate_cron_expression,
)
from multiclaw.automations.runner import execute_automated_prompt
from multiclaw.api.dependencies import tenant_context, tenant_uow
from multiclaw.secrets.envelope import EnvelopeFields, SecretEnvelopeService
from multiclaw.security.redaction import redact
from multiclaw.storage.repositories.automations import lookup_webhook_by_id
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy.context import TenantContext
from multiclaw.tools.network_policy import NetworkPolicy, NetworkPolicyError

router = APIRouter(prefix="/api")

_MAX_WEBHOOK_BYTES = 64 * 1024
_WEBHOOK_REPLAY_WINDOW_SECONDS = 300


def _notifier(request: Request) -> NotificationDispatcher:
    existing = getattr(request.app.state, "notification_dispatcher", None)
    if existing is not None:
        return existing
    return NotificationDispatcher(
        database=request.app.state.database,
        secret_keyring=getattr(request.app.state, "secret_keyring", None),
    )


def _require_keyring(request: Request):
    keyring = getattr(request.app.state, "secret_keyring", None)
    if keyring is None:
        raise HTTPException(status_code=503, detail="secret storage unavailable")
    return keyring


def _serialize_trigger(record) -> dict[str, Any]:
    return {
        "trigger_id": record.trigger_id,
        "session_id": record.session_id,
        "name": record.name,
        "schedule_type": record.schedule_type,
        "cron_expr": record.cron_expr,
        "timezone": record.timezone,
        "next_fire_at_ms": record.next_fire_at_ms,
        "prompt_template": record.prompt_template,
        "planning_mode": record.planning_mode,
        "enabled": record.enabled,
        "last_run_id": record.last_run_id,
        "last_status": record.last_status,
        "version": record.version,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _serialize_delivery(record) -> dict[str, Any]:
    return {
        "delivery_id": record.delivery_id,
        "trigger_id": record.trigger_id,
        "webhook_id": record.webhook_id,
        "scheduled_slot_ms": record.scheduled_slot_ms,
        "session_id": record.session_id,
        "run_id": record.run_id,
        "status": record.status,
        "error_detail": record.error_detail,
        "created_at": record.created_at,
    }


def _serialize_webhook(record) -> dict[str, Any]:
    return {
        "webhook_id": record.webhook_id,
        "session_id": record.session_id,
        "name": record.name,
        "prompt_template": record.prompt_template,
        "planning_mode": record.planning_mode,
        "enabled": record.enabled,
        "endpoint_path": f"/api/webhooks/{record.webhook_id}",
        "last_triggered_at": record.last_triggered_at,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _serialize_channel(record) -> dict[str, Any]:
    return {
        "channel_id": record.channel_id,
        "name": record.name,
        "channel_type": record.channel_type,
        "events": list(record.events),
        "enabled": record.enabled,
        "url_preview": record.url_preview,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


# ── Scheduled Triggers ────────────────────────────────────────────────


class TriggerCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    schedule_type: Literal["cron", "one_off"]
    cron_expr: str | None = Field(default=None, max_length=128)
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    fire_at_ms: int | None = None
    prompt_template: str = Field(min_length=1, max_length=20000)
    planning_mode: Literal["auto", "never", "always"] = "auto"
    session_id: str | None = None
    enabled: bool = True


class TriggerUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    cron_expr: str | None = Field(default=None, max_length=128)
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    fire_at_ms: int | None = None
    prompt_template: str | None = Field(default=None, min_length=1, max_length=20000)
    planning_mode: Literal["auto", "never", "always"] | None = None
    enabled: bool | None = None


@router.get("/triggers")
async def list_triggers(uow: TenantUnitOfWork = Depends(tenant_uow)):
    records = await uow.automations.list_triggers()
    return {"triggers": [_serialize_trigger(r) for r in records]}


@router.post("/triggers")
async def create_trigger(
    body: TriggerCreateRequest,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    if body.session_id is not None:
        if await uow.sessions.get(body.session_id) is None:
            raise HTTPException(status_code=404, detail="session not found")

    now_ms = int(time.time() * 1000)
    next_fire_at_ms: int | None = None
    cron_expr: str | None = None
    if body.schedule_type == "cron":
        if not body.cron_expr:
            raise HTTPException(status_code=422, detail="cron_expr is required for cron schedules")
        cron_expr = body.cron_expr.strip()
        try:
            validate_cron_expression(cron_expr, body.timezone)
            if body.enabled:
                next_fire_at_ms = next_cron_fire_ms(cron_expr, body.timezone, after_ms=now_ms)
        except CronExpressionError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    else:
        if body.fire_at_ms is None:
            raise HTTPException(status_code=422, detail="fire_at_ms is required for one_off schedules")
        if body.fire_at_ms <= 0:
            raise HTTPException(status_code=422, detail="fire_at_ms must be positive")
        next_fire_at_ms = body.fire_at_ms if body.enabled else None

    record = await uow.automations.create_trigger(
        name=body.name.strip(),
        schedule_type=body.schedule_type,
        cron_expr=cron_expr,
        timezone=body.timezone,
        next_fire_at_ms=next_fire_at_ms,
        prompt_template=body.prompt_template,
        planning_mode=body.planning_mode,
        session_id=body.session_id,
        enabled=body.enabled,
    )
    return _serialize_trigger(record)


@router.patch("/triggers/{trigger_id}")
async def update_trigger(
    trigger_id: str,
    body: TriggerUpdateRequest,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    existing = await uow.automations.get_trigger(trigger_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="trigger not found")

    next_cron = body.cron_expr.strip() if body.cron_expr is not None else existing.cron_expr
    next_tz = body.timezone if body.timezone is not None else existing.timezone
    next_enabled = body.enabled if body.enabled is not None else existing.enabled
    next_fire = existing.next_fire_at_ms
    update_next_fire = False

    if existing.schedule_type == "cron":
        if not next_cron:
            raise HTTPException(status_code=422, detail="cron_expr is required")
        try:
            validate_cron_expression(next_cron, next_tz)
            if not next_enabled:
                next_fire = None
                update_next_fire = True
            elif (
                body.cron_expr is not None
                or body.timezone is not None
                or body.enabled is True
                or existing.next_fire_at_ms is None
            ):
                next_fire = next_cron_fire_ms(next_cron, next_tz, after_ms=int(time.time() * 1000))
                update_next_fire = True
        except CronExpressionError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    else:
        if body.fire_at_ms is not None:
            if body.fire_at_ms <= 0:
                raise HTTPException(status_code=422, detail="fire_at_ms must be positive")
            next_fire = body.fire_at_ms if next_enabled else None
            update_next_fire = True
        elif body.enabled is False:
            next_fire = None
            update_next_fire = True

    updated = await uow.automations.update_trigger(
        trigger_id,
        name=body.name.strip() if body.name is not None else None,
        cron_expr=next_cron if body.cron_expr is not None else None,
        timezone=next_tz if body.timezone is not None else None,
        next_fire_at_ms=next_fire,
        update_next_fire=update_next_fire,
        prompt_template=body.prompt_template,
        planning_mode=body.planning_mode,
        enabled=body.enabled,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="trigger not found")
    return _serialize_trigger(updated)


@router.delete("/triggers/{trigger_id}")
async def delete_trigger(
    trigger_id: str,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    deleted = await uow.automations.delete_trigger(trigger_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="trigger not found")
    return {"deleted": True, "trigger_id": trigger_id}


@router.get("/triggers/{trigger_id}/deliveries")
async def list_trigger_deliveries(
    trigger_id: str,
    limit: int = 50,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    if await uow.automations.get_trigger(trigger_id) is None:
        raise HTTPException(status_code=404, detail="trigger not found")
    rows = await uow.automations.list_deliveries(trigger_id=trigger_id, limit=limit)
    return {"deliveries": [_serialize_delivery(row) for row in rows]}


# ── Inbound Webhooks ──────────────────────────────────────────────────


class WebhookCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    prompt_template: str = Field(min_length=1, max_length=20000)
    planning_mode: Literal["auto", "never", "always"] = "auto"
    session_id: str | None = None
    enabled: bool = True


class WebhookUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    prompt_template: str | None = Field(default=None, min_length=1, max_length=20000)
    planning_mode: Literal["auto", "never", "always"] | None = None
    enabled: bool | None = None


def _encrypt_webhook_secret(
    keyring,
    *,
    context: TenantContext,
    webhook_id: str,
    secret_id: str,
    raw_secret: str,
):
    return SecretEnvelopeService(keyring).encrypt(
        raw_secret.encode("utf-8"),
        EnvelopeFields(
            tenant_id=context.tenant_id,
            workspace_id=context.workspace_id,
            secret_id=secret_id,
            provider_kind="automation_webhook",
            provider_name="hmac_sha256",
            secret_name=webhook_id,
        ),
    )


@router.get("/webhooks")
async def list_webhooks(uow: TenantUnitOfWork = Depends(tenant_uow)):
    records = await uow.automations.list_webhooks()
    return {"webhooks": [_serialize_webhook(r) for r in records]}


@router.post("/webhooks")
async def create_webhook(
    body: WebhookCreateRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    keyring = _require_keyring(request)
    if body.session_id is not None and await uow.sessions.get(body.session_id) is None:
        raise HTTPException(status_code=404, detail="session not found")

    webhook_id = str(uuid4())
    secret_id = str(uuid4())
    raw_secret = f"mcwh_{secrets.token_hex(24)}"
    envelope = _encrypt_webhook_secret(
        keyring,
        context=context,
        webhook_id=webhook_id,
        secret_id=secret_id,
        raw_secret=raw_secret,
    )
    record = await uow.automations.create_webhook(
        webhook_id=webhook_id,
        name=body.name.strip(),
        prompt_template=body.prompt_template,
        planning_mode=body.planning_mode,
        session_id=body.session_id,
        secret_id=secret_id,
        envelope=envelope,
        enabled=body.enabled,
    )
    return {
        **_serialize_webhook(record),
        "secret": raw_secret,
    }


@router.post("/webhooks/{webhook_id}/rotate-secret")
async def rotate_webhook_secret(
    webhook_id: str,
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    keyring = _require_keyring(request)
    secret_id = str(uuid4())
    raw_secret = f"mcwh_{secrets.token_hex(24)}"
    envelope = _encrypt_webhook_secret(
        keyring,
        context=context,
        webhook_id=webhook_id,
        secret_id=secret_id,
        raw_secret=raw_secret,
    )
    updated = await uow.automations.rotate_webhook_secret(
        webhook_id,
        secret_id=secret_id,
        envelope=envelope,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="webhook not found")
    return {
        **_serialize_webhook(updated),
        "secret": raw_secret,
    }


@router.patch("/webhooks/{webhook_id}")
async def update_webhook(
    webhook_id: str,
    body: WebhookUpdateRequest,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    updated = await uow.automations.update_webhook(
        webhook_id,
        name=body.name.strip() if body.name is not None else None,
        prompt_template=body.prompt_template,
        planning_mode=body.planning_mode,
        enabled=body.enabled,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="webhook not found")
    return _serialize_webhook(updated)


@router.delete("/webhooks/{webhook_id}")
async def delete_webhook(
    webhook_id: str,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    deleted = await uow.automations.delete_webhook(webhook_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="webhook not found")
    return {"deleted": True, "webhook_id": webhook_id}


@router.post("/webhooks/{webhook_id}")
async def invoke_webhook(webhook_id: str, request: Request):
    """Public HMAC-SHA256 authenticated webhook receiver."""
    keyring = _require_keyring(request)
    async with request.app.state.database.connect() as conn:
        record = await lookup_webhook_by_id(conn, webhook_id)
    if record is None:
        raise HTTPException(status_code=404, detail="webhook not found")
    if not record.enabled:
        raise HTTPException(status_code=403, detail="webhook is disabled")

    raw_body = await request.body()
    if len(raw_body) > _MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413, detail="webhook payload too large")

    ts_header = (request.headers.get("X-MultiClaw-Timestamp") or "").strip()
    sig_header = (request.headers.get("X-MultiClaw-Signature") or "").strip()
    if not ts_header or not sig_header:
        raise HTTPException(status_code=401, detail="missing webhook signature headers")
    try:
        ts_value = int(ts_header)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="invalid webhook timestamp") from exc

    now_sec = int(time.time())
    if abs(now_sec - ts_value) > _WEBHOOK_REPLAY_WINDOW_SECONDS:
        raise HTTPException(status_code=401, detail="expired webhook timestamp")

    raw_secret = SecretEnvelopeService(keyring).decrypt(
        record.envelope,
        EnvelopeFields(
            tenant_id=record.tenant_id,
            workspace_id=record.workspace_id,
            secret_id=record.secret_id,
            provider_kind="automation_webhook",
            provider_name="hmac_sha256",
            secret_name=record.webhook_id,
        ),
    )
    try:
        signed_msg = f"{ts_header}.".encode("utf-8") + raw_body
        expected_hex = hmac.new(bytes(raw_secret), signed_msg, hashlib.sha256).hexdigest()
        expected_sig = f"sha256={expected_hex}"
        if not hmac.compare_digest(sig_header.lower(), expected_sig):
            raise HTTPException(status_code=401, detail="invalid webhook signature")
    finally:
        for idx in range(len(raw_secret)):
            raw_secret[idx] = 0

    try:
        parsed_payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        safe_payload = json.dumps(redact(parsed_payload), ensure_ascii=False)
    except (ValueError, UnicodeDecodeError):
        safe_payload = str(redact(raw_body.decode("utf-8", errors="replace")))

    if "{{payload}}" in record.prompt_template:
        prompt = record.prompt_template.replace("{{payload}}", safe_payload)
    elif safe_payload and safe_payload != "{}":
        prompt = f"{record.prompt_template}\n\nWebhook payload (redacted):\n{safe_payload}"
    else:
        prompt = record.prompt_template

    delivery_header = (request.headers.get("X-MultiClaw-Delivery") or "").strip()
    delivery_key = f"hook:{webhook_id}:{delivery_header or uuid4().hex}"
    context = TenantContext(record.tenant_id, record.workspace_id)

    async with TenantUnitOfWork(
        request.app.state.database,
        context,
        planning_settings=request.app.state.settings.planning,
        workflow_settings=request.app.state.settings.workflow,
    ) as uow:
        delivery = await uow.automations.record_delivery(
            trigger_id=None,
            webhook_id=webhook_id,
            scheduled_slot_ms=None,
            idempotency_key=delivery_key,
            session_id=record.session_id,
            run_id=None,
            status="running",
        )
        if delivery is None:
            return {"webhook_id": webhook_id, "status": "duplicate"}
        await uow.automations.mark_webhook_triggered(webhook_id)

    outcome = await execute_automated_prompt(
        database=request.app.state.database,
        settings=request.app.state.settings,
        runtime_pool=request.app.state.runtime_pool,
        context=context,
        prompt=prompt,
        title=f"Webhook: {record.name}",
        planning_mode_override=record.planning_mode,
        preferred_session_id=record.session_id,
        notifier=_notifier(request),
    )

    async with TenantUnitOfWork(
        request.app.state.database,
        context,
        planning_settings=request.app.state.settings.planning,
        workflow_settings=request.app.state.settings.workflow,
    ) as uow:
        await uow.automations.update_delivery(
            delivery.delivery_id,
            session_id=outcome.session_id,
            run_id=outcome.run_id,
            status=outcome.status,
            error_detail=outcome.error_detail,
        )

    return {
        "webhook_id": webhook_id,
        "delivery_id": delivery.delivery_id,
        "session_id": outcome.session_id,
        "run_id": outcome.run_id,
        "status": outcome.status,
    }


# ── Notification Channels ─────────────────────────────────────────────


class ChannelCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    channel_type: Literal["slack", "discord", "feishu", "wecom", "webhook"]
    url: str = Field(min_length=8, max_length=2048)
    signing_secret: str = Field(default="", max_length=512)
    events: list[Literal["completed", "failed", "awaiting_user"]] = Field(
        default_factory=lambda: ["completed", "failed", "awaiting_user"]
    )
    enabled: bool = True


@router.get("/channels")
async def list_channels(uow: TenantUnitOfWork = Depends(tenant_uow)):
    records = await uow.automations.list_channels()
    return {"channels": [_serialize_channel(r) for r in records]}


@router.post("/channels")
async def create_channel(
    body: ChannelCreateRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    keyring = _require_keyring(request)
    if body.channel_type not in CHANNEL_TYPES:
        raise HTTPException(status_code=422, detail="unsupported channel_type")
    if not body.events or any(ev not in CHANNEL_EVENTS for ev in body.events):
        raise HTTPException(status_code=422, detail="invalid notification events")

    try:
        validated_url = NetworkPolicy(allow_private_networks=False).validate_url(body.url)
    except NetworkPolicyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    channel_id = str(uuid4())
    secret_id = str(uuid4())
    envelope = encrypt_channel_destination(
        keyring,
        tenant_id=context.tenant_id,
        workspace_id=context.workspace_id,
        channel_id=channel_id,
        channel_type=body.channel_type,
        secret_id=secret_id,
        destination=ChannelDestination(
            url=validated_url,
            signing_secret=body.signing_secret.strip(),
        ),
    )
    record = await uow.automations.create_channel(
        channel_id=channel_id,
        name=body.name.strip(),
        channel_type=body.channel_type,
        events=tuple(dict.fromkeys(body.events)),
        secret_id=secret_id,
        envelope=envelope,
        url_preview=sanitize_channel_url_preview(validated_url),
        enabled=body.enabled,
    )
    return _serialize_channel(record)


@router.delete("/channels/{channel_id}")
async def delete_channel(
    channel_id: str,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    deleted = await uow.automations.delete_channel(channel_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="channel not found")
    return {"deleted": True, "channel_id": channel_id}


@router.post("/channels/{channel_id}/test")
async def test_channel(
    channel_id: str,
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    channel = await uow.automations.get_channel(channel_id)
    if channel is None:
        raise HTTPException(status_code=404, detail="channel not found")
    results = await _notifier(request).dispatch_event(
        context,
        event_type="completed",
        title=f"Test notification ({channel.name})",
        summary="MultiClaw notification channel verification succeeded.",
        metadata={"channel_id": channel_id},
        channel_ids=[channel_id],
    )
    return {"results": results}
