from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest
from alembic import command
from fastapi.testclient import TestClient

from multiclaw.agent.context import ContextBuilder, ContextRequest
from multiclaw.cli import alembic_config
from multiclaw.config.settings import DatabaseSettings, Settings
from multiclaw.llm.providers import AnthropicAdapter
from multiclaw.memory import MemoryEntry
from multiclaw.runtime.inference import InferenceBudget
from multiclaw.storage import Database
from multiclaw.storage.repositories.knowledge import chunk_document_text, tokenize_text
from multiclaw.storage.uow import AuthUnitOfWork, TenantUnitOfWork
from multiclaw.tenancy import TenantContext, WorkspaceResolver
from multiclaw.tools.knowledge_search import KnowledgeSearchToolBuilder

TEST_JWT_SIGNING_KEY = "memory-knowledge-m3-jwt-key-1234567890"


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
    ws_base = tmp_path / "workspaces"
    ws_base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MULTICLAW_WORKSPACE__ROOT", str(ws_base))
    database = asyncio.run(_create_database(tmp_path))
    try:
        yield database, ws_base
    finally:
        asyncio.run(database.dispose())


def test_anthropic_prompt_caching_and_usage_accounting():
    adapter = AnthropicAdapter(
        base_url="https://api.anthropic.com",
        prompt_caching_enabled=True,
    )
    req = adapter.build_request(
        messages=[
            {"role": "system", "content": "You are MultiClaw."},
            {"role": "user", "content": "First question"},
            {"role": "assistant", "content": "First answer"},
            {"role": "user", "content": "Second question"},
        ],
        model="claude-sonnet-4-5",
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a file",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
    )
    body = req["body"]
    assert isinstance(body["system"], list)
    assert body["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert body["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert body["messages"][-2]["content"][-1]["cache_control"] == {"type": "ephemeral"}

    parsed = adapter.parse_response(
        {
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 200,
                "output_tokens": 50,
                "cache_read_input_tokens": 800,
                "cache_creation_input_tokens": 100,
            },
        }
    )
    assert parsed.cache_usage == {"cache_read_tokens": 800, "cache_write_tokens": 100}

    budget = InferenceBudget(
        context=TenantContext(tenant_id="t1", workspace_id="w1"),
        settings=Settings(_config_file="/nonexistent"),
    )
    asyncio.run(
        budget.record(
            model="claude-sonnet-4-5",
            usage={
                "input_tokens": 200,
                "output_tokens": 50,
                "total_tokens": 250,
            },
            input_estimate=200,
            output="ok",
            cache_usage={
                "cache_read_tokens": 800,
                "cache_write_tokens": 100,
            },
        )
    )
    summary = budget.payload()
    assert summary["cache_read_tokens"] == 800
    assert summary["cache_write_tokens"] == 100
    assert summary["by_model"]["claude-sonnet-4-5"]["cache_read_tokens"] == 800


def test_cjk_tokenization_and_hybrid_search(migrated_env):
    database, _ = migrated_env
    tenant_id, workspace_id, _ = asyncio.run(_seed_user(database, "rag@example.com"))
    ctx = TenantContext(tenant_id=tenant_id, workspace_id=workspace_id)

    tokens = tokenize_text("MultiClaw 架构设计支持混合检索 RAG")
    assert "multiclaw" in tokens
    assert "架构" in tokens
    assert "混合" in tokens

    async def _run():
        async with TenantUnitOfWork(database, ctx) as uow:
            await uow.memory.save(
                MemoryEntry(
                    content="用户偏好使用中文回复并启用严格模式",
                    type="preference",
                    session_id=None,
                )
            )
            cjk_hits = await uow.memory.query("中文回复", top_k=5)
            assert len(cjk_hits) == 1

            col = await uow.knowledge.create_collection(name="docs", description="Design notes")
            doc = await uow.knowledge.upsert_document(
                collection_id=col.collection_id,
                title="架构说明",
                source_path="docs/arch.md",
                content="MultiClaw 使用 SQLite 和 MySQL 存储工作流状态。\n\n支持混合检索 BM25 和向量。",
                chunks=["MultiClaw 使用 SQLite 和 MySQL 存储工作流状态。", "支持混合检索 BM25 和向量。"],
                embeddings=[[1.0, 0.0], [0.0, 1.0]],
            )
            assert doc.chunk_count == 2

            bm25_only = await uow.knowledge.search("混合检索", top_k=3)
            assert bm25_only
            assert "混合检索" in bm25_only[0].content

            hybrid = await uow.knowledge.search("工作流", top_k=3, query_embedding=[0.95, 0.05])
            assert hybrid
            assert hybrid[0].vector_score > 0.0

    asyncio.run(_run())


def test_memory_and_knowledge_api_and_tool_and_context(migrated_env):
    database, ws_base = migrated_env
    tenant_id, workspace_id, token = asyncio.run(_seed_user(database, "kb@example.com"))
    ctx = TenantContext(tenant_id=tenant_id, workspace_id=workspace_id)
    ws_dir = WorkspaceResolver(ws_base).resolve(ctx, create=True)
    (ws_dir / "guide.md").write_text("# Deploy Guide\nRun uv run pytest to validate backend changes.", encoding="utf-8")
    (ws_dir / ".env").write_text("SECRET_TOKEN=must-never-index", encoding="utf-8")

    import multiclaw.server as server_module

    with TestClient(server_module.app) as client:
        client.cookies.set("token", token)
        client.cookies.set("csrf_token", "csrf-kb")
        csrf_headers = {"Origin": "http://testserver", "X-CSRF-Token": "csrf-kb"}

        # Memories CRUD
        create_mem = client.post(
            "/api/memories",
            headers=csrf_headers,
            json={"content": "Prefer concise commit messages", "type": "preference"},
        )
        assert create_mem.status_code == 201
        mem_id = create_mem.json()["id"]

        listed_mem = client.get("/api/memories").json()["memories"]
        assert any(item["id"] == mem_id for item in listed_mem)

        patch_mem = client.patch(
            f"/api/memories/{mem_id}",
            headers=csrf_headers,
            json={"content": "Prefer Conventional Commits with Lore trailers"},
        )
        assert patch_mem.status_code == 200
        assert "Conventional Commits" in patch_mem.json()["content"]

        # Collections & Workspace Indexing
        col_resp = client.post(
            "/api/knowledge/collections",
            headers=csrf_headers,
            json={"name": "workspace-docs", "description": "Repo docs", "source_type": "workspace"},
        )
        assert col_resp.status_code == 201
        col_id = col_resp.json()["id"]

        idx_resp = client.post(
            f"/api/knowledge/collections/{col_id}/index-workspace",
            headers=csrf_headers,
            json={"globs": ["*.md", "*.env*"]},
        )
        assert idx_resp.status_code == 200
        assert idx_resp.json()["indexed_files"] == 1
        assert idx_resp.json()["documents"][0]["title"] == "guide.md"

        docs_resp = client.get(f"/api/knowledge/collections/{col_id}/documents")
        assert docs_resp.status_code == 200
        assert len(docs_resp.json()["documents"]) == 1

        search_resp = client.post(
            "/api/knowledge/search",
            headers=csrf_headers,
            json={"query": "pytest validate backend", "collection_id": col_id, "top_k": 5},
        )
        assert search_resp.status_code == 200
        hits = search_resp.json()["hits"]
        assert len(hits) == 1
        assert "uv run pytest" in hits[0]["content"]

        # Tool invocation + ContextBuilder L2 integration
        async def _verify_tool_and_context() -> None:
            builder = KnowledgeSearchToolBuilder(database=database, context=ctx)
            inv = builder.build(builder.validate({"query": "Deploy Guide", "collection_name": "workspace-docs"}))
            res = await inv.execute()
            assert res.status.value == "success"
            assert "Deploy Guide" in res.content

            class _FakeMem:
                async def save(self, context, entry): return entry
                async def query(self, context, query, top_k, entry_type=None): return []
                async def recent(self, context, limit, entry_type=None): return []
                async def context(self, context, max_chars, limit, entry_type=None): return []
                async def forget(self, context, entry_id): return None

            async def rag_hook(context, query, top_k):
                async with TenantUnitOfWork(database, context) as uow:
                    found = await uow.knowledge.search(query, top_k=top_k)
                return [MemoryEntry(type="knowledge", role="system", content=f"[{h.document_title}] {h.content}") for h in found]

            cb = ContextBuilder(
                memory=_FakeMem(),
                recent_turns=5,
                context_history_ratio=0.3,
                knowledge_retriever=rag_hook,
            )
            msgs = await cb.build(
                ContextRequest(
                    system_prompt="sys",
                    user_input="How do I validate backend changes?",
                    context=ctx,
                    context_window_limit=4096,
                )
            )
            assert any("[knowledge]" in m["content"] and "Deploy Guide" in m["content"] for m in msgs)

        asyncio.run(_verify_tool_and_context())

        del_mem = client.delete(f"/api/memories/{mem_id}", headers=csrf_headers)
        assert del_mem.status_code == 200
        del_col = client.delete(f"/api/knowledge/collections/{col_id}", headers=csrf_headers)
        assert del_col.status_code == 200


def test_usage_summary_includes_cache_metrics(migrated_env):
    from multiclaw.storage.schema import memory_entries
    from sqlalchemy import insert

    database, _ = migrated_env
    tenant_id, workspace_id, token = asyncio.run(_seed_user(database, "usage@example.com"))
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    async def _seed_usage():
        ctx = TenantContext(tenant_id=tenant_id, workspace_id=workspace_id)
        async with TenantUnitOfWork(database, ctx) as uow:
            await uow.conn.execute(
                insert(memory_entries).values(
                    id=str(uuid4()),
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    session_id=None,
                    content="usage",
                    type="run_usage",
                    role="system",
                    turn_index=0,
                    created_at=now_ms,
                    metadata_json=json.dumps(
                        {
                            "input_tokens": 200,
                            "output_tokens": 50,
                            "total_tokens": 250,
                            "model_calls": 1,
                            "priced_calls": 1,
                            "estimated_cost": 0.01,
                            "cache_read_tokens": 800,
                            "cache_write_tokens": 100,
                            "by_model": {
                                "claude-sonnet-4-5": {
                                    "input_tokens": 200,
                                    "output_tokens": 50,
                                    "total_tokens": 250,
                                    "model_calls": 1,
                                    "estimated_cost": 0.01,
                                    "cache_read_tokens": 800,
                                    "cache_write_tokens": 100,
                                }
                            },
                        }
                    ),
                )
            )

    asyncio.run(_seed_usage())
    import multiclaw.server as server_module

    with TestClient(server_module.app) as client:
        client.cookies.set("token", token)
        resp = client.get("/api/usage/summary")
        assert resp.status_code == 200
        totals = resp.json()["totals"]
        assert totals["cache_read_tokens"] == 800
        assert totals["cache_write_tokens"] == 100
        assert totals["cache_hit_rate"] == 0.8
