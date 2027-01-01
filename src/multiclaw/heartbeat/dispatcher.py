"""Multi-surface dispatcher for Proactive Heartbeat alerts (Mobile Push, IM cards, NotificationChannels)."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
from typing import Any

from multiclaw.automations.channels import NotificationDispatcher
from multiclaw.config.settings import Settings
from multiclaw.heartbeat.models import HeartbeatAlertRecord
from multiclaw.im.dispatcher import IMDispatcher
from multiclaw.mobile.push import MobilePushService
from multiclaw.security.redaction import redact
from multiclaw.storage.engine import Database
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy.context import TenantContext

logger = logging.getLogger(__name__)


class ProactiveDispatcher:
    """Delivers persisted Heartbeat alerts without letting external failure crash the heartbeat worker."""

    def __init__(
        self,
        *,
        database: Database,
        settings: Settings,
        mobile_push: MobilePushService | None = None,
        notification_dispatcher: NotificationDispatcher | None = None,
        im_dispatcher: IMDispatcher | None = None,
    ) -> None:
        self._database = database
        self._settings = settings
        self._mobile_push = mobile_push
        self._notification_dispatcher = notification_dispatcher
        self._im_dispatcher = im_dispatcher

    async def dispatch_alerts(
        self,
        context: TenantContext,
        alerts: list[HeartbeatAlertRecord],
    ) -> dict[str, int]:
        counts = {"mobile_push": 0, "im_cards": 0, "channels": 0}
        if not alerts:
            return counts

        for alert in alerts:
            push_event = (
                "proactive_brief" if alert.category == "morning_brief" else "proactive_alert"
            )
            if self._mobile_push is not None and self._mobile_push.available:
                with suppress(Exception):
                    sent = await self._mobile_push.notify(
                        context.tenant_id,
                        push_event,
                        session_id=alert.session_id,
                        alert_id=alert.alert_id,
                    )
                    counts["mobile_push"] += int(sent or 0)

            if self._notification_dispatcher is not None:
                with suppress(Exception):
                    results = await self._notification_dispatcher.dispatch_event(
                        context,
                        event_type=push_event,
                        title=str(redact(alert.title)),
                        summary=str(redact(alert.summary))[:400],
                        metadata={
                            "alert_id": alert.alert_id,
                            "category": alert.category,
                        },
                        # Prevent duplicate mobile push since we already sent alert_id-scoped push above
                        channel_ids=None if self._mobile_push is None else await self._subscribed_channel_ids(context, push_event),
                    )
                    counts["channels"] += sum(1 for item in results if item.get("status") == "delivered")

            if self._im_dispatcher is not None and getattr(getattr(self._settings, "im", None), "enabled", False):
                with suppress(Exception):
                    sent_cards = await self._dispatch_to_im(context, alert)
                    counts["im_cards"] += sent_cards

        return counts

    async def _subscribed_channel_ids(
        self,
        context: TenantContext,
        event_type: str,
    ) -> list[str]:
        async with TenantUnitOfWork(self._database, context, read_only=True) as uow:
            channels = await uow.automations.list_channels()
        return [ch.channel_id for ch in channels if ch.enabled and event_type in ch.events]

    async def _dispatch_to_im(
        self,
        context: TenantContext,
        alert: HeartbeatAlertRecord,
    ) -> int:
        im_disp = self._im_dispatcher
        if im_disp is None:
            return 0
        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
            read_only=True,
        ) as uow:
            gateways = await uow.im.list_gateways()
            bindings = await uow.im.list_bindings()

        enabled_gateways = {gw.gateway_id: gw for gw in gateways if gw.enabled}
        if not enabled_gateways:
            return 0

        body = str(redact(alert.summary))[:1800]
        if alert.suggested_prompt:
            body += f"\n\n建议后续操作：{str(redact(alert.suggested_prompt))[:400]}"

        sent = 0
        seen_targets: set[tuple[str, str]] = set()
        for binding in bindings:
            if binding.status != "active" or binding.chat_scope != "dm":
                continue
            gateway = enabled_gateways.get(binding.gateway_id)
            if gateway is None:
                continue
            target_key = (gateway.gateway_id, binding.external_chat_id)
            if target_key in seen_targets:
                continue
            seen_targets.add(target_key)
            provider = im_disp._providers.get(gateway.platform)
            if provider is None:
                continue
            try:
                credentials = im_disp.decrypt_gateway_credentials(gateway)
            except Exception:
                continue
            try:
                if hasattr(provider, "send_proactive_card"):
                    await provider.send_proactive_card(
                        gateway,
                        credentials,
                        binding.external_chat_id,
                        title=str(redact(alert.title)),
                        body=body,
                        alert_id=alert.alert_id,
                    )
                else:
                    await provider.send_text(
                        gateway,
                        credentials,
                        binding.external_chat_id,
                        f"[{str(redact(alert.title))}]\n{body}",
                    )
                sent += 1
            except Exception as exc:
                logger.warning("heartbeat IM dispatch failed platform=%s error=%s", gateway.platform, type(exc).__name__)
            finally:
                credentials.clear()
        return sent
