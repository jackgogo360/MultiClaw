"""Tests for Phase 6 features: custom system instructions, prompt templates, workspace rules, incremental KB sync, document deletion, and RAG/memory evals."""

from __future__ import annotations

import base64
import json
from pathlib import Path

from alembic import command
from fastapi.testclient import TestClient

from multiclaw.agent.context import ContextBuilder, ContextRequest
from multiclaw.cli import alembic_config
from multiclaw.evals.harness import run_offline_evals
from multiclaw.storage.uow import AuthUnitOfWork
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
    db_path = tmp_path / "phase6.db"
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
    monkeypatch.setenv("MULTICLAW_AUTH_JWT_SIGNING_KEY", "test-phase6-jwt-signing-key-material-123456")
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


def test_custom_instructions_prompt_templates_and_partial_preferences_persistence(
    monkeypatch, tmp_path: Path
):
    db_url = _configure_env(monkeypatch, tmp_path)
    command.upgrade(alembic_config(database_url=db_url), "head")
    import multiclaw.server as server

    with TestClient(server.app) as client:
        headers = _login_client(client, "phase6-prefs@example.com")

        initial = client.get("/api/preferences")
        assert initial.status_code == 200
        assert initial.json()["custom_instructions"] is None
        assert initial.json()["prompt_templates"] == []

        # Save custom instructions with a secret token -> automatically redacted
        saved_prefs = client.put(
            "/api/preferences",
            json={
                "default_model": None,
                "default_planning_mode": "auto",
                "fallback_models": [],
                "disabled_mcp_servers": [],
                "disabled_skills": [],
                "custom_instructions": "Prefer pytest. Never leak sk-secret1234567890abcdef123456 tokens.",
            },
            headers=headers,
        )
        assert saved_prefs.status_code == 200
        instr = saved_prefs.json()["custom_instructions"]
        assert "Prefer pytest." in instr
        assert "sk-secret1234567890abcdef123456" not in instr

        # Reject invalid slug name cleanly and accept slugged name with secret redaction
        bad_tpl = client.post(
            "/api/prompt-templates",
            json={
                "name": "Code Review!",
                "content": "Review git diff.",
            },
            headers=headers,
        )
        assert bad_tpl.status_code == 422

        created_review = client.post(
            "/api/prompt-templates",
            json={
                "name": "code-review",
                "title": "Code Review",
                "description": "Review changed files",
                "content": "Review git diff and avoid sk-anothersecret1234567890abcdef",
            },
            headers=headers,
        )
        assert created_review.status_code == 201
        tpl_body = created_review.json()
        assert tpl_body["name"] == "code-review"
        assert "sk-anothersecret1234567890abcdef" not in tpl_body["content"]

        created_triage = client.post(
            "/api/prompt-templates",
            json={
                "name": "triage",
                "content": "Summarize root cause and minimal fix.",
            },
            headers=headers,
        )
        assert created_triage.status_code == 201

        listed = client.get("/api/prompt-templates")
        assert listed.status_code == 200
        assert [t["name"] for t in listed.json()["prompt_templates"]] == ["triage", "code-review"]

        # Partial preferences update omitting custom_instructions & prompt_templates preserves both
        models = client.get("/api/models").json()["models"]
        target_model = models[0]["id"]
        partial = client.put(
            "/api/preferences",
            json={
                "default_model": target_model,
                "default_planning_mode": "always",
                "fallback_models": [],
                "disabled_mcp_servers": [],
                "disabled_skills": [],
            },
            headers=headers,
        )
        assert partial.status_code == 200
        partial_data = partial.json()
        assert partial_data["default_model"] == target_model
        assert partial_data["custom_instructions"] == instr
        assert len(partial_data["prompt_templates"]) == 2

        # Delete one template and verify 404 on unknown id
        del_resp = client.delete(f"/api/prompt-templates/{tpl_body['id']}", headers=headers)
        assert del_resp.status_code == 200
        assert del_resp.json()["deleted"] is True

        missing_del = client.delete("/api/prompt-templates/does-not-exist", headers=headers)
        assert missing_del.status_code == 404

        remaining = client.get("/api/prompt-templates").json()["prompt_templates"]
        assert [t["name"] for t in remaining] == ["triage"]


def test_workspace_rules_and_chat_custom_instructions_injection(monkeypatch, tmp_path: Path):
    db_url = _configure_env(monkeypatch, tmp_path)
    command.upgrade(alembic_config(database_url=db_url), "head")
    import multiclaw.server as server

    outside_file = tmp_path / "outside-secret.md"
    outside_file.write_text("TOP SECRET OUTSIDE", encoding="utf-8")

    with TestClient(server.app) as client:
        headers = _login_client(client, "phase6-rules@example.com")
        me = client.get("/api/auth/me").json()
        db = server.app.state.database
        resolver = server.app.state.workspace_resolver

        async def _seed_rules() -> Path:
            async with AuthUnitOfWork(db) as auth_uow:
                user = await auth_uow.users.get_by_id(me["user_id"])
                assert user is not None and user.default_workspace_id is not None
                ctx = TenantContext(user.id, user.default_workspace_id)
            ws_dir = resolver.resolve(ctx, create=True)
            (ws_dir / "AGENTS.md").write_text(
                "Always run pytest. Key sk-leak000011112222333344445555",
                encoding="utf-8",
            )
            (ws_dir / "CLAUDE.md").symlink_to(outside_file)
            return ws_dir

        assert client.portal is not None
        client.portal.call(_seed_rules)

        rules_resp = client.get("/api/workspace/rules")
        assert rules_resp.status_code == 200
        rules = rules_resp.json()["rules"]
        assert len(rules) == 1
        assert rules[0]["path"] == "AGENTS.md"
        assert "Always run pytest." in rules[0]["content"]
        assert "sk-leak000011112222333344445555" not in rules[0]["content"]

        # Persist custom instructions and confirm /api/chat passes them into runtime stream
        assert (
            client.put(
                "/api/preferences",
                json={
                    "default_model": None,
                    "default_planning_mode": "never",
                    "fallback_models": [],
                    "disabled_mcp_servers": [],
                    "disabled_skills": [],
                    "custom_instructions": "Use numbered checklists and include file paths.",
                },
                headers=headers,
            ).status_code
            == 200
        )

        sess = client.post("/api/sessions", json={"title": "Custom Instr Chat"}, headers=headers).json()
        observed: dict[str, object] = {}

        async def _patch_runtime() -> None:
            async with AuthUnitOfWork(db) as auth_uow:
                user = await auth_uow.users.get_by_id(me["user_id"])
                assert user is not None and user.default_workspace_id is not None
                ctx = TenantContext(user.id, user.default_workspace_id)
            runtime = await server.app.state.runtime_pool.acquire(ctx.for_run(sess["id"], "seed-instr"))

            async def fake_stream(
                user_input: str,
                *,
                context: TenantContext,
                persisted_user_turn_index=None,
                **kwargs,
            ):
                del user_input
                observed["custom_instructions"] = kwargs.get("custom_instructions")
                await runtime.agent._save_chat_msg(
                    context,
                    "assistant",
                    "1. Checklist verified.",
                    (persisted_user_turn_index or 1) + 1,
                )
                yield {"type": "token", "content": "1. Checklist verified."}
                yield {"type": "done", "content": "1. Checklist verified.", "data": {}}

            runtime.agent.handle_message_stream = fake_stream

        client.portal.call(_patch_runtime)

        chat_resp = client.post(
            "/api/chat",
            json={"session_id": sess["id"], "message": "Check status", "planning_mode": "never"},
            headers=headers,
        )
        assert chat_resp.status_code == 200
        assert observed["custom_instructions"] == "Use numbered checklists and include file paths."


async def test_context_builder_injects_custom_instructions_into_l0():
    class StubMemory:
        async def recent(self, context, limit, entry_type=None):
            del context, limit, entry_type
            return []

        async def query(self, context, query, top_k, entry_type=None):
            del context, query, top_k, entry_type
            return []

    builder = ContextBuilder(memory=StubMemory(), recent_turns=2, context_history_ratio=0.5)  # type: ignore[arg-type]
    res = await builder.build_with_report(
        ContextRequest(
            system_prompt="You are MultiClaw.",
            user_input="Summarize changes.",
            context=TenantContext("t1", "w1", "s1"),
            context_window_limit=32_000,
            custom_instructions="Always verify migrations.",
        )
    )
    assert res.messages[0]["role"] == "system"
    assert "You are MultiClaw." in res.messages[0]["content"]
    assert any(
        m["role"] == "system" and "User custom instructions:\nAlways verify migrations." in m["content"]
        for m in res.messages
    )


def test_incremental_workspace_sync_and_document_delete(monkeypatch, tmp_path: Path):
    db_url = _configure_env(monkeypatch, tmp_path)
    command.upgrade(alembic_config(database_url=db_url), "head")
    import multiclaw.server as server

    with TestClient(server.app) as client:
        headers = _login_client(client, "phase6-sync@example.com")
        me = client.get("/api/auth/me").json()
        db = server.app.state.database
        resolver = server.app.state.workspace_resolver

        async def _prepare_ws() -> Path:
            async with AuthUnitOfWork(db) as auth_uow:
                user = await auth_uow.users.get_by_id(me["user_id"])
                assert user is not None and user.default_workspace_id is not None
                ctx = TenantContext(user.id, user.default_workspace_id)
            ws_dir = resolver.resolve(ctx, create=True)
            docs_dir = ws_dir / "docs"
            docs_dir.mkdir(parents=True, exist_ok=True)
            (docs_dir / "guide.md").write_text("# Guide\nInitial setup guide.\n", encoding="utf-8")
            (docs_dir / "arch.md").write_text("# Architecture\nInitial architecture notes.\n", encoding="utf-8")
            return ws_dir

        assert client.portal is not None
        ws_dir = client.portal.call(_prepare_ws)

        col = client.post(
            "/api/knowledge/collections",
            json={"name": "sync-kb", "source_type": "workspace"},
            headers=headers,
        ).json()

        manual = client.post(
            f"/api/knowledge/collections/{col['id']}/documents",
            json={"title": "Manual Design Note", "content": "Kept outside docs/*.md glob."},
            headers=headers,
        )
        assert manual.status_code == 201
        manual_id = manual.json()["id"]

        # First sync adds both markdown files
        sync1 = client.post(
            f"/api/knowledge/collections/{col['id']}/index-workspace",
            json={"globs": ["docs/*.md"]},
            headers=headers,
        )
        assert sync1.status_code == 200
        s1 = sync1.json()
        assert (s1["indexed_files"], s1["added"], s1["updated"], s1["skipped"], s1["pruned"]) == (2, 2, 0, 0, 0)

        # Second sync skips unchanged files
        sync2 = client.post(
            f"/api/knowledge/collections/{col['id']}/index-workspace",
            json={"globs": ["docs/*.md"]},
            headers=headers,
        )
        assert sync2.status_code == 200
        s2 = sync2.json()
        assert (s2["indexed_files"], s2["added"], s2["updated"], s2["skipped"], s2["pruned"]) == (0, 0, 0, 2, 0)

        # Modify guide.md, add runbook.md, delete arch.md -> run with prune_missing=True
        (ws_dir / "docs" / "guide.md").write_text("# Guide\nUpdated rollout checklist.\n", encoding="utf-8")
        (ws_dir / "docs" / "runbook.md").write_text("# Runbook\nIncident response runbook.\n", encoding="utf-8")
        (ws_dir / "docs" / "arch.md").unlink()

        sync3 = client.post(
            f"/api/knowledge/collections/{col['id']}/index-workspace",
            json={"globs": ["docs/*.md"], "prune_missing": True},
            headers=headers,
        )
        assert sync3.status_code == 200
        s3 = sync3.json()
        assert (s3["indexed_files"], s3["added"], s3["updated"], s3["skipped"], s3["pruned"]) == (2, 1, 1, 0, 1)

        docs_after_sync = client.get(f"/api/knowledge/collections/{col['id']}/documents").json()["documents"]
        titles = {d["title"] for d in docs_after_sync}
        assert titles == {"Manual Design Note", "docs/guide.md", "docs/runbook.md"}

        # Delete manual document and verify chunk cascade + 404 on repeat
        del_doc = client.delete(f"/api/knowledge/documents/{manual_id}", headers=headers)
        assert del_doc.status_code == 200
        assert del_doc.json() == {"deleted": True, "id": manual_id}
        assert client.get(f"/api/knowledge/documents/{manual_id}/chunks").status_code == 404
        assert client.delete(f"/api/knowledge/documents/{manual_id}", headers=headers).status_code == 404

        # Cross-tenant isolation check on document delete
        target_doc_id = next(d["id"] for d in docs_after_sync if d["title"] == "docs/guide.md")
        with TestClient(server.app) as other_client:
            other_headers = _login_client(other_client, "phase6-other@example.com")
            forbidden = other_client.delete(
                f"/api/knowledge/documents/{target_doc_id}",
                headers=other_headers,
            )
            assert forbidden.status_code == 404


async def test_offline_eval_harness_passes_all_six_suites():
    summary = await run_offline_evals()
    assert summary.failed == 0
    assert summary.total == 17
    assert summary.passed == 17
    assert summary.pass_rate == 1.0
    assert {"rag_retrieval", "memory_consolidation"}.issubset(summary.suites.keys())
