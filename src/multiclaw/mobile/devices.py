"""Push device management for the native mobile clients.

Only the mobile Bearer track may register devices: every row is bound to the
calling ``mobile_sessions`` row, so revoking or expiring the device session
also stops delivery.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from multiclaw.mobile.push import (
    EXPO_TOKEN_PATTERN,
    PUSH_EVENTS,
    MobilePushService,
    encrypt_push_token,
    push_token_digest,
)
from multiclaw.storage.repositories.auth import MobilePushDeviceRecord
from multiclaw.storage.uow import AuthUnitOfWork

router = APIRouter(prefix="/mobile/devices")

PushEvent = Literal["awaiting_user", "completed", "failed", "proactive_brief", "proactive_alert"]


def _dedupe_events(value: list[str] | None) -> list[str] | None:
    if value is None:
        return None
    return [event for event in PUSH_EVENTS if event in set(value)]


class RegisterDeviceRequest(BaseModel):
    provider: Literal["expo"] = "expo"
    token: str = Field(min_length=1, max_length=256)
    events: list[PushEvent] = Field(default_factory=lambda: list(PUSH_EVENTS))

    @field_validator("token")
    @classmethod
    def _validate_token(cls, value: str) -> str:
        value = value.strip()
        if not EXPO_TOKEN_PATTERN.fullmatch(value):
            raise ValueError("invalid push token")
        return value

    @field_validator("events")
    @classmethod
    def _normalize_events(cls, value: list[str]) -> list[str]:
        return _dedupe_events(value) or []


class UpdateDeviceRequest(BaseModel):
    enabled: bool | None = None
    events: list[PushEvent] | None = None

    @field_validator("events")
    @classmethod
    def _normalize_events(cls, value: list[str] | None) -> list[str] | None:
        return _dedupe_events(value)


class DeviceResponse(BaseModel):
    device_id: str
    platform: str
    provider: str
    events: list[str]
    enabled: bool
    created_at: int
    updated_at: int


def _response(record: MobilePushDeviceRecord) -> DeviceResponse:
    # The push token is never echoed back.
    return DeviceResponse(
        device_id=record.device_id,
        platform=record.platform,
        provider=record.provider,
        events=list(record.events),
        enabled=record.enabled,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def _mobile_caller(request: Request) -> tuple[str, str]:
    user = getattr(request.state, "authenticated_user", None)
    session_id = getattr(request.state, "mobile_session_id", None)
    if user is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not session_id:
        raise HTTPException(status_code=403, detail="Mobile session required")
    return user.id, session_id


def _push_service(request: Request) -> MobilePushService | None:
    return getattr(request.app.state, "mobile_push", None)


@router.post("/register", response_model=DeviceResponse)
async def register_device(body: RegisterDeviceRequest, request: Request) -> DeviceResponse:
    user_id, session_id = _mobile_caller(request)
    push = _push_service(request)
    if push is None or not push.available or push.keyring is None:
        raise HTTPException(status_code=503, detail="Push notifications are not enabled on this server")
    async with AuthUnitOfWork(request.app.state.database) as uow:
        sessions = uow.mobile_sessions
        if not await sessions.is_active(session_id=session_id, user_id=user_id):
            raise HTTPException(status_code=401, detail="Unauthorized")
        platform = await sessions.platform_for(session_id=session_id, user_id=user_id)
        secret_id, envelope = encrypt_push_token(
            push.keyring,
            user_id=user_id,
            mobile_session_id=session_id,
            provider=body.provider,
            token=body.token,
        )
        record = await uow.mobile_push_devices.upsert(
            user_id=user_id,
            mobile_session_id=session_id,
            platform=platform,
            provider=body.provider,
            events=tuple(body.events),
            token_digest=push_token_digest(body.token),
            secret_id=secret_id,
            envelope=envelope,
        )
    return _response(record)


@router.get("/current", response_model=DeviceResponse | None)
async def current_device(request: Request) -> DeviceResponse | None:
    user_id, session_id = _mobile_caller(request)
    async with AuthUnitOfWork(request.app.state.database, read_only=True) as uow:
        record = await uow.mobile_push_devices.get_for_session(mobile_session_id=session_id, user_id=user_id)
    return None if record is None else _response(record)


@router.patch("/{device_id}", response_model=DeviceResponse)
async def update_device(device_id: str, body: UpdateDeviceRequest, request: Request) -> DeviceResponse:
    user_id, _ = _mobile_caller(request)
    async with AuthUnitOfWork(request.app.state.database) as uow:
        record = await uow.mobile_push_devices.update_preferences(
            device_id=device_id,
            user_id=user_id,
            enabled=body.enabled,
            events=None if body.events is None else tuple(body.events),
        )
    if record is None:
        raise HTTPException(status_code=404, detail="Device not found")
    return _response(record)


@router.delete("/{device_id}")
async def delete_device(device_id: str, request: Request) -> dict[str, bool]:
    user_id, _ = _mobile_caller(request)
    async with AuthUnitOfWork(request.app.state.database) as uow:
        deleted = await uow.mobile_push_devices.delete(device_id=device_id, user_id=user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Device not found")
    return {"ok": True}
