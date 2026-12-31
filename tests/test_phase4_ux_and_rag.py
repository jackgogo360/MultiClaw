"""Tests for Phase 4: session UX, workspace/audit APIs, auto-memory distillation, rich parsing, and RAG citations."""

from __future__ import annotations

import base64
import io
import json
import zipfile
import zlib
from pathlib import Path

from alembic import command
from fastapi.testclient import TestClient

from multiclaw.cli import alembic_config
from multiclaw.knowledge.parsers import DocumentParseError, parse_document_bytes
from multiclaw.memory.distiller import extract_memory_candidates
from multiclaw.storage.repositories.workflow import WorkflowRepository
from multiclaw.storage.uow import AuthUnitOfWork, TenantUnitOfWork
from multiclaw.tenancy.context import TenantContext
from multiclaw.tools.knowledge_search import KnowledgeSearchToolBuilder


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
    db_path = tmp_path / "phase4.db"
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
    monkeypatch.setenv("MULTICLAW_AUTH_JWT_SIGNING_KEY", "test-phase4-jwt-signing-key-material-123456")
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


def _make_docx_bytes(paragraphs: list[str]) -> bytes:
    xml_paragraphs = "".join(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs)
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{xml_paragraphs}</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    return buf.getvalue()


def _make_pdf_bytes(text: str) -> bytes:
    stream_body = zlib.compress(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1"))
    return (
        b"%PDF-1.4\n1 0 obj << /Length "
        + str(len(stream_body)).encode("ascii")
        + b" /Filter /FlateDecode >>\nstream\n"
        + stream_body
        + b"\nendstream\nendobj\n%%EOF"
    )


def test_session_search_export_and_branch_routes(monkeypatch, tmp_path: Path):
    db_url = _configure_env(monkeypatch, tmp_path)
    command.upgrade(alembic_config(database_url=db_url), "head")
    import multiclaw.server as server

    with TestClient(server.app) as client:
        headers = _login_client(client, "phase4-sessions@example.com")
        db = server.app.state.database

        s1 = client.post("/api/sessions", json={"title": "Release Checklist"}, headers=headers).json()
        s2 = client.post("/api/sessions", json={"title": "Other Topic"}, headers=headers).json()

        me = client.get("/api/auth/me").json()

        async def _seed_messages():
            async with AuthUnitOfWork(db) as auth_uow:
                user = await auth_uow.users.get_by_id(me["user_id"])
                assert user is not None and user.default_workspace_id is not None
                ctx = TenantContext(user.id, user.default_workspace_id)
            from multiclaw.memory import MemoryEntry
            from multiclaw.storage.repositories.memory import MemoryRepository

            async with TenantUnitOfWork(db, ctx) as uow:
                repo1 = MemoryRepository(uow.conn, ctx.for_session(s1["id"]), db.dialect)
                await repo1.save(MemoryEntry(content="First user prompt", type="chat_message", role="user", session_id=s1["id"], turn_index=1))
                await repo1.save(MemoryEntry(content="First assistant answer", type="chat_message", role="assistant", session_id=s1["id"], turn_index=2))
                await repo1.save(MemoryEntry(content="Second user prompt", type="chat_message", role="user", session_id=s1["id"], turn_index=3))
                repo2 = MemoryRepository(uow.conn, ctx.for_session(s2["id"]), db.dialect)
                await repo2.save(MemoryEntry(content="Kubernetes ingress details", type="chat_message", role="user", session_id=s2["id"], turn_index=1))

        assert client.portal is not None
        client.portal.call(_seed_messages)

        # Search by message content & by title
        found_k8s = client.get("/api/sessions?q=ingress").json()
        assert [item["id"] for item in found_k8s] == [s2["id"]]

        found_title = client.get("/api/sessions?q=Checklist").json()
        assert [item["id"] for item in found_title] == [s1["id"]]

        # Export Markdown and JSON
        md_resp = client.get(f"/api/sessions/{s1['id']}/export?format=markdown")
        assert md_resp.status_code == 200
        assert "attachment;" in md_resp.headers["content-disposition"]
        assert "# Release Checklist" in md_resp.text
        assert "First assistant answer" in md_resp.text

        json_resp = client.get(f"/api/sessions/{s1['id']}/export?format=json")
        assert json_resp.status_code == 200
        exported = json_resp.json()
        assert exported["session"]["id"] == s1["id"]
        assert len(exported["messages"]) == 3

        # Edit & Branch from 3rd message
        msgs = client.get(f"/api/sessions/{s1['id']}/messages").json()
        third_id = msgs[2]["id"]
        branch_resp = client.post(
            f"/api/sessions/{s1['id']}/branch",
            json={"from_message_id": third_id, "edited_content": "Updated second prompt", "mode": "edit"},
            headers=headers,
        )
        assert branch_resp.status_code == 201
        branch_data = branch_resp.json()
        assert branch_data["copied_count"] == 2
        assert branch_data["pending_prompt"] == "Updated second prompt"
        branched_msgs = client.get(f"/api/sessions/{branch_data['session']['id']}/messages").json()
        assert [m["content"] for m in branched_msgs] == ["First user prompt", "First assistant answer"]

        # Original session remains completely intact
        assert len(client.get(f"/api/sessions/{s1['id']}/messages").json()) == 3


def test_workspace_explorer_and_audit_logs_security(monkeypatch, tmp_path: Path):
    db_url = _configure_env(monkeypatch, tmp_path)
    command.upgrade(alembic_config(database_url=db_url), "head")
    import multiclaw.server as server

    with TestClient(server.app) as client:
        _login_client(client, "phase4-ws@example.com")
        me_ws = client.get("/api/auth/me").json()
        db = server.app.state.database
        resolver = server.app.state.workspace_resolver

        async def _seed_ws_and_audit():
            async with AuthUnitOfWork(db) as auth_uow:
                user = await auth_uow.users.get_by_id(me_ws["user_id"])
                assert user is not None and user.default_workspace_id is not None
                ctx = TenantContext(user.id, user.default_workspace_id)
            ws_dir = resolver.resolve(ctx, create=True)
            (ws_dir / "src").mkdir(exist_ok=True)
            (ws_dir / "src" / "app.py").write_text("TOKEN = 'sk-secretcanary123456'\nprint('ok')\n", encoding="utf-8")
            (ws_dir / ".env").write_text("API_KEY=should-never-leak\n", encoding="utf-8")
            (ws_dir / ".git").mkdir(exist_ok=True)
            (ws_dir / ".git" / "config").write_text("[core]\n", encoding="utf-8")
            (ws_dir / "bin.dat").write_bytes(b"\x00\x01\x02\x03")

            async with TenantUnitOfWork(db, ctx) as uow:
                await uow.workflow.insert_audit_log(
                    ctx,
                    event_type="tool_permission",
                    status="allowed",
                    tool_name="shell",
                    detail_redacted='{"command": "pytest -q", "token": "sk-hidden123456"}',
                )

        assert client.portal is not None
        client.portal.call(_seed_ws_and_audit)

        tree = client.get("/api/workspace/files").json()["entries"]
        paths = [e["path"] for e in tree]
        assert "src/app.py" in paths
        assert ".env" not in paths
        assert ".git/config" not in paths

        # Preview redacts secrets and blocks .env / traversal / binary
        ok_file = client.get("/api/workspace/file?path=src/app.py")
        assert ok_file.status_code == 200
        assert "sk-secretcanary123456" not in ok_file.json()["content"]
        assert "[REDACTED]" in ok_file.json()["content"]

        assert client.get("/api/workspace/file?path=.env").status_code == 403
        assert client.get("/api/workspace/file?path=../../etc/passwd").status_code == 403
        assert client.get("/api/workspace/file?path=bin.dat").status_code == 415

        logs = client.get("/api/audit-logs?tool_name=shell").json()["audit_logs"]
        assert len(logs) == 1
        assert logs[0]["tool_name"] == "shell"
        assert "sk-hidden123456" not in logs[0]["detail"]


def test_auto_memory_distillation_dedupe_and_api(monkeypatch, tmp_path: Path):
    db_url = _configure_env(monkeypatch, tmp_path)
    command.upgrade(alembic_config(database_url=db_url), "head")
    import multiclaw.server as server

    candidates = extract_memory_candidates(
        "Always use uv run pytest for verification. My preference is concise Chinese summaries. "
        "Here is a secret sk-dontstore123456."
    )
    texts = [c.content for c in candidates]
    assert any("uv run pytest" in t for t in texts)
    assert any("concise Chinese summaries" in t for t in texts)
    assert not any("sk-dontstore123456" in t for t in texts)

    with TestClient(server.app) as client:
        headers = _login_client(client, "phase4-distill@example.com")
        resp1 = client.post(
            "/api/memories/distill",
            json={"text": "Always use uv run pytest before merging PRs. Always prefer type annotations."},
            headers=headers,
        )
        assert resp1.status_code == 200
        assert resp1.json()["count"] == 2

        # Duplicate distillation must be ignored
        resp2 = client.post(
            "/api/memories/distill",
            json={"text": "Always use uv run pytest before merging PRs."},
            headers=headers,
        )
        assert resp2.status_code == 200
        assert resp2.json()["count"] == 0


def test_rich_parsers_and_rag_citations(monkeypatch, tmp_path: Path):
    # Unit parser verification
    html_doc = parse_document_bytes("guide.html", b"<h1>Deploy Guide</h1><p>Use Alembic head cleanly.</p>")
    assert "Deploy Guide" in html_doc.content and "Alembic head" in html_doc.content
    assert html_doc.source_format == "html"

    csv_doc = parse_document_bytes("matrix.csv", b"service,port\napi,15800\nvite,5173\n")
    assert "| service | port |" in csv_doc.content
    assert "| api | 15800 |" in csv_doc.content

    docx_doc = parse_document_bytes("spec.docx", _make_docx_bytes(["Architecture Spec", "Use strict tenant scoping."]))
    assert "Architecture Spec" in docx_doc.content
    assert "strict tenant scoping" in docx_doc.content

    pdf_doc = parse_document_bytes("handbook.pdf", _make_pdf_bytes("MultiClaw Security Baseline"))
    assert "MultiClaw Security Baseline" in pdf_doc.content

    try:
        parse_document_bytes("bad.exe", b"binary")
        raise AssertionError("Expected unsupported extension error")
    except DocumentParseError:
        pass

    db_url = _configure_env(monkeypatch, tmp_path)
    command.upgrade(alembic_config(database_url=db_url), "head")
    import multiclaw.server as server

    with TestClient(server.app) as client:
        headers = _login_client(client, "phase4-rag@example.com")
        me_rag = client.get("/api/auth/me").json()
        col = client.post(
            "/api/knowledge/collections",
            json={"name": "ops-docs", "source_type": "text"},
            headers=headers,
        ).json()

        upload_resp = client.post(
            f"/api/knowledge/collections/{col['id']}/upload",
            files={"file": ("runbook.docx", _make_docx_bytes(["Runbook Title", "Restart trigger scheduler safely via stop_event."]), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            headers=headers,
        )
        assert upload_resp.status_code == 201
        assert upload_resp.json()["source_format"] == "docx"

        search_resp = client.post(
            "/api/knowledge/search",
            json={"query": "Restart trigger scheduler safely", "collection_id": col["id"], "top_k": 3},
            headers=headers,
        )
        assert search_resp.status_code == 200
        body = search_resp.json()
        assert len(body["hits"]) == 1
        assert body["hits"][0]["start_line"] is not None
        assert "runbook.docx:L" in body["hits"][0]["citation_label"]
        assert body["citations"][0]["citation_label"] == body["hits"][0]["citation_label"]

        # Verify knowledge_search tool returns structured citations too
        async def _verify_tool():
            db = server.app.state.database
            async with AuthUnitOfWork(db) as auth_uow:
                user = await auth_uow.users.get_by_id(me_rag["user_id"])
                assert user is not None and user.default_workspace_id is not None
                ctx = TenantContext(user.id, user.default_workspace_id)
            builder = KnowledgeSearchToolBuilder(database=db, context=ctx)
            inv = builder.build(builder.validate({"query": "Restart trigger scheduler safely", "collection_id": col["id"]}))
            res = await inv.execute()
            assert "[1] runbook.docx:L" in res.content
            assert len(res.data["citations"]) == 1

        assert client.portal is not None
        client.portal.call(_verify_tool)
