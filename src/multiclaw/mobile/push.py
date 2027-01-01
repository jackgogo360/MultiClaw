"""Mobile push registrations and desensitized notification delivery.

Push payloads are deliberately generic: a fixed title/body per event and only
opaque routing identifiers (session, run, approval ids). They never carry model
output, tool arguments, file paths, code or secrets; the app fetches details
over its authenticated API after the user opens the notification.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Callable, Coroutine
from typing import Any
from uuid import uuid4

import httpx

from multiclaw.config.settings import MobileSettings
from multiclaw.secrets.envelope import EncryptedSecretRecord, EnvelopeFields, SecretEnvelopeService
from multiclaw.secrets.keyring import DeploymentKeyring
from multiclaw.storage.engine import Database
from multiclaw.storage.repositories.auth import MobilePushDeviceRecord
from multiclaw.storage.uow import AuthUnitOfWork
from multiclaw.tenancy.context import TenantContext

logger = logging.getLogger(__name__)

PUSH_EVENTS: tuple[str, ...] = (
    "awaiting_user",
    "completed",
    "failed",
    "proactive_brief",
    "proactive_alert",
)
PUSH_PROVIDERS = frozenset({"expo"})
EXPO_TOKEN_PATTERN = re.compile(r"^Expo(nent)?PushToken\[[A-Za-z0-9_\-]{8,200}\]$")
_ID_PATTERN = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
_EXPO_BATCH_SIZE = 100

_EVENT_TEXT: dict[str, tuple[str, str]] = {
    "awaiting_user": ("MultiClaw 等待确认", "有一项操作需要你确认"),
    "completed": ("MultiClaw 任务完成", "你的任务已完成，点击查看结果"),
    "failed": ("MultiClaw 任务失败", "你的任务未能完成，点击查看详情"),
    "proactive_brief": ("MultiClaw 每日简报已生成", "点击查看今日关注动态与待办摘要"),
    "proactive_alert": ("MultiClaw 发现一条关注更新", "点击查看详情与建议操作"),
}


def push_token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _envelope_fields(*, user_id: str, mobile_session_id: str, secret_id: str, provider: str) -> EnvelopeFields:
    return EnvelopeFields(
        tenant_id=user_id,
        workspace_id=None,
        secret_id=secret_id,
        provider_kind="mobile_push",
        provider_name=provider,
        secret_name=mobile_session_id,
    )


def encrypt_push_token(
    keyring: DeploymentKeyring,
    *,
    user_id: str,
    mobile_session_id: str,
    provider: str,
    token: str,
) -> tuple[str, EncryptedSecretRecord]:
    secret_id = str(uuid4())
    envelope = SecretEnvelopeService(keyring).encrypt(
        token.encode("utf-8"),
        _envelope_fields(
            user_id=user_id, mobile_session_id=mobile_session_id, secret_id=secret_id, provider=provider
        ),
    )
    return secret_id, envelope


def decrypt_push_token(keyring: DeploymentKeyring, record: MobilePushDeviceRecord) -> str:
    raw = SecretEnvelopeService(keyring).decrypt(
        record.envelope,
        _envelope_fields(
            user_id=record.user_id,
            mobile_session_id=record.mobile_session_id,
            secret_id=record.secret_id,
            provider=record.provider,
        ),
    )
    try:
        return bytes(raw).decode("utf-8")
    finally:
        for i in range(len(raw)):
            raw[i] = 0


def _safe_id(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if _ID_PATTERN.fullmatch(text) else None


def build_push_message(
    token: str,
    event: str,
    *,
    session_id: str | None,
    run_id: str | None = None,
    approval_id: str | None = None,
    alert_id: str | None = None,
) -> dict[str, Any]:
    """Build an Expo push message containing only fixed text and opaque ids."""
    title, body = _EVENT_TEXT[event]
    data: dict[str, str] = {"event": event}
    for key, value in (
        ("session_id", session_id),
        ("run_id", run_id),
        ("approval_id", approval_id),
        ("alert_id", alert_id),
    ):
        safe = _safe_id(value)
        if safe is not None:
            data[key] = safe
    if "alert_id" in data:
        data["deep_link"] = f"multiclaw://alerts/{data['alert_id']}"
    return {
        "to": token,
        "title": title,
        "body": body,
        "data": data,
        "sound": "default",
        "priority": "high",
    }


class MobilePushService:
    def __init__(
        self,
        *,
        database: Database,
        settings: MobileSettings,
        keyring: DeploymentKeyring | None,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self._database = database
        self._settings = settings
        self._keyring = keyring
        self._client_factory = client_factory
        self._tasks: set[asyncio.Task[Any]] = set()

    @property
    def available(self) -> bool:
        return bool(self._settings.push_enabled) and self._keyring is not None

    @property
    def keyring(self) -> DeploymentKeyring | None:
        return self._keyring

    def schedule(
        self,
        user_id: str,
        event: str,
        *,
        session_id: str | None,
        run_id: str | None = None,
        approval_id: str | None = None,
        alert_id: str | None = None,
    ) -> None:
        """Fire-and-forget delivery; failures are logged and never reach the caller."""
        if not self.available or event not in PUSH_EVENTS:
            return
        self.spawn(
            self.notify(
                user_id,
                event,
                session_id=session_id,
                run_id=run_id,
                approval_id=approval_id,
                alert_id=alert_id,
            )
        )

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        """Run a delivery coroutine in the background, tracked so ``close`` can cancel it."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def notify(
        self,
        user_id: str,
        event: str,
        *,
        session_id: str | None,
        run_id: str | None = None,
        approval_id: str | None = None,
        alert_id: str | None = None,
    ) -> int:
        if not self.available or event not in PUSH_EVENTS:
            return 0
        keyring = self._keyring
        assert keyring is not None
        try:
            async with AuthUnitOfWork(self._database, read_only=True) as uow:
                devices = await uow.mobile_push_devices.list_deliverable(user_id=user_id, event=event)
            messages: list[tuple[str, dict[str, Any]]] = []
            for device in devices:
                try:
                    token = decrypt_push_token(keyring, device)
                except Exception:
                    logger.warning("mobile push token decrypt failed device=%s", device.device_id)
                    continue
                messages.append(
                    (
                        device.device_id,
                        build_push_message(
                            token,
                            event,
                            session_id=session_id,
                            run_id=run_id,
                            approval_id=approval_id,
                            alert_id=alert_id,
                        ),
                    )
                )
            if not messages:
                return 0
            return await self._send(messages)
        except Exception as exc:
            logger.warning("mobile push delivery failed error_type=%s", type(exc).__name__)
            return 0

    async def _send(self, messages: list[tuple[str, dict[str, Any]]]) -> int:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self._settings.expo_access_token:
            headers["Authorization"] = f"Bearer {self._settings.expo_access_token}"
        delivered = 0
        unregistered: list[str] = []
        client_ctx = self._client_factory() if self._client_factory is not None else httpx.AsyncClient(timeout=10.0)
        async with client_ctx as client:
            for start in range(0, len(messages), _EXPO_BATCH_SIZE):
                batch = messages[start : start + _EXPO_BATCH_SIZE]
                response = await client.post(
                    self._settings.expo_push_url,
                    content=json.dumps([message for _, message in batch]).encode("utf-8"),
                    headers=headers,
                )
                if not 200 <= response.status_code < 300:
                    logger.warning("mobile push rejected status=%s", response.status_code)
                    continue
                tickets = response.json().get("data") or []
                for (device_id, _), ticket in zip(batch, tickets):
                    if not isinstance(ticket, dict):
                        continue
                    if ticket.get("status") == "ok":
                        delivered += 1
                    elif (ticket.get("details") or {}).get("error") == "DeviceNotRegistered":
                        unregistered.append(device_id)
        if unregistered:
            async with AuthUnitOfWork(self._database) as uow:
                for device_id in unregistered:
                    await uow.mobile_push_devices.disable(device_id=device_id)
        return delivered

    async def close(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class RunPushNotifier:
    """Maps interactive run stream milestones to push events."""

    def __init__(self, push: MobilePushService, *, database: Database, settings: Any) -> None:
        self._push = push
        self._database = database
        self._settings = settings

    def approval_requested(self, context: TenantContext, approval_id: str | None) -> None:
        self._push.schedule(
            context.tenant_id,
            "awaiting_user",
            session_id=context.session_id,
            run_id=context.run_id,
            approval_id=approval_id,
        )

    def run_finished(self, context: TenantContext, *, failed: bool) -> None:
        if not self._push.available or not context.session_id:
            return
        self._push.spawn(self._finish(context, failed=failed))

    async def _finish(self, context: TenantContext, *, failed: bool) -> None:
        event: str | None = "failed" if failed else None
        if event is None and context.run_id:
            try:
                from multiclaw.workflow.coordinator import WorkflowCoordinator
                from multiclaw.workflow.models import RunStatus

                run = await WorkflowCoordinator(self._database, settings=self._settings).get_run(context)
            except Exception:
                logger.warning("mobile push run status lookup failed")
                return
            if run is None or run.status is RunStatus.COMPLETED:
                event = "completed"
            elif run.status is RunStatus.AWAITING_USER:
                event = "awaiting_user"
            elif run.status is RunStatus.FAILED_TERMINAL:
                event = "failed"
        elif event is None:
            event = "completed"
        if event is None:
            return
        await self._push.notify(context.tenant_id, event, session_id=context.session_id, run_id=context.run_id)
