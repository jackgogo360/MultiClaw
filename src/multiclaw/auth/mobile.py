"""Bearer-token authentication endpoints for the native mobile clients.

These endpoints never set cookies. Mobile tokens carry ``client="mobile"`` and a
``jti`` bound to a revocable ``mobile_sessions`` row; the browser cookie + CSRF
track in ``AuthMiddleware`` is unaffected.
"""

from __future__ import annotations

import jwt
from fastapi import APIRouter, HTTPException, Request

from multiclaw.auth.models import (
    LOGIN_CODE_PURPOSE,
    MOBILE_CLIENT_CLAIM,
    MOBILE_SESSION_TTL_SECONDS,
    SESSION_TOKEN_AUDIENCE,
    AuthResponse,
    MobileRecoveryTokenResponse,
    MobileTokenResponse,
    MobileVerifyRequest,
    SendCodeRequest,
    VerifyRequest,
    DELETION_RECOVERY_TOKEN_TTL_SECONDS,
    issue_verification_code,
)
from multiclaw.auth.router import (
    issue_deletion_recovery_token,
    send_code,
    send_deletion_recovery_code,
)
from multiclaw.storage.uow import AuthUnitOfWork

MIN_MOBILE_VERSION = "0.1.0"
API_VERSION = "0.1.0"

router = APIRouter(prefix="/auth/mobile")
public_router = APIRouter(prefix="/mobile")


def make_mobile_jwt(
    *,
    user_id: str,
    email: str,
    auth_epoch: int,
    session_id: str,
    signing_key: bytes,
    issued_at: int,
    expires_at: int,
) -> str:
    return jwt.encode(
        {
            "sub": user_id,
            "email": email,
            "aud": SESSION_TOKEN_AUDIENCE,
            "auth_epoch": auth_epoch,
            "iat": issued_at,
            "exp": expires_at,
            "client": MOBILE_CLIENT_CLAIM,
            "jti": session_id,
        },
        signing_key,
        algorithm="HS256",
    )


def _validated_code(code: str) -> str:
    code = code.strip()
    if len(code) != 6 or not code.isdigit():
        raise HTTPException(status_code=422, detail="Invalid code format")
    return code


async def _consume_login_code(uow: AuthUnitOfWork, request: Request, email: str, code: str) -> None:
    code_digest = issue_verification_code(
        request.app.state.auth.signing_key,
        email=email,
        purpose=LOGIN_CODE_PURPOSE,
        forced_code=code,
    ).code_digest
    vc = await uow.verification_codes.consume_latest_code(
        email=email,
        purpose=LOGIN_CODE_PURPOSE,
        code_digest=code_digest,
    )
    if vc is None:
        await uow.commit()
        raise HTTPException(status_code=401, detail="Invalid or expired verification code")


@router.post("/send-code", response_model=AuthResponse)
async def mobile_send_code(body: SendCodeRequest, request: Request):
    return await send_code(body, request)


@router.post("/verify", response_model=MobileTokenResponse)
async def mobile_verify(body: MobileVerifyRequest, request: Request):
    email = body.email.strip().lower()
    code = _validated_code(body.code)
    async with AuthUnitOfWork(request.app.state.database) as uow:
        await _consume_login_code(uow, request, email, code)
        user = await uow.users.create_user_with_default_workspace(email)
        session_id, expires_at_ms = await uow.mobile_sessions.create(
            user_id=user.id,
            device_name=body.device_name.strip() or "mobile device",
            platform=body.platform,
            ttl_seconds=MOBILE_SESSION_TTL_SECONDS,
        )
        now_seconds = await uow.verification_codes.db_now_ms() // 1000
    expires_at = expires_at_ms // 1000
    token = make_mobile_jwt(
        user_id=user.id,
        email=user.email,
        auth_epoch=user.auth_epoch,
        session_id=session_id,
        signing_key=request.app.state.auth.signing_key,
        issued_at=now_seconds,
        expires_at=expires_at,
    )
    return MobileTokenResponse(
        access_token=token, expires_at=expires_at, user_id=user.id, email=user.email
    )


def _require_mobile_session(request: Request) -> tuple[str, str]:
    user = getattr(request.state, "authenticated_user", None)
    session_id = getattr(request.state, "mobile_session_id", None)
    if user is None or not session_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return user.id, session_id


@router.post("/reauth", response_model=MobileTokenResponse)
async def mobile_reauth(body: VerifyRequest, request: Request):
    """Re-verify by email code and mint a fresh-``iat`` token for the same device session."""
    user_id, session_id = _require_mobile_session(request)
    email = body.email.strip().lower()
    code = _validated_code(body.code)
    current = request.state.authenticated_user
    if email != current.email:
        raise HTTPException(status_code=401, detail="Invalid or expired verification code")
    async with AuthUnitOfWork(request.app.state.database) as uow:
        await _consume_login_code(uow, request, email, code)
        user = await uow.users.get_by_id(user_id)
        if user is None or user.status != "active":
            raise HTTPException(status_code=401, detail="Unauthorized")
        if not await uow.mobile_sessions.is_active(session_id=session_id, user_id=user_id):
            raise HTTPException(status_code=401, detail="Unauthorized")
        now_seconds = await uow.verification_codes.db_now_ms() // 1000
    expires_at = int(getattr(request.state, "mobile_session_expires_at", now_seconds))
    token = make_mobile_jwt(
        user_id=user.id,
        email=user.email,
        auth_epoch=user.auth_epoch,
        session_id=session_id,
        signing_key=request.app.state.auth.signing_key,
        issued_at=now_seconds,
        expires_at=expires_at,
    )
    return MobileTokenResponse(
        access_token=token, expires_at=expires_at, user_id=user.id, email=user.email
    )


@router.post("/logout", response_model=AuthResponse)
async def mobile_logout(request: Request):
    user_id, session_id = _require_mobile_session(request)
    async with AuthUnitOfWork(request.app.state.database) as uow:
        await uow.mobile_push_devices.delete_for_session(mobile_session_id=session_id, user_id=user_id)
        await uow.mobile_sessions.revoke(session_id=session_id, user_id=user_id)
    return AuthResponse()


@router.post("/deletion-recovery/send-code", response_model=AuthResponse)
async def mobile_deletion_recovery_send_code(body: SendCodeRequest, request: Request):
    return await send_deletion_recovery_code(body, request)


@router.post("/deletion-recovery/verify", response_model=MobileRecoveryTokenResponse)
async def mobile_deletion_recovery_verify(body: VerifyRequest, request: Request):
    token = await issue_deletion_recovery_token(body, request)
    return MobileRecoveryTokenResponse(
        recovery_token=token, expires_in=DELETION_RECOVERY_TOKEN_TTL_SECONDS
    )


@public_router.get("/bootstrap")
async def mobile_bootstrap(request: Request) -> dict[str, object]:
    return {
        "app_name": "MultiClaw",
        "api_version": API_VERSION,
        "auth_modes": ["mobile_email_code"],
        "min_mobile_version": MIN_MOBILE_VERSION,
    }
