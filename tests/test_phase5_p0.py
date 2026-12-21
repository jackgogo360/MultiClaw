"""Tests for Phase 5 P0 features: @/ context refs, workspace Git diff & line slicing, LLM memory consolidation, and recall transparency."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from alembic import command
from fastapi.testclient import TestClient

from multiclaw.agent.context import ContextBuilder, ContextRequest
from multiclaw.cli import alembic_config
from multiclaw.memory.distiller import distill_and_save_memories
from multiclaw.memory.models import MemoryEntry
from multiclaw.storage.repositories.memory import MemoryRepository
from multiclaw.storage.uow import AuthUnitOfWork, TenantUnitOfWork
from multiclaw.tenancy.context import TenantContext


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
    db_path = tmp_path / "phase5.db"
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
    monkeypatch.setenv("MULTICLAW_AUTH_JWT_SIGNING_KEY", "test-phase5-jwt-signing-key-material-123456")
    monkeypatch.setenv("MULTICLAW_SECRETS_KEYRING_B64", _keyring_b64())
    return db_url


def _login_client(client: TestClient, email: str) -> dict[str, str]:
    import multiclaw.server as server

    csrf = client.get("/api/auth/csrf").json()["token"]
    server.app.state.auth_forced_code = "123456"
    headers = {"Origin": "http://localhost:5173", "X-CSRF-Token": csrf}
    assert client.post("/api/auth/send-code", json={"email": email}, headers=headers).status_code == 200
    assert client.post("/api/auth/verify", json={"email": email, "code": "123456"}, headers=headers).status_code == 200
    fresh_csrf = client.get("/api/auth/csrf").json()["token"]
    return {"Origin": "http://localhost:5173", "X-CSRF-Token": fresh_csrf}


def test_workspace_git_diff_and_file_line_ranges(monkeypatch, tmp_path: Path):
    db_url = _configure_env(monkeypatch, tmp_path)
    command.upgrade(alembic_config(database_url=db_url), "head")
    import multiclaw.server as server

    with TestClient(server.app) as client:
        _login_client(client, "phase5-git@example.com")
        me = client.get("/api/auth/me").json()
        db = server.app.state.database
        resolver = server.app.state.workspace_resolver

        async def _seed_non_git() -> Path:
            async with AuthUnitOfWork(db) as auth_uow:
                user = await auth_uow.users.get_by_id(me["user_id"])
                assert user is not None and user.default_workspace_id is not None
                ctx = TenantContext(user.id, user.default_workspace_id)
            ws_dir = resolver.resolve(ctx, create=True)
            (ws_dir / "notes.py").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
            return ws_dir

        assert client.portal is not None
        ws_dir = client.portal.call(_seed_non_git)

        # Non-git workspace returns clean response and line range preview works
        no_git = client.get("/api/workspace/diff")
        assert no_git.status_code == 200
        assert no_git.json()["is_git_repo"] is False

        sliced = client.get("/api/workspace/file?path=notes.py&start_line=2&end_line=3")
        assert sliced.status_code == 200
        assert sliced.json()["content"] == "line2\nline3"
        assert sliced.json()["total_lines"] == 4
        assert sliced.json()["start_line"] == 2
        assert sliced.json()["end_line"] == 3

        # Initialize git repo, commit baseline, then modify tracked file + add secret .env
        subprocess.run(["git", "-C", str(ws_dir), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(ws_dir), "config", "user.name", "Tester"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(ws_dir), "config", "user.email", "tester@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(ws_dir), "add", "notes.py"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(ws_dir), "commit", "-m", "init"], check=True, capture_output=True)

        (ws_dir / "notes.py").write_text(
            "line1\nTOKEN = 'sk-secretcanary999999'\nline3_edited\nline4\n",
            encoding="utf-8",
        )
        (ws_dir / ".env").write_text("SECRET_KEY=topsecret\n", encoding="utf-8")

        diff_resp = client.get("/api/workspace/diff")
        assert diff_resp.status_code == 200
        payload = diff_resp.json()
        assert payload["is_git_repo"] is True
        paths = [f["path"] for f in payload["files"]]
        assert "notes.py" in paths
        assert ".env" not in paths
        assert "line3_edited" in payload["diff"]
        assert "sk-secretcanary999999" not in payload["diff"]
        assert "SECRET_KEY=topsecret" not in payload["diff"]

        # Filtering .env directly must be denied
        assert client.get("/api/workspace/diff?path=.env").status_code == 403


def test_llm_memory_consolidation_pinning_and_recall_tracking(monkeypatch, tmp_path: Path):
    db_url = _configure_env(monkeypatch, tmp_path)
    command.upgrade(alembic_config(database_url=db_url), "head")
    import multiclaw.server as server

    class FakeDistillRouter:
        def __init__(self) -> None:
            self.calls = 0

        async def completion(self, *, model: str, messages: list[dict], tools=None):
            del model, messages, tools
            self.calls += 1
            return SimpleNamespace(
                content=json.dumps(
                    [
                        {
                            "action": "supersede",
                            "target_id": None,
                            "type": "preference",
                            "content": "Our project switched database to SQLite instead of MySQL.",
                        }
                    ]
                )
            )

    with TestClient(server.app) as client:
        headers = _login_client(client, "phase5-mem@example.com")

        # Create initial unpinned database preference & one pinned guardrail
        old_mem = client.post(
            "/api/memories",
            json={"content": "Our project database uses MySQL 8.", "type": "fact"},
            headers=headers,
        ).json()
        pinned_mem = client.post(
            "/api/memories",
            json={"content": "Always run pytest before merging.", "type": "preference"},
            headers=headers,
        ).json()

        pin_resp = client.patch(
            f"/api/memories/{pinned_mem['id']}",
            json={"pinned": True},
            headers=headers,
        )
        assert pin_resp.status_code == 200
        assert pin_resp.json()["metadata"]["pinned"] is True

        # Distill conflicting update using FakeDistillRouter -> supersedes old_mem cleanly
        fake_router = FakeDistillRouter()
        server.app.state.distill_router = fake_router
        try:
            distill_resp = client.post(
                "/api/memories/distill",
                json={"text": "We migrated the project to SQLite for local mode.", "use_llm": True},
                headers=headers,
            )
            assert distill_resp.status_code == 200
            assert fake_router.calls == 1
            distilled = distill_resp.json()["distilled"]
            assert len(distilled) == 1
            assert distilled[0]["metadata"]["supersedes"] == old_mem["id"]
        finally:
            server.app.state.distill_router = None

        # Active memory list should hide superseded old_mem and keep new + pinned
        active_list = client.get("/api/memories").json()["memories"]
        active_ids = {m["id"] for m in active_list}
        assert old_mem["id"] not in active_ids
        assert pinned_mem["id"] in active_ids

        # Test recall hit tracking and pinned priority in MemoryRepository
        me = client.get("/api/auth/me").json()
        db = server.app.state.database

        async def _verify_recall():
            async with AuthUnitOfWork(db) as auth_uow:
                user = await auth_uow.users.get_by_id(me["user_id"])
                assert user is not None and user.default_workspace_id is not None
                ctx = TenantContext(user.id, user.default_workspace_id)
            async with TenantUnitOfWork(db, ctx) as uow:
                hits = await uow.memory.query("pytest database", top_k=5)
                hit_ids = [item.id for item in hits]
                assert old_mem["id"] not in hit_ids
                assert pinned_mem["id"] in hit_ids
                await uow.memory.record_recalls([pinned_mem["id"]])
                reloaded = await uow.memory.get(pinned_mem["id"], None)
                assert reloaded is not None
                assert reloaded.metadata.get("hit_count") == 1
                assert reloaded.metadata.get("last_recalled_at_ms") is not None

        assert client.portal is not None
        client.portal.call(_verify_recall)


def test_chat_context_refs_resolution_documents_and_recall_sse(monkeypatch, tmp_path: Path):
    db_url = _configure_env(monkeypatch, tmp_path)
    command.upgrade(alembic_config(database_url=db_url), "head")
    import multiclaw.server as server

    with TestClient(server.app) as client:
        headers = _login_client(client, "phase5-chat@example.com")
        me = client.get("/api/auth/me").json()
        db = server.app.state.database
        resolver = server.app.state.workspace_resolver

        # Create workspace file + secret .env
        async def _seed_workspace() -> None:
            async with AuthUnitOfWork(db) as auth_uow:
                user = await auth_uow.users.get_by_id(me["user_id"])
                assert user is not None and user.default_workspace_id is not None
                ctx = TenantContext(user.id, user.default_workspace_id)
            ws_dir = resolver.resolve(ctx, create=True)
            (ws_dir / "src").mkdir(exist_ok=True)
            (ws_dir / "src" / "handler.py").write_text(
                "def first():\n    return 1\n\ndef target():\n    return 42\n",
                encoding="utf-8",
            )
            (ws_dir / ".env").write_text("API_KEY=sk-nope\n", encoding="utf-8")

        assert client.portal is not None
        client.portal.call(_seed_workspace)

        # Create knowledge collection & document, test /knowledge/documents & /chunks endpoints
        col = client.post(
            "/api/knowledge/collections",
            json={"name": "specs", "description": "Architecture docs", "source_type": "text"},
            headers=headers,
        ).json()
        doc = client.post(
            f"/api/knowledge/collections/{col['id']}/documents",
            json={"title": "Design Spec", "content": "Section A\nImportant threshold is 99ms.\nEnd."},
            headers=headers,
        ).json()

        all_docs = client.get("/api/knowledge/documents?q=Design").json()["documents"]
        assert any(d["id"] == doc["id"] for d in all_docs)
        chunks_res = client.get(f"/api/knowledge/documents/{doc['id']}/chunks").json()
        assert chunks_res["document"]["id"] == doc["id"]
        assert len(chunks_res["chunks"]) >= 1
        assert chunks_res["chunks"][0]["start_line"] == 1

        # Reject forbidden .env context_ref with 403
        denied = client.post(
            "/api/chat",
            json={
                "message": "Check env",
                "planning_mode": "never",
                "context_refs": [{"kind": "file", "ref_id": ".env"}],
            },
            headers=headers,
        )
        assert denied.status_code == 403

        # Swap runtime pool agent.handle_message_stream to inspect pinned_context & emit context_recall
        observed: dict[str, object] = {}
        sess = client.post("/api/sessions", json={"title": "Context Test"}, headers=headers).json()

        async def _patch_runtime() -> None:
            async with AuthUnitOfWork(db) as auth_uow:
                user = await auth_uow.users.get_by_id(me["user_id"])
                assert user is not None and user.default_workspace_id is not None
                ctx = TenantContext(user.id, user.default_workspace_id)
            runtime = await server.app.state.runtime_pool.acquire(ctx.for_run(sess["id"], "seed"))

            async def fake_stream(
                user_input: str,
                *,
                context: TenantContext,
                pinned_context=None,
                pinned_ref_summaries=None,
                pinned_skills=None,
                persisted_user_turn_index=None,
                **kwargs,
            ):
                del kwargs
                observed["pinned_context"] = pinned_context
                observed["pinned_ref_summaries"] = pinned_ref_summaries
                observed["pinned_skills"] = pinned_skills
                await runtime.agent._save_chat_msg(
                    context,
                    "assistant",
                    "Verified target() and Design Spec.",
                    (persisted_user_turn_index or 1) + 1,
                )
                yield {
                    "type": "context_recall",
                    "data": {
                        "pinned": list(pinned_ref_summaries or []),
                        "memories": [],
                        "knowledge": [{"label": "Design Spec#L1-L3", "preview": "Important threshold is 99ms."}],
                    },
                }
                yield {"type": "token", "content": "Verified target() and Design Spec."}
                yield {"type": "done", "content": "Verified target() and Design Spec.", "data": {}}

            runtime.agent.handle_message_stream = fake_stream

        client.portal.call(_patch_runtime)

        chat_resp = client.post(
            "/api/chat",
            json={
                "session_id": sess["id"],
                "message": "Explain target behavior",
                "planning_mode": "never",
                "context_refs": [
                    {"kind": "file", "ref_id": "src/handler.py", "start_line": 4, "end_line": 5},
                    {"kind": "doc", "ref_id": doc["id"]},
                ],
            },
            headers=headers,
        )
        assert chat_resp.status_code == 200
        assert "data-context-recall" in chat_resp.text
        assert "src/handler.py#L4-L5" in chat_resp.text

        # Verify server-side resolved content included exact lines 4-5 and doc content
        pinned_pairs = observed["pinned_context"]
        assert isinstance(pinned_pairs, list)
        assert any("src/handler.py#L4-L5" in lbl and "return 42" in body for lbl, body in pinned_pairs)
        assert any("Design Spec" in lbl and "99ms" in body for lbl, body in pinned_pairs)

        # Reloading session messages preserves data-context-recall part on assistant message
        msgs = client.get(f"/api/sessions/{sess['id']}/messages").json()
        assistant_msg = next(m for m in msgs if m["role"] == "assistant")
        assert any(p.get("type") == "data-context-recall" for p in assistant_msg["parts"])


async def test_context_builder_reports_pinned_and_recalled_items():
    builder = ContextBuilder(memory=None, recent_turns=2, context_history_ratio=0.5)  # type: ignore[arg-type]

    class StubMemory:
        async def recent(self, context, limit, entry_type=None):
            return []

        async def query(self, context, query, top_k, entry_type=None):
            return [
                MemoryEntry(
                    id="mem-1",
                    content="Always prefer pytest over unittest.",
                    type="preference",
                    session_id=None,
                    role="note",
                    metadata={"pinned": True},
                )
            ]

    builder.memory = StubMemory()  # type: ignore[assignment]
    res = await builder.build_with_report(
        ContextRequest(
            system_prompt="You are helpful.",
            user_input="How should I run pytest?",
            context=TenantContext("t1", "w1", "s1"),
            context_window_limit=32_000,
            pinned_context=[("src/app.py#L1-L5", "print('hi')")],
        )
    )
    assert any("Pinned reference (src/app.py#L1-L5)" in m["content"] for m in res.messages)
    assert len(res.report.recalled_items) == 1
    assert res.report.recalled_items[0]["id"] == "mem-1"
    assert res.report.recalled_items[0]["pinned"] is True
