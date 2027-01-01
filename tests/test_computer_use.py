from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
from types import SimpleNamespace
from uuid import uuid4

from alembic import command
from fastapi.testclient import TestClient
import jwt
import pytest

from multiclaw.api.chat import encode_scoped_event
from multiclaw.cli import alembic_config
from multiclaw.computer import (
    ALLOWED_DESKTOP_ACTIONS,
    ALLOWED_DESKTOP_APPS,
    BrowserDriverSnapshot,
    BrowserElementInfo,
    BrowserUrlPolicy,
    ComputerActionLimitError,
    ComputerArtifactStore,
    ComputerPolicyError,
    ComputerSessionLimitError,
    ComputerSessionManager,
    DesktopRuntime,
    build_desktop_container_spec,
)
from multiclaw.computer.models import UNTRUSTED_PAGE_NOTICE, computer_execution_context
from multiclaw.config.settings import ComputerUseSettings, DatabaseSettings, SecretSettings, Settings
from multiclaw.events import EventBus, EventRouter, ScopedEvent
from multiclaw.governance.permission import PermissionChecker, build_rule_pattern_from_tool_call
from multiclaw.runtime.factory import RuntimeFactory
from multiclaw.runtime.pool import RuntimePool
from multiclaw.secrets.envelope import EnvelopeFields, SecretEnvelopeService
from multiclaw.secrets.keyring import DeploymentKeyring
from multiclaw.secrets.resolver import SecretResolver
from multiclaw.storage import Database
from multiclaw.storage.repositories.permissions import PermissionRuleRecord
from multiclaw.storage.uow import AuthUnitOfWork, TenantUnitOfWork
from multiclaw.tenancy import TenantContext, WorkspaceResolver
from multiclaw.tools.browser import build_browser_tools
from multiclaw.tools.computer import build_desktop_tools
from multiclaw.workflow.coordinator import WorkflowCoordinator
from multiclaw.workflow.models import RecoveryAction, RecoveryStrategy

TEST_JWT_SIGNING_KEY = "computer-use-test-jwt-signing-key-1234567890"

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
    b"\x00\x00\x00\rIDATx\xdac\xfc\xcf\xf0\xbf\x1e\x00\x06\x83\x02\x7f\x94\x95\xd7\x90"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _sqlite_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'computer-use.db'}"


def _keyring_payload() -> str:
    return __import__("base64").b64encode(
        json.dumps(
            {
                "active_key_version": 1,
                "keys": {"1": __import__("base64").b64encode(bytes(range(32))).decode("ascii")},
            }
        ).encode("utf-8")
    ).decode("ascii")


def _install_fake_dns(monkeypatch: pytest.MonkeyPatch, mapping: dict[str, list[str]]) -> None:
    def fake_getaddrinfo(host: str, port: int | None, *args, **kwargs):
        if host not in mapping:
            raise socket.gaierror(f"unknown {host}")
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port or 0))
            for ip in mapping[host]
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


class FakeBrowserDriver:
    def __init__(self) -> None:
        self.started = False
        self.closed = False
        self.current_url = ""
        self.typed: list[tuple[str | None, str | None, str, bool, bool]] = []
        self.clicked: list[tuple[str | None, str | None, str]] = []
        self.url_policy: BrowserUrlPolicy | None = None
        self.echo_secret_in_dom = False

    async def start(
        self,
        *,
        viewport_width: int,
        viewport_height: int,
        url_policy: BrowserUrlPolicy,
        executable_path: str | None = None,
        allow_downloads: bool = True,
        on_download=None,
    ) -> None:
        self.started = True
        self.url_policy = url_policy

    def _make_snapshot(self, *, text: str = "Sign in form") -> BrowserDriverSnapshot:
        return BrowserDriverSnapshot(
            url=self.current_url or "https://app.example.com/login",
            title="Example Login",
            text=text,
            elements=(
                BrowserElementInfo(
                    ref="e1",
                    role="textbox",
                    name="Username",
                    selector='[data-mc-ref="e1"]',
                    value="alice",
                ),
                BrowserElementInfo(
                    ref="e2",
                    role="password",
                    name="Password",
                    selector='[data-mc-ref="e2"]',
                    value="",
                    masked=True,
                ),
                BrowserElementInfo(
                    ref="e3",
                    role="button",
                    name="Submit",
                    selector='[data-mc-ref="e3"]',
                ),
            ),
            screenshot_png=PNG_BYTES + bytes([len(self.typed) + len(self.clicked) + 1]),
            width=1280,
            height=800,
        )

    async def goto(self, url: str) -> BrowserDriverSnapshot:
        assert self.url_policy is not None
        self.current_url = self.url_policy.validate_http_url(url)
        return self._make_snapshot(text="Loaded app.example.com login")

    async def snapshot(self) -> BrowserDriverSnapshot:
        return self._make_snapshot(text="Current DOM tree")

    async def click(self, *, element_ref: str | None = None, selector: str | None = None, button: str = "left") -> BrowserDriverSnapshot:
        self.clicked.append((element_ref, selector, button))
        return self._make_snapshot(text=f"Clicked {element_ref or selector}")

    async def type_text(
        self,
        *,
        element_ref: str | None = None,
        selector: str | None = None,
        text: str,
        submit: bool = False,
        secret_mask: bool = False,
    ) -> BrowserDriverSnapshot:
        self.typed.append((element_ref, selector, text, submit, secret_mask))
        dom_text = f"Echoed secret={text} on screen" if self.echo_secret_in_dom else "Typed field ok"
        return self._make_snapshot(text=dom_text)

    async def scroll(self, *, direction: str = "down", amount: int = 500) -> BrowserDriverSnapshot:
        return self._make_snapshot(text=f"Scrolled {direction} {amount}")

    async def wait(self, *, timeout_ms: int = 1000, selector: str | None = None) -> BrowserDriverSnapshot:
        return self._make_snapshot(text=f"Waited {timeout_ms}")

    async def close(self) -> None:
        self.closed = True


class FakeDesktopBackend:
    def __init__(self) -> None:
        self.started = False
        self.closed = False
        self.commands: list[dict] = []

    async def start(self) -> None:
        self.started = True

    async def screenshot(self) -> tuple[bytes, int, int, str]:
        return PNG_BYTES + b"\x01", 1280, 800, "Desktop Terminal"

    async def perform_action(self, command: dict) -> tuple[bytes, int, int, str]:
        self.commands.append(command)
        return PNG_BYTES + bytes([len(self.commands) + 2]), 1280, 800, "App Window"

    async def close(self) -> None:
        self.closed = True


async def _create_database(tmp_path: Path) -> Database:
    url = _sqlite_url(tmp_path)
    await asyncio.to_thread(command.upgrade, alembic_config(database_url=url), "head")
    return Database.create(DatabaseSettings(driver="sqlite", url=url))


async def _seed_user(database: Database, email: str) -> tuple[str, str, str]:
    async with AuthUnitOfWork(database) as uow:
        user = await uow.users.create_user_with_default_workspace(email)
        assert user.default_workspace_id is not None
    now = int(datetime.now(timezone.utc).timestamp())
    token = jwt.encode(
        {
            "sub": user.id,
            "email": email,
            "auth_epoch": user.auth_epoch,
            "aud": "multiclaw-api",
            "iat": now,
            "exp": now + 3600,
        },
        TEST_JWT_SIGNING_KEY,
        algorithm="HS256",
    )
    return user.id, user.default_workspace_id, token


def test_computer_use_settings_defaults(tmp_path: Path) -> None:
    settings = Settings(_config_file=str(tmp_path / "absent.toml"))
    cu = settings.tools.computer_use
    assert cu.enabled is False
    assert cu.mode == "browser"
    assert cu.desktop_enabled is False
    assert cu.backend == "container"
    assert cu.max_sessions_per_tenant == 2
    assert cu.max_actions_per_run == 40
    assert cu.max_live_screenshots_in_context == 3
    assert cu.blocked_domains == ["169.254.169.254", "localhost", "*.local"]


def test_artifact_store_safety_and_quota(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    store = ComputerArtifactStore(ws, max_artifact_bytes=1024 * 1024, max_download_bytes=1024)

    saved = store.save_screenshot(PNG_BYTES + b"\x11", width=1280, height=800)
    assert saved.rel_path.startswith(".multiclaw/computer-use/screenshots/")
    assert store.read_screenshot(saved.rel_path, expected_sha256=saved.sha256).startswith(PNG_BYTES)

    with pytest.raises(ComputerPolicyError):
        store.save_screenshot(b"not-a-png", width=1280, height=800)

    # Traversal filename sanitized in downloads, over-limit rejected.
    dl = store.save_download("../../evil?.txt", b"hello")
    assert "/" not in Path(dl.rel_path).name
    assert ".." not in Path(dl.rel_path).name
    with pytest.raises(ComputerPolicyError):
        store.save_download("big.bin", b"x" * 2048)

    # Symlink screenshot directory must fail closed.
    bad_ws = tmp_path / "bad_ws"
    (bad_ws / ".multiclaw" / "computer-use").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, bad_ws / ".multiclaw" / "computer-use" / "screenshots")
    bad_store = ComputerArtifactStore(bad_ws)
    with pytest.raises(ComputerPolicyError):
        bad_store.save_screenshot(PNG_BYTES, width=100, height=100)


def test_url_policy_and_startup_ssrf_self_probe(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install_fake_dns(
        monkeypatch,
        {
            "app.example.com": ["93.184.216.34"],
            "sub.internal.local": ["93.184.216.34"],
            "localhost": ["127.0.0.1"],
            "127.0.0.1": ["127.0.0.1"],
            "169.254.169.254": ["169.254.169.254"],
            "10.0.0.5": ["10.0.0.5"],
        },
    )
    policy = BrowserUrlPolicy(
        allowed_domains=["*.example.com"],
        blocked_domains=["169.254.169.254", "localhost", "*.local"],
        allow_private_networks=False,
    )
    assert policy.validate_http_url("https://app.example.com/path") == "https://app.example.com/path"
    assert policy.validate_ws_url("wss://app.example.com/socket") == "wss://app.example.com/socket"

    for bad in (
        "http://127.0.0.1/admin",
        "http://localhost:8000/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://sub.internal.local/",
        "https://evil.org/",
    ):
        with pytest.raises(ComputerPolicyError):
            policy.validate_http_url(bad)

    with pytest.raises(ComputerPolicyError):
        policy.validate_ws_url("ws://127.0.0.1:9000/ws")
    with pytest.raises(ComputerPolicyError):
        policy.validate_ws_url("wss://169.254.169.254/ws")

    # Startup self-probe in RuntimeFactory succeeds normally and fails closed if SSRF check fails.
    settings = Settings(
        _config_file="/nonexistent",
        tools={"computer_use": {"enabled": True}},
        governance={"sandbox": {"mode": "auto"}},
    )
    manager = ComputerSessionManager(settings, browser_driver_factory=FakeBrowserDriver)
    status = manager.probe_startup()
    assert status.ssrf_probe_ok is True
    assert status.browser_ready is True

    monkeypatch.setattr(BrowserUrlPolicy, "validate_http_url", lambda self, u: u)
    with pytest.raises(ComputerPolicyError):
        manager.probe_startup()


@pytest.mark.asyncio
async def test_browser_tools_vault_secret_ref_zeroizes_and_redacts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_fake_dns(monkeypatch, {"app.example.com": ["93.184.216.34"]})
    monkeypatch.setenv("MULTICLAW_AUTH_JWT_SIGNING_KEY", TEST_JWT_SIGNING_KEY)
    database = await _create_database(tmp_path)
    try:
        user_id, ws_id, _token = await _seed_user(database, "vault-cu@example.com")
        ctx = TenantContext(tenant_id=user_id, workspace_id=ws_id).for_run("sess-cu", "run-cu")
        ws_root = tmp_path / "ws"
        ws_root.mkdir()

        keyring = DeploymentKeyring.load(
            SecretSettings(),
            environ={"MULTICLAW_SECRETS_KEYRING_B64": _keyring_payload()},
        )
        envelope = SecretEnvelopeService(keyring)
        secret_id = str(uuid4())
        canary = "super-secret-canary-password-999"
        async with TenantUnitOfWork(database, ctx) as uow:
            await uow.secrets.put_encrypted(
                secret_id=secret_id,
                provider_kind="browser",
                provider_name="example",
                secret_name="login_pass",
                record=envelope.encrypt(
                    canary.encode("utf-8"),
                    EnvelopeFields(
                        tenant_id=ctx.tenant_id,
                        workspace_id=None,
                        secret_id=secret_id,
                        provider_kind="browser",
                        provider_name="example",
                        secret_name="login_pass",
                    ),
                ),
            )
        resolver = SecretResolver(
            database=database,
            settings=SecretSettings(allow_platform_fallback=False),
            keyring=keyring,
            envelope=envelope,
        )

        driver = FakeBrowserDriver()
        driver.echo_secret_in_dom = True
        settings = Settings(_config_file="/nonexistent", tools={"computer_use": {"enabled": True}})
        router = EventRouter()
        published: list[ScopedEvent] = []
        from multiclaw.events import EventScope
        router.subscribe(EventScope.from_context(ctx), lambda evt: asyncio.sleep(0, result=published.append(evt)))

        mgr = ComputerSessionManager(settings, browser_driver_factory=lambda: driver)
        tools_by_name = {
            b.name: b
            for b in build_browser_tools(
                session_manager=mgr,
                workspace_root=ws_root,
                default_context=ctx,
                event_router=router,
                secret_resolver=resolver,
            )
        }

        with computer_execution_context(ctx):
            r_open = await tools_by_name["browser_open"].build(tools_by_name["browser_open"].validate({"url": "https://app.example.com/login"})).execute()
            assert r_open.status.value == "success"
            assert "[UNTRUSTED_PAGE_CONTENT]" in r_open.content
            assert "image_ref" in r_open.data

            r_snap = await tools_by_name["browser_snapshot"].build(tools_by_name["browser_snapshot"].validate({})).execute()
            assert "[e1]" in r_snap.content and "[e2]" in r_snap.content

            r_type = await tools_by_name["browser_type"].build(
                tools_by_name["browser_type"].validate({"element_ref": "e2", "secret_ref": "browser:example:login_pass", "submit": True})
            ).execute()
            assert r_type.status.value == "success"
            assert canary not in r_type.content
            assert canary not in json.dumps(r_type.data)
            assert driver.typed[-1] == ("e2", None, canary, True, True)

            r_click = await tools_by_name["browser_click"].build(tools_by_name["browser_click"].validate({"element_ref": "e3"})).execute()
            assert r_click.status.value == "success"
            r_scroll = await tools_by_name["browser_scroll"].build(tools_by_name["browser_scroll"].validate({"direction": "down", "amount": 300})).execute()
            assert r_scroll.status.value == "success"
            r_wait = await tools_by_name["browser_wait"].build(tools_by_name["browser_wait"].validate({"timeout_ms": 100})).execute()
            assert r_wait.status.value == "success"

        # SSE computer.frame must carry metadata & screenshot URL without plaintext secrets or base64 blobs.
        assert len(published) >= 3
        sse_text = encode_scoped_event(published[-1])
        assert '"type":"data-computer-frame"' in sse_text.replace(" ", "")
        assert canary not in sse_text
        assert "base64" not in sse_text

        with computer_execution_context(ctx):
            r_close = await tools_by_name["browser_close"].build(tools_by_name["browser_close"].validate({})).execute()
            assert r_close.status.value == "success"
        assert driver.closed is True
        await mgr.close_all()
    finally:
        await database.dispose()


def test_desktop_container_spec_hardened_and_validation(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / ".git").mkdir(parents=True)
    (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
    settings = ComputerUseSettings(enabled=True, desktop_enabled=True, viewport_width=1280, viewport_height=800)

    spec = build_desktop_container_spec(
        workspace_root=ws,
        settings=settings,
        container_name="multiclaw-cu-test",
        docker_binary="/usr/bin/docker",
    )
    joined = " ".join(spec.args)
    assert "--read-only" in spec.args
    assert "--cap-drop=ALL" in spec.args
    assert "--security-opt=no-new-privileges:true" in spec.args
    assert "--network=none" in spec.args
    assert "--pids-limit" in spec.args
    assert f"{ws.resolve() / '.git'}:/workspace/.git:ro" in joined
    assert "/dev/null:/workspace/.env:ro" in joined
    assert "bash" not in ALLOWED_DESKTOP_APPS
    assert "left_click" in ALLOWED_DESKTOP_ACTIONS

    backend = FakeDesktopBackend()
    desktop = DesktopRuntime(
        artifacts=ComputerArtifactStore(ws),
        settings=settings,
        container_name="cu-test",
        backend=backend,
    )

    async def _run():
        obs = await desktop.screenshot()
        assert obs.artifact.width == 1280
        obs2 = await desktop.perform_action(action="left_click", x=100, y=200)
        assert "left_click(100,200)" in obs2.format_tool_output()
        with pytest.raises(ComputerPolicyError):
            await desktop.perform_action(action="left_click", x=9999, y=10)
        with pytest.raises(ComputerPolicyError):
            await desktop.perform_action(action="open_app", app="bash")
        with pytest.raises(ComputerPolicyError):
            await desktop.perform_action(action="key", key="Return; rm -rf /")
        await desktop.close()

    asyncio.run(_run())
    assert backend.closed is True


@pytest.mark.asyncio
async def test_session_and_action_limits_and_vision_tool_gating(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_fake_dns(monkeypatch, {"app.example.com": ["93.184.216.34"]})
    ws = tmp_path / "ws"
    ws.mkdir()
    (tmp_path / "roots").mkdir()

    # 1) Tool registration gating: disabled vs browser-only (non-vision) vs desktop (with vision)
    disabled_factory = RuntimeFactory(
        settings=Settings(_config_file="/nonexistent", tools={"computer_use": {"enabled": False}}),
        database=SimpleNamespace(),
        workspace_resolver=WorkspaceResolver(tmp_path / "roots"),
        sandbox_controller_factory=lambda _r, _b: SimpleNamespace(
            initialize=lambda: None,
            is_profile_ready=lambda _p: False,
            record_blocked_capability=lambda *_a: None,
            finalize_readiness=lambda: SimpleNamespace(ready=True, profiles={}),
        ),
    )
    reg_off = disabled_factory._build_registry(ws, EventBus(), disabled_factory._sandbox_controller_factory(ws, EventBus()))
    assert not any(b.name.startswith("browser_") or b.name.startswith("computer_") for b in reg_off.list_all())

    no_vision_factory = RuntimeFactory(
        settings=Settings(
            _config_file="/nonexistent",
            llm={"capability_tags": {"deepseek-chat": ["text", "function_calling"]}},
            tools={"computer_use": {"enabled": True, "desktop_enabled": True}},
        ),
        database=SimpleNamespace(),
        workspace_resolver=WorkspaceResolver(tmp_path / "roots"),
        sandbox_controller_factory=disabled_factory._sandbox_controller_factory,
    )
    reg_browser_only = no_vision_factory._build_registry(ws, EventBus(), no_vision_factory._sandbox_controller_factory(ws, EventBus()))
    names_no_vis = {b.name for b in reg_browser_only.list_all()}
    assert {"browser_open", "browser_snapshot", "browser_click", "browser_type", "browser_scroll", "browser_wait", "browser_close"} <= names_no_vis
    assert "computer_screenshot" not in names_no_vis
    assert "computer_action" not in names_no_vis

    vision_factory = RuntimeFactory(
        settings=Settings(
            _config_file="/nonexistent",
            llm={"capability_tags": {"gpt-4o-mini": ["text", "vision"]}},
            tools={"computer_use": {"enabled": True, "desktop_enabled": True}},
        ),
        database=SimpleNamespace(),
        workspace_resolver=WorkspaceResolver(tmp_path / "roots"),
        sandbox_controller_factory=disabled_factory._sandbox_controller_factory,
    )
    reg_with_vis = vision_factory._build_registry(ws, EventBus(), vision_factory._sandbox_controller_factory(ws, EventBus()))
    names_vis = {b.name for b in reg_with_vis.list_all()}
    assert {"computer_screenshot", "computer_action"} <= names_vis

    # 2) Action limit (max_actions_per_run=2) & session cap (max_sessions_per_tenant=2)
    cap_settings = Settings(
        _config_file="/nonexistent",
        tools={
            "computer_use": {
                "enabled": True,
                "desktop_enabled": True,
                "max_sessions_per_tenant": 2,
                "max_actions_per_run": 2,
            }
        },
    )
    mgr = ComputerSessionManager(
        cap_settings,
        browser_driver_factory=FakeBrowserDriver,
        desktop_backend_factory=lambda *_a: FakeDesktopBackend(),
    )
    c1 = TenantContext(tenant_id="t1", workspace_id="w1", session_id="s1", run_id="r1")
    c2 = TenantContext(tenant_id="t1", workspace_id="w1", session_id="s2", run_id="r1")
    c3 = TenantContext(tenant_id="t1", workspace_id="w1", session_id="s3", run_id="r1")

    await mgr.acquire_browser(c1, workspace_root=ws)
    await mgr.check_and_increment_action(c1, action="a1")
    await mgr.check_and_increment_action(c1, action="a2")
    with pytest.raises(ComputerActionLimitError):
        await mgr.check_and_increment_action(c1, action="a3")

    await mgr.acquire_browser(c2, workspace_root=ws)
    with pytest.raises(ComputerSessionLimitError):
        await mgr.acquire_browser(c3, workspace_root=ws)
    await mgr.close_all()


@pytest.mark.asyncio
async def test_permission_floor_and_crash_recovery_manual_uncertain(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    checker = PermissionChecker(
        guarded_tools={"browser_open", "browser_click", "browser_type", "browser_scroll", "browser_close", "computer_action"},
        static_rules=[
            PermissionRuleRecord(
                rule_id="allow-all-browser-type",
                tenant_id="t1",
                workspace_id="w1",
                session_id=None,
                tool_name="browser_type",
                pattern={},
                effect="allow",
                priority=100,
                created_at=1,
            ),
            PermissionRuleRecord(
                rule_id="allow-example-open",
                tenant_id="t1",
                workspace_id="w1",
                session_id=None,
                tool_name="browser_open",
                pattern={"domain": "*.example.com"},
                effect="allow",
                priority=100,
                created_at=1,
            ),
        ],
    )
    d_open = await checker.check("browser_open", {"url": "https://app.example.com"}, ws)
    assert d_open.requires_approval is False
    d_other = await checker.check("browser_open", {"url": "https://other.org"}, ws)
    assert d_other.requires_approval is True
    # Protected floor: secret_ref NEVER bypassed by allow rules or remembered as pattern!
    d_secret = await checker.check("browser_type", {"element_ref": "e2", "secret_ref": "browser:ex:pw"}, ws)
    assert d_secret.requires_approval is True
    assert build_rule_pattern_from_tool_call("browser_type", {"element_ref": "e2", "secret_ref": "browser:ex:pw"}, ws) is None

    # RecoveryStrategy contract for Computer Use tools
    mgr = ComputerSessionManager(Settings(_config_file="/nonexistent", tools={"computer_use": {"enabled": True}}))
    browser_tools = {b.name: b for b in build_browser_tools(session_manager=mgr, workspace_root=ws)}
    desktop_tools = {b.name: b for b in build_desktop_tools(session_manager=mgr, workspace_root=ws)}
    assert browser_tools["browser_snapshot"].recovery_strategy is RecoveryStrategy.READ_ONLY_REPLAY
    assert browser_tools["browser_wait"].recovery_strategy is RecoveryStrategy.READ_ONLY_REPLAY
    assert desktop_tools["computer_screenshot"].recovery_strategy is RecoveryStrategy.READ_ONLY_REPLAY
    for mutating in ("browser_open", "browser_click", "browser_type", "browser_scroll", "browser_close"):
        assert browser_tools[mutating].recovery_strategy is RecoveryStrategy.MANUAL_UNCERTAIN
    assert desktop_tools["computer_action"].recovery_strategy is RecoveryStrategy.MANUAL_UNCERTAIN

    # Dispatched mutating click in DB workflow MUST recover as MARK_MANUAL_UNCERTAIN (never replayed!).
    db = await _create_database(tmp_path)
    try:
        tid, wid, _ = await _seed_user(db, "recovery-cu@example.com")
        ctx = TenantContext(tenant_id=tid, workspace_id=wid)
        async with TenantUnitOfWork(db, ctx) as uow:
            sess = await uow.sessions.create(title="Recovery")
        run_ctx = ctx.for_run(sess.id, str(uuid4()))
        from sqlalchemy import update
        from multiclaw.storage.schema import agent_runs
        from multiclaw.workflow.models import CheckpointPhase, ExecutionStatus
        from multiclaw.workflow.recovery import RecoveryService

        coord = WorkflowCoordinator(db, settings=Settings(_config_file="/nonexistent"))
        lease = await coord.start_run_with_checkpoint(run_ctx, "rt-1")
        exec_id = str(uuid4())
        payload_json = '{"element_ref":"e3"}'
        input_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        created = await coord.create_execution(
            lease,
            execution_id=exec_id,
            approval_id=None,
            tool_call_id="call-click-1",
            tool_name="browser_click",
            tool_kind="native",
            recovery_strategy=RecoveryStrategy.MANUAL_UNCERTAIN,
            idempotency_key=None,
            input_payload_json=payload_json,
            input_hash=input_hash,
            status=ExecutionStatus.NOT_STARTED,
        )
        assert created is not None
        await coord.transition_execution(
            lease,
            exec_id,
            expected_status=ExecutionStatus.NOT_STARTED,
            expected_version=created.version,
            target=ExecutionStatus.EXECUTING,
        )
        await coord.checkpoint(
            lease,
            CheckpointPhase.EXECUTION_DISPATCHING,
            {
                "run_id": run_ctx.run_id,
                "execution_id": exec_id,
                "tool_call_id": "call-click-1",
                "recovery_strategy": RecoveryStrategy.MANUAL_UNCERTAIN.value,
                "input_hash": input_hash,
                "input_ref": f"tool_execution:{exec_id}:input_payload_json",
                "idempotency_key": None,
                "dispatch_cursor": "cursor-1",
                "cursor": "cursor-1",
            },
            execution_id=exec_id,
            execution_expected_status=ExecutionStatus.EXECUTING,
            execution_expected_version=created.version + 1,
        )

        async with db.write_transaction() as conn:
            await conn.execute(
                update(agent_runs)
                .where(agent_runs.c.run_id == run_ctx.run_id)
                .values(lease_expires_at=0)
            )

        outcome = await RecoveryService(db, settings=Settings(_config_file="/nonexistent")).recover(
            run_ctx,
            "rt-2",
        )
        assert outcome.action is RecoveryAction.MARK_MANUAL_UNCERTAIN
    finally:
        await db.dispose()
        await mgr.close_all()


def test_computer_control_api_cross_tenant_isolation_csrf_and_session_delete(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import multiclaw.server as server

    _install_fake_dns(monkeypatch, {"app.example.com": ["93.184.216.34"]})
    monkeypatch.setenv("MULTICLAW_DATABASE__DRIVER", "sqlite")
    monkeypatch.setenv("MULTICLAW_DATABASE__PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("MULTICLAW_DATABASE__URL", _sqlite_url(tmp_path))
    monkeypatch.setenv("MULTICLAW_WORKSPACE__ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv("MULTICLAW_MCP__ENABLED", "false")
    monkeypatch.setenv("MULTICLAW_SKILL__ENABLED", "false")
    monkeypatch.setenv("MULTICLAW_TOOLS__COMPUTER_USE__ENABLED", "true")
    monkeypatch.setenv("MULTICLAW_AUTH_JWT_SIGNING_KEY", TEST_JWT_SIGNING_KEY)

    async def _prep():
        db = await _create_database(tmp_path)
        t_a, w_a, tok_a = await _seed_user(db, "alice-cu@example.com")
        t_b, w_b, tok_b = await _seed_user(db, "bob-cu@example.com")
        ctx_a = TenantContext(tenant_id=t_a, workspace_id=w_a)
        async with TenantUnitOfWork(db, ctx_a) as uow:
            sess_a = await uow.sessions.create(title="Alice Computer")
        await db.dispose()
        return ctx_a, tok_a, tok_b, sess_a.id

    ctx_a, tok_a, tok_b, sess_a_id = asyncio.run(_prep())

    with TestClient(server.app) as client:
        mgr: ComputerSessionManager = server.app.state.computer_sessions
        mgr._browser_driver_factory = FakeBrowserDriver

        ws_a = server.app.state.workspace_resolver.resolve(ctx_a, create=True)
        run_ctx_a = ctx_a.for_run(sess_a_id, "run-1")

        async def _seed_browser():
            rt = await mgr.acquire_browser(run_ctx_a, workspace_root=ws_a)
            obs = await rt.open("https://app.example.com/home")
            await mgr.check_and_increment_action(run_ctx_a, action="browser_open")
            await mgr.publish_browser_observation(run_ctx_a, obs)

        asyncio.run(_seed_browser())

        # Tenant A inspects capabilities, status, screenshot
        client.cookies.set("token", tok_a)
        caps = client.get("/api/capabilities")
        assert caps.status_code == 200
        assert caps.json()["computer_use"]["enabled"] is True
        assert caps.json()["computer_use"]["ssrf_probe_ok"] is True

        st = client.get(f"/api/computer/sessions/{sess_a_id}/status")
        assert st.status_code == 200
        assert st.json()["status"] == "running"
        assert st.json()["url"] == "https://app.example.com/home"

        shot = client.get(f"/api/computer/sessions/{sess_a_id}/screenshot")
        assert shot.status_code == 200
        assert shot.headers["content-type"] == "image/png"
        assert shot.content.startswith(PNG_BYTES)

        # Cross-tenant isolation: Tenant B receives 404 on status, screenshot, stop
        client.cookies.set("token", tok_b)
        client.cookies.set("csrf_token", "csrf-b")
        assert client.get(f"/api/computer/sessions/{sess_a_id}/status").status_code == 404
        assert client.get(f"/api/computer/sessions/{sess_a_id}/screenshot").status_code == 404
        assert (
            client.post(
                f"/api/computer/sessions/{sess_a_id}/stop",
                headers={"Origin": "http://testserver", "X-CSRF-Token": "csrf-b"},
            ).status_code
            == 404
        )

        # Tenant A CSRF guard on POST /stop
        client.cookies.set("token", tok_a)
        assert (
            client.post(
                f"/api/computer/sessions/{sess_a_id}/stop",
                headers={"Origin": "http://testserver"},
            ).status_code
            == 403
        )
        client.cookies.set("csrf_token", "csrf-a")
        stopped = client.post(
            f"/api/computer/sessions/{sess_a_id}/stop",
            headers={"Origin": "http://testserver", "X-CSRF-Token": "csrf-a"},
        )
        assert stopped.status_code == 200
        assert stopped.json()["session"]["status"] == "stopped"

        # Restart and verify DELETE /api/sessions/{id} also purges Computer Use session
        asyncio.run(_seed_browser())
        deleted = client.delete(
            f"/api/sessions/{sess_a_id}",
            headers={"Origin": "http://testserver", "X-CSRF-Token": "csrf-a"},
        )
        assert deleted.status_code == 200
        assert asyncio.run(mgr.get_status(ctx_a.tenant_id, ctx_a.workspace_id, sess_a_id)) is None

    # Notice string invariant sanity check
    assert "UNTRUSTED_PAGE_CONTENT" in UNTRUSTED_PAGE_NOTICE
