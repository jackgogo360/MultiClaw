from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import json
import re
from typing import Any
from urllib.parse import parse_qs

import httpx
import websockets

from multiclaw.im.models import CardActionEvent, IMGatewayRecord, InboundMessageEvent
from multiclaw.im.providers.base import (
    CredentialValidationResult,
    HttpClientFactory,
    IMProviderError,
    mask_secret_value,
    resolve_base_url,
    sanitize_im_text,
    validate_outbound_url,
    validate_ws_url,
)
from multiclaw.im.security import IMSecurityError, verify_slack_request

DEFAULT_SLACK_BASE_URL = "https://slack.com/api"
_SLACK_MENTION_RE = re.compile(r"<@[A-Z0-9]+>")
WsConnectCallable = Callable[[str], Any]


def build_slack_approval_blocks(
    *,
    gateway_id: str,
    title: str,
    body: str,
    target_kind: str,
    target_id: str,
    version: int,
) -> list[dict[str, Any]]:
    if target_kind == "plan":
        buttons = [
            ("Approve Plan", "primary", "approve_plan"),
            ("Reject Plan", "danger", "reject_plan"),
        ]
    else:
        buttons = [
            ("Approve Once", "primary", "approve_once"),
            ("Approve Session", None, "approve_session"),
            ("Reject", "danger", "reject"),
        ]

    elements: list[dict[str, Any]] = []
    for idx, (label, style, decision) in enumerate(buttons):
        button: dict[str, Any] = {
            "type": "button",
            "action_id": f"mc_{decision}_{idx}",
            "text": {"type": "plain_text", "text": label},
            "value": json.dumps(
                {
                    "gateway_id": gateway_id,
                    "kind": target_kind,
                    "decision": decision,
                    "target_id": target_id,
                    "version": version,
                },
                separators=(",", ":"),
            ),
        }
        if style:
            button["style"] = style
        elements.append(button)

    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*{sanitize_im_text(title, limit=150)}*\n{sanitize_im_text(body, limit=2500)}",
            },
        },
        {
            "type": "actions",
            "elements": elements,
        },
    ]


def build_slack_proactive_blocks(
    *,
    gateway_id: str,
    title: str,
    body: str,
    alert_id: str,
) -> list[dict[str, Any]]:
    buttons = [
        ("立即让助理深入处理", "primary", "act"),
        ("标记已处理", None, "dismiss"),
        ("静默此类提醒", "danger", "mute"),
    ]
    elements: list[dict[str, Any]] = []
    for idx, (label, style, decision) in enumerate(buttons):
        button: dict[str, Any] = {
            "type": "button",
            "action_id": f"mc_hb_{decision}_{idx}",
            "text": {"type": "plain_text", "text": label},
            "value": json.dumps(
                {
                    "gateway_id": gateway_id,
                    "kind": "heartbeat",
                    "decision": decision,
                    "target_id": alert_id,
                    "version": 1,
                },
                separators=(",", ":"),
            ),
        }
        if style:
            button["style"] = style
        elements.append(button)

    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*{sanitize_im_text(title, limit=150)}*\n{sanitize_im_text(body, limit=2500)}",
            },
        },
        {
            "type": "actions",
            "elements": elements,
        },
    ]


class SlackProvider:
    platform = "slack"

    def __init__(
        self,
        *,
        allow_private_networks: bool = False,
        http_client_factory: HttpClientFactory | None = None,
        ws_connect: WsConnectCallable | None = None,
        backoff_seconds: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0),
    ) -> None:
        self._allow_private_networks = allow_private_networks
        self._http_client_factory = http_client_factory
        self._ws_connect = ws_connect
        self._backoff_seconds = backoff_seconds

    def validate_credentials(
        self,
        credentials: Mapping[str, Any],
        config: Mapping[str, Any],
        *,
        transport_mode: str,
    ) -> None:
        if not str(credentials.get("bot_token") or "").strip():
            raise ValueError("Slack requires bot_token")
        if transport_mode == "long_conn":
            if not str(credentials.get("app_level_token") or "").strip():
                raise ValueError("Slack long_conn mode requires app_level_token")
        elif transport_mode == "webhook":
            if not str(credentials.get("signing_secret") or "").strip():
                raise ValueError("Slack webhook mode requires signing_secret")
        resolve_base_url(
            config,
            default_url=DEFAULT_SLACK_BASE_URL,
            allow_private_networks=self._allow_private_networks,
        )

    def credential_preview(self, credentials: Mapping[str, Any]) -> str:
        bot_token = str(credentials.get("bot_token") or "").strip()
        return mask_secret_value(bot_token, prefix_len=7)

    def _base_url(self, config: Mapping[str, Any]) -> str:
        base = resolve_base_url(
            config,
            default_url=DEFAULT_SLACK_BASE_URL,
            allow_private_networks=self._allow_private_networks,
        )
        if self._http_client_factory is None:
            validate_outbound_url(base, allow_private_networks=self._allow_private_networks)
        return base

    def _client(self) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory()
        return httpx.AsyncClient(timeout=15.0)

    async def _post_api(
        self,
        base: str,
        method: str,
        token: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{base}/{method}"
        try:
            async with self._client() as client:
                response = await client.post(
                    url,
                    json=payload or {},
                    headers={"Authorization": f"Bearer {token}"},
                )
        except Exception as exc:
            raise IMProviderError(f"slack_{method}_network_error") from exc
        if response.status_code >= 400:
            raise IMProviderError(f"slack_{method}_http_{response.status_code}")
        data = response.json()
        if not data.get("ok"):
            raise IMProviderError(f"slack_{method}_{data.get('error', 'failed')}")
        return data

    async def test_connection(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
    ) -> CredentialValidationResult:
        preview = self.credential_preview(credentials)
        try:
            base = self._base_url(gateway.config)
            await self._post_api(base, "auth.test", str(credentials["bot_token"]))
            if gateway.transport_mode == "long_conn" and credentials.get("app_level_token"):
                await self._post_api(
                    base,
                    "apps.connections.open",
                    str(credentials["app_level_token"]),
                )
            return CredentialValidationResult(ok=True, preview=preview, detail="Slack credentials verified")
        except IMProviderError as exc:
            return CredentialValidationResult(
                ok=False,
                preview=preview,
                error_code=exc.error_code,
                detail=exc.error_code,
            )

    async def send_text(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        chat_id: str,
        text: str,
        *,
        reply_to_message_id: str | None = None,
        editable: bool = False,
    ) -> str | None:
        del editable
        base = self._base_url(gateway.config)
        payload: dict[str, Any] = {
            "channel": chat_id,
            "text": sanitize_im_text(text, limit=3900) or "...",
        }
        if reply_to_message_id:
            payload["thread_ts"] = reply_to_message_id
        data = await self._post_api(
            base,
            "chat.postMessage",
            str(credentials["bot_token"]),
            payload,
        )
        ts = data.get("ts")
        return None if not ts else str(ts)

    async def update_message(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        chat_id: str,
        message_id: str,
        text: str,
    ) -> bool:
        base = self._base_url(gateway.config)
        try:
            await self._post_api(
                base,
                "chat.update",
                str(credentials["bot_token"]),
                {
                    "channel": chat_id,
                    "ts": message_id,
                    "text": sanitize_im_text(text, limit=3900) or "...",
                },
            )
            return True
        except IMProviderError:
            return False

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
    ) -> tuple[str | None, bool]:
        del short_code
        base = self._base_url(gateway.config)
        blocks = build_slack_approval_blocks(
            gateway_id=gateway.gateway_id,
            title=title,
            body=body,
            target_kind=target_kind,
            target_id=target_id,
            version=version,
        )
        data = await self._post_api(
            base,
            "chat.postMessage",
            str(credentials["bot_token"]),
            {
                "channel": chat_id,
                "text": sanitize_im_text(f"{title}: {body}", limit=500),
                "blocks": blocks,
            },
        )
        ts = data.get("ts")
        return (None if not ts else str(ts)), True

    async def send_proactive_card(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        chat_id: str,
        *,
        title: str,
        body: str,
        alert_id: str,
    ) -> tuple[str | None, bool]:
        base = self._base_url(gateway.config)
        blocks = build_slack_proactive_blocks(
            gateway_id=gateway.gateway_id,
            title=title,
            body=body,
            alert_id=alert_id,
        )
        data = await self._post_api(
            base,
            "chat.postMessage",
            str(credentials["bot_token"]),
            {
                "channel": chat_id,
                "text": sanitize_im_text(f"{title}: {body}", limit=500),
                "blocks": blocks,
            },
        )
        ts = data.get("ts")
        return (None if not ts else str(ts)), True

    async def resolve_card(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        chat_id: str,
        message_id: str,
        *,
        title: str,
        summary: str,
    ) -> bool:
        base = self._base_url(gateway.config)
        try:
            await self._post_api(
                base,
                "chat.update",
                str(credentials["bot_token"]),
                {
                    "channel": chat_id,
                    "ts": message_id,
                    "text": sanitize_im_text(f"{title} — {summary}", limit=500),
                    "blocks": [
                        {
                            "type": "section",
                            "text": {
                                "type": "mrkdwn",
                                "text": f"*{sanitize_im_text(title, limit=150)}*\n{sanitize_im_text(summary, limit=2500)}",
                            },
                        }
                    ],
                },
            )
            return True
        except IMProviderError:
            return False

    def parse_webhook_events(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        *,
        headers: Mapping[str, str],
        raw_body: bytes,
        now_seconds: int | None = None,
    ) -> tuple[str, Any]:
        lowered = {k.lower(): v for k, v in headers.items()}
        verify_slack_request(
            signing_secret=str(credentials.get("signing_secret") or ""),
            timestamp=lowered.get("x-slack-request-timestamp"),
            signature=lowered.get("x-slack-signature"),
            raw_body=raw_body,
            now_seconds=now_seconds,
        )
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise IMSecurityError("invalid Slack Events JSON payload") from exc
        if not isinstance(payload, dict):
            raise IMSecurityError("Slack payload must be a JSON object")
        return self.parse_events_payload(gateway.gateway_id, payload)

    def parse_webhook_interaction(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        *,
        headers: Mapping[str, str],
        raw_body: bytes,
        now_seconds: int | None = None,
    ) -> tuple[str, Any]:
        lowered = {k.lower(): v for k, v in headers.items()}
        verify_slack_request(
            signing_secret=str(credentials.get("signing_secret") or ""),
            timestamp=lowered.get("x-slack-request-timestamp"),
            signature=lowered.get("x-slack-signature"),
            raw_body=raw_body,
            now_seconds=now_seconds,
        )
        form = parse_qs(raw_body.decode("utf-8"))
        raw_payload = (form.get("payload") or [""])[0]
        if not raw_payload:
            raise IMSecurityError("missing Slack interaction payload")
        try:
            payload = json.loads(raw_payload)
        except Exception as exc:
            raise IMSecurityError("invalid Slack interaction JSON") from exc
        return self.parse_interaction_payload(gateway.gateway_id, payload)

    @staticmethod
    def parse_events_payload(
        gateway_id: str,
        payload: Mapping[str, Any],
    ) -> tuple[str, Any]:
        if payload.get("type") == "url_verification":
            return "challenge", {"challenge": str(payload.get("challenge") or "")}
        if payload.get("type") != "event_callback":
            return "ignored", None
        event = payload.get("event") or {}
        if event.get("bot_id") or event.get("subtype") == "bot_message":
            return "ignored", None
        event_type = str(event.get("type") or "")
        if event_type not in {"message", "app_mention"}:
            return "ignored", None
        if event.get("subtype") not in {None, "thread_broadcast"}:
            return "ignored", None
        user_id = str(event.get("user") or "")
        channel_id = str(event.get("channel") or "")
        if not user_id or not channel_id:
            return "ignored", None
        channel_type = str(event.get("channel_type") or "")
        chat_scope = (
            "group"
            if (event_type == "app_mention" or channel_type in {"channel", "group"})
            else "dm"
        )
        raw_text = str(event.get("text") or "")
        mentioned_bot = event_type == "app_mention" or bool(_SLACK_MENTION_RE.search(raw_text))
        cleaned_text = _SLACK_MENTION_RE.sub("", raw_text).strip()
        event_id = str(payload.get("event_id") or event.get("client_msg_id") or event.get("ts") or "")
        msg_ts = str(event.get("ts") or "") or None
        return (
            "message",
            InboundMessageEvent(
                gateway_id=gateway_id,
                platform="slack",
                external_event_id=event_id,
                external_message_id=msg_ts,
                external_chat_id=channel_id,
                external_user_id=user_id,
                chat_scope=chat_scope,
                mentioned_bot=mentioned_bot,
                text=cleaned_text,
            ),
        )

    @staticmethod
    def parse_interaction_payload(
        gateway_id: str,
        payload: Mapping[str, Any],
    ) -> tuple[str, Any]:
        if payload.get("type") != "block_actions":
            return "ignored", None
        actions = payload.get("actions") or []
        if not actions or not isinstance(actions, list):
            return "ignored", None
        first = actions[0] or {}
        raw_val = first.get("value")
        try:
            value = json.loads(raw_val) if isinstance(raw_val, str) else dict(raw_val or {})
        except Exception:
            value = {}
        user_id = str((payload.get("user") or {}).get("id") or "")
        channel_id = str((payload.get("channel") or {}).get("id") or "")
        container = payload.get("container") or {}
        message = payload.get("message") or {}
        message_ts = str(container.get("message_ts") or message.get("ts") or "") or None
        trigger_id = str(payload.get("trigger_id") or message_ts or "")
        event_id = (
            f"slack_act:{trigger_id}:{value.get('target_id', '')}:{value.get('decision', '')}"
        )
        return (
            "card_action",
            CardActionEvent(
                gateway_id=gateway_id,
                platform="slack",
                external_event_id=event_id,
                external_user_id=user_id,
                external_chat_id=channel_id,
                external_message_id=message_ts,
                action_kind=str(value.get("kind") or "approval"),
                decision=str(value.get("decision") or ""),
                target_id=str(value.get("target_id") or ""),
                version=int(value.get("version") or 1),
                response_url=None if not payload.get("response_url") else str(payload["response_url"]),
            ),
        )

    async def run_long_connection(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        *,
        on_message: Callable[[InboundMessageEvent], Awaitable[None]],
        on_card_action: Callable[[CardActionEvent], Awaitable[dict[str, Any] | None]],
        on_status: Callable[[str, str | None], Awaitable[None]],
        stop_event: asyncio.Event,
    ) -> None:
        attempt = 0
        while not stop_event.is_set():
            try:
                await on_status("connecting", None)
                base = self._base_url(gateway.config)
                open_resp = await self._post_api(
                    base,
                    "apps.connections.open",
                    str(credentials["app_level_token"]),
                )
                ws_url = str(open_resp.get("url") or "").strip()
                if not ws_url:
                    raise IMProviderError("slack_socket_missing_url")
                if self._ws_connect is None and self._http_client_factory is None:
                    validate_ws_url(ws_url, allow_private_networks=self._allow_private_networks)
                connector = self._ws_connect or websockets.connect
                async with connector(ws_url) as ws:
                    attempt = 0
                    await on_status("connected", None)
                    await self._pump_socket_mode(
                        ws=ws,
                        gateway_id=gateway.gateway_id,
                        on_message=on_message,
                        on_card_action=on_card_action,
                        stop_event=stop_event,
                    )
            except asyncio.CancelledError:
                await on_status("disconnected", None)
                raise
            except IMProviderError as exc:
                await on_status("error", exc.error_code)
            except Exception:
                await on_status("error", "slack_ws_disconnected")

            if stop_event.is_set():
                break
            delay = self._backoff_seconds[min(attempt, len(self._backoff_seconds) - 1)]
            attempt += 1
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except TimeoutError:
                continue
        await on_status("disconnected", None)

    async def _pump_socket_mode(
        self,
        *,
        ws: Any,
        gateway_id: str,
        on_message: Callable[[InboundMessageEvent], Awaitable[None]],
        on_card_action: Callable[[CardActionEvent], Awaitable[dict[str, Any] | None]],
        stop_event: asyncio.Event,
    ) -> None:
        while not stop_event.is_set():
            recv_task = asyncio.create_task(ws.recv())
            stop_task = asyncio.create_task(stop_event.wait())
            done, pending = await asyncio.wait(
                {recv_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            if stop_task in done:
                break
            raw = recv_task.result()
            text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            envelope = json.loads(text)
            envelope_id = envelope.get("envelope_id")
            if envelope_id:
                await ws.send(json.dumps({"envelope_id": envelope_id}))
            frame_type = str(envelope.get("type") or "")
            if frame_type == "disconnect":
                break
            if frame_type == "hello":
                continue
            payload = envelope.get("payload") or {}
            if frame_type == "events_api":
                kind, parsed = self.parse_events_payload(gateway_id, payload)
                if kind == "message" and isinstance(parsed, InboundMessageEvent):
                    await on_message(parsed)
            elif frame_type == "interactive":
                kind, parsed = self.parse_interaction_payload(gateway_id, payload)
                if kind == "card_action" and isinstance(parsed, CardActionEvent):
                    await on_card_action(parsed)
