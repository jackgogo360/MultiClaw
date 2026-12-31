import asyncio
import base64
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from sandbox_fakes import ReadyRecordingSandboxController
from sqlalchemy import func, insert, select, text, update

from alembic import command
from multiclaw.cli import alembic_config
from multiclaw.config.settings import (
    DatabaseSettings,
    LLMSettings,
    McpSettings,
    SecretSettings,
    Settings,
    SkillSettings,
)
from multiclaw.memory import MemoryEntry
from multiclaw.planner.models import (
    MaterializeInitialPlan,
    PlanDecisionAction,
    PlanDecisionRequest,
    PlanDraft,
    PlanDraftStep,
    PlanStepRunStatus,
    PlanTriggerMode,
)
from multiclaw.secrets.envelope import EnvelopeFields, SecretEnvelopeService
from multiclaw.secrets.keyring import DeploymentKeyring
from multiclaw.secrets.resolver import SecretResolver
from multiclaw.storage import Database
from multiclaw.storage.schema import (
    agent_plan_step_runs,
    agent_runs,
    chat_sessions,
    execution_checkpoints,
    tool_executions,
    workspaces,
)
from multiclaw.storage.uow import AuthUnitOfWork, TenantUnitOfWork
from multiclaw.tenancy import TenantContext, WorkspaceResolver
from multiclaw.workflow.models import (
    CheckpointPhase,
    RecoveryAction,
    RunLeaseHandle,
    RunStatus,
)
from multiclaw.workflow.recovery import RecoveryService


def _settings_for_runtime(root: Path) -> Settings:
    return Settings(
        database=DatabaseSettings(
            driver="sqlite",
            url=f"sqlite+aiosqlite:///{root / 'runtime.db'}",
        ),
        llm=LLMSettings(
            default_provider="openai",
            default_model="gpt-4o-mini",
            providers={"openai": {"api_key": "platform-key", "base_url": "https://platform.example/v1"}},
            capability_tags={"gpt-4o-mini": ["text", "function_calling"]},
        ),
        mcp=McpSettings(enabled=False),
        skill=SkillSettings(enabled=True, max_active=3),
    )


async def _create_migrated_runtime_database(root: Path) -> Database:
    database_url = f"sqlite+aiosqlite:///{root / 'runtime.db'}"
    await asyncio.to_thread(command.upgrade, alembic_config(database_url=database_url), "head")
    return Database.create(DatabaseSettings(driver="sqlite", url=database_url))


def _keyring() -> DeploymentKeyring:
    payload = base64.b64encode(
        json.dumps(
            {
                "active_key_version": 3,
                "keys": {
                    "3": base64.b64encode(bytes(range(32))).decode("ascii"),
                },
            }
        ).encode("utf-8")
    ).decode("ascii")
    return DeploymentKeyring.load(
        SecretSettings(),
        environ={"MULTICLAW_SECRETS_KEYRING_B64": payload},
    )


async def _seed_runtime_scope(database: Database, tenant_id: str, workspace_id: str) -> None:
    async with database.write_transaction() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO users (
                    id, email, auth_epoch, default_workspace_id, status,
                    purge_after, created_at, updated_at, disabled_at, purge_requested_at
                )
                VALUES (:tenant_id, :email, 0, NULL, 'active', NULL, 1, 1, NULL, NULL)
                """
            ),
            {"tenant_id": tenant_id, "email": f"{tenant_id}@example.com"},
        )
        await conn.execute(
            text(
                """
                INSERT INTO workspaces (id, tenant_id, slug, name, status, created_at, updated_at)
                VALUES (:workspace_id, :tenant_id, :slug, :name, 'active', 1, 1)
                """
            ),
            {
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "slug": workspace_id,
                "name": workspace_id,
            },
        )
        await conn.execute(
            text("UPDATE users SET default_workspace_id = :workspace_id WHERE id = :tenant_id"),
            {"tenant_id": tenant_id, "workspace_id": workspace_id},
        )


async def _store_runtime_secret(database: Database, context: TenantContext, secret_value: bytes) -> None:
    keyring = _keyring()
    envelope = SecretEnvelopeService(keyring)
    secret_id = f"{context.tenant_id}-secret"
    record = envelope.encrypt(
        secret_value,
        EnvelopeFields(
            tenant_id=context.tenant_id,
            workspace_id=None,
            secret_id=secret_id,
            provider_kind="llm",
            provider_name="openai",
            secret_name="api_key",
        ),
    )
    async with TenantUnitOfWork(database, context) as uow:
        await uow.secrets.put_encrypted(
            secret_id=secret_id,
            provider_kind="llm",
            provider_name="openai",
            secret_name="api_key",
            record=record,
        )


@pytest.mark.asyncio
async def test_runtime_factory_builds_distinct_mutable_components_per_tenant(tmp_path: Path):
    from multiclaw.runtime.factory import RuntimeFactory

    settings = _settings_for_runtime(tmp_path)
    database = Database.create(settings.database)
    resolver = WorkspaceResolver(tmp_path)
    factory = RuntimeFactory(
        settings=settings,
        database=database,
        workspace_resolver=resolver,
        sandbox_controller_factory=lambda workspace_root, event_bus: ReadyRecordingSandboxController(
            workspace_root=workspace_root
        ),
    )

    try:
        runtime_a = await factory.create(TenantContext("tenant-a", "workspace-a"))
        runtime_b = await factory.create(TenantContext("tenant-b", "workspace-b"))
    finally:
        await database.dispose()

    assert runtime_a.workspace_root != runtime_b.workspace_root
    assert runtime_a.agent is not runtime_b.agent
    assert runtime_a.event_bus is not runtime_b.event_bus
    assert runtime_a.event_router is not runtime_b.event_router
    assert runtime_a.scheduler is not runtime_b.scheduler
    assert runtime_a.registry is not runtime_b.registry
    assert runtime_a.skill_manager is not runtime_b.skill_manager
    assert runtime_a.sandbox_controller is not runtime_b.sandbox_controller
    assert runtime_a.plan_execution._planning_service is not None
    assert runtime_a.plan_execution._planning_service._generator is not None
    assert runtime_a.plan_execution._planning_service._generator._router is runtime_a.agent.router


@pytest.mark.asyncio
async def test_runtime_factory_recovery_replans_without_tool_dispatch(tmp_path: Path):
    from multiclaw.runtime.factory import RuntimeFactory

    instances = []

    class SpyPlanGenerator:
        def __init__(self, router, **_kwargs) -> None:
            self.router = router
            self.calls: list[object] = []
            instances.append(self)

        async def generate(self, _objective: str, *, revision, **_limits) -> PlanDraft:
            self.calls.append(revision)
            return _draft("factory recovery revision")

    def _draft(reason: str) -> PlanDraft:
        return PlanDraft(
            objective="Recover a durable Plan.",
            constraints=[],
            generation_reason=reason,
            steps=[
                PlanDraftStep(
                    logical_step_key="execute",
                    title="Execute",
                    description="Keep the failed step in the revision.",
                    expected_outcome="a durable result",
                    max_attempts=1,
                    depends_on=[],
                )
            ],
        )

    settings = _settings_for_runtime(tmp_path)
    database = await _create_migrated_runtime_database(tmp_path)
    root = TenantContext("tenant-a", "workspace-a")
    await _seed_runtime_scope(database, root.tenant_id, root.workspace_id)
    factory = RuntimeFactory(
        settings=settings,
        database=database,
        workspace_resolver=WorkspaceResolver(tmp_path),
        sandbox_controller_factory=lambda workspace_root, event_bus: ReadyRecordingSandboxController(
            workspace_root=workspace_root
        ),
    )
    runtime = None
    try:
        async with TenantUnitOfWork(database, root) as uow:
            session = await uow.sessions.create(title="Factory Plan recovery")
        session_context = root.for_session(session.id)
        async with TenantUnitOfWork(database, session_context) as uow:
            source = await uow.memory.save(
                MemoryEntry(
                    content="Recover a durable Plan.",
                    type="chat_message",
                    role="user",
                    session_id=session.id,
                )
            )
        context = root.for_run(session.id, "00000000-0000-0000-0000-000000000013")
        with patch("multiclaw.runtime.factory.PlanGenerator", SpyPlanGenerator):
            runtime = await factory.create(root)
        planning = runtime.plan_execution._planning_service
        assert planning is not None
        materialized = await planning.materialize_initial(
            MaterializeInitialPlan(
                context=context,
                runtime_instance_id=runtime.runtime_instance_id,
                source_message_id=source.id,
                assistant_turn_index=1,
                trigger_mode=PlanTriggerMode.EXPLICIT,
                draft=_draft("factory recovery test"),
            )
        )
        decision = await planning.decide(
            PlanDecisionRequest(
                decision_id="factory-recovery-decision",
                plan_id=materialized.plan.plan_id,
                plan_version=1,
                expected_version=materialized.plan.aggregate_version,
                action=PlanDecisionAction.APPROVE,
            ),
            decided_by=context.tenant_id,
            runtime_instance_id=runtime.runtime_instance_id,
        )
        assert decision.lease is not None
        started = await runtime.plan_execution.start_next_attempt(context=context, lease=decision.lease)
        assert started is not None
        async with database.write_transaction() as conn:
            await conn.execute(
                update(agent_plan_step_runs)
                .where(agent_plan_step_runs.c.step_run_id == started.step_run.step_run_id)
                .values(status=PlanStepRunStatus.FAILED_TERMINAL.value)
            )
        await planning.workflow.checkpoint(
            decision.lease,
            CheckpointPhase.PLAN_REPLAN_REQUIRED,
            {
                "run_id": context.run_id,
                "plan_id": materialized.plan.plan_id,
                "plan_version": 1,
                "plan_digest": materialized.plan.current.content_digest,
                "failed_step_run_id": started.step_run.step_run_id,
                "failure_digest": "a" * 64,
                "revision_cursor": "generate_revision",
                "cursor": "generate_revision",
            },
        )
        async with database.write_transaction() as conn:
            await conn.execute(
                update(agent_runs)
                .where(agent_runs.c.run_id == context.run_id)
                .values(lease_expires_at=database.dialect.db_now_ms() - 1)
            )

        outcome = await RecoveryService(database, settings=settings).recover(
            context, runtime.runtime_instance_id
        )

        assert outcome.action is RecoveryAction.RESUME_PLAN_REVISION
        assert outcome.lease is not None
        await runtime.recovery_continuation.resume(
            runtime=runtime,
            context=context,
            run_lease_handle=RunLeaseHandle(outcome.lease),
            recovery_outcome=outcome,
        )

        run = await planning.workflow.get_run(context)
        assert run is not None
        assert run.status is RunStatus.AWAITING_USER
        assert len(instances) == 1
        assert instances[0].router is runtime.agent.router
        assert len(instances[0].calls) == 1
        async with database.connect() as conn:
            tool_execution_count = await conn.scalar(
                select(func.count())
                .select_from(tool_executions)
                .where(tool_executions.c.run_id == context.run_id)
            )
        assert tool_execution_count == 0
    finally:
        if runtime is not None:
            await runtime.close()
        await database.dispose()


@pytest.mark.asyncio
async def test_runtime_factory_isolates_per_tenant_llm_credentials(tmp_path: Path):
    from multiclaw.runtime.factory import RuntimeFactory

    settings = _settings_for_runtime(tmp_path)
    database = await _create_migrated_runtime_database(tmp_path)
    resolver = WorkspaceResolver(tmp_path)
    secret_resolver = SecretResolver(
        database=database,
        settings=SecretSettings(allow_platform_fallback=False),
        keyring=_keyring(),
        envelope=SecretEnvelopeService(_keyring()),
    )
    context_a = TenantContext("tenant-a", "workspace-a")
    context_b = TenantContext("tenant-b", "workspace-b")
    await _seed_runtime_scope(database, context_a.tenant_id, context_a.workspace_id)
    await _seed_runtime_scope(database, context_b.tenant_id, context_b.workspace_id)
    await _store_runtime_secret(database, context_a, b"tenant-a-secret")
    await _store_runtime_secret(database, context_b, b"tenant-b-secret")

    factory = RuntimeFactory(
        settings=settings,
        database=database,
        workspace_resolver=resolver,
        secret_resolver=secret_resolver,
        sandbox_controller_factory=lambda workspace_root, event_bus: ReadyRecordingSandboxController(
            workspace_root=workspace_root
        ),
    )

    captured_headers: list[str] = []

    async def fake_post(url, *, headers, json):
        del url, json
        captured_headers.append(headers["Authorization"])
        response = Mock()
        response.json.return_value = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        response.raise_for_status = Mock()
        return response

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.post.side_effect = fake_post

    try:
        runtime_a = await factory.create(context_a)
        runtime_b = await factory.create(context_b)
        with patch("httpx.AsyncClient", return_value=mock_client):
            await runtime_a.agent.router.completion(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": "hello"}],
            )
            await runtime_b.agent.router.completion(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": "hello"}],
            )
    finally:
        await asyncio.gather(runtime_a.close(), runtime_b.close())
        await database.dispose()

    assert captured_headers == [
        "Bearer tenant-a-secret",
        "Bearer tenant-b-secret",
    ]


@pytest.mark.asyncio
async def test_runtime_factory_scopes_skill_discovery_to_each_workspace(tmp_path: Path):
    from multiclaw.runtime.factory import RuntimeFactory

    settings = _settings_for_runtime(tmp_path)
    database = Database.create(settings.database)
    resolver = WorkspaceResolver(tmp_path)
    factory = RuntimeFactory(
        settings=settings,
        database=database,
        workspace_resolver=resolver,
        sandbox_controller_factory=lambda workspace_root, event_bus: ReadyRecordingSandboxController(
            workspace_root=workspace_root
        ),
    )

    try:
        runtime_a = await factory.create(TenantContext("tenant-a", "workspace-a"))
        runtime_b = await factory.create(TenantContext("tenant-b", "workspace-b"))

        skill_a_dir = runtime_a.workspace_root / ".multiclaw" / "skills" / "tenant-a-only"
        skill_a_dir.mkdir(parents=True)
        (skill_a_dir / "SKILL.md").write_text(
            "---\nname: tenant-a-only\ndescription: tenant a\n---\nA only.\n",
            encoding="utf-8",
        )

        skill_b_dir = runtime_b.workspace_root / ".multiclaw" / "skills" / "tenant-b-only"
        skill_b_dir.mkdir(parents=True)
        (skill_b_dir / "SKILL.md").write_text(
            "---\nname: tenant-b-only\ndescription: tenant b\n---\nB only.\n",
            encoding="utf-8",
        )

        runtime_a.skill_manager.discover()
        runtime_b.skill_manager.discover()

        assert "tenant-a-only" in runtime_a.skill_manager.skills
        assert "tenant-a-only" not in runtime_b.skill_manager.skills
        assert "tenant-b-only" in runtime_b.skill_manager.skills
        assert "tenant-b-only" not in runtime_a.skill_manager.skills
    finally:
        await asyncio.gather(runtime_a.close(), runtime_b.close())
        await database.dispose()


@pytest.mark.asyncio
async def test_runtime_factory_closes_partial_runtime_resources_when_create_fails(tmp_path: Path):
    from multiclaw.runtime.factory import RuntimeFactory

    class TrackingController(ReadyRecordingSandboxController):
        def __init__(self, *, workspace_root: Path) -> None:
            super().__init__(workspace_root=workspace_root)
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            super().close()

    class TrackingManager:
        def __init__(self) -> None:
            self.stop_calls = 0

        def stop(self) -> None:
            self.stop_calls += 1

    captured: dict[str, object] = {}

    class FailingFactory(RuntimeFactory):
        def _build_mcp_manager(self, workspace_root, event_bus, registry, sandbox_controller):
            del workspace_root, event_bus, registry, sandbox_controller
            manager = TrackingManager()
            captured["manager"] = manager
            return manager

        def _build_agent(self, registry, scheduler, event_bus, skill_manager, *, router, planner):
            del registry, scheduler, event_bus, skill_manager, router, planner
            raise RuntimeError("agent assembly failed")

    settings = _settings_for_runtime(tmp_path).model_copy(update={"mcp": McpSettings(enabled=True)})
    database = Database.create(settings.database)
    resolver = WorkspaceResolver(tmp_path)
    controllers: list[TrackingController] = []

    def controller_factory(workspace_root: Path, event_bus):
        del event_bus
        controller = TrackingController(workspace_root=workspace_root)
        controllers.append(controller)
        return controller

    factory = FailingFactory(
        settings=settings,
        database=database,
        workspace_resolver=resolver,
        sandbox_controller_factory=controller_factory,
    )

    try:
        with pytest.raises(RuntimeError, match="agent assembly failed"):
            await factory.create(TenantContext("tenant-a", "workspace-a"))
    finally:
        await database.dispose()

    assert len(controllers) == 1
    assert controllers[0].close_calls == 1
    assert captured["manager"].stop_calls == 1


@pytest.mark.asyncio
async def test_runtime_factory_preserves_primary_create_failure_and_notes_cleanup_failures(
    tmp_path: Path,
):
    from multiclaw.runtime.factory import RuntimeFactory

    class TrackingController(ReadyRecordingSandboxController):
        def __init__(self, *, workspace_root: Path) -> None:
            super().__init__(workspace_root=workspace_root)
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            raise RuntimeError("controller close failed")

    class FailingManager:
        def __init__(self) -> None:
            self.stop_calls = 0

        def stop(self) -> None:
            self.stop_calls += 1
            raise RuntimeError("cleanup stop failed")

    class FailingRegistry:
        def __init__(self) -> None:
            self.clear_calls = 0

        def clear(self) -> None:
            self.clear_calls += 1
            raise RuntimeError("registry clear failed")

    captured: dict[str, object] = {}

    class FailingFactory(RuntimeFactory):
        def _build_registry(self, workspace_root, event_bus, sandbox_controller):
            del workspace_root, event_bus, sandbox_controller
            registry = FailingRegistry()
            captured["registry"] = registry
            return registry

        def _build_mcp_manager(self, workspace_root, event_bus, registry, sandbox_controller):
            del workspace_root, event_bus, registry, sandbox_controller
            manager = FailingManager()
            captured["manager"] = manager
            return manager

        def _build_agent(self, registry, scheduler, event_bus, skill_manager, *, router, planner):
            del registry, scheduler, event_bus, skill_manager, router, planner
            raise RuntimeError("agent assembly failed")

    settings = _settings_for_runtime(tmp_path).model_copy(update={"mcp": McpSettings(enabled=True)})
    database = Database.create(settings.database)
    resolver = WorkspaceResolver(tmp_path)
    controllers: list[TrackingController] = []

    def controller_factory(workspace_root: Path, event_bus):
        del event_bus
        controller = TrackingController(workspace_root=workspace_root)
        controllers.append(controller)
        return controller

    factory = FailingFactory(
        settings=settings,
        database=database,
        workspace_resolver=resolver,
        sandbox_controller_factory=controller_factory,
    )

    try:
        with pytest.raises(RuntimeError, match="agent assembly failed") as error:
            await factory.create(TenantContext("tenant-a", "workspace-a"))
    finally:
        await database.dispose()

    assert len(controllers) == 1
    assert controllers[0].close_calls == 1
    assert captured["manager"].stop_calls == 1
    assert captured["registry"].clear_calls == 1
    assert error.value.__notes__
    assert any("cleanup stop failed" in note for note in error.value.__notes__)
    assert any("registry clear failed" in note for note in error.value.__notes__)
    assert any("controller close failed" in note for note in error.value.__notes__)


@pytest.mark.asyncio
async def test_runtime_factory_closes_built_runtime_when_counter_load_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from multiclaw.runtime.factory import RuntimeFactory

    class TrackingController(ReadyRecordingSandboxController):
        def __init__(self, *, workspace_root: Path) -> None:
            super().__init__(workspace_root=workspace_root)
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            super().close()

    class TrackingManager:
        def __init__(self) -> None:
            self.stop_calls = 0

        def stop(self) -> None:
            self.stop_calls += 1

    class TrackingRegistry:
        def __init__(self) -> None:
            self.clear_calls = 0

        def clear(self) -> None:
            self.clear_calls += 1

    class TrackingSkillManager:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1

        def discover(self) -> None:
            return None

    captured: dict[str, object] = {}

    class SkillManagerFactory(TrackingSkillManager):
        def __init__(self, project_root: Path, max_active: int, **_kwargs) -> None:
            del project_root, max_active
            super().__init__()
            captured["skill_manager"] = self

    monkeypatch.setattr("multiclaw.runtime.factory.SkillManager", SkillManagerFactory)

    class FailingFactory(RuntimeFactory):
        def _build_registry(self, workspace_root, event_bus, sandbox_controller):
            del workspace_root, event_bus, sandbox_controller
            registry = TrackingRegistry()
            captured["registry"] = registry
            return registry

        def _build_mcp_manager(self, workspace_root, event_bus, registry, sandbox_controller):
            del workspace_root, event_bus, registry, sandbox_controller
            manager = TrackingManager()
            captured["manager"] = manager
            return manager

        def _build_agent(self, registry, scheduler, event_bus, skill_manager, *, router, planner):
            captured["skill_manager"] = skill_manager
            return super()._build_agent(
                registry, scheduler, event_bus, skill_manager, router=router, planner=planner
            )

        async def _load_workflow_counters(self, context):
            del context
            raise RuntimeError("counter load failed")

    settings = _settings_for_runtime(tmp_path).model_copy(update={"mcp": McpSettings(enabled=True)})
    database = Database.create(settings.database)
    resolver = WorkspaceResolver(tmp_path)
    controllers: list[TrackingController] = []

    def controller_factory(workspace_root: Path, event_bus):
        del event_bus
        controller = TrackingController(workspace_root=workspace_root)
        controllers.append(controller)
        return controller

    factory = FailingFactory(
        settings=settings,
        database=database,
        workspace_resolver=resolver,
        sandbox_controller_factory=controller_factory,
    )

    try:
        with pytest.raises(RuntimeError, match="counter load failed"):
            await factory.create(TenantContext("tenant-a", "workspace-a"))
    finally:
        await database.dispose()

    assert len(controllers) == 1
    assert controllers[0].close_calls == 1
    assert captured["manager"].stop_calls == 1
    assert captured["registry"].clear_calls == 1
    assert captured["skill_manager"].close_calls == 1


@pytest.mark.asyncio
async def test_runtime_factory_preserves_counter_load_failure_and_notes_runtime_close_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from multiclaw.runtime.factory import RuntimeFactory

    class TrackingController(ReadyRecordingSandboxController):
        def __init__(self, *, workspace_root: Path) -> None:
            super().__init__(workspace_root=workspace_root)
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            raise RuntimeError("controller close failed")

    class TrackingManager:
        def __init__(self) -> None:
            self.stop_calls = 0

        def stop(self) -> None:
            self.stop_calls += 1
            raise RuntimeError("mcp stop failed")

    class TrackingRegistry:
        def __init__(self) -> None:
            self.clear_calls = 0

        def clear(self) -> None:
            self.clear_calls += 1
            raise RuntimeError("registry clear failed")

    class TrackingSkillManager:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            raise RuntimeError("skill close failed")

        def discover(self) -> None:
            return None

    captured: dict[str, object] = {}

    class SkillManagerFactory(TrackingSkillManager):
        def __init__(self, project_root: Path, max_active: int, **_kwargs) -> None:
            del project_root, max_active
            super().__init__()
            captured["skill_manager"] = self

    monkeypatch.setattr("multiclaw.runtime.factory.SkillManager", SkillManagerFactory)

    class FailingFactory(RuntimeFactory):
        def _build_registry(self, workspace_root, event_bus, sandbox_controller):
            del workspace_root, event_bus, sandbox_controller
            registry = TrackingRegistry()
            captured["registry"] = registry
            return registry

        def _build_mcp_manager(self, workspace_root, event_bus, registry, sandbox_controller):
            del workspace_root, event_bus, registry, sandbox_controller
            manager = TrackingManager()
            captured["manager"] = manager
            return manager

        def _build_agent(self, registry, scheduler, event_bus, skill_manager, *, router, planner):
            captured["skill_manager"] = skill_manager
            return super()._build_agent(
                registry, scheduler, event_bus, skill_manager, router=router, planner=planner
            )

        async def _load_workflow_counters(self, context):
            del context
            raise RuntimeError("counter load failed")

    settings = _settings_for_runtime(tmp_path).model_copy(update={"mcp": McpSettings(enabled=True)})
    database = Database.create(settings.database)
    resolver = WorkspaceResolver(tmp_path)
    controllers: list[TrackingController] = []

    def controller_factory(workspace_root: Path, event_bus):
        del event_bus
        controller = TrackingController(workspace_root=workspace_root)
        controllers.append(controller)
        return controller

    factory = FailingFactory(
        settings=settings,
        database=database,
        workspace_resolver=resolver,
        sandbox_controller_factory=controller_factory,
    )

    try:
        with pytest.raises(RuntimeError, match="counter load failed") as error:
            await factory.create(TenantContext("tenant-a", "workspace-a"))
    finally:
        await database.dispose()

    assert len(controllers) == 1
    assert controllers[0].close_calls == 1
    assert captured["manager"].stop_calls == 1
    assert captured["registry"].clear_calls == 1
    assert captured["skill_manager"].close_calls == 1
    assert error.value.__notes__
    assert any("mcp stop failed" in note for note in error.value.__notes__)
    assert any("registry clear failed" in note for note in error.value.__notes__)
    assert any("skill close failed" in note for note in error.value.__notes__)
    assert any("controller close failed" in note for note in error.value.__notes__)


def test_runtime_factory_probe_startup_closes_controller_when_initialize_fails(tmp_path: Path):
    from multiclaw.runtime.factory import RuntimeFactory

    class InitializeFailsController(ReadyRecordingSandboxController):
        def __init__(self, *, workspace_root: Path) -> None:
            super().__init__(workspace_root=workspace_root)
            self.initialize_calls = 0
            self.close_calls = 0

        def initialize(self) -> None:
            self.initialize_calls += 1
            raise RuntimeError("initialize failed")

        def close(self) -> None:
            self.close_calls += 1
            super().close()

    settings = _settings_for_runtime(tmp_path)
    database = Database.create(settings.database)
    controller = InitializeFailsController(workspace_root=tmp_path)
    factory = RuntimeFactory(
        settings=settings,
        database=database,
        workspace_resolver=WorkspaceResolver(tmp_path),
        sandbox_controller_factory=lambda workspace_root, event_bus: controller,
    )

    try:
        with pytest.raises(RuntimeError, match="initialize failed"):
            factory.probe_startup()
    finally:
        asyncio.run(database.dispose())

    assert controller.initialize_calls == 1
    assert controller.close_calls == 1


def test_runtime_factory_probe_startup_preserves_initialize_failure_with_close_note(tmp_path: Path):
    from multiclaw.runtime.factory import RuntimeFactory

    class InitializeAndCloseFailController(ReadyRecordingSandboxController):
        def __init__(self, *, workspace_root: Path) -> None:
            super().__init__(workspace_root=workspace_root)
            self.initialize_calls = 0
            self.close_calls = 0

        def initialize(self) -> None:
            self.initialize_calls += 1
            raise RuntimeError("initialize failed")

        def close(self) -> None:
            self.close_calls += 1
            raise RuntimeError("close failed")

    settings = _settings_for_runtime(tmp_path)
    database = Database.create(settings.database)
    controller = InitializeAndCloseFailController(workspace_root=tmp_path)
    factory = RuntimeFactory(
        settings=settings,
        database=database,
        workspace_resolver=WorkspaceResolver(tmp_path),
        sandbox_controller_factory=lambda workspace_root, event_bus: controller,
    )

    try:
        with pytest.raises(RuntimeError, match="initialize failed") as error:
            factory.probe_startup()
    finally:
        asyncio.run(database.dispose())

    assert controller.initialize_calls == 1
    assert controller.close_calls == 1
    assert error.value.__notes__
    assert any("close failed" in note for note in error.value.__notes__)


def test_runtime_factory_probe_startup_closes_controller_after_success(tmp_path: Path):
    from multiclaw.runtime.factory import RuntimeFactory

    class TrackingController(ReadyRecordingSandboxController):
        def __init__(self, *, workspace_root: Path) -> None:
            super().__init__(workspace_root=workspace_root)
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            super().close()

    settings = _settings_for_runtime(tmp_path)
    database = Database.create(settings.database)
    controller = TrackingController(workspace_root=tmp_path)
    factory = RuntimeFactory(
        settings=settings,
        database=database,
        workspace_resolver=WorkspaceResolver(tmp_path),
        sandbox_controller_factory=lambda workspace_root, event_bus: controller,
    )

    try:
        readiness, events = factory.probe_startup()
    finally:
        asyncio.run(database.dispose())

    assert readiness.ready is True
    assert events == ()
    assert controller.close_calls == 1


def test_runtime_factory_probe_startup_raises_close_failure_after_success(tmp_path: Path):
    from multiclaw.runtime.factory import RuntimeFactory

    class CloseFailsController(ReadyRecordingSandboxController):
        def __init__(self, *, workspace_root: Path) -> None:
            super().__init__(workspace_root=workspace_root)
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            raise RuntimeError("close failed")

    settings = _settings_for_runtime(tmp_path)
    database = Database.create(settings.database)
    controller = CloseFailsController(workspace_root=tmp_path)
    factory = RuntimeFactory(
        settings=settings,
        database=database,
        workspace_resolver=WorkspaceResolver(tmp_path),
        sandbox_controller_factory=lambda workspace_root, event_bus: controller,
    )

    try:
        with pytest.raises(RuntimeError, match="close failed"):
            factory.probe_startup()
    finally:
        asyncio.run(database.dispose())

    assert controller.close_calls == 1


@pytest.mark.asyncio
async def test_runtime_factory_reconciles_persisted_workflow_counters_without_double_counting(
    tmp_path: Path,
):
    from multiclaw.runtime.factory import RuntimeFactory
    from multiclaw.runtime.pool import RuntimePool

    settings = _settings_for_runtime(tmp_path)
    database = await _create_migrated_runtime_database(tmp_path)
    resolver = WorkspaceResolver(tmp_path)
    async with AuthUnitOfWork(database) as uow:
        user_a = await uow.users.create_user_with_default_workspace("runtime-a@example.com")
        user_b = await uow.users.create_user_with_default_workspace("runtime-b@example.com")
    assert user_a.default_workspace_id is not None
    assert user_b.default_workspace_id is not None
    context = TenantContext(user_a.id, user_a.default_workspace_id)
    other_workspace = "00000000-0000-0000-0000-0000000000bb"
    other_tenant = user_b.id

    async with database.write_transaction() as conn:
        await conn.execute(
            insert(workspaces).values(
                id=other_workspace,
                tenant_id=context.tenant_id,
                slug="other",
                name="Other",
                status="active",
                created_at=1,
                updated_at=1,
            )
        )
        for session_id, workspace_id, tenant_id, status in (
            ("session-running", context.workspace_id, context.tenant_id, RunStatus.RUNNING.value),
            ("session-awaiting", context.workspace_id, context.tenant_id, RunStatus.AWAITING_USER.value),
            ("session-resuming", context.workspace_id, context.tenant_id, RunStatus.RESUMING.value),
            ("session-completed", context.workspace_id, context.tenant_id, RunStatus.COMPLETED.value),
            ("session-foreign-workspace", other_workspace, context.tenant_id, RunStatus.RUNNING.value),
            ("session-foreign-tenant", user_b.default_workspace_id, other_tenant, RunStatus.RUNNING.value),
        ):
            await conn.execute(
                insert(chat_sessions).values(
                    id=session_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    title=session_id,
                    status="active",
                    created_at=1,
                    updated_at=1,
                    last_message_at=None,
                    metadata_json="{}",
                )
            )
        for run_id, session_id, workspace_id, tenant_id, status in (
            ("run-running", "session-running", context.workspace_id, context.tenant_id, RunStatus.RUNNING.value),
            ("run-awaiting", "session-awaiting", context.workspace_id, context.tenant_id, RunStatus.AWAITING_USER.value),
            ("run-resuming", "session-resuming", context.workspace_id, context.tenant_id, RunStatus.RESUMING.value),
            ("run-completed", "session-completed", context.workspace_id, context.tenant_id, RunStatus.COMPLETED.value),
            ("run-foreign-workspace", "session-foreign-workspace", other_workspace, context.tenant_id, RunStatus.RUNNING.value),
            ("run-foreign-tenant", "session-foreign-tenant", user_b.default_workspace_id, other_tenant, RunStatus.RUNNING.value),
        ):
            await conn.execute(
                insert(agent_runs).values(
                    run_id=run_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    run_status=status,
                    runtime_instance_id="seed-runtime",
                    lease_owner="seed-runtime",
                    fencing_token=1,
                    lease_expires_at=9999999999999,
                    heartbeat_at=1,
                    schema_version=1,
                    version=1,
                    created_at=1,
                    updated_at=1,
                    finished_at=None if status != RunStatus.COMPLETED.value else 1,
                )
            )
        await conn.execute(
            insert(execution_checkpoints).values(
                checkpoint_id="checkpoint-awaiting",
                tenant_id=context.tenant_id,
                workspace_id=context.workspace_id,
                session_id="session-awaiting",
                run_id="run-awaiting",
                approval_id=None,
                execution_id=None,
                phase="run",
                checkpoint_seq=1,
                payload_json="{}",
                payload_hash="6" * 64,
                schema_version=1,
                created_at=1,
            )
        )

    factory = RuntimeFactory(
        settings=settings,
        database=database,
        workspace_resolver=resolver,
        sandbox_controller_factory=lambda workspace_root, event_bus: ReadyRecordingSandboxController(
            workspace_root=workspace_root
        ),
    )
    pool = RuntimePool(factory=factory, max_resident_tenants=2, idle_ttl_ms=5_000)

    try:
        first = await pool.acquire(context)
        assert first.active_run_count == 3
        assert first.active_executing_run_count == 2
        assert first.awaiting_user_run_count == 1
        assert first.checkpointed_awaiting_user_run_count == 1

        again = await pool.acquire(context)
        assert again is first
        assert again.active_run_count == 3
        assert again.active_executing_run_count == 2
        assert again.awaiting_user_run_count == 1
        assert again.checkpointed_awaiting_user_run_count == 1

        await pool.revoke(context.tenant_id)
        recreated = await pool.acquire(context)
        assert recreated is not first
        assert recreated.active_run_count == 3
        assert recreated.active_executing_run_count == 2
        assert recreated.awaiting_user_run_count == 1
        assert recreated.checkpointed_awaiting_user_run_count == 1
    finally:
        await pool.close()
        await database.dispose()


@pytest.mark.asyncio
async def test_runtime_factory_allows_zero_counters_only_when_agent_runs_table_is_absent(
    tmp_path: Path,
):
    from multiclaw.runtime.factory import RuntimeFactory

    settings = _settings_for_runtime(tmp_path)
    database = Database.create(settings.database)
    factory = RuntimeFactory(
        settings=settings,
        database=database,
        workspace_resolver=WorkspaceResolver(tmp_path),
        sandbox_controller_factory=lambda workspace_root, event_bus: ReadyRecordingSandboxController(
            workspace_root=workspace_root
        ),
    )

    try:
        runtime = await factory.create(TenantContext("tenant-a", "workspace-a"))
    finally:
        await database.dispose()

    assert runtime.active_run_count == 0
    assert runtime.active_executing_run_count == 0
    assert runtime.awaiting_user_run_count == 0
    assert runtime.checkpointed_awaiting_user_run_count == 0


@pytest.mark.asyncio
async def test_runtime_factory_raises_and_cleans_up_when_workflow_table_drift_is_detected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from multiclaw.runtime.factory import RuntimeFactory

    class TrackingController(ReadyRecordingSandboxController):
        def __init__(self, *, workspace_root: Path) -> None:
            super().__init__(workspace_root=workspace_root)
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            super().close()

    class TrackingManager:
        def __init__(self) -> None:
            self.stop_calls = 0

        def stop(self) -> None:
            self.stop_calls += 1

    class TrackingRegistry:
        def __init__(self) -> None:
            self.clear_calls = 0

        def clear(self) -> None:
            self.clear_calls += 1

    class TrackingSkillManager:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1

        def discover(self) -> None:
            return None

    captured: dict[str, object] = {}

    class SkillManagerFactory(TrackingSkillManager):
        def __init__(self, project_root: Path, max_active: int, **_kwargs) -> None:
            del project_root, max_active
            super().__init__()
            captured["skill_manager"] = self

    monkeypatch.setattr("multiclaw.runtime.factory.SkillManager", SkillManagerFactory)

    class TrackingFactory(RuntimeFactory):
        def _build_registry(self, workspace_root, event_bus, sandbox_controller):
            del workspace_root, event_bus, sandbox_controller
            registry = TrackingRegistry()
            captured["registry"] = registry
            return registry

        def _build_mcp_manager(self, workspace_root, event_bus, registry, sandbox_controller):
            del workspace_root, event_bus, registry, sandbox_controller
            manager = TrackingManager()
            captured["manager"] = manager
            return manager

    database = await _create_migrated_runtime_database(tmp_path)
    async with AuthUnitOfWork(database) as uow:
        user = await uow.users.create_user_with_default_workspace("drift@example.com")
    assert user.default_workspace_id is not None
    context = TenantContext(user.id, user.default_workspace_id)
    async with database.write_transaction() as conn:
        await conn.execute(
            insert(chat_sessions).values(
                id="session-awaiting",
                tenant_id=context.tenant_id,
                workspace_id=context.workspace_id,
                title="Awaiting",
                status="active",
                created_at=1,
                updated_at=1,
                last_message_at=None,
                metadata_json="{}",
            )
        )
        await conn.execute(
            insert(agent_runs).values(
                run_id="run-awaiting",
                tenant_id=context.tenant_id,
                workspace_id=context.workspace_id,
                session_id="session-awaiting",
                run_status=RunStatus.AWAITING_USER.value,
                runtime_instance_id="seed-runtime",
                lease_owner="seed-runtime",
                fencing_token=1,
                lease_expires_at=9999999999999,
                heartbeat_at=1,
                schema_version=1,
                version=1,
                created_at=1,
                updated_at=1,
                finished_at=None,
            )
        )
        await conn.execute(text("DROP TABLE execution_checkpoints"))

    controllers: list[TrackingController] = []

    def controller_factory(workspace_root: Path, event_bus):
        del event_bus
        controller = TrackingController(workspace_root=workspace_root)
        controllers.append(controller)
        return controller

    factory = TrackingFactory(
        settings=_settings_for_runtime(tmp_path).model_copy(update={"mcp": McpSettings(enabled=True)}),
        database=database,
        workspace_resolver=WorkspaceResolver(tmp_path),
        sandbox_controller_factory=controller_factory,
    )

    try:
        with pytest.raises(Exception, match="execution_checkpoints"):
            await factory.create(context)
    finally:
        await database.dispose()

    assert len(controllers) == 1
    assert controllers[0].close_calls == 1
    assert captured["manager"].stop_calls == 1
    assert captured["registry"].clear_calls == 1
    assert captured["skill_manager"].close_calls == 1
