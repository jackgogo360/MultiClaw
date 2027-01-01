from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import jwt
import pytest
from alembic import command
from fastapi.testclient import TestClient

from multiclaw.cli import alembic_config
from multiclaw.config import Settings
from multiclaw.im.dispatcher import IMDispatcher
from multiclaw.im.models import CardActionEvent, InboundMessageEvent
from multiclaw.im.pairing import derive_pairing_code_digest, generate_pairing_code, normalize_pairing_code
from multiclaw.im.providers.feishu import FeishuProvider
from multiclaw.im.providers.slack import SlackProvider
from multiclaw.im.providers.wecom import WeComProvider
from multiclaw.im.repository import IMSystemRepository
from multiclaw.im.security import (
    FeishuWsFrame,
    IMReplayWindowError,
    IMSecurityError,
    IMXmlParseError,
    compute_feishu_signature,
    compute_slack_signature,
    compute_wecom_signature,
    decrypt_feishu_payload,
    decrypt_wecom_ciphertext,
    encrypt_feishu_payload,
    encrypt_wecom_plaintext,
    verify_feishu_signature,
    verify_slack_request,
    verify_wecom_signature,
)
from multiclaw.im.worker import IMGatewayWorker
from multiclaw.storage import Database
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy import TenantContext
from multiclaw.workflow.continuation import ContinuationOutcome, ContinuationState
from multiclaw.workflow.coordinator import WorkflowCoordinator
from multiclaw.workflow.models import ExecutionStatus, RecoveryStrategy, RunStatus

_WECOM_AES_KEY = "jWmYm7qr5nMoAUwZRjGtBxmz3KA1tkAj3ykkR6q2B2C"


def _make_runtime_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, im_enabled: bool = True) -> Path:
    db_path = tmp_path / "im-test.db"
    database_url = f"sqlite+aiosqlite:///{db_path}"
    ws_root = tmp_path / "workspaces"
    ws_root.mkdir(parents=True, exist_ok=True)
    command.upgrade(alembic_config(database_url=database_url), "head")

    keyring_raw = json.dumps(
        {"active_key_version": 1, "keys": {"1": base64.b64encode(b"k" * 32).decode()}}
    )
    monkeypatch.setenv("MULTICLAW_DATABASE__DRIVER", "sqlite")
    monkeypatch.setenv("MULTICLAW_DATABASE__URL", database_url)
    monkeypatch.setenv("MULTICLAW_WORKSPACE__ROOT", str(ws_root))
    monkeypatch.setenv("MULTICLAW_IM__ENABLED", "true" if im_enabled else "false")
    monkeypatch.setenv("MULTICLAW_IM__MAX_GATEWAYS_PER_TENANT", "3")
    monkeypatch.setenv("MULTICLAW_IM__STREAM_EDIT_INTERVAL_MS", "500")
    monkeypatch.setenv("MULTICLAW_AUTH_JWT_SIGNING_KEY", "test-signing-key-at-least-32-bytes!!")
    monkeypatch.setenv("MULTICLAW_SECRETS_KEYRING_B64", base64.b64encode(keyring_raw.encode()).decode())
    monkeypatch.setenv("MULTICLAW_BREVO__MOCK", "true")
    monkeypatch.setenv("MULTICLAW_SECRETS__ALLOW_PLATFORM_FALLBACK", "false")
    return tmp_path


def _seed_session_headers(
    app, client: TestClient, email: str, *, stale_iat: bool = False
) -> tuple[dict[str, str], TenantContext]:
    client.cookies.clear()
    csrf_resp = client.get("/api/auth/csrf")
    assert csrf_resp.status_code == 200
    csrf = csrf_resp.cookies["csrf_token"]
    database: Database = app.state.database
    from multiclaw.storage.uow import AuthUnitOfWork

    async def _seed_user():
        async with AuthUnitOfWork(database) as uow:
            user = await uow.users.get_by_email(email) if hasattr(uow.users, "get_by_email") else None
            if user is None:
                user = await uow.users.create_user_with_default_workspace(email=email)
            return user

    assert client.portal is not None
    user = client.portal.call(_seed_user)
    workspace_id = str(user.default_workspace_id)
    now_s = int(time.time())
    iat = now_s - 600 if stale_iat else now_s
    token = jwt.encode(
        {
            "sub": user.id,
            "email": user.email,
            "auth_epoch": user.auth_epoch,
            "aud": "multiclaw-api",
            "iat": iat,
            "exp": now_s + 3600,
        },
        app.state.auth.signing_key,
        algorithm="HS256",
    )
    client.cookies.set("token", token)
    headers = {"X-CSRF-Token": csrf, "Origin": "http://testserver"}
    return headers, TenantContext(tenant_id=user.id, workspace_id=workspace_id)


# ── 1. Settings & Crypto & Wire Protocol Unit Tests ──────────────────────────


def test_im_gateway_settings_defaults_and_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    defaults = Settings(_config_file="/nonexistent")
    assert defaults.im.enabled is False
    assert defaults.im.max_gateways_per_tenant == 5
    assert defaults.im.pairing_ttl_seconds == 600
    assert defaults.im.stream_edit_interval_ms == 1800
    assert defaults.im.allowed_platforms == ["feishu", "wecom", "slack"]

    cfg = tmp_path / "im.toml"
    cfg.write_text(
        """
[im]
enabled = true
max_gateways_per_tenant = 8
pairing_ttl_seconds = 120
allowed_platforms = ["feishu", "slack"]
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("MULTICLAW_IM__STREAM_EDIT_INTERVAL_MS", "2200")
    loaded = Settings(_config_file=str(cfg))
    assert loaded.im.enabled is True
    assert loaded.im.max_gateways_per_tenant == 8
    assert loaded.im.pairing_ttl_seconds == 120
    assert loaded.im.stream_edit_interval_ms == 2200
    assert loaded.im.allowed_platforms == ["feishu", "slack"]

    with pytest.raises(ValueError, match="unsupported IM platforms"):
        Settings(_config_file="/nonexistent", im={"allowed_platforms": ["discord"]})


def test_slack_signature_and_replay_window() -> None:
    secret = "slack-signing-secret-xyz"
    body = b'{"type":"event_callback","event_id":"Ev123"}'
    now = 1_700_000_000
    sig = compute_slack_signature(secret, str(now), body)
    verify_slack_request(
        signing_secret=secret,
        timestamp=str(now),
        signature=sig,
        raw_body=body,
        now_seconds=now + 100,
    )
    with pytest.raises(IMSecurityError):
        verify_slack_request(
            signing_secret=secret,
            timestamp=str(now),
            signature=sig,
            raw_body=b'{"tampered":true}',
            now_seconds=now + 10,
        )
    with pytest.raises(IMReplayWindowError):
        verify_slack_request(
            signing_secret=secret,
            timestamp=str(now),
            signature=sig,
            raw_body=body,
            now_seconds=now + 301,
        )


def test_feishu_signature_aes_and_pbbp2_frame_roundtrip() -> None:
    encrypt_key = "feishu-encrypt-key-123"
    plaintext = {"type": "url_verification", "challenge": "abc-123", "token": "vt-1"}
    enc = encrypt_feishu_payload(encrypt_key, plaintext, iv=b"0123456789abcdef")
    body = json.dumps({"encrypt": enc}).encode("utf-8")
    sig = compute_feishu_signature(
        timestamp="1700000000",
        nonce="nonce1",
        encrypt_key=encrypt_key,
        raw_body=body,
    )
    verify_feishu_signature(
        encrypt_key=encrypt_key,
        timestamp="1700000000",
        nonce="nonce1",
        signature=sig,
        raw_body=body,
    )
    assert decrypt_feishu_payload(encrypt_key, enc) == plaintext
    with pytest.raises(IMSecurityError):
        verify_feishu_signature(
            encrypt_key=encrypt_key,
            timestamp="1700000000",
            nonce="nonce1",
            signature="bad",
            raw_body=body,
        )

    frame = FeishuWsFrame(
        seq_id=42,
        log_id=99,
        service=12345,
        method=1,
        headers={"type": "event", "message_id": "m-1", "sum": "1", "seq": "0"},
        payload_encoding="utf-8",
        payload_type="json",
        payload=b'{"hello":"world"}',
        log_id_new="log-new-1",
    )
    decoded = FeishuWsFrame.from_bytes(frame.to_bytes())
    assert decoded.seq_id == 42
    assert decoded.log_id == 99
    assert decoded.service == 12345
    assert decoded.method == 1
    assert decoded.headers["type"] == "event"
    assert decoded.headers["message_id"] == "m-1"
    assert decoded.payload == b'{"hello":"world"}'
    assert decoded.log_id_new == "log-new-1"


def test_wecom_wxbizmsgcrypt_roundtrip_and_xxe_rejection() -> None:
    token = "wecom-token-1"
    corp_id = "ww1234567890"
    xml_msg = "<xml><ToUserName><![CDATA[ww1234567890]]></ToUserName><FromUserName><![CDATA[zhangsan]]></FromUserName><CreateTime>1700000000</CreateTime><MsgType><![CDATA[text]]></MsgType><Content><![CDATA[hello]]></Content><MsgId>112233</MsgId></xml>"
    encrypted = encrypt_wecom_plaintext(
        encoding_aes_key=_WECOM_AES_KEY,
        plaintext=xml_msg,
        receive_id=corp_id,
        random_prefix=b"0123456789abcdef",
    )
    sig = compute_wecom_signature(token, "1700000000", "nonce", encrypted)
    verify_wecom_signature(
        token=token,
        timestamp="1700000000",
        nonce="nonce",
        msg_encrypt=encrypted,
        msg_signature=sig,
    )
    decrypted = decrypt_wecom_ciphertext(
        encoding_aes_key=_WECOM_AES_KEY,
        msg_encrypt=encrypted,
        expected_receive_id=corp_id,
    )
    assert decrypted == xml_msg
    with pytest.raises(IMSecurityError, match="ReceiveId mismatch"):
        decrypt_wecom_ciphertext(
            encoding_aes_key=_WECOM_AES_KEY,
            msg_encrypt=encrypted,
            expected_receive_id="ww9999999999",
        )

    provider = WeComProvider()
    with pytest.raises(IMXmlParseError, match="DTD"):
        provider.parse_webhook_post(
            gateway=SimpleNamespace(gateway_id="gw1"),  # type: ignore[arg-type]
            credentials={
                "corp_id": corp_id,
                "agent_id": "1000001",
                "secret": "sec",
                "token": token,
                "encoding_aes_key": _WECOM_AES_KEY,
            },
            msg_signature=sig,
            timestamp="1700000000",
            nonce="nonce",
            raw_body=b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><xml><Encrypt>x</Encrypt></xml>',
        )


def test_pairing_code_normalization_and_hmac() -> None:
    code = generate_pairing_code()
    assert "-" in code
    key = b"a" * 32
    d1 = derive_pairing_code_digest(key, gateway_id="gw-1", code=code)
    d2 = derive_pairing_code_digest(key, gateway_id="gw-1", code=code.lower().replace("-", " "))
    d3 = derive_pairing_code_digest(key, gateway_id="gw-2", code=code)
    assert d1 == d2
    assert d1 != d3
    assert len(normalize_pairing_code(code)) == 8


# ── 2. API CRUD, Multi-Tenant Isolation, Recent Auth & Webhooks ──────────────


def test_im_api_disabled_mode_returns_503_and_allows_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_runtime_env(tmp_path, monkeypatch, im_enabled=False)
    import multiclaw.server as server

    with TestClient(server.app) as client:
        headers, _ = _seed_session_headers(server.app, client, "im-off@example.com")
        listing = client.get("/api/im/gateways")
        assert listing.status_code == 200
        assert listing.json()["enabled"] is False
        assert listing.json()["gateways"] == []

        create_resp = client.post(
            "/api/im/gateways",
            json={
                "platform": "feishu",
                "name": "Disabled Test",
                "credentials": {"app_id": "cli_123", "app_secret": "sec_123"},
            },
            headers=headers,
        )
        assert create_resp.status_code == 503


def test_im_crud_tenant_isolation_recent_auth_and_callbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_runtime_env(tmp_path, monkeypatch, im_enabled=True)
    import multiclaw.server as server

    sent_messages: list[tuple[str, str, str]] = []

    with TestClient(server.app) as client:
        # Unauthenticated rejects
        assert client.get("/api/im/gateways").status_code == 401

        # Tenant A logs in with stale iat first to test require_recent_auth on pairing-code
        stale_headers, _ = _seed_session_headers(
            server.app, client, "tenant-a@example.com", stale_iat=True
        )

        # SSRF rejection for private api_base_url
        ssrf = client.post(
            "/api/im/gateways",
            json={
                "platform": "feishu",
                "transport_mode": "webhook",
                "name": "SSRF Bot",
                "config": {"api_base_url": "http://127.0.0.1:9000"},
                "credentials": {
                    "app_id": "cli_abc",
                    "app_secret": "sec_abc",
                    "encrypt_key": "ek_123",
                },
            },
            headers=stale_headers,
        )
        assert ssrf.status_code == 422

        # WeCom must use webhook transport_mode
        wecom_ws = client.post(
            "/api/im/gateways",
            json={
                "platform": "wecom",
                "transport_mode": "long_conn",
                "name": "Bad WeCom",
                "credentials": {
                    "corp_id": "ww1",
                    "agent_id": "1",
                    "secret": "s",
                    "token": "t",
                    "encoding_aes_key": _WECOM_AES_KEY,
                },
            },
            headers=stale_headers,
        )
        assert wecom_ws.status_code == 422

        # Create Feishu webhook gateway
        feishu_resp = client.post(
            "/api/im/gateways",
            json={
                "platform": "feishu",
                "transport_mode": "webhook",
                "name": "Feishu Personal",
                "credentials": {
                    "app_id": "cli_a123456789",
                    "app_secret": "super-secret-feishu",
                    "encrypt_key": "feishu-enc-key",
                    "verification_token": "feishu-vt",
                },
            },
            headers=stale_headers,
        )
        assert feishu_resp.status_code == 201
        gw_data = feishu_resp.json()
        gw_id = gw_data["gateway_id"]
        assert "super-secret-feishu" not in json.dumps(gw_data)
        assert gw_data["credential_preview"] == "cli_a1***"

        # Stale iat must fail pairing-code issuance with 401 Recent authentication required
        stale_pair = client.post(f"/api/im/gateways/{gw_id}/pairing-code", headers=stale_headers)
        assert stale_pair.status_code == 401

        # Fresh session issues pairing code
        headers_a, ctx_a = _seed_session_headers(
            server.app, client, "tenant-a@example.com", stale_iat=False
        )
        pair_resp = client.post(f"/api/im/gateways/{gw_id}/pairing-code", headers=headers_a)
        assert pair_resp.status_code == 200
        code = pair_resp.json()["code"]

        # Create WeCom gateway & Slack webhook gateway up to quota=3, 4th rejects 429
        wecom_resp = client.post(
            "/api/im/gateways",
            json={
                "platform": "wecom",
                "name": "WeCom Bot",
                "credentials": {
                    "corp_id": "wwcorp123",
                    "agent_id": "1000002",
                    "secret": "wecom-sec",
                    "token": "wecom-tok",
                    "encoding_aes_key": _WECOM_AES_KEY,
                },
            },
            headers=headers_a,
        )
        assert wecom_resp.status_code == 201
        wecom_id = wecom_resp.json()["gateway_id"]

        slack_resp = client.post(
            "/api/im/gateways",
            json={
                "platform": "slack",
                "transport_mode": "webhook",
                "name": "Slack Bot",
                "credentials": {
                    "bot_token": "xoxb-secret-99999",
                    "signing_secret": "slack-sign-secret",
                },
            },
            headers=headers_a,
        )
        assert slack_resp.status_code == 201
        slack_id = slack_resp.json()["gateway_id"]

        quota_resp = client.post(
            "/api/im/gateways",
            json={
                "platform": "slack",
                "transport_mode": "webhook",
                "name": "Quota Exceeded",
                "credentials": {"bot_token": "xoxb-1", "signing_secret": "s1"},
            },
            headers=headers_a,
        )
        assert quota_resp.status_code == 429

        # Mock outbound HTTP transport for test_connection and replies
        async def _mock_send(gw, creds, chat_id, text, *, reply_to_message_id=None, editable=False):
            del creds, reply_to_message_id, editable
            sent_messages.append((gw.platform, chat_id, text))
            return f"reply-{len(sent_messages)}"

        for p in server.app.state.im_providers.values():
            monkeypatch.setattr(p, "send_text", _mock_send)

        # Public Feishu challenge & invalid signature check (no cookies/CSRF)
        anon = TestClient(server.app)
        enc_challenge = encrypt_feishu_payload(
            "feishu-enc-key",
            {"type": "url_verification", "challenge": "f-chal", "token": "feishu-vt"},
            iv=b"1111111111111111",
        )
        f_body = json.dumps({"encrypt": enc_challenge}).encode("utf-8")
        bad_f = anon.post(
            f"/api/im/feishu/callback/{gw_id}",
            content=f_body,
            headers={
                "X-Lark-Request-Timestamp": "1700000000",
                "X-Lark-Request-Nonce": "n1",
                "X-Lark-Signature": "wrong",
            },
        )
        assert bad_f.status_code == 403

        good_sig = compute_feishu_signature(
            timestamp="1700000000",
            nonce="n1",
            encrypt_key="feishu-enc-key",
            raw_body=f_body,
        )
        ok_f = anon.post(
            f"/api/im/feishu/callback/{gw_id}",
            content=f_body,
            headers={
                "X-Lark-Request-Timestamp": "1700000000",
                "X-Lark-Request-Nonce": "n1",
                "X-Lark-Signature": good_sig,
            },
        )
        assert ok_f.status_code == 200
        assert ok_f.json() == {"challenge": "f-chal"}

        # Public WeCom GET challenge (no auth cookies)
        echostr = encrypt_wecom_plaintext(
            encoding_aes_key=_WECOM_AES_KEY,
            plaintext="wecom-echostr-plain",
            receive_id="wwcorp123",
            random_prefix=b"aaaaaaaaaaaaaaaa",
        )
        w_sig = compute_wecom_signature("wecom-tok", "1700000001", "n2", echostr)
        ok_w = anon.get(
            f"/api/im/wecom/callback/{wecom_id}",
            params={
                "msg_signature": w_sig,
                "timestamp": "1700000001",
                "nonce": "n2",
                "echostr": echostr,
            },
        )
        assert ok_w.status_code == 200
        assert ok_w.text == "wecom-echostr-plain"

        # Public Slack url_verification & replay rejection
        s_body = json.dumps({"type": "url_verification", "challenge": "s-chal"}).encode("utf-8")
        now_s = int(time.time())
        s_sig = compute_slack_signature("slack-sign-secret", str(now_s), s_body)
        ok_s = anon.post(
            f"/api/im/slack/events/{slack_id}",
            content=s_body,
            headers={
                "X-Slack-Request-Timestamp": str(now_s),
                "X-Slack-Signature": s_sig,
            },
        )
        assert ok_s.status_code == 200
        assert ok_s.json() == {"challenge": "s-chal"}

        # Brute-force pairing lockout (5 wrong attempts lock the code)
        assert client.portal is not None
        dispatcher: IMDispatcher = server.app.state.im_dispatcher
        for idx in range(5):
            client.portal.call(
                dispatcher.process_inbound_message,
                InboundMessageEvent(
                    gateway_id=gw_id,
                    platform="feishu",
                    external_event_id=f"ev-wrong-{idx}",
                    external_message_id=None,
                    external_chat_id="oc_dm_1",
                    external_user_id="ou_user_1",
                    chat_scope="dm",
                    mentioned_bot=True,
                    text="/bind WRONG-CODE",
                ),
            )
        assert "Invalid pairing code." in sent_messages[-2][2]
        assert "Too many failed pairing attempts" in sent_messages[-1][2]

        # Even the original code is now locked!
        client.portal.call(
            dispatcher.process_inbound_message,
            InboundMessageEvent(
                gateway_id=gw_id,
                platform="feishu",
                external_event_id="ev-after-lock",
                external_message_id=None,
                external_chat_id="oc_dm_1",
                external_user_id="ou_user_1",
                chat_scope="dm",
                mentioned_bot=True,
                text=f"/bind {code}",
            ),
        )
        assert "Invalid pairing code." in sent_messages[-1][2]

        # Issue a fresh pairing code and bind cleanly
        pair_resp2 = client.post(f"/api/im/gateways/{gw_id}/pairing-code", headers=headers_a)
        assert pair_resp2.status_code == 200
        code2 = pair_resp2.json()["code"]
        client.portal.call(
            dispatcher.process_inbound_message,
            InboundMessageEvent(
                gateway_id=gw_id,
                platform="feishu",
                external_event_id="ev-bind-ok",
                external_message_id=None,
                external_chat_id="oc_dm_1",
                external_user_id="ou_user_1",
                chat_scope="dm",
                mentioned_bot=True,
                text=f"/bind {code2}",
            ),
        )
        assert "Paired successfully" in sent_messages[-1][2]

        bindings = client.get("/api/im/bindings", headers=headers_a).json()
        assert len(bindings) == 1
        binding_id = bindings[0]["binding_id"]

        # Tenant B cannot read/modify/delete Tenant A's gateways or bindings
        jar_a = list(client.cookies.jar)
        headers_b, _ = _seed_session_headers(server.app, client, "tenant-b@example.com")
        assert client.get("/api/im/gateways", headers=headers_b).json()["gateways"] == []
        assert client.patch(
            f"/api/im/gateways/{gw_id}", json={"name": "hijack"}, headers=headers_b
        ).status_code == 404
        assert client.delete(f"/api/im/gateways/{gw_id}", headers=headers_b).status_code == 404
        assert client.delete(f"/api/im/bindings/{binding_id}", headers=headers_b).status_code == 404

        # Tenant A revokes binding -> subsequent DM message is rejected as unbound
        client.cookies.clear()
        for cookie in jar_a:
            client.cookies.jar.set_cookie(cookie)
        rev_resp = client.delete(f"/api/im/bindings/{binding_id}", headers=headers_a)
        assert rev_resp.status_code == 200
        client.portal.call(
            dispatcher.process_inbound_message,
            InboundMessageEvent(
                gateway_id=gw_id,
                platform="feishu",
                external_event_id="ev-after-revoke",
                external_message_id=None,
                external_chat_id="oc_dm_1",
                external_user_id="ou_user_1",
                chat_scope="dm",
                mentioned_bot=True,
                text="/status",
            ),
        )
        assert "not bound" in sent_messages[-1][2]

        # Delete gateway cleans up cleanly
        del_resp = client.delete(f"/api/im/gateways/{gw_id}", headers=headers_a)
        assert del_resp.status_code == 200
        assert ctx_a.tenant_id


# ── 3. End-to-End Streaming, Steering, Slash Commands, Cards & Fallback ──────


def test_im_streaming_steer_slash_commands_and_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_runtime_env(tmp_path, monkeypatch, im_enabled=True)
    import multiclaw.server as server

    with TestClient(server.app) as client:
        headers, ctx = _seed_session_headers(server.app, client, "stream@example.com")
        gw_id = client.post(
            "/api/im/gateways",
            json={
                "platform": "slack",
                "transport_mode": "webhook",
                "name": "Slack E2E",
                "allow_group_mentions": True,
                "config": {"allowed_group_ids": ["C_ALLOWED"]},
                "credentials": {
                    "bot_token": "xoxb-e2e-token",
                    "signing_secret": "e2e-sign-secret",
                },
            },
            headers=headers,
        ).json()["gateway_id"]
        code = client.post(f"/api/im/gateways/{gw_id}/pairing-code", headers=headers).json()["code"]

        sent: list[tuple[str, str]] = []
        edited: list[tuple[str, str]] = []

        provider = server.app.state.im_providers["slack"]

        async def fake_send(gw, creds, chat_id, text, *, reply_to_message_id=None, editable=False):
            del gw, creds, reply_to_message_id, editable
            sent.append((chat_id, text))
            return f"ts-{len(sent)}"

        async def fake_update(gw, creds, chat_id, message_id, text):
            del gw, creds, chat_id
            edited.append((message_id, text))
            return True

        monkeypatch.setattr(provider, "send_text", fake_send)
        monkeypatch.setattr(provider, "update_message", fake_update)

        assert client.portal is not None
        run_inputs: list[str] = []
        gate = client.portal.call(asyncio.Event)

        class FakeAgent:
            async def handle_message_stream(self, user_input, run_context, **kwargs):
                del kwargs
                run_inputs.append(user_input)
                yield {"type": "token", "content": "Working on "}
                await asyncio.sleep(0.06)
                yield {"type": "token", "content": "secret Bearer abcdef1234567890"}
                if user_input == "long task":
                    await gate.wait()
                yield {"type": "done", "content": "", "data": {}}

        fake_runtime = SimpleNamespace(
            runtime_instance_id="rt-im-1",
            workspace_root=tmp_path / "workspaces",
            agent=FakeAgent(),
            event_router=None,
            recovery_continuation=None,
            planning_policy=None,
            plan_generator=None,
            begin_run=lambda: SimpleNamespace(close=lambda: None),
        )

        async def fake_acquire(context):
            del context
            return fake_runtime

        monkeypatch.setattr(server.app.state.runtime_pool, "acquire", fake_acquire)

        dispatcher: IMDispatcher = server.app.state.im_dispatcher

        # Bind DM user
        client.portal.call(
            dispatcher.process_inbound_message,
            InboundMessageEvent(
                gateway_id=gw_id,
                platform="slack",
                external_event_id="s-bind",
                external_message_id="m0",
                external_chat_id="D_USER1",
                external_user_id="U_1",
                chat_scope="dm",
                mentioned_bot=True,
                text=f"/bind {code}",
            ),
        )

        # Unallowed group or unmentioned group is silently ignored
        client.portal.call(
            dispatcher.process_inbound_message,
            InboundMessageEvent(
                gateway_id=gw_id,
                platform="slack",
                external_event_id="s-grp-unauth",
                external_message_id="m1",
                external_chat_id="C_DENIED",
                external_user_id="U_1",
                chat_scope="group",
                mentioned_bot=True,
                text="hello",
            ),
        )
        assert run_inputs == []

        # Run normal DM prompt + verify duplicate event_id is skipped + secret redacted
        msg_ev = InboundMessageEvent(
            gateway_id=gw_id,
            platform="slack",
            external_event_id="s-msg-1",
            external_message_id="m2",
            external_chat_id="D_USER1",
            external_user_id="U_1",
            chat_scope="dm",
            mentioned_bot=False,
            text="check workspace",
        )
        client.portal.call(dispatcher.process_inbound_message, msg_ev)
        client.portal.call(dispatcher.process_inbound_message, msg_ev)
        assert run_inputs == ["check workspace"]
        assert any("Bearer [REDACTED]" in text for _, text in edited)

        # Slash commands /new, /sessions, /status
        client.portal.call(
            dispatcher.process_inbound_message,
            InboundMessageEvent(
                gateway_id=gw_id,
                platform="slack",
                external_event_id="s-new",
                external_message_id=None,
                external_chat_id="D_USER1",
                external_user_id="U_1",
                chat_scope="dm",
                mentioned_bot=False,
                text="/new Project Alpha",
            ),
        )
        assert "Created new session `Project Alpha`" in sent[-1][1]

        client.portal.call(
            dispatcher.process_inbound_message,
            InboundMessageEvent(
                gateway_id=gw_id,
                platform="slack",
                external_event_id="s-sessions",
                external_message_id=None,
                external_chat_id="D_USER1",
                external_user_id="U_1",
                chat_scope="dm",
                mentioned_bot=False,
                text="/sessions",
            ),
        )
        assert "Project Alpha" in sent[-1][1]

        # Steering during active run
        async def _steer_scenario() -> None:
            task = asyncio.create_task(
                dispatcher.process_inbound_message(
                    InboundMessageEvent(
                        gateway_id=gw_id,
                        platform="slack",
                        external_event_id="s-long",
                        external_message_id=None,
                        external_chat_id="D_USER1",
                        external_user_id="U_1",
                        chat_scope="dm",
                        mentioned_bot=False,
                        text="long task",
                    )
                )
            )
            for _ in range(50):
                if "long task" in run_inputs:
                    break
                await asyncio.sleep(0.02)
            await dispatcher.process_inbound_message(
                InboundMessageEvent(
                    gateway_id=gw_id,
                    platform="slack",
                    external_event_id="s-steer",
                    external_message_id=None,
                    external_chat_id="D_USER1",
                    external_user_id="U_1",
                    chat_scope="dm",
                    mentioned_bot=False,
                    text="focus on unit tests",
                )
            )
            assert "Added follow-up instruction" in sent[-1][1]
            gate.set()
            await task

        client.portal.call(_steer_scenario)
        assert ctx.tenant_id


def test_tool_approval_card_and_wecom_shortcode_fallback_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_runtime_env(tmp_path, monkeypatch, im_enabled=True)
    import multiclaw.server as server

    with TestClient(server.app) as client:
        headers, _ = _seed_session_headers(server.app, client, "approve@example.com")
        wecom_id = client.post(
            "/api/im/gateways",
            json={
                "platform": "wecom",
                "name": "WeCom Approval",
                "config": {"enable_template_card": False},
                "credentials": {
                    "corp_id": "wwapp1",
                    "agent_id": "1000005",
                    "secret": "sec",
                    "token": "tok",
                    "encoding_aes_key": _WECOM_AES_KEY,
                },
            },
            headers=headers,
        ).json()["gateway_id"]
        code = client.post(f"/api/im/gateways/{wecom_id}/pairing-code", headers=headers).json()["code"]

        delivered: list[str] = []
        provider = server.app.state.im_providers["wecom"]

        async def fake_send(gw, creds, chat_id, text, *, reply_to_message_id=None, editable=False):
            del gw, creds, chat_id, reply_to_message_id, editable
            delivered.append(text)
            return f"wc-{len(delivered)}"

        monkeypatch.setattr(provider, "send_text", fake_send)

        class AwaitingAgent:
            async def handle_message_stream(self, user_input, run_context, *, run_lease_handle, **kwargs):
                del user_input, kwargs
                coord = WorkflowCoordinator(server.app.state.database, settings=server.app.state.settings)
                aid = str(uuid4())
                eid = str(uuid4())
                await run_lease_handle.use_current(
                    lambda lease: coord.create_approval(
                        lease,
                        approval_id=aid,
                        tool_call_id="tc-shell-1",
                        expires_at=int(time.time() * 1000) + 60_000,
                    )
                )
                await run_lease_handle.use_current(
                    lambda lease: coord.create_execution(
                        lease,
                        execution_id=eid,
                        approval_id=aid,
                        tool_call_id="tc-shell-1",
                        tool_name="shell",
                        tool_kind="builtin",
                        recovery_strategy=RecoveryStrategy.MANUAL_UNCERTAIN,
                        idempotency_key=None,
                        input_payload_json='{"command":"ls -la"}',
                        input_hash="a" * 64,
                        status=ExecutionStatus.NOT_STARTED,
                    )
                )
                await run_lease_handle.refresh(
                    lambda lease: coord.transition_run(lease, RunStatus.AWAITING_USER)
                )
                yield {
                    "type": "done",
                    "content": "",
                    "data": {"state": ContinuationState.AWAITING_USER.value, "detail": "awaiting approval"},
                }

        fake_runtime = SimpleNamespace(
            runtime_instance_id="rt-wc-1",
            workspace_root=tmp_path / "workspaces",
            agent=AwaitingAgent(),
            event_router=None,
            recovery_continuation=None,
            planning_policy=None,
            plan_generator=None,
            begin_run=lambda: SimpleNamespace(close=lambda: None),
        )

        async def fake_acquire(context):
            del context
            return fake_runtime

        monkeypatch.setattr(server.app.state.runtime_pool, "acquire", fake_acquire)

        # Simulate recovery worker completing the run once approved
        class FakeRecovery:
            def __init__(self) -> None:
                self.triggered = 0

            async def recover_once(self) -> None:
                self.triggered += 1

        fake_recovery = FakeRecovery()
        dispatcher: IMDispatcher = server.app.state.im_dispatcher
        dispatcher._recovery_worker = fake_recovery

        assert client.portal is not None
        client.portal.call(
            dispatcher.process_inbound_message,
            InboundMessageEvent(
                gateway_id=wecom_id,
                platform="wecom",
                external_event_id="wc-bind",
                external_message_id=None,
                external_chat_id="zhangsan",
                external_user_id="zhangsan",
                chat_scope="dm",
                mentioned_bot=True,
                text=f"/bind {code}",
            ),
        )
        client.portal.call(
            dispatcher.process_inbound_message,
            InboundMessageEvent(
                gateway_id=wecom_id,
                platform="wecom",
                external_event_id="wc-run",
                external_message_id=None,
                external_chat_id="zhangsan",
                external_user_id="zhangsan",
                chat_scope="dm",
                mentioned_bot=True,
                text="list files",
            ),
        )
        # Fallback text must contain /ok <code>
        fallback_msg = delivered[-1]
        assert "/ok " in fallback_msg
        short_code = fallback_msg.split("/ok ", 1)[1].split("`")[0].strip()

        # Unauthorized user clicking card action is rejected cleanly
        bindings = client.get("/api/im/bindings", headers=headers).json()
        session_id = bindings[0]["active_session_id"]
        assert session_id is not None

        async def _check_card_and_shortcode() -> None:
            # Unauthorized user cannot approve card
            card_unauth = await dispatcher.handle_card_action(
                CardActionEvent(
                    gateway_id=wecom_id,
                    platform="wecom",
                    external_event_id="ca-unauth",
                    external_user_id="intruder",
                    external_chat_id="zhangsan",
                    external_message_id="msg-1",
                    action_kind="approval",
                    decision="approve_once",
                    target_id=str(uuid4()),
                    version=1,
                )
            )
            assert card_unauth is None

            # Bound user approves via /ok <short_code>
            await dispatcher.process_inbound_message(
                InboundMessageEvent(
                    gateway_id=wecom_id,
                    platform="wecom",
                    external_event_id="wc-ok",
                    external_message_id=None,
                    external_chat_id="zhangsan",
                    external_user_id="zhangsan",
                    chat_scope="dm",
                    mentioned_bot=True,
                    text=f"/ok {short_code}",
                )
            )

        client.portal.call(_check_card_and_shortcode)
        assert fake_recovery.triggered == 1
        assert any("Approved" in msg for msg in delivered)


# ── 4. Long-Connection WebSocket Loop + RuntimePool.revoke ───────────────────


@pytest.mark.asyncio
async def test_feishu_and_slack_long_connection_and_revoke(tmp_path: Path) -> None:
    db_path = tmp_path / "ws.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    await asyncio.to_thread(command.upgrade, alembic_config(database_url=url), "head")
    db = Database.create(Settings(_config_file="/nonexistent", database={"url": url}).database)
    try:
        from multiclaw.storage.uow import AuthUnitOfWork

        async with AuthUnitOfWork(db) as uow:
            user = await uow.users.create_user_with_default_workspace(email="ws@example.com")
        ctx = TenantContext(tenant_id=user.id, workspace_id=str(user.default_workspace_id))

        # Feishu MockTransport + fake WebSocket server
        feishu_events: list[InboundMessageEvent] = []
        sent_frames: list[FeishuWsFrame] = []

        async def feishu_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/callback/ws/endpoint":
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "URL": "wss://msg.feishu.cn/ws/v2?service_id=777",
                            "ClientConfig": {"PingInterval": 60},
                        },
                    },
                )
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-1", "expire": 7200})

        event_payload = json.dumps(
            {
                "header": {"event_id": "fev-1", "event_type": "im.message.receive_v1", "create_time": "1700000000000"},
                "event": {
                    "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_ws_1"}},
                    "message": {
                        "message_id": "om_ws_1",
                        "chat_id": "oc_ws_1",
                        "chat_type": "p2p",
                        "message_type": "text",
                        "content": json.dumps({"text": "hello feishu ws"}),
                    },
                },
            }
        ).encode("utf-8")

        class FakeFeishuWs:
            def __init__(self) -> None:
                self._sent_once = False

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def recv(self) -> bytes:
                if not self._sent_once:
                    self._sent_once = True
                    return FeishuWsFrame(
                        seq_id=1,
                        log_id=2,
                        service=777,
                        method=1,
                        headers={"type": "event", "message_id": "m1"},
                        payload=event_payload,
                    ).to_bytes()
                await asyncio.sleep(5.0)
                return b""

            async def send(self, data: bytes) -> None:
                sent_frames.append(FeishuWsFrame.from_bytes(data))

        feishu_provider = FeishuProvider(
            http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(feishu_handler)),
            ws_connect=lambda _url: FakeFeishuWs(),
            backoff_seconds=(0.05,),
        )
        statuses: list[str] = []
        stop = asyncio.Event()

        async def on_feishu_msg(ev: InboundMessageEvent) -> None:
            feishu_events.append(ev)
            stop.set()

        async def on_card(ev: CardActionEvent):
            del ev
            return None

        async def on_status(status: str, err: str | None) -> None:
            del err
            statuses.append(status)

        from multiclaw.im.models import IMGatewayRecord

        gw = IMGatewayRecord(
            gateway_id="gw-ws-1",
            tenant_id=ctx.tenant_id,
            workspace_id=ctx.workspace_id,
            platform="feishu",
            transport_mode="long_conn",
            name="WS Bot",
            enabled=True,
            allow_group_mentions=False,
            config={},
            secret_id="s1",
            key_provider_name="k",
            format_version=1,
            algorithm="AES-256-GCM",
            key_version=1,
            nonce=b"0" * 12,
            ciphertext=b"0" * 20,
            credential_preview="cli_ws***",
            status="disconnected",
            last_error_code=None,
            created_at=1,
            updated_at=1,
        )
        await feishu_provider.run_long_connection(
            gw,
            {"app_id": "cli_ws", "app_secret": "sec_ws"},
            on_message=on_feishu_msg,
            on_card_action=on_card,
            on_status=on_status,
            stop_event=stop,
        )
        assert len(feishu_events) == 1
        assert feishu_events[0].text == "hello feishu ws"
        assert json.loads(sent_frames[0].payload.decode("utf-8"))["code"] == 200
        assert "connected" in statuses
        assert statuses[-1] == "disconnected"

        # Slack Socket Mode WSS loop
        slack_events: list[InboundMessageEvent] = []
        slack_acks: list[dict] = []

        async def slack_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True, "url": "wss://wss-primary.slack.com/link"})

        class FakeSlackWs:
            def __init__(self) -> None:
                self._step = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def recv(self) -> str:
                self._step += 1
                if self._step == 1:
                    return json.dumps({"type": "hello"})
                if self._step == 2:
                    return json.dumps(
                        {
                            "envelope_id": "env-99",
                            "type": "events_api",
                            "payload": {
                                "type": "event_callback",
                                "event_id": "EvSlack1",
                                "event": {
                                    "type": "message",
                                    "channel_type": "im",
                                    "user": "U_SOCK",
                                    "channel": "D_SOCK",
                                    "text": "hello slack ws",
                                    "ts": "170000.1",
                                },
                            },
                        }
                    )
                await asyncio.sleep(5.0)
                return ""

            async def send(self, data: str) -> None:
                slack_acks.append(json.loads(data))

        slack_provider = SlackProvider(
            http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(slack_handler)),
            ws_connect=lambda _url: FakeSlackWs(),
            backoff_seconds=(0.05,),
        )
        stop_slack = asyncio.Event()

        async def on_slack_msg(ev: InboundMessageEvent) -> None:
            slack_events.append(ev)
            stop_slack.set()

        await slack_provider.run_long_connection(
            IMGatewayRecord(
                gateway_id="gw-slack-ws",
                tenant_id=ctx.tenant_id,
                workspace_id=ctx.workspace_id,
                platform="slack",
                transport_mode="long_conn",
                name="Slack WS",
                enabled=True,
                allow_group_mentions=False,
                config={},
                secret_id="s2",
                key_provider_name="k",
                format_version=1,
                algorithm="AES-256-GCM",
                key_version=1,
                nonce=b"0" * 12,
                ciphertext=b"0" * 20,
                credential_preview="xoxb-ws***",
                status="disconnected",
                last_error_code=None,
                created_at=1,
                updated_at=1,
            ),
            {"bot_token": "xoxb-1", "app_level_token": "xapp-1"},
            on_message=on_slack_msg,
            on_card_action=on_card,
            on_status=on_status,
            stop_event=stop_slack,
        )
        assert len(slack_events) == 1
        assert slack_events[0].text == "hello slack ws"
        assert {"envelope_id": "env-99"} in slack_acks
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_im_provider_test_connection_and_worker_revoke(tmp_path: Path) -> None:
    db_path = tmp_path / "worker.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    await asyncio.to_thread(command.upgrade, alembic_config(database_url=url), "head")
    settings = Settings(
        _config_file="/nonexistent",
        database={"url": url},
        im={"enabled": True},
    )
    db = Database.create(settings.database)
    try:
        from multiclaw.secrets.envelope import EnvelopeFields, SecretEnvelopeService
        from multiclaw.secrets.keyring import DeploymentKeyring
        from multiclaw.storage.uow import AuthUnitOfWork

        async with AuthUnitOfWork(db) as uow:
            user = await uow.users.create_user_with_default_workspace(email="wrk@example.com")
        ctx = TenantContext(tenant_id=user.id, workspace_id=str(user.default_workspace_id))

        async def mock_http(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/open-apis/auth/v3/tenant_access_token/internal":
                return httpx.Response(200, json={"code": 0, "tenant_access_token": "tok-f", "expire": 7200})
            if path == "/callback/ws/endpoint":
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {"URL": "wss://msg.feishu.cn/ws/v2?service_id=1", "ClientConfig": {"PingInterval": 30}},
                    },
                )
            if path.endswith("/auth.test") or path.endswith("/apps.connections.open"):
                return httpx.Response(200, json={"ok": True, "url": "wss://wss.slack.com/link"})
            if path == "/cgi-bin/gettoken":
                return httpx.Response(200, json={"errcode": 0, "access_token": "tok-w", "expires_in": 7200})
            if path == "/cgi-bin/agent/get":
                return httpx.Response(200, json={"errcode": 0, "agentid": 1000002})
            return httpx.Response(404, json={})

        factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(mock_http))

        class BlockingWs:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def recv(self) -> bytes:
                await asyncio.sleep(30.0)
                return b""

            async def send(self, _data: bytes) -> None:
                return None

        feishu = FeishuProvider(http_client_factory=factory, ws_connect=lambda _u: BlockingWs())
        slack = SlackProvider(http_client_factory=factory, ws_connect=lambda _u: BlockingWs())
        wecom = WeComProvider(http_client_factory=factory)

        keyring = DeploymentKeyring(active_key_version=1, keys={1: b"k" * 32})
        gw_id = str(uuid4())
        secret_id = str(uuid4())
        creds = {"app_id": "cli_test", "app_secret": "sec_test"}
        envelope = SecretEnvelopeService(keyring).encrypt(
            json.dumps(creds).encode("utf-8"),
            EnvelopeFields(
                tenant_id=ctx.tenant_id,
                workspace_id=ctx.workspace_id,
                secret_id=secret_id,
                provider_kind="im_gateway",
                provider_name="feishu",
                secret_name="credentials",
            ),
        )
        async with TenantUnitOfWork(db, ctx) as uow:
            gw = await uow.im.create_gateway(
                gateway_id=gw_id,
                platform="feishu",
                transport_mode="long_conn",
                name="Worker Test",
                secret_id=secret_id,
                envelope=envelope,
                credential_preview="cli_te***",
                enabled=True,
            )

        res_f = await feishu.test_connection(gw, creds)
        assert res_f.ok is True
        res_s = await slack.test_connection(
            SimpleNamespace(transport_mode="long_conn", config={}),  # type: ignore[arg-type]
            {"bot_token": "xoxb-test", "app_level_token": "xapp-test"},
        )
        assert res_s.ok is True
        res_w = await wecom.test_connection(
            SimpleNamespace(gateway_id="w1", transport_mode="webhook", config={}),  # type: ignore[arg-type]
            {"corp_id": "ww1", "agent_id": "1000002", "secret": "s"},
        )
        assert res_w.ok is True

        providers = {"feishu": feishu, "slack": slack, "wecom": wecom}
        from multiclaw.runtime.background import BackgroundRunManager
        from multiclaw.runtime.pool import RuntimePool

        bg = BackgroundRunManager(db, settings)
        pool = RuntimePool(factory=SimpleNamespace(close=None), max_resident_tenants=2, idle_ttl_ms=60_000)
        dispatcher = IMDispatcher(
            database=db,
            settings=settings,
            runtime_pool=pool,
            secret_keyring=keyring,
            auth_signing_key=b"signing-key-at-least-32-bytes-long",
            background_runs=bg,
            providers=providers,
        )
        worker = IMGatewayWorker(
            database=db,
            settings=settings,
            dispatcher=dispatcher,
            providers=providers,
        )
        pool.im = worker
        await worker.start()
        for _ in range(20):
            if gw_id in worker._tasks:
                async with db.connect() as conn:
                    row = await IMSystemRepository(conn, db.dialect).get_gateway_by_id(gw_id)
                if row is not None and row.status == "connected":
                    break
            await asyncio.sleep(0.05)

        assert gw_id in worker._tasks
        await pool.revoke(ctx.tenant_id)
        assert gw_id not in worker._tasks
        async with db.connect() as conn:
            after = await IMSystemRepository(conn, db.dialect).get_gateway_by_id(gw_id)
        assert after is not None
        assert after.status == "disconnected"
        await worker.close()
        await bg.close()
    finally:
        await db.dispose()


def test_im_durable_plan_approval_card_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_runtime_env(tmp_path, monkeypatch, im_enabled=True)
    import multiclaw.server as server
    from multiclaw.memory.models import MemoryEntry
    from multiclaw.planner.models import (
        PlanDraft,
        PlanDraftStep,
        PlanExecutionOutcome,
        PlanningDecision,
        PlanningRoute,
    )
    from multiclaw.planner.service import PlanningService

    with TestClient(server.app) as client:
        headers, _ = _seed_session_headers(server.app, client, "plan-im@example.com")
        gw_id = client.post(
            "/api/im/gateways",
            json={
                "platform": "feishu",
                "transport_mode": "webhook",
                "name": "Feishu Planner",
                "credentials": {
                    "app_id": "cli_plan_1",
                    "app_secret": "sec_plan_1",
                    "encrypt_key": "enc_plan_1",
                },
            },
            headers=headers,
        ).json()["gateway_id"]
        code = client.post(f"/api/im/gateways/{gw_id}/pairing-code", headers=headers).json()["code"]

        sent_texts: list[tuple[str, str]] = []
        sent_cards: list[dict] = []
        resolved_cards: list[dict] = []
        provider = server.app.state.im_providers["feishu"]

        async def fake_send_text(gw, creds, chat_id, text, *, reply_to_message_id=None, editable=False):
            del gw, creds, reply_to_message_id, editable
            sent_texts.append((chat_id, text))
            return f"om_txt_{len(sent_texts)}"

        async def fake_send_card(
            gw,
            creds,
            chat_id,
            *,
            title,
            body,
            target_kind,
            target_id,
            version,
            short_code,
        ):
            del gw, creds, chat_id
            sent_cards.append(
                {
                    "title": title,
                    "body": body,
                    "target_kind": target_kind,
                    "target_id": target_id,
                    "version": version,
                    "short_code": short_code,
                }
            )
            return f"om_card_{len(sent_cards)}"

        async def fake_resolve_card(gw, creds, chat_id, message_id, *, title, summary):
            del gw, creds, chat_id
            resolved_cards.append({"message_id": message_id, "title": title, "summary": summary})
            return True

        monkeypatch.setattr(provider, "send_text", fake_send_text)
        monkeypatch.setattr(provider, "send_approval_card", fake_send_card)
        monkeypatch.setattr(provider, "resolve_card", fake_resolve_card)

        class FakePlanningPolicy:
            async def decide(self, user_input: str, mode):
                del user_input, mode
                return PlanningDecision(mode=PlanningRoute.PLAN, reason="explicit plan")

        class FakePlanGenerator:
            async def generate(self, objective: str, *, max_steps: int, max_depth: int, max_attempts: int):
                del max_steps, max_depth, max_attempts
                return PlanDraft(
                    objective=objective,
                    constraints=[],
                    generation_reason="Requested explicit durable plan",
                    steps=[
                        PlanDraftStep(
                            logical_step_key="verify_env",
                            title="Verify repository status",
                            description="Run quick check",
                            expected_outcome="Clean tree",
                        )
                    ],
                )

        executed_contexts: list[TenantContext] = []

        class FakePlanExecution:
            async def execute_with_final_summary(self, *, context, run_lease_handle, runner):
                del runner
                executed_contexts.append(context)
                coord = WorkflowCoordinator(server.app.state.database, settings=server.app.state.settings)
                run_row = await coord.get_run(context)
                if run_row is not None and run_row.status is RunStatus.RESUMING:
                    await run_lease_handle.refresh(
                        lambda lease: coord.transition_run(lease, RunStatus.RUNNING)
                    )
                async with TenantUnitOfWork(server.app.state.database, context) as uow:
                    await uow.memory.save(
                        MemoryEntry(
                            content="Plan completed: all 1 steps succeeded.",
                            type="chat_message",
                            role="assistant",
                            session_id=context.session_id,
                            turn_index=99,
                        )
                    )
                await run_lease_handle.refresh(
                    lambda lease: coord.finish_run_with_checkpoint(lease, RunStatus.COMPLETED)
                )
                return SimpleNamespace(
                    state="completed",
                    plan=None,
                    run=run_row,
                    assistant_content="Plan completed: all 1 steps succeeded.",
                )

        fake_runtime = SimpleNamespace(
            runtime_instance_id="rt-plan-1",
            workspace_root=tmp_path / "workspaces",
            agent=SimpleNamespace(),
            event_router=None,
            recovery_continuation=None,
            planning_policy=FakePlanningPolicy(),
            plan_generator=FakePlanGenerator(),
            plan_execution=FakePlanExecution(),
            begin_run=lambda: SimpleNamespace(close=lambda: None),
        )

        async def fake_acquire(context):
            del context
            return fake_runtime

        monkeypatch.setattr(server.app.state.runtime_pool, "acquire", fake_acquire)

        dispatcher: IMDispatcher = server.app.state.im_dispatcher
        assert client.portal is not None
        client.portal.call(
            dispatcher.process_inbound_message,
            InboundMessageEvent(
                gateway_id=gw_id,
                platform="feishu",
                external_event_id="fp-bind",
                external_message_id=None,
                external_chat_id="oc_plan",
                external_user_id="ou_planner",
                chat_scope="dm",
                mentioned_bot=True,
                text=f"/bind {code}",
            ),
        )
        client.portal.call(
            dispatcher.process_inbound_message,
            InboundMessageEvent(
                gateway_id=gw_id,
                platform="feishu",
                external_event_id="fp-plan",
                external_message_id="om_user_1",
                external_chat_id="oc_plan",
                external_user_id="ou_planner",
                chat_scope="dm",
                mentioned_bot=True,
                text="plan: Ship IM Gateway",
            ),
        )

        assert len(sent_cards) == 1
        card = sent_cards[0]
        assert card["target_kind"] == "plan"
        assert "Ship IM Gateway" in card["body"]
        assert "Verify repository status" in card["body"]

        # Unbound intruder cannot click Plan approval card
        unauth_card_resp = client.portal.call(
            dispatcher.handle_card_action,
            CardActionEvent(
                gateway_id=gw_id,
                platform="feishu",
                external_event_id="fp-unauth-click",
                external_user_id="ou_intruder",
                external_chat_id="oc_plan",
                external_message_id="om_card_1",
                action_kind="plan",
                decision="approve_plan",
                target_id=card["target_id"],
                version=card["version"],
            ),
        )
        assert unauth_card_resp == {"toast": {"type": "error", "content": "Unauthorized user"}}
        assert executed_contexts == []

        # Bound user clicks Approve on Plan card -> triggers decide + execute_with_final_summary + summary delivery
        auth_card_resp = client.portal.call(
            dispatcher.handle_card_action,
            CardActionEvent(
                gateway_id=gw_id,
                platform="feishu",
                external_event_id="fp-auth-click",
                external_user_id="ou_planner",
                external_chat_id="oc_plan",
                external_message_id="om_card_1",
                action_kind="plan",
                decision="approve_plan",
                target_id=card["target_id"],
                version=card["version"],
            ),
        )
        assert auth_card_resp is not None
        assert auth_card_resp["toast"]["content"] == "Plan Approved"
        assert resolved_cards and resolved_cards[0]["title"] == "Plan Approved"

        async def _wait_for_summary() -> None:
            for _ in range(40):
                if any("Plan completed: all 1 steps succeeded." in text for _, text in sent_texts):
                    return
                await asyncio.sleep(0.1)
            raise AssertionError(f"Plan completion summary not delivered; sent_texts={sent_texts}")

        client.portal.call(_wait_for_summary)
        assert len(executed_contexts) == 1
        assert PlanExecutionOutcome is not None


@pytest.mark.asyncio
async def test_im_tenant_purge_deletes_all_im_rows_without_fk_error(tmp_path: Path) -> None:
    from sqlalchemy import func, select

    from multiclaw.secrets.envelope import EnvelopeFields, SecretEnvelopeService
    from multiclaw.secrets.keyring import DeploymentKeyring
    from multiclaw.storage.repositories.deletions import DeletionJobRepository, DeletionUserRepository
    from multiclaw.storage.schema import (
        im_bindings,
        im_gateways,
        im_inbound_events,
        im_pairing_codes,
        im_short_approvals,
        users,
    )
    from multiclaw.storage.uow import AuthUnitOfWork

    db_path = tmp_path / "purge-im.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    await asyncio.to_thread(command.upgrade, alembic_config(database_url=url), "head")
    db = Database.create(Settings(_config_file="/nonexistent", database={"url": url}).database)
    try:
        async with AuthUnitOfWork(db) as uow:
            target_user = await uow.users.create_user_with_default_workspace(email="purge-target@example.com")
            other_user = await uow.users.create_user_with_default_workspace(email="purge-keep@example.com")

        keyring = DeploymentKeyring(active_key_version=1, keys={1: b"k" * 32})
        env_svc = SecretEnvelopeService(keyring)

        async def _seed_tenant_im_data(user_id: str, workspace_id: str, prefix: str) -> None:
            ctx = TenantContext(tenant_id=user_id, workspace_id=workspace_id)
            gw_id = str(uuid4())
            sec_id = str(uuid4())
            env = env_svc.encrypt(
                b'{"app_id":"cli_x","app_secret":"sec_x"}',
                EnvelopeFields(
                    tenant_id=user_id,
                    workspace_id=workspace_id,
                    secret_id=sec_id,
                    provider_kind="im_gateway",
                    provider_name="feishu",
                    secret_name="credentials",
                ),
            )
            async with TenantUnitOfWork(db, ctx) as uow:
                await uow.im.create_gateway(
                    gateway_id=gw_id,
                    platform="feishu",
                    transport_mode="webhook",
                    name=f"{prefix} Gateway",
                    secret_id=sec_id,
                    envelope=env,
                    credential_preview="cli_x***",
                    enabled=True,
                )
                session = await uow.sessions.create(f"{prefix} Chat")
                digest = derive_pairing_code_digest(
                    b"signing-key-32-bytes-minimum-len",
                    gateway_id=gw_id,
                    code=f"{prefix}1234",
                )
                await uow.im.create_pairing_code(
                    gateway_id=gw_id,
                    code_digest=digest,
                    ttl_ms=600_000,
                )
                binding = await uow.im.upsert_active_binding(
                    gateway_id=gw_id,
                    platform="feishu",
                    external_chat_id=f"{prefix}_chat",
                    external_user_id=f"{prefix}_user",
                    chat_scope="dm",
                    active_session_id=session.id,
                )
                await uow.im.record_inbound_event_if_new(
                    gateway_id=gw_id,
                    external_event_id=f"{prefix}_ev_1",
                    external_message_id=f"{prefix}_msg_1",
                    session_id=session.id,
                )
                await uow.im.create_short_approval(
                    gateway_id=gw_id,
                    binding_id=binding.binding_id,
                    short_code=f"{prefix[:2]}99".upper(),
                    target_kind="approval",
                    target_id=str(uuid4()),
                    target_version=1,
                    session_id=session.id,
                    run_id=str(uuid4()),
                    ttl_ms=600_000,
                )

        await _seed_tenant_im_data(target_user.id, str(target_user.default_workspace_id), "tgt")
        await _seed_tenant_im_data(other_user.id, str(other_user.default_workspace_id), "oth")

        now_ms = int(time.time() * 1000)
        async with db.write_transaction() as conn:
            acct_repo = DeletionUserRepository(conn, db.dialect, target_user.id)
            job_repo = DeletionJobRepository(conn, db.dialect, target_user.id)
            assert await acct_repo.mark_pending_purge(
                expected_epoch=target_user.auth_epoch,
                requested_at=now_ms - 5000,
                purge_after=now_ms - 1000,
            )
            await job_repo.create_scheduled(
                requested_at=now_ms - 5000,
                purge_after=now_ms - 1000,
            )
            claimed = await job_repo.claim_for_tenant(
                target_user.id,
                worker_id="purge-test-worker",
                lease_ttl_ms=60_000,
            )
            assert claimed is not None
            assert await job_repo.purge_account(
                target_user.id,
                worker_id="purge-test-worker",
                fencing_token=claimed.fencing_token,
                version=claimed.version,
            )

        async with db.connect() as conn:
            for tbl in (im_gateways, im_pairing_codes, im_bindings, im_inbound_events, im_short_approvals):
                tgt_cnt = await conn.scalar(select(func.count()).select_from(tbl).where(tbl.c.tenant_id == target_user.id))
                oth_cnt = await conn.scalar(select(func.count()).select_from(tbl).where(tbl.c.tenant_id == other_user.id))
                assert tgt_cnt == 0, f"expected 0 rows in {tbl.name} for purged tenant"
                assert oth_cnt == 1, f"expected untouched row in {tbl.name} for other tenant"
            assert await conn.scalar(select(func.count()).select_from(users).where(users.c.id == target_user.id)) == 0
            assert await conn.scalar(select(func.count()).select_from(users).where(users.c.id == other_user.id)) == 1
    finally:
        await db.dispose()

