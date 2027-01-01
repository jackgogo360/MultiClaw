from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import ipaddress
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from multiclaw.im.models import CardActionEvent, IMGatewayRecord, InboundMessageEvent
from multiclaw.security.redaction import redact
from multiclaw.tools.network_policy import NetworkPolicy, NetworkPolicyError


class IMProviderError(RuntimeError):
    """Sanitized provider failure with a non-secret error code."""

    def __init__(self, error_code: str, message: str = "IM provider request failed") -> None:
        super().__init__(message)
        self.error_code = error_code[:64]


@dataclass(frozen=True, slots=True)
class CredentialValidationResult:
    ok: bool
    preview: str
    error_code: str | None = None
    detail: str | None = None


def mask_secret_value(value: str, *, prefix_len: int = 6) -> str:
    cleaned = value.strip()
    if not cleaned:
        return "***"
    if len(cleaned) <= prefix_len:
        return cleaned[:2] + "***"
    return f"{cleaned[:prefix_len]}***"


def sanitize_im_text(text: str, *, limit: int = 3500) -> str:
    redacted = str(redact(text or "")).strip()
    if not redacted:
        return ""
    if len(redacted) <= limit:
        return redacted
    return redacted[: max(1, limit - 3)].rstrip() + "..."


def validate_outbound_url(
    url: str,
    *,
    allow_private_networks: bool = False,
) -> str:
    try:
        return NetworkPolicy(allow_private_networks=allow_private_networks).validate_url(url)
    except NetworkPolicyError as exc:
        raise IMProviderError("unsafe_url", str(exc)) from exc


def validate_ws_url(
    url: str,
    *,
    allow_private_networks: bool = False,
) -> str:
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in {"ws", "wss"}:
        raise IMProviderError("unsafe_ws_url", "unsupported websocket scheme")
    if parsed.username or parsed.password or not parsed.hostname:
        raise IMProviderError("unsafe_ws_url", "invalid websocket URL")
    http_equiv = f"https://{parsed.netloc}{parsed.path or ''}"
    validate_outbound_url(http_equiv, allow_private_networks=allow_private_networks)
    return url.strip()


def resolve_base_url(
    config: Mapping[str, Any],
    *,
    default_url: str,
    allow_private_networks: bool = False,
) -> str:
    raw = str(config.get("api_base_url") or default_url).strip().rstrip("/")
    parsed = urlsplit(raw)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("api_base_url must be a valid HTTP(S) URL")
    if parsed.username or parsed.password:
        raise ValueError("api_base_url must not contain credentials")
    if not allow_private_networks:
        hostname = (parsed.hostname or "").lower().strip("[]")
        if hostname in {"localhost"} or hostname.endswith(".local"):
            raise ValueError("private or local hostnames are forbidden")
        try:
            addr = ipaddress.ip_address(hostname)
        except ValueError:
            addr = None
        if addr is not None and (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_reserved
            or addr.is_multicast
            or addr.is_unspecified
        ):
            raise ValueError("private or loopback IP addresses are forbidden")
    return raw


class IMProviderAdapter(Protocol):
    platform: str

    def validate_credentials(
        self,
        credentials: Mapping[str, Any],
        config: Mapping[str, Any],
        *,
        transport_mode: str,
    ) -> None: ...

    def credential_preview(self, credentials: Mapping[str, Any]) -> str: ...

    async def test_connection(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
    ) -> CredentialValidationResult: ...

    async def send_text(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        chat_id: str,
        text: str,
        *,
        reply_to_message_id: str | None = None,
        editable: bool = False,
    ) -> str | None: ...

    async def update_message(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        chat_id: str,
        message_id: str,
        text: str,
    ) -> bool: ...

    async def send_approval_card(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        chat_id: str,
        *,
        title: str,
        body: str,
        target_kind: str,
        target_id: str,
        version: int,
        short_code: str | None = None,
    ) -> tuple[str | None, bool]: ...

    async def resolve_card(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        chat_id: str,
        message_id: str,
        *,
        title: str,
        summary: str,
    ) -> bool: ...

    async def run_long_connection(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        *,
        on_message: Callable[[InboundMessageEvent], Awaitable[None]],
        on_card_action: Callable[[CardActionEvent], Awaitable[dict[str, Any] | None]],
        on_status: Callable[[str, str | None], Awaitable[None]],
        stop_event: asyncio.Event,
    ) -> None: ...


HttpClientFactory = Callable[[], httpx.AsyncClient]
