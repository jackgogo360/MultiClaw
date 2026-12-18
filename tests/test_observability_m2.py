from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import jwt
import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import insert

from multiclaw.cli import alembic_config
from multiclaw.config.settings import DatabaseSettings, ObservabilitySettings
from multiclaw.observability import OperationalMetrics, TraceEventSink, render_prometheus
from multiclaw.storage import Database
from multiclaw.storage.schema import agent_runs, audit_logs, execution_checkpoints, memory_entries, tool_executions
from multiclaw.storage.uow import AuthUnitOfWork, TenantUnitOfWork
from multiclaw.tenancy import TenantContext

TEST_JWT_SIGNING_KEY = "observability-m2-jwt-key-1234567890"


def _sqlite_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'app.db'}"


def _keyring_payload() -> str:
    return base64.b64encode(
        json.dumps(
            {
                "active_key_version": 3,
                "keys": {"3": base64.b64encode(bytes(range(32))).decode("ascii")},
            }
        ).encode("utf-8")
    ).decode("ascii")


async def _create_database(tmp_path: Path) -> Database:
    url = _sqlite_url(tmp_path)
    await asyncio.to_thread(command.upgrade, alembic_config(database_url=url), "head")
    return Database.create(DatabaseSettings(driver="sqlite", url=url))


async def _seed_user(database: Database, email: str) -> tuple[str, str, str]:
    async with AuthUnitOfWork(database) as uow:
        user = await uow.users.create_user_with_default_workspace(email)
        assert user.default_workspace_id is not None
    now_ts = int(datetime.now(timezone.utc).timestamp())
    token = jwt.encode(
        {
            "sub": user.id,
            "email": email,
            "auth_epoch": user.auth_epoch,
            "aud": "multiclaw-api",
            "iat": now_ts,
            "exp": now_ts + int(timedelta(days=1).total_seconds()),
        },
        TEST_JWT_SIGNING_KEY,
        algorithm="HS256",
    )
    return user.id, user.default_workspace_id, token


@pytest.fixture
def migrated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MULTICLAW_DATABASE__DRIVER", "sqlite")
    monkeypatch.setenv("MULTICLAW_DATABASE__PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("MULTICLAW_DATABASE__URL", _sqlite_url(tmp_path))
    monkeypatch.setenv("MULTICLAW_MCP__ENABLED", "false")
    monkeypatch.setenv("MULTICLAW_SKILL__ENABLED", "false")
    monkeypatch.setenv("MULTICLAW_AUTH_JWT_SIGNING_KEY", TEST_JWT_SIGNING_KEY)
    monkeypatch.setenv("MULTICLAW_SECRETS_KEYRING_B64", _keyring_payload())
    database = asyncio.run(_create_database(tmp_path))
    try:
        yield database, tmp_path
    finally:
        asyncio.run(database.dispose())


def test_operational_metrics_prometheus_rendering_and_otlp_hook():
    metrics = OperationalMetrics()
    metrics.increment("multiclaw_llm_requests_total", labels={"backend": "openai", "status": "ok"})
    metrics.observe("multiclaw_llm_duration_ms", 123.5, labels={"backend": "openai"})
    metrics.observe("multiclaw_llm_duration_ms", 200.0, labels={"backend": "openai"})

    text = render_prometheus(metrics)
    assert "# TYPE multiclaw_llm_requests_total counter" in text
    assert 'multiclaw_llm_requests_total{backend="openai",status="ok"} 1' in text
    assert "# TYPE multiclaw_llm_duration_ms summary" in text
    assert 'multiclaw_llm_duration_ms_count{backend="openai"} 2' in text
    assert 'multiclaw_llm_duration_ms_sum{backend="openai"} 323.5' in text

    exported: list[tuple[str, dict[str, object]]] = []
    sink = TraceEventSink(
        otlp_endpoint="http://collector:4318/v1/traces",
        service_name="multiclaw-test",
        exporter=lambda name, attrs: exported.append((name, attrs)),
    )
    sink.record("llm.completion", attributes={"provider": "openai", "api_key": "secret-val"})
    assert len(sink.events) == 1
    assert sink.service_name == "multiclaw-test"
    assert len(exported) == 1
    assert exported[0][0] == "llm.completion"
    assert "timestamp_ms" in exported[0][1]


def test_prometheus_metrics_endpoint_auth_gating(migrated_env, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MULTICLAW_OBSERVABILITY__PROMETHEUS_ENABLED", "true")
    monkeypatch.setenv("MULTICLAW_OBSERVABILITY__METRICS_TOKEN", "secret-prom-token")
    import multiclaw.server as server_module

    with TestClient(server_module.app) as client:
        server_module.app.state.operational_metrics.increment(
            "multiclaw_llm_requests_total",
            labels={"operation": "completion", "status": "succeeded", "error_class": "none"},
        )
        denied = client.get("/metrics")
        assert denied.status_code in (401, 403)

        allowed = client.get(
            "/metrics",
            headers={"Authorization": "Bearer secret-prom-token"},
        )
        assert allowed.status_code == 200
        assert "text/plain" in allowed.headers["content-type"]
        assert "multiclaw_llm_requests_total" in allowed.text

    monkeypatch.setenv("MULTICLAW_OBSERVABILITY__METRICS_TOKEN", "")
    with TestClient(server_module.app) as client:
        loopback_ok = client.get("/metrics")
        assert loopback_ok.status_code == 200


def test_run_trace_redaction_and_checkpoint_fork(migrated_env, monkeypatch: pytest.MonkeyPatch):
    database, _ = migrated_env
    tenant_id, workspace_id, token = asyncio.run(_seed_user(database, "trace@example.com"))
    run_id = str(uuid4())
    checkpoint_id = str(uuid4())
    execution_id = str(uuid4())
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    async def _seed_run_data() -> str:
        ctx = TenantContext(tenant_id=tenant_id, workspace_id=workspace_id)
        async with TenantUnitOfWork(database, ctx) as uow:
            sess = await uow.sessions.create("Trace Session")
            session_id = sess.id
            await uow.conn.execute(
                insert(agent_runs).values(
                    run_id=run_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    run_status="completed",
                    fencing_token=1,
                    version=1,
                    created_at=now_ms,
                    updated_at=now_ms + 100,
                    finished_at=now_ms + 100,
                )
            )
            await uow.conn.execute(
                insert(execution_checkpoints).values(
                    checkpoint_id=checkpoint_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    run_id=run_id,
                    phase="model_output_committed",
                    checkpoint_seq=1,
                    payload_json=json.dumps({"api_key": "sk-secret-123", "step": "draft"}),
                    payload_hash="a" * 64,
                    schema_version=1,
                    created_at=now_ms + 10,
                )
            )
            await uow.conn.execute(
                insert(tool_executions).values(
                    execution_id=execution_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    run_id=run_id,
                    tool_call_id="call_1",
                    tool_name="read_file",
                    tool_kind="native",
                    execution_status="succeeded",
                    recovery_strategy="read_only_replay",
                    input_payload_json=json.dumps({"path": "README.md", "access_token": "secret-tok"}),
                    input_hash="b" * 64,
                    schema_version=1,
                    version=1,
                    created_at=now_ms + 20,
                    updated_at=now_ms + 30,
                    finished_at=now_ms + 30,
                )
            )
            await uow.conn.execute(
                insert(audit_logs).values(
                    audit_id=str(uuid4()),
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    run_id=run_id,
                    tool_name="read_file",
                    status="success",
                    detail_redacted="Read README.md",
                    event_type="tool.finished",
                    created_at=now_ms + 35,
                )
            )
            from uuid import NAMESPACE_URL, uuid5

            usage_id = str(
                uuid5(
                    NAMESPACE_URL,
                    "multiclaw:run-usage:" + ":".join((tenant_id, workspace_id, run_id)),
                )
            )
            await uow.conn.execute(
                insert(memory_entries).values(
                    id=usage_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    content="run usage",
                    type="run_usage",
                    role="system",
                    turn_index=0,
                    created_at=now_ms + 40,
                    metadata_json=json.dumps({"run_id": run_id, "input_tokens": 100, "output_tokens": 50}),
                )
            )
            return session_id

    session_id = asyncio.run(_seed_run_data())

    import multiclaw.server as server_module
    import multiclaw.api.chat as chat_module
    from fastapi.responses import JSONResponse

    async def fake_chat(body, request, context, uow):
        assert body.session_id == session_id
        assert body.message == "Continue differently"
        return JSONResponse({"forked_prompt": body.message})

    monkeypatch.setattr(chat_module, "chat", fake_chat)

    with TestClient(server_module.app) as client:
        client.cookies.set("token", token)
        client.cookies.set("csrf_token", "csrf-1")

        trace_resp = client.get(f"/api/runs/{run_id}/trace?session_id={session_id}")
        assert trace_resp.status_code == 200
        payload = trace_resp.json()
        assert payload["run"]["run_id"] == run_id
        assert payload["usage"]["input_tokens"] == 100
        events = payload["timeline"]
        assert len(events) >= 3
        serialized = json.dumps(payload)
        assert "sk-secret-123" not in serialized
        assert "secret-tok" not in serialized
        assert "[REDACTED]" in serialized

        fork_resp = client.post(
            f"/api/runs/{run_id}/fork",
            headers={"Origin": "http://testserver", "X-CSRF-Token": "csrf-1"},
            json={"session_id": session_id, "checkpoint_id": checkpoint_id, "override_message": "Continue differently"},
        )
        assert fork_resp.status_code == 200
        assert fork_resp.headers["X-Forked-From-Run-Id"] == run_id
        assert fork_resp.headers["X-Forked-From-Checkpoint-Id"] == checkpoint_id

        # Source run trace remains untouched after fork.
        after_resp = client.get(f"/api/runs/{run_id}/trace?session_id={session_id}")
        assert after_resp.status_code == 200
        assert len(after_resp.json()["timeline"]) == len(events)
