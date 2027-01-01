from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from multiclaw.api.dependencies import tenant_context, tenant_uow
from multiclaw.api.preferences import configured_model_ids
from multiclaw.tools._common import PathPolicy, VCS_DIRS
from multiclaw.events import EventScope, ScopedEvent
from multiclaw.memory import MemoryEntry, distill_and_save_memories
from multiclaw.observability import increment_metric, record_plan_operation, record_trace_event
from multiclaw.observability import observability_scope
from multiclaw.planner.models import (
    MaterializeInitialPlan,
    PlanTriggerMode,
    PlanningDecision,
    PlanningMode,
    PlanningRoute,
)
from multiclaw.planner.generator import PlanGenerationError, PlanGenerator
from multiclaw.planner.policy import PlanningPolicy, PlanningUnavailableError
from multiclaw.planner.service import PlanningService
from multiclaw.runtime.pool import RuntimeUnavailableError
from multiclaw.runtime.background import background_manager, background_response
from multiclaw.runtime.run_control import cancellation_status
from multiclaw.security.redaction import public_error_message, redact
from multiclaw.session import SessionStatus
from multiclaw.storage.repositories.memory import MemoryRepository
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.stream import DataStreamEncoder
from multiclaw.tenancy import TenantContext
from multiclaw.workflow.continuation import WorkflowContinuationService
from multiclaw.workflow.coordinator import WorkflowCoordinator
from multiclaw.workflow.models import (
    RecoveryAction,
    RecoveryOutcome,
    RunLease,
    RunLeaseHandle,
    RunStatus,
    StaleFenceError,
    TenantRunQuotaError,
)
from multiclaw.workflow.recovery import RecoveryService


logger = logging.getLogger("multiclaw")
router = APIRouter(prefix="/api")


class ContextReferenceRequest(BaseModel):
    kind: Literal["file", "doc", "skill"]
    ref_id: str = Field(..., min_length=1, max_length=512)
    label: str | None = Field(default=None, max_length=256)
    start_line: int | None = Field(default=None, ge=1, le=50_000)
    end_line: int | None = Field(default=None, ge=1, le=50_000)


class ChatRequest(BaseModel):
    message: str | None = None
    session_id: str | None = None
    id: str | None = None
    messages: list[dict[str, Any]] | None = None
    planning_mode: PlanningMode | None = None
    model: str | None = None
    context_refs: list[ContextReferenceRequest] = Field(default_factory=list, max_length=12)


def normalize_planning_request(
    message: str,
    requested: PlanningMode | None,
    default: PlanningMode,
) -> tuple[str, PlanningMode, PlanTriggerMode]:
    stripped = message.lstrip()
    if stripped.lower().startswith("plan:"):
        objective = stripped[5:].strip()
        if not objective:
            raise HTTPException(status_code=422, detail="Plan objective is empty")
        return objective, PlanningMode.ALWAYS, PlanTriggerMode.EXPLICIT
    mode = requested or default
    trigger = (
        PlanTriggerMode.EXPLICIT
        if requested is PlanningMode.ALWAYS
        else PlanTriggerMode.AUTOMATIC
    )
    return message, mode, trigger


def encode_session_metadata(session_payload: dict[str, Any]) -> str:
    return DataStreamEncoder.data_part(
        "data-session",
        session_payload,
        transient=True,
    )


def encode_run_metadata(session_id: str, run_id: str) -> str:
    return DataStreamEncoder.run_metadata(session_id, run_id)


def encode_scoped_event(event: ScopedEvent) -> str:
    safe_data = redact(event.data)
    if event.event_type == "computer.frame":
        return DataStreamEncoder.data_part("data-computer-frame", safe_data, transient=True)
    safe_event = event.model_copy(update={"data": safe_data})
    return DataStreamEncoder.scoped_event(safe_event)


def build_workflow_coordinator(database, settings, *, connection=None) -> WorkflowCoordinator:
    return WorkflowCoordinator(database, settings=settings, connection=connection)


def build_workflow_recovery_service(database, settings) -> RecoveryService:
    return RecoveryService(database, settings=settings)


def build_workflow_continuation_service(database, settings) -> WorkflowContinuationService:
    return WorkflowContinuationService(database, settings=settings)


async def _persist_unbound_failure_run(database, settings, context, runtime_instance_id: str) -> None:
    """Persist a terminal run/checkpoint without creating a partial Plan."""
    async with TenantUnitOfWork(
        database,
        context,
        planning_settings=settings.planning,
        workflow_settings=settings.workflow,
    ) as failure_uow:
        coordinator = WorkflowCoordinator(
            database,
            settings=settings,
            connection=failure_uow.conn,
        )
        lease = await coordinator.start_run_with_checkpoint(context, runtime_instance_id)
        await coordinator.finish_run_with_checkpoint(lease, RunStatus.FAILED_TERMINAL)


def stream_accepts_run_lease(handler) -> bool:
    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError):
        return False

    return _accepts_keyword(signature, "run_lease")


def _accepts_keyword(signature: inspect.Signature, keyword: str) -> bool:
    if keyword in signature.parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )


_MAX_CONTEXT_REF_TOTAL_CHARS = 24_000
_MAX_CONTEXT_REF_ITEM_CHARS = 8_000
_IGNORED_REF_DIRS = VCS_DIRS | {"node_modules", ".venv", "venv", "__pycache__", "dist", "build"}


def _resolve_chat_workspace_root(request: Request, runtime: Any, context: TenantContext) -> Path | None:
    ws_root = getattr(runtime, "workspace_root", None)
    if ws_root is not None:
        return Path(ws_root)
    resolver = getattr(request.app.state, "workspace_resolver", None)
    if resolver is not None:
        return resolver.resolve(context, create=False)
    factory = getattr(request.app.state, "runtime_factory", None)
    resolver = getattr(factory, "workspace_resolver", None)
    if resolver is not None:
        return resolver.resolve(context, create=False)
    base_root = getattr(request.app.state, "workspace_root", None)
    if base_root is not None:
        from multiclaw.tenancy import WorkspaceResolver

        return WorkspaceResolver(Path(base_root)).resolve(context, create=False)
    return None


async def _resolve_context_refs(
    refs: list[ContextReferenceRequest],
    *,
    request: Request,
    runtime: Any,
    context: TenantContext,
    uow: TenantUnitOfWork,
    disabled_skills: set[str],
) -> tuple[list[tuple[str, str]], list[dict[str, Any]], list[str]]:
    if not refs:
        return [], [], []

    pinned_context: list[tuple[str, str]] = []
    pinned_summaries: list[dict[str, Any]] = []
    pinned_skills: list[str] = []
    remaining_chars = _MAX_CONTEXT_REF_TOTAL_CHARS

    ws_root = _resolve_chat_workspace_root(request, runtime, context)
    resolved_root = ws_root.resolve() if ws_root is not None and ws_root.exists() else None
    policy = (
        PathPolicy(
            workspace_root=resolved_root,
            deny_patterns=["*/.git/*", "*/.env", "*/.env.*"],
        )
        if resolved_root is not None
        else None
    )

    for ref in refs:
        if ref.kind == "skill":
            skill_name = ref.ref_id.strip()
            if not skill_name or skill_name in disabled_skills:
                continue
            if skill_name not in pinned_skills:
                pinned_skills.append(skill_name)
                pinned_summaries.append(
                    {
                        "kind": "skill",
                        "ref_id": skill_name,
                        "label": ref.label or f"/{skill_name}",
                    }
                )
            continue

        if ref.kind == "file":
            if resolved_root is None or policy is None:
                raise HTTPException(status_code=404, detail="Workspace not found")
            candidate = (resolved_root / ref.ref_id.strip()).resolve()
            try:
                rel = candidate.relative_to(resolved_root)
            except ValueError as exc:
                raise HTTPException(status_code=403, detail="Access to referenced file is denied") from exc
            if (
                candidate.is_symlink()
                or any(p in _IGNORED_REF_DIRS or p.startswith(".env") for p in rel.parts)
                or policy.validate_read(candidate) is not None
            ):
                raise HTTPException(status_code=403, detail="Access to referenced file is denied")
            if not candidate.exists() or not candidate.is_file():
                raise HTTPException(status_code=404, detail="Referenced file not found")
            raw_bytes = candidate.read_bytes()
            if b"\x00" in raw_bytes:
                raise HTTPException(status_code=415, detail="Binary file reference is not supported")
            try:
                text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise HTTPException(status_code=415, detail="Non-UTF-8 file reference is not supported") from exc
            lines = text.splitlines()
            eff_start = ref.start_line or 1
            eff_end = min(len(lines), ref.end_line or len(lines)) if lines else 0
            if eff_start > 1 or (ref.end_line is not None and eff_end >= eff_start):
                selected = "\n".join(
                    f"{idx}: {lines[idx - 1]}"
                    for idx in range(max(1, eff_start), max(eff_start, eff_end) + 1)
                    if idx <= len(lines)
                )
                label = f"{rel.as_posix()}#L{eff_start}-L{eff_end}"
            else:
                selected = text
                label = rel.as_posix()
            safe_body = str(redact(selected))[: min(_MAX_CONTEXT_REF_ITEM_CHARS, max(0, remaining_chars))]
            if safe_body:
                remaining_chars -= len(safe_body)
                pinned_context.append((label, safe_body))
            pinned_summaries.append(
                {
                    "kind": "file",
                    "ref_id": rel.as_posix(),
                    "label": label,
                    "start_line": ref.start_line,
                    "end_line": ref.end_line,
                }
            )
            continue

        if ref.kind == "doc":
            doc_id = ref.ref_id.strip()
            doc = await uow.knowledge.get_document(doc_id)
            if doc is None:
                raise HTTPException(status_code=404, detail="Referenced document not found")
            chunks = await uow.knowledge.list_document_chunks(doc_id, limit=6)
            joined = "\n\n".join(
                f"[{c['citation_label']}]\n{c['content']}" for c in chunks
            )
            label = doc.source_path or doc.title
            safe_body = str(redact(joined))[: min(_MAX_CONTEXT_REF_ITEM_CHARS, max(0, remaining_chars))]
            if safe_body:
                remaining_chars -= len(safe_body)
                pinned_context.append((label, safe_body))
            pinned_summaries.append(
                {
                    "kind": "doc",
                    "ref_id": doc_id,
                    "label": label,
                }
            )

    return pinned_context, pinned_summaries, pinned_skills


async def iterate_message_stream(
    handler,
    user_input: str,
    *,
    context,
    run_lease: RunLease,
    run_lease_handle: RunLeaseHandle,
    workflow_recovery=None,
    workflow_continuation=None,
    persisted_user_turn_index: int | None = None,
    model: str | None = None,
    fallback_models: list[str] | None = None,
    disabled_mcp_servers: list[str] | None = None,
    disabled_skills: list[str] | None = None,
    pinned_context: list[tuple[str, str]] | None = None,
    pinned_ref_summaries: list[dict[str, Any]] | None = None,
    pinned_skills: list[str] | None = None,
    custom_instructions: str | None = None,
):
    signature = inspect.signature(handler)
    kwargs = {"context": context}
    if _accepts_keyword(signature, "run_lease"):
        kwargs["run_lease"] = run_lease
    if _accepts_keyword(signature, "run_lease_handle"):
        kwargs["run_lease_handle"] = run_lease_handle
    if _accepts_keyword(signature, "workflow_recovery") and workflow_recovery is not None:
        kwargs["workflow_recovery"] = workflow_recovery
    if _accepts_keyword(signature, "workflow_continuation") and workflow_continuation is not None:
        kwargs["workflow_continuation"] = workflow_continuation
    if _accepts_keyword(signature, "persisted_user_turn_index") and persisted_user_turn_index is not None:
        kwargs["persisted_user_turn_index"] = persisted_user_turn_index
    if _accepts_keyword(signature, "model") and model is not None:
        kwargs["model"] = model
    if _accepts_keyword(signature, "fallback_models") and fallback_models is not None:
        kwargs["fallback_models"] = fallback_models
    if _accepts_keyword(signature, "disabled_mcp_servers") and disabled_mcp_servers is not None:
        kwargs["disabled_mcp_servers"] = disabled_mcp_servers
    if _accepts_keyword(signature, "disabled_skills") and disabled_skills is not None:
        kwargs["disabled_skills"] = disabled_skills
    if _accepts_keyword(signature, "pinned_context") and pinned_context is not None:
        kwargs["pinned_context"] = pinned_context
    if _accepts_keyword(signature, "pinned_ref_summaries") and pinned_ref_summaries is not None:
        kwargs["pinned_ref_summaries"] = pinned_ref_summaries
    if _accepts_keyword(signature, "pinned_skills") and pinned_skills is not None:
        kwargs["pinned_skills"] = pinned_skills
    if _accepts_keyword(signature, "custom_instructions") and custom_instructions is not None:
        kwargs["custom_instructions"] = custom_instructions
    async for item in handler(user_input, **kwargs):
        yield item


async def _chat(
    req: ChatRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow, scope="function"),
):
    message = _resolve_chat_message(req)
    requested_model: str | None = None
    if req.model is not None:
        requested_model = req.model.strip()
        if not requested_model or requested_model not in set(configured_model_ids(request.app.state.settings)):
            raise HTTPException(status_code=422, detail=f"Unknown model: {req.model}")
    has_session_id = req.session_id is not None
    has_id_alias = req.id is not None
    requested_session_id = req.session_id if has_session_id else req.id

    if has_session_id or has_id_alias:
        if not requested_session_id:
            increment_metric(
                "multiclaw_scope_fk_rejections_total",
                labels={"backend": "unknown", "operation": "chat_session_lookup", "status": "error", "error_class": "scope_fk_rejection"},
            )
            raise HTTPException(status_code=404, detail="session not found")
        session = await uow.sessions.get(requested_session_id)
        if session is None:
            increment_metric(
                "multiclaw_scope_fk_rejections_total",
                labels={"backend": "unknown", "operation": "chat_session_lookup", "status": "error", "error_class": "scope_fk_rejection"},
            )
            raise HTTPException(status_code=404, detail="session not found")
        if session.status == SessionStatus.ARCHIVED:
            raise HTTPException(status_code=409, detail="session is archived")
        if session.metadata.get("kind") == "agent_job":
            raise HTTPException(status_code=409, detail="use the Agent controls for this internal session")
    else:
        session = await uow.sessions.create()

    session = await uow.sessions.touch_message(session.id, message)
    assert session is not None
    run_id = str(uuid4())
    run_context = context.for_run(session.id, run_id)
    background_manager(request).bind_setup_run(run_context)
    runtime = await request.app.state.runtime_pool.acquire(run_context)
    session_memory = MemoryRepository(
        uow.conn,
        context.for_session(session.id),
        request.app.state.database.dialect,
    )
    recent_messages = await session_memory.recent(limit=1, entry_type="chat_message")
    user_turn_index = (recent_messages[0].turn_index + 1) if recent_messages else 1
    prefs = await uow.preferences.get() if hasattr(uow, "preferences") else None
    disabled_skills = list(prefs.disabled_skills) if prefs is not None else []
    pinned_context, pinned_ref_summaries, pinned_skills = await _resolve_context_refs(
        req.context_refs,
        request=request,
        runtime=runtime,
        context=context,
        uow=uow,
        disabled_skills=set(disabled_skills),
    )
    user_meta = (
        {"parts": [{"type": "data-context-refs", "data": {"pinned": pinned_ref_summaries}}]}
        if pinned_ref_summaries
        else {}
    )
    saved_user = await session_memory.save(
        MemoryEntry(
            content=message,
            type="chat_message",
            role="user",
            session_id=session.id,
            turn_index=user_turn_index,
            metadata=user_meta,
        )
    )
    # Source user turn is committed before any model call. This ID is used as
    # the durable Plan provenance reference.
    await uow.commit()

    effective_model = (
        requested_model
        or (prefs.default_model if prefs is not None else None)
        or request.app.state.settings.llm.default_model
    )
    effective_planning_default = request.app.state.settings.planning.default_mode
    if prefs is not None and prefs.default_planning_mode:
        effective_planning_default = PlanningMode(prefs.default_planning_mode)
    effective_fallbacks = (
        list(prefs.fallback_models)
        if prefs is not None and prefs.fallback_models
        else list(getattr(request.app.state.settings.llm, "fallback_models", []) or [])
    )
    disabled_mcp_servers = list(prefs.disabled_mcp_servers) if prefs is not None else []
    disabled_skills = list(prefs.disabled_skills) if prefs is not None else []
    custom_instructions = getattr(prefs, "custom_instructions", None) if prefs is not None else None

    from multiclaw.runtime.inference import inference_scope
    with inference_scope(run_context, settings=request.app.state.settings,
            database=request.app.state.database, workspace_root=getattr(runtime, "workspace_root", None)) as inference_budget:
        inference_budget.objective = message
        async with asyncio.timeout(request.app.state.settings.runtime.max_run_seconds):
            objective, planning_mode, trigger_mode = normalize_planning_request(
                message,
                req.planning_mode,
                effective_planning_default,
            )
            planning_policy = getattr(runtime, "planning_policy", None)
            if planning_policy is None:
                # Test doubles and legacy runtimes may expose only the execution
                # agent, without a model router or planning components. Preserve the
                # existing direct-chat path for those runtimes instead of failing
                # during policy bootstrap.
                agent_router = getattr(runtime.agent, "router", None)
                if agent_router is None:
                    if planning_mode is PlanningMode.ALWAYS:
                        raise HTTPException(status_code=503, detail="planning is unavailable")
                    planning_decision = PlanningDecision(
                        mode=PlanningRoute.DIRECT,
                        reason="planning components unavailable",
                    )
                else:
                    planning_policy = PlanningPolicy(
                        agent_router,
                        default_model=effective_model,
                        classification_model=request.app.state.settings.planning.classification_model,
                        enabled=request.app.state.settings.planning.enabled,
                    )
            elif isinstance(planning_policy, PlanningPolicy) and effective_model != planning_policy._default_model:
                planning_policy = PlanningPolicy(
                    planning_policy._router,
                    default_model=effective_model,
                    classification_model=planning_policy._classification_model,
                    enabled=planning_policy._enabled,
                )
            if planning_policy is not None:
                try:
                    planning_decision = await planning_policy.decide(objective, planning_mode)
                except PlanningUnavailableError as error:
                    record_plan_operation(
                        "classification",
                        status="failed",
                        error_class="planning_unavailable",
                        attributes={"error": str(error)},
                    )
                    raise HTTPException(status_code=503, detail="planning is unavailable") from error

            record_plan_operation(
                "classification",
                status="succeeded",
                attributes={"route": planning_decision.mode.value},
            )

            if planning_decision.mode is PlanningRoute.PLAN:
                generator = getattr(runtime, "plan_generator", None)
                if generator is None:
                    generator = getattr(getattr(runtime, "plan_execution", None), "planning_service", None)
                    generator = getattr(generator, "_generator", None)
                if isinstance(generator, PlanGenerator) and effective_model != generator._default_model:
                    generator = PlanGenerator(
                        generator._router,
                        default_model=effective_model,
                        generation_model=generator._generation_model,
                    )
                service = getattr(getattr(runtime, "plan_execution", None), "planning_service", None)
                if service is None:
                    service = PlanningService(
                        request.app.state.database,
                        settings=request.app.state.settings,
                        generator=generator,
                    )

                async def failed_plan_stream(error: BaseException):
                    enc = DataStreamEncoder()
                    yield enc.start()
                    yield encode_session_metadata(session.model_dump(mode="json"))
                    yield encode_run_metadata(session.id, run_id)
                    yield enc.error(public_error_message(error))
                    yield enc.finish("stop")

                try:
                    generated = await generator.generate(
                        objective,
                        max_steps=request.app.state.settings.planning.max_steps,
                        max_depth=request.app.state.settings.planning.max_dependency_depth,
                        max_attempts=request.app.state.settings.planning.max_step_attempts,
                    )
                except PlanGenerationError as error:
                    record_plan_operation(
                        "generation",
                        status="failed",
                        error_class="generation_error",
                        attributes={"error": str(error), "run_id": run_id},
                    )
                    # A Plan route that cannot produce a valid draft is terminal. It
                    # must not be disguised as direct execution, including auto mode.
                    await _persist_unbound_failure_run(
                        request.app.state.database,
                        request.app.state.settings,
                        run_context,
                        runtime.runtime_instance_id,
                    )
                    return await background_response(
                        request, run_context, failed_plan_stream(error),
                        headers={"X-Vercel-AI-Data-Stream": "v1"},
                    )
                except Exception as error:
                    record_plan_operation(
                        "generation",
                        status="failed",
                        error_class=type(error).__name__,
                        attributes={"error": str(error), "run_id": run_id},
                    )
                    # Unexpected generator failures are still a failed Plan request,
                    # but only the generator's explicit terminal error gets an
                    # unbound run/checkpoint (the durable contract).
                    return await background_response(
                        request, run_context, failed_plan_stream(error),
                        headers={"X-Vercel-AI-Data-Stream": "v1"},
                    )

                try:
                    draft = service.draft_from_generated(generated)
                    materialized = await service.materialize_initial(
                        MaterializeInitialPlan(
                            context=run_context,
                            runtime_instance_id=runtime.runtime_instance_id,
                            source_message_id=saved_user.id,
                            assistant_turn_index=user_turn_index + 1,
                            trigger_mode=trigger_mode,
                            draft=draft,
                        )
                    )
                except Exception as error:
                    record_plan_operation(
                        "materialization",
                        status="failed",
                        error_class=type(error).__name__,
                        attributes={"error": str(error), "run_id": run_id},
                    )
                    # materialize_initial owns one transaction; on failure its UoW
                    # rolls back Plan/version/steps/run/checkpoint/reference rows. Do
                    # not add an unrelated unbound run here.
                    return await background_response(
                        request, run_context, failed_plan_stream(error),
                        headers={"X-Vercel-AI-Data-Stream": "v1"},
                    )

                record_plan_operation(
                    "materialization",
                    status="succeeded",
                    attributes={
                        "plan_id": materialized.plan.plan_id,
                        "run_id": run_id,
                    },
                )

                async def plan_stream():
                    enc = DataStreamEncoder()
                    yield enc.start()
                    yield encode_session_metadata(session.model_dump(mode="json"))
                    yield encode_run_metadata(session.id, run_id)
                    yield enc.plan_created(materialized.reference.model_dump(mode="json"))
                    yield enc.finish("tool-calls")
                # ``materialize_initial`` has committed and closed its transaction by
                # this point. Publish the lifecycle event only after that commit so
                # subscribers never observe a Plan that can still roll back.
                await runtime.event_router.publish(materialized.event)
                return await background_response(
                    request, run_context, plan_stream(),
                    headers={"X-Vercel-AI-Data-Stream": "v1"},
                )

            # Direct route continues through the existing workflow/agent stream using
            # the original user message (the normalized objective is only for policy).
            # The source-message transaction is already committed. Use a fresh
            # coordinator/transaction for the direct run boundary.
            workflow = build_workflow_coordinator(
                request.app.state.database,
                request.app.state.settings,
            )
            workflow_continuation = build_workflow_continuation_service(
                request.app.state.database,
                request.app.state.settings,
            )
            workflow_recovery = build_workflow_recovery_service(
                request.app.state.database,
                request.app.state.settings,
            )

            async def _cleanup_prestream_failure(
                primary: BaseException,
                *,
                workflow_lease,
                recovery_outcome: RecoveryOutcome | None,
            ) -> None:
                target = RunStatus.FAILED_TERMINAL
                if recovery_outcome is not None and recovery_outcome.status in {
                    RunStatus.BLOCKED_CORRUPT,
                    RunStatus.BLOCKED_INCOMPATIBLE,
                }:
                    target = recovery_outcome.status

                coordinator = build_workflow_coordinator(
                    request.app.state.database,
                    request.app.state.settings,
                )
                try:
                    await coordinator.finish_run_with_checkpoint(workflow_lease, target)
                    return
                except Exception:
                    primary.add_note("pre-stream terminal checkpoint cleanup failed")
                try:
                    await coordinator.finish_run(workflow_lease, target)
                except Exception:
                    primary.add_note("pre-stream terminal state cleanup failed")

            workflow_lease = None
            try:
                workflow_lease = await workflow.start_run_with_checkpoint(
                    run_context,
                    runtime.runtime_instance_id,
                )
                live_recovery = await workflow_recovery.validate_live_run(run_context)
                if live_recovery.action is not RecoveryAction.RESUME_MODEL:
                    raise RuntimeError("live workflow checkpoint validation failed")
            except TenantRunQuotaError as error:
                raise HTTPException(status_code=429, detail=str(error)) from error
            except Exception as error:
                if workflow_lease is not None:
                    await _cleanup_prestream_failure(
                        error,
                        workflow_lease=workflow_lease,
                        recovery_outcome=locals().get("live_recovery"),
                    )
                raise

            try:
                run_lease = runtime.begin_run()
            except RuntimeError as error:
                if workflow_lease is not None:
                    await build_workflow_coordinator(
                        request.app.state.database,
                        request.app.state.settings,
                    ).finish_run_with_checkpoint(workflow_lease, RunStatus.CANCELLED)
                if str(error) == "runtime is unavailable":
                    raise RuntimeUnavailableError(
                        request.app.state.runtime_pool.idle_ttl_ms // 1000 or 1
                    ) from error
                raise

            async def event_stream():
                async with observability_scope(
                    metrics=getattr(request.app.state, "operational_metrics", None),
                    trace_sink=getattr(request.app.state, "trace_sink", None),
                ):
                    logger.info("SSE stream started session=%s run=%s", session.id, run_id)
                    enc = DataStreamEncoder()
                    text_part_id: str | None = None
                    reasoning_part_id: str | None = None
                    step_open = False
                    pending_tool_results = 0
                    emitted_tool_inputs: set[str] = set()
                    subscription = None
                    stream_task: asyncio.Task | None = None
                    heartbeat_task: asyncio.Task | None = None
                    assert workflow_lease is not None
                    workflow_lease_handle = RunLeaseHandle(workflow_lease)
                    terminal_persisted = False
                    fence_lost = False
                    awaiting_user_paused = False
                    last_context_recall: dict[str, Any] | None = None

                    async def persist_terminal(status: RunStatus) -> None:
                        nonlocal terminal_persisted
                        if terminal_persisted:
                            return
                        await workflow_lease_handle.refresh(
                            lambda lease: build_workflow_coordinator(
                                request.app.state.database,
                                request.app.state.settings,
                            ).finish_run_with_checkpoint(lease, status)
                        )
                        terminal_persisted = True

                    def close_text_part() -> list[str]:
                        nonlocal text_part_id
                        if text_part_id is None:
                            return []
                        chunks = [enc.text_end(text_part_id)]
                        text_part_id = None
                        return chunks

                    def close_reasoning_part() -> list[str]:
                        nonlocal reasoning_part_id
                        if reasoning_part_id is None:
                            return []
                        chunks = [enc.reasoning_end(reasoning_part_id)]
                        reasoning_part_id = None
                        return chunks

                    def close_open_parts() -> list[str]:
                        return [*close_reasoning_part(), *close_text_part()]

                    def open_step() -> list[str]:
                        nonlocal step_open
                        if step_open:
                            return []
                        step_open = True
                        return [enc.start_step()]

                    def close_step() -> list[str]:
                        nonlocal step_open
                        if not step_open:
                            return []
                        step_open = False
                        return [enc.finish_step()]

                    def drain_event_queue() -> list[str]:
                        chunks: list[str] = []
                        while not event_queue.empty():
                            evt = event_queue.get_nowait()
                            chunks.append(encode_scoped_event(evt))
                            if evt.event_type == "tool.awaiting_approval":
                                chunks.extend(open_step())
                                chunks.extend(close_open_parts())
                                approval_id = evt.data.get("approval_id") or evt.data.get("request_id") or ""
                                tool_call_id = (
                                    evt.data.get("call_id")
                                    or evt.data.get("tool_call_id")
                                    or approval_id
                                    or ""
                                )
                                if tool_call_id and tool_call_id not in emitted_tool_inputs:
                                    emitted_tool_inputs.add(tool_call_id)
                                    chunks.append(
                                        enc.tool_input_available(
                                            tool_call_id,
                                            evt.data.get("tool", ""),
                                            redact(evt.data.get("params", {})),
                                        )
                                    )
                                chunks.append(
                                    enc.tool_approval_request(
                                        approval_id,
                                        tool_call_id,
                                    )
                                )
                        return chunks

                    try:
                        token_queue: asyncio.Queue[dict] = asyncio.Queue()
                        event_queue: asyncio.Queue[ScopedEvent] = asyncio.Queue()
                        heartbeat_stop = asyncio.Event()

                        async def collector(event: ScopedEvent):
                            await event_queue.put(event)

                        subscription = runtime.event_router.subscribe(EventScope.from_context(run_context), collector)

                        async def run_stream():
                            try:
                                async for item in iterate_message_stream(
                                    runtime.agent.handle_message_stream,
                                    message,
                                    context=run_context,
                                    run_lease=await workflow_lease_handle.current(),
                                    run_lease_handle=workflow_lease_handle,
                                    workflow_recovery=workflow_recovery,
                                    workflow_continuation=workflow_continuation,
                                    persisted_user_turn_index=user_turn_index,
                                    model=effective_model,
                                    fallback_models=effective_fallbacks,
                                    disabled_mcp_servers=disabled_mcp_servers,
                                    disabled_skills=disabled_skills,
                                    pinned_context=pinned_context,
                                    pinned_ref_summaries=pinned_ref_summaries,
                                    pinned_skills=pinned_skills,
                                    custom_instructions=custom_instructions,
                                ):
                                    await token_queue.put(item)
                            except Exception as exc:
                                logger.error("stream error error_type=%s", type(exc).__name__)
                                await token_queue.put({"type": "error", "content": public_error_message(exc)})

                        async def heartbeat_run_lease() -> None:
                            nonlocal fence_lost
                            interval_seconds = max(
                                0.001,
                                request.app.state.settings.workflow.heartbeat_ms / 1000,
                            )
                            while True:
                                try:
                                    await asyncio.wait_for(heartbeat_stop.wait(), timeout=interval_seconds)
                                    return
                                except asyncio.TimeoutError:
                                    pass
                                if terminal_persisted:
                                    continue
                                try:
                                    await workflow_lease_handle.refresh(
                                        lambda lease: build_workflow_coordinator(
                                            request.app.state.database,
                                            request.app.state.settings,
                                        ).heartbeat(lease)
                                    )
                                except StaleFenceError as exc:
                                    fence_lost = True
                                    increment_metric(
                                        "multiclaw_stale_fence_total",
                                        labels={"backend": "unknown", "operation": "chat_heartbeat", "status": "error", "error_class": "stale_fence"},
                                    )
                                    record_trace_event("stale_fence", attributes={"operation": "chat_heartbeat", "error": str(exc)})
                                    logger.error("run lease heartbeat lost current fence")
                                    if stream_task is not None:
                                        stream_task.cancel()
                                    await token_queue.put({"type": "error", "content": public_error_message(exc)})
                                    return
                                except Exception as exc:
                                    logger.error("run lease heartbeat failed error_type=%s", type(exc).__name__)
                                    await token_queue.put({"type": "error", "content": public_error_message(exc)})
                                    return

                        stream_task = asyncio.create_task(run_stream())
                        heartbeat_task = asyncio.create_task(heartbeat_run_lease())

                        yield enc.start()
                        yield encode_session_metadata(session.model_dump(mode="json"))
                        yield encode_run_metadata(session.id, run_id)
                        for chunk in open_step():
                            yield chunk

                        while True:
                            while True:
                                try:
                                    item = token_queue.get_nowait()
                                except asyncio.QueueEmpty:
                                    break

                                if item["type"] == "token":
                                    for chunk in open_step():
                                        yield chunk
                                    for chunk in close_reasoning_part():
                                        yield chunk
                                    if text_part_id is None:
                                        text_part_id = uuid4().hex
                                        yield enc.text_start(text_part_id)
                                    yield enc.text_delta(text_part_id, item["content"])
                                elif item["type"] == "context_recall":
                                    raw_recall = item.get("data") if isinstance(item.get("data"), dict) else {}
                                    safe_recall = redact(raw_recall)
                                    last_context_recall = (
                                        safe_recall if isinstance(safe_recall, dict) else dict(raw_recall)
                                    )
                                    yield enc.data_part("data-context-recall", last_context_recall)
                                elif item["type"] == "done":
                                    done_data = item.get("data") if isinstance(item.get("data"), dict) else {}
                                    if done_data.get("state") == RunStatus.AWAITING_USER.value:
                                        awaiting_user_paused = True
                                        while pending_tool_results > 0:
                                            pending_tool_results -= 1
                                            run_lease.mark_tool_execution_finished()
                                        run_lease.mark_awaiting_user(checkpoint_persisted=True)
                                        for chunk in drain_event_queue():
                                            yield chunk
                                        for chunk in close_open_parts():
                                            yield chunk
                                        for chunk in close_step():
                                            yield chunk
                                        yield enc.finish("tool-calls")
                                        return
                                    if fence_lost:
                                        continue
                                    await persist_terminal(RunStatus.COMPLETED)
                                    if last_context_recall is None and pinned_ref_summaries:
                                        safe_pinned = redact({"pinned": pinned_ref_summaries, "memories": [], "knowledge": []})
                                        last_context_recall = safe_pinned if isinstance(safe_pinned, dict) else {
                                            "pinned": pinned_ref_summaries,
                                            "memories": [],
                                            "knowledge": [],
                                        }
                                        yield enc.data_part("data-context-recall", last_context_recall)

                                    should_distill = getattr(
                                        request.app.state.settings.memory, "auto_distill_enabled", True
                                    )
                                    if last_context_recall is not None or should_distill:
                                        try:
                                            async with TenantUnitOfWork(
                                                request.app.state.database,
                                                context,
                                                planning_settings=request.app.state.settings.planning,
                                                workflow_settings=request.app.state.settings.workflow,
                                            ) as mem_uow:
                                                if last_context_recall is not None:
                                                    recalled_mems = last_context_recall.get("memories")
                                                    if isinstance(recalled_mems, list):
                                                        mem_ids = [
                                                            str(m["id"])
                                                            for m in recalled_mems
                                                            if isinstance(m, dict) and m.get("id")
                                                        ]
                                                        await mem_uow.memory.record_recalls(mem_ids)
                                                    sess_mem = MemoryRepository(
                                                        mem_uow.conn,
                                                        context.for_session(session.id),
                                                        request.app.state.database.dialect,
                                                    )
                                                    recent_chat = await sess_mem.recent(limit=4, entry_type="chat_message")
                                                    target_assistant = next(
                                                        (
                                                            msg
                                                            for msg in recent_chat
                                                            if msg.role == "assistant" and msg.turn_index > user_turn_index
                                                        ),
                                                        None,
                                                    )
                                                    if target_assistant is not None:
                                                        meta = dict(target_assistant.metadata)
                                                        existing_parts = meta.get("parts")
                                                        parts_list = list(existing_parts) if isinstance(existing_parts, list) else []
                                                        if not any(
                                                            isinstance(p, dict) and p.get("type") == "data-context-recall"
                                                            for p in parts_list
                                                        ):
                                                            parts_list.append(
                                                                {
                                                                    "type": "data-context-recall",
                                                                    "data": last_context_recall,
                                                                }
                                                            )
                                                            meta["parts"] = parts_list
                                                            await sess_mem.save(
                                                                target_assistant.model_copy(update={"metadata": meta})
                                                            )
                                                if should_distill:
                                                    await distill_and_save_memories(
                                                        mem_uow,
                                                        user_text=message,
                                                        assistant_text=str(item.get("content") or ""),
                                                        session_id=session.id,
                                                        router=getattr(request.app.state, "distill_router", None),
                                                        model=effective_model,
                                                    )
                                        except Exception:
                                            logger.debug(
                                                "post-turn memory update skipped for session=%s",
                                                session.id,
                                                exc_info=True,
                                            )
                                    for chunk in drain_event_queue():
                                        yield chunk
                                    for chunk in close_open_parts():
                                        yield chunk
                                    for chunk in close_step():
                                        yield chunk
                                    yield enc.finish("stop")
                                    return
                                elif item["type"] == "error":
                                    if not fence_lost:
                                        await persist_terminal(RunStatus.FAILED_TERMINAL)
                                    for chunk in drain_event_queue():
                                        yield chunk
                                    for chunk in close_open_parts():
                                        yield chunk
                                    for chunk in close_step():
                                        yield chunk
                                    yield enc.error(item["content"])
                                    return
                                elif item["type"] == "tool_call":
                                    for chunk in open_step():
                                        yield chunk
                                    for chunk in close_open_parts():
                                        yield chunk
                                    pending_tool_results += 1
                                    run_lease.mark_tool_execution_started()
                                    tool_call_id = item.get("call_id") or uuid4().hex
                                    emitted_tool_inputs.add(tool_call_id)
                                    yield enc.tool_input_available(
                                        tool_call_id,
                                        item["name"],
                                        redact(item.get("arguments", {})),
                                    )
                                elif item["type"] == "tool_result":
                                    for chunk in close_open_parts():
                                        yield chunk
                                    tool_call_id = item.get("call_id", "")
                                    if item.get("is_error", False):
                                        yield enc.tool_output_error(tool_call_id, public_error_message(RuntimeError(str(item.get("content", "")))))
                                    else:
                                        yield enc.tool_output_available(
                                            tool_call_id,
                                            {"content": item.get("content", "")},
                                        )
                                    if pending_tool_results > 0:
                                        pending_tool_results -= 1
                                        run_lease.mark_tool_execution_finished()
                                    if pending_tool_results == 0:
                                        for chunk in close_step():
                                            yield chunk
                                elif item["type"] == "reasoning":
                                    for chunk in open_step():
                                        yield chunk
                                    for chunk in close_text_part():
                                        yield chunk
                                    if reasoning_part_id is None:
                                        reasoning_part_id = uuid4().hex
                                        yield enc.reasoning_start(reasoning_part_id)
                                    yield enc.reasoning_delta(reasoning_part_id, item["content"])
                                else:
                                    yield enc.data_part("data-state", {"item": redact(item)}, transient=True)

                            for chunk in drain_event_queue():
                                yield chunk
                            if stream_task.done():
                                # A producer can publish its final queue item
                                # between the last nonblocking drain and this
                                # completion check. Yield once so that item is
                                # interpreted before a generic stop finish.
                                if not token_queue.empty():
                                    continue
                                await asyncio.sleep(0)
                                if not token_queue.empty():
                                    continue
                                exc = stream_task.exception()
                                if exc:
                                    if not fence_lost:
                                        await persist_terminal(RunStatus.FAILED_TERMINAL)
                                    for chunk in drain_event_queue():
                                        yield chunk
                                    for chunk in close_open_parts():
                                        yield chunk
                                    for chunk in close_step():
                                        yield chunk
                                    yield enc.error(public_error_message(exc))
                                else:
                                    for chunk in drain_event_queue():
                                        yield chunk
                                    for chunk in close_open_parts():
                                        yield chunk
                                    for chunk in close_step():
                                        yield chunk
                                    yield enc.finish("stop")
                                return

                            await asyncio.sleep(0.02)
                    finally:
                        if heartbeat_task is not None:
                            heartbeat_stop.set()
                            await asyncio.gather(heartbeat_task, return_exceptions=True)
                        if stream_task is not None:
                            stream_task.cancel()
                            await asyncio.gather(stream_task, return_exceptions=True)
                        if subscription is not None:
                            subscription.close()
                        if not terminal_persisted and not fence_lost and not awaiting_user_paused:
                            try:
                                await persist_terminal(cancellation_status(run_context))
                            except Exception:
                                logger.error("failed to persist terminal run status")
                        run_lease.close()
                        logger.info("SSE stream ended session=%s run=%s", session.id, run_id)

            try:
                return await background_response(
                    request, run_context, event_stream(), response_class=StreamingResponse,
                    headers={"X-Vercel-AI-Data-Stream": "v1"},
                )
            except BaseException:
                if workflow_lease is not None:
                    try:
                        await build_workflow_coordinator(
                            request.app.state.database,
                            request.app.state.settings,
                        ).finish_run_with_checkpoint(workflow_lease, RunStatus.CANCELLED)
                    except Exception:
                        logger.error("failed to cancel run after streaming setup error")
                run_lease.close()
                raise


def _resolve_chat_message(req: ChatRequest) -> str:
    if req.message:
        return req.message

    message = _extract_latest_user_message(req.messages or [])
    if message:
        return message

    raise HTTPException(status_code=422, detail="No user message found in request")


def _extract_latest_user_message(messages: list[dict[str, Any]]) -> str | None:
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        text = _extract_message_text(message)
        if text:
            return text
    return None


def _extract_message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, Iterable) and not isinstance(content, (str, bytes, dict)):
        parts = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "".join(parts)
    return ""


@router.post("/chat")
async def chat(
    req: ChatRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow, scope="function"),
):
    # Setup owns a fresh UOW and outlives the HTTP waiter just like the SSE producer.
    _resolve_chat_message(req)
    requested = req.session_id if req.session_id is not None else req.id
    if req.session_id is not None or req.id is not None:
        session = await uow.sessions.get(requested) if requested else None
        if session is None:
            raise HTTPException(404, "session not found")
        if session.status is SessionStatus.ARCHIVED:
            raise HTTPException(409, "session is archived")
    else:
        session = await uow.sessions.create()
    manager = background_manager(request)
    session_context = context.for_session(session.id)
    manager.reserve_session(session_context)
    try:
        await uow.commit()
    except BaseException:
        manager.release_session(session_context)
        raise
    scoped_request = req.model_copy(update={"session_id": session.id})

    async def setup():
        async with TenantUnitOfWork(request.app.state.database, context,
                planning_settings=request.app.state.settings.planning,
                workflow_settings=request.app.state.settings.workflow) as owned_uow:
            user = await owned_uow.users.get_current()
            workspace = await owned_uow.workspaces.get_current()
            if user.status != "active" or workspace.status != "active":
                raise HTTPException(403, "Account unavailable")
            return await _chat(scoped_request, request, context, owned_uow)

    return await manager.run_setup(session_context, setup, release_admission=True)
