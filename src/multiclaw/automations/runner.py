"""Automated prompt execution helper shared by scheduled triggers and webhooks."""

from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass
from uuid import uuid4

from multiclaw.automations.channels import NotificationDispatcher
from multiclaw.config.settings import Settings
from multiclaw.memory import MemoryEntry
from multiclaw.runtime.inference import inference_scope
from multiclaw.runtime.run_control import RunControl, current_run_control
from multiclaw.security.redaction import public_error_message
from multiclaw.storage.engine import Database
from multiclaw.storage.repositories.memory import MemoryRepository
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy.context import TenantContext
from multiclaw.workflow.coordinator import WorkflowCoordinator
from multiclaw.workflow.models import RunLeaseHandle, RunStatus

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AutomatedRunOutcome:
    session_id: str | None
    run_id: str | None
    status: str
    summary: str
    error_detail: str | None = None


def _accepts_keyword(sig: inspect.Signature, key: str) -> bool:
    if key in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


async def execute_automated_prompt(
    *,
    database: Database,
    settings: Settings,
    runtime_pool,
    context: TenantContext,
    prompt: str,
    title: str,
    planning_mode_override: str | None = "auto",
    preferred_session_id: str | None = None,
    notifier: NotificationDispatcher | None = None,
) -> AutomatedRunOutcome:
    """Run an automated prompt safely through tenant quota, runtime, and workflow boundaries."""
    session_id: str | None = None
    run_id = str(uuid4())
    run_lease_handle: RunLeaseHandle | None = None
    workflow_lease = None
    terminal_persisted = False

    async with TenantUnitOfWork(
        database,
        context,
        planning_settings=settings.planning,
        workflow_settings=settings.workflow,
    ) as uow:
        user = await uow.users.get_current()
        workspace = await uow.workspaces.get_current()
        if user is None or user.status != "active" or workspace is None or workspace.status != "active":
            return AutomatedRunOutcome(
                session_id=None,
                run_id=None,
                status="skipped",
                summary="",
                error_detail="account or workspace is unavailable",
            )
        session = None
        if preferred_session_id:
            candidate = await uow.sessions.get(preferred_session_id)
            if candidate is not None and candidate.status.value != "archived":
                session = candidate
        if session is None:
            session = await uow.sessions.create(title=title[:255])
        session_id = session.id
        await uow.sessions.touch_message(session_id, prompt)

        session_memory = MemoryRepository(
            uow.conn,
            context.for_session(session_id),
            database.dialect,
        )
        recent = await session_memory.recent(limit=1, entry_type="chat_message")
        next_turn = (recent[0].turn_index + 1) if recent else 1
        await session_memory.save(
            MemoryEntry(
                content=prompt,
                type="chat_message",
                role="user",
                session_id=session_id,
                turn_index=next_turn,
            )
        )
        prefs = await uow.preferences.get()

    run_context = context.for_run(session_id, run_id)
    effective_model = (
        (prefs.default_model if prefs is not None else None)
        or settings.llm.default_model
    )
    del planning_mode_override
    effective_fallbacks = (
        list(prefs.fallback_models)
        if prefs is not None and prefs.fallback_models
        else list(getattr(settings.llm, "fallback_models", []) or [])
    )
    disabled_mcp_servers = list(prefs.disabled_mcp_servers) if prefs is not None else []
    disabled_skills = list(prefs.disabled_skills) if prefs is not None else []

    coordinator = WorkflowCoordinator(database, settings=settings)
    runtime_run_lease = None
    try:
        runtime = await runtime_pool.acquire(run_context)
        workflow_lease = await coordinator.start_run_with_checkpoint(
            run_context,
            runtime.runtime_instance_id,
        )
        run_lease_handle = RunLeaseHandle(workflow_lease)
        runtime_run_lease = runtime.begin_run()
        tokens: list[str] = []
        final_status = "completed"
        error_detail: str | None = None

        with inference_scope(
            run_context,
            settings=settings,
            database=database,
            workspace_root=getattr(runtime, "workspace_root", None),
        ) as inference_budget:
            inference_budget.objective = prompt
            run_control = RunControl(run_context)
            run_control_token = current_run_control.set(run_control)
            try:
                async with asyncio.timeout(settings.runtime.max_run_seconds):
                    handler = runtime.agent.handle_message_stream
                    sig = inspect.signature(handler)
                    kwargs: dict[str, object] = {"context": run_context}
                    if _accepts_keyword(sig, "run_lease"):
                        kwargs["run_lease"] = workflow_lease
                    if _accepts_keyword(sig, "run_lease_handle"):
                        kwargs["run_lease_handle"] = run_lease_handle
                    if _accepts_keyword(sig, "persisted_user_turn_index"):
                        kwargs["persisted_user_turn_index"] = next_turn
                    if _accepts_keyword(sig, "model"):
                        kwargs["model"] = effective_model
                    if _accepts_keyword(sig, "fallback_models"):
                        kwargs["fallback_models"] = effective_fallbacks
                    if _accepts_keyword(sig, "disabled_mcp_servers"):
                        kwargs["disabled_mcp_servers"] = disabled_mcp_servers
                    if _accepts_keyword(sig, "disabled_skills"):
                        kwargs["disabled_skills"] = disabled_skills

                    async for item in handler(prompt, **kwargs):
                        kind = item.get("type")
                        if kind == "token" and isinstance(item.get("content"), str):
                            tokens.append(item["content"])
                        elif kind == "done":
                            data = item.get("data") if isinstance(item.get("data"), dict) else {}
                            if data.get("state") == RunStatus.AWAITING_USER.value:
                                final_status = "awaiting_user"
                                break
                            if isinstance(item.get("content"), str) and item["content"] and not tokens:
                                tokens.append(item["content"])
                            break
                        elif kind == "error":
                            final_status = "failed"
                            error_detail = str(item.get("content") or "automation run error")
                            break
            finally:
                current_run_control.reset(run_control_token)

            assistant_text = "".join(tokens).strip()
            if assistant_text:
                async with TenantUnitOfWork(
                    database,
                    context,
                    planning_settings=settings.planning,
                    workflow_settings=settings.workflow,
                ) as save_uow:
                    mem_repo = MemoryRepository(
                        save_uow.conn,
                        context.for_session(session_id),
                        database.dialect,
                    )
                    await mem_repo.save(
                        MemoryEntry(
                            content=assistant_text,
                            type="chat_message",
                            role="assistant",
                            session_id=session_id,
                            turn_index=next_turn + 1,
                        )
                    )

        if final_status == "completed":
            await run_lease_handle.refresh(
                lambda lease: coordinator.finish_run_with_checkpoint(lease, RunStatus.COMPLETED)
            )
            terminal_persisted = True
        elif final_status == "failed":
            await run_lease_handle.refresh(
                lambda lease: coordinator.finish_run_with_checkpoint(lease, RunStatus.FAILED_TERMINAL)
            )
            terminal_persisted = True
        else:
            # awaiting_user remains paused until user resolves approval
            runtime_run_lease.mark_awaiting_user(checkpoint_persisted=True)
            terminal_persisted = True

        summary = (assistant_text or error_detail or f"Run {final_status}")[:400]
        if notifier is not None:
            await notifier.dispatch_event(
                context,
                event_type=final_status,
                title=title,
                summary=summary,
                metadata={
                    "session_id": session_id,
                    "run_id": run_id,
                    "status": final_status,
                },
            )
        return AutomatedRunOutcome(
            session_id=session_id,
            run_id=run_id,
            status=final_status,
            summary=summary,
            error_detail=error_detail,
        )
    except Exception as exc:
        logger.warning(
            "automated prompt failed run=%s err=%s",
            run_id,
            public_error_message(exc),
            exc_info=True,
        )
        if workflow_lease is not None and not terminal_persisted:
            try:
                if run_lease_handle is not None:
                    await run_lease_handle.refresh(
                        lambda lease: coordinator.finish_run_with_checkpoint(lease, RunStatus.FAILED_TERMINAL)
                    )
                else:
                    await coordinator.finish_run_with_checkpoint(workflow_lease, RunStatus.FAILED_TERMINAL)
            except Exception:
                logger.exception("failed to finalize failed automated run %s", run_id)
        safe_err = public_error_message(exc)
        if notifier is not None:
            await notifier.dispatch_event(
                context,
                event_type="failed",
                title=title,
                summary=safe_err,
                metadata={
                    "session_id": session_id,
                    "run_id": run_id,
                    "status": "failed",
                },
            )
        return AutomatedRunOutcome(
            session_id=session_id,
            run_id=run_id,
            status="failed",
            summary=safe_err,
            error_detail=safe_err,
        )
    finally:
        if runtime_run_lease is not None:
            runtime_run_lease.close()
