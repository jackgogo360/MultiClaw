from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import jwt
import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import insert

from multiclaw.cli import alembic_config
from multiclaw.config.settings import DatabaseSettings, LinuxSandboxSettings, SandboxSettings
from multiclaw.governance.permission import PermissionChecker, build_rule_pattern_from_tool_call
from multiclaw.governance.sandbox.container import ContainerSandboxBackend
from multiclaw.governance.sandbox.manager import SandboxManager
from multiclaw.governance.sandbox.models import SandboxEnvironment, SandboxExecRequest, SandboxProfilePolicy
from multiclaw.governance.sandbox.proxy import AllowlistEgressProxy
from multiclaw.storage import Database
from multiclaw.storage.repositories.permissions import PermissionRuleRecord
from multiclaw.storage.schema import agent_runs, approval_requests, tool_executions
from multiclaw.storage.uow import AuthUnitOfWork, TenantUnitOfWork
from multiclaw.tenancy import TenantContext

TEST_JWT_SIGNING_KEY = "governance-m4-jwt-key-1234567890"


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


def test_permission_checker_rules_and_immutable_safety_floor(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"

    allow_pytest = PermissionRuleRecord(
        rule_id="r-allow-pytest",
        tenant_id="t1",
        workspace_id="w1",
        session_id=None,
        tool_name="shell",
        pattern={"executable": "pytest", "prefix": ["pytest"]},
        effect="allow",
        priority=100,
        created_at=1,
    )
    deny_rm = PermissionRuleRecord(
        rule_id="r-deny-rm",
        tenant_id="t1",
        workspace_id="w1",
        session_id=None,
        tool_name="shell",
        pattern={"executable": "rm"},
        effect="deny",
        priority=200,
        created_at=1,
    )
    allow_docs_write = PermissionRuleRecord(
        rule_id="r-allow-docs",
        tenant_id="t1",
        workspace_id="w1",
        session_id=None,
        tool_name="write_file",
        pattern={"path_glob": "*.md"},
        effect="allow",
        priority=100,
        created_at=1,
    )
    allow_env_attempt = PermissionRuleRecord(
        rule_id="r-allow-all-files",
        tenant_id="t1",
        workspace_id="w1",
        session_id=None,
        tool_name="write_file",
        pattern={"path_glob": "*"},
        effect="allow",
        priority=100,
        created_at=1,
    )
    allow_github = PermissionRuleRecord(
        rule_id="r-allow-gh",
        tenant_id="t1",
        workspace_id="w1",
        session_id=None,
        tool_name="web_fetch",
        pattern={"domain": "*.github.com"},
        effect="allow",
        priority=100,
        created_at=1,
    )

    checker = PermissionChecker(
        guarded_tools={"shell", "write_file"},
        static_rules=[allow_pytest, deny_rm, allow_docs_write, allow_env_attempt, allow_github],
    )

    async def _checks():
        d1 = await checker.check("shell", {"command": "pytest -q"}, ws)
        assert d1.allow is True and d1.requires_approval is False

        # Shell metacharacters must never auto-allow from prefix rule.
        d2 = await checker.check("shell", {"command": "pytest -q; rm -rf /"}, ws)
        assert d2.requires_approval is True

        # Explicit deny blocks execution cleanly.
        d3 = await checker.check("shell", {"command": "rm -f foo"}, ws)
        assert d3.allow is False and d3.requires_approval is False

        # Workspace-relative glob allows README.md but NEVER .env or .git or outside path.
        d4 = await checker.check("write_file", {"file_path": "README.md"}, ws)
        assert d4.allow is True and d4.requires_approval is False

        d5 = await checker.check("write_file", {"file_path": ".env"}, ws)
        assert d5.requires_approval is True

        d6 = await checker.check("write_file", {"file_path": ".git/config"}, ws)
        assert d6.requires_approval is True

        d7 = await checker.check("write_file", {"file_path": str(outside)}, ws)
        assert d7.requires_approval is True and d7.approved_roots

        # Web fetch domain wildcard
        d8 = await checker.check("web_fetch", {"url": "https://api.github.com/repos"}, ws)
        assert d8.allow is True and d8.requires_approval is False

    asyncio.run(_checks())

    # Floor guard on pattern extraction
    assert build_rule_pattern_from_tool_call("write_file", {"file_path": ".env"}, ws) is None
    assert build_rule_pattern_from_tool_call("shell", {"command": "pytest tests/"}, ws) == {
        "executable": "pytest",
        "prefix": ["pytest", "tests/"],
    }


def test_approvals_remember_scope_and_permission_rules_api(migrated_env):
    database, _ = migrated_env
    tenant_id, workspace_id, token = asyncio.run(_seed_user(database, "perm@example.com"))
    run_id = str(uuid4())
    approval_id = str(uuid4())
    execution_id = str(uuid4())
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    async def _seed_pending_approval() -> str:
        ctx = TenantContext(tenant_id=tenant_id, workspace_id=workspace_id)
        async with TenantUnitOfWork(database, ctx) as uow:
            sess = await uow.sessions.create("Approval Session")
            session_id = sess.id
            await uow.conn.execute(
                insert(agent_runs).values(
                    run_id=run_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    run_status="awaiting_user",
                    fencing_token=1,
                    version=1,
                    created_at=now_ms,
                    updated_at=now_ms,
                )
            )
            await uow.conn.execute(
                insert(approval_requests).values(
                    approval_id=approval_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    run_id=run_id,
                    tool_call_id="call_shell_1",
                    approval_status="awaiting_user",
                    requested_at=now_ms,
                    expires_at=now_ms + 600_000,
                    version=1,
                )
            )
            await uow.conn.execute(
                insert(tool_executions).values(
                    execution_id=execution_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    run_id=run_id,
                    approval_id=approval_id,
                    tool_call_id="call_shell_1",
                    tool_name="shell",
                    tool_kind="native",
                    execution_status="executing",
                    recovery_strategy="manual_uncertain",
                    input_payload_json=json.dumps({"command": "pytest -q"}),
                    input_hash="c" * 64,
                    schema_version=1,
                    version=1,
                    created_at=now_ms,
                    updated_at=now_ms,
                )
            )
            return session_id

    session_id = asyncio.run(_seed_pending_approval())
    import multiclaw.server as server_module

    with TestClient(server_module.app) as client:
        client.cookies.set("token", token)
        client.cookies.set("csrf_token", "csrf-perm")
        headers = {"Origin": "http://testserver", "X-CSRF-Token": "csrf-perm"}

        decision = client.post(
            f"/api/approvals/{approval_id}/decision",
            headers=headers,
            json={"approved": True, "version": 1, "remember_scope": "session"},
        )
        assert decision.status_code == 200
        remembered_id = decision.json()["remembered_rule_id"]
        assert remembered_id

        rules = client.get(f"/api/permission-rules?session_id={session_id}").json()["rules"]
        assert any(r["rule_id"] == remembered_id and r["scope"] == "session" for r in rules)

        custom = client.post(
            "/api/permission-rules",
            headers=headers,
            json={
                "tool_name": "web_fetch",
                "pattern": {"domain": "docs.python.org"},
                "effect": "allow",
                "priority": 150,
            },
        )
        assert custom.status_code == 201
        custom_id = custom.json()["rule_id"]

        deleted = client.delete(f"/api/permission-rules/{custom_id}", headers=headers)
        assert deleted.status_code == 200


def test_container_sandbox_backend_probe_and_launch_spec(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".git").mkdir()
    (ws / ".env").write_text("SECRET=1", encoding="utf-8")
    priv = tmp_path / "priv"
    priv.mkdir()

    fake_docker = tmp_path / "docker"
    fake_docker.write_text("#!/bin/sh\n", encoding="utf-8")

    def fake_run(cmd, **kwargs):
        if "info" in cmd:
            return SimpleNamespace(returncode=0, stdout="27.0.0\n", stderr="")
        if "image" in cmd:
            return SimpleNamespace(returncode=0, stdout="[]\n", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="unexpected")

    backend = ContainerSandboxBackend(
        binary=fake_docker,
        image="python:3.12-slim",
        network_mode="allowlist",
        proxy_url_provider=lambda: "http://127.0.0.1:44444",
        subprocess_run=fake_run,
    )
    policy = SandboxProfilePolicy(
        name="shell_rw",
        profile_kind="shell",
        workspace_mode="rw",
        network_mode="disabled",
        allow_subprocesses=True,
        entrypoints=(Path("/bin/sh"),),
    )
    probe = backend.probe(ws, (policy,))
    assert probe.available is True
    assert probe.capabilities["network_denied"] is True

    spec = backend.build_launch_spec(
        SandboxExecRequest(
            tool_name="shell",
            profile_name="shell_rw",
            mode="shell_string",
            command="echo hi",
            workspace_root=ws,
            cwd=ws,
            timeout_seconds=10.0,
        ),
        policy,
        SandboxEnvironment(env={"PATH": "/usr/bin"}, private_root=priv, home=priv, tmp=priv),
    )
    assert spec.executable == str(fake_docker)
    assert "--read-only" in spec.args
    assert "--cap-drop=ALL" in spec.args
    assert "--security-opt=no-new-privileges:true" in spec.args
    assert any(arg.endswith(":/workspace/.git:ro") for arg in spec.args)
    assert any(arg == "/dev/null:/workspace/.env:ro" for arg in spec.args)
    assert "HTTP_PROXY=http://host.docker.internal:44444" in spec.args


def test_allowlist_egress_proxy_blocks_disallowed_and_private_ips(tmp_path: Path):
    audit_events: list[dict[str, object]] = []
    proxy = AllowlistEgressProxy(
        allowed_domains=["api.github.com", "*.python.org"],
        audit_callback=audit_events.append,
    )
    assert proxy.is_domain_allowed("api.github.com") is True
    assert proxy.is_domain_allowed("docs.python.org") is True
    assert proxy.is_domain_allowed("evil.com") is False

    # Verify localhost / SSRF is blocked even if explicitly listed in allowlist!
    ssrf_proxy = AllowlistEgressProxy(allowed_domains=["localhost", "127.0.0.1"])

    async def _run_proxy_checks():
        allowed, _, reason = await ssrf_proxy.validate_target("127.0.0.1", 80)
        assert allowed is False
        assert "loopback" in reason.lower() or "private" in reason.lower() or "blocked" in reason.lower()

        url = await proxy.start()
        try:
            async with httpx.AsyncClient(proxy=url, timeout=5.0) as client:
                blocked_resp = await client.get("http://evil.example.com/")
                assert blocked_resp.status_code == 403
        finally:
            await proxy.stop()

    asyncio.run(_run_proxy_checks())
    assert any(ev["decision"] == "deny" and ev["target"] == "evil.example.com" for ev in audit_events)

    # Verify SandboxManager cleanly starts & stops allowlist proxy in background
    manager = SandboxManager.create(
        settings=SandboxSettings(
            mode="auto",
            backend_probe_on_startup=False,
            network_mode="allowlist",
            allowed_egress_domains=["api.github.com"],
            linux=LinuxSandboxSettings(backend="nsjail"),
        ),
        debug=False,
        workspace_root=tmp_path,
        platform_name="Linux",
    )
    manager.initialize()
    assert manager._egress_proxy is not None and manager._egress_proxy.proxy_url is not None
    manager.close()
