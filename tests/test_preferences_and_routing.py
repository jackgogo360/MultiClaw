import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import jwt
import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import select

from multiclaw.cli import alembic_config
from multiclaw.config.settings import DatabaseSettings, Settings
from multiclaw.events import EventRouter
from multiclaw.governance.sandbox.models import SandboxProbeResult, SandboxReadiness
from multiclaw.llm import LLMProviderError, ModelRouter
from multiclaw.mcp.types import ServerState, ServerStatus, ToolInfo
from multiclaw.memory import MemoryEntry
from multiclaw.runtime.inference import InferenceBudget
from multiclaw.secrets.resolver import ResolvedCredentials, SecretBytes
from multiclaw.storage import Database
from multiclaw.deletion.service import DeletionService
from multiclaw.storage.schema import tenant_preferences
from multiclaw.storage.uow import AuthUnitOfWork, DeletionUnitOfWork, TenantUnitOfWork
from multiclaw.tenancy import TenantContext, WorkspaceResolver
from pydantic import BaseModel

from multiclaw.tools.base import ToolBuilder, ToolExecutionResult, ToolInvocation, ToolStatus
from multiclaw.tools.registry import ToolRegistry
from multiclaw.workflow.models import RecoveryStrategy

TEST_JWT_SIGNING_KEY = "test-jwt-signing-key-material-1234567890"


def _sqlite_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'app.db'}"


async def _create_database(tmp_path: Path) -> Database:
    database_url = _sqlite_url(tmp_path)
    await asyncio.to_thread(command.upgrade, alembic_config(database_url=database_url), "head")
    return Database.create(DatabaseSettings(driver="sqlite", url=database_url))


async def _seed_user(database: Database, email: str) -> tuple[str, int, str]:
    async with AuthUnitOfWork(database) as uow:
        user = await uow.users.create_user_with_default_workspace(email)
        return user.id, user.auth_epoch, user.default_workspace_id


def _make_auth_cookie(database: Database, *, email: str = "test@example.com") -> tuple[dict, TenantContext]:
    user_id, auth_epoch, workspace_id = asyncio.run(_seed_user(database, email))
    token = jwt.encode(
        {
            "sub": user_id,
            "email": email,
            "auth_epoch": auth_epoch,
            "aud": "multiclaw-api",
            "iat": int(datetime.now(timezone.utc).timestamp()),
            "exp": datetime.now(timezone.utc) + timedelta(days=1),
        },
        TEST_JWT_SIGNING_KEY,
        algorithm="HS256",
    )
    return {"token": token}, TenantContext(tenant_id=user_id, workspace_id=workspace_id)


@pytest.fixture
def migrated_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MULTICLAW_DATABASE__DRIVER", "sqlite")
    monkeypatch.setenv("MULTICLAW_DATABASE__PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("MULTICLAW_DATABASE__URL", _sqlite_url(tmp_path))
    monkeypatch.setenv("MULTICLAW_MCP__ENABLED", "false")
    monkeypatch.setenv("MULTICLAW_SKILL__ENABLED", "false")
    monkeypatch.setenv("MULTICLAW_AUTH_JWT_SIGNING_KEY", TEST_JWT_SIGNING_KEY)
    database = asyncio.run(_create_database(tmp_path))
    try:
        yield database
    finally:
        asyncio.run(database.dispose())


@pytest.fixture(autouse=True)
def _csrf_test_defaults(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MULTICLAW_AUTH_JWT_SIGNING_KEY", TEST_JWT_SIGNING_KEY)
    original_request = TestClient.request

    def request_with_csrf(self, method, url, *args, **kwargs):
        if method.upper() not in {"GET", "HEAD", "OPTIONS"}:
            headers = dict(kwargs.pop("headers", {}) or {})
            headers.setdefault("Origin", "http://testserver")
            headers.setdefault("X-CSRF-Token", "test-csrf-token")
            kwargs["headers"] = headers
            self.cookies.set("csrf_token", "test-csrf-token")
        return original_request(self, method, url, *args, **kwargs)

    monkeypatch.setattr(TestClient, "request", request_with_csrf)


class _DummyParams(BaseModel):
    pass


class _DummyInvocation(ToolInvocation[_DummyParams]):
    async def execute(self) -> ToolExecutionResult:
        return ToolExecutionResult(status=ToolStatus.SUCCESS, content="ok")


class _DummyTool(ToolBuilder[_DummyParams]):
    recovery_strategy = RecoveryStrategy.READ_ONLY_REPLAY
    idempotency_key_field = None
    parameters_schema = _DummyParams
    read_only = True

    def __init__(self, tool_name: str):
        self.name = tool_name
        self.description = f"Tool {tool_name}"

    def validate(self, params: dict) -> _DummyParams:
        return _DummyParams(**params)

    def build(self, params: _DummyParams) -> ToolInvocation[_DummyParams]:
        return _DummyInvocation(self.name, params)


def _llm_settings(**overrides):
    llm = {
        "default_provider": "openai",
        "default_model": "gpt-primary",
        "fallback_models": ["gpt-backup"],
        "capability_tags": {
            "gpt-primary": ["text", "tools"],
            "gpt-backup": ["text"],
            "claude-sonnet": ["text"],
        },
        "providers": {
            "openai": {"base_url": "https://openai.example/v1"},
            "anthropic": {"base_url": "https://anthropic.example"},
        },
        "model_providers": {
            "gpt-primary": "openai",
            "gpt-backup": "openai",
            "claude-sonnet": "anthropic",
        },
        "max_retries": 0,
        "retry_base_seconds": 0,
        "request_timeout_seconds": 10,
        "stream_timeout_seconds": 10,
    }
    llm.update(overrides)
    return SimpleNamespace(llm=SimpleNamespace(**llm))


@pytest.mark.asyncio
async def test_preferences_repository_crud_isolation_and_purge(migrated_database):
    user_a, _, ws_a = await _seed_user(migrated_database, "a@example.com")
    user_b, _, ws_b = await _seed_user(migrated_database, "b@example.com")
    ctx_a = TenantContext(tenant_id=user_a, workspace_id=ws_a)
    ctx_b = TenantContext(tenant_id=user_b, workspace_id=ws_b)

    async with TenantUnitOfWork(migrated_database, ctx_a) as uow:
        initial = await uow.preferences.get()
        assert initial.default_model is None
        assert initial.fallback_models == ()

        saved = await uow.preferences.upsert(
            default_model="claude-3-5-sonnet",
            default_planning_mode="always",
            fallback_models=["gpt-4o-mini", "gpt-4o-mini", "claude-3-5-sonnet"],
            disabled_mcp_servers=["github"],
            disabled_skills=["deploy"],
        )
        assert saved.default_model == "claude-3-5-sonnet"
        assert saved.default_planning_mode == "always"
        assert saved.fallback_models == ("gpt-4o-mini", "claude-3-5-sonnet")
        assert saved.disabled_mcp_servers == ("github",)
        assert saved.disabled_skills == ("deploy",)

        updated = await uow.preferences.upsert(
            default_model="gpt-4o-mini",
            default_planning_mode="never",
            fallback_models=[],
            disabled_mcp_servers=[],
            disabled_skills=["deploy"],
        )
        assert updated.default_model == "gpt-4o-mini"
        assert updated.default_planning_mode == "never"
        assert updated.disabled_mcp_servers == ()
        assert updated.disabled_skills == ("deploy",)

    async with TenantUnitOfWork(migrated_database, ctx_b) as uow:
        other = await uow.preferences.get()
        assert other.default_model is None
        assert other.disabled_skills == ()

    deletion_service = DeletionService(
        database=migrated_database,
        runtime_pool=SimpleNamespace(revoke=lambda _t: asyncio.sleep(0)),
        settings=Settings(_config_file="/nonexistent", deletion={"retention_days": 0}),
    )
    await deletion_service.request_account_deletion(user_a)
    async with DeletionUnitOfWork(migrated_database, user_a) as del_uow:
        claimed = await del_uow.deletions.claim_due(worker_id="w1", lease_ttl_ms=60_000)
        assert claimed is not None
        purged = await del_uow.deletions.purge_account(
            user_a,
            worker_id="w1",
            fencing_token=claimed.fencing_token,
            version=claimed.version,
        )
        assert purged is True

    async with migrated_database.connect() as conn:
        remaining = (
            await conn.execute(select(tenant_preferences).where(tenant_preferences.c.tenant_id == user_a))
        ).all()
        assert remaining == []


@pytest.mark.asyncio
async def test_router_completion_falls_back_to_secondary_model():
    router = ModelRouter(_llm_settings())
    models_called: list[str] = []

    async def fake_resolve(provider: str, _explicit):
        return ResolvedCredentials(
            provider_name=provider,
            source="user",
            base_url="https://provider.example",
            api_key=SecretBytes(b"secret-key"),
        )

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, _url, *, headers=None, json=None):
            models_called.append(json["model"])
            if json["model"] == "gpt-primary":
                req = httpx.Request("POST", _url)
                return httpx.Response(503, json={"error": "overloaded"}, request=req)
            req = httpx.Request("POST", _url)
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "backup worked"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                },
                request=req,
            )

    with patch.object(router, "_resolve_credentials", side_effect=fake_resolve), patch("httpx.AsyncClient", FakeClient):
        res = await router.completion(
            "gpt-primary",
            [{"role": "user", "content": "hi"}],
            fallback_models=["gpt-primary", "gpt-backup"],
        )

    assert models_called == ["gpt-primary", "gpt-backup"]
    assert res.content == "backup worked"


@pytest.mark.asyncio
async def test_router_stream_fallback_before_delivery_and_stops_after_delivery():
    router = ModelRouter(_llm_settings())

    async def failing_then_ok_stream(model: str, *_args, **_kwargs):
        if model == "gpt-primary":
            raise LLMProviderError("upstream down")
        yield {"type": "token", "content": "from-backup"}

    with patch.object(router, "_stream_single", side_effect=failing_then_ok_stream):
        events = []
        async for ev in router.stream_completion(
            "gpt-primary",
            [{"role": "user", "content": "hello"}],
            fallback_models=["gpt-backup"],
        ):
            events.append(ev)
        assert events == [{"type": "token", "content": "from-backup"}]

    attempted_after_chunk: list[str] = []

    async def fail_after_chunk_stream(model: str, *_args, **_kwargs):
        attempted_after_chunk.append(model)
        yield {"type": "token", "content": "partial"}
        raise LLMProviderError("mid-stream disconnect")

    with patch.object(router, "_stream_single", side_effect=fail_after_chunk_stream):
        received = []
        with pytest.raises(LLMProviderError):
            async for ev in router.stream_completion(
                "gpt-primary",
                [{"role": "user", "content": "hello"}],
                fallback_models=["gpt-backup"],
            ):
                received.append(ev)
        assert received == [{"type": "token", "content": "partial"}]
        assert attempted_after_chunk == ["gpt-primary"]


def test_preferences_models_capabilities_and_usage_endpoints(migrated_database, monkeypatch):
    from multiclaw import server

    monkeypatch.setenv("MULTICLAW_LLM__DEFAULT_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("MULTICLAW_LLM__FALLBACK_MODELS", '["claude-3-5-sonnet"]')
    monkeypatch.setenv(
        "MULTICLAW_LLM__MODEL_PROVIDERS",
        '{"gpt-4o-mini":"openai","claude-3-5-sonnet":"anthropic"}',
    )
    monkeypatch.setenv(
        "MULTICLAW_LLM__CAPABILITY_TAGS",
        '{"gpt-4o-mini":["text","tools"],"claude-3-5-sonnet":["text","reasoning"]}',
    )

    with TestClient(server.app, raise_server_exceptions=False) as client:
        cookies_a, ctx_a = _make_auth_cookie(migrated_database, email="pref-a@example.com")
        cookies_b, _ = _make_auth_cookie(migrated_database, email="pref-b@example.com")
        client.cookies.update(cookies_a)

        res_models = client.get("/api/models")
        assert res_models.status_code == 200
        models_body = res_models.json()
        assert models_body["default_model"] == "gpt-4o-mini"
        by_id = {m["id"]: m for m in models_body["models"]}
        assert by_id["gpt-4o-mini"]["provider"] == "openai"
        assert by_id["claude-3-5-sonnet"]["provider"] == "anthropic"
        assert by_id["gpt-4o-mini"]["is_default"] is True

        res_bad = client.put("/api/preferences", json={"default_model": "nonexistent-model"})
        assert res_bad.status_code == 422

        res_bad_fb = client.put(
            "/api/preferences",
            json={"default_model": "gpt-4o-mini", "fallback_models": ["bad-fallback"]},
        )
        assert res_bad_fb.status_code == 422

        res_put = client.put(
            "/api/preferences",
            json={
                "default_model": "claude-3-5-sonnet",
                "default_planning_mode": "always",
                "fallback_models": ["gpt-4o-mini"],
                "disabled_mcp_servers": ["github"],
                "disabled_skills": ["release"],
            },
        )
        assert res_put.status_code == 200
        assert res_put.json()["default_model"] == "claude-3-5-sonnet"
        assert res_put.json()["default_planning_mode"] == "always"

        res_models_after = client.get("/api/models")
        assert res_models_after.json()["default_model"] == "claude-3-5-sonnet"

        # Tenant B retains defaults
        client.cookies.clear()
        client.cookies.update(cookies_b)
        res_b = client.get("/api/preferences")
        assert res_b.status_code == 200
        assert res_b.json()["default_model"] is None

        # Back to tenant A for capabilities & usage
        client.cookies.clear()
        client.cookies.update(cookies_a)

        fake_runtime = SimpleNamespace(
            skill_manager=SimpleNamespace(
                skills={
                    "release": SimpleNamespace(name="release", description="Release helper"),
                    "debug": SimpleNamespace(name="debug", description="Debug helper"),
                }
            ),
            mcp_manager=SimpleNamespace(
                get_server_states=lambda: {
                    "github": SimpleNamespace(
                        name="github",
                        status=ServerStatus.CONNECTED,
                        tools=[
                            ToolInfo(
                                name="mcp__github__issue_list",
                                server_name="github",
                                original_name="issue_list",
                                description="List",
                                input_schema={},
                            )
                        ],
                    ),
                    "docs": SimpleNamespace(name="docs", status=ServerStatus.CONNECTED, tools=[]),
                }
            ),
            sandbox_readiness=SandboxReadiness(
                ready=True,
                mode="auto",
                backend_name="process",
                profiles={"read": True},
                skipped_capabilities={},
                probe=SandboxProbeResult(
                    backend_name="process",
                    available=True,
                    capabilities={"exec": True},
                    reason="ok",
                ),
            ),
            workspace_root=None,
        )
        monkeypatch.setattr(server.app.state.runtime_pool, "acquire", lambda _ctx: asyncio.sleep(0, result=fake_runtime))
        res_caps = client.get("/api/runtime/capabilities")
        assert res_caps.status_code == 200
        caps = res_caps.json()
        skills_map = {s["name"]: s for s in caps["skills"]}
        mcp_map = {m["name"]: m for m in caps["mcp_servers"]}
        assert skills_map["release"]["enabled"] is False
        assert skills_map["debug"]["enabled"] is True
        assert mcp_map["github"]["enabled"] is False
        assert mcp_map["github"]["tool_count"] == 1
        assert mcp_map["docs"]["enabled"] is True

        async def seed_usage():
            async with TenantUnitOfWork(migrated_database, ctx_a) as uow:
                session = await uow.sessions.create()
            settings = server.app.state.settings
            settings.llm.token_prices["claude-3-5-sonnet"] = {"input": 3.0, "output": 15.0}
            run_ctx = ctx_a.for_run(session.id, "r1")
            budget = InferenceBudget(context=run_ctx, settings=settings, database=migrated_database)
            await budget.record("claude-3-5-sonnet", {"input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500}, 1000, "resp")
            await budget.record("gpt-4o-mini", {"input_tokens": 200, "output_tokens": 100, "total_tokens": 300}, 200, "resp2")

        asyncio.run(seed_usage())
        res_usage = client.get("/api/usage/summary")
        assert res_usage.status_code == 200
        usage = res_usage.json()
        assert usage["totals"]["runs"] == 1
        assert usage["totals"]["input_tokens"] == 1200
        assert usage["totals"]["output_tokens"] == 600
        assert usage["totals"]["total_tokens"] == 1800
        assert usage["by_model"]["claude-3-5-sonnet"]["model_calls"] == 1
        assert usage["by_model"]["gpt-4o-mini"]["total_tokens"] == 300


def test_chat_applies_model_override_and_disabled_capability_filtering(migrated_database, monkeypatch):
    from multiclaw import server
    from multiclaw.agent.multiclaw import MultiClawAgent

    monkeypatch.setenv("MULTICLAW_LLM__DEFAULT_MODEL", "gpt-4o-mini")
    monkeypatch.setenv(
        "MULTICLAW_LLM__MODEL_PROVIDERS",
        '{"gpt-4o-mini":"openai","claude-3-5-sonnet":"anthropic"}',
    )

    with TestClient(server.app, raise_server_exceptions=False) as client:
        cookies, _ = _make_auth_cookie(migrated_database, email="chat-pref@example.com")
        client.cookies.update(cookies)

        bad_res = client.post("/api/chat", json={"message": "hi", "model": "unknown-model"})
        assert bad_res.status_code == 422

        client.put(
            "/api/preferences",
            json={
                "default_model": "gpt-4o-mini",
                "default_planning_mode": "never",
                "fallback_models": ["gpt-4o-mini"],
                "disabled_mcp_servers": ["github"],
                "disabled_skills": ["blocked-skill"],
            },
        )

        captured: dict[str, object] = {}
        registry = ToolRegistry()
        registry.register(_DummyTool("shell_exec"))
        registry.register(_DummyTool("mcp__github__create_issue"))
        registry.register(_DummyTool("mcp__docs__search"))

        class CapturingRouter:
            async def stream_completion(self, model, messages, tools=None, **kwargs):
                captured["model"] = model
                captured["fallback_models"] = kwargs.get("fallback_models")
                captured["tool_names"] = [t["function"]["name"] for t in (tools or [])]
                captured["system_prompt"] = messages[0]["content"] if messages else ""
                yield {"type": "token", "content": "hello from override"}
                yield {"type": "usage", "usage": {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8}}

            async def completion(self, model, messages, tools=None, **kwargs):
                captured["completion_model"] = model
                return SimpleNamespace(content="summary", tool_calls=[], usage={})

        class StaticContextBuilder:
            async def build_with_report(self, request):
                skill_names = [name for name, _ in getattr(request, "skill_prompts", [])]
                return SimpleNamespace(
                    messages=[
                        {"role": "system", "content": f"base skills={skill_names}"},
                        {"role": "user", "content": "hi"},
                    ],
                    report=SimpleNamespace(
                        used_tokens_by_level={"L0": 1, "L1": 0, "L2": 0},
                        dropped_by_level={"L0": 0, "L1": 0, "L2": 0},
                        limit_tokens=1000,
                        reserved_response_tokens=0,
                    ),
                )

        skill_mgr = SimpleNamespace(
            skills={
                "allowed-skill": SimpleNamespace(name="allowed-skill", description="Allowed description", instructions="do allowed"),
                "blocked-skill": SimpleNamespace(name="blocked-skill", description="Blocked description", instructions="do blocked"),
            },
            invoke=lambda *_args, **_kwargs: None,
            process_message=lambda _msg: [
                SimpleNamespace(name="allowed-skill"),
                SimpleNamespace(name="blocked-skill"),
            ],
            get_active_skill_prompts=lambda: [
                ("allowed-skill", "do allowed"),
                ("blocked-skill", "do blocked"),
            ],
        )
        original_acquire = server.app.state.runtime_pool.acquire

        async def patched_acquire(ctx):
            rt = await original_acquire(ctx)
            agent = MultiClawAgent(
                settings=server.app.state.settings,
                router=CapturingRouter(),
                registry=registry,
                scheduler=rt.agent.scheduler,
                memory=rt.agent.memory,
                event_bus=rt.agent.event_bus,
                event_router=rt.event_router,
                skill_manager=skill_mgr,
            )
            agent.context_builder = StaticContextBuilder()
            rt.agent = agent
            return rt

        monkeypatch.setattr(server.app.state.runtime_pool, "acquire", patched_acquire)

        res_chat = client.post(
            "/api/chat",
            json={"message": "hello", "model": "claude-3-5-sonnet"},
        )
        assert res_chat.status_code == 200
        assert "hello from override" in res_chat.text
        assert captured["model"] == "claude-3-5-sonnet"
        assert captured["fallback_models"] == ["gpt-4o-mini"]
        assert "mcp__github__create_issue" not in captured["tool_names"]
        assert "mcp__docs__search" in captured["tool_names"]
        assert "shell_exec" in captured["tool_names"]
        assert "blocked-skill" not in str(captured["system_prompt"])
        assert "allowed-skill" in str(captured["system_prompt"])
