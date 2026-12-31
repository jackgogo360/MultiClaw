from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from alembic import command
from fastapi.testclient import TestClient

from multiclaw.automations.channels import (
    NotificationDispatcher,
    format_channel_payload,
    sign_webhook_payload,
)
from multiclaw.automations.cron import CronExpressionError, next_cron_fire_ms
from multiclaw.automations.worker import TriggerSchedulerWorker
from multiclaw.cli import alembic_config
from multiclaw.config.settings import DatabaseSettings
from multiclaw.storage import Database
from multiclaw.storage.uow import AuthUnitOfWork, TenantUnitOfWork
from multiclaw.tenancy import TenantContext
from multiclaw.tools.network_policy import NetworkPolicy


def _keyring_b64() -> str:
    return base64.b64encode(
        json.dumps(
            {
                "active_key_version": 1,
                "keys": {"1": base64.b64encode(bytes(range(32))).decode("ascii")},
            }
        ).encode("utf-8")
    ).decode("ascii")


def _configure_env(monkeypatch, tmp_path: Path) -> str:
    db_path = tmp_path / "m5.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"
    monkeypatch.setenv("MULTICLAW_APP__DEBUG", "true")
    monkeypatch.setenv("MULTICLAW_APP__ALLOWED_ORIGINS", '["http://localhost:5173"]')
    monkeypatch.setenv("MULTICLAW_BREVO__MOCK", "true")
    monkeypatch.setenv("MULTICLAW_RESEND__MOCK", "true")
    monkeypatch.setenv("MULTICLAW_DATABASE__DRIVER", "sqlite")
    monkeypatch.setenv("MULTICLAW_DATABASE__PATH", str(db_path))
    monkeypatch.setenv("MULTICLAW_DATABASE__URL", db_url)
    monkeypatch.setenv("MULTICLAW_WORKSPACE__ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv("MULTICLAW_GOVERNANCE__SANDBOX__MODE", "host_unsafe_dev_only")
    monkeypatch.setenv("MULTICLAW_GOVERNANCE__SANDBOX__UNSAFE_FALLBACK_REQUIRES_DEBUG", "true")
    monkeypatch.setenv("MULTICLAW_MCP__ENABLED", "false")
    monkeypatch.setenv("MULTICLAW_SKILL__ENABLED", "false")
    monkeypatch.setenv("MULTICLAW_AUTH_JWT_SIGNING_KEY", "test-m5-jwt-signing-key-material-123456")
    monkeypatch.setenv("MULTICLAW_SECRETS_KEYRING_B64", _keyring_b64())
    return db_url


def _login_client(client: TestClient, email: str) -> dict[str, str]:
    import multiclaw.server as server

    csrf_resp = client.get("/api/auth/csrf")
    assert csrf_resp.status_code == 200
    csrf = csrf_resp.json()["token"]
    server.app.state.auth_forced_code = "123456"
    headers = {"Origin": "http://localhost:5173", "X-CSRF-Token": csrf}
    assert client.post("/api/auth/send-code", json={"email": email}, headers=headers).status_code == 200
    resp = client.post("/api/auth/verify", json={"email": email, "code": "123456"}, headers=headers)
    assert resp.status_code == 200
    fresh_csrf = client.get("/api/auth/csrf").json()["token"]
    return {"Origin": "http://localhost:5173", "X-CSRF-Token": fresh_csrf}


def test_cron_parser_next_fire_and_timezone_validation():
    base = int(datetime(2026, 6, 1, 10, 15, 30, tzinfo=timezone.utc).timestamp() * 1000)
    nxt = next_cron_fire_ms("*/15 * * * *", "UTC", after_ms=base)
    dt = datetime.fromtimestamp(nxt / 1000.0, tz=timezone.utc)
    assert (dt.hour, dt.minute) == (10, 30)

    shanghai_nxt = next_cron_fire_ms("0 9 * * 1-5", "Asia/Shanghai", after_ms=base)
    assert shanghai_nxt > base

    with pytest.raises(CronExpressionError):
        next_cron_fire_ms("invalid cron", "UTC", after_ms=base)
    with pytest.raises(CronExpressionError):
        next_cron_fire_ms("* * * * *", "Mars/Olympus", after_ms=base)


def test_trigger_webhook_channel_crud_and_hmac_dispatch(monkeypatch, tmp_path: Path):
    db_url = _configure_env(monkeypatch, tmp_path)
    command.upgrade(alembic_config(database_url=db_url), "head")

    import multiclaw.automations.runner as runner_mod
    import multiclaw.server as server
    from multiclaw.automations.runner import AutomatedRunOutcome

    dispatched_prompts: list[str] = []

    async def fake_execute_prompt(**kwargs):
        dispatched_prompts.append(kwargs["prompt"])
        notifier = kwargs.get("notifier")
        if notifier is not None:
            await notifier.dispatch_event(
                kwargs["context"],
                event_type="completed",
                title=kwargs["title"],
                summary="Automated summary ready",
                metadata={"run_id": "run-auto-1"},
            )
        return AutomatedRunOutcome(
            session_id="sess-auto-1",
            run_id="run-auto-1",
            status="completed",
            summary="Automated summary ready",
        )

    monkeypatch.setattr(runner_mod, "execute_automated_prompt", fake_execute_prompt)
    monkeypatch.setattr("multiclaw.api.automations.execute_automated_prompt", fake_execute_prompt)
    monkeypatch.setattr("multiclaw.automations.worker.execute_automated_prompt", fake_execute_prompt)

    delivered_http: list[tuple[str, dict[str, str], dict]] = []

    async def mock_transport_handler(request: httpx.Request) -> httpx.Response:
        delivered_http.append(
            (str(request.url), dict(request.headers), json.loads(request.content.decode("utf-8")))
        )
        return httpx.Response(200, json={"ok": True})

    def fake_client_factory():
        return httpx.AsyncClient(transport=httpx.MockTransport(mock_transport_handler))

    with TestClient(server.app) as client:
        # Unauthenticated management endpoints must reject
        assert client.get("/api/triggers").status_code == 401
        assert client.post("/api/webhooks", json={"name": "unauth", "prompt_template": "hi"}).status_code in {401, 403}

        headers = _login_client(client, "auto-owner@example.com")
        server.app.state.notification_dispatcher = NotificationDispatcher(
            database=server.app.state.database,
            secret_keyring=server.app.state.secret_keyring,
            network_policy=NetworkPolicy(allow_private_networks=True),
            client_factory=fake_client_factory,
        )

        # 1. Notification channel CRUD + SSRF validation check (before patching NetworkPolicy)
        ssrf_resp = client.post(
            "/api/channels",
            json={
                "name": "Local SSRF",
                "channel_type": "slack",
                "url": "http://127.0.0.1:9999/hook",
                "events": ["completed"],
            },
            headers=headers,
        )
        assert ssrf_resp.status_code == 422

        monkeypatch.setattr("multiclaw.api.automations.NetworkPolicy.validate_url", lambda self, url: url)
        ch_resp = client.post(
            "/api/channels",
            json={
                "name": "Ops Webhook",
                "channel_type": "webhook",
                "url": "https://hooks.example.com/secret-token-xyz",
                "signing_secret": "chan-sign-123",
                "events": ["completed", "failed"],
            },
            headers=headers,
        )
        assert ch_resp.status_code == 200
        ch_data = ch_resp.json()
        assert "secret-token-xyz" not in ch_data["url_preview"]
        assert ch_data["url_preview"] == "https://hooks.example.com/***"
        channel_id = ch_data["channel_id"]

        test_ch = client.post(f"/api/channels/{channel_id}/test", headers=headers)
        assert test_ch.status_code == 200
        assert test_ch.json()["results"][0]["status"] == "delivered"
        assert len(delivered_http) == 1
        assert delivered_http[0][1]["x-multiclaw-signature"].startswith("sha256=")

        # 2. Scheduled triggers CRUD + worker idempotent firing
        past_ms = int(time.time() * 1000) - 5_000
        t_resp = client.post(
            "/api/triggers",
            json={
                "name": "One-off Health Check",
                "schedule_type": "one_off",
                "fire_at_ms": past_ms,
                "prompt_template": "Check workspace status",
                "planning_mode": "never",
            },
            headers=headers,
        )
        assert t_resp.status_code == 200
        trig = t_resp.json()
        assert trig["enabled"] is True

        # Run worker once -> fires due one_off trigger, disables it, logs delivery
        worker = server.app.state.trigger_scheduler
        processed = asyncio.run(worker.run_once())
        assert processed == 1
        assert "Check workspace status" in dispatched_prompts
        # Running again does not re-fire
        assert asyncio.run(worker.run_once()) == 0

        deliv = client.get(f"/api/triggers/{trig['trigger_id']}/deliveries", headers=headers)
        assert deliv.status_code == 200
        assert len(deliv.json()["deliveries"]) == 1
        assert deliv.json()["deliveries"][0]["status"] == "completed"

        # Cron trigger validation & pause/resume
        bad_cron = client.post(
            "/api/triggers",
            json={
                "name": "Bad Cron",
                "schedule_type": "cron",
                "cron_expr": "99 * * * *",
                "prompt_template": "hello",
            },
            headers=headers,
        )
        assert bad_cron.status_code == 422

        cron_resp = client.post(
            "/api/triggers",
            json={
                "name": "Hourly Check",
                "schedule_type": "cron",
                "cron_expr": "0 * * * *",
                "timezone": "UTC",
                "prompt_template": "Hourly summary",
            },
            headers=headers,
        )
        assert cron_resp.status_code == 200
        cron_id = cron_resp.json()["trigger_id"]
        paused = client.patch(f"/api/triggers/{cron_id}", json={"enabled": False}, headers=headers)
        assert paused.status_code == 200
        assert paused.json()["enabled"] is False
        assert paused.json()["next_fire_at_ms"] is None

        # 3. Inbound Webhook CRUD, secret reveal once, rotation, and HMAC invoke
        wh_resp = client.post(
            "/api/webhooks",
            json={
                "name": "CI Alert Hook",
                "prompt_template": "Analyze build event: {{payload}}",
                "planning_mode": "auto",
            },
            headers=headers,
        )
        assert wh_resp.status_code == 200
        wh = wh_resp.json()
        webhook_id = wh["webhook_id"]
        secret = wh["secret"]
        assert secret.startswith("mcwh_")

        listed_wh = client.get("/api/webhooks", headers=headers).json()["webhooks"]
        assert "secret" not in listed_wh[0]

        payload_bytes = json.dumps({"branch": "master", "api_key": "sk-secret-123"}).encode("utf-8")
        ts = str(int(time.time()))

        # Invalid signature -> 401
        bad_sig = client.post(
            f"/api/webhooks/{webhook_id}",
            content=payload_bytes,
            headers={
                "Content-Type": "application/json",
                "X-MultiClaw-Timestamp": ts,
                "X-MultiClaw-Signature": "sha256=deadbeef",
            },
        )
        assert bad_sig.status_code == 401

        # Expired timestamp -> 401
        old_ts = str(int(time.time()) - 900)
        old_sig = sign_webhook_payload(secret, old_ts, payload_bytes)
        expired_resp = client.post(
            f"/api/webhooks/{webhook_id}",
            content=payload_bytes,
            headers={
                "Content-Type": "application/json",
                "X-MultiClaw-Timestamp": old_ts,
                "X-MultiClaw-Signature": old_sig,
            },
        )
        assert expired_resp.status_code == 401

        # Valid HMAC invoke (no session cookie / CSRF needed!)
        valid_sig = sign_webhook_payload(secret, ts, payload_bytes)
        anon_client = TestClient(server.app)
        ok_resp = anon_client.post(
            f"/api/webhooks/{webhook_id}",
            content=payload_bytes,
            headers={
                "Content-Type": "application/json",
                "X-MultiClaw-Timestamp": ts,
                "X-MultiClaw-Signature": valid_sig,
                "X-MultiClaw-Delivery": "deliv-1",
            },
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["status"] == "completed"

        # Same delivery ID -> idempotent duplicate
        dup_resp = anon_client.post(
            f"/api/webhooks/{webhook_id}",
            content=payload_bytes,
            headers={
                "Content-Type": "application/json",
                "X-MultiClaw-Timestamp": ts,
                "X-MultiClaw-Signature": valid_sig,
                "X-MultiClaw-Delivery": "deliv-1",
            },
        )
        assert dup_resp.status_code == 200
        assert dup_resp.json()["status"] == "duplicate"

        # Secret keys in webhook payload must be redacted in prompt
        assert "sk-secret-123" not in dispatched_prompts[-1]
        assert "[REDACTED]" in dispatched_prompts[-1]

        # Rotate webhook secret invalidates old secret
        rot_resp = client.post(f"/api/webhooks/{webhook_id}/rotate-secret", headers=headers)
        assert rot_resp.status_code == 200
        new_secret = rot_resp.json()["secret"]
        assert new_secret != secret
        assert anon_client.post(
            f"/api/webhooks/{webhook_id}",
            content=payload_bytes,
            headers={
                "Content-Type": "application/json",
                "X-MultiClaw-Timestamp": ts,
                "X-MultiClaw-Signature": valid_sig,
            },
        ).status_code == 401

        # Cross-tenant isolation check
        other_client = TestClient(server.app)
        other_headers = _login_client(other_client, "other-tenant@example.com")
        assert other_client.get("/api/triggers", headers=other_headers).json()["triggers"] == []
        assert other_client.delete(f"/api/triggers/{cron_id}", headers=other_headers).status_code == 404
        assert other_client.delete(f"/api/webhooks/{webhook_id}", headers=other_headers).status_code == 404
        assert other_client.delete(f"/api/channels/{channel_id}", headers=other_headers).status_code == 404

        # Owner cleanup
        assert client.delete(f"/api/triggers/{cron_id}", headers=headers).status_code == 200
        assert client.delete(f"/api/webhooks/{webhook_id}", headers=headers).status_code == 200
        assert client.delete(f"/api/channels/{channel_id}", headers=headers).status_code == 200


def test_channel_payload_formatting_variants():
    assert format_channel_payload("slack", event_type="completed", title="T", summary="S") == {
        "text": "*T*\nS"
    }
    assert format_channel_payload("discord", event_type="completed", title="T", summary="S") == {
        "content": "**T**\nS"
    }
    assert format_channel_payload("feishu", event_type="completed", title="T", summary="S") == {
        "msg_type": "text",
        "content": {"text": "T\nS"},
    }
    assert format_channel_payload("wecom", event_type="completed", title="T", summary="S") == {
        "msgtype": "text",
        "text": {"content": "T\nS"},
    }


def test_execute_automated_prompt_persists_session_run_and_notifies(monkeypatch, tmp_path: Path):
    db_url = _configure_env(monkeypatch, tmp_path)
    command.upgrade(alembic_config(database_url=db_url), "head")

    from multiclaw.automations.channels import ChannelDestination, encrypt_channel_destination
    from multiclaw.automations.runner import execute_automated_prompt
    import multiclaw.server as server

    delivered: list[dict] = []

    async def mock_handler(request: httpx.Request) -> httpx.Response:
        delivered.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    with TestClient(server.app) as client:
        db = server.app.state.database
        keyring = server.app.state.secret_keyring

        async def _run_scenario():
            async with AuthUnitOfWork(db) as auth_uow:
                user = await auth_uow.users.create_user_with_default_workspace("runner-real@example.com")
                assert user.default_workspace_id is not None
                ctx = TenantContext(user.id, user.default_workspace_id)

            async with TenantUnitOfWork(db, ctx) as uow:
                secret_id = "sec-chan-1"
                chan_id = "chan-1"
                await uow.automations.create_channel(
                    channel_id=chan_id,
                    name="Slack Ops",
                    channel_type="slack",
                    events=("completed",),
                    secret_id=secret_id,
                    envelope=encrypt_channel_destination(
                        keyring,
                        tenant_id=ctx.tenant_id,
                        workspace_id=ctx.workspace_id,
                        channel_id=chan_id,
                        channel_type="slack",
                        secret_id=secret_id,
                        destination=ChannelDestination(url="https://127.0.0.1/hooks/abc"),
                    ),
                    url_preview="https://127.0.0.1/***",
                )

            original_acquire = server.app.state.runtime_pool.acquire

            async def fake_acquire(run_context):
                runtime = await original_acquire(run_context)

                async def fake_stream(prompt_text: str, **kwargs):
                    del prompt_text, kwargs
                    yield {"type": "token", "content": "Automated report generated."}
                    yield {"type": "done", "content": "Automated report generated.", "data": {}}

                monkeypatch.setattr(runtime.agent, "handle_message_stream", fake_stream)
                return runtime

            monkeypatch.setattr(server.app.state.runtime_pool, "acquire", fake_acquire)

            notifier = NotificationDispatcher(
                database=db,
                secret_keyring=keyring,
                network_policy=NetworkPolicy(allow_private_networks=True),
                client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(mock_handler)),
            )
            outcome = await execute_automated_prompt(
                database=db,
                settings=server.app.state.settings,
                runtime_pool=server.app.state.runtime_pool,
                context=ctx,
                prompt="Summarize repo health",
                title="Nightly Summary",
                notifier=notifier,
            )
            assert outcome.status == "completed"
            assert outcome.session_id is not None
            assert outcome.run_id is not None
            assert "Automated report generated." in outcome.summary
            assert len(delivered) == 1
            assert "*Nightly Summary*" in delivered[0]["text"]

        assert client.portal is not None
        client.portal.call(_run_scenario)

