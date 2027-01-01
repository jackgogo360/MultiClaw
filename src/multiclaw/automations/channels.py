"""Outbound notification channel formatting, encryption helpers, and dispatch."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlsplit

import httpx

from multiclaw.secrets.envelope import EnvelopeFields, SecretEnvelopeService
from multiclaw.secrets.keyring import DeploymentKeyring
from multiclaw.security.redaction import public_error_message, redact
from multiclaw.storage.engine import Database
from multiclaw.storage.repositories.automations import NotificationChannelRecord
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy.context import TenantContext
from multiclaw.tools.network_policy import NetworkPolicy, NetworkPolicyError

if TYPE_CHECKING:
    from multiclaw.mobile.push import MobilePushService

logger = logging.getLogger(__name__)

CHANNEL_TYPES = frozenset({"slack", "discord", "feishu", "wecom", "webhook"})
CHANNEL_EVENTS = frozenset({"completed", "failed", "awaiting_user", "proactive_brief", "proactive_alert"})


@dataclass(frozen=True, slots=True)
class ChannelDestination:
    url: str
    signing_secret: str = ""


def sanitize_channel_url_preview(url: str) -> str:
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme or "https"
    host = parsed.netloc or "invalid"
    return f"{scheme}://{host}/***"[:128]


def encrypt_channel_destination(
    keyring: DeploymentKeyring,
    *,
    tenant_id: str,
    workspace_id: str,
    channel_id: str,
    channel_type: str,
    secret_id: str,
    destination: ChannelDestination,
):
    payload = json.dumps(
        {
            "url": destination.url,
            "signing_secret": destination.signing_secret,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return SecretEnvelopeService(keyring).encrypt(
        payload,
        EnvelopeFields(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            secret_id=secret_id,
            provider_kind="automation_channel",
            provider_name=channel_type,
            secret_name=channel_id,
        ),
    )


def decrypt_channel_destination(
    keyring: DeploymentKeyring,
    record: NotificationChannelRecord,
) -> ChannelDestination:
    raw = SecretEnvelopeService(keyring).decrypt(
        record.envelope,
        EnvelopeFields(
            tenant_id=record.tenant_id,
            workspace_id=record.workspace_id,
            secret_id=record.secret_id,
            provider_kind="automation_channel",
            provider_name=record.channel_type,
            secret_name=record.channel_id,
        ),
    )
    try:
        parsed = json.loads(bytes(raw).decode("utf-8"))
        return ChannelDestination(
            url=str(parsed.get("url") or ""),
            signing_secret=str(parsed.get("signing_secret") or ""),
        )
    finally:
        for i in range(len(raw)):
            raw[i] = 0


def format_channel_payload(
    channel_type: str,
    *,
    event_type: str,
    title: str,
    summary: str,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    safe_title = str(redact(title))
    safe_summary = str(redact(summary))
    safe_meta = redact(metadata or {})
    if channel_type == "slack":
        return {"text": f"*{safe_title}*\n{safe_summary}"}
    if channel_type == "discord":
        return {"content": f"**{safe_title}**\n{safe_summary}"}
    if channel_type == "feishu":
        return {"msg_type": "text", "content": {"text": f"{safe_title}\n{safe_summary}"}}
    if channel_type == "wecom":
        return {"msgtype": "text", "text": {"content": f"{safe_title}\n{safe_summary}"}}
    return {
        "event": event_type,
        "title": safe_title,
        "summary": safe_summary,
        "metadata": safe_meta,
    }


def sign_webhook_payload(secret: str, timestamp: str, body_bytes: bytes) -> str:
    signed = f"{timestamp}.".encode("utf-8") + body_bytes
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class NotificationDispatcher:
    def __init__(
        self,
        *,
        database: Database,
        secret_keyring: DeploymentKeyring | None,
        network_policy: NetworkPolicy | None = None,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
        mobile_push: MobilePushService | None = None,
    ) -> None:
        self._database = database
        self._mobile_push = mobile_push
        self._secret_keyring = secret_keyring
        self._network_policy = network_policy or NetworkPolicy(allow_private_networks=False)
        self._client_factory = client_factory

    async def dispatch_event(
        self,
        context: TenantContext,
        *,
        event_type: str,
        title: str,
        summary: str,
        metadata: dict[str, Any] | None = None,
        channel_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        # Mobile push only follows real run events, never targeted channel tests.
        if self._mobile_push is not None and channel_ids is None:
            meta = metadata or {}
            self._mobile_push.schedule(
                context.tenant_id,
                event_type,
                session_id=meta.get("session_id"),
                run_id=meta.get("run_id"),
            )
        if self._secret_keyring is None:
            return []

        async with TenantUnitOfWork(self._database, context, read_only=True) as uow:
            channels = await uow.automations.list_channels()

        target_ids = set(channel_ids) if channel_ids is not None else None
        selected = [
            ch
            for ch in channels
            if ch.enabled
            and (
                (target_ids is not None and ch.channel_id in target_ids)
                or (target_ids is None and event_type in ch.events)
            )
        ]
        if not selected:
            return []

        results: list[dict[str, Any]] = []
        client_ctx = (
            self._client_factory()
            if self._client_factory is not None
            else httpx.AsyncClient(timeout=10.0)
        )
        async with client_ctx as client:
            for ch in selected:
                try:
                    dest = decrypt_channel_destination(self._secret_keyring, ch)
                    validated_url = self._network_policy.validate_url(dest.url)
                    body_dict = format_channel_payload(
                        ch.channel_type,
                        event_type=event_type,
                        title=title,
                        summary=summary,
                        metadata=metadata,
                    )
                    body_bytes = json.dumps(body_dict, separators=(",", ":")).encode("utf-8")
                    headers = {"Content-Type": "application/json"}
                    if dest.signing_secret:
                        ts = str(int(time.time()))
                        headers["X-MultiClaw-Timestamp"] = ts
                        headers["X-MultiClaw-Signature"] = sign_webhook_payload(
                            dest.signing_secret, ts, body_bytes
                        )
                    resp = await client.post(validated_url, content=body_bytes, headers=headers)
                    ok = 200 <= resp.status_code < 300
                    results.append(
                        {
                            "channel_id": ch.channel_id,
                            "name": ch.name,
                            "status": "delivered" if ok else "failed",
                            "status_code": resp.status_code,
                        }
                    )
                except NetworkPolicyError as exc:
                    results.append(
                        {
                            "channel_id": ch.channel_id,
                            "name": ch.name,
                            "status": "blocked",
                            "detail": str(exc),
                        }
                    )
                except Exception as exc:
                    logger.warning("notification dispatch failed channel=%s", ch.channel_id)
                    results.append(
                        {
                            "channel_id": ch.channel_id,
                            "name": ch.name,
                            "status": "failed",
                            "detail": public_error_message(exc),
                        }
                    )
        return results
