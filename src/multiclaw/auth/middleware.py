import re
import jwt
from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response

from multiclaw.auth.models import (
    CSRF_COOKIE_NAME,
    MOBILE_CLIENT_CLAIM,
    RECENT_AUTH_MAX_AGE_SECONDS,
    SAFE_METHODS,
    SESSION_COOKIE_NAME,
    SESSION_TOKEN_AUDIENCE,
    UserRecord,
)
from multiclaw.security.csrf import csrf_failure_reason, extract_request_origin
from multiclaw.storage.uow import AuthUnitOfWork
from sqlalchemy import select


PUBLIC_PREFIXES = ("/auth/", "/api/auth/", "/assets/")
PUBLIC_EXACT = {
    "/multiclaw.png",
    "/api/health/live",
    "/api/health/ready",
    "/metrics",
    "/api/mobile/bootstrap",
}
# Native clients hold no cookies, so there is no ambient credential to forge.
MOBILE_AUTH_PREFIXES = ("/auth/mobile/", "/api/auth/mobile/")
_AUTH_COOKIE_NAMES = (SESSION_COOKIE_NAME, CSRF_COOKIE_NAME, "recovery_token")
_WEBHOOK_INVOKE_RE = re.compile(r"^/api/webhooks/[^/]+$")
_IM_POST_CALLBACK_RE = re.compile(
    r"^/api/im/(?:feishu/callback|wecom/callback|slack/events|slack/interactions)/[^/]+$"
)
_IM_GET_CALLBACK_RE = re.compile(r"^/api/im/wecom/callback/[^/]+$")
RECOVERY_ROUTE_METHODS = {
    ("GET", "/api/account/deletion"),
    ("POST", "/api/account/deletion/recover"),
}
PENDING_DELETION_ROUTE_METHODS = {
    ("POST", "/api/account/deletion"),
    *RECOVERY_ROUTE_METHODS,
}


def _extract_bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if header[:7].lower() != "bearer ":
        return None
    return header[7:].strip() or None


def _is_public_webhook_invoke(method: str, path: str) -> bool:
    if method == "POST" and (
        _WEBHOOK_INVOKE_RE.fullmatch(path) is not None
        or _IM_POST_CALLBACK_RE.fullmatch(path) is not None
    ):
        return True
    if method == "GET" and _IM_GET_CALLBACK_RE.fullmatch(path) is not None:
        return True
    return False


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        auth = request.app.state.auth
        # Dual-track auth: any auth cookie present => strict browser track
        # (cookie + CSRF). Only cookie-less Authorization: Bearer requests use
        # the mobile token track, which is not CSRF-able.
        has_auth_cookie = any(request.cookies.get(name) for name in _AUTH_COOKIE_NAMES)
        bearer_token = _extract_bearer(request)
        bearer_track = bearer_token is not None and not has_auth_cookie
        token = bearer_token if bearer_track else request.cookies.get(SESSION_COOKIE_NAME)
        user = None
        pending_user = None
        token_iat = None
        mobile_session_id: str | None = None
        mobile_expires_at: int | None = None
        request.state.request_started_at_ms = getattr(request.state, "request_started_at_ms", 0)
        if token and hasattr(request.app.state, "database"):
            try:
                payload = jwt.decode(
                    token,
                    auth.signing_key,
                    algorithms=["HS256"],
                    audience=SESSION_TOKEN_AUDIENCE,
                )
                subject = _validated_subject(payload["sub"])
                _validated_email(payload["email"])
                token_auth_epoch = _validated_auth_epoch(payload["auth_epoch"])
                token_iat = _validated_iat(payload["iat"])
                is_mobile_token = payload.get("client") == MOBILE_CLIENT_CLAIM
                if is_mobile_token != bearer_track:
                    # Mobile tokens are Bearer-only; browser tokens are cookie-only.
                    raise ValueError("token used on the wrong auth track")
                if bearer_track:
                    mobile_session_id = _validated_subject(payload.get("jti"))
                    mobile_expires_at = _validated_iat(payload["exp"])
            except (
                jwt.ExpiredSignatureError,
                jwt.InvalidTokenError,
                KeyError,
                TypeError,
                ValueError,
            ):
                payload = None
                token_iat = None
            else:
                async with AuthUnitOfWork(request.app.state.database, read_only=True) as uow:
                    current_user = await uow.users.get_by_id(subject)
                    session_active = True
                    if bearer_track and current_user is not None:
                        session_active = await uow.mobile_sessions.is_active(
                            session_id=mobile_session_id or "",
                            user_id=current_user.id,
                        )
                if not session_active:
                    token_iat = None
                    current_user = None
                if current_user is not None and current_user.status == "pending_purge":
                    pending_user = current_user
                if (
                    current_user is not None
                    and current_user.auth_epoch == token_auth_epoch
                    and current_user.status in {"active", "pending_purge"}
                ):
                    user = current_user

        request.state.authenticated_user = user
        request.state.pending_auth_user = pending_user
        request.state.authenticated_iat = token_iat
        request.state.mobile_session_id = mobile_session_id if user is not None else None
        request.state.mobile_session_expires_at = mobile_expires_at
        request.state.user = _user_payload(user)

        path = request.url.path
        if _is_public_webhook_invoke(request.method, path):
            response = await _maybe_handle_preflight(request, call_next)
            return _with_cors_headers(request, response)

        is_recovery_route = (request.method, path) in RECOVERY_ROUTE_METHODS
        csrf_exempt = bearer_track or (
            not has_auth_cookie and path.startswith(MOBILE_AUTH_PREFIXES)
        )
        if request.method not in SAFE_METHODS and not csrf_exempt:
            reason = csrf_failure_reason(request, auth.allowed_origins)
            if reason is not None:
                return _with_cors_headers(
                    request,
                    JSONResponse({"detail": "CSRF validation failed"}, status_code=403),
                )

        if request.method == "OPTIONS" and request.headers.get("origin"):
            return _with_cors_headers(request, Response(status_code=204))

        # Public paths
        if path.startswith(PUBLIC_PREFIXES) or path in PUBLIC_EXACT:
            response = await _maybe_handle_preflight(request, call_next)
            return _with_cors_headers(request, response)

        # HTML index page is always served (frontend handles auth state)
        if path == "/":
            response = await _maybe_handle_preflight(request, call_next)
            return _with_cors_headers(request, response)

        if is_recovery_route:
            response = await _maybe_handle_preflight(request, call_next)
            return _with_cors_headers(request, response)

        # All other routes require auth
        if not user:
            if pending_user is not None:
                if (request.method, path) in PENDING_DELETION_ROUTE_METHODS:
                    response = await _maybe_handle_preflight(request, call_next)
                    return _with_cors_headers(request, response)
                return _with_cors_headers(
                    request,
                    JSONResponse({"detail": "Account pending deletion"}, status_code=403),
                )
            return _with_cors_headers(
                request,
                JSONResponse({"detail": "Unauthorized"}, status_code=401),
            )
        if user.status == "pending_purge" and (request.method, path) not in PENDING_DELETION_ROUTE_METHODS:
            return _with_cors_headers(
                request,
                JSONResponse({"detail": "Account pending deletion"}, status_code=403),
            )

        response = await _maybe_handle_preflight(request, call_next)
        return _with_cors_headers(request, response)


def require_auth(request: Request) -> UserRecord:
    user = getattr(request.state, "authenticated_user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return user


def _user_payload(user: UserRecord | None) -> dict[str, str] | None:
    if user is None:
        return None
    return {"id": user.id, "email": user.email}


def _validated_subject(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("sub must be a non-empty string")
    return value


def _validated_email(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("email must be a non-empty string")
    return value


def _validated_auth_epoch(value: object) -> int:
    if type(value) is not int:
        raise ValueError("auth_epoch must be an exact int")
    return value


def _validated_iat(value: object) -> int:
    if type(value) is not int:
        raise ValueError("iat must be an exact int")
    return value


async def require_recent_auth(request: Request) -> UserRecord:
    user = require_auth(request)
    token_iat = getattr(request.state, "authenticated_iat", None)
    if type(token_iat) is not int:
        raise HTTPException(status_code=401, detail="Unauthorized")
    request_started_at_ms = getattr(request.state, "request_started_at_ms", 0)
    if type(request_started_at_ms) is int and request_started_at_ms > 0:
        db_now_seconds = request_started_at_ms // 1000
    else:
        async with request.app.state.database.connect() as conn:
            result = await conn.execute(select(request.app.state.database.dialect.db_now_ms()))
            db_now_seconds = int(result.scalar_one()) // 1000
    if db_now_seconds - token_iat > RECENT_AUTH_MAX_AGE_SECONDS:
        raise HTTPException(status_code=401, detail="Recent authentication required")
    return user


async def _maybe_handle_preflight(request: Request, call_next) -> Response:
    if request.method == "OPTIONS" and request.headers.get("origin"):
        return Response(status_code=204)
    return await call_next(request)


def _with_cors_headers(request: Request, response: Response) -> Response:
    origin = extract_request_origin(request)
    allowed_origins = getattr(getattr(request.app.state, "auth", None), "allowed_origins", frozenset())
    if origin is None or origin not in allowed_origins:
        return response
    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Access-Control-Allow-Credentials"] = "true"
    response.headers["Vary"] = "Origin"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-CSRF-Token"
    response.headers["Access-Control-Allow-Methods"] = "GET,HEAD,OPTIONS,POST,PUT,PATCH,DELETE"
    return response
