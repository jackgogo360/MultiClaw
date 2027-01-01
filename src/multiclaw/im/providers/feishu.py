from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Mapping
import hmac
import json
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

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
from multiclaw.im.security import (
    FeishuWsFrame,
    IMSecurityError,
    decrypt_feishu_payload,
    verify_feishu_signature,
)

DEFAULT_FEISHU_BASE_URL = "https://open.feishu.cn"
WsConnectCallable = Callable[[str], Any]


def build_feishu_markdown_card(
    *,
    content: str,
    title: str | None = None,
    template: str = "blue",
) -> dict[str, Any]:
    card: dict[str, Any] = {
        "schema": "2.0",
        "body": {
            "elements": [
                {
                    "tag": "markdown",
                    "content": sanitize_im_text(content, limit=4000) or "...",
                }
            ]
        },
    }
    if title:
        card["header"] = {
            "template": template,
            "title": {"tag": "plain_text", "content": sanitize_im_text(title, limit=120)},
        }
    return card


def build_feishu_approval_card(
    *,
    gateway_id: str,
    title: str,
    body: str,
    target_kind: str,
    target_id: str,
    version: int,
) -> dict[str, Any]:
    if target_kind == "plan":
        buttons = [
            ("Approve Plan", "primary", "approve_plan"),
            ("Reject Plan", "danger", "reject_plan"),
        ]
        template = "blue"
    else:
        buttons = [
            ("Approve Once", "primary", "approve_once"),
            ("Approve Session", "default", "approve_session"),
            ("Reject", "danger", "reject"),
        ]
        template = "orange"

    action_elements = [
        {
            "tag": "button",
            "text": {"tag": "plain_text", "content": label},
            "type": btn_type,
            "value": {
                "gateway_id": gateway_id,
                "kind": target_kind,
                "decision": decision,
                "target_id": target_id,
                "version": version,
            },
        }
        for label, btn_type, decision in buttons
    ]
    return {
        "schema": "2.0",
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": sanitize_im_text(title, limit=120)},
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": sanitize_im_text(body, limit=2500)},
                {
                    "tag": "column_set",
                    "flex_mode": "none",
                    "horizontal_spacing": "small",
                    "columns": [
                        {
                            "tag": "column",
                            "width": "auto",
                            "elements": [btn],
                        }
                        for btn in action_elements
                    ],
                },
            ]
        },
    }


def build_feishu_proactive_card(
    *,
    gateway_id: str,
    title: str,
    body: str,
    alert_id: str,
) -> dict[str, Any]:
    buttons = [
        ("立即让助理深入处理", "primary", "act"),
        ("标记已处理", "default", "dismiss"),
        ("静默此类提醒", "danger", "mute"),
    ]
    action_elements = [
        {
            "tag": "button",
            "text": {"tag": "plain_text", "content": label},
            "type": btn_type,
            "value": {
                "gateway_id": gateway_id,
                "kind": "heartbeat",
                "decision": decision,
                "target_id": alert_id,
                "version": 1,
            },
        }
        for label, btn_type, decision in buttons
    ]
    return {
        "schema": "2.0",
        "header": {
            "template": "indigo",
            "title": {"tag": "plain_text", "content": sanitize_im_text(title, limit=120)},
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": sanitize_im_text(body, limit=2500)},
                {
                    "tag": "column_set",
                    "flex_mode": "none",
                    "horizontal_spacing": "small",
                    "columns": [
                        {
                            "tag": "column",
                            "width": "auto",
                            "elements": [btn],
                        }
                        for btn in action_elements
                    ],
                },
            ]
        },
    }


def _strip_feishu_mentions(text: str, mentions: list[Any]) -> str:
    cleaned = text
    for mention in mentions:
        if isinstance(mention, Mapping):
            key = str(mention.get("key") or "").strip()
            if key:
                cleaned = cleaned.replace(key, "")
    return " ".join(cleaned.split()).strip()


class FeishuProvider:
    platform = "feishu"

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
        self._token_cache: dict[str, tuple[str, float]] = {}

    def invalidate_cache(self, gateway_id: str) -> None:
        self._token_cache.pop(gateway_id, None)

    def validate_credentials(
        self,
        credentials: Mapping[str, Any],
        config: Mapping[str, Any],
        *,
        transport_mode: str,
    ) -> None:
        if not str(credentials.get("app_id") or "").strip():
            raise ValueError("Feishu requires app_id")
        if not str(credentials.get("app_secret") or "").strip():
            raise ValueError("Feishu requires app_secret")
        if transport_mode == "webhook":
            has_encrypt = bool(str(credentials.get("encrypt_key") or "").strip())
            has_vtoken = bool(str(credentials.get("verification_token") or "").strip())
            if not (has_encrypt or has_vtoken):
                raise ValueError(
                    "Feishu webhook mode requires encrypt_key or verification_token"
                )
        resolve_base_url(
            config,
            default_url=DEFAULT_FEISHU_BASE_URL,
            allow_private_networks=self._allow_private_networks,
        )

    def credential_preview(self, credentials: Mapping[str, Any]) -> str:
        app_id = str(credentials.get("app_id") or "").strip()
        return mask_secret_value(app_id, prefix_len=6)

    def _base_url(self, config: Mapping[str, Any]) -> str:
        base = resolve_base_url(
            config,
            default_url=DEFAULT_FEISHU_BASE_URL,
            allow_private_networks=self._allow_private_networks,
        )
        if self._http_client_factory is None:
            validate_outbound_url(base, allow_private_networks=self._allow_private_networks)
        return base

    def _client(self) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory()
        return httpx.AsyncClient(timeout=15.0)

    async def _get_tenant_access_token(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
    ) -> str:
        cached = self._token_cache.get(gateway.gateway_id)
        now = time.monotonic()
        if cached is not None and cached[1] - 120.0 > now:
            return cached[0]

        base = self._base_url(gateway.config)
        url = f"{base}/open-apis/auth/v3/tenant_access_token/internal"
        payload = {
            "app_id": str(credentials["app_id"]),
            "app_secret": str(credentials["app_secret"]),
        }
        try:
            async with self._client() as client:
                response = await client.post(url, json=payload)
        except Exception as exc:
            raise IMProviderError("feishu_token_network_error") from exc
        if response.status_code >= 400:
            raise IMProviderError(f"feishu_token_http_{response.status_code}")
        data = response.json()
        if int(data.get("code", -1)) != 0 or not data.get("tenant_access_token"):
            raise IMProviderError(f"feishu_token_err_{data.get('code', 'unknown')}")
        token = str(data["tenant_access_token"])
        expire_s = max(300, int(data.get("expire", 7200)))
        self._token_cache[gateway.gateway_id] = (token, now + expire_s)
        return token

    async def _fetch_ws_endpoint(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
    ) -> tuple[str, int]:
        base = self._base_url(gateway.config)
        url = f"{base}/callback/ws/endpoint"
        payload = {
            "AppID": str(credentials["app_id"]),
            "AppSecret": str(credentials["app_secret"]),
        }
        try:
            async with self._client() as client:
                response = await client.post(
                    url,
                    json=payload,
                    headers={"locale": "zh"},
                )
        except Exception as exc:
            raise IMProviderError("feishu_ws_endpoint_network_error") from exc
        if response.status_code >= 400:
            raise IMProviderError(f"feishu_ws_endpoint_http_{response.status_code}")
        data = response.json()
        if int(data.get("code", -1)) != 0:
            raise IMProviderError(f"feishu_ws_endpoint_err_{data.get('code', 'unknown')}")
        body = data.get("data") or {}
        ws_url = str(body.get("URL") or "").strip()
        if not ws_url:
            raise IMProviderError("feishu_ws_missing_url")
        if self._ws_connect is None and self._http_client_factory is None:
            validate_ws_url(ws_url, allow_private_networks=self._allow_private_networks)
        client_config = body.get("ClientConfig") or {}
        ping_interval = max(15, int(client_config.get("PingInterval", 120)))
        return ws_url, ping_interval

    async def test_connection(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
    ) -> CredentialValidationResult:
        preview = self.credential_preview(credentials)
        try:
            await self._get_tenant_access_token(gateway, credentials)
            if gateway.transport_mode == "long_conn":
                await self._fetch_ws_endpoint(gateway, credentials)
            return CredentialValidationResult(ok=True, preview=preview, detail="Feishu credentials verified")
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
        token = await self._get_tenant_access_token(gateway, credentials)
        base = self._base_url(gateway.config)
        sanitized = sanitize_im_text(text, limit=4000)
        if editable:
            msg_type = "interactive"
            content = json.dumps(
                build_feishu_markdown_card(content=sanitized),
                ensure_ascii=False,
            )
        else:
            msg_type = "text"
            content = json.dumps({"text": sanitized}, ensure_ascii=False)

        url = f"{base}/open-apis/im/v1/messages?receive_id_type=chat_id"
        body = {
            "receive_id": chat_id,
            "msg_type": msg_type,
            "content": content,
        }
        try:
            async with self._client() as client:
                response = await client.post(
                    url,
                    json=body,
                    headers={"Authorization": f"Bearer {token}"},
                )
        except Exception as exc:
            raise IMProviderError("feishu_send_network_error") from exc
        if response.status_code >= 400:
            raise IMProviderError(f"feishu_send_http_{response.status_code}")
        data = response.json()
        if int(data.get("code", -1)) != 0:
            raise IMProviderError(f"feishu_send_err_{data.get('code', 'unknown')}")
        msg_id = (data.get("data") or {}).get("message_id")
        return None if not msg_id else str(msg_id)

    async def update_message(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        chat_id: str,
        message_id: str,
        text: str,
    ) -> bool:
        del chat_id
        token = await self._get_tenant_access_token(gateway, credentials)
        base = self._base_url(gateway.config)
        url = f"{base}/open-apis/im/v1/messages/{message_id}"
        card = build_feishu_markdown_card(content=text)
        try:
            async with self._client() as client:
                response = await client.patch(
                    url,
                    json={"content": json.dumps(card, ensure_ascii=False)},
                    headers={"Authorization": f"Bearer {token}"},
                )
        except Exception:
            return False
        if response.status_code >= 400:
            return False
        data = response.json()
        return int(data.get("code", -1)) == 0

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
        token = await self._get_tenant_access_token(gateway, credentials)
        base = self._base_url(gateway.config)
        card = build_feishu_approval_card(
            gateway_id=gateway.gateway_id,
            title=title,
            body=body,
            target_kind=target_kind,
            target_id=target_id,
            version=version,
        )
        url = f"{base}/open-apis/im/v1/messages?receive_id_type=chat_id"
        try:
            async with self._client() as client:
                response = await client.post(
                    url,
                    json={
                        "receive_id": chat_id,
                        "msg_type": "interactive",
                        "content": json.dumps(card, ensure_ascii=False),
                    },
                    headers={"Authorization": f"Bearer {token}"},
                )
        except Exception as exc:
            raise IMProviderError("feishu_card_network_error") from exc
        if response.status_code >= 400:
            raise IMProviderError(f"feishu_card_http_{response.status_code}")
        data = response.json()
        if int(data.get("code", -1)) != 0:
            raise IMProviderError(f"feishu_card_err_{data.get('code', 'unknown')}")
        msg_id = (data.get("data") or {}).get("message_id")
        return (None if not msg_id else str(msg_id)), True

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
        token = await self._get_tenant_access_token(gateway, credentials)
        base = self._base_url(gateway.config)
        card = build_feishu_proactive_card(
            gateway_id=gateway.gateway_id,
            title=title,
            body=body,
            alert_id=alert_id,
        )
        url = f"{base}/open-apis/im/v1/messages?receive_id_type=chat_id"
        try:
            async with self._client() as client:
                response = await client.post(
                    url,
                    json={
                        "receive_id": chat_id,
                        "msg_type": "interactive",
                        "content": json.dumps(card, ensure_ascii=False),
                    },
                    headers={"Authorization": f"Bearer {token}"},
                )
        except Exception as exc:
            raise IMProviderError("feishu_card_network_error") from exc
        if response.status_code >= 400:
            raise IMProviderError(f"feishu_card_http_{response.status_code}")
        data = response.json()
        if int(data.get("code", -1)) != 0:
            raise IMProviderError(f"feishu_card_err_{data.get('code', 'unknown')}")
        msg_id = (data.get("data") or {}).get("message_id")
        return (None if not msg_id else str(msg_id)), True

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
        del chat_id
        token = await self._get_tenant_access_token(gateway, credentials)
        base = self._base_url(gateway.config)
        card = build_feishu_markdown_card(content=summary, title=title, template="grey")
        url = f"{base}/open-apis/im/v1/messages/{message_id}"
        try:
            async with self._client() as client:
                response = await client.patch(
                    url,
                    json={"content": json.dumps(card, ensure_ascii=False)},
                    headers={"Authorization": f"Bearer {token}"},
                )
        except Exception:
            return False
        if response.status_code >= 400:
            return False
        data = response.json()
        return int(data.get("code", -1)) == 0

    def parse_webhook_request(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        *,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> tuple[str, Any]:
        lowered = {k.lower(): v for k, v in headers.items()}
        encrypt_key = str(credentials.get("encrypt_key") or "").strip()
        verify_token = str(credentials.get("verification_token") or "").strip()
        if encrypt_key:
            verify_feishu_signature(
                encrypt_key=encrypt_key,
                timestamp=lowered.get("x-lark-request-timestamp"),
                nonce=lowered.get("x-lark-request-nonce"),
                signature=lowered.get("x-lark-signature"),
                raw_body=raw_body,
            )
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise IMSecurityError("invalid Feishu JSON payload") from exc
        if not isinstance(payload, dict):
            raise IMSecurityError("Feishu payload must be a JSON object")
        if "encrypt" in payload:
            if not encrypt_key:
                raise IMSecurityError("received encrypted Feishu payload without encrypt_key")
            payload = decrypt_feishu_payload(encrypt_key, str(payload["encrypt"]))

        if verify_token:
            candidate_token = str(
                payload.get("token")
                or (payload.get("header") or {}).get("token")
                or ""
            )
            if not hmac.compare_digest(verify_token, candidate_token):
                raise IMSecurityError("invalid Feishu verification token")

        return self.parse_event_payload(gateway.gateway_id, payload)

    @staticmethod
    def parse_event_payload(
        gateway_id: str,
        payload: Mapping[str, Any],
    ) -> tuple[str, Any]:
        if payload.get("type") == "url_verification":
            return "challenge", {"challenge": str(payload.get("challenge") or "")}

        header = payload.get("header") or {}
        event_type = str(header.get("event_type") or "")
        event = payload.get("event") or {}

        if event_type == "card.action.trigger" or (
            "action" in payload and "open_id" in payload
        ):
            action = event.get("action") if event_type else payload.get("action")
            operator = event.get("operator") if event_type else payload
            ctx = event.get("context") if event_type else payload
            value = (action or {}).get("value") or {}
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    value = {}
            user_id = str((operator or {}).get("open_id") or "")
            chat_id = str((ctx or {}).get("open_chat_id") or payload.get("open_chat_id") or "")
            message_id = str(
                (ctx or {}).get("open_message_id") or payload.get("open_message_id") or ""
            ) or None
            event_id = str(
                header.get("event_id")
                or f"card:{message_id or 'none'}:{value.get('target_id', '')}:{value.get('decision', '')}"
            )
            return (
                "card_action",
                CardActionEvent(
                    gateway_id=gateway_id,
                    platform="feishu",
                    external_event_id=event_id,
                    external_user_id=user_id,
                    external_chat_id=chat_id,
                    external_message_id=message_id,
                    action_kind=str(value.get("kind") or "approval"),
                    decision=str(value.get("decision") or ""),
                    target_id=str(value.get("target_id") or ""),
                    version=int(value.get("version") or 1),
                ),
            )

        if event_type == "im.message.receive_v1":
            sender = event.get("sender") or {}
            sender_type = str(sender.get("sender_type") or "")
            if sender_type == "app":
                return "ignored", None
            sender_ids = sender.get("sender_id") or {}
            user_id = str(sender_ids.get("open_id") or sender_ids.get("user_id") or "")
            msg = event.get("message") or {}
            chat_id = str(msg.get("chat_id") or "")
            chat_type = str(msg.get("chat_type") or "p2p")
            chat_scope = "dm" if chat_type == "p2p" else "group"
            message_id = str(msg.get("message_id") or "") or None
            msg_type = str(msg.get("message_type") or "text")
            raw_content = str(msg.get("content") or "{}")
            text = ""
            if msg_type == "text":
                try:
                    parsed_content = json.loads(raw_content)
                    text = str(parsed_content.get("text") or "")
                except ValueError:
                    text = raw_content
            mentions = msg.get("mentions")
            mention_list = mentions if isinstance(mentions, list) else []
            mentioned_bot = bool(mention_list)
            if mention_list:
                text = _strip_feishu_mentions(text, mention_list)
            create_time = header.get("create_time")
            raw_ts = int(create_time) if str(create_time or "").isdigit() else None
            return (
                "message",
                InboundMessageEvent(
                    gateway_id=gateway_id,
                    platform="feishu",
                    external_event_id=str(header.get("event_id") or message_id or ""),
                    external_message_id=message_id,
                    external_chat_id=chat_id,
                    external_user_id=user_id,
                    chat_scope=chat_scope,
                    mentioned_bot=mentioned_bot,
                    text=text.strip(),
                    raw_timestamp_ms=raw_ts,
                ),
            )

        return "ignored", None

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
                ws_url, ping_interval = await self._fetch_ws_endpoint(gateway, credentials)
                qs = parse_qs(urlsplit(ws_url).query)
                service_id = int((qs.get("service_id") or ["0"])[0])
                connector = self._ws_connect or websockets.connect
                async with connector(ws_url) as ws:
                    attempt = 0
                    await on_status("connected", None)
                    await self._pump_ws_frames(
                        ws=ws,
                        gateway_id=gateway.gateway_id,
                        service_id=service_id,
                        ping_interval=ping_interval,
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
                await on_status("error", "feishu_ws_disconnected")

            if stop_event.is_set():
                break
            delay = self._backoff_seconds[min(attempt, len(self._backoff_seconds) - 1)]
            attempt += 1
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except TimeoutError:
                continue
        await on_status("disconnected", None)

    async def _pump_ws_frames(
        self,
        *,
        ws: Any,
        gateway_id: str,
        service_id: int,
        ping_interval: int,
        on_message: Callable[[InboundMessageEvent], Awaitable[None]],
        on_card_action: Callable[[CardActionEvent], Awaitable[dict[str, Any] | None]],
        stop_event: asyncio.Event,
    ) -> None:
        fragments: dict[str, dict[int, bytes]] = {}
        seq_counter = 0

        async def _ping_loop() -> None:
            nonlocal seq_counter
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=float(ping_interval))
                    break
                except TimeoutError:
                    seq_counter += 1
                    ping_frame = FeishuWsFrame(
                        seq_id=seq_counter,
                        log_id=0,
                        service=service_id,
                        method=0,
                        headers={"type": "ping"},
                    )
                    await ws.send(ping_frame.to_bytes())

        ping_task = asyncio.create_task(_ping_loop())
        try:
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
                raw_data = recv_task.result()
                if isinstance(raw_data, str):
                    raw_data = raw_data.encode("utf-8")
                frame = FeishuWsFrame.from_bytes(raw_data)
                if frame.method == 0:
                    continue

                payload_bytes = frame.payload
                sum_parts = int(frame.headers.get("sum") or "1")
                if sum_parts > 1:
                    msg_id = frame.headers.get("message_id") or str(frame.seq_id)
                    part_seq = int(frame.headers.get("seq") or "0")
                    bucket = fragments.setdefault(msg_id, {})
                    bucket[part_seq] = payload_bytes
                    if len(bucket) < sum_parts:
                        continue
                    payload_bytes = b"".join(bucket[i] for i in range(sum_parts))
                    fragments.pop(msg_id, None)

                ack_code = 200
                ack_data_b64: str | None = None
                try:
                    decoded = json.loads(payload_bytes.decode("utf-8"))
                    kind, parsed = self.parse_event_payload(gateway_id, decoded)
                    if kind == "message" and isinstance(parsed, InboundMessageEvent):
                        await on_message(parsed)
                    elif kind == "card_action" and isinstance(parsed, CardActionEvent):
                        card_resp = await on_card_action(parsed)
                        if card_resp is not None:
                            ack_data_b64 = base64.b64encode(
                                json.dumps(card_resp, ensure_ascii=False).encode("utf-8")
                            ).decode("ascii")
                except Exception:
                    ack_code = 500

                ack_body: dict[str, Any] = {"code": ack_code}
                if ack_data_b64 is not None:
                    ack_body["data"] = ack_data_b64
                ack_frame = FeishuWsFrame(
                    seq_id=frame.seq_id,
                    log_id=frame.log_id,
                    service=frame.service,
                    method=frame.method,
                    headers=dict(frame.headers),
                    payload_encoding=frame.payload_encoding,
                    payload_type=frame.payload_type,
                    payload=json.dumps(ack_body, separators=(",", ":")).encode("utf-8"),
                    log_id_new=frame.log_id_new,
                )
                await ws.send(ack_frame.to_bytes())
        finally:
            ping_task.cancel()
            await asyncio.gather(ping_task, return_exceptions=True)
