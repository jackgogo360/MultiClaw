from __future__ import annotations

import json
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field

from multiclaw.api.dependencies import tenant_context, tenant_uow
from multiclaw.auth.middleware import require_recent_auth
from multiclaw.im.dispatcher import IMDispatcher
from multiclaw.im.models import (
    BindingRecord,
    IMGatewayRecord,
    IM_SECRET_NAME,
    IM_SECRET_PROVIDER_KIND,
)
from multiclaw.im.pairing import derive_pairing_code_digest, generate_pairing_code
from multiclaw.im.providers import build_provider_registry
from multiclaw.im.worker import IMGatewayWorker
from multiclaw.secrets.envelope import EnvelopeFields, SecretEnvelopeService
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy import TenantContext

router = APIRouter(prefix="/api/im")


class IMGatewayCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: Literal["feishu", "wecom", "slack"]
    transport_mode: Literal["long_conn", "webhook"] | None = None
    name: str = Field(min_length=1, max_length=128)
    enabled: bool = True
    allow_group_mentions: bool = False
    config: dict[str, Any] = Field(default_factory=dict)
    credentials: dict[str, Any]


class IMGatewayUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transport_mode: Literal["long_conn", "webhook"] | None = None
    name: str | None = Field(default=None, min_length=1, max_length=128)
    enabled: bool | None = None
    allow_group_mentions: bool | None = None
    config: dict[str, Any] | None = None
    credentials: dict[str, Any] | None = None


def _require_im_enabled(request: Request) -> None:
    if not getattr(request.app.state.settings.im, "enabled", False):
        raise HTTPException(status_code=503, detail="IM gateway is disabled")


def _providers(request: Request):
    providers = getattr(request.app.state, "im_providers", None)
    if providers is None:
        allow_private = bool(
            getattr(
                getattr(request.app.state.settings, "tools", None),
                "web_fetch_allow_private_networks",
                False,
            )
        )
        providers = build_provider_registry(allow_private_networks=allow_private)
        request.app.state.im_providers = providers
    return providers


def _dispatcher(request: Request) -> IMDispatcher:
    dispatcher = getattr(request.app.state, "im_dispatcher", None)
    if dispatcher is None:
        from multiclaw.runtime.background import BackgroundRunManager

        bg = getattr(request.app.state, "background_runs", None)
        if bg is None:
            bg = BackgroundRunManager(request.app.state.database, request.app.state.settings)
            request.app.state.background_runs = bg
            request.app.state.runtime_pool.background_runs = bg
        auth = getattr(request.app.state, "auth", None)
        signing_key = auth.signing_key if auth is not None else b""
        dispatcher = IMDispatcher(
            database=request.app.state.database,
            settings=request.app.state.settings,
            runtime_pool=request.app.state.runtime_pool,
            secret_keyring=getattr(request.app.state, "secret_keyring", None),
            auth_signing_key=signing_key,
            background_runs=bg,
            providers=_providers(request),
            recovery_worker=getattr(request.app.state, "recovery_worker", None),
        )
        request.app.state.im_dispatcher = dispatcher
    return dispatcher


def _worker(request: Request) -> IMGatewayWorker | None:
    return getattr(request.app.state, "im_worker", None)


def _gateway_response(record: IMGatewayRecord) -> dict[str, Any]:
    return {
        "gateway_id": record.gateway_id,
        "platform": record.platform,
        "transport_mode": record.transport_mode,
        "name": record.name,
        "enabled": record.enabled,
        "allow_group_mentions": record.allow_group_mentions,
        "config": record.config,
        "credential_preview": record.credential_preview,
        "status": record.status,
        "last_error_code": record.last_error_code,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _binding_response(record: BindingRecord) -> dict[str, Any]:
    return {
        "binding_id": record.binding_id,
        "gateway_id": record.gateway_id,
        "platform": record.platform,
        "external_user_id": record.external_user_id,
        "external_chat_id": record.external_chat_id,
        "chat_scope": record.chat_scope,
        "active_session_id": record.active_session_id,
        "status": record.status,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _encrypt_gateway_credentials(
    request: Request,
    *,
    context: TenantContext,
    platform: str,
    credentials: dict[str, Any],
):
    keyring = getattr(request.app.state, "secret_keyring", None)
    if keyring is None:
        raise HTTPException(status_code=503, detail="secret storage unavailable")
    secret_id = str(uuid4())
    raw_bytes = bytearray(
        json.dumps(credentials, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    try:
        envelope = SecretEnvelopeService(keyring).encrypt(
            bytes(raw_bytes),
            EnvelopeFields(
                tenant_id=context.tenant_id,
                workspace_id=context.workspace_id,
                secret_id=secret_id,
                provider_kind=IM_SECRET_PROVIDER_KIND,
                provider_name=platform,
                secret_name=IM_SECRET_NAME,
            ),
        )
    finally:
        for i in range(len(raw_bytes)):
            raw_bytes[i] = 0
    return secret_id, envelope


def _default_transport(platform: str) -> str:
    return "webhook" if platform == "wecom" else "long_conn"


async def _ensure_active_tenant(uow: TenantUnitOfWork) -> None:
    user = await uow.users.get_current()
    workspace = await uow.workspaces.get_current()
    if user.status != "active" or workspace.status != "active":
        raise HTTPException(status_code=403, detail="Account unavailable")


# ── Authenticated gateway management ─────────────────────────────────────────


@router.get("/gateways")
async def list_gateways(
    request: Request,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    settings = request.app.state.settings.im
    rows = await uow.im.list_gateways()
    return {
        "enabled": bool(settings.enabled),
        "allowed_platforms": list(settings.allowed_platforms),
        "gateways": [_gateway_response(item) for item in rows],
    }


@router.post("/gateways", status_code=201)
async def create_gateway(
    body: IMGatewayCreateRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),
):
    _require_im_enabled(request)
    settings = request.app.state.settings.im
    if body.platform not in settings.allowed_platforms:
        raise HTTPException(status_code=422, detail=f"platform {body.platform!r} is disabled")

    transport_mode = body.transport_mode or _default_transport(body.platform)
    provider = _providers(request).get(body.platform)
    if provider is None:
        raise HTTPException(status_code=422, detail="unsupported IM platform")
    try:
        provider.validate_credentials(
            body.credentials,
            body.config,
            transport_mode=transport_mode,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    preview = provider.credential_preview(body.credentials)
    secret_id, envelope = _encrypt_gateway_credentials(
        request,
        context=context,
        platform=body.platform,
        credentials=body.credentials,
    )
    async with TenantUnitOfWork(
        request.app.state.database,
        context,
        planning_settings=request.app.state.settings.planning,
        workflow_settings=request.app.state.settings.workflow,
    ) as uow:
        await _ensure_active_tenant(uow)
        if await uow.im.count_gateways() >= settings.max_gateways_per_tenant:
            raise HTTPException(status_code=429, detail="maximum IM gateways reached for tenant")
        record = await uow.im.create_gateway(
            gateway_id=str(uuid4()),
            platform=body.platform,
            transport_mode=transport_mode,
            name=body.name.strip(),
            secret_id=secret_id,
            envelope=envelope,
            credential_preview=preview,
            config=body.config,
            enabled=body.enabled,
            allow_group_mentions=body.allow_group_mentions,
            status="disconnected",
        )
    worker = _worker(request)
    if worker is not None:
        await worker.sync_gateway(record)
    return _gateway_response(record)


@router.patch("/gateways/{gateway_id}")
async def update_gateway(
    gateway_id: str,
    body: IMGatewayUpdateRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),
):
    _require_im_enabled(request)
    async with TenantUnitOfWork(
        request.app.state.database,
        context,
        planning_settings=request.app.state.settings.planning,
        workflow_settings=request.app.state.settings.workflow,
    ) as uow:
        await _ensure_active_tenant(uow)
        existing = await uow.im.get_gateway(gateway_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="IM gateway not found")

        provider = _providers(request)[existing.platform]
        transport_mode = body.transport_mode or existing.transport_mode
        config = existing.config if body.config is None else body.config

        secret_id: str | None = None
        envelope = None
        preview: str | None = None
        if body.credentials is not None:
            try:
                provider.validate_credentials(
                    body.credentials,
                    config,
                    transport_mode=transport_mode,
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            preview = provider.credential_preview(body.credentials)
            secret_id, envelope = _encrypt_gateway_credentials(
                request,
                context=context,
                platform=existing.platform,
                credentials=body.credentials,
            )
        elif body.transport_mode is not None or body.config is not None:
            creds = _dispatcher(request).decrypt_gateway_credentials(existing)
            try:
                provider.validate_credentials(creds, config, transport_mode=transport_mode)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            finally:
                creds.clear()

        invalidate = getattr(provider, "invalidate_cache", None)
        if callable(invalidate):
            invalidate(gateway_id)

        updated = await uow.im.update_gateway(
            gateway_id,
            name=None if body.name is None else body.name.strip(),
            transport_mode=body.transport_mode,
            enabled=body.enabled,
            allow_group_mentions=body.allow_group_mentions,
            config=body.config,
            secret_id=secret_id,
            envelope=envelope,
            credential_preview=preview,
        )
        assert updated is not None
    worker = _worker(request)
    if worker is not None:
        await worker.sync_gateway(updated)
    return _gateway_response(updated)


@router.delete("/gateways/{gateway_id}")
async def delete_gateway(
    gateway_id: str,
    request: Request,
    context: TenantContext = Depends(tenant_context),
):
    _require_im_enabled(request)
    async with TenantUnitOfWork(
        request.app.state.database,
        context,
        planning_settings=request.app.state.settings.planning,
        workflow_settings=request.app.state.settings.workflow,
        read_only=True,
    ) as uow:
        await _ensure_active_tenant(uow)
        existing = await uow.im.get_gateway(gateway_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="IM gateway not found")
    worker = _worker(request)
    if worker is not None:
        await worker.stop_gateway(gateway_id)
    async with TenantUnitOfWork(
        request.app.state.database,
        context,
        planning_settings=request.app.state.settings.planning,
        workflow_settings=request.app.state.settings.workflow,
    ) as uow:
        await uow.im.delete_gateway(gateway_id)
    return {"ok": True}


@router.post("/gateways/{gateway_id}/test")
async def test_gateway(
    gateway_id: str,
    request: Request,
    context: TenantContext = Depends(tenant_context),
):
    _require_im_enabled(request)
    async with TenantUnitOfWork(
        request.app.state.database,
        context,
        planning_settings=request.app.state.settings.planning,
        workflow_settings=request.app.state.settings.workflow,
        read_only=True,
    ) as uow:
        await _ensure_active_tenant(uow)
        gateway = await uow.im.get_gateway(gateway_id)
    if gateway is None:
        raise HTTPException(status_code=404, detail="IM gateway not found")
    dispatcher = _dispatcher(request)
    creds = dispatcher.decrypt_gateway_credentials(gateway)
    try:
        result = await _providers(request)[gateway.platform].test_connection(gateway, creds)
    finally:
        creds.clear()
    return {
        "ok": result.ok,
        "preview": result.preview,
        "error_code": result.error_code,
        "detail": result.detail,
    }


@router.post("/gateways/{gateway_id}/pairing-code")
async def issue_pairing_code(
    gateway_id: str,
    request: Request,
    _recent_user=Depends(require_recent_auth),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    del _recent_user
    _require_im_enabled(request)
    gateway = await uow.im.get_gateway(gateway_id)
    if gateway is None:
        raise HTTPException(status_code=404, detail="IM gateway not found")
    auth = getattr(request.app.state, "auth", None)
    if auth is None or not getattr(auth, "signing_key", None):
        raise HTTPException(status_code=503, detail="auth runtime unavailable")

    code = generate_pairing_code()
    digest = derive_pairing_code_digest(
        auth.signing_key,
        gateway_id=gateway.gateway_id,
        code=code,
    )
    ttl_ms = int(request.app.state.settings.im.pairing_ttl_seconds) * 1000
    pairing_id, expires_at = await uow.im.create_pairing_code(
        gateway_id=gateway.gateway_id,
        code_digest=digest,
        ttl_ms=ttl_ms,
    )
    return {
        "pairing_id": pairing_id,
        "gateway_id": gateway.gateway_id,
        "code": code,
        "expires_at": expires_at,
    }


@router.get("/bindings")
async def list_bindings(
    gateway_id: str | None = Query(default=None),
    include_revoked: bool = Query(default=False),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    rows = await uow.im.list_bindings(gateway_id=gateway_id, include_revoked=include_revoked)
    return [_binding_response(item) for item in rows]


@router.delete("/bindings/{binding_id}")
async def revoke_binding(
    binding_id: str,
    request: Request,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    _require_im_enabled(request)
    revoked = await uow.im.revoke_binding(binding_id)
    if not revoked:
        raise HTTPException(status_code=404, detail="IM binding not found")
    return {"ok": True}


# ── Public IM platform callback endpoints ────────────────────────────────────


@router.post("/feishu/callback/{gateway_id}")
async def feishu_callback(gateway_id: str, request: Request):
    _require_im_enabled(request)
    raw_body = await request.body()
    return await _dispatcher(request).handle_feishu_webhook(
        gateway_id,
        headers=request.headers,
        raw_body=raw_body,
    )


@router.get("/wecom/callback/{gateway_id}", response_class=PlainTextResponse)
async def wecom_callback_verify(
    gateway_id: str,
    request: Request,
    msg_signature: str | None = Query(default=None),
    timestamp: str | None = Query(default=None),
    nonce: str | None = Query(default=None),
    echostr: str | None = Query(default=None),
):
    _require_im_enabled(request)
    plaintext = await _dispatcher(request).verify_wecom_url(
        gateway_id,
        msg_signature=msg_signature,
        timestamp=timestamp,
        nonce=nonce,
        echostr=echostr,
    )
    return PlainTextResponse(content=plaintext)


@router.post("/wecom/callback/{gateway_id}", response_class=PlainTextResponse)
async def wecom_callback_event(
    gateway_id: str,
    request: Request,
    msg_signature: str | None = Query(default=None),
    timestamp: str | None = Query(default=None),
    nonce: str | None = Query(default=None),
):
    _require_im_enabled(request)
    raw_body = await request.body()
    text = await _dispatcher(request).handle_wecom_webhook(
        gateway_id,
        msg_signature=msg_signature,
        timestamp=timestamp,
        nonce=nonce,
        raw_body=raw_body,
    )
    return PlainTextResponse(content=text)


@router.post("/slack/events/{gateway_id}")
async def slack_events_callback(gateway_id: str, request: Request):
    _require_im_enabled(request)
    raw_body = await request.body()
    return await _dispatcher(request).handle_slack_events_webhook(
        gateway_id,
        headers=request.headers,
        raw_body=raw_body,
    )


@router.post("/slack/interactions/{gateway_id}")
async def slack_interactions_callback(gateway_id: str, request: Request):
    _require_im_enabled(request)
    raw_body = await request.body()
    return await _dispatcher(request).handle_slack_interaction_webhook(
        gateway_id,
        headers=request.headers,
        raw_body=raw_body,
    )
