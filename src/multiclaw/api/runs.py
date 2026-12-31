"""Authenticated, session-scoped durable Plan run routes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from multiclaw.api.dependencies import tenant_context
from multiclaw.api.plans import (
    _not_found,
    _scoped_uow,
    _terminalize_cancelled_stream,
    _terminalize_stream_error,
    build_run_response,
)
from multiclaw.planner.models import (
    PlanExecutionBlocked,
    RunResponse,
    SessionScopedRequest,
)
from multiclaw.runtime.pool import RuntimeUnavailableError
from multiclaw.runtime.background import background_manager, background_response
from multiclaw.stream import DataStreamEncoder
from multiclaw.tenancy import TenantContext
from multiclaw.workflow.coordinator import WorkflowCoordinator
from multiclaw.workflow.models import RunLeaseHandle, RunStatus, StaleFenceError

router = APIRouter(prefix="/api")


@router.get("/runs/{run_id}", response_model=RunResponse)
async def get_run(
    run_id: str,
    session_id: str,
    request: Request,
    context: TenantContext = Depends(tenant_context),  # noqa: B008
):
    async for uow, session_context in _scoped_uow(request, context, session_id):
        run = await uow.workflow.get_run(session_context.for_run(session_id, run_id))
        if run is None:
            raise _not_found()
        return await build_run_response(uow, run)
    raise AssertionError("scoped UoW did not yield")


@router.post("/runs/{run_id}/cancel")
async def cancel_run(
    run_id: str,
    body: SessionScopedRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),  # noqa: B008
):
    async for uow, session_context in _scoped_uow(request, context, body.session_id):
        run_context = session_context.for_run(body.session_id, run_id)
        if await uow.workflow.get_run(run_context) is None:
            raise _not_found()

    persisted = await WorkflowCoordinator(
        request.app.state.database, settings=request.app.state.settings
    ).request_cancellation(run_context)
    await background_manager(request).cancel(run_context)
    current = await WorkflowCoordinator(request.app.state.database, settings=request.app.state.settings).get_run(run_context)
    if current is not None:
        persisted = current

    async def stream() -> AsyncIterator[str]:
        encoder = DataStreamEncoder()
        yield encoder.run_metadata(body.session_id, run_id)
        yield encoder.run_status(
            {
                "run_id": run_id,
                "status": persisted.status.value,
                "cancel_requested_at": persisted.cancel_requested_at,
            }
        )
        yield encoder.finish("stop")

    return StreamingResponse(stream(), media_type="text/event-stream")


@router.post("/runs/{run_id}/summary/retry")
async def retry_final_summary(
    run_id: str,
    body: SessionScopedRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),  # noqa: B008
):
    async for uow, session_context in _scoped_uow(request, context, body.session_id):
        run_context = session_context.for_run(body.session_id, run_id)
        if await uow.workflow.get_run(run_context) is None:
            raise _not_found()

    async with background_manager(request).session_admission(run_context):
        runtime = await request.app.state.runtime_pool.acquire(run_context)
        coordinator = getattr(runtime, "plan_execution", None)
        if coordinator is None:
            raise HTTPException(status_code=503, detail="runtime temporarily unavailable")
        try:
            lease = await coordinator.resume_waiting_summary_run(
                context=run_context,
                runtime_instance_id=runtime.runtime_instance_id,
            )
        except (PlanExecutionBlocked, StaleFenceError) as error:
            raise HTTPException(status_code=409, detail="summary retry is unavailable") from error

        try:
            runtime_lease = runtime.begin_run()
        except RuntimeError as error:
            await WorkflowCoordinator(
                request.app.state.database, settings=request.app.state.settings
            ).transition_run(lease, RunStatus.AWAITING_USER)
            raise RuntimeUnavailableError(
                request.app.state.runtime_pool.idle_ttl_ms // 1000 or 1
            ) from error
        handle = RunLeaseHandle(lease)

        async def stream() -> AsyncIterator[str]:
            encoder = DataStreamEncoder()
            try:
                yield encoder.run_metadata(body.session_id, run_id)
                outcome = await coordinator.complete_final_summary(
                    context=run_context,
                    run_lease_handle=handle,
                    runner=runtime.agent,
                )
                yield encoder.run_status(
                    {"run_id": run_id, "status": outcome.run.status.value}
                )
                yield encoder.finish("stop")
            except asyncio.CancelledError:
                await _terminalize_cancelled_stream(request, handle)
                raise
            except Exception:  # noqa: BLE001 - SSE must terminalize any internal failure.
                await _terminalize_stream_error(request, handle)
                yield encoder.error("Plan summary retry failed")
                yield encoder.finish("error")
            finally:
                runtime_lease.close()

        return await background_response(request, run_context, stream(), runtime_lease=runtime_lease, run_lease_handle=handle)


@router.get('/sessions/{session_id}/runs', response_model=list[RunResponse])
async def list_session_runs(
    session_id: str, request: Request,
    context: TenantContext = Depends(tenant_context),
):
    from sqlalchemy import select
    from multiclaw.storage.schema import agent_runs

    async for uow, session_context in _scoped_uow(request, context, session_id):
        rows = await uow.conn.execute(select(agent_runs.c.run_id).where(
            agent_runs.c.tenant_id == context.tenant_id,
            agent_runs.c.workspace_id == context.workspace_id,
            agent_runs.c.session_id == session_id,
        ).order_by(agent_runs.c.created_at.desc()).limit(100))
        responses = []
        for run_id in rows.scalars():
            run = await uow.workflow.get_run(session_context.for_run(session_id, str(run_id)))
            if run is not None:
                responses.append(await build_run_response(uow, run))
        return responses
    raise AssertionError('scoped UoW did not yield')


@router.get('/runs/{run_id}/events')
async def reconnect_run(
    run_id: str, session_id: str, request: Request, cursor: int = 0,
    context: TenantContext = Depends(tenant_context),
):
    async for uow, session_context in _scoped_uow(request, context, session_id):
        run_context = session_context.for_run(session_id, run_id)
        if await uow.workflow.get_run(run_context) is None:
            raise _not_found()
    last_event = request.headers.get('last-event-id')
    if last_event:
        try:
            cursor = max(cursor, int(last_event))
        except ValueError:
            raise HTTPException(422, 'invalid event cursor') from None
    if cursor < 0:
        raise HTTPException(422, 'invalid event cursor')
    return StreamingResponse(background_manager(request).events(run_context, cursor),
        media_type='text/event-stream', headers={'X-Vercel-AI-Data-Stream': 'v1'})


class SteeringRequest(BaseModel):
    session_id: str
    message: str = Field(min_length=1, max_length=100000)


@router.post('/runs/{run_id}/steer')
async def steer_run(
    run_id: str, body: SteeringRequest, request: Request,
    context: TenantContext = Depends(tenant_context),
):
    async for uow, session_context in _scoped_uow(request, context, body.session_id):
        run_context = session_context.for_run(body.session_id, run_id)
        if await uow.workflow.get_run(run_context) is None:
            raise _not_found()
    await background_manager(request).steer(run_context, body.message)
    return {'run_id': run_id, 'status': 'accepted'}


@router.get('/runs/{run_id}/usage')
async def get_run_usage(
    run_id: str, session_id: str, request: Request,
    context: TenantContext = Depends(tenant_context),
):
    async for uow, session_context in _scoped_uow(request, context, session_id):
        if await uow.workflow.get_run(session_context.for_run(session_id, run_id)) is None:
            raise _not_found()
        from uuid import NAMESPACE_URL, uuid5
        usage_id = str(uuid5(NAMESPACE_URL, 'multiclaw:run-usage:' + ':'.join((context.tenant_id, context.workspace_id, run_id))))
        entry = await uow.memory.get(usage_id, session_id)
        if entry is not None and entry.type == 'run_usage' and entry.metadata.get('run_id') == run_id:
            return {key: value for key, value in entry.metadata.items() if key not in {'task_context'}}
        settings = request.app.state.settings.runtime
        return {'run_id': run_id, 'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0,
            'model_calls': 0, 'estimated': False, 'estimated_cost': None, 'cost_complete': False,
            'limits': {'max_run_tokens': settings.max_run_tokens,
                'max_run_seconds': settings.max_run_seconds,
                'tenant_daily_token_limit': settings.tenant_daily_token_limit}}
    raise AssertionError('scoped UoW did not yield')


class QueueRequest(BaseModel):
    message: str = Field(min_length=1, max_length=100000)


@router.post('/sessions/{session_id}/queue')
async def queue_message(
    session_id: str, body: QueueRequest, request: Request,
    context: TenantContext = Depends(tenant_context),
):
    async for uow, session_context in _scoped_uow(request, context, session_id):
        session = await uow.sessions.get(session_id)
        if session.status.value == 'archived':
            raise HTTPException(409, 'session is archived')
    manager = background_manager(request)

    async def setup():
        from multiclaw.api.chat import ChatRequest, _chat
        from multiclaw.storage.uow import TenantUnitOfWork
        async with TenantUnitOfWork(request.app.state.database, context,
                planning_settings=request.app.state.settings.planning,
                workflow_settings=request.app.state.settings.workflow) as queued_uow:
            user = await queued_uow.users.get_current()
            workspace = await queued_uow.workspaces.get_current()
            if user.status != 'active' or workspace.status != 'active':
                return
            response = await _chat(ChatRequest(session_id=session_id, message=body.message),
                request, context, queued_uow)
    async def execute():
        response = await manager.run_setup(session_context, setup)
        # Consume the HTTP view only to await this run before starting the next.
        # Cancellation of this queue worker cannot cancel the detached producer.
        async for _chunk in response.body_iterator:
            pass
        run_id = response.headers.get('x-run-id')
        if not run_id:
            return {'run_id': None, 'status': 'completed'}
        from multiclaw.workflow.models import RunStatus
        run = await WorkflowCoordinator(request.app.state.database, settings=request.app.state.settings).get_run(context.for_run(session_id, run_id))
        status = 'completed'
        if run is not None:
            if run.status is RunStatus.AWAITING_USER:
                status = 'awaiting_user'
            elif run.status is RunStatus.CANCELLED:
                status = 'cancelled'
            elif run.status is not RunStatus.COMPLETED:
                status = 'failed'
        return {'run_id': run_id, 'status': status}

    queue_id = await manager.queue_message(session_context, execute, message=body.message)
    return {'queue_id': queue_id, 'session_id': session_id, 'status': 'queued'}


@router.get('/sessions/{session_id}/queue')
async def list_queued_messages(session_id: str, request: Request,
        context: TenantContext = Depends(tenant_context)):
    async for _uow, session_context in _scoped_uow(request, context, session_id):
        pass
    return await background_manager(request).list_queue(session_context)


_FORKABLE_PHASES = frozenset(
    {
        "run_started",
        "model_output_committed",
        "execution_result_observed",
        "awaiting_approval",
        "run_terminal",
    }
)


class ForkRunRequest(BaseModel):
    session_id: str
    checkpoint_id: str | None = None
    override_message: str | None = Field(default=None, max_length=100_000)


@router.get("/runs/{run_id}/trace")
async def get_run_trace(
    run_id: str,
    session_id: str,
    request: Request,
    context: TenantContext = Depends(tenant_context),  # noqa: B008
):
    import json
    from uuid import NAMESPACE_URL, uuid5
    from sqlalchemy import select
    from multiclaw.security.redaction import redact
    from multiclaw.storage.schema import (
        approval_requests,
        audit_logs,
        execution_checkpoints,
        tool_executions,
    )

    async for uow, session_context in _scoped_uow(request, context, session_id):
        run = await uow.workflow.get_run(session_context.for_run(session_id, run_id))
        if run is None:
            raise _not_found()

        checkpoints = (
            await uow.conn.execute(
                select(
                    execution_checkpoints.c.checkpoint_id,
                    execution_checkpoints.c.phase,
                    execution_checkpoints.c.checkpoint_seq,
                    execution_checkpoints.c.payload_json,
                    execution_checkpoints.c.created_at,
                )
                .where(
                    execution_checkpoints.c.tenant_id == context.tenant_id,
                    execution_checkpoints.c.workspace_id == context.workspace_id,
                    execution_checkpoints.c.session_id == session_id,
                    execution_checkpoints.c.run_id == run_id,
                )
                .order_by(execution_checkpoints.c.checkpoint_seq.asc())
            )
        ).mappings().all()

        tools = (
            await uow.conn.execute(
                select(
                    tool_executions.c.execution_id,
                    tool_executions.c.tool_call_id,
                    tool_executions.c.tool_name,
                    tool_executions.c.tool_kind,
                    tool_executions.c.execution_status,
                    tool_executions.c.input_payload_json,
                    tool_executions.c.created_at,
                    tool_executions.c.finished_at,
                )
                .where(
                    tool_executions.c.tenant_id == context.tenant_id,
                    tool_executions.c.workspace_id == context.workspace_id,
                    tool_executions.c.session_id == session_id,
                    tool_executions.c.run_id == run_id,
                )
                .order_by(tool_executions.c.created_at.asc())
            )
        ).mappings().all()

        approvals = (
            await uow.conn.execute(
                select(
                    approval_requests.c.approval_id,
                    approval_requests.c.tool_call_id,
                    approval_requests.c.approval_status,
                    approval_requests.c.requested_at,
                    approval_requests.c.resolved_at,
                    approval_requests.c.expires_at,
                )
                .where(
                    approval_requests.c.tenant_id == context.tenant_id,
                    approval_requests.c.workspace_id == context.workspace_id,
                    approval_requests.c.session_id == session_id,
                    approval_requests.c.run_id == run_id,
                )
                .order_by(approval_requests.c.requested_at.asc())
            )
        ).mappings().all()

        audits = (
            await uow.conn.execute(
                select(
                    audit_logs.c.audit_id,
                    audit_logs.c.event_type,
                    audit_logs.c.status,
                    audit_logs.c.tool_name,
                    audit_logs.c.detail_redacted,
                    audit_logs.c.created_at,
                )
                .where(
                    audit_logs.c.tenant_id == context.tenant_id,
                    audit_logs.c.workspace_id == context.workspace_id,
                    audit_logs.c.session_id == session_id,
                    audit_logs.c.run_id == run_id,
                )
                .order_by(audit_logs.c.created_at.asc())
            )
        ).mappings().all()

        usage_id = str(
            uuid5(
                NAMESPACE_URL,
                "multiclaw:run-usage:"
                + ":".join((context.tenant_id, context.workspace_id, run_id)),
            )
        )
        usage_entry = await uow.memory.get(usage_id, session_id)
        usage_payload = None
        if (
            usage_entry is not None
            and usage_entry.type == "run_usage"
            and usage_entry.metadata.get("run_id") == run_id
        ):
            usage_payload = {
                k: v for k, v in usage_entry.metadata.items() if k != "task_context"
            }

        def _redact_json_summary(raw: object) -> str:
            text = str(raw)
            try:
                parsed = json.loads(text)
            except (TypeError, ValueError):
                return str(redact(text))[:512]
            return json.dumps(redact(parsed), ensure_ascii=False)[:512]

        timeline: list[dict[str, object]] = []
        for cp in checkpoints:
            phase = str(cp["phase"])
            timeline.append(
                {
                    "kind": "checkpoint",
                    "item_id": str(cp["checkpoint_id"]),
                    "occurred_at_ms": int(cp["created_at"]),
                    "phase": phase,
                    "seq": int(cp["checkpoint_seq"]),
                    "forkable": phase in _FORKABLE_PHASES,
                    "summary": _redact_json_summary(cp["payload_json"]),
                }
            )
        for tex in tools:
            started_ms = int(tex["created_at"])
            finished_ms = None if tex["finished_at"] is None else int(tex["finished_at"])
            timeline.append(
                {
                    "kind": "tool_execution",
                    "item_id": str(tex["execution_id"]),
                    "occurred_at_ms": started_ms,
                    "finished_at_ms": finished_ms,
                    "duration_ms": (
                        max(0, finished_ms - started_ms)
                        if finished_ms is not None
                        else None
                    ),
                    "tool_name": str(tex["tool_name"]),
                    "tool_kind": str(tex["tool_kind"]),
                    "status": str(tex["execution_status"]),
                    "summary": _redact_json_summary(tex["input_payload_json"]),
                }
            )
        for apr in approvals:
            timeline.append(
                {
                    "kind": "approval",
                    "item_id": str(apr["approval_id"]),
                    "occurred_at_ms": int(apr["requested_at"]),
                    "resolved_at_ms": (
                        None if apr["resolved_at"] is None else int(apr["resolved_at"])
                    ),
                    "status": str(apr["approval_status"]),
                    "tool_call_id": str(apr["tool_call_id"]),
                    "summary": f"Approval {apr['approval_status']} for {apr['tool_call_id']}",
                }
            )
        for aud in audits:
            timeline.append(
                {
                    "kind": "audit",
                    "item_id": str(aud["audit_id"]),
                    "occurred_at_ms": int(aud["created_at"]),
                    "event_type": str(aud["event_type"]),
                    "status": str(aud["status"]),
                    "tool_name": None if aud["tool_name"] is None else str(aud["tool_name"]),
                    "summary": _redact_json_summary(aud["detail_redacted"]),
                }
            )

        timeline.sort(
            key=lambda item: (
                int(item["occurred_at_ms"]),
                str(item["kind"]),
                str(item["item_id"]),
            )
        )
        return {
            "run": {
                "run_id": run_id,
                "session_id": session_id,
                "status": run.status.value,
                "created_at": run.created_at,
                "updated_at": run.updated_at,
                "finished_at": run.finished_at,
            },
            "usage": usage_payload,
            "timeline": timeline,
        }
    raise AssertionError("scoped UoW did not yield")


@router.post("/runs/{run_id}/fork")
async def fork_run_from_checkpoint(
    run_id: str,
    body: ForkRunRequest,
    request: Request,
    context: TenantContext = Depends(tenant_context),  # noqa: B008
):
    from sqlalchemy import select
    from multiclaw.api.chat import ChatRequest, chat
    from multiclaw.storage.schema import execution_checkpoints, memory_entries

    fork_prompt = ""
    resolved_checkpoint_id = ""
    async for uow, session_context in _scoped_uow(request, context, body.session_id):
        if await uow.workflow.get_run(session_context.for_run(body.session_id, run_id)) is None:
            raise _not_found()

        stmt = (
            select(
                execution_checkpoints.c.checkpoint_id,
                execution_checkpoints.c.phase,
                execution_checkpoints.c.created_at,
            )
            .where(
                execution_checkpoints.c.tenant_id == context.tenant_id,
                execution_checkpoints.c.workspace_id == context.workspace_id,
                execution_checkpoints.c.session_id == body.session_id,
                execution_checkpoints.c.run_id == run_id,
            )
        )
        if body.checkpoint_id:
            stmt = stmt.where(execution_checkpoints.c.checkpoint_id == body.checkpoint_id)
        else:
            stmt = stmt.where(execution_checkpoints.c.phase.in_(tuple(_FORKABLE_PHASES))).order_by(
                execution_checkpoints.c.checkpoint_seq.desc()
            )
        checkpoint = (await uow.conn.execute(stmt.limit(1))).mappings().first()
        if checkpoint is None:
            if body.checkpoint_id:
                raise _not_found()
            raise HTTPException(status_code=409, detail="run has no forkable checkpoint")
        if str(checkpoint["phase"]) not in _FORKABLE_PHASES:
            raise HTTPException(status_code=409, detail="checkpoint is not forkable")
        resolved_checkpoint_id = str(checkpoint["checkpoint_id"])

        if body.override_message is not None and body.override_message.strip():
            fork_prompt = body.override_message.strip()
        else:
            last_user = (
                await uow.conn.execute(
                    select(memory_entries.c.content)
                    .where(
                        memory_entries.c.tenant_id == context.tenant_id,
                        memory_entries.c.workspace_id == context.workspace_id,
                        memory_entries.c.session_id == body.session_id,
                        memory_entries.c.type == "chat_message",
                        memory_entries.c.role == "user",
                        memory_entries.c.created_at <= int(checkpoint["created_at"]),
                    )
                    .order_by(
                        memory_entries.c.created_at.desc(),
                        memory_entries.c.turn_index.desc(),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            fork_prompt = (
                str(last_user).strip()
                if last_user is not None and str(last_user).strip()
                else "Continue from checkpoint"
            )

    from multiclaw.storage.uow import TenantUnitOfWork

    async with TenantUnitOfWork(
        request.app.state.database,
        context,
        planning_settings=request.app.state.settings.planning,
        workflow_settings=request.app.state.settings.workflow,
    ) as fork_uow:
        response = await chat(
            ChatRequest(session_id=body.session_id, message=fork_prompt),
            request,
            context,
            fork_uow,
        )
    response.headers["X-Forked-From-Run-Id"] = run_id
    response.headers["X-Forked-From-Checkpoint-Id"] = resolved_checkpoint_id
    return response
