from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import json
import time
from typing import Any

import httpx

from multiclaw.im.models import CardActionEvent, IMGatewayRecord, InboundMessageEvent
from multiclaw.im.providers.base import (
    CredentialValidationResult,
    HttpClientFactory,
    IMProviderError,
    mask_secret_value,
    resolve_base_url,
    sanitize_im_text,
    validate_outbound_url,
)
from multiclaw.im.security import (
    _decode_wecom_aes_key,
    decrypt_wecom_ciphertext,
    parse_safe_xml_dict,
    verify_wecom_signature,
)

DEFAULT_WECOM_BASE_URL = "https://qyapi.weixin.qq.com"


def build_wecom_template_card(
    *,
    gateway_id: str,
    task_id: str,
    title: str,
    body: str,
    target_kind: str,
    target_id: str,
    version: int,
) -> dict[str, Any]:
    if target_kind == "plan":
        buttons = [
            ("Approve Plan", 1, "approve_plan"),
            ("Reject Plan", 3, "reject_plan"),
        ]
    else:
        buttons = [
            ("Approve Once", 1, "approve_once"),
            ("Approve Session", 2, "approve_session"),
            ("Reject", 3, "reject"),
        ]

    return {
        "card_type": "button_interaction",
        "source": {"desc": "MultiClaw"},
        "main_title": {
            "title": sanitize_im_text(title, limit=64),
            "desc": sanitize_im_text(body, limit=256),
        },
        "task_id": task_id,
        "button_list": [
            {
                "text": label,
                "style": style,
                "key": json.dumps(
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
            for label, style, decision in buttons
        ],
    }


def build_wecom_proactive_card(
    *,
    gateway_id: str,
    task_id: str,
    title: str,
    body: str,
    alert_id: str,
) -> dict[str, Any]:
    buttons = [
        ("立即让助理深入处理", 1, "act"),
        ("标记已处理", 2, "dismiss"),
        ("静默此类提醒", 3, "mute"),
    ]
    return {
        "card_type": "button_interaction",
        "source": {"desc": "MultiClaw"},
        "main_title": {
            "title": sanitize_im_text(title, limit=64),
            "desc": sanitize_im_text(body, limit=256),
        },
        "task_id": task_id,
        "button_list": [
            {
                "text": label,
                "style": style,
                "key": json.dumps(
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
            for label, style, decision in buttons
        ],
    }


class WeComProvider:
    platform = "wecom"

    def __init__(
        self,
        *,
        allow_private_networks: bool = False,
        http_client_factory: HttpClientFactory | None = None,
    ) -> None:
        self._allow_private_networks = allow_private_networks
        self._http_client_factory = http_client_factory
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
        if transport_mode != "webhook":
            raise ValueError("WeCom only supports webhook transport_mode")
        for key in ("corp_id", "agent_id", "secret", "token", "encoding_aes_key"):
            if not str(credentials.get(key) or "").strip():
                raise ValueError(f"WeCom requires {key}")
        _decode_wecom_aes_key(str(credentials["encoding_aes_key"]))
        resolve_base_url(
            config,
            default_url=DEFAULT_WECOM_BASE_URL,
            allow_private_networks=self._allow_private_networks,
        )

    def credential_preview(self, credentials: Mapping[str, Any]) -> str:
        corp_id = str(credentials.get("corp_id") or "").strip()
        agent_id = str(credentials.get("agent_id") or "").strip()
        return f"{mask_secret_value(corp_id, prefix_len=6)}/{agent_id or '?'}"

    def _base_url(self, config: Mapping[str, Any]) -> str:
        base = resolve_base_url(
            config,
            default_url=DEFAULT_WECOM_BASE_URL,
            allow_private_networks=self._allow_private_networks,
        )
        if self._http_client_factory is None:
            validate_outbound_url(base, allow_private_networks=self._allow_private_networks)
        return base

    def _client(self) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory()
        return httpx.AsyncClient(timeout=15.0)

    async def _get_access_token(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
    ) -> str:
        cached = self._token_cache.get(gateway.gateway_id)
        now = time.monotonic()
        if cached is not None and cached[1] - 120.0 > now:
            return cached[0]

        base = self._base_url(gateway.config)
        url = f"{base}/cgi-bin/gettoken"
        params = {
            "corpid": str(credentials["corp_id"]),
            "corpsecret": str(credentials["secret"]),
        }
        try:
            async with self._client() as client:
                response = await client.get(url, params=params)
        except Exception as exc:
            raise IMProviderError("wecom_token_network_error") from exc
        if response.status_code >= 400:
            raise IMProviderError(f"wecom_token_http_{response.status_code}")
        data = response.json()
        if int(data.get("errcode", -1)) != 0 or not data.get("access_token"):
            raise IMProviderError(f"wecom_token_err_{data.get('errcode', 'unknown')}")
        token = str(data["access_token"])
        expire_s = max(300, int(data.get("expires_in", 7200)))
        self._token_cache[gateway.gateway_id] = (token, now + expire_s)
        return token

    async def test_connection(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
    ) -> CredentialValidationResult:
        preview = self.credential_preview(credentials)
        try:
            token = await self._get_access_token(gateway, credentials)
            base = self._base_url(gateway.config)
            async with self._client() as client:
                response = await client.get(
                    f"{base}/cgi-bin/agent/get",
                    params={
                        "access_token": token,
                        "agentid": str(credentials["agent_id"]),
                    },
                )
            if response.status_code >= 400:
                raise IMProviderError(f"wecom_agent_http_{response.status_code}")
            data = response.json()
            if int(data.get("errcode", -1)) != 0:
                raise IMProviderError(f"wecom_agent_err_{data.get('errcode', 'unknown')}")
            return CredentialValidationResult(ok=True, preview=preview, detail="WeCom credentials verified")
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
        del reply_to_message_id, editable
        token = await self._get_access_token(gateway, credentials)
        base = self._base_url(gateway.config)
        agent_raw = str(credentials["agent_id"]).strip()
        agent_id: int | str = int(agent_raw) if agent_raw.isdigit() else agent_raw
        payload = {
            "touser": chat_id,
            "msgtype": "text",
            "agentid": agent_id,
            "text": {"content": sanitize_im_text(text, limit=2000) or "..."},
        }
        try:
            async with self._client() as client:
                response = await client.post(
                    f"{base}/cgi-bin/message/send",
                    params={"access_token": token},
                    json=payload,
                )
        except Exception as exc:
            raise IMProviderError("wecom_send_network_error") from exc
        if response.status_code >= 400:
            raise IMProviderError(f"wecom_send_http_{response.status_code}")
        data = response.json()
        if int(data.get("errcode", -1)) != 0:
            raise IMProviderError(f"wecom_send_err_{data.get('errcode', 'unknown')}")
        msg_id = data.get("msgid")
        return None if not msg_id else str(msg_id)

    async def update_message(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        chat_id: str,
        message_id: str,
        text: str,
    ) -> bool:
        del gateway, credentials, chat_id, message_id, text
        # WeCom application text messages do not support arbitrary editing.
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
        use_template_card = bool(gateway.config.get("enable_template_card", True))
        if use_template_card:
            token = await self._get_access_token(gateway, credentials)
            base = self._base_url(gateway.config)
            agent_raw = str(credentials["agent_id"]).strip()
            agent_id: int | str = int(agent_raw) if agent_raw.isdigit() else agent_raw
            task_id = f"mc:{target_kind}:{target_id}:{version}"
            card = build_wecom_template_card(
                gateway_id=gateway.gateway_id,
                task_id=task_id,
                title=title,
                body=body,
                target_kind=target_kind,
                target_id=target_id,
                version=version,
            )
            payload = {
                "touser": chat_id,
                "msgtype": "template_card",
                "agentid": agent_id,
                "template_card": card,
            }
            try:
                async with self._client() as client:
                    response = await client.post(
                        f"{base}/cgi-bin/message/send",
                        params={"access_token": token},
                        json=payload,
                    )
                if response.status_code < 400:
                    data = response.json()
                    if int(data.get("errcode", -1)) == 0:
                        msg_id = data.get("msgid") or task_id
                        return str(msg_id), True
            except Exception:
                pass

        # Automatic fallback to one-time short-code text commands when template cards are unavailable.
        code_hint = (
            f"\nReply `/ok {short_code}` to approve or `/no {short_code}` to reject."
            if short_code
            else ""
        )
        msg_id = await self.send_text(
            gateway,
            credentials,
            chat_id,
            f"[{title}]\n{body}{code_hint}",
        )
        return msg_id, False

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
        use_template_card = bool(gateway.config.get("enable_template_card", True))
        if use_template_card:
            token = await self._get_access_token(gateway, credentials)
            base = self._base_url(gateway.config)
            agent_raw = str(credentials["agent_id"]).strip()
            agent_id: int | str = int(agent_raw) if agent_raw.isdigit() else agent_raw
            task_id = f"mc:heartbeat:{alert_id}:1"
            card = build_wecom_proactive_card(
                gateway_id=gateway.gateway_id,
                task_id=task_id,
                title=title,
                body=body,
                alert_id=alert_id,
            )
            payload = {
                "touser": chat_id,
                "msgtype": "template_card",
                "agentid": agent_id,
                "template_card": card,
            }
            try:
                async with self._client() as client:
                    response = await client.post(
                        f"{base}/cgi-bin/message/send",
                        params={"access_token": token},
                        json=payload,
                    )
                if response.status_code < 400:
                    data = response.json()
                    if int(data.get("errcode", -1)) == 0:
                        msg_id = data.get("msgid") or task_id
                        return str(msg_id), True
            except Exception:
                pass
        msg_id = await self.send_text(
            gateway,
            credentials,
            chat_id,
            f"[{title}]\n{body}",
        )
        return msg_id, False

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
        del gateway, credentials, chat_id, message_id, title, summary
        return False

    def verify_url_challenge(
        self,
        credentials: Mapping[str, Any],
        *,
        msg_signature: str | None,
        timestamp: str | None,
        nonce: str | None,
        echostr: str | None,
    ) -> str:
        token = str(credentials.get("token") or "")
        aes_key = str(credentials.get("encoding_aes_key") or "")
        corp_id = str(credentials.get("corp_id") or "")
        verify_wecom_signature(
            token=token,
            timestamp=timestamp,
            nonce=nonce,
            msg_encrypt=echostr,
            msg_signature=msg_signature,
        )
        assert echostr is not None
        return decrypt_wecom_ciphertext(
            encoding_aes_key=aes_key,
            msg_encrypt=echostr,
            expected_receive_id=corp_id,
        )

    def parse_webhook_post(
        self,
        gateway: IMGatewayRecord,
        credentials: Mapping[str, Any],
        *,
        msg_signature: str | None,
        timestamp: str | None,
        nonce: str | None,
        raw_body: bytes,
    ) -> tuple[str, Any]:
        outer = parse_safe_xml_dict(raw_body)
        encrypted = outer.get("Encrypt")
        token = str(credentials.get("token") or "")
        aes_key = str(credentials.get("encoding_aes_key") or "")
        corp_id = str(credentials.get("corp_id") or "")
        verify_wecom_signature(
            token=token,
            timestamp=timestamp,
            nonce=nonce,
            msg_encrypt=encrypted,
            msg_signature=msg_signature,
        )
        assert encrypted is not None
        inner_xml = decrypt_wecom_ciphertext(
            encoding_aes_key=aes_key,
            msg_encrypt=encrypted,
            expected_receive_id=corp_id,
        )
        msg = parse_safe_xml_dict(inner_xml)
        msg_type = msg.get("MsgType", "")
        from_user = msg.get("FromUserName", "")
        chat_id = msg.get("ChatId") or from_user
        chat_scope = "group" if msg.get("ChatId") else "dm"
        create_time = msg.get("CreateTime")
        raw_ts = int(create_time) * 1000 if str(create_time or "").isdigit() else None

        if msg_type == "text":
            msg_id = msg.get("MsgId") or f"{from_user}:{create_time or '0'}"
            return (
                "message",
                InboundMessageEvent(
                    gateway_id=gateway.gateway_id,
                    platform="wecom",
                    external_event_id=msg_id,
                    external_message_id=msg.get("MsgId"),
                    external_chat_id=chat_id,
                    external_user_id=from_user,
                    chat_scope=chat_scope,
                    mentioned_bot=True,
                    text=msg.get("Content", "").strip(),
                    raw_timestamp_ms=raw_ts,
                ),
            )

        if msg_type == "event" and msg.get("Event") == "template_card_event":
            event_key = msg.get("EventKey", "")
            task_id = msg.get("TaskId") or ""
            try:
                value = json.loads(event_key)
            except Exception:
                value = {}
            if not isinstance(value, dict) and task_id.startswith("mc:"):
                parts = task_id.split(":", 3)
                value = {
                    "kind": parts[1] if len(parts) > 1 else "approval",
                    "target_id": parts[2] if len(parts) > 2 else "",
                    "version": int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1,
                }
            event_id = (
                msg.get("MsgId")
                or f"wecom_card:{task_id}:{value.get('decision', '')}:{create_time or '0'}"
            )
            return (
                "card_action",
                CardActionEvent(
                    gateway_id=gateway.gateway_id,
                    platform="wecom",
                    external_event_id=event_id,
                    external_user_id=from_user,
                    external_chat_id=chat_id,
                    external_message_id=task_id or None,
                    action_kind=str(value.get("kind") or "approval"),
                    decision=str(value.get("decision") or ""),
                    target_id=str(value.get("target_id") or ""),
                    version=int(value.get("version") or 1),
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
        del gateway, credentials, on_message, on_card_action
        await on_status("disconnected", None)
        await stop_event.wait()
