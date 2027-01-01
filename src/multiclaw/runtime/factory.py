from __future__ import annotations

import inspect
import logging
import re
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import exc as sa_exc

from multiclaw.agent import MultiClawAgent
from multiclaw.agent.delegation import ReadOnlyDelegationRunner
from multiclaw.config import Settings
from multiclaw.events import EventBus, EventRouter
from multiclaw.governance import (
    ExecutionGuard,
    PermissionChecker,
    SandboxController,
    SandboxProcessRunner,
    SandboxReadiness,
    ScopedAuditLogger,
)
from multiclaw.governance.sandbox.manager import SandboxManager
from multiclaw.llm import ModelRouter
from multiclaw.mcp import MCPClientManager
from multiclaw.memory import MemoryEntry, MemoryProtocol
from multiclaw.planner.execution import PlanExecutionCoordinator
from multiclaw.planner.generator import PlanGenerator
from multiclaw.planner.policy import PlanningPolicy
from multiclaw.planner.service import PlanningService
from multiclaw.runtime.inference import InferenceRouter
from multiclaw.runtime.models import RuntimeClock, TenantRuntime
from multiclaw.secrets.resolver import ResolvedCredentials
from multiclaw.skills import SkillManager
from multiclaw.storage import Database
from multiclaw.storage.repositories.workflow import WorkflowRepository
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy import TenantContext, WorkspaceResolver
from multiclaw.tools import CoreToolScheduler, ToolRegistry
from multiclaw.tools.code_exec import CodeExecToolBuilder
from multiclaw.tools.delegate_tasks import DelegateTasksToolBuilder
from multiclaw.tools.edit_file import EditFileToolBuilder, UndoEditToolBuilder
from multiclaw.tools.find_dir import FindDirToolBuilder
from multiclaw.tools.glob import GlobToolBuilder
from multiclaw.tools.grep import GrepToolBuilder
from multiclaw.tools.knowledge_search import KnowledgeSearchToolBuilder
from multiclaw.tools.list_dir import ListDirToolBuilder
from multiclaw.tools.read_file import ReadFileToolBuilder
from multiclaw.tools.shell import ShellToolBuilder
from multiclaw.tools.web_fetch import WebFetchToolBuilder
from multiclaw.tools.web_search import WebSearchToolBuilder
from multiclaw.tools.write_file import WriteFileToolBuilder
from multiclaw.storage.repositories.embeddings import compute_embeddings
from multiclaw.workflow.recovery import RuntimeRecoveryContinuationService

_SQLITE_MISSING_TABLE_RE = re.compile(r"no such table:\s*(?P<table>[^\s]+)", re.IGNORECASE)
_MYSQL_MISSING_TABLE_RE = re.compile(
    r"table\s+'[^']+\.(?P<table>[^'.`]+)'\s+doesn't exist",
    re.IGNORECASE,
)


logger = logging.getLogger(__name__)

class _DatabaseBackedMemory(MemoryProtocol):
    def __init__(self, database: Database) -> None:
        self._database = database

    async def save(self, context: TenantContext, entry: MemoryEntry) -> MemoryEntry:
        async with TenantUnitOfWork(self._database, context) as uow:
            return await uow.memory.save(entry)

    async def query(
        self,
        context: TenantContext,
        query: str,
        top_k: int,
        entry_type: str | None = None,
    ) -> list[MemoryEntry]:
        async with TenantUnitOfWork(self._database, context) as uow:
            return await uow.memory.query(query, top_k, entry_type)

    async def recent(
        self,
        context: TenantContext,
        limit: int,
        entry_type: str | None = None,
    ) -> list[MemoryEntry]:
        async with TenantUnitOfWork(self._database, context) as uow:
            return await uow.memory.recent(limit, entry_type)

    async def context(
        self,
        context: TenantContext,
        max_chars: int,
        limit: int,
        entry_type: str | None = None,
    ) -> list[MemoryEntry]:
        async with TenantUnitOfWork(self._database, context) as uow:
            return await uow.memory.context(max_chars, limit, entry_type)

    async def forget(self, context: TenantContext, entry_id: str) -> None:
        async with TenantUnitOfWork(self._database, context) as uow:
            await uow.memory.forget(entry_id)


class _SystemClock:
    def now_ms(self) -> int:
        import time

        return int(time.time() * 1000)


SandboxControllerFactory = Callable[[Path, EventBus], SandboxController]
McpToolRegistrar = Callable[..., None]


class RuntimeFactory:
    def __init__(
        self,
        *,
        settings: Settings,
        database: Database,
        workspace_resolver: WorkspaceResolver,
        secret_resolver: Any | None = None,
        clock: RuntimeClock | None = None,
        sandbox_controller_factory: SandboxControllerFactory | None = None,
        mcp_manager_factory: type[MCPClientManager] = MCPClientManager,
        mcp_tool_registrar: McpToolRegistrar | None = None,
        config_path: str | None = None,
        computer_session_manager: Any | None = None,
    ) -> None:
        from multiclaw.computer.session_manager import ComputerSessionManager

        self.settings = settings
        self.database = database
        self.workspace_resolver = workspace_resolver
        self.secret_resolver = secret_resolver
        self.clock = clock or _SystemClock()
        self._sandbox_controller_factory = (
            sandbox_controller_factory or self._default_sandbox_controller_factory
        )
        self._mcp_manager_factory = mcp_manager_factory
        self._mcp_tool_registrar = mcp_tool_registrar
        self._config_path = config_path
        self._current_create_context: TenantContext | None = None
        self._current_create_event_router: EventRouter | None = None
        self.computer_session_manager = (
            computer_session_manager
            if computer_session_manager is not None
            else ComputerSessionManager(settings)
        )
        self.last_computer_capability: Any | None = None

    async def create(self, context: TenantContext) -> TenantRuntime:
        self._current_create_context = context
        workspace_root = self.workspace_resolver.resolve(context, create=True)
        event_bus = EventBus()
        event_router = EventRouter()
        self._current_create_event_router = event_router
        sandbox_controller = None
        skill_manager = None
        registry = None
        mcp_manager = None
        try:
            sandbox_controller = self._sandbox_controller_factory(workspace_root, event_bus)
            sandbox_controller.initialize()

            skill_manager = SkillManager(
                project_root=workspace_root,
                extra_dirs=self.settings.skill.extra_dirs,
                max_active=self.settings.skill.max_active,
                workspace_only=True,
            )
            if self.settings.skill.enabled:
                skill_manager.discover()
                await self._attach_evolved_skills(skill_manager, context)

            registry = self._build_registry(
                workspace_root,
                event_bus,
                sandbox_controller,
            )
            mcp_manager = self._build_mcp_manager(
                workspace_root,
                event_bus,
                registry,
                sandbox_controller,
            )
            readiness = sandbox_controller.finalize_readiness()
            scheduler = self._build_scheduler(event_bus)
            scheduler.event_router = event_router
            overrides = await self._harness_overrides(context)
            effective_settings = self.settings
            if overrides:
                from multiclaw.evolution.harness_params import apply_params
                try:
                    effective_settings = apply_params(self.settings, overrides)
                except Exception as error:
                    logger.warning("harness params rejected error_type=%s", type(error).__name__)
            router = self._build_router(context, settings=effective_settings)
            self._register_delegation(registry, scheduler, router, event_router)
            plan_generator = PlanGenerator(
                router,
                default_model=effective_settings.llm.default_model,
                generation_model=effective_settings.planning.generation_model,
            )
            planning_policy = PlanningPolicy(
                router,
                default_model=effective_settings.llm.default_model,
                classification_model=effective_settings.planning.classification_model,
                enabled=effective_settings.planning.enabled,
            )
            planning_service = PlanningService(
                self.database,
                settings=effective_settings,
                generator=plan_generator,
            )
            extra = {"harness_overrides": overrides} if overrides else {}
            agent = self._build_agent(
                registry,
                scheduler,
                event_bus,
                skill_manager,
                router=router,
                planner=plan_generator,
                **extra,
            )
        except BaseException as primary:
            self._cleanup_create_failure(
                primary,
                mcp_manager=mcp_manager,
                skill_manager=skill_manager,
                registry=registry,
                event_router=event_router,
                sandbox_controller=sandbox_controller,
            )
            raise
        finally:
            self._current_create_context = None
            self._current_create_event_router = None

        agent.database = self.database
        agent.event_router = event_router
        agent.mcp_manager = mcp_manager
        agent.sandbox_controller = sandbox_controller
        agent.sandbox_readiness = readiness
        agent.workspace_root = workspace_root
        agent.computer_session_manager = self.computer_session_manager
        runtime = TenantRuntime(
            tenant_id=context.tenant_id,
            runtime_instance_id=str(uuid.uuid4()),
            workspace_root=workspace_root,
            agent=agent,
            event_bus=event_bus,
            event_router=event_router,
            scheduler=scheduler,
            registry=registry,
            skill_manager=skill_manager,
            mcp_manager=mcp_manager,
            sandbox_controller=sandbox_controller,
            sandbox_readiness=readiness,
            recovery_continuation=RuntimeRecoveryContinuationService(),
            planning_policy=planning_policy,
            plan_generator=plan_generator,
            plan_execution=PlanExecutionCoordinator(
                self.database,
                settings=self.settings,
                planning_service=planning_service,
                event_router=event_router,
            ),
            computer_session_manager=self.computer_session_manager,
            last_used_at_ms=self.clock.now_ms(),
            clock=self.clock,
        )
        try:
            runtime.apply_workflow_counters(await self._load_workflow_counters(context))
        except BaseException as primary:
            try:
                await runtime.close()
            except BaseException as error:
                primary.add_note(f"runtime.close failed: {type(error).__name__}: {error}")
                for note in getattr(error, "__notes__", ()) or ():
                    primary.add_note(note)
            raise
        return runtime

    async def create_member(self, context: TenantContext, *, workspace_root: Path,
                            profile: str, model: str | None, instructions: str, max_tokens: int | None = None) -> TenantRuntime:
        settings = self.settings.model_copy(deep=True)
        settings.agent.subagents_enabled = False
        settings.collaboration.enabled = False
        settings.mcp.enabled = False
        settings.tools.computer_use.enabled = False
        settings.agent.max_tool_rounds = settings.collaboration.max_job_rounds
        settings.runtime.max_run_tokens = min(settings.runtime.max_run_tokens, settings.collaboration.max_job_tokens)
        if max_tokens is not None:
            settings.runtime.max_run_tokens = min(settings.runtime.max_run_tokens, max_tokens)
        settings.runtime.max_run_seconds = min(settings.runtime.max_run_seconds, settings.collaboration.max_job_seconds)
        if model:
            if model not in {settings.llm.default_model, *settings.llm.model_providers}:
                raise ValueError("member model is not configured")
            settings.llm.default_model = model
        settings.agent.system_prompt += "\nYou are an independent assigned Agent. " + instructions
        tenant_id, workspace_id = context.tenant_id, context.workspace_id

        class BoundResolver:
            def resolve(self, scope, *, create=False):
                if (scope.tenant_id, scope.workspace_id) != (tenant_id, workspace_id):
                    raise ValueError("member workspace scope mismatch")
                return workspace_root

        factory = RuntimeFactory(settings=settings, database=self.database,
            workspace_resolver=BoundResolver(), secret_resolver=self.secret_resolver,
            sandbox_controller_factory=self._sandbox_controller_factory,
            computer_session_manager=self.computer_session_manager)
        runtime = await factory.create(context)
        from multiclaw.collaboration.permissions import MemberPermissionChecker
        runtime.scheduler.permission_checker = MemberPermissionChecker(
            guarded_tools={"write_file", "edit_file", "undo_edit", "shell", "code_exec"})
        allowed = {"read_file", "glob", "grep", "list_dir", "find_dir"}
        if profile == "writer":
            allowed |= {"write_file", "edit_file", "undo_edit", "shell", "code_exec"}
        elif profile != "reader":
            await runtime.close()
            raise ValueError("unknown member profile")
        for builder in runtime.registry.list_all():
            if builder.name not in allowed:
                runtime.registry.unregister(builder.name)
        return runtime

    def probe_startup(self) -> tuple[SandboxReadiness, tuple[Any, ...]]:
        event_bus = EventBus()
        controller = self._sandbox_controller_factory(self.workspace_resolver.root, event_bus)
        result: tuple[SandboxReadiness, tuple[Any, ...]] | None = None
        try:
            controller.initialize()
            readiness = controller.finalize_readiness()
            events = controller.drain_startup_events()
            self.last_computer_capability = self.computer_session_manager.probe_startup()
            result = (readiness, events)
        except BaseException as primary:
            try:
                controller.close()
            except BaseException as error:
                primary.add_note(
                    f"controller.close failed: {type(error).__name__}: {error}"
                )
            raise
        controller.close()
        assert result is not None
        return result

    def _build_agent(
        self,
        registry: ToolRegistry,
        scheduler: CoreToolScheduler,
        event_bus: EventBus,
        skill_manager: SkillManager,
        *,
        router: ModelRouter,
        planner: PlanGenerator,
        harness_overrides: dict[str, int] | None = None,
    ) -> MultiClawAgent:
        settings = self.settings
        if harness_overrides:
            from multiclaw.evolution.harness_params import apply_params
            try:
                settings = apply_params(self.settings, harness_overrides)
            except Exception as error:
                logger.warning("harness params rejected error_type=%s", type(error).__name__)

        async def knowledge_retriever(
            context: TenantContext,
            query: str,
            top_k: int,
        ) -> list[MemoryEntry]:
            vectors = await compute_embeddings(
                [query],
                settings=settings,
                secret_resolver=self.secret_resolver,
                context=context,
            )
            query_embedding = vectors[0] if vectors else None
            try:
                async with TenantUnitOfWork(self.database, context) as uow:
                    hits = await uow.knowledge.search(
                        query,
                        top_k=top_k,
                        query_embedding=query_embedding,
                    )
            except (sa_exc.OperationalError, sa_exc.ProgrammingError):
                return []
            return [
                MemoryEntry(
                    type="knowledge",
                    role="system",
                    content=f"[{hit.citation_label or hit.document_title}] {hit.content}",
                    metadata={
                        "collection_id": hit.collection_id,
                        "document_id": hit.document_id,
                        "source_path": hit.source_path,
                        "start_line": hit.start_line,
                        "end_line": hit.end_line,
                        "citation_label": hit.citation_label,
                        "score": hit.score,
                        "rerank_score": hit.rerank_score,
                    },
                )
                for hit in hits
            ]

        agent = MultiClawAgent(
            settings=settings,
            router=router,
            registry=registry,
            scheduler=scheduler,
            memory=_DatabaseBackedMemory(self.database),
            planner=planner,
            event_bus=event_bus,
            skill_manager=skill_manager,
            knowledge_retriever=knowledge_retriever,
        )
        provider = getattr(self, "evolution_experiences", None)
        if provider is not None:
            agent.context_builder.experience_provider = provider
        tracker = getattr(self, "evolution_service", None) or provider
        if tracker is not None:
            agent.evolution_tracker = tracker
        return agent

    async def _harness_overrides(self, context: TenantContext) -> dict[str, int]:
        facade = getattr(self, "evolution_facade", None)
        if facade is None:
            return {}
        return await facade.harness_params(context)

    async def _attach_evolved_skills(self, skill_manager: SkillManager, context: TenantContext) -> None:
        """Freeze the active evolved Skill snapshot into this runtime; failures never block creation."""
        facade = getattr(self, "evolution_facade", None)
        if facade is None:
            return
        try:
            bundle = await facade.snapshot(context)
            skill_manager.register_evolved(bundle.skills)
            skill_manager.evolution_bundle_digest = bundle.digest
            skill_manager.evolution_artifact_ids = {s.name: i for s, i in zip(bundle.skills, bundle.artifact_ids)}
        except Exception as error:
            logger.warning("evolution snapshot failed error_type=%s", type(error).__name__)

    def _build_router(self, context: TenantContext, *, settings: Settings | None = None) -> ModelRouter:
        effective = settings or self.settings

        async def credential_resolver(provider_name: str) -> ResolvedCredentials:
            provider_config = effective.llm.providers.get(provider_name, {})
            base_url = provider_config.get("base_url", "")
            api_key = provider_config.get("api_key", "")
            if self.secret_resolver is None:
                from multiclaw.secrets.resolver import SecretBytes

                return ResolvedCredentials(
                    provider_name=provider_name,
                    source="platform",
                    base_url=base_url,
                    api_key=SecretBytes(api_key.encode("utf-8")),
                )
            return await self.secret_resolver.resolve_credentials(
                context,
                provider_name=provider_name,
                base_url=base_url,
                platform_value=api_key,
            )

        return InferenceRouter(
            ModelRouter(effective, credential_resolver=credential_resolver),
            settings=effective,
            workspace_root=self.workspace_resolver.resolve(context),
        )

    def _build_scheduler(self, event_bus: EventBus) -> CoreToolScheduler:
        async def load_rules(context: TenantContext, tool_name: str):
            try:
                async with TenantUnitOfWork(self.database, context) as uow:
                    return await uow.permission_rules.list_rules(
                        tool_name=tool_name,
                        session_id=context.session_id,
                    )
            except (sa_exc.OperationalError, sa_exc.ProgrammingError):
                return []

        return CoreToolScheduler(
            permission_checker=PermissionChecker(
                guarded_tools={
                    "write_file",
                    "edit_file",
                    "undo_edit",
                    "shell",
                    "code_exec",
                    "browser_open",
                    "browser_click",
                    "browser_type",
                    "browser_scroll",
                    "browser_close",
                    "computer_action",
                },
                rule_loader=load_rules,
            ),
            execution_guard=ExecutionGuard(),
            audit_logger=ScopedAuditLogger(),
            event_bus=event_bus,
            database=self.database,
            settings=self.settings,
        )

    def _register_delegation(
        self,
        registry: ToolRegistry,
        scheduler: CoreToolScheduler,
        router: ModelRouter,
        event_router: EventRouter,
    ) -> None:
        service = getattr(self, "collaboration_service", None)
        if self.settings.collaboration.enabled and service is not None:
            from multiclaw.collaboration.tools import register_parent_tools
            register_parent_tools(registry, service)
        if not self.settings.agent.subagents_enabled:
            return
        runner = ReadOnlyDelegationRunner(
            settings=self.settings,
            router=router,
            registry=registry,
            scheduler=scheduler,
            event_router=event_router,
        )
        registry.register(DelegateTasksToolBuilder(settings=self.settings, runner=runner))

    def _build_registry(
        self,
        workspace_root: Path,
        event_bus: EventBus,
        sandbox_controller: SandboxController,
    ) -> ToolRegistry:
        del event_bus
        event_router = getattr(self, "_current_create_event_router", None)
        registry = ToolRegistry()
        read_builder = ReadFileToolBuilder(workspace_root)
        edit_builder = EditFileToolBuilder(workspace_root)
        registry.register(read_builder)
        registry.register(WriteFileToolBuilder(workspace_root, read_builder))
        registry.register(edit_builder)
        registry.register(UndoEditToolBuilder(workspace_root, edit_builder))
        registry.register(GlobToolBuilder(workspace_root))
        registry.register(ListDirToolBuilder(workspace_root))
        registry.register(GrepToolBuilder(workspace_root))
        registry.register(FindDirToolBuilder(workspace_root))

        if sandbox_controller.is_profile_ready(self.settings.governance.sandbox.profiles.shell):
            registry.register(
                ShellToolBuilder(
                    workspace_root,
                    sandbox_controller=sandbox_controller,
                    profile_name=self.settings.governance.sandbox.profiles.shell,
                )
            )
        else:
            sandbox_controller.record_blocked_capability(
                "shell",
                f"sandbox profile {self.settings.governance.sandbox.profiles.shell!r} is not ready",
            )

        if sandbox_controller.is_profile_ready(self.settings.governance.sandbox.profiles.code_exec):
            registry.register(
                CodeExecToolBuilder(
                    workspace_root,
                    sandbox_controller=sandbox_controller,
                    profile_name=self.settings.governance.sandbox.profiles.code_exec,
                )
            )
        else:
            sandbox_controller.record_blocked_capability(
                "code_exec",
                f"sandbox profile {self.settings.governance.sandbox.profiles.code_exec!r} is not ready",
            )

        registry.register(
            WebFetchToolBuilder(
                workspace_root,
                allow_private_networks=self.settings.tools.web_fetch_allow_private_networks,
            )
        )
        registry.register(WebSearchToolBuilder(workspace_root))
        if self._current_create_context is not None:
            registry.register(
                KnowledgeSearchToolBuilder(
                    database=self.database,
                    context=self._current_create_context,
                    settings=self.settings,
                    secret_resolver=self.secret_resolver,
                )
            )

        cu_settings = getattr(getattr(self.settings, "tools", None), "computer_use", None)
        if getattr(cu_settings, "enabled", False):
            from multiclaw.tools.browser import build_browser_tools
            from multiclaw.tools.computer import build_desktop_tools

            for builder in build_browser_tools(
                session_manager=self.computer_session_manager,
                workspace_root=workspace_root,
                default_context=self._current_create_context,
                event_router=event_router,
                secret_resolver=self.secret_resolver,
            ):
                registry.register(builder)

            has_vision_model = any(
                "vision" in (tags or [])
                for tags in (self.settings.llm.capability_tags or {}).values()
            )
            if getattr(cu_settings, "desktop_enabled", False) and has_vision_model:
                for builder in build_desktop_tools(
                    session_manager=self.computer_session_manager,
                    workspace_root=workspace_root,
                    default_context=self._current_create_context,
                    event_router=event_router,
                ):
                    registry.register(builder)
        return registry

    async def _load_workflow_counters(self, context: TenantContext):
        try:
            async with self.database.connect() as conn:
                repository = WorkflowRepository(
                    conn,
                    self.database.dialect,
                    self.settings.workflow.heartbeat_ms,
                    self.settings.workflow.lease_ttl_ms,
                )
                return await repository.get_runtime_counters(context)
        except (sa_exc.OperationalError, sa_exc.ProgrammingError) as error:
            if self._missing_workflow_table_name(error) == "agent_runs":
                from multiclaw.workflow.models import WorkflowRuntimeCounters

                return WorkflowRuntimeCounters()
            raise

    @staticmethod
    def _missing_workflow_table_name(error: BaseException) -> str | None:
        messages = []
        original = getattr(error, "orig", None)
        if original is not None:
            messages.extend(str(part) for part in getattr(original, "args", ()) if part is not None)
            messages.append(str(original))
        messages.append(str(error))

        for message in messages:
            sqlite_match = _SQLITE_MISSING_TABLE_RE.search(message)
            if sqlite_match:
                table = sqlite_match.group("table").split(".")[-1].strip("`\"' ")
                return table
            mysql_match = _MYSQL_MISSING_TABLE_RE.search(message)
            if mysql_match:
                return mysql_match.group("table").strip("`\"' ")
        return None

    def _build_mcp_manager(
        self,
        workspace_root: Path,
        event_bus: EventBus,
        registry: ToolRegistry,
        sandbox_controller: SandboxController,
    ) -> MCPClientManager | None:
        del event_bus
        if not self.settings.mcp.enabled:
            return None

        context = self._current_create_context
        manager = self._mcp_manager_factory(
            sandbox_controller=sandbox_controller,
            workspace_root=workspace_root,
            secret_resolver=self.secret_resolver,
            tenant_context=context,
        )
        if self._mcp_tool_registrar is not None:
            self._mcp_tool_registrar(
                registry=registry,
                mcp_manager=manager,
                config_path=self._config_path,
                sandbox_controller=sandbox_controller,
                workspace_root=workspace_root,
                mcp_profile_name=self.settings.governance.sandbox.profiles.mcp_stdio,
            )
        return manager

    def _default_sandbox_controller_factory(
        self,
        workspace_root: Path,
        event_bus: EventBus,
    ) -> SandboxController:
        return SandboxManager.create(
            settings=self.settings.governance.sandbox,
            debug=self.settings.app.debug,
            workspace_root=workspace_root,
            event_bus=event_bus,
            runner=SandboxProcessRunner(),
        )

    def _cleanup_create_failure(
        self,
        primary: BaseException,
        *,
        mcp_manager: MCPClientManager | None,
        skill_manager: SkillManager | None,
        registry: ToolRegistry | None,
        event_router: EventRouter,
        sandbox_controller: SandboxController | None,
    ) -> None:
        self._run_cleanup_phase(primary, "mcp_manager.stop", self._sync_cleanup, mcp_manager, "stop")
        self._run_cleanup_phase(primary, "skill_manager.close", self._sync_cleanup, skill_manager, "close")
        self._run_cleanup_phase(primary, "registry.clear", self._sync_cleanup, registry, "clear")
        self._run_cleanup_phase(primary, "event_router.clear", self._sync_cleanup, event_router, "clear")
        self._run_cleanup_phase(
            primary,
            "sandbox_controller.close",
            self._sync_cleanup,
            sandbox_controller,
            "close",
        )

    def _run_cleanup_phase(
        self,
        primary: BaseException,
        phase: str,
        cleanup: Callable[..., Any],
        *args: Any,
    ) -> None:
        try:
            cleanup(*args)
        except BaseException as error:
            primary.add_note(f"{phase} failed: {type(error).__name__}: {error}")

    @staticmethod
    def _sync_cleanup(owner: Any, method_name: str) -> None:
        if owner is None:
            return
        method = getattr(owner, method_name, None)
        if method is None:
            return
        result = method()
        if inspect.isawaitable(result):
            raise RuntimeError(f"{method_name} returned awaitable during sync cleanup")
